"""音频转码与时长探测测试（依赖本机 ffmpeg/ffprobe）。"""
from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

import pytest

from src.tts import audio as audio_mod


def _write_test_wav(path: Path, seconds: float = 1.0, rate: int = 22050) -> Path:
    n = int(seconds * rate)
    frames = bytearray()
    for i in range(n):
        v = int(12000 * math.sin(2 * math.pi * 440 * i / rate))
        frames += struct.pack("<h", v)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(bytes(frames))
    return path


needs_ffmpeg = pytest.mark.skipif(
    not audio_mod.check_audio_tools()["ready"], reason="本机缺少 ffmpeg/ffprobe"
)


@needs_ffmpeg
def test_wav_to_ogg_opus_and_probe_duration(tmp_path):
    wav = _write_test_wav(tmp_path / "a.wav", seconds=1.2)
    ogg = tmp_path / "a.ogg"
    out = audio_mod.wav_to_ogg_opus(wav, ogg)
    assert out == str(ogg)
    assert ogg.is_file() and ogg.stat().st_size > 0
    # Ogg 魔数
    assert ogg.read_bytes()[:4] == b"OggS"
    duration = audio_mod.probe_duration_ms(ogg)
    # Opus 编码有帧对齐/尾部填充，允许 ±150ms
    assert abs(duration - 1200) <= 150, f"ffprobe duration={duration}ms"


def test_missing_ffmpeg_raises_clear_error(tmp_path, monkeypatch):
    wav = _write_test_wav(tmp_path / "a.wav", seconds=0.2)
    monkeypatch.setattr(audio_mod.shutil, "which", lambda name: None)
    with pytest.raises(audio_mod.AudioToolMissingError):
        audio_mod.wav_to_ogg_opus(wav, tmp_path / "a.ogg")
    with pytest.raises(audio_mod.AudioToolMissingError):
        audio_mod.probe_duration_ms(tmp_path / "a.wav")
    assert audio_mod.check_audio_tools()["ready"] is False


def test_convert_missing_source_raises(tmp_path):
    with pytest.raises(audio_mod.AudioConversionError):
        audio_mod.wav_to_ogg_opus(tmp_path / "missing.wav", tmp_path / "x.ogg")
