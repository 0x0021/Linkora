"""无实义追问的 RAG query 回溯测试（2026-12-20 VPN 事故上游根因）。

追问「应该就是被清了」「什么原因呢」本身零信息，单独检索会捞弱相关文档；
必须回溯上一轮用户话题再检索。判定宁可漏判，不可误判含实体的正常查询。
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.llm.prompt_builder import _sanitize_rag_query, _is_meaningless_followup


def _h(*contents: str) -> list:
    return [SimpleNamespace(role='user', content=c) for c in contents]


class TestMeaninglessFollowupDetection:
    def test_纯追问被识别(self):
        for q in ("什么原因呢", "为什么", "怎么回事", "然后呢", "是吗", "怎么弄"):
            assert _is_meaningless_followup(q), q

    def test_纯回应被识别(self):
        for q in ("应该就是被清了", "可能过期了", "哦懂了", "好的", "明白了"):
            assert _is_meaningless_followup(q), q

    def test_含实体词的查询不被误判(self):
        for q in ("VPN 什么原因", "账号怎么申请", "打印机怎么连接", "WiFi 密码是什么"):
            assert not _is_meaningless_followup(q), q

    def test_长句不被误判(self):
        assert not _is_meaningless_followup("这个事情的原因到底是什么你能帮我查一下吗")


class TestFollowupQueryBacktrack:
    def test_无实义追问回溯上一轮用户话题(self):
        history = _h("我前半个月没上班 现在在家连vpn怎么都连不上", "应该就是被清了")
        out = _sanitize_rag_query("什么原因呢", history)
        assert "vpn" in out.lower(), out
        assert out != "什么原因呢"

    def test_事故真实链路回溯(self):
        history = _h(
            "徐老师 我前半个月没上班 现在在家连vpn怎么都连不上",
            "什么原因呢",
            "应该就是被清了",
        )
        out = _sanitize_rag_query("应该就是被清了", history)
        assert "vpn" in out.lower(), out

    def test_无历史时保持原查询(self):
        out = _sanitize_rag_query("什么原因呢", [])
        assert out == "什么原因呢"

    def test_历史全是图片或追问时不回溯(self):
        history = _h("[图片消息](mediaId=xxx)", "什么原因呢")
        out = _sanitize_rag_query("然后呢", history)
        assert out == "然后呢"

    def test_正常查询不受影响(self):
        history = _h("之前聊的是打印机")
        out = _sanitize_rag_query("VPN 怎么连接", history)
        assert out == "VPN 怎么连接"

    def test_抱怨消息回溯仍生效(self):
        history = _h("原始问题：VPN 怎么连", "没查")
        out = _sanitize_rag_query("你为什么没查", history)
        assert "VPN" in out
