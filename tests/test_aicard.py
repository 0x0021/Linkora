"""钉钉 AI 卡片（A2UI）出站测试。

覆盖四层：
1. 纯函数层：卡片 JSON 构造 / 标题拆分 / 适用性判定；
2. 执行引擎：``BaseIMAdapter.run(stdin_text=...)`` 通过 stdin 喂 JSON；
3. 适配器层：``chat_message_send_aicard`` 两步协议与失败语义；
4. 接线层：SendMessageTool ``msg_type=card`` 与 runtime 自动卡片化。
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.dws_adapter import DwsAdapter
from src.dws_adapter.aicard import (
    CATALOG_ID,
    build_card_annotations,
    build_card_finish_messages,
    build_card_messages,
    resolve_title_and_body,
    should_use_aicard,
    to_cli_content,
)
from src.im_adapter.errors import (
    IMAdapterError,
    IMAdapterNonRetryableError,
    IMAdapterPermissionError,
)

# 一条「适合卡片」的结构化长回复（3 条列表 + 备注，> 80 字）
LONG_CARD_TEXT = (
    "本周待办：\n"
    "- 周一上午：提交 Q1 预算复核表给财务\n"
    "- 周三下午：与客户确认交付排期并回填系统\n"
    "- 周五上午：整理周报，发到项目群并同步风险项\n"
    "备注：如有变动，请提前在群里同步我。"
)


# ------------------------------------------------------------------ 1. 纯函数层

def test_should_use_aicard_rejects_short_text():
    assert should_use_aicard("好的，收到") is False


def test_should_use_aicard_rejects_long_plain_paragraph():
    """长但无任何块级结构的纯段落不升级。"""
    assert should_use_aicard("这是一段纯文本。" * 30) is False


def test_should_use_aicard_accepts_long_list():
    assert len(LONG_CARD_TEXT) >= 80
    assert should_use_aicard(LONG_CARD_TEXT) is True


def test_should_use_aicard_accepts_heading_table_and_code():
    assert should_use_aicard("# 标题\n" + "内容" * 60) is True
    assert should_use_aicard("| 项 | 值 |\n|---|---|\n| a | 1 |\n" + "补充" * 40) is True
    assert should_use_aicard("```python\nprint(1)\n```\n" + "补充" * 40) is True


def test_should_use_aicard_single_list_item_is_not_enough():
    assert should_use_aicard("- 只有一条\n" + "补充说明" * 30) is False


def test_should_use_aicard_two_list_items_is_not_enough():
    text = "- 第一条待办事项说明\n- 第二条待办事项说明\n" + "补充说明" * 20
    assert len(text) >= 80
    assert should_use_aicard(text) is False


def test_resolve_title_and_body_extracts_card_markup():
    title, body = resolve_title_and_body('<card title="🌤 北京天气">\n- 晴 12℃\n</card>')
    assert title == "🌤 北京天气"
    assert body == "- 晴 12℃"
    assert "<card" not in body


def test_resolve_title_and_body_keeps_fallback_title():
    title, body = resolve_title_and_body("正文", "默认标题")
    assert title == "默认标题"
    assert body == "正文"


def test_build_card_messages_structure():
    msgs = build_card_messages("今日待办", "- 一\n- 二", "sid-1")
    assert len(msgs) == 2
    surface = msgs[0]["createSurface"]
    assert surface["surfaceId"] == "sid-1"
    assert surface["catalogId"] == CATALOG_ID
    assert surface["dataModel"] == {}
    comps = msgs[1]["updateComponents"]["components"]
    by_id = {c["id"]: c for c in comps}
    assert by_id["root"]["component"] == "Column"
    assert by_id["root"]["children"] == ["title", "body"]
    assert by_id["title"]["component"] == "Text"
    assert by_id["body"]["component"] == "Markdown"
    assert by_id["body"]["content"] == "- 一\n- 二"


def test_build_card_messages_without_title():
    msgs = build_card_messages("", "正文", "sid-2")
    comps = msgs[1]["updateComponents"]["components"]
    by_id = {c["id"]: c for c in comps}
    assert by_id["root"]["children"] == ["body"]
    assert "title" not in by_id


def test_finish_messages_have_no_create_surface_and_carry_annotation():
    finish = build_card_finish_messages("T", "B", "sid-3")
    assert len(finish) == 1 and "updateComponents" in finish[0]
    assert "createSurface" not in finish[0]
    ann = build_card_annotations("sid-3")
    assert ann == [{"surfaceId": "sid-3", "componentId": "body", "type": "artifact"}]


def test_to_cli_content_is_json_string_array():
    raw = to_cli_content(build_card_messages("T", "B", "sid-4"))
    outer = json.loads(raw)
    assert isinstance(outer, list) and len(outer) == 2
    assert all(isinstance(x, str) for x in outer)
    assert json.loads(outer[0])["createSurface"]["surfaceId"] == "sid-4"


# ------------------------------------------------------------------ 2. 执行引擎 stdin

def test_run_passes_stdin_text(monkeypatch):
    captured = {}

    class _Result:
        returncode = 0
        stdout = '{"success": true, "result": {"bizId": "b-1"}}'
        stderr = ""

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        captured["kw"] = kw
        return _Result()

    monkeypatch.setattr("src.im_adapter.base.subprocess.run", fake_run)
    adapter = DwsAdapter(cli_path="dws", dry_run=False)
    data = adapter.run(
        ["chat", "message", "send-a2ui-card", "--content", "-"],
        stdin_text='["{}"]', retries=0,
    )
    assert captured["kw"]["input"] == '["{}"]'
    assert data["result"]["bizId"] == "b-1"


# ------------------------------------------------------------------ 3. 适配器层

class _FakeCardDws(DwsAdapter):
    """记录 run 调用的最小 DwsAdapter 替身。"""

    def __init__(self, *, biz_id: str | None = "biz-1",
                 create_error: Exception | None = None,
                 finish_error: Exception | None = None,
                 dry_run: bool = False):
        self.cli_path = "dws"
        self.dry_run = dry_run
        self.profile = ""
        self.timeout = 30
        self.ai_tag_default = True
        self._biz_id = biz_id
        self._create_error = create_error
        self._finish_error = finish_error
        self.calls: list[tuple[list[str], dict]] = []

    def run(self, args, *a, **kw):
        self.calls.append((list(args), dict(kw)))
        if args[:3] == ["chat", "message", "send-a2ui-card"]:
            if self._create_error is not None:
                raise self._create_error
            result = {"openTaskId": "task-1"}
            if self._biz_id:
                result["bizId"] = self._biz_id
            return {"success": True, "result": result}
        if args[:3] == ["chat", "message", "update-a2ui-card"]:
            if self._finish_error is not None:
                raise self._finish_error
            return {"success": True, "result": {"flowStatus": "FINISH"}}
        raise AssertionError(f"unexpected dws args: {args}")


def test_send_aicard_group_creates_then_finishes():
    dws = _FakeCardDws()
    data = dws.chat_message_send_aicard(
        conversation_id="cid-group", title="今日待办", text=LONG_CARD_TEXT,
        at_all=True, at_open_dingtalk_ids="oid-1", reference_open_message_id="om-9",
    )
    assert data["result"]["bizId"] == "biz-1"
    assert len(dws.calls) == 2

    create_args, create_kw = dws.calls[0]
    assert create_args[:3] == ["chat", "message", "send-a2ui-card"]
    assert create_args[create_args.index("--conversation-id") + 1] == "cid-group"
    assert create_args[create_args.index("--content") + 1] == "-"
    assert "--at-all" in create_args
    assert create_args[create_args.index("--at-open-dingtalk-ids") + 1] == "oid-1"
    assert create_args[create_args.index("--reference-open-message-id") + 1] == "om-9"
    assert create_kw["retries"] == 0  # 建卡无幂等键，不自动重试
    sent = json.loads(create_kw["stdin_text"])
    assert isinstance(sent, list) and json.loads(sent[0])["createSurface"]["surfaceId"]

    finish_args, finish_kw = dws.calls[1]
    assert finish_args[:3] == ["chat", "message", "update-a2ui-card"]
    assert finish_args[finish_args.index("--biz-id") + 1] == "biz-1"
    assert finish_args[finish_args.index("--flow-status") + 1] == "FINISH"
    ann = json.loads(finish_args[finish_args.index("--a2ui-annotations") + 1])
    assert ann[0]["type"] == "artifact"
    finish_content = json.loads(finish_args[finish_args.index("--content") + 1])
    assert "createSurface" not in json.loads(finish_content[0])


def test_send_aicard_single_chat_uses_open_dingtalk_id():
    dws = _FakeCardDws()
    dws.chat_message_send_aicard(open_dingtalk_id="oid-peer", text=LONG_CARD_TEXT)
    args = dws.calls[0][0]
    assert args[args.index("--open-dingtalk-id") + 1] == "oid-peer"
    assert "--conversation-id" not in args
    assert "--at-all" not in args


def test_send_aicard_requires_target_and_text():
    dws = _FakeCardDws()
    with pytest.raises(ValueError):
        dws.chat_message_send_aicard(text="x")
    with pytest.raises(ValueError):
        dws.chat_message_send_aicard(conversation_id="cid", text="   ")


def test_send_aicard_missing_bizid_raises():
    dws = _FakeCardDws(biz_id=None)
    with pytest.raises(IMAdapterError):
        dws.chat_message_send_aicard(conversation_id="cid", text=LONG_CARD_TEXT)
    assert len(dws.calls) == 1  # 不尝试 FINISH


def test_send_aicard_dry_run_returns_without_finish():
    dws = _FakeCardDws(biz_id=None, dry_run=True)
    data = dws.chat_message_send_aicard(conversation_id="cid", text=LONG_CARD_TEXT)
    assert data["success"] is True
    assert len(dws.calls) == 1


def test_send_aicard_finish_failure_still_returns_success():
    dws = _FakeCardDws(finish_error=IMAdapterError("finish boom"))
    data = dws.chat_message_send_aicard(conversation_id="cid", text=LONG_CARD_TEXT)
    assert data["result"]["bizId"] == "biz-1"
    assert len(dws.calls) == 2


# ------------------------------------------------------------------ 4. SendMessageTool

def _make_tool(dws=None, store=None):
    from src.tools.chat import SendMessageTool
    dws = dws or MagicMock()
    return SendMessageTool(dws, store=store, self_user_id=""), dws


def test_send_message_tool_card_to_group():
    tool, dws = _make_tool()
    res = tool.execute({
        "chat_id": "cid-1", "chat_type": "group", "msg_type": "card",
        "title": "周报", "text": LONG_CARD_TEXT,
    })
    assert res["success"] is True
    assert res["msg_type"] == "card"
    dws.chat_message_send.assert_not_called()
    kwargs = dws.chat_message_send_aicard.call_args.kwargs
    assert kwargs["conversation_id"] == "cid-1"
    assert kwargs["open_dingtalk_id"] is None
    assert kwargs["title"] == "周报"


def test_send_message_tool_card_to_single_uses_peer_oid():
    store = MagicMock()
    store._blacklist_repo.is_conversation_blocked.return_value = False
    store._conversation_repo.get_conversation.return_value = {
        "peer_open_dingtalk_id": "oid-9",
    }
    tool, dws = _make_tool(store=store)
    res = tool.execute({
        "chat_id": "cid-2", "chat_type": "single", "msg_type": "card",
        "text": LONG_CARD_TEXT,
    })
    assert res["success"] is True
    kwargs = dws.chat_message_send_aicard.call_args.kwargs
    assert kwargs["open_dingtalk_id"] == "oid-9"
    assert kwargs["conversation_id"] is None


def test_send_message_tool_card_degrades_to_text_on_clear_failure():
    dws = MagicMock()
    dws.chat_message_send_aicard.side_effect = IMAdapterNonRetryableError("bad card")
    tool, _ = _make_tool(dws)
    res = tool.execute({
        "chat_id": "cid-3", "chat_type": "group", "msg_type": "card",
        "text": LONG_CARD_TEXT,
    })
    assert res["success"] is True
    dws.chat_message_send.assert_called_once()


def test_send_message_tool_card_unknown_outcome_not_resent():
    dws = MagicMock()
    dws.chat_message_send_aicard.side_effect = IMAdapterError("timeout?")
    tool, _ = _make_tool(dws)
    res = tool.execute({
        "chat_id": "cid-4", "chat_type": "group", "msg_type": "card",
        "text": LONG_CARD_TEXT,
    })
    assert res["success"] is True
    dws.chat_message_send.assert_not_called()


def test_send_message_tool_card_permission_error_degrades():
    dws = MagicMock()
    dws.chat_message_send_aicard.side_effect = IMAdapterPermissionError("denied")
    tool, _ = _make_tool(dws)
    res = tool.execute({
        "chat_id": "cid-5", "chat_type": "group", "msg_type": "card",
        "text": LONG_CARD_TEXT,
    })
    assert res["success"] is True
    dws.chat_message_send.assert_called_once()


def test_send_message_tool_card_empty_text_rejected():
    tool, _ = _make_tool()
    res = tool.execute({"chat_id": "cid-6", "chat_type": "group",
                        "msg_type": "card", "text": ""})
    assert "error" in res


# ------------------------------------------------------------------ 5. Runtime 自动卡片化

from src.platform.runtime import RuntimeMixin  # noqa: E402
import threading  # noqa: E402


class _FakeRuntime(RuntimeMixin):
    def __init__(self, *, aicard_enabled: bool = True, aicard_side_effect=None):
        self.config = SimpleNamespace(
            poller=SimpleNamespace(aicard_auto_enabled=aicard_enabled),
        )
        self.dws = MagicMock()
        self.dws.dry_run = False
        self.dws.supports_aicard = True
        self.dws.chat_message_send_aicard.side_effect = aicard_side_effect
        self.dws.chat_message_send_aicard.return_value = {
            "result": {"openTaskId": "task-card"},
        }
        self.poller = MagicMock()
        self._last_reply_send_ts = 0.0
        self._reply_send_throttle_lock = threading.Lock()
        self._reply_rate_limited_until = 0.0
        self._reply_send_min_interval = lambda: 0.0

    def send(self, **kw):
        return self._send_possibly_sharded(**kw)


def test_runtime_auto_aicard_upgrades_structured_long_reply():
    rt = _FakeRuntime()
    rt.send(chat_id="cid-1", reply_title="本周待办", filtered=LONG_CARD_TEXT,
            reply_uuid="u-1", group="cid-1")
    rt.dws.chat_message_send_aicard.assert_called_once()
    kwargs = rt.dws.chat_message_send_aicard.call_args.kwargs
    assert kwargs["conversation_id"] == "cid-1"
    assert kwargs["open_dingtalk_id"] is None
    rt.dws.chat_message_send.assert_not_called()


def test_runtime_auto_aicard_keeps_short_reply_as_text():
    rt = _FakeRuntime()
    rt.send(chat_id="cid-1", reply_title="回复", filtered="好的，收到。",
            reply_uuid="u-1", group="cid-1")
    rt.dws.chat_message_send_aicard.assert_not_called()
    rt.dws.chat_message_send.assert_called_once()


def test_runtime_auto_aicard_respects_config_switch():
    rt = _FakeRuntime(aicard_enabled=False)
    rt.send(chat_id="cid-1", reply_title="T", filtered=LONG_CARD_TEXT,
            reply_uuid="u-1", group="cid-1")
    rt.dws.chat_message_send_aicard.assert_not_called()
    rt.dws.chat_message_send.assert_called_once()


def test_runtime_auto_aicard_single_chat_uses_peer_oid():
    rt = _FakeRuntime()
    rt.send(chat_id="cid-2", reply_title="T", filtered=LONG_CARD_TEXT,
            reply_uuid="u-1", conversation_id="cid-2",
            aicard_open_dingtalk_id="oid-peer")
    rt.dws.chat_message_send_aicard.assert_called_once()
    kwargs = rt.dws.chat_message_send_aicard.call_args.kwargs
    assert kwargs["open_dingtalk_id"] == "oid-peer"
    assert kwargs["conversation_id"] is None
    rt.dws.chat_message_send.assert_not_called()


def test_runtime_auto_aicard_clear_failure_falls_back_to_text():
    rt = _FakeRuntime(aicard_side_effect=IMAdapterNonRetryableError("rejected"))
    rt.send(chat_id="cid-1", reply_title="T", filtered=LONG_CARD_TEXT,
            reply_uuid="u-1", group="cid-1")
    rt.dws.chat_message_send_aicard.assert_called_once()
    rt.dws.chat_message_send.assert_called_once()


def test_runtime_auto_aicard_unknown_outcome_does_not_resend_text():
    rt = _FakeRuntime(aicard_side_effect=IMAdapterError("timeout"))
    rt.send(chat_id="cid-1", reply_title="T", filtered=LONG_CARD_TEXT,
            reply_uuid="u-1", group="cid-1")
    rt.dws.chat_message_send_aicard.assert_called_once()
    rt.dws.chat_message_send.assert_not_called()


def test_runtime_auto_aicard_skipped_when_over_shard_limit():
    rt = _FakeRuntime()
    rt._reply_shard_limit = lambda: 50
    rt.send(chat_id="cid-1", reply_title="T", filtered=LONG_CARD_TEXT,
            reply_uuid="u-1", group="cid-1")
    rt.dws.chat_message_send_aicard.assert_not_called()
    rt.dws.chat_message_send.assert_called()


def test_group_dispatch_prefers_aicard_with_reference():
    """群聊：无 thread 时结构化长回复优先走卡片并带引用被回复消息。"""
    from src.models import Message
    from datetime import datetime

    rt = _FakeRuntime()
    rt._maybe_send_voice_reply = lambda *a, **k: None
    msg = Message(
        msg_id="om-1", chat_id="cid-g", chat_type="group", chat_name="群",
        sender_id="oid-a", sender_name="同事", content="整理待办",
        msg_type="text", timestamp=datetime.now(), raw={},
    )
    sent, result = rt._dispatch_reply_send(msg, "本周待办", LONG_CARD_TEXT, "u-1")
    assert sent is True
    rt.dws.chat_message_send_aicard.assert_called_once()
    kwargs = rt.dws.chat_message_send_aicard.call_args.kwargs
    assert kwargs["conversation_id"] == "cid-g"
    assert kwargs["reference_open_message_id"] == "om-1"
    rt.dws.chat_message_reply.assert_not_called()
