"""RAG 第 1 级降阈值重搜的低置信注入门槛（2026-12-31 生产实测）。

背景：降阈值重搜（阈值 0.35~0.55 灰区）常召回到主题不符的内容
（生产实例：问 PLM 登录不上，命中「Windows共享访问教程」0.42，注入了 1693 字符），
既白占 token 又带偏风险。现在按分数分级：
- 低于 `主阈值 × LOW_CONFIDENCE_INJECT_RATIO`（噪声区）→ 不注入正文，按未命中走第 2 级引导追问；
- 灰区命中仍注入低置信降权模板（保留原有防编造语义）。
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

from src.llm.agent_steps import rag_fallback as rf
from src.llm.rag_inject import RagInjectResult
from src.models import Message


def _msg(content: str = "PLM 登录不上") -> Message:
    return Message(
        msg_id="m1", chat_id="c1", chat_type="single", chat_name="单聊",
        sender_id="u1", sender_name="某人", content=content,
        msg_type="text", timestamp=datetime.now(), role="user",
    )


class _TL:
    rag_empty_fallback_level = 0


def _agent(**over):
    a = SimpleNamespace(
        _last_kb_query_intent=True,
        _last_kb_hit=False,
        _last_rag_empty=True,
        _rag_empty_fallback_enabled=True,
        _rag_max_retry_rounds=1,
        _rag_fallback_min_similarity=0.35,
        _rag_min_similarity=0.55,
        _rag_max_results=1,
        _rag_fallback_max_results=2,
        _rag_intent_only=True,
        _last_rag_query="PLM 登录不上",
        _last_kb_relevant_knowledge="",
        _tl=_TL(),
    )
    for k, v in over.items():
        setattr(a, k, v)
    return a


def _patch_inject(monkeypatch, score: float, text: str = "Windows共享访问教程……"):
    from src.llm import rag_inject as rag_inject_mod

    def _fake(**_kwargs):
        return "", RagInjectResult(
            injected=True, relevant_knowledge=text, best_score=score,
            intent_ok=True, skipped_reason="",
        )

    monkeypatch.setattr(rag_inject_mod, "inject_rag_knowledge", _fake)


def test_noise_band_hit_not_injected_enters_guidance(monkeypatch):
    """0.42 < 0.55×0.85=0.4675 → 噪声区：不注入正文，进入第 2 级引导追问。"""
    _patch_inject(monkeypatch, 0.42)
    agent = _agent()
    messages = [{"role": "system", "content": "sys"}]
    rf.apply_rag_empty_fallback(agent, _msg(), messages, None)

    joined = "\n".join(m["content"] for m in messages)
    assert "降级重搜结果·低置信" not in joined
    assert "Windows共享访问教程" not in joined
    assert "知识库引导追问指令" in joined
    assert agent._tl.rag_empty_fallback_level == 1


def test_gray_band_hit_still_injected_low_confidence(monkeypatch):
    """0.50 ≥ 0.4675 → 灰区：仍注入低置信降权模板，且同步接地来源。"""
    _patch_inject(monkeypatch, 0.50)
    agent = _agent()
    messages = [{"role": "system", "content": "sys"}]
    rf.apply_rag_empty_fallback(agent, _msg(), messages, None)

    joined = "\n".join(m["content"] for m in messages)
    assert "降级重搜结果·低置信" in joined
    assert "仅供参考，不可当作权威依据" in joined
    assert "知识库引导追问指令" not in joined
    assert "Windows共享访问教程" in agent._last_kb_relevant_knowledge
    assert agent._last_rag_empty is False
