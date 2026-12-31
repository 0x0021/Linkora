"""TinyASR 本地语音转写接入测试。

覆盖：
- 配置默认值与 skip 类型联动（voice_asr_enabled 时 voice 不跳过）；
- 入站解析：语音下载成功后注入 [语音转写]，失败标记 voice_asr_failed；
- 入站闸门：转写成功送达、转写失败/功能关闭静默跳过；
- ffmpeg → 16 kHz f32le PCM → tinyasr-cli 的装配与超时/异常降级。
"""
from __future__ import annotations

import subprocess
import types
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.asr import tinyasr
from src.config import PollerConfig
from src.models import Message
from src.poller import MessagePoller
from src.poller_core_parse import ParseMixin
from src.platform.runtime_inbound import InboundMixin


def _make_msg(msg_type: str = "voice", content: str = "", voice_asr_failed: bool = False) -> Message:
    return Message(
        msg_id="m1", chat_id="cid1", chat_type="single", chat_name="会话",
        sender_id="u1", sender_name="某同事", content=content,
        msg_type=msg_type, timestamp=datetime(2026, 12, 30, 10, 0, 0),
        voice_asr_failed=voice_asr_failed,
    )


def _make_voice_raw() -> dict:
    return {
        "openMessageId": "om_voice_1",
        "sender": "某同事",
        "senderOpenDingTalkId": "ou_1",
        "msgType": "voice",
        "content": "[语音消息](mediaId=@lR_testmedia) 注意：如需下载使用dws chat message download-media命令下载",
        "createTime": "2026-12-30 10:00:00",
    }


class _VoicePoller(ParseMixin):
    def __init__(self, voice_asr_enabled: bool = True):
        self.config = types.SimpleNamespace(
            skip_msg_types=["system", "app", "file", "call", "read_receipt", "voice", "video"],
            graceful_fallback_msg_types=[],
            image_ocr_enabled=True,
            image_temp_dir="/tmp",
            voice_asr_enabled=voice_asr_enabled,
            voice_asr_lang="zh",
            voice_asr_timeout_seconds=60,
            voice_asr_model_dir="",
            voice_asr_cli_path="",
        )
        self._skip_ocr = False
        self.current_user_id = ""
        self.current_user_user_id = ""
        self.current_user_name = ""
        self.dws = MagicMock()


def test_config_defaults_and_effective_skip():
    cfg = PollerConfig()
    assert cfg.voice_asr_enabled is True
    assert cfg.voice_asr_lang == "zh"
    assert "voice" in cfg.skip_msg_types  # 历史默认保留，由 voice_asr_enabled 控制是否剔除

    p = MessagePoller.__new__(MessagePoller)
    p.config = cfg
    assert "voice" not in p._effective_skip_types()
    assert "video" in p._effective_skip_types()

    cfg.voice_asr_enabled = False
    assert "voice" in p._effective_skip_types()


def test_voice_asr_success_injects_transcript():
    p = _VoicePoller()
    with patch.object(p, "_download_received_file", return_value=("/tmp/voice.amr", "voice.amr")), \
         patch("src.asr.tinyasr.transcribe_voice_file", return_value="明天下午三点开会，请把方案发我。") as tr:
        msg = p._raw_to_message(_make_voice_raw(), "cid1", "single", "会话")
    tr.assert_called_once()
    assert "[语音转写] 明天下午三点开会，请把方案发我。" in msg.content
    assert "[本地文件] /tmp/voice.amr" in msg.content
    assert msg.voice_asr_failed is False


def test_voice_asr_failure_marks_message_and_keeps_local_path():
    p = _VoicePoller()
    with patch.object(p, "_download_received_file", return_value=("/tmp/voice.amr", "voice.amr")), \
         patch("src.asr.tinyasr.transcribe_voice_file", side_effect=RuntimeError("模型未安装")):
        msg = p._raw_to_message(_make_voice_raw(), "cid1", "single", "会话")
    assert "[语音转写]" not in msg.content
    assert "[本地文件] /tmp/voice.amr" in msg.content
    assert msg.voice_asr_failed is True


def test_voice_asr_download_failure_marks_message():
    p = _VoicePoller()
    with patch.object(p, "_download_received_file", return_value=("", "")):
        msg = p._raw_to_message(_make_voice_raw(), "cid1", "single", "会话")
    assert msg.voice_asr_failed is True


def test_voice_asr_disabled_does_not_call_transcriber():
    p = _VoicePoller(voice_asr_enabled=False)
    with patch.object(p, "_download_received_file", return_value=("/tmp/voice.amr", "voice.amr")), \
         patch("src.asr.tinyasr.transcribe_voice_file") as tr:
        msg = p._raw_to_message(_make_voice_raw(), "cid1", "single", "会话")
    tr.assert_not_called()
    assert msg.voice_asr_failed is False


def _make_inbound_bot(voice_asr_enabled: bool = True):
    bot = types.SimpleNamespace(
        config=types.SimpleNamespace(
            poller=types.SimpleNamespace(
                skip_msg_types=["system", "app", "file", "voice", "video"],
                graceful_fallback_msg_types=[],
                voice_asr_enabled=voice_asr_enabled,
                skip_notification_patterns=[],
                skip_notification_sender_ids=[],
            ),
        ),
        _is_message_from_self=MagicMock(return_value=False),
    )
    return bot


def test_inbound_skip_voice_transcript_ok():
    bot = _make_inbound_bot(True)
    assert InboundMixin._should_skip_inbound(
        bot, _make_msg("voice", "[语音转写] 请查收附件")
    ) is False


def test_inbound_skip_voice_transcript_failed():
    bot = _make_inbound_bot(True)
    assert InboundMixin._should_skip_inbound(
        bot, _make_msg("voice", "[语音消息](mediaId=@lR_x)", voice_asr_failed=True)
    ) is True


def test_inbound_skip_voice_when_asr_disabled():
    bot = _make_inbound_bot(False)
    assert InboundMixin._should_skip_inbound(bot, _make_msg("voice")) is True


def test_transcribe_voice_file_assembles_ffmpeg_and_cli(tmp_path: Path):
    audio = tmp_path / "voice.amr"
    audio.write_bytes(b"fake-amr")
    model_dir = tmp_path / "models"
    model_dir.mkdir()
    (model_dir / "zh.tzf").write_bytes(b"asr")
    (model_dir / "silero_vad.onnx").write_bytes(b"vad")
    (model_dir / "tinypar.tpar").write_bytes(b"para")
    cli = model_dir / "tinyasr-cli"
    cli.write_bytes(b"bin")

    pcm = b"\x00" * 64000  # 16000 f32 samples = 1 s
    dec = subprocess.CompletedProcess(args=[], returncode=0, stdout=pcm, stderr=b"")
    rec = subprocess.CompletedProcess(
        args=[], returncode=0, stdout="明天开会，请把方案发我。\n".encode("utf-8"), stderr=b""
    )
    with patch("src.asr.tinyasr.shutil.which", side_effect=lambda x: "/usr/bin/ffmpeg" if x == "ffmpeg" else None), \
         patch("src.asr.tinyasr.subprocess.run", side_effect=[dec, rec]) as run:
        out = tinyasr.transcribe_voice_file(audio, model_dir=model_dir)
    assert out == "明天开会，请把方案发我。"
    assert run.call_count == 2
    ff_cmd, cli_cmd = run.call_args_list[0].args[0], run.call_args_list[1].args[0]
    assert ff_cmd[:1] == ["/usr/bin/ffmpeg"]
    assert "-ar" in ff_cmd and "16000" in ff_cmd and "f32le" in ff_cmd
    assert cli_cmd[0] == str(cli)
    assert "--lang" in cli_cmd and "zh" in cli_cmd
    assert "--para" in cli_cmd


def test_transcribe_voice_file_missing_model_raises(tmp_path: Path):
    audio = tmp_path / "voice.amr"
    audio.write_bytes(b"fake")
    with patch("src.asr.tinyasr.shutil.which", return_value="/usr/bin/ffmpeg"):
        with pytest.raises(RuntimeError, match="模型未安装"):
            tinyasr.transcribe_voice_file(audio, model_dir=tmp_path / "absent")


def test_transcribe_voice_file_timeout_normalized(tmp_path: Path):
    audio = tmp_path / "voice.amr"
    audio.write_bytes(b"fake")
    model_dir = tmp_path / "models"
    model_dir.mkdir()
    (model_dir / "zh.tzf").write_bytes(b"asr")
    (model_dir / "silero_vad.onnx").write_bytes(b"vad")
    (model_dir / "tinyasr-cli").write_bytes(b"bin")
    with patch("src.asr.tinyasr.shutil.which", return_value="/usr/bin/ffmpeg"), \
         patch("src.asr.tinyasr.subprocess.run", side_effect=subprocess.TimeoutExpired("ffmpeg", 1)):
        with pytest.raises(RuntimeError, match="超时"):
            tinyasr.transcribe_voice_file(audio, model_dir=model_dir, timeout=1)


def test_audio_msg_type_maps_to_voice_and_uses_inline_transcript():
    """钉钉真实语音消息 msgType=audio + content 自带识别文字：归类 voice、跳过本地 ASR。"""
    raw = _make_voice_raw()
    raw["msgType"] = "audio"
    raw["content"] = (
        "帮我查一下北京打印机，17楼的怎么安装？\n"
        "[语音消息](mediaId=@lR_PKHCS) 注意：如需下载使用dws chat message download-media命令下载"
    )
    p = _VoicePoller()
    with patch.object(p, "_download_received_file", return_value=("/tmp/voice.amr", "voice.amr")), \
         patch("src.asr.tinyasr.transcribe_voice_file") as tr:
        msg = p._raw_to_message(raw, "cid1", "single", "会话")
    assert msg.msg_type == "voice"
    tr.assert_not_called()
    assert msg.voice_asr_failed is False
    assert "帮我查一下北京打印机" in msg.content


def test_inline_transcript_keeps_message_usable_when_download_fails():
    raw = _make_voice_raw()
    raw["msgType"] = "audio"
    raw["content"] = "明天海淀天气怎么样？\n[语音消息](mediaId=@lR_PJxZ)"
    p = _VoicePoller()
    with patch.object(p, "_download_received_file", return_value=("", "")), \
         patch("src.asr.tinyasr.transcribe_voice_file") as tr:
        msg = p._raw_to_message(raw, "cid1", "single", "会话")
    tr.assert_not_called()
    assert msg.msg_type == "voice"
    assert msg.voice_asr_failed is False
