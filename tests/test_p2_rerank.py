"""Phase 2 · P2-6：BGE 本地离线重排 测试。

覆盖：
- rerank 模块直接单测（mock CrossEncoder，不联网下载）：
  - reorder-only：仅调整顺序，原 score 字段不变
  - top_k 截断与候选窗口拼接
  - 空输入 / reranker 加载失败 → 返回原始顺序
  - 重排预测异常 → 降级原始顺序
- style.retrieve_relevant_knowledge 接线：
  - 关闭（默认）→ 不重排，顺序/score 不变
  - 开启且模型可用 → 顺序被重排，原相似度 score 保留
  - 重排异常 → 沿用原始顺序（不阻断主链路）
"""

from __future__ import annotations

import pytest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import src.llm.rerank as rerank_mod
from src.llm import style


@pytest.fixture(autouse=True)
def _reset_rerank_cache():
    """每个用例前清空模块级 lazy 缓存，防止用例间串扰。"""
    rerank_mod._clear_cache()
    yield
    rerank_mod._clear_cache()


# ----------------------------- 测试夹具 -----------------------------

class _FakeKbTool:
    def __init__(self, results):
        self._results = results

    def search(self, **kwargs):
        return {"success": True, "results": self._results}


class _FakeAgent:
    """驱动 style.retrieve_relevant_knowledge 的最小 agent。"""

    _rag_min_similarity = 0.5
    _rag_max_results = 5
    _rag_max_content_chars = 800

    def __init__(self, results, rerank_enabled=False):
        self.tool_router = SimpleNamespace(_tools={"kb_search": _FakeKbTool(results)})
        self._rerank_enabled = rerank_enabled
        self._rerank_model = "BAAI/bge-reranker-base"
        self._rerank_offline = False
        self._rerank_top_k = 10
        self._rerank_timeout = 2.0


class _FakeReranker:
    """mock CrossEncoder：predict 返回外部注入的打分序列。"""

    def __init__(self, scores):
        self._scores = scores

    def predict(self, pairs, show_progress_bar=False):
        assert len(pairs) == len(self._scores), "pairs/scores 长度不一致"
        return list(self._scores)


# --------------------- rerank 模块直接单测 ---------------------

def test_rerank_empty_returns_empty():
    assert rerank_mod.rerank("q", []) == []


def test_rerank_reorder_only_keeps_scores():
    """reorder-only：顺序按重排分降序，但原 content/score 字段完整保留。"""
    results = [
        {"content": "A 内容", "source": "docA", "score": 0.9},
        {"content": "B 内容", "source": "docB", "score": 0.6},
        {"content": "C 内容", "source": "docC", "score": 0.8},
    ]
    # 重排打分：让 C(0.9) > A(0.1) > B(0.05) → 期望顺序 [C, A, B]
    fake = _FakeReranker([0.1, 0.05, 0.9])
    with patch.object(rerank_mod, "get_reranker", return_value=fake):
        out = rerank_mod.rerank("query", results)
    assert [r["source"] for r in out] == ["docC", "docA", "docB"]
    # 原相似度 score 必须保留（用于阈值/引文页脚语义一致）
    assert [r["score"] for r in out] == [0.8, 0.9, 0.6]
    assert [r["content"] for r in out] == ["C 内容", "A 内容", "B 内容"]


def test_rerank_top_k_truncates_and_concat():
    """top_k < 总数：候选窗口重排后截断，尾部未参与重排者原序拼接。"""
    results = [
        {"source": "d0", "score": 0.1, "content": "c0"},
        {"source": "d1", "score": 0.2, "content": "c1"},
        {"source": "d2", "score": 0.3, "content": "c2"},
        {"source": "d3", "score": 0.4, "content": "c3"},
    ]
    # 候选窗口 top_k=2 → 仅 d0,d1 参与重排；重排打分 [0.5, 0.2] 顺序不变
    fake = _FakeReranker([0.5, 0.2])
    with patch.object(rerank_mod, "get_reranker", return_value=fake):
        out = rerank_mod.rerank("q", results, top_k=2)
    assert [r["source"] for r in out] == ["d0", "d1", "d2", "d3"]


def test_rerank_load_failure_returns_original():
    """reranker 加载失败（返回 None）→ 原始顺序。"""
    results = [
        {"source": "d0", "score": 0.1, "content": "c0"},
        {"source": "d1", "score": 0.9, "content": "c1"},
    ]
    with patch.object(rerank_mod, "get_reranker", return_value=None):
        out = rerank_mod.rerank("q", results)
    assert [r["source"] for r in out] == ["d0", "d1"]


def test_rerank_predict_exception_degrades():
    """reranker.predict 抛异常 → 降级原始顺序，不向上抛。"""
    results = [
        {"source": "d0", "score": 0.1, "content": "c0"},
        {"source": "d1", "score": 0.9, "content": "c1"},
    ]
    fake = MagicMock()
    fake.predict.side_effect = RuntimeError("boom")
    with patch.object(rerank_mod, "get_reranker", return_value=fake):
        out = rerank_mod.rerank("q", results)
    assert [r["source"] for r in out] == ["d0", "d1"]


def test_rerank_get_reranker_loads_and_caches():
    """get_reranker 成功加载后缓存，重复调用不复建。"""
    fake_cls = MagicMock(return_value=_FakeReranker([0.1]))
    with patch("sentence_transformers.CrossEncoder", fake_cls):
        r1 = rerank_mod.get_reranker("fake/model", offline=False)
        r2 = rerank_mod.get_reranker("fake/model", offline=False)
        assert r1 is r2  # 缓存复用
        assert fake_cls.call_count == 1  # 仅加载一次


def test_rerank_get_reranker_failure_returns_none():
    """get_reranker 在 load 抛异常时返回 None（不抛）。"""
    fake_cls = MagicMock(side_effect=ImportError("no torch"))
    with patch("sentence_transformers.CrossEncoder", fake_cls):
        assert rerank_mod.get_reranker("fake/model") is None


# --------------------- style 接线单测 ---------------------

def _sample_results():
    return [
        {"content": "VPN 配置步骤：第一步...", "source": "VPN手册", "score": 0.9, "id": 7},
        {"content": "补充说明文档内容", "source": "补充文档", "score": 0.6, "id": 8},
        {"content": "无关背景知识", "source": "背景文档", "score": 0.55, "id": 9},
    ]


def test_style_rerank_disabled_keeps_order():
    """默认关闭：结果顺序与原始一致，best_score 不变（零行为变更）。"""
    agent = _FakeAgent(_sample_results(), rerank_enabled=False)
    text, best = style.retrieve_relevant_knowledge(agent, "VPN 配置")
    assert best == 0.9
    # _MAX_DISPLAY 读配置（上限 4）：保留通过展示阈值的所有来源，顺序仍为原始最优
    cites = agent._last_kb_citations_raw
    assert len(cites) >= 1  # 不再硬编码 1 条
    assert cites[0].source == "VPN手册"
    assert "【相关知识】" in text


def test_style_rerank_enabled_reorders_preserves_score():
    """开启且模型可用：顺序重排，但原相似度 score 保留。"""
    # 让「背景文档」重排分最高排到最前（原本相似度最低）
    agent = _FakeAgent(_sample_results(), rerank_enabled=True)
    fake = _FakeReranker([0.1, 0.2, 0.95])
    with patch.object(rerank_mod, "get_reranker", return_value=fake):
        text, best = style.retrieve_relevant_knowledge(agent, "VPN 配置")
    cites = agent._last_kb_citations_raw
    # 顺序被重排：背景文档（原 score 0.55）排到第一
    assert cites[0].source == "背景文档"
    # 但 best_score 仍取原相似度最大值（0.9），语义不变
    assert best == 0.9
    # 重排后注入文本含被重排到前面的文档
    assert "背景文档" in text


def test_style_rerank_exception_degrades_to_original():
    """重排异常：沿用原始顺序，不阻断返回。"""
    agent = _FakeAgent(_sample_results(), rerank_enabled=True)
    fake = MagicMock()
    fake.predict.side_effect = RuntimeError("boom")
    with patch.object(rerank_mod, "get_reranker", return_value=fake):
        text, best = style.retrieve_relevant_knowledge(agent, "VPN 配置")
    # 异常降级：顺序保持原始，best 仍是 0.9
    assert best == 0.9
    assert agent._last_kb_citations_raw[0].source == "VPN手册"
    assert "【相关知识】" in text


def test_local_model_path_resolved_offline(tmp_path):
    """离线模式下 HF repo id 自动映射到随部署提供的本地模型目录。"""
    model_dir = tmp_path / "data" / "models" / "bge-reranker-base"
    model_dir.mkdir(parents=True)
    (model_dir / "config.json").write_text("{}", encoding="utf-8")
    with patch("src.paths.get_app_root", return_value=tmp_path):
        assert rerank_mod._resolve_local_model_path("BAAI/bge-reranker-base") == str(model_dir)
    assert rerank_mod._resolve_local_model_path("./my/model") == "./my/model"
    with patch("src.paths.get_app_root", return_value=tmp_path):
        assert rerank_mod._resolve_local_model_path("BAAI/not-present") == "BAAI/not-present"


def test_get_reranker_uses_resolved_local_path(tmp_path):
    """get_reranker 确实把 HF repo id 解析为本地路径后再交给 CrossEncoder。"""
    model_dir = tmp_path / "data" / "models" / "bge-reranker-base"
    model_dir.mkdir(parents=True)
    (model_dir / "config.json").write_text("{}", encoding="utf-8")
    fake_cls = MagicMock(return_value=_FakeReranker([0.9]))
    with (
        patch("src.paths.get_app_root", return_value=tmp_path),
        patch("sentence_transformers.CrossEncoder", fake_cls),
    ):
        assert rerank_mod.get_reranker("BAAI/bge-reranker-base", offline=True) is not None
    assert fake_cls.call_args.args[0] == str(model_dir)
    assert fake_cls.call_args.kwargs["local_files_only"] is True


def test_rerank_pair_includes_source_title():
    """标题参与 cross-encoder 打分，提升「在哪里 → 地址/入口」类命中。"""
    results = [{"content": "http://10.2.80.113/U9C", "source": "内部系统地址", "score": 0.6}]
    captured = {}

    class _CaptureReranker:
        def predict(self, pairs, show_progress_bar=False):
            captured["pairs"] = pairs
            return [0.9]

    with patch.object(rerank_mod, "get_reranker", return_value=_CaptureReranker()):
        rerank_mod.rerank("U9登录界面在哪里", results)
    assert captured["pairs"] == [("U9登录界面在哪里", "内部系统地址\nhttp://10.2.80.113/U9C")]


def test_search_top_k_decoupled_from_display_limit():
    """rag_max_results=1 时召回窗口仍扩大，展示条数仍按配置限制。"""
    agent = _FakeAgent(_sample_results(), rerank_enabled=False)
    agent._rag_max_results = 1
    tool = agent.tool_router._tools["kb_search"]
    orig_search = tool.search
    seen = {}

    def _spy(**kwargs):
        seen.update(kwargs)
        return orig_search(**kwargs)

    tool.search = _spy
    style.retrieve_relevant_knowledge(agent, "VPN 配置")
    assert seen["top_k"] >= 10
    assert len(agent._last_kb_citations_raw) == 1

    agent._rerank_top_k = 20
    style.retrieve_relevant_knowledge(agent, "VPN 配置")
    assert seen["top_k"] == 20


def test_strong_fulltext_low_score_displayed_raw():
    """强全文命中的精确问答块即使归一化分低于展示阈值 0.35 也应整块注入。"""
    exact = "Q: U9登录界面在哪里?\nA: U9 内网 地址：http://10.2.80.113/U9C/"
    results = [
        {
            "content": exact, "source": "内部系统导航手册",
            "score": 0.3333, "_strong_fulltext": True,
        },
        {"content": "泛泛审批内容", "source": "审批指南", "score": 0.62},
    ]
    agent = _FakeAgent(results, rerank_enabled=False)
    agent._rag_max_results = 1
    text, best = style.retrieve_relevant_knowledge(agent, "U9登录界面在哪里")
    assert "http://10.2.80.113/U9C/" in text
    assert "内部系统导航手册（33%）" in text
    assert best == 0.62
