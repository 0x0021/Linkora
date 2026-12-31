"""用户回复「确认」后重放待确认操作的回归测试。"""
from __future__ import annotations

import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

from src.config import LlmAdvancedConfig, LlmConfig, ToolsConfig
from src.llm.confirmation_replay import (
    is_confirmation_text,
    try_replay_confirmation,
)
from src.models import Message
from src.tools.base import BaseTool, PendingConfirmation, ToolRouter


class _ReplayTool(BaseTool):
    name = "fake_void"
    description = "测试用需确认写操作"
    parameters = {
        "type": "object",
        "properties": {"id": {"type": "string"}},
        "required": ["id"],
    }
    require_confirm = True
    calls: list[dict] = []
    result: dict = {"status": "success", "success": True, "message": "已作废 发货通知单 的数据 X"}

    def execute(self, args: dict) -> dict:
        _ReplayTool.calls.append(dict(args))
        return dict(self.result)

    def build_confirmation_preview(self, args: dict) -> str:
        return f"不可逆，回复「确认」：{args['id']}"


def _router() -> ToolRouter:
    cfg = ToolsConfig(available=["fake_void"], enabled=True, rate_limit={})
    r = ToolRouter(cfg)
    r.register(_ReplayTool())
    return r


def _msg(content: str, chat_id: str = "chat_123") -> Message:
    return Message(
        msg_id="m1", chat_id=chat_id, chat_type="single", chat_name="某人",
        sender_id="u1", sender_name="某人", content=content,
        msg_type="text", timestamp=datetime.now(),
    )


def _agent(router):
    from src.llm.agent import LLMAgent
    cfg = LlmConfig()
    cfg.advanced = LlmAdvancedConfig()
    cfg.max_tool_rounds = 6
    cfg.system_prompt = "你是助手"
    agent = LLMAgent(config=cfg, client=None, tool_router=router, store=MagicMock())
    return agent


# ── 确认词判定 ──────────────────────────────────────────────────────────

def test_confirmation_text_accepts_plain_confirmations():
    for text in ["确认", "确认。", "确认！", "确认作废", "好的，确认", "确认执行",
                 "ok", "OK", "确认\n确认作废"]:
        assert is_confirmation_text(text), repr(text)


def test_confirmation_text_rejects_questions_and_commands():
    for text in ["", "作废", "确认一下审批到哪了", "确认下这个单子", "不确认",
                 "确认 发货通知单 2026-12-0115770", "好的，帮我查一下",
                 "确认作废发货通知单 2026-12-0115770"]:
        assert not is_confirmation_text(text), repr(text)


# ── ToolRouter 重放 ─────────────────────────────────────────────────────

def test_replay_executes_pending_and_pops_it():
    _ReplayTool.calls.clear()
    r = _router()
    first = r.execute("fake_void", {"id": "X"}, session_key="chat_123")
    assert first.result["status"] == "confirm_required"
    assert _ReplayTool.calls == []

    res = r.replay_pending_confirmation("chat_123")
    assert res is not None and res.success
    assert res.result["status"] == "success"
    assert _ReplayTool.calls == [{"id": "X"}]

    # 已核销：再次重放无待确认项
    assert r.replay_pending_confirmation("chat_123") is None
    assert _ReplayTool.calls == [{"id": "X"}]


def test_replay_ignores_other_sessions():
    _ReplayTool.calls.clear()
    r = _router()
    r.execute("fake_void", {"id": "X"}, session_key="chat_A")
    assert r.replay_pending_confirmation("chat_B") is None
    # 原会话的待确认仍在
    assert r.replay_pending_confirmation("chat_A") is not None


def test_replay_skips_expired_pending():
    _ReplayTool.calls.clear()
    r = _router()
    r._confirmations["chat_123"] = {
        "old": PendingConfirmation(
            token="old", tool_name="fake_void", args={"id": "X"},
            preview="p", expires_at=time.time() - 10,
        )
    }
    assert r.replay_pending_confirmation("chat_123") is None
    assert "chat_123" not in r._confirmations
    assert _ReplayTool.calls == []


def test_replay_picks_latest_pending():
    _ReplayTool.calls.clear()
    r = _router()
    r._store_pending("chat_123", "fake_void", {"id": "OLD"}, "p1", "tok1")
    r._store_pending("chat_123", "fake_void", {"id": "NEW"}, "p2", "tok2")
    res = r.replay_pending_confirmation("chat_123")
    assert res is not None and res.success
    assert _ReplayTool.calls == [{"id": "NEW"}]


def test_replay_missing_tool_returns_failure():
    r = _router()
    r._store_pending("chat_123", "gone_tool", {"id": "X"}, "p", "tok")
    res = r.replay_pending_confirmation("chat_123")
    assert res is not None and not res.success
    assert "不可用" in (res.error or "")


# ── try_replay_confirmation / 主链路 ────────────────────────────────────

def test_try_replay_returns_none_for_non_confirmation():
    _ReplayTool.calls.clear()
    r = _router()
    r.execute("fake_void", {"id": "X"}, session_key="chat_123")
    agent = SimpleNamespace(tool_router=r)
    assert try_replay_confirmation(agent, _msg("确认一下到哪了")) is None
    # 未触发执行，待确认仍在
    assert try_replay_confirmation(agent, _msg("确认")) is not None
    assert _ReplayTool.calls == [{"id": "X"}]


def test_process_message_confirmation_executes_without_llm():
    _ReplayTool.calls.clear()
    r = _router()
    first = r.execute("fake_void", {"id": "X"}, session_key="chat_123")
    assert first.result["status"] == "confirm_required"

    agent = _agent(r)
    called: list[int] = []

    class _NoLLM:
        def chat(self, *a, **k):
            called.append(1)
            raise AssertionError("确认重放不应调用 LLM")

    agent.client = _NoLLM()
    reply = agent.process_message(_msg("确认"), history=[])
    assert reply.text == "已作废 发货通知单 的数据 X"
    assert called == []
    assert _ReplayTool.calls == [{"id": "X"}]


def test_process_message_confirmation_failure_reports_error():
    _ReplayTool.calls.clear()
    r = _router()
    _ReplayTool.result = {"error": "对象名称与数据编号对不上", "status": "failed"}
    try:
        r.execute("fake_void", {"id": "X"}, session_key="chat_123")
        agent = _agent(r)
        reply = agent.process_message(_msg("确认"), history=[])
        assert "对象名称与数据编号对不上" in reply.text
        assert "未执行成功" in reply.text
    finally:
        _ReplayTool.result = {
            "status": "success", "success": True,
            "message": "已作废 发货通知单 的数据 X",
        }
