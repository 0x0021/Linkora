"""LLM 输出侧护栏统一回归矩阵（2026-12 同类事故全谱系）。

覆盖 12-04 ~ 12-25 全部「非人话回复」形态与所有出口：
- 判定单一事实来源：src.llm.reply_sanity（classify_reply / is_outbound_text）
- 非流式主链路：纠正重试一次 → 再犯整条抑制
- 流式链路：终态退化撤回占位消息 → 走同一纠正/抑制逻辑
- 清洗出口：sanitize_reply 不留空壳
- 工具直发：send_message / send_ding 不把空壳发给对方
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.llm.client import LLMResponse, LLMStreamChunk
from src.llm.reply import sanitize_reply
from src.llm.reply_sanity import (
    ECHO,
    MEANINGLESS,
    OK,
    SELF_REPEAT,
    classify_reply,
    dedupe_repeated_sentences,
    is_outbound_text,
    is_self_repetitive,
)
from src.models import Message

# ── 全谱系退化形态 ──────────────────────────────────────────────────────

DEGENERATE_MEANINGLESS = [
    ".", "。。。", "……", "？！~", "+", "=", "\u200b\u200b",
    "[图片消息]", "[图片]", "[视频]", "[语音]", "[文件]", "[卡片]", "[应用消息]",
    "[图片消息](mediaId=@lQLPKeZSN_HN_LXNA4rNA1ywekkDJ8buXL)",
    "[图片][卡片]", "[卡片]...", "[媒体] [媒体]",
    "<tool_calls><parameter=action>view</parameter></tool_calls>",
]
HISTORY_ECHO_PLACEHOLDER = [
    "[今天 09:32] 某人：[卡片]",
    "[昨天 18:01] 某人：[图片消息]",
]
DEGENERATE_ECHO = [
    "[今天 09:12] 某人：好的，我来处理",
    "[今天 09:32] 某人：老师，可以把这种流程抄送我吗？",
]
VALID_REPLIES = [
    "你好", "收到", "👍", "❤️", "¥100", "3楼", "好的，已转给对方。",
    "[图片] 请看这张截图", "[卡片] 审批通过，已发布成功",
    "我查了一下，账号已过期，重新开通就行。",
]
USER_ECHO = "哥提个其他采购申请呗，这是那个二手显示器"


@pytest.mark.parametrize("reply", DEGENERATE_MEANINGLESS)
def test_degenerate_meaningless_matrix(reply):
    assert classify_reply(reply) == MEANINGLESS, repr(reply)
    assert is_outbound_text(reply) is False, repr(reply)
    assert sanitize_reply(reply) == "", repr(reply)


@pytest.mark.parametrize("reply", HISTORY_ECHO_PLACEHOLDER)
def test_history_format_echo_placeholder_matrix(reply):
    """历史格式行 + 空壳：生成侧判退化，清洗层剥头后也必须留空。"""
    assert classify_reply(reply) == MEANINGLESS, repr(reply)
    assert sanitize_reply(reply) == "", repr(reply)


@pytest.mark.parametrize("reply", DEGENERATE_ECHO)
def test_history_format_echo_matrix(reply):
    """带内部历史抬头的整行回声，生成侧判回声拦截；清洗兜底也不留内部抬头。"""
    assert classify_reply(reply) == ECHO, repr(reply)
    cleaned = sanitize_reply(reply)
    assert "[今天" not in cleaned and "某人：" not in cleaned, repr(cleaned)


def test_empty_and_whitespace_outbound_blocked():
    assert is_outbound_text("") is False
    assert is_outbound_text("   \n\t ") is False


@pytest.mark.parametrize("reply", VALID_REPLIES)
def test_valid_replies_not_blocked(reply):
    assert classify_reply(reply) == OK, repr(reply)
    assert is_outbound_text(reply) is True, repr(reply)
    assert sanitize_reply(reply) == reply, repr(reply)


def _history(content: str):
    return [Message(
        msg_id="hist-1", chat_id="chat_123", chat_type="single", chat_name="某人",
        sender_id="u2", sender_name="某人", content=content,
        msg_type="text", timestamp=datetime(2026, 12, 15, 15, 17), raw={},
    )]


def test_verbatim_user_and_history_echo_detected():
    history = _history("这是历史里的一条用户原话")
    assert classify_reply(USER_ECHO, incoming_text=USER_ECHO) == ECHO
    assert classify_reply("这是历史里的一条用户原话", history=history) == ECHO
    # 短寒暄豁免正常对话
    assert classify_reply("你好", incoming_text="你好") == OK


# ── 输入派生复述（2026-12-31 截图事故的根因模型）────────────────────────
#: 合并了「文字请求 + 图片 OCR」的真实入站消息形态。
INCIDENT_INCOMING = (
    "吴佳丽：[消息1] 坤总，需要协助一下\n\n"
    "[消息2] [图片消息](mediaId=$iwEdAqNwbmcDAQTRAeIF0QJdBrCIk7Eu9I0AYAsEHTPRAGk)\n"
    '<card title="图片内容">\n'
    "联系IT老师重新下发AI服务器SQL数据库的权限，影响了使用，需要重启服务清理下\n"
    "吴佳丽：稍等试下\n"
    "</card>"
)
INCIDENT_ECHOES = [
    "[吴佳丽] 坤总，需要协助一下",       # 事故原样
    "【吴佳丽】坤总，需要协助一下",
    "吴佳丽：坤总，需要协助一下",
    "坤总，需要协助一下",               # 只抄多段消息的首行
    "[今天 10:44] 吴佳丽：坤总，需要协助一下",
    "[消息1] 坤总，需要协助一下",
    "联系IT老师重新下发AI服务器SQL数据库的权限",  # 抄 OCR 卡片里的一句
    "[吴佳丽] 坤总，需要协助一下 稍等",  # 抄完加个短尾巴
]
INCIDENT_VALID = [
    "收到，我马上重启一下数据库服务。",
    "好的，稍等我先看下具体报错日志。",
    "吴佳丽，这个需要确认一下 SQL 数据库的具体报错。",
    "你好", "收到", "👍",
]


@pytest.mark.parametrize("reply", INCIDENT_ECHOES)
def test_input_derived_echo_matrix(reply):
    """换发言人标签、只抄首行、抄 OCR 片段——统一由输入派生模型判定，不再逐案补正则。"""
    assert classify_reply(
        reply, incoming_text=INCIDENT_INCOMING, sender_name="吴佳丽"
    ) == ECHO, repr(reply)


@pytest.mark.parametrize("reply", INCIDENT_VALID)
def test_authored_reply_not_blocked_by_derived_model(reply):
    assert classify_reply(
        reply, incoming_text=INCIDENT_INCOMING, sender_name="吴佳丽"
    ) == OK, repr(reply)


# ── 自复读（2026-12-31 Jira 报工截图事故）──────────────────────────────
#: 截图原文：模型把「我确认下 Jira 报工 PIN 过期处理流程」改写 11 遍连发。
SELF_REPEAT_INCIDENT = (
    "我先确认下 Jira 里 PIN 流程。我确认一下 Jira 报工用的 PIN 过期处理流程。"
    "我查一下 Jira 报工 PIN 过期处理流程。我确认下 Jira 报工 PIN 过期处理流程。"
    "我查一下 Jira 报工 PIN 过期处理流程。我确认下 Jira 报工 PIN 过期处理流程。"
    "我确认下 Jira 报工用的 PIN 过期处理流程。我查一下 Jira 报工 PIN 过期处理流程。"
    "我查一下 Jira 报工 PIN 过期处理流程。我确认一下 Jira 报工 PIN 过期处理流程。"
    "我查一下 Jira 报工 PIN 过期处理流程。"
)
SELF_REPEAT_VALID = [
    "1. 打开钉钉\n2. 打开工作台\n3. 进入OA审批\n4. 搜索PIN续期\n5. 提交申请",
    "请先打开钉钉工作台，进入 OA 审批。然后搜索 PIN 续期，按提示填写过期时间和时长。最后提交等审批通过。",
    "第一步：打开钉钉。第二步：进入工作台。第三步：找到 OA 审批。第四步：提交申请。",
    "工时报工用的 PIN 过期这事，我这边没有直接续期的权限，得走 OA 审批流程。"
    "你先在钉钉工作台 OA 审批里提一个 PIN，说明下过期时间和需要延长的时长，"
    "审批通过后再填工时。模板，把报工系统的名称发我，我确认下流程。",
]


def test_self_repeat_incident_detected():
    assert is_self_repetitive(SELF_REPEAT_INCIDENT)
    assert classify_reply(SELF_REPEAT_INCIDENT, incoming_text="我们是在Jira上报的") == SELF_REPEAT


def test_self_repeat_dedupe_keeps_first_occurrence():
    deduped = dedupe_repeated_sentences(SELF_REPEAT_INCIDENT)
    assert deduped == "我先确认下 Jira 里 PIN 流程。我确认一下 Jira 报工用的 PIN 过期处理流程。"
    assert not is_self_repetitive(deduped)


@pytest.mark.parametrize("reply", SELF_REPEAT_VALID)
def test_normal_replies_not_blocked_by_self_repeat(reply):
    assert is_self_repetitive(reply) is False, repr(reply)
    assert classify_reply(reply) == OK, repr(reply)


def test_nonstream_self_repeat_retried_then_normal_reply():
    agent = _make_agent()
    agent.client = _FakeClient([_resp(SELF_REPEAT_INCIDENT), _resp("收到，我先帮你确认 Jira 的报工流程。")])
    reply = agent.process_message(_msg("我们是在Jira上报的"), history=[])
    assert agent.client.calls == 2
    assert reply.text == "收到，我先帮你确认 Jira 的报工流程。"
    # 纠正提示应进入第二次调用的消息里
    assert any("复读" in (m.get("content") or "") for m in agent.client.seen_messages[-1])


def test_nonstream_persistent_self_repeat_suppressed():
    agent = _make_agent()
    agent.client = _FakeClient([_resp(SELF_REPEAT_INCIDENT), _resp(SELF_REPEAT_INCIDENT)])
    reply = agent.process_message(_msg("我们是在Jira上报的"), history=[])
    assert agent.client.calls == 2
    assert reply.text == ""
    assert reply.already_sent is False


def test_stream_self_repeat_recalls_and_dedupes_progress():
    """流式复读：中途更新用去重文本（不把满屏复读推给用户），终态撤回并纠正重试。"""
    agent = _stream_agent()
    chunks = [SELF_REPEAT_INCIDENT[i:i + 18] for i in range(0, len(SELF_REPEAT_INCIDENT), 18)]
    agent.client = _FakeClient([
        iter([_chunk(c) for c in chunks] + [_chunk("", is_done=True)]),
        _resp("收到，我先帮你确认 Jira 的报工流程。"),
    ])
    reply = agent.process_message(_msg("我们是在Jira上报的"), history=[], enable_stream=True)
    assert agent.client.calls == 2
    assert reply.text == "收到，我先帮你确认 Jira 的报工流程。"
    agent.im_adapter.chat_message_recall.assert_called_once()
    for call in agent.im_adapter.chat_message_update.call_args_list:
        shown = call.kwargs.get("text", "")
        assert not is_self_repetitive(shown), shown


# ── 非流式主链路 ────────────────────────────────────────────────────────


class _FakeClient:
    def __init__(self, steps):
        self._steps = list(steps)
        self.calls = 0
        self.seen_messages = []

    def chat(self, messages, tools=None, stream=False, **_kw):
        self.calls += 1
        self.seen_messages.append(list(messages))
        return self._steps.pop(0)


def _resp(content=None):
    return LLMResponse(content=content, tool_calls=[], finish_reason="stop", usage={})


def _make_agent():
    from src.config import LlmAdvancedConfig, LlmConfig
    from src.llm.agent import LLMAgent
    cfg = LlmConfig()
    cfg.advanced = LlmAdvancedConfig()
    cfg.max_tool_rounds = 6
    cfg.system_prompt = "你是助手"
    agent = LLMAgent(config=cfg, client=None, tool_router=None, store=MagicMock())
    agent.tool_router = SimpleNamespace(
        execute=lambda *a, **k: None,
        get_available_tool_names=lambda: [],
        filter_schemas_by_names=lambda names: [],
        _tools={},
    )
    return agent


def _msg(content="帮我把这个流程抄送一下"):
    return Message(
        msg_id="m1", chat_id="chat_123", chat_type="single", chat_name="某人",
        sender_id="u1", sender_name="某人", content=content,
        msg_type="text", timestamp=datetime.now(),
    )


@pytest.mark.parametrize("bad", [
    "[今天 09:32] 某人：[卡片]",
    "[今天 09:12] 某人：好的，我来处理",
    "[图片消息]",
    ".",
    USER_ECHO,
])
def test_nonstream_degenerate_retried_then_normal_reply(bad):
    agent = _make_agent()
    agent.client = _FakeClient([_resp(bad), _resp("收到，我处理一下。")])
    reply = agent.process_message(_msg(), history=_history(USER_ECHO))
    assert agent.client.calls == 2
    assert reply.text == "收到，我处理一下。"


@pytest.mark.parametrize("bad", [
    "[今天 09:32] 某人：[卡片]",
    "[今天 09:12] 某人：好的，我来处理",
    "[卡片]",
    ".",
])
def test_nonstream_persistent_degenerate_suppressed(bad):
    agent = _make_agent()
    agent.client = _FakeClient([_resp(bad), _resp(bad)])
    reply = agent.process_message(_msg(), history=[])
    assert agent.client.calls == 2
    assert reply.text == ""
    assert reply.already_sent is False


def test_nonstream_input_derived_echo_retried_then_normal_reply():
    """事故端到端：带发言人标签的首行复述 → 纠正重试 → 正常答复。"""
    agent = _make_agent()
    agent.client = _FakeClient([
        _resp("[吴佳丽] 坤总，需要协助一下"),
        _resp("收到，我马上重启一下数据库服务。"),
    ])
    msg = _msg(INCIDENT_INCOMING)
    msg.sender_name = "吴佳丽"
    reply = agent.process_message(msg, history=[])
    assert agent.client.calls == 2
    assert reply.text == "收到，我马上重启一下数据库服务。"


def test_nonstream_persistent_input_derived_echo_suppressed():
    """纠正后仍复述 → 整条抑制，不刷新冷却、不标记已处理。"""
    agent = _make_agent()
    bad = "[吴佳丽] 坤总，需要协助一下"
    agent.client = _FakeClient([_resp(bad), _resp(bad)])
    msg = _msg(INCIDENT_INCOMING)
    msg.sender_name = "吴佳丽"
    reply = agent.process_message(msg, history=[])
    assert agent.client.calls == 2
    assert reply.text == ""
    assert reply.already_sent is False


# ── 流式链路 ────────────────────────────────────────────────────────────


def _stream_agent():
    agent = _make_agent()
    agent.im_adapter = MagicMock()
    agent.im_adapter.chat_message_send.return_value = {"msgId": "stream_m1"}
    agent.im_adapter.chat_message_recall.return_value = True
    return agent


def _chunk(content, is_done=False):
    return LLMStreamChunk(content=content, tool_calls=[], finish_reason=None, is_done=is_done)


def test_stream_input_derived_echo_recalls_placeholder_and_retries():
    agent = _stream_agent()
    bad = "[吴佳丽] 坤总，需要协助一下"
    agent.client = _FakeClient([
        iter([_chunk(bad), _chunk("", is_done=True)]),
        _resp("收到，我马上重启一下数据库服务。"),
    ])
    msg = _msg(INCIDENT_INCOMING)
    msg.sender_name = "吴佳丽"
    reply = agent.process_message(msg, history=[], enable_stream=True)
    assert agent.client.calls == 2
    assert reply.text == "收到，我马上重启一下数据库服务。"
    agent.im_adapter.chat_message_recall.assert_called_once()


@pytest.mark.parametrize("bad", [
    "[今天 09:32] 某人：[卡片]",
    "[图片消息]",
    ".",
    USER_ECHO,
])
def test_stream_degenerate_recalls_placeholder_and_retries(bad):
    """流式终态退化 → 撤回占位消息，注入纠正提示走下一轮非流式回复。"""
    agent = _stream_agent()
    agent.client = _FakeClient([
        iter([_chunk(bad), _chunk("", is_done=True)]),
        _resp("收到，我处理一下。"),
    ])
    reply = agent.process_message(_msg(), history=_history(USER_ECHO), enable_stream=True)
    assert agent.client.calls == 2
    assert reply.text == "收到，我处理一下。"
    agent.im_adapter.chat_message_recall.assert_called_once()
    for call in agent.im_adapter.chat_message_update.call_args_list:
        assert call.kwargs["text"] != bad or "收到" in call.kwargs["text"]


def test_stream_persistent_degenerate_suppressed():
    agent = _stream_agent()
    agent.client = _FakeClient([
        iter([_chunk("[卡片]", is_done=True)]),
        _resp("."),
    ])
    reply = agent.process_message(_msg(), history=[], enable_stream=True)
    assert reply.text == ""
    assert agent.im_adapter.chat_message_recall.call_count == 1  # 仅第一轮流式占位消息需撤回


def test_stream_valid_reply_delivered():
    agent = _stream_agent()
    agent.client = _FakeClient([iter([_chunk("收到，我处理一下。", is_done=True)])])
    reply = agent.process_message(_msg(), history=[], enable_stream=True)
    assert reply.already_sent is True
    agent.im_adapter.chat_message_recall.assert_not_called()
    assert agent.im_adapter.chat_message_update.call_args_list[-1].kwargs["text"] == "收到，我处理一下。"


# ── 工具直发出口 ────────────────────────────────────────────────────────


@pytest.mark.parametrize("bad", ["[卡片]", "[图片消息]", ".", "<tool_calls>x</tool_calls>"])
def test_send_message_tool_blocks_empty_shell(bad):
    from src.tools.chat import SendMessageTool
    dws = MagicMock()
    dws.chat_message_send.return_value = {"success": True}
    tool = SendMessageTool(dws=dws, store=None)
    result = tool.execute({"chat_id": "G1", "chat_type": "group", "text": bad})
    assert "error" in result
    dws.chat_message_send.assert_not_called()


@pytest.mark.parametrize("bad", ["[卡片]", "[图片消息]", "."])
def test_send_ding_tool_blocks_empty_shell(bad):
    from src.tools.business import SendDingTool
    dws = MagicMock()
    tool = SendDingTool(dws=dws)
    result = tool.execute({"users": "u1", "content": bad, "type": "app", "robot_code": "r1"})
    assert "error" in result
    dws.run.assert_not_called()
