"""工作时间外承诺式回复让位待办回执（2026-12-02 赵杨重复回执事故回归）。

事故：对方下班后留言「伦敦下架吧，审计长期占用了」，主链路先回
「收到，明天我处理下架。」，待办系统随后又发「你的消息收到，已记入待办…」，
对方收到两条意思一样的消息，且第一条还是替主人接活 + 时间承诺。

修复：待办会接管并给对方回执的工作时间外，承诺式回复抑制发送；求答案类
（含 VPN 地址、方案说明等实质内容）照常回复，不受影响。
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.utils.reply_commitment import is_commitment_reply
from src.platform.runtime_llm_reply import LLMReplyMixin


# === 判定函数：承诺式 vs 实质答复 ===
@pytest.mark.parametrize("text", [
    "收到，明天我处理下架。",          # 事故原文
    "好的，我这边跟进一下。",
    "收到，明天下午我弄好给你。",
    "回头我处理一下。",
    "收到，我看看先。",
    "好的，我改一下流程。",
])
def test_commitment_reply_detected(text):
    assert is_commitment_reply(text) is True


@pytest.mark.parametrize("text", [
    "VPN 地址是 office.i.rokae.com:5444，账号姓名拼音全拼。",
    "从截图看派工单无法关联客户，是因为客户信息不完整，先补全客户档案。",
    "这个我做不了主，得跟本人确认后才能答复你。",
    "收到。",                              # 纯客套，待办侧自会按 trivial 跳过
    "",
    "PLM网址：http://plm.i.rokae.com",
])
def test_substantive_reply_not_blocked(text):
    assert is_commitment_reply(text) is False


# === 让位闸门条件 ===
def _cfg(enabled=True, notify_sender=True, work_start="09:00", work_end="18:00"):
    return SimpleNamespace(
        enabled=enabled, notify_sender=notify_sender, timezone="Asia/Shanghai",
        workdays="1,2,3,4,5", holidays="", work_start=work_start, work_end=work_end,
    )


def _msg(chat_type="single", msg_type="text", ts=None):
    return SimpleNamespace(
        chat_type=chat_type, msg_type=msg_type,
        timestamp=ts or datetime(2026, 12, 2, 18, 32),
        sender_name="赵杨", chat_id="cid1", msg_id="msg1", content="伦敦下架吧",
        raw={}, sender_id="oid1",
    )


def _host(cfg):
    host = LLMReplyMixin()
    host.config = SimpleNamespace(unreplied_todo=cfg)
    host._record_gate_decision = MagicMock()
    host._is_internal_confirmation = lambda t: False
    return host


def test_defer_when_offhours_and_todo_enabled():
    host = _host(_cfg())
    # 冻结"当前时刻"为工作时间外（18:30 与留言同属下班后）
    with patch("src.platform.runtime_llm_reply.datetime") as mock_dt:
        mock_dt.now.return_value = datetime(2026, 12, 2, 18, 40, tzinfo=ZoneInfo("Asia/Shanghai"))
        assert host._should_defer_to_offhours_todo(_msg()) is True


def test_no_defer_when_todo_disabled():
    host = _host(_cfg(enabled=False))
    with patch("src.platform.runtime_llm_reply.datetime") as mock_dt:
        mock_dt.now.return_value = datetime(2026, 12, 2, 18, 40, tzinfo=ZoneInfo("Asia/Shanghai"))
        assert host._should_defer_to_offhours_todo(_msg()) is False


def test_no_defer_when_sender_not_notified():
    """待办不发回执时，抑制 AI 回复会让对方彻底收不到反馈——必须放行。"""
    host = _host(_cfg(notify_sender=False))
    with patch("src.platform.runtime_llm_reply.datetime") as mock_dt:
        mock_dt.now.return_value = datetime(2026, 12, 2, 18, 40, tzinfo=ZoneInfo("Asia/Shanghai"))
        assert host._should_defer_to_offhours_todo(_msg()) is False


def test_no_defer_when_owner_back_at_work():
    """主人已回工位：待办回执因 notice_only_when_offhours 不发，AI 回复不能消失。"""
    host = _host(_cfg())
    with patch("src.platform.runtime_llm_reply.datetime") as mock_dt:
        mock_dt.now.return_value = datetime(2026, 12, 3, 10, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
        assert host._should_defer_to_offhours_todo(_msg()) is False


def test_no_defer_for_group_chat():
    host = _host(_cfg())
    with patch("src.platform.runtime_llm_reply.datetime") as mock_dt:
        mock_dt.now.return_value = datetime(2026, 12, 2, 18, 40, tzinfo=ZoneInfo("Asia/Shanghai"))
        assert host._should_defer_to_offhours_todo(_msg(chat_type="group")) is False


def test_no_defer_when_message_sent_in_worktime():
    host = _host(_cfg())
    with patch("src.platform.runtime_llm_reply.datetime") as mock_dt:
        mock_dt.now.return_value = datetime(2026, 12, 2, 18, 40, tzinfo=ZoneInfo("Asia/Shanghai"))
        msg = _msg(ts=datetime(2026, 12, 2, 14, 0))
        assert host._should_defer_to_offhours_todo(msg) is False


# === 行为级：投递分支真的跳过发送 ===
def test_deliver_skips_commitment_reply_when_deferring():
    host = _host(_cfg())
    host._should_defer_to_offhours_todo = MagicMock(return_value=True)
    host._send_reply = MagicMock()
    host._append_citation_footer = lambda t, r, m: t
    host._mark_decision_cited = MagicMock()
    host._auto_save_memory = MagicMock()

    host._deliver_llm_reply(
        _msg(), SimpleNamespace(text="收到，明天我处理下架。"), [],
    )
    host._send_reply.assert_not_called()
    host._record_gate_decision.assert_called_once()


def test_deliver_sends_substantive_reply_even_when_deferring():
    """求答案类回复即使满足让位条件也必须照常发送（不误伤）。"""
    host = _host(_cfg())
    host._should_defer_to_offhours_todo = MagicMock(return_value=True)
    host._send_reply = MagicMock(return_value=True)
    host._append_citation_footer = lambda t, r, m: t
    host._mark_decision_cited = MagicMock()
    host._auto_save_memory = MagicMock()

    host._deliver_llm_reply(
        _msg(), SimpleNamespace(text="VPN 地址是 office.i.rokae.com:5444。"), [],
    )
    host._send_reply.assert_called_once()
    host._record_gate_decision.assert_not_called()
