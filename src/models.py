from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional


@dataclass
class Message:
    msg_id: str
    chat_id: str
    chat_type: str
    chat_name: Optional[str]
    sender_id: str
    sender_name: str
    content: str
    msg_type: str
    timestamp: datetime
    raw: dict = field(default_factory=dict)
    role: str = ""  # user / assistant / system
    image_path: str = ""  # 持久化图片路径（相对 data/tmp_images）
    is_bot: bool = False  # True=机器人/AI发送, False=真人
    is_withdrawn: bool = False  # True=消息已被撤回
    is_archived: bool = False  # True=已归档（旧消息压缩）
    thread_id: str = ""  # 话题(Thread)归属：openConvThreadId；非空表示消息位于某话题下
    voice_asr_failed: bool = False  # True=语音转写已启用但下载/解码/识别失败，入站应静默跳过
