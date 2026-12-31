"""LLM 输出「是否人话 / 是否派生复述」的统一判定（输出侧护栏的单一事实来源）。

2026-12-04 ~ 12-31 连续多起同类事故，形态各异但本质相同：弱模型把输入侧内容
（历史消息格式行、媒体/卡片 UI 占位符、用户原话、转发/截图里的句子、system
prompt）或退化空壳（单个句点）当回复吐回，随后被当作有效回复发出、还把入站
消息标记为已处理。

旧实现按事故逐条打补丁：先对 incoming/history 做逐字相等，再为「历史抬头」
「发言人姓名」「内部决策自述」各加一条正则，口径分散、依赖剥离顺序、清洗后
出口漏网。2026-12-31 截图事故（合并消息「[消息1] 坤总，需要协助一下 +
[消息2] 图片OCR」，模型回「[吴佳丽] 坤总，需要协助一下」）暴露了根本缺陷：
判断对象是「字符串是否完全相等」，而复述的本质是**回复由输入侧文本派生**——
换个发言人标签、只抄首行、加个引号，逐字相等就全失效。

本模块把「非人话」识别收口到一处，并改用统一模型：

- :func:`classify_reply`：LLM 生成侧判定，返回原因码供纠正重试 / 整条抑制。
  复述判定 = 归一化后的回复正文是否**包含于 / 高度重合于 / 以大段前缀派生自**
  任一输入侧片段；不枚举具体句子的正则，只定义「什么是输入脚手架」。
- :func:`is_outbound_text`：清洗后和工具直发的最后一道闸，只问「还剩不剩人话」。

原则：不靠启发式猜「模型想表达什么」，只做确定性的脚手架剥离、字符实质判定
与文本派生判定；短寒暄（你好/收到/👍/¥100）不误伤。
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from unicodedata import category, normalize as unicode_normalize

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
SELF_REPEAT = "self_repeat"  # 自复读：模型退化，把同一句/近义句反复改写输出多遍

# ---------------------------------------------------------------------------
# 内部决策自述（2026-12-25 截图事故）
# ---------------------------------------------------------------------------
#: 模型把 system prompt 的**判定规则**改写成第三人称自述发出来：
#:   「新话题，先按电脑音频设备故障排查。对方要的是可执行办法，直接给步骤，不承诺替他操作。」
#: 「新话题」出自【先判断是不是同一件事】的路由结论、「对方要的是…直接给步骤」
#: 出自【承诺边界】的「求答案 → 直接答」、「不承诺替他操作」出自同段的
#: 「严禁替主人接活」——模型把内部规则的**判定结论与应答策略**当成正文写了出去。
#:
#: 与既有两类事故的本质区别：
#:   · 回声（ECHO）     = 照抄输入侧上下文；
#:   · 空壳（MEANINGLESS）= 没有可读内容；
#:   · 本类             = 有可读内容，但内容是**内部决策自述**，对用户毫无价值。
#: 既有 _RE_META_NARRATION 只覆盖「复述对方既往言行」，不覆盖「复述判定规则本身」。
#:
#: 判定用**两个正交信号共现**，单信号一律不判（避免误伤正常回复）：
#:   ① 内部判定/框架信号（frame）：
#:      - 路由结论标签（新话题/旧话题/同一件事/另一件事…），或
#:      - 第三人称转述对方诉求（对方要的是…），且出现在首个逗号前；
#:   ② 内部策略信号（policy）：
#:      - 路由计划（先按<主题>排查/诊断/定位）；
#:      - 承诺边界否定式（不承诺替他/不接活…——本产品里分身即主人，
#:        第三人称提及主人本就违反人称映射，可作强信号）；
#:      - 【承诺边界】「求答案 → 直接答」分支的改写（直接给步骤，）。
#: 两个信号必须落在**同一段**内——正常回复绝不会在同一句里既转述对方诉求、
#: 又自述应答策略。
#:
#: 排除项（这些是**合法的对外表达**，不能当泄漏判）：
#:   · 「这事得主人拍板」「跟本人确认」——【承诺边界】明确要求这样答复对方；
#:   · 「先看下配置」——正常口语，不含路由结论；
#:   · 「对方要的是能直接给步骤的说明」——「直接给步骤」后接实词属正常表达，
#:     故该模式要求其后紧跟标点。

#: ①-1 内部路由结论标签：模型自述「这轮是新话题/同一件事」。
_ROUTING_VERDICT = re.compile(
    r'(?:新|旧)话题'
    r'|(?:明显是|属于)?(?:另一件事|同一件事)'
)
#: ①-2 第三人称转述对方诉求（对应 system prompt 里「对方这条消息」的口吻）。
#:      「用户要的是…」「对方想问的是…」在正常回复里不该出现——回复的对象
#:      就是眼前这个人，用「你」即可；用第三人称转述说明模型在内部给
#:      请求归类。
_THIRD_PERSON_INTENT = re.compile(
    r'(?:对方|用户|提问者)'
    r'(?:要的是|想要的是|想问|问的是|需要的是|想了解的是|关心的是)'
)
#: ②-1 路由计划：先按<主题>排查/诊断/定位。
_ROUTING_PLAN = re.compile(
    r'先(?:按|以)[^，。！？\n]{0,24}(?:排查|诊断|定位)'
)
#: ②-2 承诺边界否定式：第三人称提及主人（在本产品里分身即主人）。
_COMMITMENT_NEGATION = re.compile(
    r'不承诺替|不答应替|不替他|不替主人|替他操作|不接(?:这|这个)?活'
)
#: ②-3 【承诺边界】「求答案 → 直接答」分支的改写。要求其后紧跟标点，
#:      避免误伤「能直接给步骤的说明」这类正常表达。
_ANSWER_BRANCH = re.compile(r'直接给步骤[，,。；;：:]')
#: ② 策略信号总表
POLICY_MARKER = re.compile(
    f'{_ROUTING_PLAN.pattern}'
    f'|{_COMMITMENT_NEGATION.pattern}'
    f'|{_ANSWER_BRANCH.pattern}'
)
#: 段边界：用于切出「首段」，保证 frame 与 policy 落在同一段内。
#:      不含「，」——泄漏样本的 frame 与 policy 正是被逗号连在同一句里。
_SEGMENT_BOUNDARY = re.compile(r'[。！？!?；;\n]')


def _has_frame_signal(segment: str) -> bool:
    """段内是否含「内部判定/框架」信号。"""
    if _ROUTING_VERDICT.search(segment):
        return True
    m = _THIRD_PERSON_INTENT.search(segment)
    if not m:
        return False
    # 要求出现在首个逗号前：出现在逗号之后多半是正文里对第三方的正常转述。
    comma = segment.find("，")
    return comma == -1 or m.start() < comma


def is_decision_narration(text: str) -> bool:
    """文本是否为「内部决策自述」（模型把内部判定规则写成了正文）。

    见模块内注释：需「内部判定/框架」与「应答策略」两个正交信号在**同一段**内共现。
    """
    t = (text or "").strip()
    if not t:
        return False
    return _has_frame_signal(t) and bool(POLICY_MARKER.search(t))


def _strip_one_leading_decision_narration(text: str) -> str:
    """剥掉开头一段内部决策自述，返回剩余文本（无可剥时原样返回）。"""
    s = (text or "").lstrip()
    if not s:
        return text
    m = _SEGMENT_BOUNDARY.search(s)
    end = m.end() if m else len(s)
    if is_decision_narration(s[:end]):
        return s[end:]
    return text


def strip_decision_narration(text: str) -> str:
    """剥离开头的内部决策自述段，保留其后真正的回答正文。

    逐段剥离（最多 6 段），每段以句末标点为界，绝不跨段吞掉正文。
    """
    out = text or ""
    for _ in range(6):
        stripped = _strip_one_leading_decision_narration(out)
        if stripped == out:
            break
        out = stripped
    return out.lstrip()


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


# ---------------------------------------------------------------------------
# 输入派生判定（统一复述模型）
# ---------------------------------------------------------------------------
#: 一段输入/输出里「不是人话正文」的脚手架格式。只剥格式，不猜语义：
#:   - 合并消息段号：[消息1] / [消息2]
#:   - 历史时间头：[今天 09:12] / [昨天 18:01] / [12-30 10:44]
#:   - 群聊前缀：[群]某某 张三：
#:   - 图片 OCR 卡片：<card title="图片内容"> ... </card>
#:   - 不可信数据边界：<<<...>>> / 【历史消息】/ —— 图片识别内容 ——
#:   - 发言人标签：[吴佳丽] / 【吴佳丽】/ 吴佳丽：
_SCAFFOLD_LINE = re.compile(
    r'^\s*(?:'
    r'(?P<part>\[消息\s*\d+\])'
    r'|(?P<time>\[(?:今天|昨天|前天|\d{1,2}-\d{1,2})\s+\d{1,2}:\d{2}\])'
    r'|(?P<group>\[群\][^\n：:]{0,40}(?:\s+[^\n：:]{0,40})?[：:])'
    r'|(?P<bracket>\[[^\]\[\n]{1,20}\]|【[^【】\n]{1,20}】)'
    r'|(?P<untrusted><<<[^>\n]*>>>|—{2,}\s*图片识别内容\s*—{2,})'
    r'|(?P<speaker>[^\s：:\n]{1,20}[：:])'
    r')\s*'
)
_CARD_TAGS = re.compile(r'</?card\b[^>]*>', re.IGNORECASE)
_UNTRUSTED_TAGS = re.compile(r'<<<[^>\n]*>>>')

#: 触发复述判定的最短归一化正文长度。与既有约定一致：≥8 字才判，短寒暄不拦。
ECHO_MIN_CHARS = 8
#: 派生前缀占比：回复前 70% 以上逐字抄自输入侧即判复述（防「抄一句 + 加个尾巴」）。
ECHO_PREFIX_COVERAGE = 0.70
#: 全文高度重合阈值（容忍个别字/OCR 差异）。
ECHO_SIMILARITY = 0.90


def _normalize_echo_text(text: str, speakers: set[str] | None = None) -> str:
    """把一段文本归一化成「纯人话正文」，用于输入派生判定。

    步骤：剥媒体引用/占位符/内部 XML → 逐行剥结构脚手架 → NFKC + 去标点空白。
    ``speakers`` 用于更保守地剥离裸「姓名：」前缀（对回复侧），避免误剥
    「注意：」「结论：」这类正文引导词；方括号标签无论是否已知发言人都剥。
    """
    s = strip_media_refs(text or "", placeholder="")
    s = _INTERNAL_XML_TAG.sub("", s)
    s = _PLACEHOLDER_FRAGMENT.sub("", s)
    s = _CARD_TAGS.sub("", s)
    s = _UNTRUSTED_TAGS.sub("", s)

    # 逐行/逐段剥开头脚手架，最多 8 轮（防长串拼接）。
    for _ in range(8):
        lines = []
        changed = False
        for line in s.splitlines():
            stripped = line.lstrip()
            if stripped != line:
                changed = True
            m = _SCAFFOLD_LINE.match(stripped)
            if m:
                # 裸「xxx：」只在已知发言人时剥，避免误伤正文里的「注意：」「结论：」
                if m.lastgroup == "speaker" and m.group(0).strip("：: ") not in (speakers or set()):
                    lines.append(stripped)
                    continue
                lines.append(stripped[m.end():])
                changed = True
            else:
                lines.append(stripped)
        s = "\n".join(lines)
        if not changed:
            break

    s = unicode_normalize("NFKC", s).casefold()
    return "".join(ch for ch in s if ch.isalnum())


def _is_input_derived(reply_norm: str, source_norm: str) -> bool:
    """回复正文是否由输入侧片段派生（包含 / 高重合 / 大段前缀照抄）。"""
    if len(reply_norm) < ECHO_MIN_CHARS or not source_norm:
        return False
    # 1) 整段包含：覆盖逐字相等、带标签回声、只抄多段消息的首行/某一段。
    if reply_norm in source_norm:
        return True
    # 2) 大段前缀照抄：抄了输入侧一句并加了短尾巴，仍属复述。
    head = reply_norm[:ECHO_MIN_CHARS]
    pos = 0
    while True:
        idx = source_norm.find(head, pos)
        if idx == -1:
            break
        matched = ECHO_MIN_CHARS
        while (idx + matched < len(source_norm)
               and matched < len(reply_norm)
               and source_norm[idx + matched] == reply_norm[matched]):
            matched += 1
        if matched / len(reply_norm) >= ECHO_PREFIX_COVERAGE:
            return True
        pos = idx + 1
    # 3) 全文高度重合（容忍个别字差异），限定长度避免大文本 O(n²)。
    if len(reply_norm) <= 200 and 0.8 <= len(reply_norm) / len(source_norm) <= 1.25:
        return SequenceMatcher(None, reply_norm, source_norm, autojunk=False).ratio() >= ECHO_SIMILARITY
    return False


# ---------------------------------------------------------------------------
# 自复读判定（模型退化：同一句/近义句重复多遍）
# ---------------------------------------------------------------------------
# 2026-12-31 截图事故：弱模型面对「对方在 Jira 上报工」这类没有现成流程可答的
# 问题时，退化成复读机——把「我确认下 Jira 报工 PIN 过期处理流程」改写成十来个
# 近义句连续输出（「我查一下…」「我确认一下…」），一口气发出去。
# 与既有三类事故的本质区别：
#   · 空壳（MEANINGLESS）= 没内容；
#   · 回声（ECHO）      = 抄输入侧；
#   · 决策自述          = 抄 system prompt；
#   · 本类              = 有内容，但内容在**回复内部**自我复制。
# 判定只定义「什么是同一句话的重复」，不枚举截图里的具体句式。
#: 句切分：保留句末标点/换行，用于还原原文做去重。
_SENTENCE_SEG = re.compile(r'(?<=[。！？!?；;])|\n+')
#: 参与复读判定的句子最短归一化长度（过滤「好的」「收到」等短寒暄）。
_REPEAT_MIN_SENTENCE_CHARS = 6
#: 两句近重复的字符相似度阈值（容忍「确认/查一下」这类改写）。
_REPEAT_SENTENCE_SIMILARITY = 0.72
#: 至少出现多少句近重复、且占有效句比例达到多少，才判自复读。
_REPEAT_MIN_DUP = 3
_REPEAT_MIN_DUP_RATIO = 0.6


def _split_sentences_keep(text: str) -> list[str]:
    return [seg for seg in _SENTENCE_SEG.split(text or "") if seg and seg.strip()]


def _is_near_duplicate_sentence(a: str, b: str) -> bool:
    """两句归一化文本是否「几乎同一句话」：相等 / 短句被长句包含 / 高相似度。"""
    if not a or not b:
        return False
    if a == b:
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if shorter in longer and len(shorter) / len(longer) >= 0.6:
        return True
    if len(shorter) < _REPEAT_MIN_SENTENCE_CHARS:
        return False
    return SequenceMatcher(None, a, b, autojunk=False).ratio() >= _REPEAT_SENTENCE_SIMILARITY


def is_self_repetitive(text: str) -> bool:
    """回复内部是否出现退化式自复读（同一句/近义句重复多遍）。

    逐句归一化后统计「与前面某句近重复」的句子数量；短寒暄句不参与。
    要求 ≥4 个有效长句、近重复句 ≥3 且占比 ≥60%，正常列表/步骤不会触发。
    """
    norms = [_normalize_echo_text(s) for s in _split_sentences_keep(text)]
    norms = [n for n in norms if len(n) >= _REPEAT_MIN_SENTENCE_CHARS]
    if len(norms) < _REPEAT_MIN_DUP + 1:
        return False
    dup = 0
    for i, cur in enumerate(norms):
        if any(_is_near_duplicate_sentence(cur, prev) for prev in norms[:i]):
            dup += 1
    return dup >= _REPEAT_MIN_DUP and dup / len(norms) >= _REPEAT_MIN_DUP_RATIO


def dedupe_repeated_sentences(text: str) -> str:
    """删掉与前文近重复的句子，只保留首次出现的版本（用于流式展示去重）。"""
    kept: list[tuple[str, str]] = []
    for seg in _split_sentences_keep(text):
        norm = _normalize_echo_text(seg)
        if len(norm) >= _REPEAT_MIN_SENTENCE_CHARS and any(
            _is_near_duplicate_sentence(norm, prev_norm) for _, prev_norm in kept
        ):
            continue
        kept.append((seg, norm))
    return "".join(seg for seg, _ in kept)


def classify_reply(
    reply: str,
    *,
    incoming_text: str = "",
    history: tuple | list = (),
    sender_name: str = "",
) -> str:
    """判定 LLM 回复是否属于「非人话」，返回 :data:`OK` / :data:`MEANINGLESS` / :data:`ECHO` / :data:`SELF_REPEAT`。

    Args:
        reply: 模型本轮产生的原始回复。
        incoming_text: 本轮用户原文（含合并消息与图片 OCR），用于输入派生判定。
        history: 本轮历史消息列表，用于输入派生判定。
        sender_name: 本轮对话者姓名，用于保守剥离回复开头的发言人标签。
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

    # 3) 输入派生（复述）：把本轮原文 + 历史正文归一化后，统一判定回复是否
    #    包含于 / 高度重合于 / 以大段前缀派生自任一输入片段。
    #    不再逐案补正则——换发言人标签、只抄首行、抄 OCR 片段均落在此模型内。
    speakers = {s.strip() for s in (sender_name,) if isinstance(s, str) and s.strip()}
    speakers.update(
        (getattr(h, "sender_name", "") or "").strip()
        for h in (history or [])
        if (getattr(h, "sender_name", "") or "").strip()
    )
    reply_norm = _normalize_echo_text(text, speakers)
    sources = [incoming_text]
    sources.extend(getattr(h, "content", "") for h in (history or []))
    for src in sources:
        if not isinstance(src, str) or not src:
            continue
        if _is_input_derived(reply_norm, _normalize_echo_text(src, speakers)):
            return ECHO

    # 4) 自复读：模型退化，同一句/近义句重复多遍（2026-12-31 Jira 报工截图）。
    #    放在输入派生之后：若既抄输入又复读，按 ECHO 拦即可，结果一致。
    if is_self_repetitive(text):
        return SELF_REPEAT

    # 5) 内部决策自述：模型把 system prompt 的判定规则写成了正文。
    #    整条回复若**只有**决策自述（剥掉后不剩实质内容），属退化输出；
    #    若自述之后还跟了正常回答，交给清洗层剥离前缀后正常发出（不拦）。
    if is_decision_narration(text):
        if not has_substantive_text(strip_decision_narration(text)):
            return MEANINGLESS
    return OK
