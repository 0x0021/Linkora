"""动态注入段配额与 system prompt 去重测试。

覆盖：
- build_system_prompt 只注入一次 _ANTI_ECHO_DIRECTIVE（core 独立调用仍保留）
- cap_text_by_lines 按行截断、单行超限退化、追加标记
- RAG / 公共记忆 / 档案 / few-shot 超配额截断
- compact_ocr_for_prompt 历史投喂视图
- post_process_ocr_text 按行截断不劈行
"""
from __future__ import annotations

from types import SimpleNamespace

from src.llm.prompt_budget import (
    FEW_SHOT_MAX_CHARS,
    MEMORY_MAX_CHARS,
    PROFILE_MAX_CHARS,
    RAG_MAX_CHARS,
    TRUNCATE_MARK,
    cap_text_by_lines,
)


# ── 去重 ────────────────────────────────────────────────────────────────

def _prompt_agent(**over):
    cfg = SimpleNamespace(
        system_prompt="你是{user_name}的数字分身。",
        advanced=SimpleNamespace(max_chars_daily_chat=100, max_chars_tech_issue=300),
        dynamic_few_shot=False,
        few_shot_examples=[],
    )
    agent = SimpleNamespace(
        config=cfg,
        user_name="OWNER",
        user_dept="技术部",
        user_title="",
        org_name="示例公司",
        platform_id="dingtalk",
        few_shot_examples=[],
        _get_style_prompt=lambda: "",
    )
    for k, v in over.items():
        setattr(agent, k, v)
    return agent


def test_full_prompt_has_single_anti_echo_directive():
    from src.llm.system_prompt import (
        _ANTI_ECHO_DIRECTIVE,
        build_speaker_anchor,
        build_system_prompt,
    )

    prompt = build_system_prompt(_prompt_agent(), sender_name="某人")
    assert prompt.count(_ANTI_ECHO_DIRECTIVE) == 1
    # 仍在其后的近因位：speaker_anchor 之后紧邻（anchor 是全文最后一条）
    assert prompt.index(_ANTI_ECHO_DIRECTIVE) < prompt.index(build_speaker_anchor("某人", "OWNER"))


def test_core_still_contains_anti_echo_by_default():
    from src.llm.system_prompt import _ANTI_ECHO_DIRECTIVE, build_system_prompt_core

    prompt = build_system_prompt_core(_prompt_agent())
    assert prompt.count(_ANTI_ECHO_DIRECTIVE) == 1


# ── cap_text_by_lines ───────────────────────────────────────────────────

def test_cap_under_limit_unchanged():
    text = "第一行\n第二行"
    assert cap_text_by_lines(text, 100) == text


def test_cap_keeps_whole_lines_and_marks():
    text = "\n".join(f"第{i}行内容" for i in range(50))
    out = cap_text_by_lines(text, 40)
    assert out.endswith(TRUNCATE_MARK)
    body = out[: -len(TRUNCATE_MARK)].rstrip("\n")
    assert len(body) <= 40
    # 每行都完整，没有半行
    for line in body.split("\n"):
        assert line in text


def test_cap_single_overlong_line_falls_back_to_slice():
    text = "长" * 200
    out = cap_text_by_lines(text, 30)
    assert out.startswith("长" * 30)
    assert out.endswith(TRUNCATE_MARK)


# ── 各动态段配额 ─────────────────────────────────────────────────────────

class _Emb:
    enabled = True

    def embed(self, text):
        return [0.1] * 4


class _RagAgent:
    def __init__(self, knowledge: str):
        self._knowledge = knowledge

    def _get_embedding_client(self):
        return _Emb()

    def _is_document_query(self, query, q_emb=None):
        return True

    def _retrieve_relevant_knowledge(self, query, q_emb=None):
        return self._knowledge, 0.95


def test_rag_block_capped_but_result_keeps_full_text():
    from src.llm.rag_inject import inject_rag_knowledge

    long_kb = "\n".join(f"步骤{i}：操作说明内容{i}" for i in range(400))
    _, res = inject_rag_knowledge(
        query="这个流程怎么操作",
        system_content="",
        agent=_RagAgent(long_kb),
        rag_auto_inject=True,
        rag_intent_only=True,
        query_embedding=[0.1] * 4,
    )
    assert res.injected
    assert TRUNCATE_MARK in res.rag_block
    # 注入副本受控（上限 + 前言/边界余量），返回值仍保留全文供接地校验
    assert len(res.rag_block) < RAG_MAX_CHARS + 1500
    assert res.relevant_knowledge == long_kb


def test_public_memory_block_capped():
    from src.llm.memory_inject import inject_public_memories

    long_mem = {"content": "记忆条目" * 400, "similarity": 0.9}
    repo = SimpleNamespace(
        recall_memory=lambda *a, **k: [dict(long_mem), dict(long_mem)],
    )
    agent = SimpleNamespace(
        store=SimpleNamespace(_memory_repo=repo),
        _get_embedding_client=lambda: _Emb(),
    )
    _, res = inject_public_memories(
        query="请告诉我那个地址是什么",
        system_content="",
        agent=agent,
        query_embedding=[0.1] * 4,
    )
    assert res.injected
    assert res.block.count(TRUNCATE_MARK) <= 2
    # 注入条目总长有界（含前言与包裹标记余量）
    assert len(res.block) < MEMORY_MAX_CHARS + 1200


def test_contact_profile_block_capped(monkeypatch):
    from src.contact_profile import ContactProfile
    from src.llm import contact_profile_inject as cpi

    big = "很长的字段值" * 30
    profile = ContactProfile(
        name="某人", title="工程师", gender="女", office_location=big,
        employee_id=big, email=big,
    )
    monkeypatch.setattr(cpi, "_load_cached", lambda *a, **k: profile)
    monkeypatch.setattr(cpi, "_needs_recheck", lambda *a, **k: False)
    _, res = cpi.inject_contact_profile(
        query="你的工号是多少", system_content="", agent=SimpleNamespace(platform_id="dingtalk"),
        sender_id="u1", sender_name="某人",
    )
    assert res.injected
    assert len(res.block) <= PROFILE_MAX_CHARS + len(TRUNCATE_MARK) + 2


def test_few_shot_budget_caps_items():
    from src.llm.system_prompt import build_system_prompt

    examples = [
        {"user": "用户问题示例" * 25, "assistant": "主人回答示例" * 30}
        for _ in range(6)
    ]
    agent = _prompt_agent(few_shot_examples=examples)
    prompt = build_system_prompt(agent)
    assert "样例(主人原话风格参考)" in prompt
    body = prompt.split("样例(主人原话风格参考):", 1)[1].split("\n【", 1)[0]
    assert "更多样例已省略" in body
    # 样例块总长受控（仅计样例区，不含后续约束段）
    assert len(body) <= FEW_SHOT_MAX_CHARS + 50


# ── 历史 OCR 投喂视图 ─────────────────────────────────────────────────────

def test_compact_ocr_for_prompt_strips_wrapper_and_ui_chrome():
    from src.ocr_postprocess import compact_ocr_for_prompt

    raw = (
        "用户手打的一句话\n"
        "———— 图片识别内容 ————\n"
        '<card title="图片内容">\n'
        "餐票  申请\n"
        "提交\n"
        "返回\n"
        "备注\n"
        "关闭\n"
        "数量\n"
        "20\n"
        "</card>\n"
        "———— 图片识别内容结束 ————"
    )
    out = compact_ocr_for_prompt(raw)
    assert "———— 图片识别内容" not in out
    assert '<card title="图片内容">' in out
    assert "餐票申请" in out
    assert "提交" not in out
    assert "返回" not in out
    assert "关闭" not in out
    assert "备注" in out
    assert "\n20\n" in out  # 纯数字值不删
    assert out.startswith("用户手打的一句话")


def test_compact_ocr_for_prompt_noop_without_card():
    from src.ocr_postprocess import compact_ocr_for_prompt

    plain = "普通消息  有空格\n\n返回"
    assert compact_ocr_for_prompt(plain) == plain


# ── OCR 按行截断 ─────────────────────────────────────────────────────────

def test_post_process_ocr_text_truncates_on_line_boundary():
    from src.tools.parse_document import post_process_ocr_text

    lines = [f"字段{i}：内容内容内容{i}" for i in range(80)]
    raw = "\n".join(lines)
    out = post_process_ocr_text(raw, max_chars=100)
    assert "截断" in out
    body = out.split("\n…[OCR 内容过长已截断")[0]
    # 只保留了很多完整行，没有半截的「字段N：…」被切在中间
    for line in body.split("\n"):
        assert line in raw


# ── tool loop 预算护栏（2026-12-31 生产：tool 结果把下一轮顶到 21848）──────

def test_cap_tool_result_content_truncates_result_keeps_json():
    import json

    from src.llm.prompt_budget import TOOL_RESULT_MAX_CHARS, cap_tool_result_content

    payload = json.dumps(
        {"success": True, "result": "A" * 20000, "_tool": "web_search"},
        ensure_ascii=False,
    )
    out = cap_tool_result_content(payload, max_chars=2000)
    assert len(out) <= 2000 + 200
    parsed = json.loads(out)
    assert parsed["success"] is True
    assert parsed["_tool"] == "web_search"
    assert parsed["result"].endswith(TRUNCATE_MARK)
    # 未超限不改动
    small = json.dumps({"success": True, "result": "ok"})
    assert cap_tool_result_content(small, max_chars=TOOL_RESULT_MAX_CHARS) == small


def test_cap_tool_result_content_non_json_falls_back_to_slice():
    from src.llm.prompt_budget import cap_tool_result_content

    raw = "非 JSON 输出" * 1000
    out = cap_tool_result_content(raw, max_chars=300)
    assert len(out) <= 300
    assert out.endswith(TRUNCATE_MARK)


def test_enforce_tool_loop_budget_caps_and_omits_old_results():
    import json

    from src.llm.prompt_budget import (
        TOOL_RESULT_OMITTED,
        enforce_tool_loop_budget,
    )

    def est(s: str) -> int:
        return len(s or "") // 4

    big = json.dumps({"success": True, "result": "x" * 40000})
    messages = [
        {"role": "system", "content": "sys"},
        # 上一轮工具调用（assistant tool_calls ↔ tool 成对）
        {"role": "assistant", "content": None, "tool_calls": [{"id": "t1"}]},
        {"role": "tool", "tool_call_id": "t1", "content": big},
        # 最近一轮（必须保留）
        {"role": "assistant", "content": None, "tool_calls": [{"id": "t2"}]},
        {"role": "tool", "tool_call_id": "t2", "content": big},
    ]
    capped, omitted = enforce_tool_loop_budget(messages, max_tokens=2500, estimate_fn=est)
    assert capped == 2
    assert omitted == 1
    # 最早一轮被占位替换（结构仍在），最近一轮保留截断后的结果
    assert messages[2]["content"] == TOOL_RESULT_OMITTED
    assert messages[2]["tool_call_id"] == "t1"
    parsed = json.loads(messages[4]["content"])
    assert parsed["result"].endswith(TRUNCATE_MARK)


def test_estimate_tokens_calibrated_against_underestimate():
    """估算校准：原公式对线上模型低估 1~16%，统一乘 1.15 后单调且无低估偏移。"""
    from src.llm.history import TOKEN_ESTIMATE_CALIBRATION, estimate_tokens

    raw = int(1000 * 1.5)
    assert estimate_tokens("中" * 1000) == int(raw * TOKEN_ESTIMATE_CALIBRATION)
    assert TOKEN_ESTIMATE_CALIBRATION >= 1.1


def test_system_prompt_size_guard():
    """system prompt 总量护栏：精简后空配置 full ≤ 9000 估算 token，防规则再膨胀。"""
    from src.llm.history import estimate_tokens
    from src.llm.system_prompt import build_system_prompt

    prompt = build_system_prompt(_prompt_agent(), sender_name="张三")
    assert estimate_tokens(prompt) <= 9000
