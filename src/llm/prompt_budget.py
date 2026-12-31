"""动态注入段配额 —— 防止 RAG / 记忆 / 档案 / few-shot 挤占输入预算。

背景：system prompt 规则骨架 + 历史消息 + 这些动态段共用 ``max_input_tokens``
（默认 15000）预算。旧实现只靠「事后砍历史 / 压 system 中段」兜底，动态段
本身没有上限——RAG 命中长文档、公共记忆条目冗长时，会把规则骨架挤进降级
压缩路径。这里给每段设独立硬上限，超限时按行截断并保留明确标记。

口径：按 ``estimate_tokens``（中文 1.5 tok/字、其他 0.4 tok/字）折算为字符
上限，取整偏紧以免中文场景超预算。
"""
from __future__ import annotations

import json

RAG_MAX_CHARS = 2000        # ≈ 3000 token
MEMORY_MAX_CHARS = 1000     # ≈ 1500 token
PROFILE_MAX_CHARS = 1000    # ≈ 1500 token（6 字段各限 120 字，正常远不触发；留足空间保住块尾规则行）
FEW_SHOT_MAX_CHARS = 1000   # ≈ 1500 token

#: 单条 tool result 的字符上限 —— 防 search_enterprise_* / web_search 之类大结果
#: 把 tool loop 下一轮请求顶爆（2026-12-31 生产：轮次1 16579 → 轮次2 21848，
#: +5269 全来自一条工具结果）。按行截断保留可读性，附明确截断标记。
TOOL_RESULT_MAX_CHARS = 6000
#: 超预算时「旧轮次」工具结果被替换成的占位文本（保留 role=tool 与 tool_call_id）。
TOOL_RESULT_OMITTED = "[早期工具结果已省略（上下文预算保护）]"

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


def cap_tool_result_content(content: str, max_chars: int = TOOL_RESULT_MAX_CHARS) -> str:
    """把单条 role=tool 的 content 截到 ``max_chars`` 以内（超限才处理）。

    尽量保留 JSON 外壳与关键字段（success/_tool/_ts/_instruction），只截 ``result``：
    - result 是字符串 → 直接按字符截断 + 截断标记后重编码；
    - result 是 dict/list → 序列化超限时截为字符串 + 标记；
    - 解析失败/结构异常 → 退化为对原文切片（stale 检查遇非法 JSON 会跳过）。
    """
    if not content or max_chars <= 0 or len(content) <= max_chars:
        return content
    try:
        parsed = json.loads(content)
    except (ValueError, TypeError):
        return content[: max(0, max_chars - len(TRUNCATE_MARK))] + TRUNCATE_MARK
    if not isinstance(parsed, dict):
        return content[: max(0, max_chars - len(TRUNCATE_MARK))] + TRUNCATE_MARK
    result = parsed.get("result")
    if isinstance(result, str):
        overhead = len(content) - len(result)
        keep = max(200, max_chars - overhead - len(TRUNCATE_MARK))
        if len(result) > keep:
            parsed["result"] = result[:keep] + TRUNCATE_MARK
            return json.dumps(parsed, ensure_ascii=False)
        return content
    if isinstance(result, (dict, list)):
        dumped = json.dumps(result, ensure_ascii=False)
        if len(content) > max_chars and len(dumped) > 200:
            budget = max(200, max_chars - (len(content) - len(dumped)) - len(TRUNCATE_MARK))
            parsed["result"] = dumped[:budget] + TRUNCATE_MARK
            return json.dumps(parsed, ensure_ascii=False)
    return content[: max(0, max_chars - len(TRUNCATE_MARK))] + TRUNCATE_MARK


def enforce_tool_loop_budget(messages: list[dict], max_tokens: int, estimate_fn) -> tuple[int, int]:
    """tool loop 追加工具结果后的预算护栏（就地压缩 ``messages``）。

    既有预算截断只在 ``PromptBuilder`` 首轮构建时执行一次；工具循环中
    ``messages.extend(tool_results)`` 之后无人复核，长工具结果会把下一轮请求
    直接顶过 ``max_input_tokens``（2026-12-31 生产 16:45 实测 16579 → 21848）。
    本函数补齐该缺口，分两级：
      1. 每条 role=tool 内容截到 ``TOOL_RESULT_MAX_CHARS``；
      2. 仍超预算时，把「最近一轮之外」的旧 tool 结果替换为占位文本
         （保留消息本体与 tool_call_id，维持 assistant(tool_calls) ↔ tool 的配对），
         从最早开始替换。

    返回 ``(截断条数, 省略条数)``，供调用方记日志。
    """
    truncated = 0
    for msg in messages:
        if msg.get("role") != "tool":
            continue
        old = msg.get("content") or ""
        new = cap_tool_result_content(old)
        if new != old:
            msg["content"] = new
            truncated += 1

    total = sum(estimate_fn(m.get("content") or "") for m in messages)
    if total <= max_tokens:
        return truncated, 0

    # 最近一轮工具结果 = 末尾连续的 role=tool 消息区间 [recent_start, len)
    recent_start = len(messages)
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].get("role") == "tool":
            recent_start = i
        elif recent_start < len(messages):
            break

    omitted = 0
    for i, msg in enumerate(messages):
        if total <= max_tokens:
            break
        if msg.get("role") != "tool" or i >= recent_start:
            continue
        old = msg.get("content") or ""
        if old == TOOL_RESULT_OMITTED:
            continue
        total -= estimate_fn(old)
        msg["content"] = TOOL_RESULT_OMITTED
        total += estimate_fn(TOOL_RESULT_OMITTED)
        omitted += 1
    return truncated, omitted
