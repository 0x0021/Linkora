"""审批转交「防凭空声称成功」硬兜底。

背景（2026-12-31 生产日志）：用户让把某审批节点转给同事，模型没有调用
``transfer_approval`` 却直接回复「转交成功了，已把…转给…」。prompt 里的
「没有实际调用工具不得声称已处理」是软约束，弱模型会无视。这里在回复收口处
做代码层兜底：本轮没有一次真实的 ``transfer_approval`` 成功结果时，任何
「已转交/改派成功」类声称都整段替换为诚实模板，绝不对外宣称已办妥。

仅在「有审批/流程/待办/节点/任务等服务端上下文」且出现完成态声称时触发，
避免误伤普通聊天里的「把问题转给同事」之类表述。
"""
from __future__ import annotations

import contextlib
import logging
import re

logger = logging.getLogger(__name__)

_CLAIM_RE = re.compile(
    r"(?:已(?:经)?|成功|顺利|搞定|完成|办好了?)(?:把|将)?[^。\n]{0,60}?"
    r"(?:转交|转给|转由|改派|改给|转移给|移交)"
    r"|(?:转交|改派|转移)(?:成功|完成|好了|搞定|已成功|已完成)"
)

_APPROVAL_CTX_RE = re.compile(r"审批|流程|待办|节点|任务|审批人|处理人")

_SAFE_TEMPLATE = (
    "转交还没有执行成功，我不能说已经办好了。"
    "需要转交的话我会先查审批详情、经你确认后再执行，并如实回报结果。"
)


def _tl(agent):
    return getattr(agent, "_tl", None)


def reset_turn_state(agent) -> None:
    """每轮对话开始时清零（agent 可跨线程复用，状态挂 thread-local）。"""
    tl = _tl(agent)
    if tl is not None:
        tl.approval_transfer_ok = False
    with contextlib.suppress(AttributeError, TypeError):
        agent._approval_transfer_ok = False


def mark_transfer_success(agent) -> None:
    """标记本轮已拿到 transfer_approval 的 status=success 真实结果。"""
    tl = _tl(agent)
    if tl is not None:
        tl.approval_transfer_ok = True
    with contextlib.suppress(AttributeError, TypeError):
        agent._approval_transfer_ok = True


def transfer_succeeded(agent) -> bool:
    tl = _tl(agent)
    if tl is not None and getattr(tl, "approval_transfer_ok", False):
        return True
    return bool(getattr(agent, "_approval_transfer_ok", False))


def looks_like_transfer_claim(text: str) -> bool:
    if not text:
        return False
    return bool(_APPROVAL_CTX_RE.search(text) and _CLAIM_RE.search(text))


def guard_approval_claim(agent, reply: str) -> str:
    """本轮无真实转交成功却声称已转交 → 替换为诚实模板。"""
    if not reply or transfer_succeeded(agent):
        return reply
    if not looks_like_transfer_claim(reply):
        return reply
    logger.warning("[审批防编造] 回复声称已转交但本轮无成功转交结果，已替换为诚实模板")
    return _SAFE_TEMPLATE
