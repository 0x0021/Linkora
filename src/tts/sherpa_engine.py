"""本地语音合成：sherpa-onnx + 中文模型（CPU 实时合成，无云端依赖）。

支持两种模型（按目录内容自动识别，MeloTTS 优先）：

- ``vits-melo-tts-zh_en``（推荐）：MeloTTS VITS 中英双语模型（MIT 许可），
  单说话人女声，44.1 kHz 输出，英文 / 缩写 / 数字按自然读法念，标点停顿更自然。
  CPU 上 RTF 约 0.4（4 核），约 190 MiB。
- ``matcha-icefall-zh-baker``（旧模型，保留兼容）：Matcha + vocos 声码器，
  纯中文词表（英文要拆字母读），22.05 kHz 输出，约 123 MiB；
  训练数据仅限非商业用途。

模型文件不进 git：由 ``scripts/setup_tts.sh`` 下载到 ``data/models/tts/``
（``data/`` 整体已 gitignore）。``voice_tts_model_dir`` 可以指向默认根目录
（自动挑已安装的模型）、也可以直接指向某个模型子目录。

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
ENGINE_MELO = "melo"
ENGINE_MATCHA = "matcha"
MATCHA_SUBDIR = "matcha-icefall-zh-baker"
MELO_SUBDIR = "vits-melo-tts-zh_en"
ACOUSTIC_MODEL_NAME = "model-steps-3.onnx"
MELO_MODEL_NAME = "model.onnx"
VOCODER_NAME = "vocos-22khz-univ.onnx"
DEFAULT_THREADS = 4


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


def _detect_engine(base: Path) -> str:
    """按目录内容判断模型类型：MeloTTS 优先，其次 Matcha，默认 Matcha（便于报缺文件）。"""
    if (base / MELO_MODEL_NAME).is_file() or base.name == MELO_SUBDIR:
        return ENGINE_MELO
    if (base / ACOUSTIC_MODEL_NAME).is_file() or base.name == MATCHA_SUBDIR:
        return ENGINE_MATCHA
    if (base / MELO_SUBDIR / MELO_MODEL_NAME).is_file():
        return ENGINE_MELO
    if (base / MATCHA_SUBDIR / ACOUSTIC_MODEL_NAME).is_file():
        return ENGINE_MATCHA
    return ENGINE_MATCHA


def _resolve_paths(model_dir: str | Path | None = None,
                   vocoder_path: str | Path = "") -> dict[str, Any]:
    """解析模型文件路径与引擎类型。

    ``model_dir`` 既可以是包含模型子目录的根目录（默认 ``data/models/tts``），
    也可以直接指向 ``vits-melo-tts-zh_en`` / ``matcha-icefall-zh-baker`` 子目录。
    """
    base = Path(model_dir).expanduser() if model_dir else default_model_dir()
    engine = _detect_engine(base)
    direct = (
        (base / MELO_MODEL_NAME).is_file()
        or (base / ACOUSTIC_MODEL_NAME).is_file()
        or base.name in (MELO_SUBDIR, MATCHA_SUBDIR)
    )
    if direct:
        mdir = base
        root = base.parent
    else:
        mdir = base / (MELO_SUBDIR if engine == ENGINE_MELO else MATCHA_SUBDIR)
        root = base
    if engine == ENGINE_MELO:
        acoustic = mdir / MELO_MODEL_NAME
        # MeloTTS 自带声码器（model.onnx 内），无需单独声码器文件
        vocoder = Path(vocoder_path).expanduser() if vocoder_path else acoustic
    else:
        acoustic = mdir / ACOUSTIC_MODEL_NAME
        vocoder = Path(vocoder_path).expanduser() if vocoder_path else root / VOCODER_NAME
    return {
        "engine": engine,
        "root": base,
        "model_dir": mdir,
        "acoustic_model": acoustic,
        "vocoder": vocoder,
        "lexicon": mdir / "lexicon.txt",
        "tokens": mdir / "tokens.txt",
        "dict_dir": mdir / "dict",
    }


def _rule_fsts(mdir: Path, engine: str) -> str:
    names: tuple[str, ...] = ("phone.fst", "date.fst", "number.fst")
    if engine == ENGINE_MELO:
        names = (*names, "new_heteronym.fst")
    paths = [str(mdir / n) for n in names if (mdir / n).is_file()]
    return ",".join(paths)


def engine_kind(model_dir: str | Path | None = None,
                vocoder_path: str | Path = "") -> str:
    """当前会使用的模型类型（``melo`` / ``matcha``），供文本清洗与日志使用。"""
    p = _resolve_paths(model_dir, vocoder_path)
    return str(p["engine"])


def engine_reads_english(model_dir: str | Path | None = None,
                         vocoder_path: str | Path = "") -> bool:
    """模型是否能自然朗读英文（MeloTTS 支持；Matcha 纯中文词表会 OOV 丢词）。"""
    return engine_kind(model_dir, vocoder_path) == ENGINE_MELO


def check_environment(
    model_dir: str | Path | None = None,
    vocoder_path: str | Path = "",
) -> dict:
    """只读体检：sherpa-onnx 可导入 + 模型文件齐备。不抛异常、不联网。"""
    p = _resolve_paths(model_dir, vocoder_path)
    engine = str(p["engine"])
    try:
        import sherpa_onnx  # noqa: F401
        sherpa_ok = True
    except (ImportError, OSError) as e:  # 缺包 / .so 缺动态库，一律视为不可用
        logger.debug("sherpa-onnx 导入失败: %s", e)
        sherpa_ok = False
    checks = {
        "sherpa_onnx": sherpa_ok,
        "model": Path(p["acoustic_model"]).is_file(),
        "lexicon": Path(p["lexicon"]).is_file(),
        "tokens": Path(p["tokens"]).is_file(),
        "dict_dir": Path(p["dict_dir"]).is_dir(),
    }
    size_keys = ["acoustic_model", "lexicon", "tokens"]
    if engine == ENGINE_MATCHA:
        checks["vocoder"] = Path(p["vocoder"]).is_file()
        size_keys.append("vocoder")
    missing = [k for k, ok in checks.items() if not ok]
    size_bytes = 0
    for key in size_keys:
        try:
            f = Path(p[key])
            if f.is_file():
                size_bytes += f.stat().st_size
        except OSError:
            pass
    return {
        "ready": not missing,
        "engine": engine,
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


def _get_engine(paths: dict[str, Any], threads: int) -> Any:
    import sherpa_onnx

    engine_name = str(paths["engine"])
    key = (
        engine_name,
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
        if engine_name == ENGINE_MELO:
            model_cfg = sherpa_onnx.OfflineTtsModelConfig(
                vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                    model=str(paths["acoustic_model"]),
                    lexicon=str(paths["lexicon"]),
                    tokens=str(paths["tokens"]),
                    dict_dir=str(paths["dict_dir"]),
                ),
                provider="cpu",
                num_threads=threads,
                debug=False,
            )
        else:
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
            rule_fsts=_rule_fsts(Path(paths["model_dir"]), engine_name),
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
        model_dir / vocoder_path: 默认 ``data/models/tts``；vocoder 仅 Matcha 需要。
        speaker_id: 说话人 ID（当前两个模型均为单说话人，传 0）。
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
