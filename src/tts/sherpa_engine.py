"""本地语音合成：sherpa-onnx + Matcha zh-baker（中文，CPU 可实时合成）。

选型说明：
- 运行时 sherpa-onnx（Apache-2.0，ONNX Runtime CPU 推理，无云端依赖、无按量计费）。
- 模型 matcha-icefall-zh-baker（单说话人女声）+ vocos-22khz-univ 声码器，
  合计约 123 MiB；实测 RTF 远小于 1（CPU 可实时合成）。
- 模型文件不进 git：由 ``scripts/setup_tts.sh`` 下载到 ``data/models/tts/``
  （``data/`` 整体已 gitignore）。

本模块只负责「文本 → wav 路径 + 时长」，不做文本清洗（见 ``text.py``）与
格式转码（见 ``audio.py``）。sherpa-onnx 导入失败 / 模型缺失均抛
``TtsUnavailableError``，由调用方降级为文字回复。
"""
from __future__ import annotations

import array
import logging
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as _FutureTimeout
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.paths import get_app_root

logger = logging.getLogger(__name__)

DEFAULT_MODEL_DIR = "data/models/tts"
MATCHA_SUBDIR = "matcha-icefall-zh-baker"
ACOUSTIC_MODEL_NAME = "model-steps-3.onnx"
VOCODER_NAME = "vocos-22khz-univ.onnx"
DEFAULT_THREADS = 2


class TtsUnavailableError(RuntimeError):
    """TTS 运行环境（sherpa-onnx / 模型文件）未就绪。"""


class TtsSynthesisError(RuntimeError):
    """合成过程失败（生成异常 / 超时 / 输出为空）。"""


@dataclass
class SynthesizedAudio:
    """一段合成结果：wav 路径 + 采样率 + 真实时长（毫秒）。"""

    wav_path: str
    sample_rate: int
    duration_ms: int


def default_model_dir() -> Path:
    return get_app_root() / DEFAULT_MODEL_DIR


def _resolve_paths(model_dir: str | Path | None = None,
                   vocoder_path: str | Path = "") -> dict[str, Path]:
    """解析模型文件路径。

    ``model_dir`` 既可以是包含 ``matcha-icefall-zh-baker/`` 的根目录
    （默认 ``data/models/tts``），也可以直接指向 ``matcha-icefall-zh-baker``
    子目录（自动识别其中的 ``model-steps-3.onnx``）。
    """
    base = Path(model_dir).expanduser() if model_dir else default_model_dir()
    if (base / ACOUSTIC_MODEL_NAME).is_file() or base.name == MATCHA_SUBDIR:
        mdir = base
        root = base.parent
    else:
        mdir = base / MATCHA_SUBDIR
        root = base
    vocoder = Path(vocoder_path).expanduser() if vocoder_path else root / VOCODER_NAME
    return {
        "root": base,
        "model_dir": mdir,
        "acoustic_model": mdir / ACOUSTIC_MODEL_NAME,
        "vocoder": vocoder,
        "lexicon": mdir / "lexicon.txt",
        "tokens": mdir / "tokens.txt",
        "dict_dir": mdir / "dict",
        "rule_fsts": mdir,  # phone.fst / date.fst / number.fst 从该目录按需拼
    }


def _rule_fsts(mdir: Path) -> str:
    names = ("phone.fst", "date.fst", "number.fst")
    paths = [str(mdir / n) for n in names if (mdir / n).is_file()]
    return ",".join(paths)


def check_environment(
    model_dir: str | Path | None = None,
    vocoder_path: str | Path = "",
) -> dict:
    """只读体检：sherpa-onnx 可导入 + 模型文件齐备。不抛异常、不联网。"""
    p = _resolve_paths(model_dir, vocoder_path)
    try:
        import sherpa_onnx  # noqa: F401
        sherpa_ok = True
    except (ImportError, OSError) as e:  # 缺包 / .so 缺动态库，一律视为不可用
        logger.debug("sherpa-onnx 导入失败: %s", e)
        sherpa_ok = False
    checks = {
        "sherpa_onnx": sherpa_ok,
        "acoustic_model": p["acoustic_model"].is_file(),
        "vocoder": p["vocoder"].is_file(),
        "lexicon": p["lexicon"].is_file(),
        "tokens": p["tokens"].is_file(),
        "dict_dir": p["dict_dir"].is_dir(),
    }
    missing = [k for k, ok in checks.items() if not ok]
    size_bytes = 0
    for key in ("acoustic_model", "vocoder", "lexicon", "tokens"):
        try:
            f = p[key]
            if f.is_file():
                size_bytes += f.stat().st_size
        except OSError:
            pass
    return {
        "ready": not missing,
        "checks": checks,
        "missing": missing,
        "model_dir": str(p["model_dir"]),
        "vocoder": str(p["vocoder"]),
        "size_bytes": size_bytes,
    }


def is_tts_ready(model_dir: str | Path | None = None,
                 vocoder_path: str | Path = "") -> bool:
    return bool(check_environment(model_dir, vocoder_path)["ready"])


# ------------------------------------------------------------------ 引擎缓存
_ENGINE_LOCK = threading.Lock()
_ENGINE_CACHE: dict[tuple, Any] = {}
_GEN_LOCK = threading.Lock()
_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="linkora-tts")


def _get_engine(paths: dict[str, Path], threads: int) -> Any:
    import sherpa_onnx

    key = (
        str(paths["acoustic_model"]),
        str(paths["vocoder"]),
        str(paths["lexicon"]),
        str(paths["tokens"]),
        str(paths["dict_dir"]),
        threads,
    )
    with _ENGINE_LOCK:
        engine = _ENGINE_CACHE.get(key)
        if engine is not None:
            return engine
        model_cfg = sherpa_onnx.OfflineTtsModelConfig(
            matcha=sherpa_onnx.OfflineTtsMatchaModelConfig(
                acoustic_model=str(paths["acoustic_model"]),
                vocoder=str(paths["vocoder"]),
                lexicon=str(paths["lexicon"]),
                tokens=str(paths["tokens"]),
                dict_dir=str(paths["dict_dir"]),
            ),
            provider="cpu",
            num_threads=threads,
            debug=False,
        )
        cfg = sherpa_onnx.OfflineTtsConfig(
            model=model_cfg,
            rule_fsts=_rule_fsts(paths["model_dir"]),
            max_num_sentences=1,
        )
        engine = sherpa_onnx.OfflineTts(cfg)
        _ENGINE_CACHE[key] = engine
        return engine


def _write_wav(path: Path, samples: list[float], sample_rate: int) -> int:
    """把 [-1, 1] 浮点采样写成 16-bit 单声道 PCM wav，返回采样点数。"""
    pcm = array.array("h", (int(max(-1.0, min(1.0, s)) * 32767) for s in samples))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())
    return len(samples)


def synthesize_to_wav(
    text: str,
    output_wav_path: str | Path,
    *,
    model_dir: str | Path | None = None,
    vocoder_path: str | Path = "",
    speaker_id: int = 0,
    speed: float = 1.0,
    threads: int = DEFAULT_THREADS,
    timeout: float = 60.0,
) -> SynthesizedAudio:
    """把一段纯文本合成为 wav 文件，返回路径 + 真实时长（毫秒）。

    Args:
        text: 已清洗的待朗读文本；空文本抛 ValueError。
        output_wav_path: 输出 wav 路径（父目录不存在时自动创建）。
        model_dir / vocoder_path: 默认 ``data/models/tts`` 与其中声码器。
        speaker_id: 说话人 ID（Matcha zh-baker 仅 0）。
        speed: 语速倍率，必须 > 0。
        threads: ONNX Runtime CPU 线程数。
        timeout: 合成超时（秒），超时抛 ``TtsSynthesisError``。

    Raises:
        ValueError: 参数非法（空文本 / 语速 ≤ 0）。
        TtsUnavailableError: sherpa-onnx 缺失或模型文件不齐。
        TtsSynthesisError: 生成失败 / 超时 / 输出为空。
    """
    if not text or not text.strip():
        raise ValueError("TTS 输入文本为空")
    if speed <= 0:
        raise ValueError(f"voice_tts_speed 必须大于 0: {speed}")

    env = check_environment(model_dir, vocoder_path)
    if not env["ready"]:
        raise TtsUnavailableError(
            f"TTS 环境未就绪（缺少: {', '.join(env['missing'])}；运行 scripts/setup_tts.sh 安装）"
        )
    paths = _resolve_paths(model_dir, vocoder_path)

    def _run() -> tuple[list[float], int]:
        with _GEN_LOCK:
            engine = _get_engine(paths, max(1, threads))
            audio = engine.generate(text, sid=speaker_id, speed=float(speed))
            return list(audio.samples), int(audio.sample_rate)

    try:
        samples, rate = _EXECUTOR.submit(_run).result(timeout=timeout)
    except _FutureTimeout as e:
        raise TtsSynthesisError(f"TTS 合成超时（>{timeout}s）") from e
    except (TtsSynthesisError, TtsUnavailableError, ValueError):
        raise
    except (RuntimeError, OSError, TypeError) as e:
        raise TtsSynthesisError(f"TTS 合成失败: {e}") from e
    if not samples or rate <= 0:
        raise TtsSynthesisError("TTS 合成输出为空")

    out = Path(output_wav_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    n = _write_wav(out, samples, rate)
    duration_ms = int(round(n * 1000 / rate))
    return SynthesizedAudio(wav_path=str(out), sample_rate=rate, duration_ms=duration_ms)


def clear_engine_cache() -> None:
    """清空已加载的 TTS 引擎（测试 / 热更新模型后使用）。"""
    with _ENGINE_LOCK:
        _ENGINE_CACHE.clear()


def now_ms() -> int:
    """单调时间毫秒（用于耗时日志）。"""
    return int(time.perf_counter() * 1000)
