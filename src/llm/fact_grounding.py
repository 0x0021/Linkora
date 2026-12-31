"""精确事实接地校验：剥离本轮可信来源里没有的联系方式 / 审批名 / 地址 / 文档引用。

【2026-12-20 事故背景】某同事问「在家连不上 VPN」，分身在降级重搜命中一份
不相关文档后，编造出知识库根本没有的服务台电话、邮箱、审批名
「VPN账号申请」，还伪造了「参考来源：《Windows共享访问教程》」。
system prompt 的「严禁编造」是软约束，弱模型在「必须给细节」的注入块压力下
会无视它。本模块是代码层硬兜底：**回复里出现的精确事实，必须能在本轮喂给
LLM 的可信来源里逐字找到，否则剥离。**

设计原则（克制，不做启发式语义判断）：
- 只处理「精确事实」这类可逐字核验的 token：邮箱、电话号码、内网 IP:端口、
  http(s) URL、《》文档引用、以及 XXX申请/XXX审批 这类审批流程名。
- 逐字比对，不做模糊匹配、不猜语义。来源里出现即放行，没出现即剥离。
- 可信来源 = 本轮注入的知识库原文 + 对方基础档案 + 用户本轮消息。
  调用方拼好传入；本模块不读 agent 状态、不查库，纯函数。
- 不处理普通名词/一般陈述，不碰「不知道」「不清楚」等自然表达。
"""
from __future__ import annotations

import logging
import re as _re

logger = logging.getLogger(__name__)

# 邮箱：xxx@yyy.zzz（含企业邮箱域名）
_RE_EMAIL = _re.compile(r'[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}')

# 电话号码：显式标注「电话/内线/分机/手机/热线」后的数字串，避免误伤工号/版本号
# 例：「服务台电话（内线）：8000」「电话：12345678」
_RE_PHONE_LABELED = _re.compile(
    r'(?:电话|内线|分机|手机|热线)\D{0,8}?(\d{4,}(?:-\d{3,4})?)'
)

# URL / IP:端口 —— 与 sanitize_reply 现有空 RAG 清洗口径一致
_RE_URL = _re.compile(r'https?://[^\s\u4e00-\u9fff，。！？；：""''（）《》…—\n]+')
_RE_IP_PORT = _re.compile(r'\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}(?::\d{2,5})?\b')

# 文档引用：《X》
_RE_CITATION = _re.compile(r'《[^》\n]+》')

# 审批流程名：以「申请/审批」结尾的 2-12 字中英混合 token（VPN账号申请/账号权限申请）。
# 只取 token 本身，上下文信号（OA/钉钉/工作台/审批）在代码里判断，
# 避免正则贪心把「钉钉工作台 → OA审批」当成流程名。
_RE_APPROVAL_TOKEN = _re.compile(r'([\u4e00-\u9fffA-Za-z]{2,12}(?:申请|审批))')
_APPROVAL_CONTEXT = ('OA审批', '钉钉', '工作台', '审批', '走', '提交', '入口', '流程')

# 动宾/助动短语是动作描述，不是流程名；误当精确事实剥离会破坏句子
# （例：「高权限，得走审批」被删成「高权限，这个我做不了主」）。
# 用精确集合而非宽泛动词前缀，避免误伤「开票申请」「发货申请」这类真流程名。
_APPROVAL_ACTION_PHRASES = frozenset({
    '得走审批', '需走审批', '需要走审批', '要走审批', '得先走审批', '先走审批', '走审批',
    '得走申请', '需走申请', '需要走申请', '要走申请', '得先走申请', '先走申请', '走申请',
    '需要审批', '需审批', '要审批', '应审批', '须审批', '得审批',
    '需要申请', '需申请', '要申请', '应申请', '须申请', '得申请',
    '提交审批', '提交申请', '发起审批', '发起申请', '通过审批', '通过申请',
    '办理审批', '办理申请', '申请审批', '审批申请',
})

# 含这些动作/连接字样的短语是在描述「怎么走流程」，不是某个审批流程的名字。
# 例：「提交后走审批」曾被 _RE_APPROVAL_TOKEN 当成审批名剥掉，句子变成
# 「，审批通过即生效」。判断前先去掉末尾的 申请/审批 再看词干。
_APPROVAL_CONNECTOR_CHARS = frozenset('走去提交发起通过办理后先再需得要应须才能就并将已未不')


def _is_approval_action_phrase(name: str) -> bool:
    if name in _APPROVAL_ACTION_PHRASES:
        return True
    stem = name
    for suffix in ('申请', '审批'):
        if stem.endswith(suffix):
            stem = stem[:-len(suffix)]
            break
    return any(ch in _APPROVAL_CONNECTOR_CHARS for ch in stem)


def _norm(s: str) -> str:
    """归一化：去空白，便于跨换行/空格逐字比对。"""
    return _re.sub(r'[\s\u3000]+', '', s)


def _has_token_in(trusted_norm: str, token: str, *, exact_digits: bool = False) -> bool:
    """token 是否出现在归一化来源里。

    exact_digits=True 时（电话号码）：按数字边界比对，避免短号码被长工号
    的子串命中而误放行——这是事故复盘里发现的关键误伤点。
    """
    if exact_digits and token.isdigit():
        # 来源里所有连续数字串，逐一精确相等才算命中
        for dig in _re.findall(r'\d+', trusted_norm):
            if dig == token:
                return True
        return False
    return _norm(token) in trusted_norm


def strip_ungrounded_facts(reply: str, trusted_text: str) -> tuple[str, list[str]]:
    """剥离回复里无法在 trusted_text 中逐字找到的精确事实。

    Args:
        reply: LLM 原始回复。
        trusted_text: 本轮喂给 LLM 的可信来源拼接串（知识库 + 档案 + 用户消息）。

    Returns:
        (清洗后回复, 被剥离的 token 列表)。未启用时（trusted_text 为空）原样返回。
    """
    if not reply or not trusted_text:
        return reply, []

    trusted = _norm(trusted_text)
    ungrounded: list[tuple[str, str]] = []  # (token, kind) —— kind 决定删整行还是删 token

    # 1) 邮箱 —— 删整行
    for m in _RE_EMAIL.finditer(reply):
        tok = m.group(0)
        if not _has_token_in(trusted, tok):
            ungrounded.append((tok, 'line'))

    # 2) 带标签的电话号码 —— 删整行；数字按精确边界比对
    for m in _RE_PHONE_LABELED.finditer(reply):
        digits = m.group(1)
        if not _has_token_in(trusted, digits, exact_digits=True):
            ungrounded.append((m.group(0), 'line'))

    # 3) URL —— 删整行
    for m in _RE_URL.finditer(reply):
        tok = m.group(0)
        if not _has_token_in(trusted, tok):
            ungrounded.append((tok, 'line'))

    # 4) IP:端口 —— 删整行
    for m in _RE_IP_PORT.finditer(reply):
        tok = m.group(0)
        if not _has_token_in(trusted, tok):
            ungrounded.append((tok, 'line'))

    # 5) 《》文档引用 —— 只删 token 本身（常与正常文本同行，删整行会误伤正文）
    for m in _RE_CITATION.finditer(reply):
        tok = m.group(0)
        if not _has_token_in(trusted, tok):
            ungrounded.append((tok, 'inline'))

    # 6) 审批流程名 —— 只删 token 本身；要求所在行有上下文信号，避免误伤普通词
    for m in _RE_APPROVAL_TOKEN.finditer(reply):
        name = m.group(1)
        line_start = reply.rfind('\n', 0, m.start()) + 1
        line_end = reply.find('\n', m.end())
        if line_end == -1:
            line_end = len(reply)
        line = reply[line_start:line_end]
        if not any(sig in line for sig in _APPROVAL_CONTEXT):
            continue
        if _is_approval_action_phrase(name):
            continue
        if not _has_token_in(trusted, name):
            ungrounded.append((name, 'inline'))

    if not ungrounded:
        return reply, []

    # 去重（token, kind），长 token 优先
    seen: set[tuple[str, str]] = set()
    unique = []
    for tok, kind in sorted(ungrounded, key=lambda x: len(x[0]), reverse=True):
        if (tok, kind) not in seen:
            seen.add((tok, kind))
            unique.append((tok, kind))

    cleaned = reply
    # 先删 inline token
    for tok, kind in unique:
        if kind == 'inline':
            cleaned = cleaned.replace(tok, '')
    # 再删含 line 类 token 的整行
    line_tokens = [t for t, k in unique if k == 'line']
    if line_tokens:
        lines = cleaned.split('\n')
        kept = [ln for ln in lines if not any(t in ln for t in line_tokens)]
        cleaned = '\n'.join(kept)

    # 剥离《》引用后常留下「参考来源：」「—— 参考来源：」空壳，一并清掉
    cleaned = _re.sub(r'\s*[—–-]*\s*参考来源[：:]?\s*(?=$|\n)', '', cleaned)
    cleaned = _re.sub(r'[ \t]{2,}', ' ', cleaned)
    cleaned = _re.sub(r'\n{3,}', '\n\n', cleaned).strip()
    dropped = [t for t, _ in unique]
    logger.warning("[接地校验] 剥离 %d 个未接地精确事实: %s", len(dropped), dropped)
    return cleaned, dropped
