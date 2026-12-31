"""运行时语音回复触发 / 降级测试（不触达真实 TTS 与网络）。"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.platform import runtime_voice
from src.platform.runtime_voice import VoiceReplyMixin
from src.tts.service import VoiceReplyError


class DummyRuntime(VoiceReplyMixin):
    def __init__(self, adapter_type: str = "dingtalk", dry_run: bool = False):
        self.config = SimpleNamespace()
        self.dws = SimpleNamespace(dry_run=dry_run)
        self.store = None
        self.poller = MagicMock()
        self._adapter_type = adapter_type

    @property
    def _active_ctx(self):
        return SimpleNamespace(adapter_type=self._adapter_type)


def _msg(msg_type="voice", chat_id="cid1"):
    return SimpleNamespace(msg_id="om_1", chat_id=chat_id, chat_type="single",
                           msg_type=msg_type, sender_id="u1", sender_name="某同事")


def _cfg(mode="voice_on_voice", enabled=True):
    return SimpleNamespace(voice_tts_enabled=enabled, voice_reply_mode=mode)


def test_voice_success_returns_result_and_marks_query_keys(monkeypatch):
    monkeypatch.setattr(runtime_voice, "resolve_poller_config", lambda cfg: _cfg())
    called = []

    def fake_send(text, **kwargs):
        called.append((text, kwargs))
        return {"result": {"openTaskId": "qk2"},
                "voice": {"segments": 2, "duration_ms": 2000, "task_ids": ["qk1", "qk2"]}}

    monkeypatch.setattr(runtime_voice, "send_voice_reply", fake_send)
    rt = DummyRuntime()
    out = rt._maybe_send_voice_reply(_msg(), "回复正文", "uuid1")
    assert out is not None and out["result"]["openTaskId"] == "qk2"
    assert called and called[0][0] == "回复正文"
    assert called[0][1]["dws"] is rt.dws
    assert called[0][1]["reply_uuid"] == "uuid1"
    marked = [c.args[0] for c in rt.poller._mark_msg_processed.call_args_list]
    assert marked == ["qk1", "qk2"]


def test_failure_returns_none_for_text_fallback(monkeypatch):
    monkeypatch.setattr(runtime_voice, "resolve_poller_config", lambda cfg: _cfg())
    monkeypatch.setattr(
        runtime_voice, "send_voice_reply",
        lambda *a, **k: (_ for _ in ()).throw(VoiceReplyError("upload", "上传失败")),
    )
    rt = DummyRuntime()
    assert rt._maybe_send_voice_reply(_msg(), "回复", "u") is None


def test_dry_run_never_calls_voice(monkeypatch):
    monkeypatch.setattr(runtime_voice, "resolve_poller_config", lambda cfg: _cfg())
    called = []
    monkeypatch.setattr(runtime_voice, "send_voice_reply", lambda *a, **k: called.append(1) or {})
    rt = DummyRuntime(dry_run=True)
    assert rt._maybe_send_voice_reply(_msg(), "回复", "u") is None
    assert not called


def test_both_mode_sends_voice_then_text(monkeypatch):
    monkeypatch.setattr(runtime_voice, "resolve_poller_config", lambda cfg: _cfg(mode="both"))
    monkeypatch.setattr(runtime_voice, "send_voice_reply",
                        lambda *a, **k: {"result": {"openTaskId": "qk"}, "voice": {"task_ids": ["qk"]}})
    rt = DummyRuntime()
    # 返回 None → 调用方继续发送文字
    assert rt._maybe_send_voice_reply(_msg(msg_type="text"), "回复", "u") is None


def test_non_matching_mode_and_platform_skip(monkeypatch):
    called = []
    monkeypatch.setattr(runtime_voice, "send_voice_reply", lambda *a, **k: called.append(1) or {})
    monkeypatch.setattr(runtime_voice, "resolve_poller_config", lambda cfg: _cfg())

    rt = DummyRuntime()
    assert rt._maybe_send_voice_reply(_msg(msg_type="text"), "回复", "u") is None  # voice_on_voice + 文字
    assert not called

    rt2 = DummyRuntime(adapter_type="feishu")
    assert rt2._maybe_send_voice_reply(_msg(msg_type="voice"), "回复", "u") is None
    assert not called

    monkeypatch.setattr(runtime_voice, "resolve_poller_config", lambda cfg: _cfg(mode="off"))
    assert rt._maybe_send_voice_reply(_msg(msg_type="voice"), "回复", "u") is None
    assert not called


def test_disabled_switch_skips(monkeypatch):
    monkeypatch.setattr(runtime_voice, "resolve_poller_config", lambda cfg: _cfg(enabled=False))
    called = []
    monkeypatch.setattr(runtime_voice, "send_voice_reply", lambda *a, **k: called.append(1) or {})
    assert DummyRuntime()._maybe_send_voice_reply(_msg(), "回复", "u") is None
    assert not called


@pytest.mark.parametrize("exc", [RuntimeError("boom"), OSError("io"), ValueError("bad")])
def test_unexpected_error_also_falls_back(monkeypatch, exc):
    monkeypatch.setattr(runtime_voice, "resolve_poller_config", lambda cfg: _cfg())
    monkeypatch.setattr(
        runtime_voice, "send_voice_reply",
        lambda *a, **k: (_ for _ in ()).throw(exc),
    )
    assert DummyRuntime()._maybe_send_voice_reply(_msg(), "回复", "u") is None
