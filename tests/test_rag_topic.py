"""RAG 主题锚点纠偏回归测试。

覆盖 2026-12-25「钉钉会议室满了」误答钉盘扩容事故及通用主题错位场景。
"""

from __future__ import annotations

from types import SimpleNamespace

from src.llm.rag import retrieve_relevant_knowledge
from src.llm.rag_topic import extract_topic_anchors, reorder_by_topic_anchors

# 精简语料：钉盘类文档占多数（高频「钉钉」「空间」「满了」），会议类文档少数
CORPUS = [
    ("钉盘空间管理说明", "适用于公司钉钉钉盘（个人空间、团队空间）的存储申请咨询。原则上不再统一扩容钉盘空间，建议清理过期文件。"),
    ("钉盘资源分配原则与管理规范", "钉盘满了后的影响：所有依赖钉盘存储的钉钉功能都将受到影响。钉盘主要用于日常协作，不统一扩容。"),
    ("钉盘扩容申请流程", "钉钉钉盘空间满了怎么办？请先清理重复文件，再向管理员提交说明。"),
    ("公司视频会议资源使用指南", "公司目前购买的付费视频会议并发资源有限，仅有 2 个并发付费会议室。涉及内部资源协调时，优先联系对应部门的资源协调人；紧急情况可联系兜底协调人。"),
    ("9F波士顿会议室视频会议使用教程", "请参考教程链接或视频教程。"),
    ("企业邮箱使用与管理规范", "企业邮箱用于日常办公沟通，附件与大文件请先确认。"),
]


def _hit(source: str, content: str, score: float = 0.5) -> dict:
    return {"source": source, "content": content, "score": score, "chunk_id": source}


def test_topic_anchors_pick_distinctive_term_over_generic_words():
    """「钉钉会议室满了」应提取「会议室」而非「钉钉 / 满了 / 怎么处理」。"""
    anchors = extract_topic_anchors("钉钉会议室满了，这个怎么处理？", CORPUS)
    terms = [t for t, _ in anchors]
    assert "会议室" in terms
    assert "满了" not in terms
    assert "这个" not in terms
    assert "怎么处理" not in terms
    assert "钉钉" not in terms  # 语料里几乎每篇都有，IDF 最低且被降权


def test_topic_anchors_for_dingpan_query():
    """钉盘类问题仍提取「钉盘 / 空间」，不被后续纠偏误伤。"""
    anchors = extract_topic_anchors("钉盘空间满了怎么办", CORPUS)
    terms = {t for t, _ in anchors}
    assert "钉盘" in terms
    assert "空间" in terms


def test_topic_anchors_empty_inputs():
    assert extract_topic_anchors("", CORPUS) == []
    assert extract_topic_anchors("怎么办 怎么处理 找谁", CORPUS) == []
    assert extract_topic_anchors("钉钉会议室满了", []) == []


def test_reorder_promises_topic_matching_candidates_and_keeps_group_order():
    """命中主题锚点的候选前置，组内保持原（cross-encoder）顺序、不改 score。"""
    dingpan = _hit("钉盘空间管理说明", "钉钉钉盘空间满了，原则上不再统一扩容", 0.587)
    guide = _hit("公司视频会议资源使用指南", "付费视频会议并发资源有限，仅有 2 个并发付费会议室", 0.507)
    tutorial = _hit("9F波士顿会议室视频会议使用教程", "会议室视频会议使用教程链接", 0.577)
    anchors = extract_topic_anchors("钉钉会议室满了，这个怎么处理？", CORPUS)
    out = reorder_by_topic_anchors([dingpan, guide, tutorial], anchors)
    assert [r["source"] for r in out] == [
        "公司视频会议资源使用指南",
        "9F波士顿会议室视频会议使用教程",
        "钉盘空间管理说明",
    ]
    assert [r["score"] for r in out] == [0.507, 0.577, 0.587]  # score 原样保留


def test_reorder_no_match_keeps_original_order():
    """全部候选都不命中主题锚点时保持原顺序，绝不清空候选。"""
    a = _hit("企业邮箱使用与管理规范", "附件与大文件", 0.6)
    b = _hit("内网服务器地址", "Jenkins 发版服务器", 0.5)
    anchors = extract_topic_anchors("钉钉会议室满了", CORPUS)
    assert reorder_by_topic_anchors([a, b], anchors) == [a, b]
    assert reorder_by_topic_anchors([a, b], []) == [a, b]


def _fake_agent(store, results: list[dict]):
    """构造最小 agent 供 retrieve_relevant_knowledge 调用（不加载重模型）。"""
    kb_tool = SimpleNamespace(
        store=store,
        search=lambda query, query_embedding=None, top_k=10, min_similarity=0.5: {
            "success": True, "results": list(results),
        },
    )
    return SimpleNamespace(
        _rag_min_similarity=0.5,
        _rag_max_results=1,
        _rag_max_content_chars=800,
        _rerank_enabled=False,
        tool_router=SimpleNamespace(_tools={"kb_search": kb_tool}),
    )


def test_retrieve_relevant_knowledge_corrects_meeting_room_misranking():
    """事故复现：重排把钉盘文档排第一时，注入层应把会议指南顶到 top1。"""
    dingpan = _hit("钉盘空间管理说明", "钉钉钉盘空间满了，原则上不再统一扩容，建议清理过期文件", 0.587)
    guide = _hit("公司视频会议资源使用指南", "付费视频会议并发资源有限，仅有 2 个并发付费会议室，优先联系部门资源协调人", 0.507)
    store = SimpleNamespace(conn=_FakeConn(CORPUS))
    agent = _fake_agent(store, [dingpan, guide])
    knowledge, _ = retrieve_relevant_knowledge(agent, "钉钉会议室满了，这个怎么处理？")
    assert "付费视频会议并发资源有限" in knowledge
    assert "不再统一扩容" not in knowledge


def test_retrieve_relevant_knowledge_resource_overlap_not_misleading():
    """「会议室资源」中泛词「资源」与钉盘文档重叠，不应压过主题词「会议室」。"""
    dingpan = _hit("钉盘资源分配原则与管理规范", "钉钉钉盘空间满了，原则上不再统一扩容", 0.554)
    guide = _hit("公司视频会议资源使用指南", "付费视频会议并发资源有限，仅有 2 个并发付费会议室，优先联系部门资源协调人", 0.576)
    anchors = extract_topic_anchors("我要开会，钉钉会议室资源满了，怎么办？", CORPUS)
    assert anchors[0][0] == "会议室"
    assert "资源" in [t for t, _ in anchors]
    store = SimpleNamespace(conn=_FakeConn(CORPUS))
    agent = _fake_agent(store, [dingpan, guide])
    knowledge, _ = retrieve_relevant_knowledge(agent, "我要开会，钉钉会议室资源满了，怎么办？")
    assert "并发付费会议室" in knowledge
    assert "不再统一扩容" not in knowledge


def test_retrieve_relevant_knowledge_dingpan_query_unchanged():
    """钉盘问题不被纠偏带偏到会议指南。"""
    dingpan = _hit("钉盘空间管理说明", "钉钉钉盘空间满了，原则上不再统一扩容", 0.754)
    guide = _hit("公司视频会议资源使用指南", "付费视频会议并发资源有限", 0.250)
    store = SimpleNamespace(conn=_FakeConn(CORPUS))
    agent = _fake_agent(store, [dingpan, guide])
    knowledge, _ = retrieve_relevant_knowledge(agent, "钉盘空间满了怎么办")
    assert "不再统一扩容" in knowledge
    assert "并发付费会议室" not in knowledge


def test_message_scaffold_and_vocative_not_treated_as_topic_anchor():
    """2026-12-31 VPN 误答 xCore 事故：人名/代词/合并脚手架不得成为主题锚点。"""
    corpus = CORPUS + [
        ("xCore版本服务器访问说明", "关键字：王工这个8800的网站为啥进不去了 sw 要密码"),
        ("公司内网 VPN 远程访问使用指南", "VPN 申请方法：访问钉钉工作台OA审批账号权限申请，填写事由与使用周期"),
        ("IT权限申请引导话术_RAG文档", "入口：钉钉 → 工作台 → OA审批 → 账号权限申请，系统名称示例 VPN"),
    ]
    query = (
        "[消息1] 王工，我得VPN好像上不去了，估计到期了，能帮我再开一下吗\n\n"
        "[消息2] 我这边没找到OA流程\n\n"
        "[消息3] 我没法填工时了"
    )
    anchors = extract_topic_anchors(query, corpus)
    terms = [t for t, _ in anchors]
    assert "vpn" in terms
    for noise in ("王工", "这边", "消息", "找到"):
        assert noise not in terms

    xcore = _hit("xCore版本服务器访问说明", "关键字：王工这个8800的网站为啥进不去了", 0.6376)
    vpn_guide = _hit("公司内网 VPN 远程访问使用指南", "VPN 申请方法：访问钉钉OA审批账号权限申请", 0.6590)
    out = reorder_by_topic_anchors([xcore, vpn_guide], anchors)
    assert out[0]["source"] == "公司内网 VPN 远程访问使用指南"


class _FakeConn:
    """只实现主题锚点纠偏所需的最小 SQL 查询契约。"""

    def __init__(self, rows: list[tuple[str, str]]):
        self._rows = rows

    def execute(self, sql: str):
        assert "kb_chunks" in sql
        return self

    def fetchall(self):
        return list(self._rows)
