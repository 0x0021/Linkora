"""音频转码与时长探测：wav → ogg(Opus 单声道) → ffprobe 读取真实时长。

输出 Ogg Opus（24 kHz、48 kbps、audio 模式）：

- 模型原生 22.05 / 44.1 kHz 输出，压低到 16 kHz 会把高频空气感削掉、发闷，
  接收方拿到的是音频文件（不受语音气泡时长/码率限制），保留 24 kHz / 48 kbps；
- ``-application voip`` 会启用语音通话降噪/压缩参数、听感发干，改为 ``audio``；
- 统一过 ``highpass=70`` 去低频轰隆 + ``loudnorm`` 把响度拉到 -16 LUFS，
  修复模型原始输出偏小声、忽大忽小的问题。

ffmpeg / ffprobe 缺失时抛 ``AudioToolMissingError``，由上层降级为文字回复。
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_OUTPUT_SAMPLE_RATE = 24000
DEFAULT_OPUS_BITRATE = "48k"
# 响度规整链：切 70Hz 以下低频 + EBU R128 响度拉到 -16 LUFS / 峰值 -1.5 dBTP
DEFAULT_AUDIO_FILTER = "highpass=f=70,loudnorm=I=-16:TP=-1.5:LRA=11"
DEFAULT_CONVERT_TIMEOUT = 60.0


class AudioToolMissingError(RuntimeError):
    """ffmpeg / ffprobe 不可用。"""


class AudioConversionError(RuntimeError):
    """转码或时长探测失败。"""


def check_audio_tools() -> dict:
    """探测 ffmpeg / ffprobe 是否可用（只读）。"""
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    return {
        "ready": bool(ffmpeg and ffprobe),
        "ffmpeg": ffmpeg or "",
        "ffprobe": ffprobe or "",
        "missing": [n for n, p in (("ffmpeg", ffmpeg), ("ffprobe", ffprobe)) if not p],
    }


def wav_to_ogg_opus(
    wav_path: str | Path,
    ogg_path: str | Path,
    *,
    sample_rate: int = DEFAULT_OUTPUT_SAMPLE_RATE,
    bitrate: str = DEFAULT_OPUS_BITRATE,
    audio_filter: str = DEFAULT_AUDIO_FILTER,
    timeout: float = DEFAULT_CONVERT_TIMEOUT,
) -> str:
    """用 ffmpeg 把 wav 转成 Ogg Opus 单声道（默认 24 kHz / 48 kbps + 响度规整）。

    Raises:
        AudioToolMissingError: 未安装 ffmpeg。
        AudioConversionError: ffmpeg 退出码非 0 / 超时 / 输出文件为空。
    """
    src = Path(wav_path)
    dst = Path(ogg_path)
    if not src.is_file():
        raise AudioConversionError(f"源 wav 不存在: {src}")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise AudioToolMissingError(
            "未检测到 ffmpeg，无法转换为钉钉语音所需的 ogg/opus（请安装 ffmpeg 后重试）"
        )
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-i", str(src),
        "-vn", "-ac", "1",
        "-ar", str(int(sample_rate > 0 and sample_rate or DEFAULT_OUTPUT_SAMPLE_RATE)),
    ]
    if audio_filter:
        cmd.extend(["-af", audio_filter])
    cmd.extend([
        "-c:a", "libopus", "-b:a", bitrate, "-application", "audio",
        "-f", "ogg", str(dst),
    ])
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as e:
        raise AudioConversionError(f"ffmpeg 转码超时（>{timeout}s）") from e
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", "replace").strip()[:200]
        raise AudioConversionError(f"ffmpeg 转码失败: {stderr}")
    if not dst.is_file() or dst.stat().st_size == 0:
        raise AudioConversionError(f"ffmpeg 转码产物为空: {dst}")
    return str(dst)


def probe_duration_ms(path: str | Path, *, timeout: float = 15.0) -> int:
    """用 ffprobe 读取音频真实时长（毫秒）；失败抛 ``AudioConversionError``。"""
    src = Path(path)
    if not src.is_file():
        raise AudioConversionError(f"音频文件不存在: {src}")
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise AudioToolMissingError(
            "未检测到 ffprobe，无法读取语音时长（请安装 ffmpeg/ffprobe 后重试）"
        )
    cmd = [
        ffprobe, "-v", "error", "-show_entries", "format=duration",
        "-of", "json", str(src),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as e:
        raise AudioConversionError(f"ffprobe 超时（>{timeout}s）") from e
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", "replace").strip()[:200]
        raise AudioConversionError(f"ffprobe 读取时长失败: {stderr}")
    try:
        data = json.loads(proc.stdout.decode("utf-8", "replace"))
        duration = float((data.get("format") or {}).get("duration") or 0)
    except (ValueError, TypeError, AttributeError) as e:
        raise AudioConversionError(f"ffprobe 输出无法解析: {e}") from e
    if duration <= 0:
        raise AudioConversionError(f"ffprobe 返回时长非法: {duration}")
    return int(round(duration * 1000))
