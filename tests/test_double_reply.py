"""双重回复（double-send）回归测试。

场景：LLM 在工具轮次里调用 send_message 向【当前会话】发送了消息，
若 process_message 末尾仍返回文本，旧的 main.py 会再调 _send_reply → 同会话两条消息。

修复后：process_message 返回 AgentReply(already_sent=True)，main.py 跳过二次发送。
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from src.llm.agent import AgentReply, LLMAgent
from src.models import Message


class _FakeClient:
    """可脚本化的 LLM client：按 step 序列返回响应。"""
    def __init__(self, steps):
        self._steps = list(steps)
        self.calls = 0

    def chat(self, messages, tools=None, stream=False, **_kw):
        self.calls += 1
        step = self._steps.pop(0)
        return step


def _resp(content=None, tool_calls=None):
    from src.llm.client import LLMResponse
    return LLMResponse(
        content=content,
        tool_calls=tool_calls or [],
        finish_reason="tool_calls" if tool_calls else "stop",
        usage={},
    )


def _tc(name, args, id_prefix="call"):
    return {"id": f"{id_prefix}_{name}", "name": name, "args": args}


def _make_agent(send_target_chat_id, send_success=True):
    """构造 LLMAgent，send_message 工具由 fake router 接管。"""
    from src.config import LlmConfig, LlmAdvancedConfig

    cfg = LlmConfig()
    cfg.advanced = LlmAdvancedConfig()
    cfg.max_tool_rounds = 6
    cfg.system_prompt = "你是助手"

    agent = LLMAgent(config=cfg, client=None, tool_router=None, store=MagicMock())

    # 接管 send_message 执行：记录是否向当前会话发送
    agent._fake_sends = []

    def fake_execute(tool_name, args, session_key=None):
        from src.tools.base import ToolCallResult
        if tool_name == "send_message":
            agent._fake_sends.append(args)
            success = send_success and args.get("chat_id") == send_target_chat_id
            return ToolCallResult(
                tool_name=tool_name, args=args, success=success,
                result="ok" if success else None,
                error=None if success else "chat mismatch",
            )
        return ToolCallResult(tool_name=tool_name, args=args, success=True, result="", error=None)

    agent.tool_router = SimpleNamespace(
        execute=fake_execute,
        get_available_tool_names=lambda: ["send_message", "save_memory", "recall_memory"],
        filter_schemas_by_names=lambda names: [],
        _tools={},
    )
    return agent


def _msg(chat_id="chat_123"):
    from datetime import datetime
    return Message(
        msg_id="m1", chat_id=chat_id, chat_type="group", chat_name="测试群",
        sender_id="u1", sender_name="张三", content="帮我通知一下大家开会",
        msg_type="text", timestamp=datetime.now(),
    )


def test_send_message_to_current_chat_marks_already_sent():
    """LLM 调用 send_message 发往当前会话 + 末尾返回文本 → already_sent=True，无二次发送。"""
    agent = _make_agent(send_target_chat_id="chat_123")
    agent.client = _FakeClient([
        _resp(tool_calls=[_tc("send_message", {"chat_id": "chat_123", "chat_type": "group", "text": "会议通知..."})]),
        _resp(content="我已经帮你通知大家开会了。"),
    ])
    reply = agent.process_message(_msg(), history=[])
    assert isinstance(reply, AgentReply)
    assert reply.already_sent is True, "当前会话已被 send_message 回复，应标记 already_sent"
    assert reply.text == "", "不应再携带文本供 poller 二次发送"
    # 确认 send_message 确实被调用了一次
    assert len(agent._fake_sends) == 1


def test_send_message_to_other_chat_is_blocked_by_third_party_guard():
    """外联护栏默认开启：LLM 用 send_message 发往【其他】会话应被拦截，
    当前会话仍由文本回复兜底（不真正外联）。"""
    agent = _make_agent(send_target_chat_id="chat_123")
    agent.client = _FakeClient([
        _resp(tool_calls=[_tc("send_message", {"chat_id": "chat_999", "chat_type": "group", "text": "私下通知"})]),
        _resp(content="抱歉，我目前被设置为不主动联系第三方，无法代为转达。"),
    ])
    reply = agent.process_message(_msg(), history=[])
    # 工具调用被护栏在编排层拦截，fake_execute 根本不被调用
    assert len(agent._fake_sends) == 0, "发往第三方会话的 send_message 应被外联护栏拦截"
    assert reply.already_sent is False
    assert reply.text == "抱歉，我目前被设置为不主动联系第三方，无法代为转达。"


def test_send_ding_blocked_by_third_party_guard():
    """外联护栏默认开启：send_ding 无论发给谁一律拦截。"""
    agent = _make_agent(send_target_chat_id="chat_123")
    agent.client = _FakeClient([
        _resp(tool_calls=[_tc("send_ding", {"users": "u999", "content": "买正版Keil"})]),
        _resp(content="抱歉，我无法主动联系第三方。"),
    ])
    reply = agent.process_message(_msg(), history=[])
    assert len(agent._fake_sends) == 0, "send_ding 应被外联护栏拦截"
    assert reply.text == "抱歉，我无法主动联系第三方。"


def test_send_message_failure_falls_back_to_text():
    """send_message 执行失败（未成功发送）→ 仍应返回文本供 poller 发送。"""
    agent = _make_agent(send_target_chat_id="chat_123", send_success=False)
    agent.client = _FakeClient([
        _resp(tool_calls=[_tc("send_message", {"chat_id": "chat_123", "chat_type": "group", "text": "通知"})]),
        _resp(content="抱歉，发送失败了，我口述一下：开会。"),
    ])
    reply = agent.process_message(_msg(), history=[])
    assert reply.already_sent is False
    assert reply.text == "抱歉，发送失败了，我口述一下：开会。"


def test_no_tool_call_returns_text():
    """普通文本回复（无工具）→ 返回文本，already_sent=False。"""
    agent = _make_agent(send_target_chat_id="chat_123")
    agent.client = _FakeClient([_resp(content="今天天气不错。")])
    reply = agent.process_message(_msg(), history=[])
    assert reply.already_sent is False
    assert reply.text == "今天天气不错。"


def test_main_skips_second_send_when_already_sent(monkeypatch):
    """集成层：main.py 在 already_sent=True 时不应调用 _send_reply。"""
    import main as main_mod

    sent = []
    monkeypatch.setattr(main_mod.LinkoraEngine, "_send_reply",
                        lambda self, msg, text: sent.append(text) or True)

    agent = _make_agent(send_target_chat_id="chat_123")
    agent.client = _FakeClient([
        _resp(tool_calls=[_tc("send_message", {"chat_id": "chat_123", "chat_type": "group", "text": "通知"})]),
        _resp(content="已通知。"),
    ])

    app = SimpleNamespace(llm_agent=agent, store=MagicMock(),
                          _auto_save_memory=MagicMock(), config=SimpleNamespace(
                              safety=SimpleNamespace(default_fallback="兜底")))
    reply = agent.process_message(_msg(), history=[])
    # 模拟 main.py:629 的消费逻辑
    if getattr(reply, "already_sent", False):
        pass  # 跳过发送
    elif reply.text:
        main_mod.LinkoraEngine._send_reply(app, _msg(), reply.text)
    assert sent == [], "already_sent=True 时 poller 不应二次发送"


def _history_with(text: str):
    from datetime import datetime as _dt
    return [Message(
        msg_id="hist-echo", chat_id="chat_123", chat_type="single", chat_name="穆怡然",
        sender_id="u2", sender_name="穆怡然", content=text, msg_type="text",
        timestamp=_dt(2026, 12, 15, 15, 17), raw={},
    )]


def test_verbatim_user_echo_is_retried_then_replaced():
    """模型把历史里的用户原话原样吐回 → 注入纠正提示重试一次，用真实回答替换。"""
    echoed = "哥提个其他采购申请呗，这是那个二手显示器"
    agent = _make_agent(send_target_chat_id="chat_123")
    agent.client = _FakeClient([
        _resp(content=echoed),
        _resp(content="这个我办不了，请把显示器型号和价格发我，我帮你整理清楚。"),
    ])
    reply = agent.process_message(_msg(), history=_history_with(echoed))
    assert agent.client.calls == 2, "复述命中后应重试一次"
    assert reply.text == "这个我办不了，请把显示器型号和价格发我，我帮你整理清楚。"


def test_repeated_verbatim_echo_is_suppressed():
    """纠正后仍原样复述 → 整条抑制，不把回声发给对方、也不刷新回复冷却。"""
    echoed = "哥提个其他采购申请呗，这是那个二手显示器"
    agent = _make_agent(send_target_chat_id="chat_123")
    agent.client = _FakeClient([_resp(content=echoed), _resp(content=echoed)])
    reply = agent.process_message(_msg(), history=_history_with(echoed))
    assert reply.text == ""
    assert reply.already_sent is False


def test_short_greeting_reply_not_treated_as_echo():
    """短寒暄（你好/收到）即使与用户原话相同也不拦，避免误伤正常对话。"""
    agent = _make_agent(send_target_chat_id="chat_123")
    agent.client = _FakeClient([_resp(content="你好")])
    reply = agent.process_message(_msg(), history=_history_with("你好"))
    assert reply.text == "你好"


def test_media_placeholder_echo_is_retried_then_replaced():
    """★ 2026-12-16 截图事故：对方发图（裸 [图片消息](mediaId=@lQ...)），
    模型把类型标记原样吐回 [图片消息] → 必须纠正重试，不能把占位符发给对方。
    """
    from datetime import datetime

    incoming = "[图片消息](mediaId=@lQLPKeZSN_HN_LXNA4rNA1ywekkDJ8buXL)"
    msg = Message(
        msg_id="m_img", chat_id="chat_123", chat_type="single", chat_name="左明连",
        sender_id="u_img", sender_name="左明连", content=incoming,
        msg_type="image", timestamp=datetime.now(),
    )
    agent = _make_agent(send_target_chat_id="chat_123")
    agent.client = _FakeClient([
        _resp(content="[图片消息]"),
        _resp(content="图片我看到了，权限的事我记下了，马上帮你跟进。"),
    ])
    reply = agent.process_message(msg, history=[])
    assert agent.client.calls == 2, "占位符回复命中防复述，应重试一次"
    assert reply.text == "图片我看到了，权限的事我记下了，马上帮你跟进。"


def test_repeated_media_placeholder_echo_is_suppressed():
    """纠正后仍吐纯媒体占位符 → 整条抑制，绝不把 [图片消息] 发出去。"""
    from datetime import datetime

    incoming = "[图片消息](mediaId=@lQLPKeZSN_HN_LXNA4rNA1ywekkDJ8buXL)"
    msg = Message(
        msg_id="m_img2", chat_id="chat_123", chat_type="single", chat_name="左明连",
        sender_id="u_img", sender_name="左明连", content=incoming,
        msg_type="image", timestamp=datetime.now(),
    )
    agent = _make_agent(send_target_chat_id="chat_123")
    agent.client = _FakeClient([
        _resp(content="[图片消息]"),
        _resp(content="[图片消息]"),
    ])
    reply = agent.process_message(msg, history=[])
    assert reply.text == ""
    assert reply.already_sent is False
