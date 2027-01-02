"""语音回复编排（清洗→TTS→转码→dws 音频发送）测试，全部外部依赖 mock。"""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.im_adapter.errors import IMAdapterError
from src.tts import service
from src.tts.audio import AudioConversionError
from src.tts.service import (
    VoiceReplyError,
    send_voice_reply,
    should_use_voice,
)
from src.tts.sherpa_engine import SynthesizedAudio, TtsSynthesisError


def _cfg(**kw):
    base = dict(
        voice_tts_enabled=True,
        voice_reply_mode="voice_on_voice",
        voice_tts_model_dir="",
        voice_tts_vocoder_path="",
        voice_tts_speaker_id=0,
        voice_tts_speed=1.0,
        voice_tts_max_chars=250,
        voice_tts_timeout_seconds=60,
    )
    base.update(kw)
    return SimpleNamespace(**base)


class FakeDws:
    def __init__(self, fail_send=None):
        self.sent = []
        self.fail_send = fail_send

    def chat_message_send(self, *, conversation_id=None, msg_type=None,
                          file_path=None, uuid=None, **kwargs):
        if self.fail_send:
            raise IMAdapterError(self.fail_send)
        self.sent.append({
            "conversation_id": conversation_id,
            "msg_type": msg_type,
            "file_path": file_path,
            "uuid": uuid,
        })
        n = len(self.sent)
        return {"result": {"openTaskId": f"task-{n}"}}


def _msg(chat_type="single", msg_type="voice", chat_id="cid1"):
    return SimpleNamespace(
        msg_id="om_1", chat_id=chat_id, chat_type=chat_type, msg_type=msg_type,
        sender_id="u1", sender_name="某同事",
    )


@pytest.fixture(autouse=True)
def _patch_tts(monkeypatch):
    """默认让环境就绪、合成/转码成功，测试只覆盖关心的环节。"""
    monkeypatch.setattr(service, "check_environment", lambda *a, **k: {"ready": True, "missing": []})
    monkeypatch.setattr(service, "clean_text_for_tts", lambda t, **k: t.strip())

    def fake_tts(text, wav, **kwargs):
        Path(wav).write_bytes(b"RIFFfake")
        return SynthesizedAudio(wav_path=str(wav), sample_rate=22050, duration_ms=1000)

    monkeypatch.setattr(service, "synthesize_to_wav", fake_tts)

    def fake_conv(wav, ogg, **kwargs):
        Path(ogg).write_bytes(b"OggSfake")
        return str(ogg)

    monkeypatch.setattr(service, "wav_to_ogg_opus", fake_conv)
    monkeypatch.setattr(service, "probe_duration_ms", lambda p, **k: 1010)


def test_clean_empty_raises_clean_step(monkeypatch):
    monkeypatch.setattr(service, "clean_text_for_tts", lambda t, **k: "")
    dws = FakeDws()
    with pytest.raises(VoiceReplyError) as ei:
        send_voice_reply("```code```", message=_msg(), dws=dws, cfg=_cfg())
    assert ei.value.step == "clean"
    assert not dws.sent


def test_long_text_splits_and_sends_audio_in_order():
    dws = FakeDws()
    cfg = _cfg(voice_tts_max_chars=10)
    text = "第一句话内容。第二句话内容。第三句话内容。"
    res = send_voice_reply(
        text, message=_msg(chat_type="group", msg_type="text", chat_id="cidGroup"),
        dws=dws, cfg=cfg, reply_uuid="reply-1",
    )
    assert res["voice"]["segments"] == len(dws.sent) >= 2
    assert all(s["conversation_id"] == "cidGroup" for s in dws.sent)
    assert all(s["msg_type"] == "audio" for s in dws.sent)
    for i, s in enumerate(dws.sent, 1):
        assert re.fullmatch(
            rf"语音回复_\d{{6}}_1秒_第{i}段\.ogg", Path(s["file_path"]).name
        )
    assert [s["uuid"] for s in dws.sent] == [f"reply-1-v{i}" for i in range(1, len(dws.sent) + 1)]
    assert res["result"]["openTaskId"] == f"task-{len(dws.sent)}"
    assert res["voice"]["task_ids"] == [f"task-{i}" for i in range(1, len(dws.sent) + 1)]


def test_single_chat_uses_conversation_id_and_temp_cleanup():
    dws = FakeDws()
    res = send_voice_reply(
        "你好。", message=_msg(chat_type="single", chat_id="cidSingle"), dws=dws, cfg=_cfg(),
    )
    assert len(dws.sent) == 1
    assert dws.sent[0]["conversation_id"] == "cidSingle"
    assert re.fullmatch(r"语音回复_\d{6}_1秒\.ogg", Path(dws.sent[0]["file_path"]).name)
    assert res["voice"]["duration_ms"] == 1010
    # 临时目录用完即删：发送时拿到的路径事后不存在
    assert not Path(dws.sent[0]["file_path"]).exists()


def test_missing_chat_id_raises_target():
    with pytest.raises(VoiceReplyError) as ei:
        send_voice_reply("你好。", message=_msg(chat_id=""), dws=FakeDws(), cfg=_cfg())
    assert ei.value.step == "target"


def test_missing_dws_raises_precheck():
    with pytest.raises(VoiceReplyError) as ei:
        send_voice_reply("你好。", message=_msg(chat_type="group"), dws=None, cfg=_cfg())
    assert ei.value.step == "precheck"


def test_precheck_env_not_ready(monkeypatch):
    monkeypatch.setattr(service, "check_environment", lambda *a, **k: {"ready": False, "missing": ["acoustic_model"]})
    with pytest.raises(VoiceReplyError) as ei:
        send_voice_reply("你好。", message=_msg(chat_type="group"), dws=FakeDws(), cfg=_cfg())
    assert ei.value.step == "precheck"
    assert "acoustic_model" in str(ei.value)


def test_error_steps_mapped(monkeypatch):
    msg = _msg(chat_type="group")

    def boom(*a, **k):
        raise TtsSynthesisError("boom")
    monkeypatch.setattr(service, "synthesize_to_wav", boom)
    with pytest.raises(VoiceReplyError) as ei:
        send_voice_reply("你好。", message=msg, dws=FakeDws(), cfg=_cfg())
    assert ei.value.step == "tts"

    def ok_tts(text, wav, **kwargs):
        Path(wav).write_bytes(b"RIFFfake")
        return SynthesizedAudio(str(wav), 22050, 1000)

    monkeypatch.setattr(service, "synthesize_to_wav", ok_tts)

    def bad_conv(*a, **k):
        raise AudioConversionError("ffmpeg fail")
    monkeypatch.setattr(service, "wav_to_ogg_opus", bad_conv)
    with pytest.raises(VoiceReplyError) as ei2:
        send_voice_reply("你好。", message=msg, dws=FakeDws(), cfg=_cfg())
    assert ei2.value.step == "convert"


def test_send_failure_has_step():
    with pytest.raises(VoiceReplyError) as ei:
        send_voice_reply("你好。", message=_msg(chat_type="group"),
                         dws=FakeDws(fail_send="dws exit 1: permission denied"), cfg=_cfg())
    assert ei.value.step == "send"


def test_task_id_extracted_from_data_envelope():
    """dws 真实发送返回为 {"data": {"result": {"openTaskId": ...}}} 时必须取到真 taskId。"""
    class EnvDws(FakeDws):
        def chat_message_send(self, **kwargs):
            super().chat_message_send(**kwargs)
            return {"data": {"result": {"openTaskId": "real-task-1"}, "success": True}, "meta": {}}

    res = send_voice_reply("你好。", message=_msg(chat_type="single"), dws=EnvDws(), cfg=_cfg())
    assert res["voice"]["task_ids"] == ["real-task-1"]
    assert res["result"]["openTaskId"] == "real-task-1"


def test_should_use_voice_matrix():
    voice_msg = _msg(msg_type="voice")
    text_msg = _msg(msg_type="text")
    assert should_use_voice(voice_msg, _cfg(), "dingtalk") is True
    assert should_use_voice(text_msg, _cfg(), "dingtalk") is False
    assert should_use_voice(voice_msg, _cfg(voice_reply_mode="always"), "dingtalk") is True
    assert should_use_voice(text_msg, _cfg(voice_reply_mode="always"), "dingtalk") is True
    assert should_use_voice(text_msg, _cfg(voice_reply_mode="both"), "dingtalk") is True
    assert should_use_voice(voice_msg, _cfg(voice_reply_mode="off"), "dingtalk") is False
    assert should_use_voice(voice_msg, _cfg(voice_tts_enabled=False), "dingtalk") is False
    assert should_use_voice(voice_msg, _cfg(), "feishu") is False
    assert should_use_voice(voice_msg, _cfg(), "wecom") is False
    assert should_use_voice(voice_msg, _cfg(voice_reply_mode="bogus"), "dingtalk") is True


def test_clean_text_uses_engine_language_capability(monkeypatch):
    """MeloTTS 双语模型保留英文原样；Matcha 纯中文词表才按字母中文化读。"""
    seen = []

    def fake_clean(t, **kw):
        seen.append(kw.get("spell_english"))
        return t.strip()

    monkeypatch.setattr(service, "clean_text_for_tts", fake_clean)
    monkeypatch.setattr(service, "engine_reads_english", lambda *a, **k: True)
    send_voice_reply("请打开 VPN。", message=_msg(), dws=FakeDws(), cfg=_cfg())
    monkeypatch.setattr(service, "engine_reads_english", lambda *a, **k: False)
    send_voice_reply("请打开 VPN。", message=_msg(), dws=FakeDws(), cfg=_cfg())
    assert seen == [False, True]


def test_should_use_voice_accepts_audio_msg_type():
    """钉钉真实语音消息解析层可能存成 audio，触发判定必须同样认。"""
    assert should_use_voice(_msg(msg_type="audio"), _cfg(), "dingtalk") is True
