"""流式响应处理。

从 src.llm.agent._detect_stream_support / _handle_stream_response 拆出。
"""
from __future__ import annotations

import logging
from typing import Iterator

from src.llm.reply_sanity import (
    MEANINGLESS,
    classify_reply,
    dedupe_repeated_sentences,
    is_outbound_text,
    is_self_repetitive,
)
from src.llm.stream_helper import StreamDegenerate
from src.llm.style import gate_reply

logger = logging.getLogger(__name__)


def detect_stream_support(agent, enable_stream: bool) -> bool:
    """判定本轮能否走流式：需启用流式且 IM 适配器支持增量更新。"""
    stream_supported = enable_stream and agent.im_adapter is not None
    if stream_supported:
        try:
            stream_supported = hasattr(agent.im_adapter, "chat_message_update")
        except Exception as _exc:
            logger.debug(f"_detect_stream_support: swallowed exception: {_exc}")
            stream_supported = False
    return stream_supported


def handle_stream_response(
    stream,
    message,
    agent,
    history=(),
) -> Iterator[str | StreamDegenerate]:
    """处理流式 LLM 响应，发送占位消息并逐步更新。

    委托给 src.llm.stream_helper.handle_stream_response，
    传入 agent 上的方法引用以维持与 agent._handle_stream_response 的接口一致。
    退化/空壳终态与非流式共用 src.llm.reply_sanity 判定口径。
    """
    from src.llm.stream_helper import handle_stream_response as _helper

    def _is_degenerate(accumulated: str, final_text: str) -> str:
        reason = classify_reply(
            accumulated,
            incoming_text=getattr(agent, "_last_incoming_text", ""),
            history=history,
            sender_name=getattr(message, "sender_name", ""),
        )
        return reason or ("" if is_outbound_text(final_text) else MEANINGLESS)

    def _progress_text(accumulated: str) -> str:
        # 流式途中已复读：展示层先去重，终态仍会按 SELF_REPEAT 撤回重试
        return dedupe_repeated_sentences(accumulated) if is_self_repetitive(accumulated) else accumulated

    from src.llm.approval_guard import guard_approval_claim

    def _gate_with_approval_guard(reply, user_name, user_title):
        clean, gated = gate_reply(reply, user_name, user_title)
        guarded = guard_approval_claim(agent, clean)
        return guarded, gated or guarded != clean

    yield from _helper(
        stream,
        message,
        agent.im_adapter,
        # agent 上的方法是绑定方法（只收 reply / text），适配 helper 的两参契约
        enforce_brevity_fn=lambda _a, text: agent._enforce_brevity(text),
        ensure_complete_fn=lambda text, _c: agent._ensure_complete_reply(text),
        gate_reply_fn=_gate_with_approval_guard,
        is_degenerate_fn=_is_degenerate,
        progress_text_fn=_progress_text,
    )
