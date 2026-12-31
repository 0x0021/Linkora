"""回复构建与主流程编排。

从 src.llm.agent._make_reply / _finish_reply / process_message /
extract_memories_from_conversation / summarize_conversation 拆出。
"""
from __future__ import annotations

import logging
import time

from src.constants import is_summary_noise_message
from src.llm.agent_reply import AgentReply
from src.llm.client import LLMResponse
from src.llm.exceptions import LLMProcessingError, LLMRateLimitExhaustedError
from src.llm.usage_ledger import purpose_scope
from src.llm.rag_strict import resolve_strict_mode
from src.llm.prompt_budget import enforce_tool_loop_budget
from src.llm.reply import enforce_brevity, gate_reply, strip_internal_artifacts
from src.llm.reply_helper import ensure_complete_reply
from src.llm.reply_sanity import ECHO, MEANINGLESS, SELF_REPEAT, classify_reply
from src.llm.reaction_resolution import (
    build_resolution_note,
    collect_owner_resolved_msg_ids,
)
from src.im_adapter.errors import IMAdapterError
from src.models import Message
from src.utils.llm_json import extract_json
from src.utils.request_id import request_id_scope

logger = logging.getLogger(__name__)


#: ── 输入派生复述防呆（2026-12-15 / 12-31 事故）─────────────────────────
#: 弱模型面对「图片 + 文字」「转发/截图 OCR」时，可能把输入侧的句子换个发言人
#: 标签（如「[吴佳丽] 坤总，需要协助一下」）或只抄首行当回复吐回。
#: 这既没完成请求，还会刷新回复冷却，把真正该处理的后续消息吞掉。
#: 判定口径统一见 src.llm.reply_sanity.classify_reply（输入派生模型）。
_ECHO_CORRECTION_NOTE = (
    "【防复述纠正】你上一条回复是从输入消息里抄来的（可能换了发言人标签、"
    "或只抄了其中一行），没有给出任何新答复。"
    "请重新判断对方要你做什么：需要工具就调用工具，不需要就直接用「我」的口吻"
    "给出简明答复或说明缺什么信息。"
    "严禁复述对方原话、截图/OCR 或转发内容里的句子，"
    "严禁在回复里带 [姓名] / 【姓名】 / 姓名： / [消息N] 这类输入格式。"
)

#: ── 无实质内容防呆（2026-12-17 王小青事故）────────────────────────────
#: 弱模型对明确指令（「帮转给冯云飞」）退化输出单个「.」（completion=2 token），
#: 被原样发给对方——既没办事，还把消息标记成已处理，随后的图片消息只能
#: 基于图片内容反问「转给谁」。纯标点/符号回复不可能是有效回复。
_EMPTY_CORRECTION_NOTE = (
    "【纠正】你上一条回复没有任何实质内容（只剩标点或 [卡片] 这类占位符）。"
    "请重新判断对方要你做什么：需要工具就调用工具；能办就直接给出结果；"
    "信息不足就说明卡在哪、需要什么确认。禁止只回复标点或占位符，"
    "也禁止照抄内部历史消息格式行。"
)

#: ── 自复读纠正（2026-12-31 Jira 报工截图事故）────────────────────────────
#: 弱模型把同一句「我确认下…流程」改写成十来个近义句连发。这类输出有内容、
#: 不抄输入，旧护栏全部漏网；终态判定命中后按退化统一重试/抑制。
_REPEAT_CORRECTION_NOTE = (
    "【纠正】你上一条回复把同一句话反复改写成了很多句（模型复读），没有给出有效答复。"
    "请只输出一次结论：需要工具就调用工具；能办就直接给出简明答复；"
    "信息不足就说明卡在哪、需要什么确认。严禁重复同一句话或近义句。"
)

#: 退化原因码 → 日志/纠正话术的映射
_DEGENERATE_LABELS = {
    ECHO: "复述",
    SELF_REPEAT: "复读",
    MEANINGLESS: "退化输出",
}
_DEGENERATE_NOTES = {
    ECHO: _ECHO_CORRECTION_NOTE,
    SELF_REPEAT: _REPEAT_CORRECTION_NOTE,
    MEANINGLESS: _EMPTY_CORRECTION_NOTE,
}


def _is_verbatim_user_echo(reply: str, incoming_text: str, history) -> bool:
    """判定兼容包装：统一口径见 src.llm.reply_sanity.classify_reply。"""
    return classify_reply(reply, incoming_text=incoming_text, history=history) == ECHO


def _is_meaningless_reply(reply: str) -> bool:
    """判定兼容包装：统一口径见 src.llm.reply_sanity.classify_reply。"""
    return classify_reply(reply) == MEANINGLESS


def _owner_ids_from_adapter(adapter) -> set[str]:
    """从适配器取主人自身的 user id 集合（openDingTalkId/userId/unionId/staffId 等）。

    用于判定 reaction 是否由主人本人发出。取不到（适配器未实现 / 抛错 / 个人钉钉模式）
    返回空集合——此时仅依赖 owner_name 匹配，仍能在绝大多数 1:1 / 群聊场景正确识别主人。
    """
    getter = getattr(adapter, "contact_user_get_self", None)
    if not callable(getter):
        return set()
    try:
        info = getter()
    except (IMAdapterError, OSError, RuntimeError, AttributeError):
        # 适配器未实现该能力 / CLI 调用失败：降级为空集合，仅依赖姓名匹配。
        logger.debug("[摘要] 读取当前用户标识失败，表情回应按姓名匹配", exc_info=True)
        return set()
    if not isinstance(info, dict):
        return set()
    ids: set[str] = set()
    for key in ("openDingTalkId", "openId", "userId", "unionId", "staffId",
                "userid", "open_id"):
        v = info.get(key)
        if isinstance(v, str) and v.strip():
            ids.add(v.strip())
    return ids


def make_reply(
    agent,
    text: str,
    already_sent: bool,
    routing_mode: str,
    routed_tools: list,
) -> AgentReply:
    """产出回复并附带本轮工具路由信息（供决策追踪）。"""
    reply = AgentReply(text=text, already_sent=already_sent)
    reply.routing_mode = routing_mode
    reply.routed_tools = sorted(routed_tools)
    if agent.skill_router and agent.skill_router.last_match:
        reply.skill_name = agent.skill_router.last_match.name
        reply.skill_source = agent.skill_router.last_match.source
    reply.confidence = getattr(agent, "_last_kb_best_score", None)
    reply.evidence_source = "kb" if getattr(agent, "_last_kb_hit", False) else None
    reply.citations = list(getattr(agent, "_last_kb_citations", []) or [])
    reply.best_chunk = reply.citations[0].snippet if reply.citations else None
    return reply


def finish_reply(
    agent,
    text: str,
    self_sent_to_current_chat: bool,
    routing_mode: str,
    routed_tools: list,
) -> AgentReply:
    """产出最终回复：若已通过工具自回复当前会话，则标记 already_sent 跳过发送。
    三级递进兜底：第3级时忽略 LLM 生成内容，用配置的硬编码兜底回复替换。"""
    if self_sent_to_current_chat:
        logger.info("[防双重回复] 已通过 send_message 回复当前会话，跳过文本二次发送")
        return make_reply(agent, "", True, routing_mode, routed_tools)
    fallback_level = getattr(agent._tl, "rag_empty_fallback_level", 0)
    if (agent._last_rag_empty and agent._rag_empty_fallback_enabled
            and fallback_level > agent._rag_max_retry_rounds):
        logger.warning("[RAG三级递进] 第3级强制兜底，替换 LLM 回复")
        fallback_reply = getattr(agent.config, "llm", None)
        if fallback_reply:
            fallback_text = getattr(fallback_reply, "rag_empty_fallback_reply",
                                    "知识库中暂未收录相关信息。")
        else:
            fallback_text = "知识库中暂未收录相关信息。"
        return make_reply(agent, fallback_text, False, routing_mode, routed_tools)
    clean = enforce_brevity(agent, text.strip())
    # 传 agent 让 enforce_brevity 读到真实长度上限配置（否则退回默认 150 字）
    clean = ensure_complete_reply(clean, agent.client,
                                  getattr(agent, "_auto_complete_enabled", True),
                                  agent=agent)
    clean, _gated = gate_reply(clean, agent.user_name, agent.user_title)
    if _gated:
        logger.info("[B闸门] 非流式回复命中末端闸门，已整句替换为安全模板")
    from src.llm.approval_guard import guard_approval_claim
    _guarded = guard_approval_claim(agent, clean)
    if _guarded != clean:
        logger.info("[审批防编造] 非流式回复命中防编造兜底，已替换为诚实模板")
        clean = _guarded
    return make_reply(agent, clean, False, routing_mode, routed_tools)


@request_id_scope(prefix="llm")
def process_message(
    agent,
    message: Message,
    history: list[Message] | None = None,
    disposition: str = "",
    intent_action: str = "llm",
    enable_stream: bool = False,
) -> AgentReply:
    """Agent 主链路编排器。"""
    from src.llm.agent_steps.rag_fallback import apply_rag_empty_fallback
    from src.llm.agent_steps.skill import activate_skills, apply_skill_round_limit
    from src.llm.agent_steps.routing_trace import (
        build_tool_call_assistant_message,
        finalize_trace,
        handle_discarded_tool_calls,
        maybe_converge_tools,
        record_routing_trace_pre,
    )
    from src.llm.agent_steps.stream import detect_stream_support, handle_stream_response

    history = history or []
    t_start = time.perf_counter()
    agent._last_action_intents = []
    agent._last_blocked_by_disabled_skill = []
    from src.llm.approval_guard import reset_turn_state
    reset_turn_state(agent)
    # 每轮新消息重置 RAG 状态，避免上一轮空 RAG 的激进清洗污染后续非 RAG 回复
    #（如天气工具中的「降水概率 60%」被误当成相关度分数删除）。
    agent._last_kb_query_intent = False
    agent._last_kb_hit = False
    agent._last_rag_empty = False
    agent._last_kb_relevant_knowledge = ""
    # 本轮原文透传给清洗层：逐字识别「模型把历史消息头部+原话复述进回复」
    # （2026-12-04 群聊截图事故），不靠启发式猜引文在哪里结束。
    agent._last_incoming_text = message.content if isinstance(message.content, str) else ""
    agent._last_sender_name = getattr(message, "sender_name", "") or ""

    # 用户回复「确认」且本会话有未过期的待确认操作：直接核销并执行，返回真实结果。
    # （对话历史不保存工具结果，跨轮次 LLM 拿不到 confirm_token，不能只靠 LLM 重调）
    from src.llm.confirmation_replay import try_replay_confirmation
    _replayed = try_replay_confirmation(agent, message)
    if _replayed is not None:
        return make_reply(agent, _replayed.text, False, "confirmation_replay",
                          [_replayed.tool_name])

    stream_supported = detect_stream_support(agent, enable_stream)

    query_vec = agent._embed_message(message.content)
    messages = agent._build_user_message(message, history, query_embedding=query_vec)

    # ★ RAG 严格问答模式（默认关）：开启后所有问答只走知识库，详见 src/llm/rag_strict.py。
    strict = resolve_strict_mode(agent)

    if strict.enabled:
        # 跳过三级递进兜底：其「降阈值重搜 / 引导追问 / 强制兜底文案」会引入
        # 非知识库表述（追问话术、通用兜底），与"仅依据 KB 作答"冲突。
        logger.info("[RAG严格模式] 本轮走知识库问答：禁用技能与非 KB 工具")
        activated = []
    else:
        apply_rag_empty_fallback(agent, message, messages, query_vec)
        activated = activate_skills(agent, message, messages, query_vec)

    tools = agent._select_tools(message.content, query_embedding=query_vec)
    if strict.enabled:
        # 只保留 kb_search（仍属知识库内检索）；其余工具（联网搜索、发消息、
        # 审批、天气…）会引入知识库之外的信息或产生副作用，严格模式下一律禁用。
        tools = [
            t for t in tools
            if t.get("function", {}).get("name") == "kb_search"
        ]
    routing_mode = agent._resolve_routing_mode()
    routed_tools = [t.get("function", {}).get("name") for t in tools]

    stages_pre = record_routing_trace_pre(
        agent, message, disposition, intent_action, routing_mode, routed_tools,
        activated, t_start,
    )
    max_rounds = apply_skill_round_limit(agent, activated, agent.config.max_tool_rounds, messages)

    self_sent_to_current_chat = False
    llm_latency_ms = 0.0
    llm_rounds = 0
    last_usage = None
    t_llm_start = None
    echo_retried = False

    def _mk_reply(text: str = "", already_sent: bool = False) -> AgentReply:
        return make_reply(agent, text, already_sent, routing_mode, routed_tools)

    def _done(text: str) -> AgentReply:
        return finish_reply(agent, text, self_sent_to_current_chat,
                            routing_mode, routed_tools)

    def _finalize(reply: AgentReply) -> AgentReply:
        return finalize_trace(agent, reply, t_start, stages_pre,
                              llm_latency_ms, llm_rounds, last_usage)

    def _handle_degenerate(reply: str, reason: str) -> bool:
        """非人话回复统一处置：纠正重试一次，之后整条抑制。True=已抑制，False=已注入纠正继续下一轮。"""
        nonlocal echo_retried
        logger.warning(
            "[防%s] LLM 回复无效，已拦截（%d 字）: %s",
            _DEGENERATE_LABELS.get(reason, "退化"),
            len(reply), reply[:60],
        )
        if not echo_retried and llm_rounds < max_rounds:
            echo_retried = True
            correction = _DEGENERATE_NOTES.get(reason, _EMPTY_CORRECTION_NOTE)
            messages.append({"role": "system", "content": correction})
            return False
        return True

    logger.info("LLM 代理正在处理来自 %s 的消息（轮次限制: %d，工具数: %d）",
                message.sender_name, max_rounds, len(tools))

    # ★ 严格问答模式未命中短路：知识库检索无结果时直接返回固定文案。
    #   这是"不编造"的硬保证——LLM 根本不被调用，不存在自由发挥的空间。
    if strict.enabled and not getattr(agent, "_last_kb_hit", False):
        logger.info("[RAG严格模式] 知识库未命中，短路返回未收录文案（不调用 LLM）")
        return _finalize(_mk_reply(strict.no_hit_reply))

    converge_threshold = agent.config.converge_after_tool_rounds
    converged = False

    for round_num in range(1, max_rounds + 1):
        try:
            if round_num > 1:
                stale_msg = agent._check_stale_tool_results(messages)
                if stale_msg:
                    messages.append({"role": "system", "content": stale_msg})
                    logger.info("[工具过期] 检测到过期工具结果，已注入提醒")

            if t_llm_start is None:
                t_llm_start = time.perf_counter()
            _t0 = time.perf_counter()

            use_stream = stream_supported and round_num == 1 and not tools
            with purpose_scope("reply"):
                response = agent.client.chat(messages, tools=tools, stream=use_stream)
            llm_latency_ms += (time.perf_counter() - _t0) * 1000
            llm_rounds = round_num

            if use_stream and hasattr(response, "__iter__"):
                from src.llm.stream_helper import StreamDegenerate
                stream_outcome = ""
                for item in handle_stream_response(response, message, agent, history=history):
                    stream_outcome = item
                if isinstance(stream_outcome, StreamDegenerate):
                    if _handle_degenerate(stream_outcome.text, stream_outcome.reason):
                        return _finalize(_mk_reply(text=""))
                    continue
                return _finalize(_mk_reply(already_sent=True))

            if isinstance(response, LLMResponse) and response.usage:
                last_usage = response.usage
        except Exception as e:
            logger.error("LLM 调用失败: %s", e, exc_info=True)
            if self_sent_to_current_chat:
                return _finalize(_mk_reply(already_sent=True))
            if isinstance(e, LLMRateLimitExhaustedError):
                raise
            raise LLMProcessingError(
                f"LLM 推理彻底失败: {e}", original=e, stage="llm_inference"
            ) from e

        if not isinstance(response, LLMResponse):
            logger.warning("LLM 返回非标准响应，跳过本轮")
            continue

        logger.info("LLM 轮次 %d: 结束原因=%s，内容=%s，工具调用数=%d，用量=%s",
                    round_num, response.finish_reason,
                    (response.content or "")[:100] if response.content else "无",
                    len(response.tool_calls), response.usage)

        if response.content and not response.tool_calls:
            reply = response.content.strip()
            reason = classify_reply(
                reply,
                incoming_text=agent._last_incoming_text,
                history=history,
                sender_name=message.sender_name,
            )
            if reason:
                if not _handle_degenerate(reply, reason):
                    continue
                # 纠正后仍无效：整条抑制（不刷新冷却，让后续真实请求照常处理）
                return _finalize(_mk_reply(text=""))
            return _finalize(_done(reply))

        if response.tool_calls:
            tools, converged = maybe_converge_tools(
                response, tools, messages, round_num, converge_threshold, converged)
            messages.append(build_tool_call_assistant_message(response))
            if response.discarded_tool_results:
                messages.extend(response.discarded_tool_results)
            tool_results, round_self_sent = agent._execute_tool_calls(response.tool_calls, message)
            self_sent_to_current_chat = self_sent_to_current_chat or round_self_sent
            messages.extend(tool_results)
            # 工具循环里 budget 复核：单条 tool result 截断 + 超预算省略旧结果
            # （PromptBuilder 的预算只作用于首轮构建，tool 追加后此前无人复核）。
            _capped, _omitted = enforce_tool_loop_budget(
                messages, agent._max_input_tokens, agent._estimate_tokens)
            if _capped or _omitted:
                logger.info(
                    "[预算护栏] 工具循环压缩：单条截断 %d 条、旧结果省略 %d 条",
                    _capped, _omitted,
                )
            continue

        if response.content:
            return _finalize(_done(response.content))

        if handle_discarded_tool_calls(agent, response, messages, round_num):
            continue

        logger.warning("LLM 轮次 %d 返回空响应，注入纠正提示", round_num)
        messages.append({
            "role": "system",
            "content": "请基于对话上下文直接给出回复，不要再等待或发起工具调用。如果已有信息不足以回答，请说明情况。",
        })

    logger.warning("已达到最大工具调用轮次 (%d)，返回降级回复", max_rounds)
    if self_sent_to_current_chat:
        return _finalize(_mk_reply(already_sent=True))
    return _finalize(_mk_reply(text="我查询了一下但暂时没有找到确切答案，稍后可以再问我。"))


def extract_memories_from_conversation(
    agent,
    messages: list[Message],
) -> list[str]:
    """用 LLM 从对话中提取值得记住的信息。"""
    if not messages:
        return []

    conversation_text = []
    for msg in messages[-8:]:
        role = "对方" if msg.role != "assistant" else "我"
        conversation_text.append(f"{role}: {msg.content[:300]}")
    conversation_str = "\n".join(conversation_text)

    extraction_prompt = [
        {"role": "system", "content": """你是一个信息提取助手。分析以下对话，提取值得长期记住的信息。

重要原则：
- 只提取对方(user)说的事实，不要提取AI(我)回复中的内容
- 不要提取临时性问题解答（如"怎么重启服务"这类一次性问答）
- 每条记忆必须包含明确的主语和事实，能脱离对话独立理解
- 忽略日常寒暄、情绪表达、闲聊

值得记住的信息类型：
- 个人信息：姓名、职位、部门、联系方式、邮箱
- 偏好习惯：喜欢的工具、编程语言、工作方式
- 重要承诺：约定、截止日期、待办事项
- 项目信息：正在进行的项目、技术栈、团队组成
- 关系信息：同事关系、上下级、负责领域
- 明确的事实性陈述："我是XX"、"我负责XX"、"XX由我做"

不值得记住的：
- 日常寒暄、打招呼
- 临时性问题解答（如"怎么重启服务"）
- 情绪表达、闲聊
- 已经在系统提示词中的信息

输出格式：
1) 先输出 JSON 数组，每个元素是 {"text": "记忆内容", "confidence": "high/medium/low"}；
   只保留 confidence 为 high 或 medium 的记忆；没有值得记住的信息则输出 []。
2) 若对话中对方明确自述了自己的基础信息（姓名/职位/性别/办公地点/工号/邮箱），
   在 JSON 数组之后另起一行输出：
   CONTACT_FIELDS:{"name":"...","title":"..."}
   只写对方明确说出的字段，不猜测、不补全未知项；没有则不输出此行。
只输出上述 JSON 数组与可选的 CONTACT_FIELDS 行，不要其他内容。"""},
        {"role": "user", "content": f"请从以下对话中提取值得记住的信息：\n\n{conversation_str}"},
    ]

    try:
        with purpose_scope("memory"):
            response = agent.client.chat(extraction_prompt, temperature=0.1)
        # 旁路透传原始响应：_auto_save_memory 用 parse_contact_fields 抽取对方自述的
        # 基础字段并落库；不影响下方记忆数组解析（不在 JSON 数组内的行被 extract_json 忽略）。
        agent._last_contact_extraction_text = response.content or ""
        if not response.content:
            return []

        memories_raw = extract_json(response.content)
        if not isinstance(memories_raw, list):
            return []

        memories: list[str] = []
        for item in memories_raw:
            if isinstance(item, str):
                memories.append(item)
            elif isinstance(item, dict):
                conf = (item.get("confidence") or "").lower()
                if conf in ("high", "medium", ""):
                    text = item.get("text") or item.get("content") or ""
                    if isinstance(text, str) and text.strip():
                        memories.append(text)

        def _is_meaningful(s: str) -> bool:
            stripped = s.strip()
            if len(stripped) < 5:
                return False
            if len(stripped) > 200:
                return False
            if not any(ch.isalnum() for ch in stripped):
                return False
            greetings = ("你好", "您好", "谢谢", "感谢", "好的", "再见", "拜拜", "晚安", "嗯", "哦", "哈", "嘿")
            if stripped in greetings:
                return False
            compact = stripped.replace(" ", "").replace("！", "").replace("。", "").replace("？", "").replace("?", "")
            if len(set(compact)) <= 2 and len(compact) >= 4:
                return False
            return True

        return [m.strip() for m in memories if isinstance(m, str) and _is_meaningful(m)]
    except Exception as e:
        logger.debug("记忆提取失败: %s", e)
        return []


def summarize_conversation(
    agent,
    messages: list[Message],
    max_messages: int = 0,
    owner_name: str | None = None,
) -> str:
    """用 LLM 生成对话摘要。"""
    if not messages:
        return ""

    if max_messages and max_messages > 0 and len(messages) > max_messages:
        messages = messages[-max_messages:]
    # 防御：摘要元消息（历史摘要回写 / digest 推送回灌 / system 消息）不是对话正文。
    # 若混进来，LLM 会把它当成"对方说过的话"，把其他会话的人名和事项复述进本会话
    # 摘要，且每轮把上轮污染再放大一次。SQL 取材侧已过滤，这里是第二道防线。
    messages = [
        m for m in messages
        if not is_summary_noise_message(getattr(m, "content", ""), getattr(m, "role", ""))
    ]
    if not messages:
        return ""
    owner_name = (owner_name or getattr(agent, "user_name", "") or "").strip()
    if not owner_name:
        # 兜底：部分调用方可能未显式传入，尝试从 system_prompt 中推断已格式化的主人名
        system_prompt = getattr(getattr(agent, "config", None), "system_prompt", "") or ""
        for placeholder in ("user_name", "owner_name"):
            idx = system_prompt.find(f"{{{placeholder}}}")
            if idx == -1:
                # 已格式化过的 system_prompt 中可能出现具体人名
                continue
        # 已格式化的模板里不会包含 {user_name}，因此若仍无 owner_name 只能告警
        logger.warning("[摘要] 未提供 owner_name，摘要视角可能混乱；请调用方显式传入或设置 agent.user_name")
    owner_label = owner_name or "我"
    conversation_text = []
    current_date = None
    for msg in messages:
        # 以「主人 / 当前用户」为第一人称视角标注，而非 AI 视角
        if owner_name and msg.sender_name == owner_name:
            role = "我"
        elif msg.role == "assistant" or msg.is_bot:
            role = "AI"
        elif msg.sender_name:
            role = msg.sender_name
        else:
            role = "对方"
        # 时间戳取材库存的本地时间；按日期分段，让 LLM 能按天拆分摘要
        ts = msg.timestamp
        date_str = ts.strftime("%Y-%m-%d") if ts else "未知日期"
        if date_str != current_date:
            current_date = date_str
            conversation_text.append(f"===== {date_str} =====")
        time_str = ts.strftime("%H:%M") if ts else "--:--"
        conversation_text.append(f"[{time_str}] {role}: {msg.content[:300]}")
    conversation_str = "\n".join(conversation_text)

    # === 表情回复 → 「已办」信号（仅钉钉；非致命，失败静默降级）===
    # 钉钉的表情回应是消息元数据、不进消息流，主人回 Done/✅ 等时纯 LLM 摘要无法感知，
    # 导致对方请求长期显示为待处理。此处拉取本批消息的 reaction，挑出被主人用完成类
    # 表情标记的消息，注入摘要提示词让它标注（已办）。见 src/llm/reaction_resolution。
    resolution_note = ""
    platform_id = (getattr(agent, "platform_id", "dingtalk") or "dingtalk").lower()
    adapter = getattr(agent, "im_adapter", None)
    if platform_id == "dingtalk" and adapter is not None:
        msg_ids = [m.msg_id for m in messages if getattr(m, "msg_id", "")]
        if msg_ids:
            try:
                reactions = adapter.chat_message_list_emotion_replies(msg_ids)
                if reactions:
                    owner_ids = _owner_ids_from_adapter(adapter)
                    resolved = collect_owner_resolved_msg_ids(
                        reactions, owner_ids=owner_ids, owner_name=owner_name)
                    resolution_note = build_resolution_note(resolved, messages)
            except (IMAdapterError, OSError, RuntimeError, AttributeError) as e:
                logger.debug("[摘要] 读取表情回复信号失败（忽略）: %s", e)

    summary_prompt = [
        {"role": "system", "content": f"""你是对话摘要助手。请严格站在「我」（对话主人）的第一人称视角，对以下对话进行简洁摘要。

背景：
- 对话主人的名字/身份是「{owner_label}」。
- 下面消息中标注为「我:」的，就是主人自己说的话；标注为「AI:」的是 AI 回复；其余是对方或其他人说的话。

要求：
1. 用中文输出。素材按「===== 日期 =====」分段，**必须严格按日期划分摘要**：
   每条摘要只允许包含**同一天**的消息内容，严禁把不同日期发生的事写进同一条摘要。
2. 同一天内若讨论了多个互不相关的主题，**拆成多条独立摘要**——一条摘要只讲一个
   主题相关的事，不相关的事项（不同的人、不同的事）绝不合并进同一条。
3. 每条摘要格式：以「【对话摘要】YYYY-MM-DD」开头（日期为该条覆盖消息的日期），
   随后用不超过 150 字的自然语言概括核心主题、关键信息和结论，不使用列表或编号。
   严禁在输出中出现「===== 日期 =====」这类分隔线——那是输入素材的分段格式，
   不是你输出的一部分；输出中只允许用「【对话摘要】日期」来标记分段。
4. 多条摘要按日期先后排列、各占一段，不要在摘要之间添加任何过渡语或说明。
5. 视角：绝对以主人（我）的第一人称总结——对方说了什么、我做了什么/回复了什么。
6. 凡是主人（{owner_label}）的消息，摘要中统一用「我」指代；严禁出现「我向{owner_label}…」
   「{owner_label}向我…」这类把主人当成第三方的矛盾描述。对方称呼主人的称谓/昵称
   在摘要里也一律转为「我」，不要切换视角。
7. ★ 主体与动作归属（最高优先级，违反即视为严重错误）：对话中「谁指示谁执行什么」的关系必须
   原样保留，**绝不混淆指令发出者与执行者**。
   - 本系统里唯一被称为「AI」的，是**当前这个 AI 助手本身**（素材中标注为「AI:」的才是它）。
   - 若主人（我）指示、委托或要求**另一个具体的人**（真名或称呼，如张博文、某同事、下属）
     去完成某事，那个人才是动作的执行者。**绝不能用「AI」替换那个人的名字**——AI 不是
     那个人，也没有替他去执行；把「我让张博文去做X」写成「我让AI去做X」属于篡改事实。
   - 指令发出者（我 / 某个具体的人）与执行者（我 / 某个具体的人 / AI）是**两个独立角色**，
     摘要中必须分别用各自真实身份指代，谁发出指令、谁执行动作，一字不差地保留。
   - 反例（禁止）：素材「我: 我让张博文卸掉我电脑上所有Autodesk盗版软件」→ 摘要写成
     「我让AI将我电脑上所有Autodesk盗版软件卸载掉」是错误的。正确写法必须保留「张博文」为
     执行者：「我让张博文卸掉我电脑上所有Autodesk盗版软件」。
   - 只有当素材里确实是「我」要求**本 AI 助手**（标注为 AI 的消息）去做某事时，才用「AI」
     作执行者（如「我让AI帮我查天气」）。其余任何具体的人名/称呼都不许被替换成「AI」。
8. 只摘要下面给出的这段对话。若素材里出现以「【对话摘要】」或「📋 …对话摘要」开头的文本，
   那是系统早前生成的历史摘要/推送副本，**不是本轮对话内容**，必须整段忽略，
   严禁把它里面的任何人、任何事项复述进本次摘要（否则会把别的会话的事混进来）。

只输出摘要内容，不要其他内容。"""},
        {"role": "user", "content": f"请对以下对话进行摘要：\n\n{conversation_str}"},
    ]
    if resolution_note:
        summary_prompt[0]["content"] += resolution_note

    try:
        with purpose_scope("summary"):
            response = agent.client.chat(summary_prompt, temperature=0.1)
        if not response.content:
            return ""
        summarized = response.content.strip()
        try:
            summarized = strip_internal_artifacts(summarized)
        except Exception:
            logger.debug("[resilience] 摘要落库前清洗失败，保留原文", exc_info=True)
        return summarized
    except Exception as e:
        logger.debug("[摘要] 生成失败: %s", e)
        return ""


def merge_memories_into_summary(
    agent,
    old_summary: str,
    new_facts: list[str],
) -> str:
    """把「已有整合摘要」与「若干新事实」合并去重，生成更新后的整合摘要。

    这是摘要化记忆的「更新」实现点：新事实不单独成行，而是合并进同一份摘要。
    LLM 不可用时退回结构化兜底（拼接 + 去重），保证系统在任何情况下都能整合。
    """
    new_facts = [f.strip() for f in (new_facts or []) if f and f.strip()]
    if not new_facts:
        return (old_summary or "").strip()
    if not old_summary or not old_summary.strip():
        # 无旧摘要：新事实即初始摘要（去重即可）
        return _fallback_merge_summary("", new_facts)

    merge_prompt = [
        {"role": "system", "content": """你负责维护一份「整合记忆摘要」。下面先给出现有摘要，再给出近期从对话中 freshly 提取的新事实。

要求：
1. 将新事实合并进现有摘要，生成一个更新后的、连贯的整合摘要。
2. 保留所有关键事实与核心上下文；剔除冗余、重复、过时或被新事实推翻的旧表述（以新事实为准）。
3. 按主题/条目组织，条理清晰、简洁；用中文。
4. 不要编造现有摘要与新事实之外的信息；不要添加"以下是摘要"之类元说明。
5. 若新事实与现有摘要冲突，以新事实覆盖旧表述。
6. 主体与动作归属必须保留：对话中「谁指示谁执行什么」的关系不得混淆。本系统唯一的「AI」是
   当前 AI 助手本身；若主人指示的是某个具体的人（真名/称呼，如张博文、同事、下属），那个人
   才是执行者，**绝不许把具体人名替换成「AI」**。指令发出者与执行者是两个独立角色，各自用
   真实身份指代（反例：把「我让张博文卸掉X」写成「我让AI卸载X」属于篡改事实，禁止）。

只输出合并后的整合摘要文本，不要其他内容。"""},
        {"role": "user", "content": (
            f"【现有摘要】\n{old_summary.strip()}\n\n"
            f"【新事实】\n" + "\n".join(f"- {f}" for f in new_facts)
        )},
    ]
    try:
        with purpose_scope("memory"):
            response = agent.client.chat(merge_prompt, temperature=0.1)
        if response and response.content and response.content.strip():
            merged = response.content.strip()
            try:
                merged = strip_internal_artifacts(merged)
            except Exception:
                logger.debug("[resilience] 摘要合并清洗失败，保留原文", exc_info=True)
            return merged
    except Exception as e:
        logger.debug("[记忆合并] LLM 合并失败，退回结构化兜底: %s", e)
    return _fallback_merge_summary(old_summary, new_facts)


def _fallback_merge_summary(old_summary: str, new_facts: list[str]) -> str:
    """无 LLM 时的结构化兜底：拼接旧摘要与新事实，按归一化文本去重。"""
    items: list[str] = []
    seen: set[str] = set()

    def _norm(s: str) -> str:
        return "".join(ch for ch in s if ch.isalnum()).lower()

    for raw in ([old_summary] if old_summary and old_summary.strip() else []) + list(new_facts):
        s = raw.strip()
        if not s:
            continue
        n = _norm(s)
        if n and n in seen:
            continue
        seen.add(n)
        items.append(s)
    return "\n".join(f"- {it}" for it in items)
