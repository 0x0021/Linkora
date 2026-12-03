"""输出侧护栏：识别「接活承诺式」回复（2026-12-02 重复回执事故）。

事故现场：对方工作时间外留言「伦敦下架吧，审计长期占用了」，主链路 LLM 先回
「收到，明天我处理下架。」，随后未回复待办系统又发一条「你的消息收到，已记入
待办，看到后会查看或回复，感谢理解。」——对方收到两条意思一样的消息，且第一条
还是替主人接活 + 时间承诺（违反 system prompt 的承诺边界）。

修法不是删掉待办回执（那是「计入待办」的必要反馈），而是在待办将接管并回执时
抑制主链路的承诺式回复。本模块只做一件事：判断一段 AI 回复是否属于「只有态度、
没有实质内容」的接活承诺。求答案类回复（VPN 地址、方案说明等）必须返回 False，
照常发出——它们会被待办的「AI 已实质答复」复核识别，不会重复建单。

判定刻意保守：只认「确认/接活 + 时间承诺」的短回复，长答复与实质内容一律放行。
"""

from __future__ import annotations

from src.utils.media_text import strip_media_refs

# 确认开头（「收到，明天我处理」这类）
_ACK_STARTS = (
    "收到", "好的", "好嘞", "好的嘞", "ok", "okay", "明白", "知道了", "行了", "行吧", "行",
)
# 接活动词：替主人揽活或无实质内容的「我看看」
_TAKE_ON = (
    "我处理", "我来", "我弄", "我搞", "我办", "我跟进", "我安排", "我改", "我开",
    "我看看", "我看一下", "我查", "交给我", "我这边", "我这边处理", "我这边跟进",
)
# 时间承诺：把事情推到未来某个时点，正是待办回执要表达的意思
_WHEN = (
    "明天", "今天", "稍后", "回头", "待会", "等下", "一会儿", "一会", "下午", "晚上",
    "下周", "改天", "过后", "晚点", "下班后", "上班后", "明天上午", "明天下午",
)

# 超过这个长度基本是带实质信息的答复（地址/步骤/判断），不属于「只有态度」。
_MAX_COMMITMENT_CHARS = 80


def is_commitment_reply(text: str) -> bool:
    """回复是否为「接活承诺式」短话术（无实质内容，与待办回执语义重复）。

    Args:
        text: LLM 生成的回复正文（原始带媒体引用也可，先剥离）。

    Returns:
        True = 应抑制发送，交由待办回执反馈；False = 正常回复，照常发送。
    """
    cleaned = strip_media_refs(text or "").strip()
    if not cleaned or len(cleaned) > _MAX_COMMITMENT_CHARS:
        return False
    lowered = cleaned.lower()
    is_ack = any(lowered.startswith(prefix) for prefix in _ACK_STARTS)
    has_take_on = any(word in cleaned for word in _TAKE_ON)
    has_when = any(word in cleaned for word in _WHEN)
    # 「收到，明天我处理下架」= 确认 + 接活 + 时间；「好的，我看一下先」= 确认 + 接活；
    # 「回头我处理一下」= 接活 + 时间。三者都算承诺；求答案类（无确认无接活）不命中。
    return (is_ack and (has_take_on or has_when)) or (has_take_on and has_when)
