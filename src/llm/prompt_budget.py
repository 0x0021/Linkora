"""动态注入段配额 —— 防止 RAG / 记忆 / 档案 / few-shot 挤占输入预算。

背景：system prompt 规则骨架 + 历史消息 + 这些动态段共用 ``max_input_tokens``
（默认 15000）预算。旧实现只靠「事后砍历史 / 压 system 中段」兜底，动态段
本身没有上限——RAG 命中长文档、公共记忆条目冗长时，会把规则骨架挤进降级
压缩路径。这里给每段设独立硬上限，超限时按行截断并保留明确标记。

口径：按 ``estimate_tokens``（中文 1.5 tok/字、其他 0.4 tok/字）折算为字符
上限，取整偏紧以免中文场景超预算。
"""
from __future__ import annotations

RAG_MAX_CHARS = 2000        # ≈ 3000 token
MEMORY_MAX_CHARS = 1000     # ≈ 1500 token
PROFILE_MAX_CHARS = 1000    # ≈ 1500 token（6 字段各限 120 字，正常远不触发；留足空间保住块尾规则行）
FEW_SHOT_MAX_CHARS = 1000   # ≈ 1500 token

TRUNCATE_MARK = "…[内容过长已截断]"


def cap_text_by_lines(text: str, max_chars: int, *, mark: str = TRUNCATE_MARK) -> str:
    """按行截断到 ``max_chars`` 以内，尽量保留完整行。

    单行本身超限时退化为字符切片；被截断时追加 ``mark``。
    """
    if not text or max_chars <= 0 or len(text) <= max_chars:
        return text
    out: list[str] = []
    total = 0
    for line in text.split("\n"):
        add = len(line) + (1 if out else 0)
        if total + add > max_chars:
            break
        out.append(line)
        total += add
    kept = "\n".join(out).rstrip()
    if not kept:
        kept = text[:max_chars].rstrip()
    return kept + "\n" + mark
