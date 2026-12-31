"""把 LLM 回复文本清洗、切段，供本地 TTS 朗读。

清洗目标：TTS 只该念「人话」——Markdown 符号、链接、代码块、表格、emoji
一律剥掉；代码块 / 表格替换成一句口语化提示（原内容仍随文字消息发出，语音里
不逐字符念）。括号改成逗号停顿（模型词表不含括号会被跳过，顿挫全丢）；
连续标点压成一个，句尾保证有句读。数字保持原样（模型 rule_fsts 负责数字 /
日期 / 金额读法）。

英文由 ``spell_english`` 控制：MeloTTS 等双语模型直接保留英文原样（自然拼读）；
Matcha zh-baker 纯中文词表会把英文当 OOV 跳过，因此按字母音中文化逐个读出
（API → 诶批爱）。

切段目标：每段不超过 ``max_chars`` 个字符（默认 250，约 60 秒语音），
优先在句末标点断开，其次逗号，再退化为硬切；段间顺序与原文一致。
无标点的行（典型是列表项）结尾补句号，避免多行粘连成一句念。
"""
from __future__ import annotations

import html
import re

# 代码块 / 行内代码已单独处理；这里只处理剩余标记
_CODE_FENCE_RE = re.compile(r"```.*?```", re.S)
_INLINE_CODE_RE = re.compile(r"`([^`\n]*)`")
_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_BARE_URL_RE = re.compile(r"https?://[^\s)）]+|www\.[^\s)）]+")
_HTML_TAG_RE = re.compile(r"<[^<>]{1,200}>")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s*")
_QUOTE_RE = re.compile(r"^\s{0,3}>\s?")
_LIST_RE = re.compile(r"^\s{0,3}(?:[-*+]|\d+[.、)])\s+")
_HR_RE = re.compile(r"^\s*([-*_]\s*){3,}$")
_EMPHASIS_RE = re.compile(r"\*\*+|\*+|__+|~~+")
_UNDERSCORE_RE = re.compile(r"(?<![A-Za-z0-9])_(_?)|(_?)_(?![A-Za-z0-9])")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")
# emoji / 符号区（含变体选择符、零宽连接符、区域指示符）
_EMOJI_RE = re.compile(
    "["
    "\U0001F000-\U0001FAFF"
    "\U0001F1E6-\U0001F1FF"
    "\u2600-\u27BF"
    "\u2B00-\u2BFF"
    "\uFE0E\uFE0F\u200D"
    "\u2300-\u23FF"
    "]"
)
_PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[%％]")
_DEGREE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:℃|°C)")
_ENGLISH_WORD_RE = re.compile(r"[A-Za-z]+")
# Matcha zh-baker 词表是纯中文字典，英文 / 缩写会被 OOV 跳过（念不出声）。
# 因此统一按字母音「中文化」逐个读出（API → 诶批爱），保证不丢词。
LETTER_READINGS = {
    "A": "诶", "B": "比", "C": "西", "D": "迪", "E": "衣", "F": "艾弗",
    "G": "吉", "H": "艾尺", "I": "爱", "J": "杰", "K": "凯", "L": "艾勒",
    "M": "艾姆", "N": "恩", "O": "欧", "P": "批", "Q": "丘", "R": "阿",
    "S": "艾斯", "T": "梯", "U": "优", "V": "维", "W": "达布留",
    "X": "艾克斯", "Y": "歪", "Z": "贼",
}
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_MULTI_NEWLINE_RE = re.compile(r"\n{2,}")
# 句末切分：保留标点
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;])")
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[，,、：:])")
# 行尾已有这些标点就不再补句号（分号/冒号表示后面还有内容，也不能补）
_LINE_END_PUNCT = set("。！？!?；;：:，,、…～~.…")

CODE_HINT = "代码我发文字给你。"
TABLE_HINT = "表格内容我发文字给你。"


def _strip_markdown_table(text: str) -> tuple[str, bool]:
    """删除 Markdown 表格（含表头 / 分隔行 / 数据行），返回 (新文本, 是否命中)。"""
    lines = text.split("\n")
    out: list[str] = []
    hit = False
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        # 表头：当前行含 |，下一行是分隔行
        if ("|" in line and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1])):
            hit = True
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                i += 1
            continue
        out.append(line)
        i += 1
    return "\n".join(out), hit


def clean_text_for_tts(text: str, *, spell_english: bool = True) -> str:
    """清洗 Markdown / 链接 / 代码块 / 表格 / emoji，返回可朗读的纯文本。

    Args:
        text: LLM 回复原文。
        spell_english: True（Matcha 纯中文词表）把英文按字母音中文化读出；
            False（MeloTTS 双语模型）保留英文原样，交给模型自然拼读。

    清洗后为空串表示「没有可朗读内容」（例如回复全是代码块 / 只有表情），
    调用方应跳过语音、只发文字。
    """
    if not text:
        return ""
    s = html.unescape(text.replace("\r\n", "\n").replace("\r", "\n"))

    # 1) 代码块 → 提示（多个代码块只提示一次）
    code_hit = False

    def _code_repl(_m: re.Match[str]) -> str:
        nonlocal code_hit
        code_hit = True
        return "\n"

    s = _CODE_FENCE_RE.sub(_code_repl, s)

    # 2) 表格 → 提示
    s, table_hit = _strip_markdown_table(s)

    # 3) 行内代码保留内容，图片 / 链接 / URL / HTML 标签处理
    s = _INLINE_CODE_RE.sub(r"\1", s)
    s = _IMAGE_RE.sub("", s)
    s = _LINK_RE.sub(r"\1", s)
    s = _BARE_URL_RE.sub("", s)
    s = _HTML_TAG_RE.sub("", s)

    # 4) 逐行去掉标题 / 引用 / 列表 / 分隔线标记
    cleaned_lines: list[str] = []
    for raw in s.split("\n"):
        if _HR_RE.match(raw):
            continue
        line = _HEADING_RE.sub("", raw)
        line = _QUOTE_RE.sub("", line)
        line = _LIST_RE.sub("", line)
        cleaned_lines.append(line)
    s = "\n".join(cleaned_lines)

    # 4.5) 括号读不出停顿：改成逗号，语气更连贯
    s = re.sub(r"[（(]\s*", "，", s)
    s = re.sub(r"\s*[）)]", "，", s)

    # 4.6) 英文单词 / 缩写：Matcha 纯中文词表按字母读（原样会 OOV 跳过）
    if spell_english:
        s = _ENGLISH_WORD_RE.sub(
            lambda m: "".join(LETTER_READINGS.get(ch, "") for ch in m.group(0).upper()),
            s,
        )

    # 5) 强调 / 删除线 / 残留下划线
    s = _EMPHASIS_RE.sub("", s)
    s = _UNDERSCORE_RE.sub("", s)

    # 6) emoji 与图标符号
    s = _EMOJI_RE.sub("", s)

    # 7) 数字单位可读化
    s = _PERCENT_RE.sub(r"百分之\1", s)
    s = _DEGREE_RE.sub(r"\1摄氏度", s)

    # 8) 收尾：去残留 markdown 符号、压缩空白
    s = re.sub(r"[#*`~>|]+", " ", s)
    s = _MULTI_SPACE_RE.sub(" ", s)
    s = "\n".join(ln.strip() for ln in s.split("\n"))
    s = _MULTI_NEWLINE_RE.sub("\n", s).strip()

    # 8.5) 标点收尾：连续逗号压成一个；逗号紧挨句末标点时丢掉逗号
    s = re.sub(r"[，,]{2,}", "，", s)
    s = re.sub(r"[，,、]+(?=[。！？!?；;…])", "", s)
    s = re.sub(r"[，,]\s*\n", "\n", s)

    # 9) 正文里已无任何可读字符（例如回复全是代码块 / 表格 / 表情）→ 返回空串，
    #    调用方据此跳过语音只发文字；提示语只在正文仍有内容时追加，避免「只剩
    #    一句代码我发文字给你」的语音。
    if not re.search(r"[0-9A-Za-z\u4e00-\u9fff]", s):
        return ""
    hints: list[str] = []
    if code_hit:
        hints.append(CODE_HINT)
    if table_hit:
        hints.append(TABLE_HINT)
    if hints:
        s = s + "\n" + "".join(hints)
    return s


def _hard_split(chunk: str, max_chars: int) -> list[str]:
    """无标点可断时按字符上限硬切（不切坏代理对；按码点切）。"""
    return [chunk[i:i + max_chars] for i in range(0, len(chunk), max_chars)]


def _split_oversize(sentence: str, max_chars: int) -> list[str]:
    """把超过上限的单句按逗号 / 顿号等再切，仍超限则硬切。"""
    if len(sentence) <= max_chars:
        return [sentence]
    parts: list[str] = []
    for clause in _CLAUSE_SPLIT_RE.split(sentence):
        if not clause:
            continue
        if len(clause) <= max_chars:
            parts.append(clause)
        else:
            parts.extend(_hard_split(clause, max_chars))
    # 合并过碎的短句，减少语音段数
    merged: list[str] = []
    buf = ""
    for part in parts:
        if buf and len(buf) + len(part) > max_chars:
            merged.append(buf)
            buf = part
        else:
            buf += part
    if buf:
        merged.append(buf)
    return merged or [sentence[:max_chars]]


def split_text_for_tts(text: str, max_chars: int = 250) -> list[str]:
    """把清洗后的文本切成每段 ≤ ``max_chars`` 的朗读段，顺序不变。

    空文本返回 ``[]``；``max_chars`` 非法（≤0）时回落 250。
    行尾没有句读时补一个句号，避免列表项（「打印机在东侧」「报修电话 1234」）
    合成时被粘成一句念。
    """
    if not text or not text.strip():
        return []
    limit = max_chars if isinstance(max_chars, int) and max_chars > 0 else 250

    sentences: list[str] = []
    for para in text.split("\n"):
        para = para.strip()
        if not para:
            continue
        # 行尾补句读：闭合引号/括号开头也算缺标点（「他说“好”」→「他说“好”。」）
        if para[-1] not in _LINE_END_PUNCT:
            para += "。"
        for sent in _SENTENCE_SPLIT_RE.split(para):
            sent = sent.strip()
            if sent:
                sentences.extend(_split_oversize(sent, limit))

    segments: list[str] = []
    buf = ""
    for sent in sentences:
        if not buf:
            buf = sent
        elif len(buf) + len(sent) <= limit:
            buf += sent
        else:
            segments.append(buf)
            buf = sent
    if buf:
        segments.append(buf)
    return segments
