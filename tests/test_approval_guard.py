"""审批转交防编造兜底测试（src/llm/approval_guard.py）。"""
from __future__ import annotations

from types import SimpleNamespace

from src.llm.approval_guard import (
    guard_approval_claim,
    looks_like_transfer_claim,
    mark_transfer_success,
    reset_turn_state,
)


def _agent():
    return SimpleNamespace(_tl=SimpleNamespace())


def test_claim_detection():
    bad = "转交成功了，已把「客户申请返厂」这个节点的待办转给了李明"
    assert looks_like_transfer_claim(bad)
    assert looks_like_transfer_claim("已把审批转交给李四")
    assert not looks_like_transfer_claim("我可以帮你把审批转给李四，请确认是否继续？")
    assert not looks_like_transfer_claim("今天天气不错")


def test_claim_without_tool_success_is_replaced():
    agent = _agent()
    reset_turn_state(agent)
    reply = "转交成功了，已把审批流程的待办转给了李明。"
    out = guard_approval_claim(agent, reply)
    assert "还没有执行成功" in out
    assert "转交成功了" not in out


def test_claim_with_real_success_passes():
    agent = _agent()
    reset_turn_state(agent)
    mark_transfer_success(agent)
    reply = "已把审批「领料单审批」转交给李明（客户专员），任务 TASK-1。"
    assert guard_approval_claim(agent, reply) == reply


def test_reset_clears_previous_turn_success():
    agent = _agent()
    mark_transfer_success(agent)
    reset_turn_state(agent)
    reply = "已把审批流程转交给李明"
    assert guard_approval_claim(agent, reply) != reply
