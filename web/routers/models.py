"""本地模型状态路由：重排(rerank) + 嵌入(embedding) + 语音转写(ASR) 模型的状态与资源占用。

前端「模型状态」页（js/pages/models.js）轮询此端点，以卡片 + 仪表形式展示：
- embedding：模型名 / 提供方 / 离线模式 / 加载状态（含下载进度）
- rerank：配置开关 / 模型名 / 是否已 lazy-load 进内存 / 运行设备
- asr：TinyASR 本地语音转写开关 / 依赖体检（ffmpeg、tinyasr-cli、模型、VAD）/ 各平台启用情况
- system：CPU / 内存 / 当前进程资源 / GPU（NVIDIA via pynvml、CUDA via torch、Apple MPS 优雅降级）

另提供 ``POST /api/asr/test``：上传一段音频试转写，返回文本与耗时（模型状态页的在线试转写入口）。

所有采集均为 best-effort：任一库缺失或异常都降级为 ``available: False``，绝不抛出异常阻断主链路。
"""

from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from web.dependencies import get_app_instance, logger

router = APIRouter()

# —— 语音转写（TinyASR）常量 ——
ASR_MAX_UPLOAD_BYTES = 10 * 1024 * 1024
ASR_INSTALL_HINT = "bash scripts/setup_tinyasr.sh"
_ASR_AUDIO_EXTS = {
    ".amr", ".mp3", ".wav", ".opus", ".ogg", ".m4a", ".aac",
    ".flac", ".webm", ".mp4", ".silk", ".pcm",
}

# rerank 配置缓存（config 改动需重启才生效，60s 刷新足够）
_RERANK_CFG_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}


def _get_rerank_cfg():
    """读取 llm.advanced 中的 rerank 配置（带 60s 缓存）。

    不能依赖 app_instance 内部结构，直接走 load_config 读 config.yaml，
    与 src/llm/agent.py 读取 ``config.llm.advanced.rerank_*`` 路径一致。
    """
    now = time.time()
    if _RERANK_CFG_CACHE["data"] is None or now - _RERANK_CFG_CACHE["ts"] > 60:
        adv = None
        try:
            from src.config import load_config
            from src.paths import get_config_path

            cfg = load_config(str(get_config_path()))
            llm = getattr(cfg, "llm", None)
            adv = getattr(llm, "advanced", None) if llm is not None else None
        except Exception as e:  # noqa: BLE001 - 配置缺失时降级为默认值
            logger.debug("读取 rerank 配置失败，使用默认值: %s", e)
            adv = None
        _RERANK_CFG_CACHE["data"] = adv
        _RERANK_CFG_CACHE["ts"] = now
    return _RERANK_CFG_CACHE["data"]


def _collect_embedding() -> dict[str, Any]:
    """嵌入模型状态（复用 /api/embedding-status 的取数逻辑）。

    web 模式不再预加载 embedding 模型，因此当前进程可能不持有 embedding_client。
    此时优先读取 worker 进程持久化到 data/embedding_status.json 的共享状态；
    共享状态不存在/过期时，按配置展示为 delegated（由 worker 常驻加载）。
    """
    try:
        from src.memory.embedding import load_persisted_embedding_status

        app_instance = get_app_instance()
        client = getattr(app_instance, "embedding_client", None) if app_instance else None
        if client is not None:
            status = client.get_load_status()
            status["available"] = True
            status["enabled"] = client.enabled
            status["model"] = getattr(client.config, "model", None)
            status["provider"] = getattr(client.config, "provider", None)
            status["offline"] = bool(getattr(client.config, "offline", False))
            return status

        # web 模式不持有客户端：读 worker 持久化的共享状态
        persisted = load_persisted_embedding_status(stale_ms=30000)
        if persisted is not None:
            state = persisted.get("state", "unknown")
            available = state in ("ready", "loading", "downloading", "pending")
            return {
                "available": available,
                "enabled": persisted.get("enabled", False),
                "model": persisted.get("model"),
                "provider": persisted.get("provider"),
                "offline": persisted.get("offline"),
                "state": state,
                "progress": persisted.get("progress", 0.0),
                "downloaded": persisted.get("downloaded", 0),
                "total": persisted.get("total", 0),
                "message": persisted.get("message", "") or "由 worker 进程常驻加载",
            }

        # 无共享状态时，按配置展示为 delegated（委托给 worker）
        emb = None
        try:
            from src.config import load_config
            from src.paths import get_config_path

            cfg = load_config(str(get_config_path()))
            emb = getattr(cfg, "embedding", None)
        except Exception:  # noqa: BLE001
            logger.warning("broad except swallowed in _collect_embedding() @ web/routers/models.py:99, see exc_info", exc_info=True)
            pass

        enabled = bool(getattr(emb, "enabled", False)) if emb is not None else False
        return {
            "available": enabled,
            "enabled": enabled,
            "model": getattr(emb, "model", None) if emb is not None else None,
            "provider": getattr(emb, "provider", None) if emb is not None else None,
            "offline": bool(getattr(emb, "offline", False)) if emb is not None else None,
            "state": "delegated",
            "progress": 0.0,
            "downloaded": 0,
            "total": 0,
            "message": "嵌入模型由 worker 进程常驻加载，web 进程不持有",
        }
    except Exception as e:  # noqa: BLE001
        logger.debug("收集 embedding 状态失败: %s", e)
        return {
            "available": False,
            "enabled": False,
            "model": None,
            "provider": None,
            "offline": None,
            "state": "error",
            "progress": 0.0,
            "downloaded": 0,
            "total": 0,
            "message": str(e),
        }


def _collect_rerank() -> dict[str, Any]:
    """重排模型状态：配置开关 + 是否已加载进内存 + 运行设备。"""
    try:
        from src.llm.rerank import _reranker_state

        adv = _get_rerank_cfg()
        enabled = bool(getattr(adv, "rerank_enabled", False)) if adv is not None else False
        model = getattr(adv, "rerank_model", "BAAI/bge-reranker-base") if adv is not None else "BAAI/bge-reranker-base"
        offline = bool(getattr(adv, "rerank_offline", False)) if adv is not None else False

        reranker = _reranker_state.reranker
        loaded = reranker is not None

        device = None
        if loaded:
            try:
                m = getattr(reranker, "model", None)
                if m is not None:
                    device = str(next(m.parameters()).device)
            except Exception:  # noqa: BLE001 - 设备探测失败不阻塞
                logger.warning("broad except swallowed in _collect_rerank() @ web/routers/models.py:150, see exc_info", exc_info=True)
                device = None

        if not enabled:
            state = "disabled"
        elif loaded:
            state = "loaded"
        else:
            state = "idle"  # 已开启但未触发首次加载（lazy-load）

        return {
            "available": True,
            "enabled": enabled,
            "model": model,
            "offline": offline,
            "loaded": loaded,
            "state": state,
            "device": device,
        }
    except Exception as e:  # noqa: BLE001
        logger.debug("收集 rerank 状态失败: %s", e)
        return {
            "available": False,
            "enabled": False,
            "model": None,
            "offline": None,
            "loaded": False,
            "state": "error",
            "device": None,
            "message": str(e),
        }


def _get_asr_poller_cfg(config: Any = None):
    """取语音转写所在的 poller 配置与整份配置：优先显式入参 → 运行期单例 → 磁盘。"""
    cfg = config
    if cfg is None:
        import web.api as _api

        # _get_cfg 自身不抛异常：配置缺失/解析失败时返回 None
        cfg = _api._get_cfg()
    return getattr(cfg, "poller", None), cfg


def collect_asr_status(config: Any = None) -> dict[str, Any]:
    """汇总语音转写（TinyASR）配置、依赖体检与各平台开关。

    模型状态页（``/api/models/status``）与仪表盘能力胶囊（``/api/status``）共用本函数，
    避免两处口径分叉。配置畸形等异常降级为 ``state=error``，不抛出。
    """
    try:
        from src.asr.tinyasr import check_environment

        poller, cfg = _get_asr_poller_cfg(config)
        root_enabled = bool(getattr(poller, "voice_asr_enabled", False))
        lang = getattr(poller, "voice_asr_lang", "zh") or "zh"
        timeout = int(getattr(poller, "voice_asr_timeout_seconds", 60) or 60)
        model_dir = getattr(poller, "voice_asr_model_dir", "") or ""
        cli_path = getattr(poller, "voice_asr_cli_path", "") or ""

        # 各平台 poller 的开关（Web 保存时已同步写入所有平台，这里只读展示）
        platforms: dict[str, bool] = {}
        for p in getattr(cfg, "platforms", None) or []:
            pid = getattr(p, "id", "")
            pp = getattr(p, "poller", None)
            if pid and pp is not None:
                platforms[pid] = bool(getattr(pp, "voice_asr_enabled", False))
                model_dir = model_dir or (getattr(pp, "voice_asr_model_dir", "") or "")
                cli_path = cli_path or (getattr(pp, "voice_asr_cli_path", "") or "")
        if not platforms:
            platforms = {"dingtalk": root_enabled}
        enabled = root_enabled or any(platforms.values())

        env = check_environment(model_dir or None, cli_path)
        ready = bool(env["ready"])
        if not enabled:
            state = "disabled"
        elif ready:
            state = "ready"
        else:
            state = "not_ready"
        return {
            "available": True,
            "enabled": enabled,
            "state": state,
            "ready": ready,
            "model": "TinyASR zh（INT4 Zipformer）",
            "runtime": "本地 Rust CLI + ffmpeg（离线，无需联网）",
            "lang": lang,
            "timeout_seconds": timeout,
            "model_dir": env["model_dir"],
            "checks": env["checks"],
            "missing": env["missing"],
            "size_bytes": env["size_bytes"],
            "platforms": platforms,
            "install_hint": ASR_INSTALL_HINT,
            "max_upload_bytes": ASR_MAX_UPLOAD_BYTES,
        }
    except (OSError, ValueError, TypeError, AttributeError) as e:
        logger.debug("收集语音转写状态失败: %s", e)
        return {
            "available": False,
            "enabled": False,
            "state": "error",
            "ready": False,
            "model": "TinyASR zh（INT4 Zipformer）",
            "runtime": "本地 Rust CLI + ffmpeg（离线，无需联网）",
            "lang": "zh",
            "timeout_seconds": 60,
            "model_dir": "",
            "checks": {},
            "missing": [],
            "size_bytes": 0,
            "platforms": {},
            "install_hint": ASR_INSTALL_HINT,
            "max_upload_bytes": ASR_MAX_UPLOAD_BYTES,
            "message": str(e),
        }


def _collect_process() -> dict[str, Any]:
    """当前 web 进程的资源占用（托管的模型与该进程同生命周期）。"""
    try:
        import psutil

        p = psutil.Process(os.getpid())
        with p.oneshot():
            return {
                "pid": p.pid,
                "name": p.name(),
                "cpu_percent": round(p.cpu_percent(interval=0.1), 1),
                "memory_rss_bytes": int(p.memory_info().rss),
                "memory_percent": round(p.memory_percent(), 1),
                "num_threads": p.num_threads(),
            }
    except Exception as e:  # noqa: BLE001
        logger.debug("收集进程资源失败: %s", e)
        return {"pid": os.getpid(), "name": "unknown", "cpu_percent": None,
                "memory_rss_bytes": None, "memory_percent": None, "num_threads": None}


def _collect_gpu() -> dict[str, Any]:
    """GPU 占用探测，按优先级尝试 NVIDIA(pynvml) → CUDA(torch) → Apple MPS，逐级降级。"""
    # 1) NVIDIA via pynvml（最完整：显存 + 利用率）
    #    注：pynvml 是 NVIDIA 专有库，在 macOS / 无 NVIDIA 显卡的 Linux 上**必然**
    #    ImportNotFound——这属于本函数的**正常降级路径**（后面还有 CUDA、MPS 两档），
    #    不是「静默吞噬的错误」。/api/models/status 由前端状态页高频轮询（秒级），
    #    若在此打 WARNING+exc_info 堆栈会刷爆日志（曾每 2~3s 一条）。
    #    故：模块缺失 → debug 静默降级；模块存在但 NVML 初始化/查询失败 → 仍告警留痕。
    try:
        import pynvml
    except ModuleNotFoundError:
        logger.debug("pynvml 未安装，跳过 NVIDIA GPU 探测（非 NVIDIA 平台属预期）")
        pynvml = None
    except ImportError as e:  # pragma: no cover - 残缺安装等非常规情况
        logger.warning("导入 pynvml 失败，跳过 NVIDIA GPU 探测: %s", e, exc_info=True)
        pynvml = None

    if pynvml is not None:
        try:
            pynvml.nvmlInit()
            try:
                count = pynvml.nvmlDeviceGetCount()
                devices = []
                for i in range(count):
                    h = pynvml.nvmlDeviceGetHandleByIndex(i)
                    mem = pynvml.nvmlDeviceGetMemoryInfo(h)
                    util = pynvml.nvmlDeviceGetUtilizationRates(h)
                    name = pynvml.nvmlDeviceGetName(h)
                    devices.append({
                        "index": i,
                        "name": name,
                        "memory_used_bytes": int(mem.used),
                        "memory_total_bytes": int(mem.total),
                        "utilization_percent": int(util.gpu),
                    })
                return {"available": True, "backend": "nvidia-nvml", "devices": devices}
            finally:
                pynvml.nvmlShutdown()
        except Exception as e:
            # NVML 装了但底层库不可用（macOS / 无 NVIDIA 显卡的 Linux 上 pynvml 包存在
            # 但 `NVML Shared Library Not Found`，**属必然常态**，非 NVIDIA 平台正常如此）
            # 或驱动未就绪。此时继续降级即可，不必告警——否则秒级轮询会刷爆日志。
            logger.debug("NVML 不可用（无 NVIDIA 显卡或驱动未就绪），降级: %s", e)

    # 2) CUDA via torch（显存分配量，无利用率）
    try:
        import torch

        if getattr(torch, "cuda", None) is not None and torch.cuda.is_available():
            devices = []
            for i in range(torch.cuda.device_count()):
                props = torch.cuda.get_device_properties(i)
                devices.append({
                    "index": i,
                    "name": props.name,
                    "memory_used_bytes": int(torch.cuda.memory_allocated(i)),
                    "memory_total_bytes": int(props.total_memory),
                    "utilization_percent": None,
                })
            return {"available": True, "backend": "cuda-torch", "devices": devices}
    except ModuleNotFoundError:
        # torch 未装 / CUDA 后端缺失：正常降级（macOS 必然走这里）
        logger.debug("torch 不可用，跳过 CUDA GPU 探测")
    except Exception as e:
        # 非 NVIDIA 平台上 torch.cuda 不可用属常态（如 macOS）；仅在 torch 存在却
        # 抛异常时打印 debug，避免秒级轮询刷屏。
        logger.debug("CUDA 探测不可用，降级到 MPS/无 GPU: %s", e)

    # 3) Apple Silicon MPS（仅能确认存在，无法读取显存/利用率）
    try:
        import torch

        mps = getattr(torch.backends, "mps", None)
        if mps is not None and mps.is_available():
            return {"available": True, "backend": "mps-apple", "devices": [{
                "index": 0,
                "name": "Apple Silicon GPU",
                "memory_used_bytes": None,
                "memory_total_bytes": None,
                "utilization_percent": None,
            }]}
    except ModuleNotFoundError:
        logger.debug("torch 未安装，无 MPS GPU")
    except Exception as e:
        logger.debug("MPS 探测失败，按无 GPU 处理: %s", e)

    return {"available": False, "backend": "none", "devices": [],
            "reason": "未检测到可用 GPU 库（pynvml / CUDA / MPS 均不可用）"}


def _collect_system() -> dict[str, Any]:
    """系统级 CPU / 内存 + 当前进程资源。"""
    import psutil

    vm = psutil.virtual_memory()
    return {
        "cpu_percent": round(psutil.cpu_percent(interval=0.2), 1),
        "cpu_count_logical": psutil.cpu_count(logical=True) or 0,
        "cpu_count_physical": psutil.cpu_count(logical=False) or 0,
        "memory": {
            "percent": round(vm.percent, 1),
            "used_bytes": int(vm.used),
            "available_bytes": int(vm.available),
            "total_bytes": int(vm.total),
        },
        "process": _collect_process(),
    }


@router.get("/api/models/status")
async def models_status():
    """本地重排 + 嵌入 + 语音转写模型状态与实时资源占用快照。"""
    try:
        embedding = await run_in_threadpool(_collect_embedding)
        rerank = await run_in_threadpool(_collect_rerank)
        asr = await run_in_threadpool(collect_asr_status)
        system = await run_in_threadpool(_collect_system)
        system["gpu"] = await run_in_threadpool(_collect_gpu)
        return {
            "timestamp": int(time.time() * 1000),
            "embedding": embedding,
            "rerank": rerank,
            "asr": asr,
            "system": system,
        }
    except Exception as e:  # noqa: BLE001
        logger.error("模型状态API错误: %s", e, exc_info=True)
        from fastapi import HTTPException

        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post("/api/asr/test")
async def asr_test(request: Request, file: UploadFile = File(...)):
    """在线试转写：上传一段音频（≤10MB），返回 TinyASR 转写文本与耗时。

    模型状态页「试转写」按钮的后端。复用 ``src.asr.tinyasr.transcribe_voice_file``，
    与真实语音消息走同一条 ffmpeg + tinyasr-cli 链路；临时文件用完即删。
    """
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            # multipart 外壳有几十 KB 开销，留 64KB 余量，真正体积由下方读取后精确判断
            if int(content_length) > ASR_MAX_UPLOAD_BYTES + 64 * 1024:
                return JSONResponse(
                    status_code=413,
                    content={"success": False, "error": "音频文件过大（最大 10MB）"},
                )
        except ValueError:
            pass

    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in _ASR_AUDIO_EXTS:
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "error": f"不支持的音频格式: {suffix or '未知'}"
                         f"（支持 {', '.join(sorted(_ASR_AUDIO_EXTS))}）",
            },
        )

    contents = await file.read(ASR_MAX_UPLOAD_BYTES + 1)
    if len(contents) > ASR_MAX_UPLOAD_BYTES:
        return JSONResponse(
            status_code=413,
            content={"success": False, "error": "音频文件过大（最大 10MB）"},
        )
    if not contents:
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": "音频文件为空"},
        )

    def _work() -> dict[str, Any]:
        from src.asr.tinyasr import check_environment, transcribe_voice_file

        poller, _cfg = _get_asr_poller_cfg()
        model_dir = getattr(poller, "voice_asr_model_dir", "") or None
        cli_path = getattr(poller, "voice_asr_cli_path", "") or ""
        lang = getattr(poller, "voice_asr_lang", "zh") or "zh"
        timeout = float(getattr(poller, "voice_asr_timeout_seconds", 60) or 60)

        env = check_environment(model_dir, cli_path)
        if not env["ready"]:
            missing = "、".join(env["missing"]) or "依赖"
            return {
                "success": False,
                "error": f"语音转写尚未就绪（缺少 {missing}），请在服务器运行 {ASR_INSTALL_HINT}",
            }

        tmp_path = ""
        try:
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
                tmp.write(contents)
                tmp_path = tmp.name
            started = time.monotonic()
            text = transcribe_voice_file(
                tmp_path, lang=lang, model_dir=model_dir,
                cli_path=cli_path, timeout=timeout,
            )
            elapsed_ms = int((time.monotonic() - started) * 1000)
        finally:
            if tmp_path:
                Path(tmp_path).unlink(missing_ok=True)
        return {
            "success": True,
            "text": text,
            "elapsed_ms": elapsed_ms,
            "bytes": len(contents),
            "filename": file.filename or "",
        }

    try:
        return await run_in_threadpool(_work)
    except (OSError, RuntimeError, ValueError) as e:
        logger.warning("在线试转写失败: %s", e)
        # 不把异常原文回显给前端（可能含内部路径 / CLI 报错细节），详情只落服务端日志
        return {
            "success": False,
            "error": "转写失败，请确认音频文件可正常播放，或稍后重试（详情见服务端日志）",
        }
