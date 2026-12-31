"""本地语音转写：ffmpeg 解码 → 16 kHz 单声道 f32 PCM → tinyasr-cli。

TinyASR（https://github.com/dkaraush/tinyasr，Apache-2.0）是 30–38 MiB 级 INT4
Zipformer 模型，中文简体 FLEURS WER 10.0 / Common Voice 17 WER 13.1，纯本地推理、
无需联网，适合钉钉 AMR / 飞书 OPUS 等同事语音消息的实时转写。

二进制与模型文件由 ``scripts/setup_tinyasr.sh`` 准备在 ``data/models/tinyasr/``
（已 gitignore，不进仓库）：
  - ``tinyasr-cli``（由 ``scripts/tinyasr-cli`` 编译）
  - ``zh.tzf`` / ``silero_vad.onnx`` / ``tinypar.tpar``（解压自 .gz）

本模块不负责下载或编译；缺失时抛异常，由调用方 fail-soft 降级（不阻断收消息）。
"""
from __future__ import annotations

import logging
import re
import shutil
import subprocess
from pathlib import Path

from src.paths import get_app_root

logger = logging.getLogger(__name__)

DEFAULT_MODEL_DIR = "data/models/tinyasr"
DEFAULT_CLI_NAME = "tinyasr-cli"
# 单段语音转写上限（秒）：IM 语音消息通常 < 60 s，钳制避免异常长文件吃满 CPU
MAX_AUDIO_SECONDS = 300
_LANG_RE = re.compile(r"^[A-Za-z0-9_-]{1,20}$")


def default_model_dir() -> Path:
    """TinyASR 模型/二进制默认目录（项目根/data/models/tinyasr）。"""
    return get_app_root() / DEFAULT_MODEL_DIR


def _resolve_paths(
    model_dir: str | Path | None = None,
    cli_path: str = "",
) -> tuple[Path, Path, Path, Path]:
    base = Path(model_dir).expanduser() if model_dir else default_model_dir()
    cli = Path(cli_path).expanduser() if cli_path else base / DEFAULT_CLI_NAME
    return base, cli, base / "zh.tzf", base / "silero_vad.onnx"


def check_environment(
    model_dir: str | Path | None = None,
    cli_path: str = "",
) -> dict:
    """体检转写依赖是否齐备（只读探测，不联网、不抛异常）。

    Returns:
        ``{"ready", "checks": {"ffmpeg", "cli", "model", "vad"},
        "missing": [...], "model_dir", "cli_path", "size_bytes"}``
    """
    base, cli, asr, vad = _resolve_paths(model_dir, cli_path)
    ffmpeg_ok = shutil.which("ffmpeg") is not None
    if "/" in str(cli):
        cli_ok = cli.is_file()
    else:
        cli_ok = shutil.which(str(cli)) is not None
    checks = {
        "ffmpeg": ffmpeg_ok,
        "cli": cli_ok,
        "model": asr.is_file(),
        "vad": vad.is_file(),
    }
    missing = [name for name, ok in checks.items() if not ok]
    size_bytes = 0
    for path in (asr, vad, base / "tinypar.tpar"):
        try:
            if path.is_file():
                size_bytes += path.stat().st_size
        except OSError:
            pass
    return {
        "ready": not missing,
        "checks": checks,
        "missing": missing,
        "model_dir": str(base),
        "cli_path": str(cli),
        "size_bytes": size_bytes,
    }


def is_tinyasr_ready(
    model_dir: str | Path | None = None,
    cli_path: str = "",
) -> bool:
    """检查转写所需的可执行文件、模型与 ffmpeg 是否齐备（不做网络/编译）。"""
    return bool(check_environment(model_dir, cli_path)["ready"])


def transcribe_voice_file(
    audio_path: str | Path,
    *,
    lang: str = "zh",
    model_dir: str | Path | None = None,
    cli_path: str = "",
    timeout: float = 60.0,
    threads: int = 2,
) -> str:
    """把本地音频文件转写成纯文本；任何失败均以异常抛出，由调用方降级。

    Args:
        audio_path: 本地音频路径（amr / mp3 / ogg / opus / wav / m4a 等 ffmpeg 可解码格式）。
        lang: 模型语言码，中文简体为 ``zh``。
        model_dir: 模型目录，默认 ``data/models/tinyasr``。
        cli_path: tinyasr-cli 可执行文件路径，默认 ``<model_dir>/tinyasr-cli``。
        timeout: 单步（ffmpeg / tinyasr-cli）超时秒数。
        threads: Rust 推理线程数。

    Returns:
        去首尾空白后的转写文本（无有效语音时为空串）。
    """
    path = Path(audio_path)
    if not path.is_file() or path.stat().st_size == 0:
        raise FileNotFoundError(f"音频文件不存在或为空: {path}")
    if not _LANG_RE.match(lang or ""):
        raise ValueError(f"非法 ASR 语言码: {lang!r}")

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise RuntimeError("ffmpeg 不可用，无法解码语音消息")

    base, cli, asr, vad = _resolve_paths(model_dir, cli_path)
    if not asr.is_file() or not vad.is_file():
        raise RuntimeError(f"TinyASR 模型未安装（运行 scripts/setup_tinyasr.sh）: {base}")
    if "/" in str(cli):
        if not cli.is_file():
            raise RuntimeError(f"tinyasr-cli 未安装（运行 scripts/setup_tinyasr.sh）: {cli}")
        cli_bin = str(cli)
    else:
        cli_bin = shutil.which(str(cli)) or ""
        if not cli_bin:
            raise RuntimeError(f"tinyasr-cli 不在 PATH 中: {cli}")

    # 任意格式 → 16 kHz 单声道 f32le PCM（TinyASR 唯一输入格式）
    try:
        dec = subprocess.run(
            [
                ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
                "-i", str(path), "-t", str(MAX_AUDIO_SECONDS),
                "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1",
            ],
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"ffmpeg 解码超时（>{timeout}s）") from e
    if dec.returncode != 0:
        raise RuntimeError(
            f"ffmpeg 解码失败: {dec.stderr.decode('utf-8', 'replace').strip()[:200]}"
        )
    if len(dec.stdout) < 4:
        return ""

    cmd = [
        cli_bin, "--model", str(asr), "--vad", str(vad),
        "--lang", lang, "--threads", str(max(1, threads)),
    ]
    para = base / "tinypar.tpar"
    if para.is_file():
        cmd += ["--para", str(para)]
    try:
        rec = subprocess.run(
            cmd,
            input=dec.stdout,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"tinyasr-cli 转写超时（>{timeout}s）") from e
    if rec.returncode != 0:
        raise RuntimeError(
            f"tinyasr-cli 失败: {rec.stderr.decode('utf-8', 'replace').strip()[:200]}"
        )
    return rec.stdout.decode("utf-8", "replace").strip()
