"""无实质内容回复（退化输出）防呆回归测试。

2026-12-17 王小青事故：agnes-2.5-flash 对明确指令（「帮转给冯云飞」）退化输出
单个「.」（completion=2 token），被原样发给对方——既没办事，还把消息标记为
已处理，随后的图片消息只能基于图片内容反问「转给谁」。

修复：纯标点/符号回复（无任何实质字符）拦截 → 纠正重试一次 → 再犯整条抑制。
emoji（So）/货币（Sc）/数字/汉字均有语义，不受影响。
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

from src.llm.agent_steps.reply import _is_meaningless_reply
from src.models import Message


# ── 判定函数单元测试 ──────────────────────────────────────────────────


def test_meaningless_pure_punctuation_blocked():
    """纯标点/符号退化输出（「.」「。。。」「……」「~」等）一律判无实质内容。"""
    for t in [".", "。。。", "……", "？！~", ".。 .", "+", "="]:
        assert _is_meaningless_reply(t), repr(t)


def test_meaningless_media_placeholder_blocked():
    """纯媒体占位符与防复述口径一致：剥标记后无内容即判无效。"""
    assert _is_meaningless_reply("[图片消息](mediaId=@lQL...)") is True


def test_ui_placeholder_and_history_echo_blocked():
    """2026-12-25 事故：模型回声内部历史行「[今天 09:32] 某人：[卡片]」，
    清洗只剥头部把 [卡片] 当回复发出。纯 UI 占位符与带历史头的回声一律拦下。
    """
    from src.llm.agent_steps.reply import _is_verbatim_user_echo
    from src.llm.reply import sanitize_reply

    for t in ["[卡片]", "[图片]", "[文件]", "[今天 09:32] 某人：[卡片]"]:
        assert _is_meaningless_reply(t) is True, repr(t)
        assert _is_verbatim_user_echo(t, "", []) is True, repr(t)
    # 清洗层最后一道防线：即使绕过防呆，也不能把 [卡片] 留作正文
    assert sanitize_reply("[今天 09:32] 某人：[卡片]") == ""
    # 正常带实质内容的回复不误伤
    assert _is_meaningless_reply("[今天 09:32] 某人：好的，我来处理") is False


def test_valid_replies_not_blocked():
    """emoji / 货币 / 数字 / 汉字均含语义，不误伤。"""
    for t in ["收到", "👍", "❤️", "¥100", "3楼", "好的，已转给冯云飞"]:
        assert _is_meaningless_reply(t) is False, repr(t)


def test_empty_and_none_not_judged_here():
    """空/None 由调用方原有逻辑处理，本函数不越权判空。"""
    assert _is_meaningless_reply("") is False
    assert _is_meaningless_reply(None) is False


# ── 集成测试：拦截 → 重试 / 抑制 ─────────────────────────────────────


class _FakeClient:
    """可脚本化的 LLM client：按 step 序列返回响应，记录每次调用的 messages。"""

    def __init__(self, steps):
        self._steps = list(steps)
        self.calls = 0
        self.seen_messages = []

    def chat(self, messages, tools=None, stream=False, **_kw):
        self.calls += 1
        self.seen_messages.append(list(messages))
        return self._steps.pop(0)


def _resp(content=None):
    from src.llm.client import LLMResponse
    return LLMResponse(
        content=content, tool_calls=[], finish_reason="stop", usage={},
    )


def _make_agent():
    from src.config import LlmConfig, LlmAdvancedConfig
    cfg = LlmConfig()
    cfg.advanced = LlmAdvancedConfig()
    cfg.max_tool_rounds = 6
    cfg.system_prompt = "你是助手"
    agent = LLMAgentShim(cfg)
    return agent


def LLMAgentShim(cfg):
    from src.llm.agent import LLMAgent
    agent = LLMAgent(config=cfg, client=None, tool_router=None, store=MagicMock())
    agent.tool_router = SimpleNamespace(
        execute=lambda *a, **k: None,
        get_available_tool_names=lambda: [],
        filter_schemas_by_names=lambda names: [],
        _tools={},
    )
    return agent


def _msg():
    return Message(
        msg_id="m1", chat_id="chat_123", chat_type="single", chat_name="王小青",
        sender_id="u1", sender_name="王小青",
        content="2026-09-243928 这个变更流程的待办，帮转给冯云飞",
        msg_type="text", timestamp=datetime.now(),
    )


def test_degraded_dot_reply_retried_then_normal_reply_sent():
    """第一轮退化「.」→ 拦截纠正重试 → 第二轮正常回复发出。"""
    agent = _make_agent()
    agent.client = _FakeClient([
        _resp(content="."),                       # 退化输出
        _resp(content="好的，已把待办转给冯云飞。"),  # 重试后正常
    ])
    reply = agent.process_message(_msg(), history=[])
    assert agent.client.calls == 2, "应纠正重试一次"
    assert reply.text == "好的，已把待办转给冯云飞。"
    # messages 里应含专属纠正提示（而非防复述提示）
    assert any(
        "没有任何实质内容" in m.get("content", "")
        for call in agent.client.seen_messages for m in call
    )


def test_persistent_dot_reply_suppressed():
    """纠正后仍退化「.」→ 整条抑制，不发送任何文本。"""
    agent = _make_agent()
    agent.client = _FakeClient([
        _resp(content="."),
        _resp(content="。。。"),
    ])
    reply = agent.process_message(_msg(), history=[])
    assert agent.client.calls == 2
    assert reply.text == "", "纠正后仍无实质内容，应整条抑制"
    assert reply.already_sent is False


def test_history_echo_placeholder_retried_then_normal_reply_sent():
    """第一轮回声「[今天 09:32] 某人：[卡片]」→ 拦截纠正重试 → 第二轮正常回复。"""
    agent = _make_agent()
    agent.client = _FakeClient([
        _resp(content="[今天 09:32] 某人：[卡片]"),
        _resp(content="收到，我帮你处理一下。"),
    ])
    reply = agent.process_message(_msg(), history=[])
    assert agent.client.calls == 2
    assert reply.text == "收到，我帮你处理一下。"


def test_history_echo_placeholder_persistent_suppressed():
    """纠正后仍回声占位符 → 整条抑制，绝不把 [卡片] 发给对方。"""
    agent = _make_agent()
    agent.client = _FakeClient([
        _resp(content="[今天 09:32] 某人：[卡片]"),
        _resp(content="[卡片]"),
    ])
    reply = agent.process_message(_msg(), history=[])
    assert agent.client.calls == 2
    assert reply.text == ""


def test_emoji_reply_not_intercepted():
    """emoji 回复有语义，不拦截、不重试、直接发出。"""
    agent = _make_agent()
    agent.client = _FakeClient([_resp(content="👍")])
    reply = agent.process_message(_msg(), history=[])
    assert agent.client.calls == 1, "emoji 不应触发重试"
    assert reply.text == "👍"
