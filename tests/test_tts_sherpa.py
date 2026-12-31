"""本地 TTS 真实合成测试（需要本机已运行 scripts/setup_tts.sh 准备好模型）。"""
from __future__ import annotations

import math
import wave

import pytest

from src.tts.audio import check_audio_tools, probe_duration_ms, wav_to_ogg_opus
from src.tts.sherpa_engine import (
    check_environment,
    engine_kind,
    is_tts_ready,
    synthesize_to_wav,
)

_READY = is_tts_ready()
pytestmark = pytest.mark.skipif(
    not _READY,
    reason="本地 TTS 环境未就绪（先运行 bash scripts/setup_tts.sh）",
)


def test_synthesize_chinese_wav_and_duration(tmp_path):
    text = "你好，这是本地语音合成测试。"
    out = tmp_path / "hello.wav"
    audio = synthesize_to_wav(text, out, timeout=120)
    assert out.is_file() and out.stat().st_size > 10000
    expected_rate = 44100 if engine_kind() == "melo" else 22050
    assert audio.sample_rate == expected_rate
    assert audio.duration_ms > 800  # 十个字以上至少 1 秒左右
    with wave.open(str(out), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == expected_rate
        frames = wf.getnframes()
    expected_ms = int(round(frames * 1000 / expected_rate))
    assert abs(audio.duration_ms - expected_ms) <= 2

    # 输出波形不能是静音
    raw = out.read_bytes()[44:]
    samples = [int.from_bytes(raw[i:i + 2], "little", signed=True)
               for i in range(0, min(len(raw), 40000), 2)]
    rms = math.sqrt(sum(s * s for s in samples) / max(1, len(samples)))
    assert rms > 200, f"合成音频近乎静音 rms={rms}"


def test_environment_check_reports_ready():
    env = check_environment()
    assert env["ready"] is True
    assert env["missing"] == []
    assert env["size_bytes"] > 100_000_000


def test_empty_text_rejected(tmp_path):
    with pytest.raises(ValueError):
        synthesize_to_wav("   ", tmp_path / "x.wav")


def test_synthesize_and_convert_ogg_matches_duration(tmp_path):
    if not check_audio_tools()["ready"]:
        pytest.skip("缺少 ffmpeg/ffprobe")
    wav = tmp_path / "a.wav"
    ogg = tmp_path / "a.ogg"
    audio = synthesize_to_wav("今天天气不错，适合出门走走。", wav, timeout=120)
    wav_to_ogg_opus(wav, ogg)
    assert ogg.read_bytes()[:4] == b"OggS"
    ogg_ms = probe_duration_ms(ogg)
    assert ogg_ms > 0
    # Opus 编码边界填充 + 容器取整，允许 ±250ms
    assert abs(ogg_ms - audio.duration_ms) <= 250, (ogg_ms, audio.duration_ms)
