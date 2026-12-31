"""OCR 文本清洗 —— 字符与排版级的单一事实来源。

RapidOCR 逐行输出与聊天截图混有零宽字符、无意义空格、装饰符号、空行和
连续重复行。旧实现把清洗拆在两处（``parse_document.post_process_ocr_text``
与 ``message_loop`` 调用的 ``run_ocr_postprocess``），各维护一套正则、互不
复用，且配置总开关 ``enabled`` 从未生效。本模块把字符级紧凑收口到
:func:`compact_ocr_text`，两条链路共用。

结构化标记行（``<card>`` / ``———— 图片识别内容 ————`` / ``[图片消息](mediaId=...)`` /
不可信边界标记）原样保留：前端卡片渲染与输出侧护栏边界依赖它们。
"""
from __future__ import annotations

import logging
import re
from typing import Callable

logger = logging.getLogger(__name__)

# ── 字符级清洗规则 ──
_ZERO_WIDTH = re.compile(r"[\u200b\u200c\u200d\u200e\u200f\u2060\ufeff]")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_WS = re.compile(r"[ \t\u00a0]+")
_CJK = r"\u4e00-\u9fff\u3400-\u4dbf"
# OCR 在汉字之间、汉字与英数之间插入的空格几乎都是版面误识，不是词边界
_CJK_CJK_SPACE = re.compile(rf"([{_CJK}]) +([{_CJK}])")
_CJK_ASCII_SPACE = re.compile(
    rf"([{_CJK}]) +([A-Za-z0-9])|([A-Za-z0-9]) +([{_CJK}])"
)
_REPEAT_PUNCT = re.compile(r"([。，！？、；：…,.!?;:])\1+")
# 行首/行尾孤立装饰符号（不含 < > 以免误伤标记，结构行另有保护）
_EDGE_DECOR = re.compile(r"^[>»·•|+=~*\-_]+|[>»·•|+=~*\-_]+$")
_PURE_SYM = re.compile(r"^[\W_]+$")
# 结构标记行：前端卡片渲染、媒体引用、护栏边界均依赖，绝不改写
_STRUCTURAL_LINE = re.compile(
    r"^\s*(?:<card\b|</card>|————\s*图片识别内容|\[图片消息\]\(mediaId=|<<<[^>]*>>>)"
)

# ── 兼容保留的旧 Pipeline 步骤（配置参数不删，行为不变） ──
_FILLER_WORDS_RE = re.compile(
    r"\b(?:呃|啊|嗯|哦|噢|哎|哈|嘿嘿|那个|就是说|就是说呢|然后然后|"
    r"这个|这个嘛|这样|那样|反正|其实|怎么说呢|怎么说|那么|"
    r"对了|就是说嘛|嘛|吧|呢|啦|呀|哟|诶|咦|呵|喔)\b"
)
_CJK_EN_SPACE = re.compile(
    r"([\u4e00-\u9fff\u3400-\u4dbf])([A-Za-z0-9@#])|"
    r"([A-Za-z0-9@#])([\u4e00-\u9fff\u3400-\u4dbf])"
)


def compact_ocr_text(
    text: str,
    *,
    remove_invisible: bool = True,
    dedup_punctuation: bool = True,
    normalize_layout: bool = True,
) -> str:
    """对 OCR 文本做字符与排版级紧凑，保护结构化标记行。

    只做确定性、无语义损失的压缩，不改行顺序、不合并不同行、不删业务短句
    （「是」「无」「20」这类单字/数字值可能是表单答案）。

    Args:
        text: OCR 原始或半结构化文本。
        remove_invisible: 剔除零宽与不可见控制字符。
        dedup_punctuation: 压缩重复标点与行首尾孤立装饰符号。
        normalize_layout: 去空行与连续重复行。

    Returns:
        紧凑后的文本；结构标记行逐字保留。
    """
    if not text:
        return ""

    out: list[str] = []
    for raw_line in text.split("\n"):
        if _STRUCTURAL_LINE.match(raw_line):
            if not normalize_layout or not out or out[-1] != raw_line:
                out.append(raw_line)
            continue

        s = raw_line
        if remove_invisible:
            s = _ZERO_WIDTH.sub("", s)
            s = _CONTROL_CHARS.sub("", s)
        s = _WS.sub(" ", s).strip()
        s = _CJK_CJK_SPACE.sub(r"\1\2", s)
        s = _CJK_ASCII_SPACE.sub(r"\1\3\2\4", s)
        if dedup_punctuation:
            s = _REPEAT_PUNCT.sub(r"\1", s)
            s = _EDGE_DECOR.sub("", s).strip()
        if not s or _PURE_SYM.match(s):
            continue
        if normalize_layout and out and out[-1] == s:
            continue
        out.append(s)

    return "\n".join(out)


def _step_remove_fillers(text: str) -> str:
    """兼容步骤：口语填充词/语气词（主要服务语音转写，OCR 场景通常无匹配）。"""
    return _FILLER_WORDS_RE.sub("", text)


def _step_cjk_spacing(text: str) -> str:
    """兼容步骤：中文/英文/数字间补空格（默认关）。"""
    return _CJK_EN_SPACE.sub(r"\1\3 \2\4", text)


_PIPELINE_STEPS: list[tuple[str, Callable[[str], str]]] = [
    ("remove_fillers", _step_remove_fillers),
    ("cjk_spacing", _step_cjk_spacing),
]


def run_ocr_postprocess(text: str, min_chars: int = 5) -> tuple[str, bool]:
    """对 OCR 文本执行后处理管线，返回 ``(processed_text, skipped)``。

    步骤开关与总开关均受 ``config.yaml [ocr_postprocess]`` 控制；
    有效字符数 < min_chars 时 ``skipped=True``，提示调用方不投喂 LLM。
    """
    if not text or not text.strip():
        return "", True

    try:
        from src.shared_state import get_config
        cfg = get_config()
        ocfg = getattr(cfg, "ocr_postprocess", None)
    except Exception:
        logger.debug("无法加载 ocr_postprocess 配置，使用默认全开启", exc_info=True)
        ocfg = None

    enabled = True
    enabled_steps: dict[str, bool] = {}
    if ocfg is not None:
        enabled = bool(getattr(ocfg, "enabled", True))
        raw_steps = getattr(ocfg, "enabled_steps", {}) or {}
        if isinstance(raw_steps, dict):
            enabled_steps = raw_steps

    defaults = {
        "remove_invisible": True,
        "dedup_punctuation": True,
        "remove_fillers": True,
        "normalize_layout": True,
        "cjk_spacing": False,
    }

    result = text
    if enabled:
        result = compact_ocr_text(
            result,
            remove_invisible=enabled_steps.get("remove_invisible", defaults["remove_invisible"]),
            dedup_punctuation=enabled_steps.get("dedup_punctuation", defaults["dedup_punctuation"]),
            normalize_layout=enabled_steps.get("normalize_layout", defaults["normalize_layout"]),
        )
        for name, func in _PIPELINE_STEPS:
            if enabled_steps.get(name, defaults[name]):
                try:
                    result = func(result)
                except Exception:
                    logger.debug("OCR 后处理步骤 %s 失败，跳过", name, exc_info=True)

    effective = len(result.strip())
    if effective < min_chars:
        logger.info("OCR 后处理：文本过短（%d 有效字符 < %d），标记跳过 LLM", effective, min_chars)
        return result, True

    return result, False
