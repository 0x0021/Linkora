"""钉钉 A2UI（AI 卡片）出站构造与适用性判定。

dws 的 A2UI 卡片是两步协议：
  1. ``chat message send-a2ui-card`` 创建（默认 flowStatus=PROCESSING），返回 bizId；
  2. ``chat message update-a2ui-card --flow-status FINISH`` 提交最终 delta 完结，
     否则卡片一直停在「生成中」。

本模块与 dws 解耦，只做纯数据转换：
- ``resolve_title_and_body`` 把回复文本（含内部 ``<card title="X">`` 标记）拆成标题与正文；
- ``build_card_messages`` 生成完整初始卡片（root Column → 标题 Text + 正文 Markdown）；
- ``build_card_finish_messages`` 生成 FINISH 收尾用的非空 delta（重放最终组件定义）；
- ``should_use_aicard`` 判定一段回复是否「适合用卡片发」（结构化、够长）。
"""
from __future__ import annotations

import json
import re
import uuid

# 钉钉公开 A2UI Catalog（AICard 协议固定地址）
CATALOG_ID = "https://dingtalk.com/card/a2ui/catalogs/public/catalog.json"

# 标题组件样式（取自钉钉公开卡片模板的通用写法，不硬编码颜色值）
TITLE_SIZE_TOKEN = "common_h1_text_style__font_size"
TITLE_COLOR_TOKEN = "common_level1_base_color"

# 自动升级为卡片的正文长度下限：短回复保留普通气泡，不打扰
AICARD_MIN_CHARS = 80

# 主结果组件 ID：同时用于 FINISH 时的 artifact 注解（会话摘要取它）
BODY_COMPONENT_ID = "body"
TITLE_COMPONENT_ID = "title"

_CARD_BLOCK_RE = re.compile(
    r'^\s*<card\s+title="([^"]*)"[^>]*>(.*?)(?:</card>|\Z)',
    re.DOTALL | re.IGNORECASE,
)
_CARD_TAG_RE = re.compile(r'</?card\b[^>]*>', re.IGNORECASE)

# 结构化块的行特征（只做最简单的行首判定，不做完整 markdown 解析）
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+\S")
_LIST_RE = re.compile(r"^\s{0,3}(?:[-*+]|\d{1,2}[.)])\s+\S")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")


def new_surface_id() -> str:
    """生成本次卡片的唯一 surfaceId（同一卡片的消息批次共用）。"""
    return f"linkora-{uuid.uuid4().hex[:16]}"


def resolve_title_and_body(text: str, title: str = "") -> tuple[str, str]:
    """把回复正文拆成 (标题, 正文)。

    优先取内部 ``<card title="X">…</card>`` 标记里的标题（天气等内置卡片走这条），
    否则沿用调用方给的标题（可为空串，表示卡片不出标题栏）。
    """
    text = (text or "").strip()
    title = (title or "").strip()
    m = _CARD_BLOCK_RE.match(text)
    if m and m.group(1).strip():
        title = m.group(1).strip()
        text = (m.group(2) or "").strip()
    if "<card" in text.lower():
        text = _CARD_TAG_RE.sub("", text).strip()
    return title, text


def _build_components(title: str, body: str) -> list[dict]:
    components: list[dict] = []
    children: list[str] = []
    if title:
        components.append({
            "id": TITLE_COMPONENT_ID,
            "component": "Text",
            "text": title,
            "bold": True,
            "maxLine": 40,
            "sizeToken": TITLE_SIZE_TOKEN,
            "colorToken": TITLE_COLOR_TOKEN,
        })
        children.append(TITLE_COMPONENT_ID)
    components.append({"id": BODY_COMPONENT_ID, "component": "Markdown", "content": body})
    children.append(BODY_COMPONENT_ID)
    components.insert(0, {
        "id": "root",
        "component": "Column",
        "align": "stretch",
        "children": children,
    })
    return components


def build_card_messages(title: str, body: str, surface_id: str) -> list[dict]:
    """完整初始卡片：createSurface（初始化空 dataModel）+ updateComponents。"""
    return [
        {
            "version": "v1.0",
            "createSurface": {
                "surfaceId": surface_id,
                "catalogId": CATALOG_ID,
                "dataModel": {},
            },
        },
        {
            "version": "v1.0",
            "updateComponents": {
                "surfaceId": surface_id,
                "components": _build_components(title, body),
            },
        },
    ]


def build_card_finish_messages(title: str, body: str, surface_id: str) -> list[dict]:
    """FINISH 收尾 delta：重放最终组件定义（静态卡片没有流式中间态）。"""
    return [{
        "version": "v1.0",
        "updateComponents": {
            "surfaceId": surface_id,
            "components": _build_components(title, body),
        },
    }]


def build_card_annotations(surface_id: str) -> list[dict]:
    """FINISH 时的组件注解：把正文标为 artifact，供服务端生成会话摘要。"""
    return [{
        "surfaceId": surface_id,
        "componentId": BODY_COMPONENT_ID,
        "type": "artifact",
    }]


def to_cli_content(messages: list[dict]) -> str:
    """转成 dws ``--content`` 期望的「JSON 字符串数组」。"""
    return json.dumps(
        [json.dumps(m, ensure_ascii=False) for m in messages],
        ensure_ascii=False,
    )


def should_use_aicard(text: str, *, min_chars: int = AICARD_MIN_CHARS) -> bool:
    """判断一段回复是否适合用 AI 卡片发（自动升级用）。

    条件：足够长（>= min_chars）且含结构性块——标题 / 表格 / 代码块，
    或至少 3 条列表项（清单/步骤/待办这类成型内容）。
    普通聊天短句、一两句排比、纯段落文字不升级，保留普通文本气泡。
    """
    text = (text or "").strip()
    if len(text) < min_chars:
        return False
    list_items = 0
    for line in text.splitlines()[:200]:
        stripped = line.lstrip()
        if _HEADING_RE.match(line) or stripped.startswith("```"):
            return True
        if _TABLE_SEP_RE.match(line):
            return True
        if _LIST_RE.match(line):
            list_items += 1
    return list_items >= 3
