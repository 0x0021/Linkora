"""三级递进 RAG 空结果处理。

从 src.llm.agent._apply_rag_empty_fallback 拆出。
"""
from __future__ import annotations

import logging

from src.models import Message

logger = logging.getLogger(__name__)

#: 低置信注入门槛系数（相对主检索阈值 rag_min_similarity）。
#: 降阈值重搜（第 1 级）命中分数若仍低于 ``主阈值 × 该系数``，属噪声区：
#: 2026-12-31 生产实测一次 0.420 命中的是「Windows共享访问教程」，
#: 却被用来回答 PLM 登录问题，白占 1693 字符还带偏风险。此时不注入正文，
#: 直接按未命中走第 2 级引导追问；灰区命中仍注入（带降权模板）。
LOW_CONFIDENCE_INJECT_RATIO = 0.85


def apply_rag_empty_fallback(
    agent,
    message: Message,
    messages: list[dict],
    query_vec: list[float] | None,
) -> None:
    """三级递进 RAG 空结果处理（就地修改 messages 与 thread-local 递进状态）。"""
    # 三级递进 RAG 空结果处理：
    # 第1级：降阈值重搜 → 第2级：引导追问 → 第3级：强制兜底
    # 非知识类查询时，重置状态
    if not getattr(agent, "_last_kb_query_intent", False):
        agent._tl.rag_empty_fallback_level = 0

    agent._last_rag_empty = (
        getattr(agent, "_last_kb_query_intent", False)
        and not getattr(agent, "_last_kb_hit", False)
    )

    # RAG 命中（正常或降级重搜）→ 重置递进状态；否则进入递进处理
    if not agent._last_rag_empty:
        agent._tl.rag_empty_fallback_level = 0
    elif agent._rag_empty_fallback_enabled:
        fallback_level = getattr(agent._tl, "rag_empty_fallback_level", 0)
        if fallback_level > agent._rag_max_retry_rounds:
            # 第 3 级：最终兜底（_done 中强制替换 LLM 回复）
            logger.info("[RAG三级递进] 已达最大引导追问次数(%d)，第3级强制兜底",
                        agent._rag_max_retry_rounds)
        elif fallback_level == agent._rag_max_retry_rounds:
            # 上轮已引导追问，本轮仍未命中 → 升级到第 3 级强制兜底
            agent._tl.rag_empty_fallback_level = agent._rag_max_retry_rounds + 1
            logger.info("[RAG三级递进] 用户补充信息后仍未命中，进入第3级强制兜底")
        elif fallback_level == 0:
            # 第 1 级：降阈值重搜
            fallback_sim = max(agent._rag_fallback_min_similarity,
                                agent._rag_min_similarity * 0.6)
            logger.info("[RAG三级递进] 第1级降阈值重搜，阈值 %.3f → %.3f，上限 %d → %d",
                        agent._rag_min_similarity, fallback_sim,
                        agent._rag_max_results, agent._rag_fallback_max_results)
            from src.llm.rag_inject import inject_rag_knowledge
            # 【2026-12-20】复用 prompt_builder 清洗后的 query：无实义追问已回溯
            # 上文话题（「应该被清了」→「VPN 连不上」），降级重搜不能再用裸短句。
            _fallback_query = (
                getattr(agent, "_last_rag_query", "") or message.content
            )
            _new_sys, _result = inject_rag_knowledge(
                query=_fallback_query,
                system_content="",
                agent=agent,
                rag_auto_inject=True,
                rag_intent_only=agent._rag_intent_only,
                query_embedding=query_vec,
                override_min_similarity=fallback_sim,
                override_max_results=agent._rag_fallback_max_results,
            )
            _fb_score = getattr(_result, "best_score", None)
            _inject_floor = agent._rag_min_similarity * LOW_CONFIDENCE_INJECT_RATIO
            _hit_reliable = _fb_score is None or _fb_score >= _inject_floor
            if _result.relevant_knowledge and _hit_reliable:
                # 降级找到结果：以独立 system 消息注入。
                # 【2026-12-20 防编造】降级重搜是把阈值从 0.5 降到 0.35 捞来的低置信
                # 结果，主题常常与当前问题无关（无实义追问 → 捞到不相关教程）。
                # 此前措辞「请优先参考」+ 主 RAG 的「唯一事实来源/必须给细节」
                # 叠加，诱导 LLM 拿通用常识编造出知识库根本没有的服务台电话、
                # 邮箱、审批名。改为显式降权：只允许引用其中明确写出的内容，
                # 禁止据此推断/补充未写明的精确事实，主题不符时按未收录处理。
                fallback_block = (
                    "【降级重搜结果·低置信】以下内容是在常规检索无结果后，"
                    "通过大幅降低相似度阈值（0.35）勉强召回的片段，"
                    "相关度低、主题可能不符，**仅供参考，不可当作权威依据**：\n\n"
                    + _result.relevant_knowledge
                    + "\n\n【降级结果使用规则·最高优先级】\n"
                    "1. 只能逐字引用上面片段中**明确写出**的事实；"
                    "片段里没写的电话、邮箱、审批名、网址、IP、流程路径等"
                    "一律不得补充、推断或凭常识补全。\n"
                    "2. 若片段主题与对方当前问题不符，直接按「知识库未收录相关信息」"
                    "自然回应，不要硬套用片段内容作答。\n"
                    "3. 严禁编造任何联系方式、审批流程名、文档引用或「相关度XX%」。"
                )
                messages.insert(1, {"role": "system", "content": fallback_block})
                # 同步给输出侧 sanitize_reply 做精确事实接地校验：
                # 降级注入的内容同样属于「本轮可信来源」，真实写出的事实不应被剥离；
                # 但回复里出现、而来源里没有的电话/邮箱/审批名会被判为编造并清除。
                agent._last_kb_relevant_knowledge = (
                    (getattr(agent, "_last_kb_relevant_knowledge", "") or "")
                    + "\n" + _result.relevant_knowledge
                )
                agent._last_rag_empty = False
                agent._tl.rag_empty_fallback_level = 0
                logger.info("[RAG三级递进] 第1级降阈值重搜命中，已注入 %d 字符（低置信）",
                            len(_result.relevant_knowledge))
            else:
                # 降级无结果 -> 进入第 2 级引导追问。
                if _result.relevant_knowledge:
                    logger.info(
                        "[RAG三级递进] 第1级降阈值重搜命中但分数 %.3f 低于注入门槛 %.3f，"
                        "视为未命中，进入第2级引导追问",
                        _fb_score or 0.0, _inject_floor,
                    )
                # 不写硬性正则拦截：对话是否完结交给 LLM 结合上下文自行判断
                # （上下文已暴露发言人，system_prompt 也有收尾指令）。
                agent._tl.rag_empty_fallback_level = 1
                guidance_block = (
                    "【知识库引导追问指令】知识库中未直接匹配到相关信息。"
                    "请根据以下规则引导用户补充细节：\n"
                    "0. 【风格保持】即使知识库没有答案，也要以主人惯用的口吻和节奏回复——"
                    "像真人那样自然地回应（简短、口语化、不拘形式），不要变成机械客服。"
                    "如果不知道具体答案，可以用真人方式表达「我不太清楚」「这个得确认一下」等，"
                    "而不是输出模板句。\n"
                    "1. 合理追问，如「请问您能提供更多细节吗？"
                    "比如具体是哪个系统的U9、用途是什么？」\n"
                    "2. 绝对禁止：编造URL/域名/IP/内网地址；编造文档名称或《》形式引用；"
                    "编造审批流程/操作路径/申请入口；编造「相关度XX%」等置信度数字；"
                    "暗示用户去某个具体系统/页面操作；提供「参考/供参考」形式的虚假来源。\n"
                    "3. 语气专业友好，一次追问一个问题即可。"
                    "4. 若对话者已明确表示任务完成或不再需要"
                    "（如「改完了」「不用了」「先不用」「用不上了」），"
                    "该话题视为闭环：不要追问、不要索要信息（工号/手机号/账号等），"
                    "只做一句简短确认或直接结束。"
                )
                messages.insert(1, {"role": "system", "content": guidance_block})
                logger.info(
                    "[RAG三级递进] 第1级降阈值无结果，进入第2级引导追问"
                )
        # else: fallback_level == 1（引导追问模式），本轮已是引导追问后的新一轮，
        # 由上面的 fallback_level == max_retry_rounds 分支处理升级
