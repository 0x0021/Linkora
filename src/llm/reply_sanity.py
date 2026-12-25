"""LLM 输出「是否人话」的统一判定（输出侧护栏的单一事实来源）。

2026-12-04 ~ 12-25 连续多起同类事故，形态各异但本质相同：弱模型把内部上下文
（历史消息格式行、媒体/卡片 UI 占位符、用户原话、system prompt）或退化空壳
（单个句点）当回复吐回，随后被当作有效回复发出、还把入站消息标记为已处理。

旧实现在 agent loop、sanitize_reply、工具直发等入口各补一条特判，口径分散、
依赖剥离顺序、清洗后出口漏网。本模块把「非人话」的识别收口到一处：

- :func:`classify_reply`：LLM 生成侧判定，返回原因码供纠正重试 / 整条抑制；
- :func:`is_outbound_text`：清洗后和工具直发的最后一道闸，只问「还剩不剩人话」。

原则：不靠启发式猜「模型想表达什么」，只做确定性的脚手架剥离与字符实质判定；
短寒暄（你好/收到/👍/¥100）不误伤。
"""
from __future__ import annotations

import re
from unicodedata import category

from src.utils.media_text import strip_media_refs

#: 内部历史消息格式头（prompt_builder 给历史 user 消息加的「[今天 11:45] 姓名：」）。
#: 正常对外回复绝不会以它开头，命中即认定模型在照抄内部上下文。
HISTORY_ECHO_HEADER = re.compile(
    r'^\[(?:今天|昨天|前天|\d{1,2}-\d{1,2})\s+\d{1,2}:\d{2}\]\s*[^：:\n]{1,40}[：:]\s*'
)

#: 媒体/卡片等 UI 占位符单 token（对齐 web/static/js/core/util.js::_EMPTY_FALLBACK
#: 与 src/utils/media_text.py::_BARE_MARKER）。
_PLACEHOLDER_TOKEN = (
    r'图片消息|视频消息|语音消息|文件|图片|视频|语音|卡片|应用消息|应用|'
    r'链接|通话|动态|位置|系统|媒体|消息|草稿'
)
_PLACEHOLDER_FRAGMENT = re.compile(
    rf'\[(?:{_PLACEHOLDER_TOKEN})\]'
    r'|\s*\(\s*(?:mediaId|fileId|file_id)\s*=\s*[^\s)\]]+\s*\)'
)
#: 工具调用/思考链 XML 块（sanitize_reply 会无条件清除，判空口径须一致）
_INTERNAL_XML_TAG = re.compile(
    r'<(?:tool_calls|thinking)\b[^>]*>.*?</(?:tool_calls|thinking)\s*>'
    r'|<(?:tool_calls|thinking|parameter)\b[^>]*/?>',
    re.IGNORECASE | re.DOTALL,
)
_NON_HUMAN_CHARS = re.compile(r'[\s\(\)\[\]\u200b-\u200f\ufeff]')

#: 判定结果原因码（空串 = 有效回复）
OK = ""
MEANINGLESS = "meaningless"  # 空壳：纯标点 / 纯占位符 / 纯媒体引用
ECHO = "echo"                # 回声：逐字复述用户原话，或照抄内部历史格式行


def strip_nonhuman_fragments(text: str) -> str:
    """剥掉所有「非人话」片段，只留可能的人类表达。

    仅用于判空，**不用于改写对外正文**：正文里的 ``[图片消息](mediaId=...)``
    仍要保留给下载/OCR 链路，不能在这里提前剥掉。
    """
    s = strip_media_refs(text or "", placeholder="")
    s = _INTERNAL_XML_TAG.sub("", s)
    s = _PLACEHOLDER_FRAGMENT.sub("", s)
    return _NON_HUMAN_CHARS.sub("", s)


def has_substantive_text(text: str) -> bool:
    """剥掉脚手架后是否还有实质字符（汉字/字母/数字/emoji/货币符号等）。"""
    s = strip_nonhuman_fragments(text)
    if not s:
        return False
    for c in s:
        cat = category(c)
        # 标点/分隔符/控制格式(P/Z/C)与数学修饰符号(Sm/Sk)不算实质；
        # emoji(So)、货币(Sc)、汉字/字母/数字均算（「👍」「¥100」「3楼」有效）。
        if not (cat[0] in {"P", "Z", "C"} or cat in {"Sm", "Sk"}):
            return True
    return False


def is_outbound_text(text: str) -> bool:
    """出站前最后一道闸：清洗后 / 工具直发文本是否仍是人话。

    只回答「是不是空壳」，不做语义判断：短回复、emoji、带占位符但有正文的
    混合消息（如「[图片] 请看这张截图」）均放行。
    """
    return has_substantive_text(text or "")


def classify_reply(
    reply: str,
    *,
    incoming_text: str = "",
    history: tuple | list = (),
) -> str:
    """判定 LLM 回复是否属于「非人话」，返回 :data:`OK` / :data:`MEANINGLESS` / :data:`ECHO`。

    Args:
        reply: 模型本轮产生的原始回复。
        incoming_text: 本轮用户原文，用于逐字复述判定。
        history: 本轮历史消息列表，用于逐字复述判定（含内部历史格式行回声）。
    """
    text = (reply or "").strip()
    if not text:
        return OK  # 空回复沿用调用方既有逻辑，不在此越权判

    # 1) 照抄内部历史格式行：「[今天 HH:MM] 姓名：原话」。
    #    无论抬头后是 [卡片] 空壳还是完整历史原话，都是回声——正常回复绝不带此抬头。
    m = HISTORY_ECHO_HEADER.match(text)
    if m:
        return MEANINGLESS if not has_substantive_text(text[m.end():]) else ECHO

    # 2) 空壳：纯标点/符号、纯媒体引用、纯 UI 占位符（含多个拼接）。
    if not has_substantive_text(text):
        return MEANINGLESS

    # 3) 逐字复述本轮或历史里的用户原话（≥8 字才判，短寒暄不拦）。
    if len(text) >= 8:
        candidates = [incoming_text]
        candidates.extend(getattr(h, "content", "") for h in (history or []))
        if any(isinstance(c, str) and c.strip() == text for c in candidates):
            return ECHO
    return OK
