"""RAG 主题锚点纠偏：用词频区分度对齐查询与候选文档的主题。

为什么需要这一层（2026-12-25「钉钉会议室满了」误答钉盘扩容事故）：
- 向量召回与 cross-encoder 重排都会被「钉钉 + 满了 + 怎么处理」这类高频
  字面重叠带偏：真正的《公司视频会议资源使用指南》被压到《钉盘空间管理说明》
  之后，配上「唯一事实来源」的注入权重，模型只能照着钉盘扩容文档硬答。
- 根因不是注入权重，而是**主题错位**：查询的核心主题词（如「会议室」）
  在错配文档里一次都没出现。

做法（通用 IR 算法，不针对任何具体业务词写死）：
1. 用 jieba 把查询切成真实词（而非 2-gram 滑窗产生的「室满」「个怎」伪词），
   过滤停用词与疑问/意图词；
2. 按知识库语料计算每个词的文档频率与 IDF，取 IDF 最高的若干词作为主题锚点；
3. 对重排后的候选按「主题锚点 IDF 加权覆盖率」做一次**稳定排序**：
   覆盖率高的候选前置，同覆盖率组内保持 cross-encoder 原顺序；
   若全部候选都不命中，覆盖率全为 0，自然保持原顺序（不误杀）。

只调整顺序，不改写任何 score，对下游阈值/引文置信度完全透明。
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Iterable

logger = logging.getLogger(__name__)

# 疑问/意图/口语词：它们描述「怎么问」，不描述「问的是什么主题」。
# 主题词（会议室、钉盘、空间、视频会议、在线、VPN、打印机…）一律不在此列。
_TOPIC_STOP_WORDS = frozenset({
    "的", "了", "在", "是", "我", "有", "和", "就", "不", "都", "一", "个",
    "上", "也", "很", "到", "说", "要", "去", "你", "会", "着", "没有", "看",
    "好", "自己", "这", "他", "她", "它", "那", "吧", "吗", "呢", "啊", "嗯",
    "哦", "可以", "需要", "如何", "怎么", "什么", "哪里", "为什么", "多少",
    "哪个", "请", "谢谢", "感谢", "您好", "你好", "帮忙", "帮助",
    "我要", "请问", "一下", "这个", "那个", "处理", "解决", "怎么办", "怎么处",
    "找谁", "谁", "是否", "能不能", "可不可以", "告诉我", "能不能帮",
    "满了", "满", "满了怎么", "这个怎么", "怎么处理", "怎么解决",
    "找到", "好像", "估计", "没法", "知道", "看看", "确认", "咨询", "了解",
    "麻烦", "方便", "看一下", "查一下", "试一下", "问问",
})

_WORD_RE = re.compile(r"^[\w\u4e00-\u9fff]+$")
_MAX_ANCHORS = 3

# 多消息合并后的查询会带「[消息1]」「[图片消息](mediaId=…)」等脚手架，
# 直接分词会把「消息」当成主题词；先把这些结构标记清掉再提取锚点。
_SCAFFOLD_PATTERNS = (
    re.compile(r"\[消息\d+\]"),
    re.compile(r"\[今天[^\]]*\]"),
    re.compile(r"\[图片消息\]\([^)]*\)"),
    re.compile(r"\[图片识别中[^\]]*\]"),
)

# 只保留实词里的名词 / 动名词 / 英文术语。人称代词（这边）、人名（王工）、
# 副词（到期）、语气词等不能代表主题，否则会出现「王工」这种只因为某篇文档
# 的 FAQ 里出现过、就把无关文档顶到第一位的主题纠偏反效果。
_TOPIC_POS = frozenset({"n", "nz", "ng", "v", "vn", "eng"})


def _strip_scaffolding(query: str) -> str:
    q = query or ""
    for pat in _SCAFFOLD_PATTERNS:
        q = pat.sub(" ", q)
    return q


def _tokenize(query: str) -> list[str]:
    """分词并过滤停用词、人名/代词等非主题词，只留真实主题词。"""
    q = _strip_scaffolding(query)
    try:
        import warnings

        import jieba

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            import jieba.posseg as pseg
        jieba.setLogLevel(20)
        pairs = pseg.lcut(q)
    except (ImportError, OSError) as e:  # pragma: no cover - 分词失败降级为不纠偏
        logger.debug("[topic-anchor] jieba 不可用，跳过主题纠偏: %s", e)
        return []
    out: list[str] = []
    for pair in pairs:
        t = str(getattr(pair, "word", pair)).strip().lower()
        flag = str(getattr(pair, "flag", "x"))
        if (
            len(t) < 2
            or flag not in _TOPIC_POS
            or t in _TOPIC_STOP_WORDS
            or not _WORD_RE.match(t)
        ):
            continue
        out.append(t)
    # 去重且保持原顺序
    return list(dict.fromkeys(out))


def extract_topic_anchors(
    query: str,
    corpus: Iterable[tuple[str, str]],
    *,
    max_anchors: int = _MAX_ANCHORS,
) -> list[tuple[str, float]]:
    """从查询中提取 IDF 最高的主题锚点 ``[(词, idf), ...]``。

    ``corpus`` 为知识库语料 ``(title, content)`` 序列；IDF 以「出现该词的文档数」
    计算，高频泛词（钉钉、满了、怎么）自然降权，区分性主题词（会议室、钉盘）
    自然浮现。语料为空或查询无可用词时返回空列表。
    """
    terms = _tokenize(query)
    if not terms:
        return []
    docs = [(str(title or "").lower(), str(content or "").lower()) for title, content in corpus]
    n = len(docs)
    if n == 0:
        return []

    scored: list[tuple[str, float]] = []
    for term in terms:
        df = sum(1 for title, content in docs if term in title or term in content)
        if df == 0:
            # 查询词在全库一次都没出现：不是可靠锚点，跳过
            continue
        idf = math.log(1.0 + n / (1.0 + df))
        scored.append((term, idf))
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:max_anchors]


def reorder_by_topic_anchors(
    results: list[dict],
    anchors: list[tuple[str, float]],
) -> list[dict]:
    """按主题锚点 IDF 加权覆盖率稳定重排候选，组内保持输入（重排）顺序。

    覆盖率 = 命中的主题锚点 IDF 之和 / 全部锚点 IDF 之和，取 [0, 1]。
    这样「会议室 + 资源」双命中的文档会压过只命中泛词「资源」的文档，
    避免「我要开会，钉钉会议室资源满了」仍被钉盘文档带偏。
    全部候选都不命中时覆盖率全为 0，稳定排序保持原顺序，绝不清空候选。
    """
    if not anchors or not results:
        return results
    total = sum(idf for _, idf in anchors)
    if total <= 0:
        return results

    def _coverage(r: dict) -> float:
        text = f"{r.get('source', '')}\n{r.get('content', '')}".lower()
        return sum(idf for term, idf in anchors if term in text) / total

    return sorted(results, key=_coverage, reverse=True)
