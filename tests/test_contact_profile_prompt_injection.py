"""联系人档案接入 prompt_builder：独立 system 消息、截断重放、严格模式跳过。"""
from __future__ import annotations

from src.contact_profile import CONTACT_PROFILE_BLOCK_MARK
from src.llm.contact_profile_inject import ContactProfileInjectResult
from src.llm.prompt_builder import PromptBuilder


class _FakeRag:
    best_score = None
    injected = False
    intent_ok = False
    citations = []
    relevant_knowledge = ""
    rag_block = ""


class _Msg:
    def __init__(self, content="hello", sender="张三", role="user"):
        self.content = content
        self.sender_name = sender
        self.sender_id = "u1"
        self.role = role
        self.timestamp = None


class _Agent:
    user_name = "OWNER"
    _max_input_tokens = 100000
    _rag_auto_inject = False
    _rag_intent_only = False

    def _build_system_prompt(self, **kw):
        return "system body"

    def _apply_history_tiering(self, history):
        return history

    def _truncate_long_message(self, c):
        return c


def _patch(monkeypatch, *, injected, block="BLOCK", strict=False):
    import src.llm.prompt_builder as pbmod

    monkeypatch.setattr(
        pbmod, "inject_rag_knowledge",
        lambda **kwargs: (kwargs.get("system_content"), _FakeRag()),
    )
    monkeypatch.setattr(
        pbmod, "inject_public_memories",
        lambda **kwargs: (kwargs.get("system_content"), type(
            "R", (), {"injected": False, "block": ""}
        )()),
    )
    monkeypatch.setattr(
        pbmod, "wrap_incoming_message",
        lambda message, truncate_fn=None: message.content,
    )
    monkeypatch.setattr(
        pbmod, "resolve_strict_mode",
        lambda agent: type("S", (), {"enabled": strict, "min_similarity": 0.0, "max_results": 0})(),
    )
    result = ContactProfileInjectResult(injected=injected, block=block)
    monkeypatch.setattr(
        pbmod, "inject_contact_profile",
        lambda **kwargs: (kwargs.get("system_content"), result),
    )


def test_contact_block_is_standalone_system_message(monkeypatch):
    _patch(monkeypatch, injected=True, block="\n" + CONTACT_PROFILE_BLOCK_MARK + "\n已知字段")
    messages = PromptBuilder(_Agent()).build_user_message(_Msg(), [])

    contact_msgs = [
        m for m in messages
        if m["role"] == "system" and CONTACT_PROFILE_BLOCK_MARK in m["content"]
    ]
    assert len(contact_msgs) == 1
    # 近因位：在 user 消息之前
    assert messages.index(contact_msgs[0]) < len(messages) - 1
    # 主 system 不重复携带块
    assert CONTACT_PROFILE_BLOCK_MARK not in messages[0]["content"]


def test_contact_block_replayed_after_truncation(monkeypatch):
    _patch(monkeypatch, injected=True, block="\n" + CONTACT_PROFILE_BLOCK_MARK + "\n已知字段")
    agent = _Agent()
    agent._max_input_tokens = 30
    history = [_Msg(content="x" * 200) for _ in range(10)]
    messages = PromptBuilder(agent).build_user_message(_Msg(), history)

    assert any(
        m["role"] == "system" and CONTACT_PROFILE_BLOCK_MARK in m["content"]
        for m in messages
    )


def test_strict_mode_skips_contact_injection(monkeypatch):
    _patch(monkeypatch, injected=False, strict=True)
    messages = PromptBuilder(_Agent()).build_user_message(_Msg(), [])
    assert not any(
        CONTACT_PROFILE_BLOCK_MARK in m["content"] for m in messages
    )
