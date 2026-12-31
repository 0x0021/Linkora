"""流式响应处理辅助函数。

从 src.llm.agent 拆出——处理流式 LLM 响应的占位消息发送、内容更新、收口逻辑。
"""
from __future__ import annotations

import logging
import time
from typing import Iterator, NamedTuple

logger = logging.getLogger(__name__)


class StreamDegenerate(NamedTuple):
    """流式终态判定为「非人话」：占位消息已撤回，由主循环走纠正重试/抑制。"""

    text: str
    reason: str


def handle_stream_response(
    stream,
    message,
    im_adapter,
    enforce_brevity_fn,
    ensure_complete_fn,
    gate_reply_fn,
    is_degenerate_fn=None,
    progress_text_fn=None,
) -> Iterator[str | StreamDegenerate]:
    """处理流式 LLM 响应，发送占位消息并逐步更新。

    参数:
        stream: LLM 流式响应迭代器
        message: 原始消息对象
        im_adapter: IM 适配器（用于发送/更新消息）
        enforce_brevity_fn: enforce_brevity 函数（接收 agent, reply）
        ensure_complete_fn: ensure_complete_reply 函数（接收 text, client, ...)
        gate_reply_fn: gate_reply 函数（接收 reply, user_name, user_title）
        is_degenerate_fn: 可选，接收 (accumulated, final_text) 返回退化原因码；
            命中时撤回占位消息并产出 StreamDegenerate，绝不把空壳留在对话里。
        progress_text_fn: 可选，接收累计原文返回「用于中途更新的展示文本」；
            流式期就命中自复读时逐句去重，不让用户先看到满屏复读再被撤回。
    """
    from src.llm.client import LLMStreamChunk

    accumulated_content = ""
    msg_id = None
    last_update_time = 0
    update_interval = 0.5

    try:
        for chunk in stream:
            if not isinstance(chunk, LLMStreamChunk):
                continue

            if chunk.content:
                accumulated_content += chunk.content

                if not msg_id:
                    placeholder = im_adapter.chat_message_send(
                        text="...",
                        group=message.chat_id,
                        user=message.sender_id,
                        ai_tag=True,
                    )
                    msg_id = placeholder.get("msgId") or placeholder.get("message_id")
                    logger.info("[流式输出] 已发送占位消息: msg_id=%s", msg_id)

                now = time.time()
                if now - last_update_time >= update_interval or len(accumulated_content) > 200:
                    if msg_id and accumulated_content.strip():
                        try:
                            progress = (
                                progress_text_fn(accumulated_content)
                                if progress_text_fn else accumulated_content
                            )
                            text_to_update = enforce_brevity_fn(None, progress)
                            if text_to_update:
                                im_adapter.chat_message_update(
                                    message_id=msg_id,
                                    text=text_to_update,
                                    group=message.chat_id,
                                    user=message.sender_id,
                                )
                        except (TypeError, AttributeError, OSError) as e:
                            # IM 适配器网络/序列化失败
                            logger.warning("[流式输出] 更新消息失败: %s", e)
                    last_update_time = now
                    yield accumulated_content

            if chunk.is_done:
                final_text = ""
                if accumulated_content.strip():
                    final_text = enforce_brevity_fn(None, accumulated_content)
                    reason = is_degenerate_fn(accumulated_content, final_text) if is_degenerate_fn else ""
                    # 退化/空壳终态：撤回 "..." 占位消息，交由主循环纠正重试或抑制
                    if reason or not final_text:
                        if msg_id:
                            try:
                                im_adapter.chat_message_recall(
                                    message_id=msg_id, group=message.chat_id, user=message.sender_id)
                            except (TypeError, AttributeError, OSError) as e:
                                logger.warning("[流式输出] 退化回复撤回占位消息失败: %s", e)
                        logger.warning("[流式输出] 终态无实质内容，已拦截（%s）: %s",
                                       reason or "空回复", accumulated_content[:80])
                        yield StreamDegenerate(accumulated_content, reason or "meaningless")
                        break
                    completed_text = ensure_complete_fn(final_text, None)
                    completed_text, _gated = gate_reply_fn(
                        completed_text, getattr(message, "sender_name", ""), "")
                    if _gated:
                        logger.info("[B闸门] 流式回复命中末端闸门，已整句替换为安全模板")
                    if msg_id:
                        try:
                            im_adapter.chat_message_update(
                                message_id=msg_id,
                                text=completed_text,
                                group=message.chat_id,
                                user=message.sender_id,
                            )
                        except (TypeError, AttributeError, OSError) as e:
                            # IM 适配器网络/序列化失败
                            logger.warning("[流式输出] 最终更新失败: %s", e)
                yield StreamDegenerate(accumulated_content, "meaningless") if not accumulated_content.strip() else accumulated_content
                break

    except Exception as e:
        # 流式输出处理失败（LLM 超时/网络中断）时，尝试清理占位消息
        logger.error("[流式输出] 处理失败: %s", e)
        if msg_id:
            try:
                recalled = im_adapter.chat_message_recall(
                    message_id=msg_id, group=message.chat_id, user=message.sender_id)
            except (TypeError, AttributeError) as _exc:
                # IM 适配器可能未完全初始化
                logger.warning("流式中断时召回消息失败: %s", _exc)
                recalled = False
            if not recalled:
                try:
                    im_adapter.chat_message_update(
                        message_id=msg_id,
                        text="（回复生成中断，内容不完整，已停止）",
                        group=message.chat_id,
                        user=message.sender_id,
                    )
                except (TypeError, AttributeError) as _exc:
                    logger.warning("流式中断时更新消息失败: %s", _exc)
        raise
