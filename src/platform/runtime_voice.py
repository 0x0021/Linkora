"""运行时：语音回复触发与降级（钉钉本地 TTS → dws 音频文件消息）。

在 ``ReplyDispatchMixin._dispatch_reply_send`` 最前面调用
``_maybe_send_voice_reply``：

- 不满足触发条件（非钉钉平台 / 模式关闭 / 文字消息且模式为 voice_on_voice /
  dry-run）→ 返回 None，走原有文字发送；
- 语音发送成功且模式非 both → 返回结果 dict，跳过文字发送；
- 模式为 both → 语音发出后返回 None，继续发文字；
- 语音链路任意一步失败（环境缺失 / 合成 / 转码 / 发送）→ 记带上下文的
  WARNING，返回 None 自动降级为文字回复，绝不中断对话，也不把内部错误发给对方。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from .engine_mixins_base import EngineMixinBase
from .base import _active_platform_ctx, logger

from src.config import resolve_poller_config
from src.models import Message
from src.tts.service import VoiceReplyError, send_voice_reply, should_use_voice


class VoiceReplyMixin(EngineMixinBase):
    """语音回复的触发判定、发送与降级。"""

    def _current_adapter_type(self) -> str:
        """当前平台上下文对应的适配器类型（dingtalk / feishu / wecom）。"""
        try:
            ctx = self._active_ctx
        except (AttributeError, KeyError, TypeError):
            ctx = None
        return str(getattr(ctx, "adapter_type", "") or "")

    def _maybe_send_voice_reply(self, message: Message, filtered: str,
                                reply_uuid: str) -> dict | None:
        """按配置把回复以语音发出；返回 dict 表示「语音已发完，无需再发文字」。"""
        try:
            cfg = resolve_poller_config(self.config)
        except (AttributeError, KeyError, TypeError) as e:
            logger.debug("[TTS] 读取语音回复配置失败，按文字回复处理: %s", e)
            return None

        adapter_type = self._current_adapter_type()
        if not should_use_voice(message, cfg, adapter_type):
            return None

        # dry-run 下绝不触发真实语音合成/发送（与 dws 的 dry-run 语义一致）
        if getattr(self.dws, "dry_run", False):
            logger.info("[TTS] dry-run 模式跳过语音发送，走文字 dry-run 路径")
            return None

        msg_id = getattr(message, "msg_id", "") or ""
        chat_id = getattr(message, "chat_id", "") or ""
        try:
            result: dict[str, Any] = send_voice_reply(
                filtered,
                message=message,
                dws=self.dws,
                cfg=cfg,
                platform_id=_active_platform_ctx.get() or "dingtalk",
                reply_uuid=reply_uuid,
            )
        except VoiceReplyError as e:
            logger.warning(
                "[TTS] 语音回复失败，自动降级为文字回复: step=%s msg=%s chat=%s err=%s",
                e.step, msg_id[:20], chat_id[:20], e,
            )
            return None
        except (RuntimeError, OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            logger.warning(
                "[TTS] 语音回复异常，自动降级为文字回复: msg=%s chat=%s err=%s",
                msg_id[:20], chat_id[:20], e, exc_info=True,
            )
            return None

        # 多段语音会产生多条平台消息：逐条标记已处理，避免下一轮轮询把自发的语音拉回当新消息
        voice_info = result.get("voice") or {}
        for qk in voice_info.get("task_ids") or []:
            if not qk:
                continue
            try:
                self.poller._mark_msg_processed(str(qk), chat_id)
            except (sqlite3.Error, RuntimeError, OSError) as e:
                logger.warning("[TTS] 标记语音消息已处理失败（不影响发送）: %s", e)

        if str(getattr(cfg, "voice_reply_mode", "") or "").strip().lower() == "both":
            logger.info("[TTS] 语音已发送，按 both 模式继续发送文字回复")
            return None
        logger.info(
            "[TTS] 语音回复已发送: msg=%s chat=%s 段数=%s 总时长=%sms",
            msg_id[:20], chat_id[:20],
            voice_info.get("segments"), voice_info.get("duration_ms"),
        )
        return result
