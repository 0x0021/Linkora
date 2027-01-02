"""回复产出规整模块。

从 src.llm.style 拆出——回复清洗、完整性检测、末端闸门、长度截断。
"""
from __future__ import annotations

import logging
import re as _re
from typing import Any

from src.llm.reply_sanity import (
    HISTORY_ECHO_HEADER as _RE_HISTORY_ECHO_HEADER,
    is_outbound_text,
    strip_decision_narration,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 回复产出规整（_enforce_brevity）
# ---------------------------------------------------------------------------

_RE_HAS_TEXT = _re.compile(r'[\u4e00-\u9fffA-Za-z]{3,}')
_RE_MD_HEADING = _re.compile(r'(?m)^#{1,6}\s')
# ── 回复清洗（消除模型推理痕迹 / 系统提示词泄漏）─────────────────────────

#: 匹配「内心独白 / 推理过程 / 系统提示词泄漏」句式的正则集合。
#: 覆盖截图实际泄漏模式 + 常见变体：
#:   "我需要按照主人XXX的身份来处理这个问题"
#:   "我应该用主人的风格来回复"
#:   "根据提供的【相关知识】"
#:   "作为XXX的数字分身，我将..."
#:   ★ 新增（2026-07-27 截图证实泄漏）：
#:   "根据系统提示，我需要以XXX的数字分身身份"
#:   "用户询问XXX。（问题复述）我需要/我应该..."
#:   "用(主人)?真实的沟通风格来回答"
#:   ★ 新增（2026-07-27 截图证实泄漏——风格画像原文输出）：
#:   "按照主人的风格，应该直接务实，聚焦问题主体...不要零瞎模糊表述..."
#: ── 推理痕迹统一正则（单一事实来源，三处派生，杜绝 inline/prefix 不同步）──
#: _REASONING_BODY 为「内心独白 / 推理过程 / 系统提示词泄漏」全部备选式的
#: 内部拼接串；下方三个编译正则均由其派生，任何新增模式只需改这一处。
#:
#: 覆盖实际泄漏模式（含 2026-07-27 多轮截图证实）：
#:   "我需要按照主人XXX的身份来处理" / "我应该用主人的风格来回复"
#:   "根据提供的【相关知识】" / "作为XXX的数字分身，我将..."
#:   "根据系统提示，我需要以XXX的数字分身身份" / "用户询问XXX。我需要..."
#:   "用(主人)?真实的沟通风格来回答"
#:   "按照主人的风格，应该直接务实，聚焦问题主体..."（风格画像原文输出）
#:   "我需要询问具体位置，以便提供正确的IP" / "我应该先确认用户需要哪台打印机"（通用推理）
_REASONING_BODY = (
    r'我需要(?:按照|依照|以)\s*(?:主人|用户|你)\s*.*?(?:身份|角色|风格|口吻|语气|方式)'
    r'|我应该(?:用|以|按照|依照)\s*(?:主人|用户|你)\s*.*?(?:风格|口吻|语气|身份|角色)'
    r'|根据(?:提供(?:的)?|注入(?:的)?)\s*【(?:相关)?知识'
    r'|作为\s*(?:主人|用户|你|[\u4e00-\u9fff]{2,4})\s*.*?数字分身[，,]\s*我(?:将|需要|应该|会)'
    r'|让我(?:先|来)(?:分析|思考|理解|梳理|整理|总结|回顾)'
    r'|根据\s*系统\s*提示[，,。]?\s*我(?:需要|应该|将|要)'
    r'|我需要(?:按照|依照|以)\s*.*?数字分身\s*身份'
    r'|我需要以\s*.*?\s*(?:数字分身)?身份\s*(?:来|去|回)?(?:答|处理|解决|回复|应对)'
    # 通用推理形式（此前仅覆盖身份/风格特定后续词，导致「我需要询问…以便…」漏网）
    # ★ 2026-07-30 G3 修复：正文用 [^\n。！？] 而非 [^\n]，禁止跨句末标点扩张。
    #   旧版 [^\n]{0,200} 会贪婪吃过句号，把紧随其后的**真实答案**一起划进推理片段
    #   （「我应该先检查日志…。日志路径在 /var/log/app。」整条被清空）。
    r'|我需要(?!(?:是|有|在|帮忙|帮助|您|你|说明|解释|通知|告诉|提醒|建议|请))'
    r'(?:先|来|进一步)?'
    r'(?:查询|询问|咨询|确认|判断|分析|思考|梳理|了解|弄清|查明|检查|查看|核对|考虑|明确|回忆|查找|搜索|检索|整理|总结|回顾)'
    r'[^\n。！？]{10,200}?'
    r'(?:以便|为了|，[^\n。！？]{5,50}?(?:再|然后|接着|之后|另外)|\。)'
    r'|我应该(?!(?:是|有|在|帮忙|帮助|您|你|说明|解释|通知|告诉|提醒|建议|请))'
    r'(?:先|首先|需要|要)?'
    r'(?:查询|确认|判断|分析|思考|梳理|了解|弄清|查明|检查|查看|核对|考虑|明确|回忆|查找|搜索|整理|总结|回顾|咨询)'
    # 「{10,200} 实质内容」是防误伤的长度门槛。改用不含句末标点的字符类后，原本
    # 被计入长度的那个句号没了，故补一条等价分支：只要子句在句末标点处收尾
    # （本身即「完整子句」的证据），6 字起即可判定，维持原覆盖面不放宽误伤。
    r'(?:[^\n。！？]{10,200}|[^\n。！？]{6,200}(?=[。！？]))'
    r'|(?:用|以|按照)\s*(?:主人|用户|你|真实)\s*(?:的\s*)?沟通风格\s*(?:来|去)?(?:回答|回复|表述|处理|应对)'
    r'|用户(?:询问|问|提问|想知道)[\s\S]{0,200}?(?:我需要|我应该|我将|需要|应该|将|要)\s*(?:以|按照|依照|用)'
    # 风格指令泄漏（模型把 system prompt 风格画像原文当正文输出）
    # 人名代称兼容中文、ASCII 字母数字（如中性代称 0x0021）：隐私中性化后
    # 风格画像仍可能以代称出现，只认中文人名会让该分支整段失效。
    r'|按照(?:主人|用户|你|[A-Za-z0-9_-]{2,20}|[\u4e00-\u9fff]{2,4})\s*的风格[，,：:\s][^\n]{0,20}?'
    r'(?:应该|需要|要|请)\s*[^\n]{0,80}?'
    r'(?:不要|不该|避免|禁止|偏向|采用|使用|保持|聚焦|直接|简洁|务实|清晰)[^\n]{0,40}'
    # ★ 反泄漏：模型自我声明为 AI / 人工智能（数字分身场景下属提示词泄漏）
    r'|我(?:是|是一个|是一名|只是(?:一个|一名)?)\s*(?:人工智能|大语言模型|语言模型|AI|聊天机器人|虚拟助手|智能助手|智能机器人)(?:模型|助手)?(?=[模型助手机器人，,。！？\s]|$)'
    r'|作为\s*(?:一个\s*)?(?:人工智能|大语言模型|语言模型|AI|聊天机器人|虚拟助手|智能助手|智能机器人)(?:模型|助手)?(?=[模型助手机器人，,。！？\s]|$)'
    # ★ 反泄漏：模型引用系统提示 / 设定（提示词泄漏）
    r'|根据(?:系统)?提示(?=[，,。：:\s]|$)'
)

#: 行首锚定（整行删除用，MULTILINE 下 ^ 匹配每行开头）
_RE_REASONING_PREFIXES = _re.compile(r'^(?:' + _REASONING_BODY + r')', _re.MULTILINE)

#: ── 推理片段的「尾巴」：吃到本句结束为止 ────────────────────────────────
#: ★ 2026-07-30 G3 修复的核心。旧实现两处尾巴都是「吃到行尾」（`.*$` / `[^\n]*$`），
#: 于是「推理句 + 真答案同处一行」时，答案连带被删——最坏情况整条回复被清空
#: （「我应该先检查日志…。日志路径在 /var/log/app。」→ ""）。
#: 现改为**句边界**：只吃到本句的句末标点（。！？）为止，绝不跨句吞掉后续答案。
#: 反泄漏能力不受损——泄漏模式本身是完整句子，仍被整句删除；只是不再连坐下一句。
#: `(?<![。！？])` 守卫：部分分支（如「我需要…以便…。」）自身已吃掉句末标点，此时
#: 尾巴必须收敛为空，否则会继续吃进**下一句**（真答案）——整个可选组失配即匹配空串。
_REASONING_TAIL = r'(?:(?<![。！？])[^\n。！？]*[。！？]?)?'

#: 完整行匹配（行首即推理痕迹 → 删除该推理句）。
#: 复用 _RE_REASONING_PREFIXES.pattern（已含行首 ^(?: 锚定），与历史实现一致；
#: 若改为裸 _REASONING_BODY 会丢失内部 ^，导致「根据系统提示，我需要…」这类
#: 短前缀匹配后尾巴不向后吞（实测只删前缀、残留「以…数字分身身份」无法再清除）。
#: 末尾 `(?:[ \t]*$\n?)?` 为可选组：仅当删完后本行**已无剩余内容**时才连同换行一起删
#: （保持「整行都是推理 → 整行消失、不留空行」的历史行为）；若同行还跟着真答案，
#: 该可选组匹配失败即跳过，答案原地保留。
_RE_FULL_REASONING_LINE = _re.compile(
    r'(?m)^\s*' + _RE_REASONING_PREFIXES.pattern + _REASONING_TAIL + r'(?:[ \t]*$\n?)?'
)

#: 行内匹配（不带 ^ 锚点，清除拼接在正常内容后的推理痕迹）。
#: 用 (?m) 使 $ 匹配行尾（修复旧实现无 MULTILINE 时仅能清除「末行」推理的潜伏 bug——
#: 旧版 _RE_INLINE_REASONING 由 _RE_REASONING_PREFIXES.pattern.replace 派生且缺 (?m)，
#: $[^] 只匹配串尾，多行回复中位于非末行的推理痕迹会被漏掉）；
#: 尾巴同样按句边界收敛（见 _REASONING_TAIL），不跨句、更不跨换行。
_RE_INLINE_REASONING = _re.compile(
    r'(?m)(?:' + _REASONING_BODY + r')' + _REASONING_TAIL
)


#: ── 第三人称元叙述 / 对话状态总结 泄漏（2026-07-27 晚截图证实）──
#: 模型把「分析 / 梳理对话状态」包装成看似回复的句子发出：
#:   "用户已多次表示需要连接7楼打印机，但未说明具体位置。根据之前对话，7楼有…"
#: 这本质是内部推理（思考外显），不是给用户的有用回答——属「禁止暴露思考链」(需求 #3) 的延伸。
#: 与 _RE_REASONING_PREFIXES 不同：此处不以「我需要/我应该」等人称推理前缀开头，
#: 而是用第三人称描述用户/对话状态、或引用对话历史作为推理步骤开头，故此前全部漏网。
#:
#: 设计要点：
#: - 锚定 ^(MULTILINE) 仅剥【开头】段，避免误删中段合法引用
#:   （如用户真问「根据之前对话我们聊了啥」，bot 的回答里「根据之前对话」是正文，不应删）；
#: - (?:\b…)+ 支持连续多个开头叙述段（先「用户已多次表示…」再「根据之前对话…」）一次剥净；
#: - 各分支均以句末标点或逗号+空白结束，[^\n]* 不跨换行，保护后续正文。
_RE_META_NARRATION = _re.compile(
    r'^(?:'
    # 第三人称描述用户既往言行（内部叙述，非回复正文）
    # 必须含动词 + 实质内容 + 句末标点（避免惰性匹配只吃到「用户已多次表示」即停）
    r'用户(?:已多次|已经多次|多次|已|曾|之前|刚才|上次|此前)?'
    r'(?:表示|说|提到|说过|询问|问过|反馈|确认|要求|希望)'
    r'[^。！？\n]+[。！？]\s*'
    # 引用对话历史作为推理步骤（根据之前对话，…）
    r'|根据(?:之前|以前的|历史|上一段|上述|当前|这段)?(?:的)?对话[^，,。！？\n]{0,30}?[，,：:]\s*'
    r'|根据上下文[，,：:]\s*'
    # 总结 / 回顾式外显
    r'|综上所述[，,：:。.\s]*'
    r'|从(?:对话|整体|全局|目前|上述)[^。！？\n]{0,20}?来看[，,：:\s]*'
    r'|回顾一下[^。！？\n]{0,30}?[，,：:\s]*'
    r')+',
    _re.MULTILINE,
)

#: ── 开头思考内容 / 内部约束条件 泄漏（2026-07-27 晚 VPN 截图证实）──
#: 模型把「自述已掌握知识 / 内部决策 / 组织回答大纲 / 字数约束」当作回复开头发出：
#:   "根据知识库中的信息，我已经掌握了详细的VPN申请和使用指南。"
#:   "不需要调用搜索工具，直接提供准确的信息即可。"
#:   "让我组织一下回答内容：1. VPN申请流程 2. VPN基础信息 3. VPN使用详细步骤"
#:   "这个信息量较大，需要控制在256字以内。"
#: 这四类均属内部思考/计划过程（需求 #3 禁止暴露），但此前全部漏网——
#: 它们不以「我需要/我应该」等人称推理前缀开头，且思考与真实答案【同一行无换行】，
#: 故不能用「吃到行尾」的 _RE_INLINE_REASONING（会误吞答案）。
#:
#: 实现方式：不再用单一巨型「(?:(?:a)|(?:b)…)+」嵌套正则（括号平衡脆弱、+ 量词
#: 跨段扩展不稳定），改为「独立简单正则 + 循环从开头反复剥离」——每次只剥一个
#: 开头思考段，剥完 lstrip 再重新判断，直到无可剥。每个模式都简单可靠、易维护。
#: 每个模式以句末标点（。！？）或终结词（即可/就行/就好）为界，绝不跨标点吃正文。
_LEADING_THINKING_PATTERNS = [
    # ① 自述已掌握/已知知识（根据知识库/资料/文档 + 第一人称掌握/知道/了解…）
    # ★ 2026-07-27 深夜拓宽：「信息」搭配改为可选——变体「根据知识库我已掌握相关信息」
    #   （省略"中的信息"）此前漏网；仍要求「我+掌握类动词」才命中，正常引用不受影响。
    _re.compile(
        r'^(?:答[:：]\s*)?'
        r'根据(?:知识库|资料|文档|内部资料|已知|现有|检索结果|上下文)'
        r'(?:(?:中(?:的)?|里(?:的)?|的)?(?:信息|内容|资料))?[，,。]?\s*'
        r'我(?:已经|已)?(?:掌握|知道|了解|熟悉|清楚)[^。！？\n]*[。！？]'
    ),
    # ①b 根据(我的)?知识库/资料…「有关于X的信息」（无「我掌握」也命中）
    # ★ 2026-07-29 打印机场景：「根据我的知识库，有关于添加打印机的信息。」此前漏网
    #   ——① 要求「我掌握/知道」，此处是陈述式「有关于…的信息」，故单列宽松变体。
    #   仍要求以「的信息[。！？]」收尾，正常引用「根据知识库中的统计数据」不受限（见测试）。
    _re.compile(
        r'^(?:答[:：]\s*)?'
        r'根据(?:我的)?(?:知识库|资料|文档|内部资料|已知|现有|检索结果|上下文)'
        r'[，,。]?\s*有?关?于?[^。！？\n]{0,40}?的信息[。！？]'
    ),
    # ② 内部决策外显（不需要调用工具，直接提供…即可）
    _re.compile(
        r'^(?:答[:：]\s*)?'
        r'不需要(?:调用|使用)?(?:搜索|查询|检索)?(?:工具|搜索|查询|检索)?[，,。]?\s*'
        r'[^。！？\n]*?(?:即可|就行|就好)[。！？]?'
    ),
    # ③ 组织/规划回答大纲（让我组织/规划/准备…回答内容 + 可选编号大纲）
    # ★ 2026-07-29 拓宽：动词表加「回想/想想」（打印机场景「让我回想一下：…」漏网）；
    #   尾巴改为可选（(回答|回复|内容|答案|如下)+ 或 「：内容」），覆盖「让我回想一下：知识库中有…」。
    _re.compile(
        r'^(?:答[:：]\s*)?'
        r'让我(?:先|来|先来)?(?:分析|思考|理解|梳理|整理|总结|回顾|回想|想想'
        r'|组织|规划|准备|构思|撰写|编写|安排|打算)'
        r'(?:一下|好|下)?'
        r'(?:(?:回答|回复|内容|答案|如下)+[：:。\s]*|(?::|：)[^\n。！？]*[。！？]?)?'
        r'(?:\d+[.、)]\s*[^。！？\n]{1,40}[。！？\n]?\s*)*'
    ),
    # ④ 字数/长度约束外显（需要控制在256字以内 / 字数控制在…）
    _re.compile(
        r'^(?:答[:：]\s*)?'
        r'(?:需要控制在\s*\d+\s*字以内|字数(?:控制|限制)在\s*(?:约\s*)?\d+\s*字以内)[。！？]?'
    ),
    # ⑤ 角色/身份分析外显（根据我的角色定位/身份，我应该以[具体名字]的身份…）
    # ★ 2026-07-29 打印机场景：「根据我的角色定位，我应该以OWNER（IT工程师）的身份
    #   直接提供解决方案」此前漏网——_REASONING_BODY② 要求「我应该以(主人|用户|你)」，
    #   此处身份前是具体名字「OWNER」而非泛称，故单列变体。数字分身即本人，禁显身份分析。
    _re.compile(
        r'^(?:答[:：]\s*)?'
        r'根据我的(?:角色定位|身份|定位|设定)[，,：:]?\s*'
        r'我应该以[^。！？\n]{0,30}?身份[^。！？\n]*[。！？]'
    ),
    # ⑥ 内部决策外显（我需要/我应该 + 直接/先/马上 + 紧接行为动词）
    # ★ 2026-07-29 Jenkins 截图：「我需要直接回答这个问题，基于我的技术知识来处理。」
    #   此前漏网——①/② 不覆盖此形态（"我需要"后不是工具名/掌握动词）。
    #   本模式专杀「我需要/我应该 + 直接/先/马上 + 紧接行为动词」，即"内部决策"独立首句。
    #   防误伤：要求"我需要"后紧接行为动词（中间不隔主语"您/你"），所以"我需要您先确认..."
    #   因"我需要"与行为动词之间隔了"您"不匹配；"我需要看下日志"中"看"不在行为动词表
    #   （仅"回答/处理/分析/回复/解决/给出/提供/梳理/整理/回顾/思考/撰写/编写"），也不匹配。
    _re.compile(
        r'^(?:答[:：]\s*)?'
        r'我(?:需要|应该|必须|打算|准备)'
        r'(?:直接|先|马上|立即|立刻)?'
        r'(?:回答|处理|分析|回复|解决|给出|提供|梳理|整理|回顾|思考|撰写|编写)'
        r'[^。！？\n]{0,200}[。！？]'
    ),
    # ⑦ 内部推理外显（这是 + 问题/现象/情况/错误 + ... + 通常/往往/一般/经常 + ...）
    # ★ 2026-07-29 Jenkins 截图第4句：「这是一个典型的Jenkins流水线中用户名解析的问题，
    #   通常与身份认证或环境变量有关。」特征：句中同时含"问题"+"通常/往往/一般"两个独白
    #   型信号词。防误伤"这是一个好问题"——缺"通常/往往/一般"不命中。
    _re.compile(
        r'^(?:答[:：]\s*)?'
        r'这(?:是|属于)?(?:一个|一种|典型的|常见的|一种典型的|一个典型的)?'
        r'[^。！？\n]{0,200}?'
        r'(?:问题|现象|情况|错误|故障|异常)'
        r'[^。！？\n]{0,200}?'
        r'(?:通常|往往|一般|经常|大概率|大多是|多数情况下)'
        r'[^。！？\n]{0,200}[。！？]'
    ),
    # ⑧ 组织决策外显（让我给/来/提供 + 一个/一下 + 修饰词 + 回复/答案/方案/建议）
    # ★ 2026-07-29 Jenkins 截图第5句：「让我给出一个专业的技术回复。」——"让我"+"给出"
    #   型组织决策。3 模式要求：① 动词必须是给/来/提供/准备/撰写（排除"帮/看/查"等
    #   答案型动词）；② 要么带修饰词（专业/具体/准确/...）要么行为对象是"回复/回答/
    #   答复/答案"（response 型，非具体方案）；③ 数量词（一个/一下/个）后不允许出现
    #   "你/您"代词——"让我给您一个方案"因此不命中。
    _re.compile(
        r'^(?:答[:：]\s*)?'
        r'让我(?:直接|马上)?'
        r'(?:给(?:出)?|来|提供|准备|撰写)'
        r'(?:一个|一下|个)?'
        r'(?:'
        r'(?:专业的|具体的|准确的|详细的|简短的|清晰的|完整的)'
        r'(?:技术|详细)?'
        r'(?:回复|回答|答复|答案|方案|建议)'
        r'|'
        r'(?:回复|回答|答复|答案)'
        r')'
        r'[^。！？\n]{0,50}[。！？]'
    ),
    # ⑨ 自述已知具体事实（我知道/了解/熟悉/清楚 + URL 或 专名+事实动词）
    # ★ 2026-07-29 Jenkins 截图第1句：「我知道Jenkins发版服务器是 http://..., 调试服务器
    #   是 https://...。」——"我知道"被故意排除在 0.12/0.15 ①-⑤ 白名单外（避免误伤
    #   "我知道你的问题"型正常回答）。本模式作为定向补充。
    #   触发条件二选一：
    #     a) "我知道"+ 0~50 字符内出现 URL（http:// / https:// / ftp:// / ssh://）
    #        ——Jenkins 场景命中；
    #     b) "我知道"+ 0~50 字符内出现 专名 + 0~8 字符 + 事实动词（是/在/有/为/里）
    #        ——"我知道服务器地址是..."型命中。
    #   防误伤：
    #     - "我知道你的问题是想问VPN"：扫到"VPN"专名但其后是"。"无事实动词 → 不命中 ✓
    #     - "我了解这件事"：无 URL 无 专名 → 不命中 ✓
    #     - "我知道服务器地址"：扫到"服务器"但后跟"地址"非事实动词 → 不命中 ✓
    _re.compile(
        r'^(?:答[:：]\s*)?'
        r'我(?:知道|了解|熟悉|清楚)'
        r'(?:[^\n。！？]{0,50}?(?:'
        r'https?://|ftp://|ssh://'
        r'|'
        r'(?:Jenkins|Docker|K8s|Kubernetes|Linux|Windows|VPN|OA|钉钉|飞书|企业微信|微信'
        r'|服务器|系统|应用|服务|接口|集群|模块|端口|数据库|网站|工具|框架'
        r'|公司|部门|项目|SDK|API|流程|规范|制度|规定|账号|权限)'
        r'[\u4e00-\u9fff]{0,8}?(?:是|在|有|为|里)'
        r'))'
        r'[^。！？\n]*[。！？]'
    ),
    # ⑩ 复述用户问题（用户提到/说/反映/反馈/询问/问/...）
    # ★ 2026-07-29 Jenkins 截图第2句：「用户提到的问题是在Jenkins流水线构建中，...」
    #   原 step 0 `_RE_QUESTION_RESTATE` 只剥一次，连续多句"用户提到..."只能剥第一句。
    #   本模式作为循环内第 N+1 次剥（step 0 已剥首句，后续由本模式处理）。
    #   收紧：仅匹配"用户..."（去掉"你..."变体，因答案也常以"你"开头是合理结构）。
    _re.compile(
        r'^(?:答[:：]\s*)?'
        r'用户(?:询问|问|提问|想知道|提到|说|反映|反馈)'
        r'[^。\n]{0,300}'
        r'[。！？]'
        r'\s*\n?',
    ),
]

#: ── 开头「思考独白整块」泄漏（打印机场景 2026-07-29 证实）──
#: 弱模型把整段内心独白（根据我的知识库/让我回想/由于…/我应该询问/根据我的角色定位/
#: 让我先询问…）当回复开头，真实答案在独白之后的「您好！」才出现。逐句循环剥离会漏掉
#: 「由于…」「我应该询问…」这种无强人称前缀的推理句，故用「强内部标记开头 + 链式消费
#: + 用户称呼前瞻」整块删。
#: 仅当回复【以强内部标记链开头】且其后【紧跟用户指向句】时才触发——
#: 正常回答（如「公司VPN申请流程如下」「VPN申请步骤：1…」「让我帮你分析…」）不命中，
#: 因为要么开头不是内部标记，要么其后没有用户称呼，前瞻必败。
_RE_LEADING_THINKING_BLOCK = _re.compile(
    r'^(?:'
    # 首句必须是强内部标记
    r'(?:根据我的|根据系统|让我|我需要|我应该|基于我的|从上面的分析)'
    r'[^\n。！？]*[。！？]?\s*'
    # 后续可接若干内部推理句（以内部标记开头）
    r'(?:'
        r'(?:根据我的|根据系统|让我|我需要|我应该|基于我的|从上面的分析'
        r'|由于|不过|但|而且|这(?:通常|意味|说明|表明)|为了'
        r'|用户(?:已|多次|之前|刚才|曾|上次|此前)?)'
        r'[^\n。！？]*[。！？]?\s*'
    r'){0,8}'
    r')'
    # 前瞻：停在首个用户指向句之前（独白与答案的分界）
    # ★ 2026-07-29 收紧：移除裸「您」前瞻——曾误吞「我需要您先确认一下」「让我帮您看一下」
    #   等正常答案开头（"我需要"/"让我"+动词+您+动作型）。保留「您提到/您问/您可以先」
    #   等更具体的前瞻——它们要求"您"后接具体动词，不会在任意位置误命中。
    r'(?=您好|你好|亲|嗨|好的[，,：:]|关于您|针对您|您提到|您问|请问|我帮您|为您|下面为|首先[，,]|针对这个|针对您的问题|可以直接|以下是|您可以先)',
    _re.MULTILINE,
)

#: 内部标记（绝不应出现在用户可见消息中）
#: ★ 2026-07-27 新增：非括号形式的「系统提示」独立词泄漏
#: ★ 2026-07-27 全面排查补充：效率要求 / 主人沟通风格 段落标题
_RE_INTERNAL_MARKERS = _re.compile(
    r'【(?:'
    r'RAG\s+相关知识使用规则|身份约束|禁止补答历史问题'
    r'|RAG\s+护栏|系统指令|内部规则|Prompt|效率要求|主人沟通风格|最终约束'
    r')】'
    r'|(?:^|[\s，,。])系统提示(?=[\s，,。:：]|$)'
)

#: ★ 2026-07-27 全面排查新增：system prompt 各注入段的「整行回声」模式。
#: 模型有时把 system prompt 的注入行原样吐出（非改写），特征是行首带注入格式前缀：
#:   "身份:OWNER的数字分身。部门:..."       ← 基础身份段
#:   "规则:闲聊≤100字|技术≤300字;禁止内心独白;..."  ← 规则行
#:   "行为约束:不要主动联系第三方。..."       ← 外联护栏
#:   "工具约束:仅发给当前会话;..."            ← 工具约束
#:   "样例(主人原话风格参考):"                ← few-shot 标题
#:   "风格:直接务实，聚焦问题主体...不要..."   ← 风格段（须含祈使特征词，防误伤）
#: 整行删除；正常回复不会以这些注入格式开头。
_RE_PROMPT_ECHO_LINES = _re.compile(
    r'(?m)^\s*(?:'
    r'身份[:：][^\n]*数字分身[^\n]*'
    r'|规则[:：][^\n]*(?:禁止内心独白|闲聊≤|严禁在回复中出现)[^\n]*'
    r'|行为约束[:：][^\n]*(?:第三方|send_ding|send_message)[^\n]*'
    r'|工具约束[:：][^\n]*(?:当前会话|机器人自己|同轮)[^\n]*'
    r'|样例\s*[（(]\s*主人原话风格参考\s*[)）]\s*[:：]?[^\n]*'
    r'|风格[:：][^\n]{6,}?(?:不要|应该|偏向|避免|保持|禁止)[^\n]*'
    r')\s*$\n?'
)

#: ★ few-shot 样例对回声：「- 用户: xxx」+ 缩进「主人: yyy」成对出现
#: （system_prompt.py:187 注入格式），正常回复不会出现此格式。
_RE_FEW_SHOT_PAIR = _re.compile(
    r'(?m)^\s*-\s*用户\s*[:：][^\n]*\n\s+主人\s*[:：][^\n]*\n?'
)

#: ★ 低置信护栏括号文本回声（style.py:_LOW_CONF_GUARDRAIL 注入原文）
_RE_GUARDRAIL_PAREN = _re.compile(
    r'[（(]\s*风格护栏\s*[:：][^）)]*[)）]'
)

#: ★ 第二人称身份句回声：「你正在以XXX的数字分身身份」「你作为主人的数字分身」
#: 模型不会用「你」称呼自己 → 出现即 system prompt 原文回声，行内清除。
#: 三个精确分支防误伤（「你作为管理员，可以配置数字分身的风格」等正常讨论保留）：
#:   1. 带「正在/现在」时态词（明显是提示词句式）
#:   2. 以「身份/角色」结尾（截图证实的泄漏形态）
#:   3. system prompt 原文短语「你作为主人的数字分身」
#: 注意：「我是XX的数字分身」正常身份披露不受影响（主语是我非你）。
_RE_SECOND_PERSON_IDENTITY = _re.compile(
    r'你(?:正在|现在)(?:以|作为)[^\n。！？]{0,20}?的?数字分身(?:身份|角色)?[^\n。！？]{0,30}[。！？；;，,]?'
    r'|你(?:以|作为)[^\n。！？]{0,20}?的?数字分身(?:身份|角色)[^\n。！？]{0,30}[。！？；;，,]?'
    r'|你作为主人的数字分身[^\n。！？]{0,30}[。！？；;，,]?'
)

#: _RE_FULL_REASONING_LINE / _RE_INLINE_REASONING 已统一在上方由 _REASONING_BODY 派生，
#: 此处不再重复定义（单源化，避免 inline/prefix 不同步）。

#: ★ 2026-07-27 截图证实 P0 泄漏：LLM 把工具调用 XML 标签当正文输出。
#: 截图原文：「...直接给方案。<tool_calls><parameter=action>view
#: <parameter=section>dws</tool_calls></tool_call」
#:
#: 某些模型/提供商使用 XML 格式传递工具调用（非标准 OpenAI function calling），
#: 当解析失败或模型把 tool_call 标签混入 content 字段时，原始 XML 会直达用户。
#:
#: 覆盖范围：
#:   1) <tool_calls>...</tool_calls> 完整块（含内部 <parameter=...> 等子标签）
#:   2) 闭合标签变体（</tool_call 是常见模型输出错误）
#:   3) 孤立 <parameter=key>value 标签
#:   4) 其他已知模型 XML 伪标签：<thinking>/<reasoning>/<function_call>/
#:      <invoke>/<output>/<response>/<result>/<answer>/<scratchpad>
#:   5) <[a-z_]+= 风格的伪属性标签（如 <action=view>）
#:
#: 安全设计：
#:   - 只清除「类 XML 标签」形态，不触碰正常尖括号（数学符号、比较运算符等）
#:   - 标签名限制为小写字母+下划线+数字（<Tool> 不误删，但模型输出的标签通常全小写）
#:   - 必须含 > 闭合尖括号（防止误删 "< 100" 这类正常内容）
_RE_TOOL_CALL_XML = _re.compile(
    r'<tool_calls\s*>.*?</tool_calls\s*>'        # 完整 <tool_calls> 块
    r'|</?tool_calls\s*>'                          # 孤立开/闭标签
    r'|</?tool_call\s*>?'                          # 闭合变体（截图证实可缺 >）
    r'|<parameter=[^\s>]+[^>]*>'                   # <parameter=xxx> 子标签
    r'|<(?:thinking|reasoning|function_call|invoke'
    r'|output|response|result|answer|scratchpad'
    r'|bot_think|think_cache|private)\b[^>]*>'     # 已知模型伪标签开
        r'|</(?:thinking|reasoning|function_call|invoke'   # 闭标签 </xxx>
    r'|output|response|result|answer|scratchpad'
    r'|bot_think|think_cache|private)\s*>?'         # 已知模型伪标签闭（可缺 >）
    r'|<[a-z_][a-z0-9_]*=[^\s>]+[^>]*>',           # <key=value> 伪属性标签
    _re.DOTALL,
)

#: 素材分段分隔线（「===== 2026-09-05 =====」）：summarize_conversation 按
#: 「===== 日期 =====」给 LLM 分段喂素材，模型偶尔把分隔线照抄进输出，
#: 违反「【对话摘要】YYYY-MM-DD」输出规范且污染 Web 摘要卡片。落库前整行剥离。
_RE_MATERIAL_DATE_SEP = _re.compile(r'^\s*=+\s*\d{4}-\d{2}-\d{2}\s*=+\s*$', _re.MULTILINE)

#: 历史消息时间/发言人前缀回声头统一由 src.llm.reply_sanity 定义，
#: 避免判定/剥离两处口径漂移（2026-12-04 / 12-25 截图事故）。

#: 无 incoming_text 时用的兜底答案起点：只在回声头部之后找这些高置信开场白，
#: 且要求前面至少 12 字符（避免把正常短句里的「可以」之类误当边界）。
_RE_ECHO_ANSWER_START = _re.compile(
    r'好的[，,\s]|您好|你好[，,\s]|收到[，,\s]|请问|关于您|针对您'
    r'|我帮您|我帮你|我来看看|我查一下|以下是|下面为|抱歉[，,\s]'
)


def _strip_echoed_history_line(reply: str, incoming_text: str = "") -> str:
    """剥掉模型复述的「[今天 HH:MM] 姓名：原话」前缀，保留其后的真实回答。

    优先用本轮 ``incoming_text`` 做**逐字匹配**（本仓 sanitize_reply 的主调用
    链由 process_message 透传），命中即精确切除；历史版本被截断时按最长公共
    前缀切除。没有 incoming 的旁路（工具 / 草稿）才退到高置信开场白启发式。
    """
    cleaned = reply
    for _ in range(5):  # 最多剥 5 条回声历史，防恶意长串
        m = _RE_HISTORY_ECHO_HEADER.match(cleaned)
        if not m:
            break
        body = cleaned[m.end():]
        if not body:
            return ""
        cut = 0
        if incoming_text:
            cand = incoming_text.strip()
            if len(cand) >= 8 and body.startswith(cand):
                cut = len(cand)
            else:
                # 历史片段被 _truncate_long_message 截短时仍按公共前缀剥
                for a, b in zip(body, cand, strict=False):
                    if a != b:
                        break
                    cut += 1
                if cut < 12:
                    cut = 0
        if not cut:
            hit = _RE_ECHO_ANSWER_START.search(body, 12, min(len(body), 400))
            cut = hit.start() if hit else 0
        if not cut:
            # 只有头部是确定非法的：至少把头部剥掉，不留发言人/时间前缀；
            # 剥完只剩空壳时整条丢弃，绝不把 [卡片] 之类发给对方。
            rest = body.lstrip()
            return rest if is_outbound_text(rest) else ""
        cleaned = body[cut:].lstrip()
    return cleaned


#: ── 流程词敏感检测正则 ──────────────────────────────────────────────────
#: 当 kb_context 中不包含这些词但 reply 中出现时，说明模型在编造知识库中不存在的
#: 流程/申请/审批路径。匹配的整句整段将被清除。
_PROCESS_KEYWORDS_RE = _re.compile(
    r'(?:'
    r'(?:去|到|在|走|通过)?(?:OA|ERP|钉钉|飞书|企业微信|工作台)\s*(?:审批|申请|提交|办理|操作|流程)'
    r'|(?:OA审批|采购申请|软件采购|采购流程|申请流程|审批流程|采购审批)'
    r'|(?:找|联系|向)\s*[^\s，,。！？]{0,6}(?:部门|审批|采购|行政|IT)\s*(?:申请|审批|处理)'
    r'|(?:走|提交|发起)\s*(?:采购|申请|审批)\s*(?:流程|单)'
    r')'
)

#: 通用流程编造检测词表（在 kb_context 未命中时触发）。
_PROCESS_FABRICATION_WORDS = {"申请", "采购", "审批", "OA审批", "采购流程", "审批流程"}


#: ── 引文中的系统相关性分数清除 ────────────────────────────────────────────
#: 「—— 依据：《文档名》（相关度78%）」中的（相关度XX%）属内部指标，泄露给用户既无
#: 意义也暴露系统实现；仅剥离分数括号，保留《文档名》作为溯源展示（透明但不泄内参）。
_RE_CITATION_SCORE = _re.compile(r'(《[^》\n]+》)\s*（相关度\s*\d+%?）')

#: ── LLM 自行生成的整段引文剥离（默认开启，防自污染回灌）─────────────────
#: LLM 若从历史坏回复学会输出「—— 依据：《doc》（相关度78%）」格式，属提示词/推理
#: 泄漏，且会与 reply_helpers 官方页脚重复。整段（含前缀与文档名）剥离，溯源统一由
#: reply_helpers 页脚（受 citation_enabled 控制）作为唯一真相源。
#: 匹配「—— 依据：/—— 参考来源：」+ 一个或多个《doc》（可选带相关度分数），支持
#: 顿号连接的多个引文；可选前导换行/空白一并清掉，避免残留空行。
_RE_CITATION_FULL = _re.compile(
    r'\n{0,3}\s*——\s*(?:依据|参考来源)\s*[：:]\s*'
    r'(?:《[^》\n]+》\s*(?:（相关度\s*\d+%?）)?(?:\s*[、,]\s*)?)+'
)



# ── 回复完整性检测（供末尾自动续写补全使用） ───────────────────────────────
# 判定一条回复是否"未正常结尾"，用于触发一次低成本 LLM 续写。
# 高精度优先：仅当出现明显截断信号才判定不完整，避免误伤正常短回复。
_REPLY_CONNECTORS = (
    "以及", "或者", "并且", "然后", "还是", "但是", "如果", "需", "和",
    "或", "与", "及", "且", "即", "例如", "比如", "需先", "请先",
)
_TERMINAL_PUNCT = "。！？!?…"

# 平台表情占位符（钉钉/飞书等把 emoji 序列化成 [抱拳] [微笑] 这类中括号词）。
# 回复以表情收尾是正常且常见的（"……就行。[抱拳]"），不应被当成"没有句末标点"。
_RE_TRAILING_EMOJI = _re.compile(r"(?:\s*\[[^\[\]]{1,10}\])+$")

# 其它天然不以句末标点收尾的结构：闭合标签（<card>、</card>）、代码围栏、表格行。
# 不剥掉就会被判"无句末标点"→ 触发续写器把标记当未完句，凭空编内容拼在标记后面
# （2026-09-02 "[抱拳]" 事故；2027-01-02 "</card>好的，请给我需要补全的内容。" 事故）。
_RE_STRUCTURAL_TAIL = _re.compile(
    r"(?:</[A-Za-z][^>]*>|```|(?:^|\n)\s*\|[^\n]*\|)\s*$"
)


def _strip_trailing_emoji(text: str) -> str:
    """剥掉结尾连续的表情占位符，返回用于判断"是否收尾"的正文。"""
    return _RE_TRAILING_EMOJI.sub("", text.rstrip()).rstrip()


def _strip_structured_tail(text: str) -> str:
    """剥掉结尾所有合法的结构化收尾（表情/闭合标签/代码围栏/表格行）。"""
    s = text.rstrip()
    while True:
        prev = s
        s = _RE_TRAILING_EMOJI.sub("", s).rstrip()
        s = _RE_STRUCTURAL_TAIL.sub("", s).rstrip()
        if s == prev:
            return s


def _split_sentences(text: str) -> "list[str]":
    """按句末标点切分（保留标点），过滤空段。用于逐句检测截断。"""
    if not text:
        return []
    return [seg for seg in _re.split(r'(?<=[。！？!?])', text.rstrip()) if seg.strip()]


def _segment_is_incomplete(seg: str) -> bool:
    """单句是否以逗号/顿号/分号或连接词收尾（即未正常结束）。"""
    seg_s = seg.rstrip()
    if not seg_s:
        return False
    last = seg_s[-1]
    if last in "，,、；;":
        return True
    for c in _REPLY_CONNECTORS:
        if seg_s.endswith(c):
            return True
        if len(seg_s) > len(c) and seg_s[-(len(c) + 1):-1] == c and last in _TERMINAL_PUNCT:
            return True
    return False


def _is_reply_incomplete(text: str) -> bool:
    """返回 True 表示回复很可能被截断 / 未正常收尾。

    关键修复（2026-07-28 用户反馈）：之前只检查**最后一句话**，导致
    "……申请预算及。建议协助评估走正规采购渠道。" 这种「中间句截断、末尾句完整」
    的半截话被漏判（只看末尾句号就判"完整"）。现改为**扫描整段所有句子**，
    任意一句以连接词/逗号收尾即判不完整。

    信号：
      1) 任意句以逗号/顿号/分号结尾 —— 明显未完；
      2) 任意句以连接词结尾（可后接一个句末标点，如"及。""与。"）；
      3) 整条无句末标点且篇幅已具规模（>=30 字）、非列表/冒号收尾 —— 大概率
         被弱模型早停截断（如"……申请预算及" / "……申请预算"）。
    短回复（<30 字）即便无标点也不触发，避免误伤"好的""收到"等正常短句。
    """
    if not text:
        return False
    s = text.rstrip()
    if not s:
        return False
    # 逐句检查——不只看最后一句（见上"申请预算及。建议…"漏判案例）。
    for seg in _split_sentences(s):
        if _segment_is_incomplete(seg):
            return True
    # 3) 整条无句末标点 + 篇幅足够 + 非列表/冒号收尾。
    #    先剥掉尾部合法结构化收尾（表情占位符、</card> 等闭合标签、代码围栏、
    #    表格行）——这些天然不以句号结尾，误判成截断会让续写器把标记当未完句，
    #    凭空编内容拼在标记后面（2026-09-02 "[抱拳]"、2027-01-02 "</card>" 事故）。
    body = _strip_structured_tail(s)
    if not body:
        return False
    if body[-1] not in _TERMINAL_PUNCT and len(body) >= 30 and body[-1] not in "：:、":
        return True
    return False


def _strip_leading_sender_name(reply: str, sender_name: str) -> str:
    """剥掉回复开头复述当前对话者姓名的称呼（「某某，收到」→「收到」）。

    只精确匹配本轮 ``sender_name`` 加标点分隔符，不猜昵称或称谓，
    避免误伤正常提到第三方姓名的正文；剥完为空则保留原文交由上游判空回复。
    """
    name = (sender_name or "").strip()
    if not name or not reply:
        return reply
    pattern = _re.compile(r'^\s*' + _re.escape(name) + r'[，,：:]\s*')
    cleaned = pattern.sub('', reply, count=1)
    return cleaned if cleaned.strip() else reply


def sanitize_reply(
    reply: str,
    kb_context: str = "",
    rag_empty: bool = False,
    hide_citation: bool = False,
    incoming_text: str = "",
    sender_name: str = "",
) -> str:
    """清除 LLM 回复中的推理痕迹与系统提示词泄漏。

    模型有时会把 system prompt 中的指令改写后塞进 response.content，
    例如：「我需要按照主人OWNER的IT工程师身份来处理这个问题」
    「根据提供的【相关知识】」「我应该用主人的风格来回复」。
    2026-07-27 截图证实新增泄漏模式：「根据系统提示，我需要以XXX的数字分身身份」
    「用户询问XXX。我需要...」「用主人真实的沟通风格来回答」。
    2026-07-27 晚截图证实：第三人称元叙述 / 对话状态总结外显
    （「用户已多次表示...根据之前对话...」）——本质仍是思考链暴露。

    本函数是代码层硬兜底，不依赖模型遵守"禁止内心独白"等软性指令。
    清洗在 ``enforce_brevity`` 入口自动执行，覆盖流式与非流式两条路径。

    rag_empty: 空-RAG 模式——知识库检索为零时启用激进清洗。
    """
    if not reply:
        return reply

    # ================================================================
    # 空-RAG 强制清洗：知识库无匹配时，对 LLM 生成内容做激进清洗，
    # 防止模型用训练数据「补全」编造内容。
    # ================================================================
    if rag_empty:
        _original_len = len(reply)
        cleaned = reply

        # 1) 删除所有 URL（http/https 开头）
        cleaned = _re.sub(r'https?://[^\s\u4e00-\u9fff，。！？；：""''（）《》…—\n]*', '', cleaned)
        # 2) 删除所有「IP:端口」格式
        cleaned = _re.sub(r'\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}(:\d{2,5})?\b', '', cleaned)
        # 3) 删除《...》文档引用
        cleaned = _re.sub(r'《[^》\n]+》', '', cleaned)
        # 4) 删除「相关度XX%」系统内部分数（仅引文分数，不误伤正常百分比如降水概率 60%）
        cleaned = _re.sub(r'相关度\s*\d{1,3}\s*%', '', cleaned)
        # 5) 删除 "参考：" 及其后续内容（到行尾）
        cleaned = _re.sub(r'参考[：:][^\n]*', '', cleaned)
        # 6) 删除 "供参考" / "仅供参考" 及其前面逗号
        cleaned = _re.sub(r'[，,]\s*仅供参考', '', cleaned)
        cleaned = _re.sub(r'[，,]\s*供参考', '', cleaned)

        # 清理多余空白
        cleaned = _re.sub(r'\n{3,}', '\n\n', cleaned)
        cleaned = cleaned.strip()

        # 如果清洗后内容变化超过 75%，才用兜底回复覆盖
        # （原阈值 60% 过激进：正常回复含 URL/IP 被剥后易误触发，导致自然表达被模板替换、还原度骤降）
        if len(cleaned) == 0 or (len(cleaned) / max(_original_len, 1)) < 0.25:
            logger.warning(
                "[sanitize][空RAG] 清洗后内容缩减超60%% (%d→%d)，替换为兜底回复",
                _original_len, len(cleaned),
            )
            return "知识库中暂未收录相关信息。"
        reply = cleaned

    original = reply
    cleaned = _strip_leading_sender_name(reply, sender_name)
    if cleaned != original:
        logger.warning("[sanitize] 已剥离开头复述的对话者称呼: %d -> %d 字符",
                       len(original), len(cleaned))

    # 0.0) ★ 历史消息「[今天 HH:MM] 姓名：原话」整段回声（2026-12-04 截图）
    #      必须在推理/复述类清洗之前：回声里常含「用户…」「我需要…」等词，
    #      先剥回声才能避免后续正则把真实回答一起吃掉。
    _before_echo = cleaned
    cleaned = _strip_echoed_history_line(cleaned, incoming_text)
    if cleaned != _before_echo:
        logger.warning(
            "[sanitize] 已剥离历史消息格式回声: %d -> %d 字符",
            len(_before_echo), len(cleaned),
        )

    # 0) ★ 剥离回复开头的「用户询问{问题}。」问题复述前缀
    #    模型常把 user query 改写后当回复开头（如 "用户询问公司VPN如何申请。"），
    #    后面紧跟推理痕迹或正常回答。此模式整段切除。
    #    用 [^。\n]{0,300} 限制在单句/单行内，不跨句号或换行吃正常内容。
    #    ★ 2026-07-29 Jenkins 截图拓宽：「用户提到的问题是...」「用户说...」同样属
    #    内部复述/思考外显，原白名单只覆盖"用户询问/问/提问/想知道"漏网。
    _RE_QUESTION_RESTATE = _re.compile(
        r'^(?:用户(?:询问|问|提问|想知道|提到|说|反映|反馈)|你(?:问|询问|想知道))'
        r'[^。\n]{0,300}'    # 单句内复述（不跨句号/换行）
        r'[。！？]'           # 必须以句末标点结束
        r'\s*\n?',            # 可选尾随空白+换行
    )
    cleaned = _RE_QUESTION_RESTATE.sub('', cleaned, count=1)  # 只剥开头一次

    # 0.12) ★ 开头「思考独白整块」泄漏（打印机场景 2026-07-29 证实）
    #     整段内心独白当回复开头，真实答案在独白后的「您好！」才出现。
    #     必须在 0.15 循环剥离【之前】执行：若先跑循环，会先删掉首句强内部标记
    #     （如「根据我的知识库…」），导致剩余以「由于…」等非强标记句开头，
    #     block 正则（要求首句为强内部标记）匹配失败、整块漏删。
    #     仅当回复以【强内部标记链】开头、且其后【紧跟用户指向句】时触发，
    #     绝不误伤正常回答（见 _RE_LEADING_THINKING_BLOCK docstring）。
    _before_block = cleaned
    cleaned = _RE_LEADING_THINKING_BLOCK.sub('', cleaned, count=1).lstrip()
    if cleaned != _before_block:
        logger.warning(
            "[sanitize] 已清除开头思考独白整块: %d -> %d 字符",
            len(_before_block), len(cleaned),
        )

    # 0.15) ★ 开头思考内容 / 内部约束条件 泄漏（2026-07-27 晚 VPN 截图证实）
    #     模型把「自述已掌握知识 / 内部决策 / 组织回答大纲 / 字数约束」当作回复
    #     开头发出，例如：
    #       "根据知识库中的信息，我已经掌握了详细的VPN申请和使用指南。"
    #       "不需要调用搜索工具，直接提供准确的信息即可。"
    #       "让我组织一下回答内容：1. VPN申请流程 2. … 这个信息量较大，需要控制在256字以内。"
    #     这四类均属内部思考/计划过程（需求 #3 禁止暴露），此前全部漏网——
    #     不以「我需要/我应该」前缀开头，且与真实答案【同一行无换行】，
    #     故不能用「吃到行尾」的 inline 正则（会误吞答案）。
    #     改用语义明确的「独立简单正则 + 循环从开头反复剥离」：每次用
    #     _LEADING_THINKING_PATTERNS 中匹配开头者删一段，lstrip 后重判，
    #     直到无可剥（多段连续思考也能一次清干净）。各模式以句末标点或
    #     终结词（即可/就好）为界，绝不跨标点吃正文。
    _lt_guard = 0
    while _lt_guard < 20:
        _lt_guard += 1
        _lt_stripped = False
        for _lt_pat in _LEADING_THINKING_PATTERNS:
            if _lt_pat.match(cleaned):
                cleaned = _lt_pat.sub('', cleaned, count=1).lstrip()
                _lt_stripped = True
                break
        if not _lt_stripped:
            break

    # 0.18) ★ 内部决策自述剥离（2026-12-25 截图事故）
    #     模型把 system prompt 的判定规则改写成第三人称自述，随回复开头发出：
    #       "新话题，先按电脑音频设备故障排查。对方要的是可执行办法，直接给步骤，
    #        不承诺替他操作。"
    #     后面跟着的正常答案（排查步骤）必须保留，故此处**只剥前缀**。
    #     判定与剥离逻辑统一收口在 src/llm/reply_sanity.py（输出侧单一事实来源），
    #     判据为「内部判定/框架信号」与「应答策略信号」在同一段内共现，
    #     正常回复零误伤（见该模块 docstring）。
    _before_narration = cleaned
    cleaned = strip_decision_narration(cleaned)
    if cleaned != _before_narration:
        logger.warning(
            "[sanitize] 已剥离内部决策自述前缀: %d -> %d 字符",
            len(_before_narration), len(cleaned),
        )

    # 0.2) ★ 第三人称元叙述 / 对话状态总结 外显（2026-07-27 晚截图证实）
    #     「用户已多次表示需要连接7楼打印机，但未说明具体位置。根据之前对话，7楼有…」
    #     这是思考链以第三人称包装发出，属内部推理，必须剥开头段只留最终回复。
    #     锚定 ^ 仅剥开头，避免误删中段合法引用（如用户真问"根据之前对话我们聊了啥"）。
    cleaned = _RE_META_NARRATION.sub('', cleaned)

    # 0.5) ★ P0：清除工具调用 XML 标签泄漏（2026-07-27 截图证实）
    #     LLM 把 <tool_calls><parameter=action>view... 当正文输出。
    #     此类标签绝非正常回复内容，无条件清除。
    cleaned = _RE_TOOL_CALL_XML.sub('', cleaned)

    # 1) 删除整行都是推理痕迹的行
    cleaned = _RE_FULL_REASONING_LINE.sub('', cleaned)

    # 1.5) ★ 删除 system prompt 注入段的整行回声（身份:/规则:/行为约束:/样例/风格:）
    cleaned = _RE_PROMPT_ECHO_LINES.sub('', cleaned)
    # ★ 删除 few-shot 样例对回声（- 用户: xxx / 主人: yyy 成对格式）
    cleaned = _RE_FEW_SHOT_PAIR.sub('', cleaned)
    # ★ 删除低置信护栏括号文本（（风格护栏：...））
    cleaned = _RE_GUARDRAIL_PAREN.sub('', cleaned)
    # ★ 删除第二人称身份句回声（你正在以XXX的数字分身身份...）
    cleaned = _RE_SECOND_PERSON_IDENTITY.sub('', cleaned)

    # 2) 删除包含内部标记（【相关知识】【身份约束】等）的整行
    cleaned = _re.sub(r'(?m)^\s*.*' + _RE_INTERNAL_MARKERS.pattern + r'.*$', '', cleaned)

    # 3) 行内残留的内部标记文本替换为空
    cleaned = _RE_INTERNAL_MARKERS.sub('', cleaned)

    # 4) 清除行内拼接的推理痕迹（模型有时把独白句粘在正常内容后面，无换行）
    #    例如 "...检查「Print Spooler」服务状态）我应该用主人的风格来回复..."
    cleaned = _RE_INLINE_REASONING.sub('', cleaned)

    # 4.5) ★ 流程词敏感检测（仅「空-RAG / 无知识库接地」时启用）
    #     旧逻辑：只要 kb_context 非空就做「回复流程词 ∉ KB 原文 → 判编造并逐句删除」。
    #     该子串比对极不可靠：KB 片段被截断、答案合法使用同义/相关词（审批/申请/流程
    #     是 CRM/OA/HR 等业务域的正常词汇）都会触发误杀——如「审批角色不存在或没有
    #     相关员工」这种**基于检索文档的真实答案**被整句删掉，反而把「—— 依据：…」
    #     推理痕迹留下，结果只剩一句引用、毫无答案（2026-07-31 实测）。
    #     改为仅在 rag_empty（KB 未命中、无任何接地）时激进删除：此时模型无据可依，
    #     编造流程路径风险最高；KB 已命中时答案是接地的，领域词是正常引用，删句=误杀。
    #     带箭头的虚构路由（钉钉→工作台→申请）由 gate_reply 末端闸门兜底，无需此处。
    if rag_empty:
        _has_fabrication = any(
            w in cleaned and w not in kb_context
            for w in _PROCESS_FABRICATION_WORDS
        )
        if _has_fabrication:
            _before = cleaned
            # 1) 精确模式：清除含标准流程句式（去OA审批 / 找IT部门申请 / 提交采购单 等）
            cleaned = _PROCESS_KEYWORDS_RE.sub('', cleaned)
            # 2) 段落级兜底：逐句检查，若句子含编造词且 KB 中不存在则剔除
            _sentences = _re.split(r'(?<=[。！？])\s*', cleaned)
            _kept = []
            for _s in _sentences:
                _s_clean = _s.strip()
                if not _s_clean:
                    continue
                _has_proc_kw = any(w in _s_clean for w in _PROCESS_FABRICATION_WORDS)
                _all_in_kb = all(w in kb_context for w in _PROCESS_FABRICATION_WORDS if w in _s_clean)
                if _has_proc_kw and not _all_in_kb:
                    logger.warning(
                        "[sanitize] 流程词敏感检测命中，剔除编造句: %s",
                        _s_clean[:80],
                    )
                    continue
                _kept.append(_s_clean)
            cleaned = '，'.join(_kept) if _kept else cleaned
            if cleaned != _before:
                logger.warning(
                    "[sanitize] 已清除流程编造内容: %d -> %d 字符",
                    len(_before), len(cleaned),
                )

    # 5) 清理因删行/删段产生的多余空行（连续2个以上换行压缩为1个）
    cleaned = _re.sub(r'\n{3,}', '\n\n', cleaned)
    cleaned = cleaned.strip()

    # 5.5) 粘连标点修复：句末标点（。！？；）后紧跟逗号属冗余，删除逗号。
    #      例："软件。，建议先联系IT" → "软件。建议先联系IT"
    cleaned = _re.sub(r'([。！？；])[，,]', r'\1', cleaned)

    # 5.55) ★ 剥离 LLM 自行生成的整段引文（默认开启，防自污染回灌 + 双引文）。
    #       hide_citation=True 时把「—— 依据：《doc》（相关度78%）」整段（含前缀与
    #       文档名）清除，溯源统一交给 reply_helpers 官方页脚（受 citation_enabled 控制）。
    #       若关闭（hide_citation=False），则保留《doc》溯源、仅由 5.6 剥掉内部分数。
    if hide_citation:
        _before_cit = cleaned
        cleaned = _RE_CITATION_FULL.sub('', cleaned)
        if cleaned != _before_cit:
            logger.warning(
                "[sanitize] 已剥离 LLM 自生成引文: %d -> %d 字符 (%s…)",
                len(_before_cit), len(cleaned),
                cleaned[:60].replace('\n', ' '),
            )

    # 5.6) 清除引文中的系统相关性分数（相关度XX% 属内部指标，不应泄露给用户）。
    #      「—— 依据：《文档名》（相关度78%）」→「—— 依据：《文档名》」，保留溯源、不泄内参。
    cleaned = _RE_CITATION_SCORE.sub(r'\1', cleaned)

    if cleaned != original:
        logger.warning(
            "[sanitize] 已清除推理痕迹: %d -> %d 字符 (截断: %s…)",
            len(original), len(cleaned),
            cleaned[:80].replace('\n', ' '),
        )

    # 出口统一闸：清洗后若只剩空壳（纯标点 / 占位符 / 媒体引用 / 空白），
    # 返回空串由上游按「空回复」抑制，绝不复原原文、绝不让空壳外发。
    if not is_outbound_text(cleaned):
        if cleaned:
            logger.warning("[sanitize] 清洗后仅剩空壳，整条抑制: %r", cleaned[:80])
        return ""
    return cleaned


def strip_internal_artifacts(text: str) -> str:
    """保守清洗：仅剥离「绝不可能出现在正常摘要/正文」的模型泄漏产物——
    XML 工具调用标签（<tool_calls>/<thinking> 等）与【系统指令】类内部标记括号。

    与 ``sanitize_reply`` 的区别：不做元叙述 / 思考前缀 / 问题复述剥离——
    那些模式在「对话摘要」等内部存储文本里可能是合法正文（如「根据之前对话…」），
    激进清洗会误删有效摘要内容。本函数只清除 categorically 非法的产物，
    用于 `summarize_conversation` 等回灌上下文/标题来源的落库前兜底，安全性优先。
    """
    if not text:
        return text
    cleaned = _RE_TOOL_CALL_XML.sub('', text)
    cleaned = _RE_INTERNAL_MARKERS.sub('', cleaned)
    # 素材分段分隔线回显：「===== 2026-09-05 =====」是喂给 LLM 的素材格式，
    # 摘要输出规范只允许「【对话摘要】YYYY-MM-DD」打头；模型偶尔照抄素材格式，
    # 该行落库后 Web 摘要卡片首行只剩分隔线、看起来像空摘要。整行删除绝对安全
    # （正常摘要正文不可能包含纯「=+ 日期 =+」行）。
    cleaned = _RE_MATERIAL_DATE_SEP.sub('', cleaned)
    # 剥离后可能留下行首空行，压掉首尾空白即可（段间结构不动）
    return cleaned.strip()


# ── 末端整句闸门（B 方案） ──────────────────────────────────────────────────
#
# 解决「自污染闭环」：AI 自己的坏回复被存进 messages 表，下一轮 prompt_builder
# 把整段历史（含坏回复）喂回模型，模型把坏句式当 few-shot 示范照抄。
#
# 与已删除的 owner-contact 正则套件（子串删除、留残句「建议协助评估」）本质不同：
#   - 本闸门只做「整句替换」——命中即把整条回复换成安全降级模板，绝不部分删除；
#   - 只针对两类「模型无论如何都不该产出」的确定性错误，不做岗位/部门穷举：
#       1) 主人的名字出现在「联系/评估/审批/协助/走正规」等口吻
#          （数字分身即本人，不应出现「由OWNER评估」「联系OWNER」）；
#       2) 编造的流程路径（带箭头的「钉钉→工作台→申请」式虚构路由，
#          正常指引「通过钉钉工作台走OA审批」不含箭头故不命中）。
#   - 触发后返回 (安全模板, True)；未触发返回 (原回复, False)。
#   - 调用方责任：触发时**绝不把坏原句入库**（用返回值替换后再存储/发送）。

_GATE_FALLBACK_REPLY = (
    "我已记录你的需求，正在帮你处理。"
    "如需采购或授权类事项，建议先与部门负责人或直属领导确认业务需求，"
    "再走公司正规采购或授权流程。"
)


def gate_reply(reply: str, user_name: str = "", user_title: str = "") -> "tuple[str, bool]":
    """末端整句闸门。返回 (output, triggered)。

    user_name / user_title 来自 agent（变量化，换岗位零改动）。
    命中后整句替换为安全模板，调用方须用返回值覆盖后再落库/发送。
    """
    if not reply:
        return reply, False

    triggered = False

    # 1) 主人名字 + 评估/审批/协助/走正规 口吻（整句层面）
    #    短回复（≤20字）几乎不可能是自引用泄漏，跳过以避免误伤真人简短表达
    if user_name and len(reply) > 20:
        name = _re.escape(user_name)
        name_pat = _re.compile(
            rf"(?:由\s*{name}"
            rf"|经\s*{name}"
            rf"|联系\s*{name}"
            rf"|找\s*{name}"
            rf"|{name}\s*[（(]?[^）)\n]{{0,20}}?[)）]?\s*"
            rf"(?:评估|审批|协助|处理|走正规|评估后|评估并))"
        )
        if name_pat.search(reply):
            triggered = True

    # 2) 编造的流程路径（仅带箭头的虚构路由，避免误伤正常无箭头指引）
    if not triggered:
        fabricate_pat = _re.compile(
            r"通过\s*钉钉\s*[→\-—~]\s*工作台"
            r"|钉钉\s*[→\-—~]\s*工作台\s*[→\-—~]\s*申请"
        )
        if fabricate_pat.search(reply):
            triggered = True

    if not triggered:
        return reply, False

    logger.warning(
        "[gate] 命中末端闸门：回复疑似自引用/编造流程，已整句替换为安全模板。"
        " user_title=%r reply=%r", user_title, reply[:120],
    )
    return _GATE_FALLBACK_REPLY, True


# ── 长度截断 ───────────────────────────────────────────────────────────────

_RE_BULLET_LIST = _re.compile(r'(?m)^[\-\*\u2022\u25cf]\s+\S')
_RE_ORDERED_LIST = _re.compile(r'(?m)^\d+[\.\)、]\s+\S')


def enforce_brevity(agent: Any, reply: str) -> str:
    """硬性截断过长回复。这是最后一道防线，防止模型无视指令输出长篇大论。

    结构化 / markdown 卡片（天气、日程、列表等）允许更长，避免卡片被砍断破坏排版；
    但仍设硬上限防止模型借机灌水。

    上限可由 config.llm.brevity_hard_cap 覆盖（0=沿用 advanced.hard_truncation_chars）。
    """
    # 先清洗推理痕迹，再做长度截断
    kb_context = (
        getattr(agent, "_last_kb_relevant_knowledge", "")
        if hasattr(agent, "_last_kb_relevant_knowledge") else ""
    )
    rag_empty = getattr(agent, "_last_rag_empty", False) if hasattr(agent, "_last_rag_empty") else False
    # 是否剥离 LLM 自生成引文（默认开，防自污染回灌 + 双引文）
    hide_citation = True
    if agent is not None and hasattr(agent, "config"):
        hide_citation = (
            getattr(getattr(agent.config, "advanced", None), "citation_hide_generated", True)
            if hasattr(getattr(agent, "config", None), "advanced") else True
        )
    # 本轮收到的原文：供清洗层**逐字**识别「模型把历史消息连原话复述进回复」，
    # 避免用启发式猜引文边界（2026-12-04 截图事故）。
    incoming_text = getattr(agent, "_last_incoming_text", "") if agent is not None else ""
    if not isinstance(incoming_text, str):
        incoming_text = ""
    reply = sanitize_reply(
        reply, kb_context=kb_context, rag_empty=rag_empty, hide_citation=hide_citation,
        incoming_text=incoming_text,
        sender_name=getattr(agent, "_last_sender_name", "") if agent is not None else "",
    )
    # 精确事实接地校验：回复里的电话/邮箱/审批名/URL/IP/文档引用必须能在本轮
    # 可信来源（知识库原文 + 对方档案 + 用户本轮消息）里逐字找到，否则剥离。
    # 这是防编造的代码层硬兜底——软 prompt 在弱模型 + 降级注入块压力下会被无视
    # （2026-12-20 VPN 事故：编造服务台电话 / 邮箱 / 不存在的审批名）。
    trusted_text = "\n".join(p for p in (kb_context, incoming_text) if p)
    if trusted_text:
        from src.llm.fact_grounding import strip_ungrounded_facts
        reply, _dropped = strip_ungrounded_facts(reply, trusted_text)
    adv = None
    if agent is not None and hasattr(agent, "config"):
        adv = getattr(agent.config, 'advanced', None)
    cfg_cap = getattr(getattr(agent.config, 'llm', None), 'brevity_hard_cap', 0) if (agent is not None and hasattr(agent, "config")) else 0
    max_chars = cfg_cap if (cfg_cap and cfg_cap > 0) else (adv.hard_truncation_chars if adv else 150)

    if not reply or len(reply) <= max_chars:
        return reply

    # 看起来是结构化 markdown 卡片（含标题/加粗/多行/表格/有序列表）时放宽上限。
    # 主人有时用「多行无标题列表」（每行一条，无 #/ **）表达详细信息，也应放宽，
    # 避免被硬截断损害还原度。
    looks_structured = (
        _RE_MD_HEADING.search(reply) is not None
        or "**" in reply
        or reply.count("\n") >= 3
        or ("|" in reply and reply.count("\n") >= 1)
        or _RE_BULLET_LIST.search(reply) is not None
        or _RE_ORDERED_LIST.search(reply) is not None
    )
    cap = 1300 if looks_structured else max_chars
    if len(reply) <= cap:
        return reply

    # 尝试在句号/感叹号/问号处截断，保持句子完整
    for delim in ("。", "！", "？", "\n"):
        # 从 cap 位置往前找最近的句末标点
        search_start = min(cap, len(reply))
        cut_pos = reply.rfind(delim, 0, search_start + 1)
        if cut_pos > cap // 2:  # 至少保留一半长度
            truncated = reply[:cut_pos + 1]
            logger.warning("回复已截断: %d -> %d 字符", len(reply), len(truncated))
            return truncated

    # 找不到好截断点，强制截断
    truncated = reply[:cap]
    logger.warning("回复已强制截断: %d -> %d 字符", len(reply), len(truncated))
    return truncated
