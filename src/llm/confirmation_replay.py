"""用户回复「确认」后直接重放待确认的工具操作。

背景：确认门控（``ToolRouter.execute`` 返回 ``confirm_required``）把待确认参数
与令牌存在 ToolRouter 内存里，但对话历史只落库 user/assistant 文本，下一轮
LLM 看不到上轮的 ``confirm_token``。如果只依赖 LLM 再次调用工具并传令牌，
用户回复「确认」后只会再次触发 confirm_required，永远执行不了。

这里在 agent 主链路入口做通用兜底：当用户消息是纯确认词、且该会话存在未过期
的待确认操作时，直接核销并执行该操作，把真实结果作为回复返回；否则返回 None
走正常流程（LLM / 规则引擎不受影响）。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

logger = logging.getLogger(__name__)

#: 整条消息只由这些词/标点组成才算「纯确认」，避免误伤「确认一下审批到哪了」
#: 「确认下这个单子」这类正常提问。
#:
#: 结构性无歧义（防 ReDoS，CodeQL py/redos）：词表里没有「可选后缀」型分支
#: （原来的 ``好的?`` 与独立的 ``的`` 会让「好的」有两种切分，叠乘 ``+`` 量词
#: 最坏情形指数回溯），``okay`` 放在 ``ok`` 前面消除共享前缀；分隔符只出现在
#: 「词后 + 结尾」两个槽位，与词字符不重叠，整条正则对任意输入只有唯一解析。
#: ``好``+``的`` / ``是``+``的`` 与旧的 ``好的?`` / ``是的?`` 接受集合等价。
_CONFIRM_WORDS = (
    "确认|确定|同意|可以|好|没问题|是|执行|继续|作废|删除|提交|转交"
    "|吧|了|的|啊|呀|哈|okay|ok|yes"
)
_CONFIRM_SEP = r"[\s，,。.!！]"
_TOKEN_RE = re.compile(
    rf"^{_CONFIRM_SEP}*(?:(?:{_CONFIRM_WORDS}){_CONFIRM_SEP}*)+$",
    re.IGNORECASE,
)
#: 必须至少含一个肯定词（「作废」「删除」单独出现不算确认）。
_AFFIRM_RE = re.compile(r"(?:确认|确定|同意|可以|好的?|没问题|是的?|ok|okay|yes)",
                        re.IGNORECASE)
#: 确认词长度上限：确认句只会很短，超出的一律交给 LLM 正常处理。
_MAX_CONFIRM_LEN = 30


def is_confirmation_text(text: str) -> bool:
    """判断用户消息是否为一次纯粹的「确认」回复（可多行，每行都须是确认词）。"""
    raw = (text or "").strip()
    if not raw or len(raw) > _MAX_CONFIRM_LEN:
        return False
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines:
        return False
    for ln in lines:
        if not _AFFIRM_RE.search(ln) or not _TOKEN_RE.match(ln):
            return False
    return True


@dataclass
class ReplayResult:
    """确认重放结果：给用户的回复文本 + 实际执行的工具名。"""

    tool_name: str
    text: str


def _format_result(tool_name: str, success: bool, result: object,
                   error: str) -> str:
    payload = result if isinstance(result, dict) else {}
    if success:
        msg = payload.get("message")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
        if payload.get("status") == "success":
            return "操作已执行完成。"
        return "操作已执行完成。"
    err = (error or "").strip()
    if not err and isinstance(payload.get("error"), str):
        err = payload["error"].strip()
    return f"操作未执行成功：{err or '未知错误'}"


def try_replay_confirmation(agent, message) -> ReplayResult | None:
    """若消息是纯确认且会话有待确认操作：直接执行并返回结果；否则 None。"""
    router = getattr(agent, "tool_router", None)
    if router is None:
        return None
    content = getattr(message, "content", "")
    if not isinstance(content, str) or not is_confirmation_text(content):
        return None
    session_key = (getattr(message, "chat_id", "") or
                   getattr(message, "sender_id", "") or "")
    try:
        res = router.replay_pending_confirmation(session_key)
    except (RuntimeError, ValueError, TypeError, AttributeError, OSError) as e:
        logger.warning("[确认重放] 执行待确认操作异常，交回正常流程: %s", e)
        return None
    if res is None:
        return None
    text = _format_result(res.tool_name, bool(res.success), res.result, res.error or "")
    logger.info("[确认重放] 用户确认后已执行待确认操作（工具=%s，成功=%s）",
                res.tool_name, res.success)
    return ReplayResult(tool_name=res.tool_name, text=text)
