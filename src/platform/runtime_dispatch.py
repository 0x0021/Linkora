from __future__ import annotations
from .base import SEND_RETRY_BACKOFF_SECONDS
import uuid
from datetime import datetime
from src.models import Message
from .engine_mixins_base import EngineMixinBase

import functools
import logging
import sqlite3
import time

from src.poller_utils import is_read_receipt_content
from src.im_adapter.errors import IMAdapterError, IMAdapterNonRetryableError
from src.dws_adapter.aicard import should_use_aicard
from src.self_identity import (
    collect_self_ids,
    collect_self_names,
    is_self_message as _check_self_message,
)

logger = logging.getLogger("src.platform.runtime")

# 发送通道的可降级异常集合：DB 层失败 + IM 适配器层失败（CLI 退出码非 0 / 业务错误）。
#
# ⚠️ IMAdapterError **不是** RuntimeError 的子类（继承链：
# IMAdapterError → LinkoraError → Exception），故只写 ``except RuntimeError``
# 捕获不到 dws CLI 的任何失败——异常会直接冒泡击穿发送流程，
# 让「降级为分片发送、保证回复永不丢失」的兜底形同虚设。
# 这里显式列出 IMAdapterError，使降级路径真正生效。
_SEND_DEGRADABLE_ERRORS = (sqlite3.Error, RuntimeError, IMAdapterError)

# F15：分片之间的发送间隔（秒）。DWS CLI 是同步调用，理论上顺序有保证，
# 但服务端入库时间戳粒度可能相同导致客户端乱序展示，留一个极小的间隔更稳。
SHARD_SEND_INTERVAL_SECONDS = 0.2

# F14：回复发送退避相关回落默认（config 缺字段时）。一般不应走到这里。
REPLY_SEND_MIN_INTERVAL_DEFAULT = 0.2
REPLY_SEND_RATE_LIMIT_BACKOFF_DEFAULT = 60.0
# 限频信号文本嗅探（钉钉把 429/"rate limit exceeded" 归类为不可重试错误，
# 而非 IMAdapterRateLimitError，故需文本兜底才能识别流控）。
_RATE_LIMIT_HINTS = ("rate limit", "ratelimit", "429", "rate_limit",
                     "频控", "too many requests", "throttl", "quota exceeded")



class ReplyDispatchMixin(EngineMixinBase):
    """运行时：dispatch 相关方法（从 runtime.py 抽离，零行为变更）。"""
    def _aicard_auto_enabled(self) -> bool:
        """配置开关：结构化长回复自动升级为 AI 卡片（默认开）。"""
        poller_cfg = getattr(getattr(self, "config", None), "poller", None)
        return bool(getattr(poller_cfg, "aicard_auto_enabled", True))

    def _try_send_aicard(self, *, reply_title: str, filtered: str,
                         conversation_id: str = "", open_dingtalk_id: str = "",
                         reference_open_message_id: str = "") -> object | None:
        """内容适合时改发 AI 卡片；返回发送结果，或 None 表示继续走原文本通道。

        仅钉钉适配器（``supports_aicard is True``）。创建被明确拒绝时回退文本；
        结果未知（超时等）按已发送记账、不重发，避免重复消息。
        """
        if not self._aicard_auto_enabled():
            return None
        if getattr(self.dws, "supports_aicard", False) is not True:
            return None
        if not (conversation_id or open_dingtalk_id):
            return None
        if not should_use_aicard(filtered):
            return None
        if len(filtered) > self._reply_shard_limit():
            return None  # 超长走分片文本通道（卡片正文同样有长度上限）
        try:
            result = self.dws.chat_message_send_aicard(
                conversation_id=conversation_id or None,
                open_dingtalk_id=None if conversation_id else open_dingtalk_id,
                title=reply_title, text=filtered,
                reference_open_message_id=reference_open_message_id or None,
            )
            logger.info("[发送] 结构化长回复改用 AI 卡片: %s",
                        conversation_id or open_dingtalk_id)
            return result if isinstance(result, dict) else {"result": {"aicard": True}}
        except (IMAdapterNonRetryableError, ValueError) as e:
            logger.warning("[发送] AI 卡片明确创建失败，回退文本通道: %s", e)
            return None
        except IMAdapterError as e:
            logger.error("[发送] AI 卡片发送结果未知，不重发文本: %s", e)
            return {"result": {"deliveryUnknown": True}}

    def _dispatch_reply_send(self, message: Message, reply_title: str,
                             filtered: str, reply_uuid: str) -> tuple[bool, object]:
        """按会话类型分发实际 DWS 发送。返回 (是否已发出, DWS 返回值)。

        护栏拦截 / peer 信息缺失时内部完成「标记已处理」并返回 (False, None)；
        DWS 异常原样上抛，由 _send_reply 统一做退避处理。
        """
        # 语音回复优先：命中触发策略时先尝试 TTS → dws 音频文件消息；
        # 成功且非 both 模式直接返回（跳过文字发送），失败/不可用自动落回文字路径。
        voice_result = self._maybe_send_voice_reply(message, filtered, reply_uuid)
        if voice_result is not None:
            logger.info("[发送] 语音回复 DWS 返回: %s", voice_result)
            return True, voice_result
        if message.chat_type == "group":
            logger.info("[发送] 群聊回复: group=%s, text=%s", message.chat_id, filtered[:50])
            _thread_id = getattr(message, "thread_id", "") or ""
            # AI 卡片：结构化长回复优先以 A2UI 卡片发出（顺带引用被回复的原消息）。
            # 话题内回复不卡片化——卡片没有回到 thread 的通道，会掉回主群流。
            if not _thread_id:
                card_result = self._try_send_aicard(
                    reply_title=reply_title, filtered=filtered,
                    conversation_id=message.chat_id,
                    reference_open_message_id=message.msg_id or "",
                )
                if card_result is not None:
                    logger.info("[发送] 群聊卡片 DWS 返回: %s", card_result)
                    return True, card_result
            # === 话题(Thread)内回复 ===
            # 入站消息带 openConvThreadId 说明它位于某个话题下（dws 消息对象字段，
            # 见 poller_core_parse._raw_to_message）。此时回复必须回到**同一话题**，
            # 否则会被甩到主群流、话题上下文被打断。dws v1.0.63 起支持
            # ``chat thread reply``；早于该版本 dws 无此命令，故按能力位判断。
            if _thread_id and getattr(self.dws, "supports_native_quote_reply", False):
                try:
                    logger.info("[发送] 尝试话题回复: thread_id=%s", _thread_id[:24])
                    native_result = self.dws.chat_message_reply(
                        text=filtered, title=reply_title, uuid=reply_uuid,
                        thread_id=_thread_id, conversation_id=message.chat_id,
                        fallback_to_send=False,
                    )
                    logger.info("[发送] 话题回复 DWS 返回: %s", native_result)
                    return True, native_result
                except _SEND_DEGRADABLE_ERRORS as e:
                    logger.warning("[发送] 话题回复失败，降级为分片发送: %s", e)
                    # 落到下方 _send_possibly_sharded 分片发送

            # === 原生引用回复（群聊 UX 优化）===
            # 与单聊对称：用 dws 原生 chat message reply 在群内展示「引用气泡」，
            # 让群里的人直观看到 AI 在回复哪条消息。仅当被回复消息的 id + 发送者 +
            # 会话 id 齐全且非富媒体时启用；原生失败（参数缺失/接口异常）时
            # fallback_to_send=False 抛异常，落到下方 _send_possibly_sharded 分片发送，
            # 避免重复发送、保证回复永不丢失。
            #
            # ⚠️ ref_msg_id / ref_sender / conversation_id / fallback_to_send 是
            # **钉钉专属** kwargs：飞书用 --message-id 自行定位、企微无引用概念，
            # 二者签名不接受这些参数。故必须按能力位 ``supports_native_quote_reply``
            # 判定后再调用，否则 Feishu/WeCom 群聊会抛 TypeError（且 TypeError 不在
            # 下方 except 的 (sqlite3.Error, RuntimeError) 捕获范围内，会直接冒泡
            # 击穿发送流程，导致群聊回复整体失效）。
            _ref_msg_id = message.msg_id or ""
            _ref_sender = message.sender_id or ""
            _conv_id = message.chat_id or ""
            if (_ref_msg_id and _ref_sender and _conv_id
                    and getattr(self.dws, "supports_native_quote_reply", False)):
                try:
                    logger.info("[发送] 尝试原生引用回复（群聊）: chat_id=%s ref=%s",
                                _conv_id, _ref_msg_id[:20])
                    native_result = self.dws.chat_message_reply(
                        text=filtered, title=reply_title, uuid=reply_uuid,
                        ref_msg_id=_ref_msg_id, ref_sender=_ref_sender,
                        conversation_id=_conv_id, fallback_to_send=False,
                    )
                    logger.info("[发送] 原生引用回复 DWS 返回: %s", native_result)
                    return True, native_result
                except _SEND_DEGRADABLE_ERRORS as e:
                    # DB 层失败 / DWS CLI 运行失败 → 降级为分片发送。
                    # DWS 话题圈守卫（topic_quote_guard_unavailable / convThreadEnabled）
                    # 会拦截非话题圈群聊的引用回复，属预期内降级，不刷 warning 噪声。
                    _msg = str(e)
                    if "topic_quote_guard" in _msg or "convThreadEnabled" in _msg:
                        logger.debug(
                            "[发送] 群聊原生引用回复被话题圈守卫拦截（预期内降级）: %s",
                            _msg[:80],
                        )
                    else:
                        logger.warning("[发送] 原生引用回复（群聊）失败，降级为分片发送: %s", e)
                    # 落到下方 _send_possibly_sharded 分支
            result = self._send_possibly_sharded(
                chat_id=message.chat_id,
                reply_title=reply_title,
                filtered=filtered,
                reply_uuid=reply_uuid,
                group=message.chat_id,
            )
            logger.info("[发送] DWS 返回: %s", result)
            return True, result
        return self._send_single_chat_reply(message, reply_title, filtered, reply_uuid)
    def _send_single_chat_reply(self, message: Message, reply_title: str,
                                filtered: str, reply_uuid: str) -> tuple[bool, object]:
        """单聊发送：解析 peer、防自发护栏、脏数据纠错、按优先级选择发送通道。"""
        # 自身身份统一口径（openDingTalkId + userId、正式姓名 + 昵称）。
        # 2026-11-06 事故里 current_open_dingtalk_id 为空，self_ids 只含 userId，
        # 护栏对「按 openDingTalkId 发给自己」形同虚设。
        self_ids = collect_self_ids(
            getattr(self, "current_open_dingtalk_id", ""),
            getattr(self, "current_user_id", ""),
            getattr(self, "current_user_user_id", ""),
        )
        self_names = collect_self_names(
            getattr(self, "current_user_name", ""),
            getattr(self, "self_sender_names", ()),
        )

        # 【P0硬闸门】入站消息本身就是自己发的：绝不生成外发动作。
        # poller 与 _should_skip_inbound 是前两道防线，这里是发送前最后一道。
        if _check_self_message(
            sender_id=message.sender_id, sender_name=message.sender_name,
            raw=message.raw, self_ids=self_ids, self_names=self_names,
        ):
            logger.warning(
                "[护栏 _send_reply] 入站消息来自自身，拒绝发送并标记已处理"
                "（sender_id=%s, sender_name=%s, chat_id=%s）",
                message.sender_id, message.sender_name, message.chat_id,
            )
            self._mark_inbound_processed(message)
            return False, None

        # 单聊：需要用 userId 或 openDingTalkId，从数据库缓存取
        conv = self.store._conversation_repo.get_conversation(message.chat_id)
        peer_user_id = (conv or {}).get("peer_user_id", "") or ""
        peer_oid = (conv or {}).get("peer_open_dingtalk_id", "") or ""

        # 【P1护栏】防「自发自」：peer 命中机器人自己的 ID 时拒绝发送。
        # chat.py 的 SendMessageTool 已有此护栏，但 _send_reply 是另一条
        # 独立发送路径（非 agent tool 调用），且 DB 中的 peer_open_dingtalk_id
        # 可能在外部好友注册前被 contact_user_search 误写，缺乏纠错机会。
        # 此护栏作为最后防线：即使 DB 被污染，也绝不发给自己形成回声死循环。
        if self_ids and ((peer_oid and peer_oid in self_ids)
                         or (peer_user_id and peer_user_id in self_ids)):
            logger.warning(
                "[护栏 _send_reply] 拒绝发往自身：peer_oid=%s / peer_user_id=%s 命中机器人自己 ID"
                "（conversations.peer_open_dingtalk_id 可能被污染，chat_id=%s，"
                "sender_id=%s）。跳过本次回复并标记消息为已处理。",
                peer_oid, peer_user_id, message.chat_id, message.sender_id,
            )
            self._mark_inbound_processed(message)
            return False, None

        # 如果缓存中没有 peer 信息，动态查询
        if not peer_oid and not peer_user_id and hasattr(self.poller, '_resolve_single_chat_peer'):
            resolved = self.poller._resolve_single_chat_peer(message.chat_id, message.chat_name or "")
            if resolved:
                peer_user_id = resolved.get("user_id", "")
                peer_oid = resolved.get("open_dingtalk_id", "")
                if peer_oid or peer_user_id:
                    logger.info("[发送] 动态查询到 peer: user_id=%s, oid=%s", peer_user_id, peer_oid)

        # 【P2纠错】单聊时 sender_id 就是消息发送者，回复理应发给ta。
        # 若 peer_oid（来自DB缓存）与 sender_id 不一致，说明 DB 的
        # peer_open_dingtalk_id 被污染（如 contact_user_search 误匹配到
        # 机器人自己）。此时以 sender_id 为准覆盖 peer_oid，并修复 DB。
        # ⚠️ 旧实现要求 sender_id.startswith("ou_")，那是飞书 open_id 的格式；
        # 钉钉 openDingTalkId 是 DDn1...，此纠错在钉钉上从未生效过。改为只要求
        # 「非空且不是自身 ID」，跨平台通用。
        sender_id = message.sender_id or ""
        if (peer_oid and sender_id
                and sender_id != peer_oid
                and sender_id not in self_ids):
            logger.warning(
                "[纠错 _send_reply] peer_oid=%s 与 sender_id=%s 不一致，"
                "以 sender_id 为准覆盖（DB中chat_id=%s的peer_open_dingtalk_id可能被污染）",
                peer_oid, sender_id, message.chat_id,
            )
            peer_oid = sender_id
            # 同步修复 DB，防止后续继续读到脏数据
            try:
                self.store._conversation_repo.upsert_conversation(
                    message.chat_id,
                    message.chat_name or "",
                    "single",
                    peer_open_dingtalk_id=sender_id,
                )
            except sqlite3.Error as e:
                # 仅 DB 层失败才兜底；非 DB 错误（如存储配置变化）仍向上抛
                logger.warning("[纠错] DB 修复失败（不影响发送）: %s", e)

        logger.info("[发送] 单聊回复: chat_id=%s, chat_name=%s, peer_user_id=%s, peer_oid=%s, sender_id=%s",
                    message.chat_id, message.chat_name, peer_user_id, peer_oid, message.sender_id)

        # === 单聊不尝试原生「引用回复」===
        # DWS 的引用回复内部会校验 convThreadEnabled（话题圈），而单聊永远不是
        # 话题圈，故该调用必被 topic_quote_guard_unavailable 拦截后再降级——每条
        # 单聊回复都白试一次 DWS 调用并刷 warning（2026-08-31 现场：郭建辉单聊
        # 每条回复都走「尝试原生引用回复→守卫拦截→降级为分片发送」）。
        # 单聊本就只有一方，引用气泡无信息增量；直接走普通发送，回复永不丢失。
        logger.debug("[发送] 单聊跳过原生引用回复（DWS 话题圈守卫不支持单聊）")

        # 外部好友（跨租户）必须用 --chat-id oc_xxx 发送，而不能用
        # --user-id ou_xxx。后者触发飞书 230038 "cross tenant p2p chat operate forbid"。
        is_external = False
        if peer_oid:
            try:
                ef = self.store._external_friend_repo.get_external_friend_by_id(peer_oid)
                is_external = bool(ef)
            except (sqlite3.Error, RuntimeError):
                logger.warning("[resilience] silent exception in _send_reply", exc_info=True)
        _send = functools.partial(
            self._send_possibly_sharded,
            chat_id=message.chat_id,
            reply_title=reply_title,
            filtered=filtered,
            reply_uuid=reply_uuid,
            aicard_open_dingtalk_id=peer_oid,
        )

        # === 结构性护栏：单聊优先按入站会话 ID 直通 ===
        # 按人发送（--open-dingtalk-id）是「发给某个人」，一旦 peer_oid 被污染
        # 成自己的 ID，回复就会全部落进「我」窗口（2026-11-06 自言自语事故）。
        # 按入站 openConversationId 发送则物理上只可能回到原会话，不可能串会话。
        # 若 dws 版本不支持该路径（或会话 ID 形态不符），异常后自动降级到
        # 下方原有「按人发送」链路，保证回复永不丢失。
        _cid = message.chat_id or ""
        if (_cid.startswith(("cid", "oc_"))
                and getattr(self.dws, "supports_conversation_id_send", False)):
            try:
                result = _send(conversation_id=_cid)
                logger.info("[发送] 单聊按会话 ID 直通: chat_id=%s", _cid[:24])
                logger.info("[发送] DWS 返回: %s", result)
                return True, result
            except _SEND_DEGRADABLE_ERRORS as e:
                logger.warning("[发送] 按会话 ID 发送失败，降级为按人发送: %s", e)

        if is_external and message.chat_id.startswith("oc_"):
            logger.info("[发送] 外部好友（跨租户），使用 chat_id=%s 发送", message.chat_id)
            result = _send(group=message.chat_id)
            logger.info("[发送] DWS 返回: %s", result)
        elif peer_oid:
            logger.info("[发送] 使用 peer_oid=%s 发送", peer_oid)
            result = _send(open_dingtalk_id=peer_oid)
            logger.info("[发送] DWS 返回: %s", result)
        elif peer_user_id:
            logger.info("[发送] 使用 peer_user_id=%s 发送", peer_user_id)
            result = _send(user=peer_user_id)
            logger.info("[发送] DWS 返回: %s", result)
        else:
            # peer 信息为空，尝试用 sender_id 兜底（从收到消息里取对方 ID）
            sender_id = message.sender_id or ""
            if sender_id:
                logger.info("[发送] peer 信息为空，使用 sender_id=%s 兜底发送", sender_id)
                result = _send(open_dingtalk_id=sender_id)
                logger.info("[发送] DWS 返回: %s", result)
            else:
                logger.warning("无法发送回复：单聊 %s 的对方信息和 sender_id 均为空，跳过",
                               message.chat_name or message.chat_id)
                # peer 信息缺失属「永久跳过」：标记已处理防重轮询刷屏。
                self._mark_inbound_processed(message)
                return False, None
        return True, result
    def _extract_platform_msg_id(self, result, reply_uuid: str):
        """从各平台发送返回值中归一化提取真实平台消息 id。

        钉钉 DWS：``{"result": {"openTaskId": "..."}}``
        飞书 lark-cli：``{"data": {"message_id": "om_..."}}``（兼容扁平 ``{"message_id": ...}``）
        企微 CLI：``{"noop_uuid": "<调用方 uuid>"}``（CLI 不返回真实平台 id，退化为 reply_uuid）

        返回平台真 id；企微返回调用方 uuid（=reply_uuid）；都无法提取时返回 None，
        由调用方 fallback 到 reply_uuid。
        """
        if not result or not isinstance(result, dict):
            return None
        # 钉钉 DWS
        rt = result.get("result")
        if isinstance(rt, dict) and rt.get("openTaskId"):
            return rt["openTaskId"]
        # 飞书 lark-cli（标准 data.message_id，兼容扁平化）
        d = result.get("data")
        if isinstance(d, dict) and d.get("message_id"):
            return d["message_id"]
        if result.get("message_id"):
            return result["message_id"]
        # 企微 CLI 不返回真实 id，回传调用方 uuid
        if result.get("noop_uuid"):
            return result["noop_uuid"]
        return None

    def _record_reply_success(self, message: Message, filtered: str,
                              reply_uuid: str, result) -> None:
        """发送成功后的记账：去重标记、冷却时间、防重复 msg_id、持久化 AI 回复、合并消息补标。"""
        # 归一化提取平台真实 msg_id（钉钉 openTaskId / 飞书 data.message_id /
        # 企微 noop_uuid），用于持久化与去重。钉钉/飞书拿到平台真 id 后，下一轮
        # 轮询拉回自身消息的 msg_id 可直接命中 messages 表（role='assistant'），
        # 优先于脆弱的 content+time 兜底（±120s 窗口），从根上消除回声环。
        platform_msg_id = None
        if not self.dws.dry_run and result and isinstance(result, dict):
            platform_msg_id = self._extract_platform_msg_id(result, reply_uuid)
        if platform_msg_id:
            try:
                self.poller._mark_msg_processed(platform_msg_id, message.chat_id)
                logger.info("[去重] 已标记 AI 回复为已处理: %s", str(platform_msg_id)[:30])
            except (sqlite3.Error, RuntimeError) as me:
                logger.warning("[去重] 标记失败: %s", me)

        # 更新最后回复时间（用于回复冷却）
        try:
            self.store._conversation_repo.update_last_reply_time(message.chat_id, message.chat_type)
        except sqlite3.Error as e:
            # 仅 DB 层失败才兜底；非 DB 错误仍向上抛
            logger.warning("[冷却] 更新回复时间失败: %s", e)

        # 记录「最后回复过的用户消息 msg_id」（基于消息 ID 的防重复回复）
        # 同时立即标记用户消息的去重（与防重复原子化，避免 handler 后续异常导致漏标）
        try:
            msg_key = message.msg_id or (message.raw.get("alt_id") if isinstance(message.raw, dict) else "") or ""
            if msg_key:
                self.store._conversation_repo.update_last_replied_msg_id(message.chat_id, msg_key, message.chat_type)
                try:
                    self.poller._mark_msg_processed(msg_key, message.chat_id)
                    logger.info("[去重] 回复成功后已标记用户消息为已处理: %s", msg_key[:30])
                except (sqlite3.Error, RuntimeError) as de:
                    logger.warning("[去重] 标记用户消息失败: %s", de)
        except sqlite3.Error as e:
            # 仅 DB 层失败才兜底；非 DB 错误仍向上抛
            logger.warning("[防重复] 更新已回复消息 ID 失败: %s", e)

        # 【H4修复】移除 time.sleep(2) 阻塞验证。原逻辑在发送后 sleep 2s 再查消息列表验证，
        # 但 2s 阻塞整个回复线程代价过高（拖慢回复速度、占用线程池），且验证结果仅打日志
        # 不影响流程。改为依赖 DWS 返回值判断成功与否（result 含 openTaskId 即为发送成功）。
        # 如需确认真伪，可后续在轮询中自然拉到自己的回复来验证。

        # 持久化 AI 回复到数据库
        from src.models import Message as MessageModel
        ai_message = MessageModel(
            msg_id=platform_msg_id or reply_uuid,
            chat_id=message.chat_id,
            chat_type=message.chat_type,
            chat_name=message.chat_name,
            sender_id=self.current_open_dingtalk_id or self.current_user_id or "ai",
            sender_name=self.current_user_name or "AI助手",
            content=filtered,
            msg_type="text",
            timestamp=datetime.now(),
            raw={},
            is_bot=True,
            # 话题归属：AI 回复若落在某个 Thread 下，持久化时一并带上，
            # 保证历史回放/上下文重建时能还原「这条回复属于哪个话题」。
            thread_id=getattr(message, "thread_id", "") or "",
        )
        self.store._message_repo.save_message(ai_message, role="assistant")

        # 【关键修复】立即标记 AI 回复为已处理，避免下一轮轮询拉取自己的消息
        try:
            self.poller._mark_msg_processed(platform_msg_id or reply_uuid, message.chat_id)
            logger.info("[去重] 已标记 AI 回复为已处理: %s", (platform_msg_id or reply_uuid)[:20])
        except sqlite3.Error as e:
            # 仅 DB 层失败才兜底；非 DB 错误仍向上抛
            logger.warning("[去重] 标记 AI 回复为已处理失败: %s", e)

        # 【合并消息修复】如果是合并消息，仅 message.msg_id（最后一条）会被
        # 常规流程标记。这里补标 original_ids 中所有原始 msg_id，防止下一轮
        # 轮询再次拉取合并批次中较早的消息导致重复回复。
        original_ids = None
        if isinstance(message.raw, dict):
            # 兼容两套合并路径的 key：poller._combine_message_group 用 original_ids，
            # poller_utils.merge_consecutive_messages 用 merged_original_ids。
            original_ids = message.raw.get("original_ids") or message.raw.get("merged_original_ids")
        if original_ids:
            for oid in original_ids:
                if oid:
                    try:
                        self.poller._mark_msg_processed(oid, message.chat_id)
                    except (sqlite3.Error, RuntimeError) as e:
                        logger.warning("[去重] 标记合并消息原始ID失败: %s", e)
            logger.info("[去重] 合并消息已批量标记 %d 条原始消息为已处理", len(original_ids))
    def _send_reply(self, message: Message, reply_text: str) -> bool:
        # 硬闸门：入站为「已读」回执消息时绝不回复。结构层（_detect_msg_type +
        # skip_msg_types 已优先拦截并丢弃），此处作为发送前最后兜底，防止任何绕过
        # 分类层的消息（如合并批次、工具自回复旁路）触达对方。标记已处理避免重轮询刷屏。
        _mt = getattr(message, "msg_type", None)
        _content = getattr(message, "content", None)
        if _mt == "read_receipt" or is_read_receipt_content(_content):
            logger.info("[已读闸门] 入站为已读回执消息，跳过发送（来自 %s）", message.sender_name)
            self._mark_inbound_processed(message)
            return False

        # 瞬时发送失败退避：DWS 异常后短时间内不再对同一条消息硬刷重发，
        # 避免每轮轮询(5s)反复调用 DWS 失败刷日志。
        msg_key = message.msg_id or (message.raw.get("alt_id") if isinstance(message.raw, dict) else "") or ""
        if msg_key and msg_key in self._send_backoff_until and time.time() < self._send_backoff_until[msg_key]:
            return False

        # F14：平台级限频护栏。若刚命中限频（_reply_rate_limited_until 未过期），
        # 暂停本轮剩余回复，避免继续高频触达加剧限流。下轮越过窗口后自动恢复。
        if self._reply_rate_limited():
            return False

        # === 回复冷却检查 ===
        # 防止短时间内对同一会话反复回复（比如对方连发多条消息时）
        if self._reply_cooldown_active(message):
            return False

        filtered = self._filter_sensitive_words(reply_text)
        if filtered is None:
            self._handle_sensitive_blocked_reply(message, reply_text)
            return False

        prepared = self._prepare_outgoing_text(filtered, message)
        if prepared is None:
            return False
        reply_title, filtered = prepared

        reply_uuid = str(uuid.uuid4())

        # === 已读反悔窗口（read_grace）===
        # 回复已生成好，但先等 read_grace_seconds 秒，给人工一个“读完后让 bot 闭嘴”
        # 的机会：等待期间若你把会话标记已读，紧随其后的发送前复核（fresh 拉取最新
        # 未读状态）会直接取消发送。这是“我已读的会话绝对不再往外发自动回复”的硬保证。
        # 仅在确实要发（未命中限频/冷却）时才等待，避免无谓拖延被限流/冷却的回复。
        _grace = getattr(getattr(self.config, "poller", None), "read_grace_seconds", 0) or 0
        if _grace > 0 and not self._reply_rate_limited() and not self._reply_cooldown_active(message):
            logger.info("[门控] 已读反悔窗口：延迟 %ss 后复核再发（来自 %s）",
                        _grace, message.sender_name)
            time.sleep(_grace)

        # === 发送前最后一刻门控复核 ===
        # 入站已判过一次（_handle_message_with_rid），但 LLM 生成耗时长，人工可能
        # 在此期间回复/在场。此处再判，杜绝穿插真人对话（核心门控修复）。
        # 不通过则标记已处理并放弃发送，避免该消息被反复轮询重试而刷屏。
        if not self._should_reply_now(message):
            logger.info("[门控] 发送前复核未通过，标记已处理并放弃发送（来自 %s）",
                        message.sender_name)
            self._mark_inbound_processed(message)
            return False

        # 标记已读改为「回复成功发出后延迟 N 秒」执行（_schedule_mark_read_after_reply），
        # 不再在发送前清掉会话未读状态——见 2026-11-06 追问漏回事故。
        # AI 标记（--ai-tag）由 DwsAdapter.ai_tag_default 统一控制（来自 config.poller.ai_tag_enabled）
        try:
            sent, result = self._dispatch_reply_send(message, reply_title, filtered, reply_uuid)
            if not sent:
                return False
            # 【关键修复】非 dry_run 模式下校验 DWS 返回值。若返回 None 或非 dict，
            # 说明发送静默失败，不应标记已处理（否则用户消息被永久丢弃）。
            if not self.dws.dry_run and not (result and isinstance(result, dict)):
                logger.error("[发送] DWS 返回异常结果: %s，不标记已处理，下轮重试", result)
                if msg_key:
                    self._send_backoff_until[msg_key] = time.time() + SEND_RETRY_BACKOFF_SECONDS
                return False

            logger.info("回复已发送至 %s (%s)", message.chat_name or message.chat_id,
                        "dry-run" if self.dws.dry_run else "real")

            self._record_reply_success(message, filtered, reply_uuid, result)
            # 仅在回复确实发出后才调度延迟标记；发送失败 / 被门控拦下时会话保持未读。
            # 调度异常不得把「已发送成功」误报成发送失败（否则下一轮会重复发送），
            # 故收窄异常类型就地兜住，不向上传播。
            try:
                self._schedule_mark_read_after_reply(message)
            except (RuntimeError, OSError, ValueError) as e:
                logger.warning("[已读延迟] 调度失败（回复已发出，不影响本次结果）: %s", e)
            return True
        except Exception as e:
            if self._is_rate_limit_exception(e):
                # F14：命中平台限频（含钉钉把 429 归类为不可重试的情况）。置较长退避
                # + 全局限频护栏（暂停本轮剩余回复），避免在已被限流时继续高频触达、
                # 加剧限流与失败刷屏。消息不标记已处理，下轮越过退避窗口后自动重试。
                self._handle_reply_rate_limited(msg_key, e)
                return False
            logger.error("回复发送失败: %s", e)
            # 瞬时发送失败（DWS/网络异常）：不标记入站消息（允许下一轮重试），
            # 但置退避窗口避免每轮轮询(5s)硬刷重发刷日志。
            if msg_key:
                self._send_backoff_until[msg_key] = time.time() + SEND_RETRY_BACKOFF_SECONDS
            return False
