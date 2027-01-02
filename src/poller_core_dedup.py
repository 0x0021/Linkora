from __future__ import annotations

import logging
import sqlite3
import re
import time

from src.models import Message
from src.memory.platform_context import get_current_platform
from src.poller_mixins_base import PollerMixinBase
from src.im_adapter.errors import IMAdapterError
from src.im_adapter.markdown_fix import convert_card_markup
from src.self_identity import is_self_message as _check_self_message, normalize_name

logger = logging.getLogger(__name__)


def _norm_ws(text: str) -> str:
    """归一化用于内容比较：卡片标记转 markdown、去前导标题符 + 空白归一化。

    兼容真实格式差异，避免内容前缀失配误判 AI 回复：
    1. AI 回复「发出时(\n) ↔ 钉钉 list-all 抓回时(空格)」；
    2. extract_card_title 存库时「去 ## 头部 ↔ echo 保留 ## 头部」；
    3. 存库内容是发出前的 ``<card title="X">…</card>`` 原始标记，钉钉回声则是
       markdown_fix 转换后的 ``**X**`` 标题段 + 正文（2027-01-02：天气卡片回复回声
       因此被误判 is_bot=0 → 伪真人消息 → 触发真人在场闸门误抑制后续提问）。
    用于 _check_if_bot_message / _is_duplicate_self_message。
    """
    if not text:
        return ""
    t = convert_card_markup(text)
    t = re.sub(r'^#+\s*', '', t)  # 去前导 ## ### 标题符（与历史行为一致）
    return re.sub(r"\s+", " ", t).strip()


class DedupMixin(PollerMixinBase):
    """MessagePoller 子系统萃取（mixin，经多继承组合回主类）。"""

    def _is_msg_processed(self, msg_id: str) -> bool:
        """检查消息是否已在之前的轮次中处理过（跨轮次去重）。

        同时查内存和数据库，确保重启后也不重复处理。
        内存优先（快速路径），数据库兜底（重启恢复 + LRU 淘汰恢复）。
        """
        # 优先查内存（快速路径）
        with self._poll_shared_lock:
            if msg_id in self._processed_msg_ids:
                self._processed_msg_ids.move_to_end(msg_id)
                return True
        # 再查数据库（防止内存中已淘汰但DB中有的记录，或刚重启）
        try:
            if self.store._message_repo.is_message_processed(msg_id):
                # 同步到内存并标记为最近使用（LRU）
                with self._poll_shared_lock:
                    self._processed_msg_ids[msg_id] = True
                    self._processed_msg_ids.move_to_end(msg_id)
                return True
        except sqlite3.Error as e:
            logger.debug("[轮询器] 消息去重查询失败: %s", e)
        return False

    def _mark_msg_processed(self, msg_id: str, chat_id: str, msg=None) -> None:
        """标记消息为已处理（用于跨轮次去重）。

        同时写入内存和数据库。如果传入 msg 且是合并消息，也标记所有原始 msg_id。
        """
        # 内存集合的读写在并发轮询（worker 线程 + stream 线程）下需串行化；
        # DB 写放锁外以减少临界区。
        orig_ids: list[str] = []
        with self._poll_shared_lock:
            self._processed_msg_ids[msg_id] = True
            if msg is not None:
                raw = getattr(msg, "raw", None)
                if isinstance(raw, dict):
                    _ids = raw.get("merged_original_ids") or raw.get("original_ids") or []
                    if isinstance(_ids, str):
                        _ids = [_ids]
                    orig_ids = [i for i in _ids if i and i != msg_id]
                    for orig_id in orig_ids:
                        self._processed_msg_ids[orig_id] = True
            # 移到末尾（LRU：最旧的在前面）
            self._processed_msg_ids.move_to_end(msg_id)
            # 超过容量限制时淘汰最旧的
            while len(self._processed_msg_ids) > self.config.max_processed_msg_ids:
                self._processed_msg_ids.popitem(last=False)
        try:
            self.store._message_repo.mark_message_processed(msg_id, chat_id)
        except sqlite3.Error as e:
            logger.warning("[轮询器] 标记消息已处理失败: %s", e)
        # 标记合并消息的所有原始 ID（防止未标记的消息被重复处理）
        # 兼容两套合并路径的 key：poller._combine_message_group 用 original_ids，
        # poller_utils.merge_consecutive_messages 用 merged_original_ids。
        for orig_id in orig_ids:
            try:
                self.store._message_repo.mark_message_processed(orig_id, chat_id)
            except sqlite3.Error:
                logger.warning("mark_message_processed failed for orig_id=%s", orig_id, exc_info=True)

    def _is_self_message(self, message: Message) -> bool:
        """判断是否是自己发的消息（用于过滤，避免自己回自己）。

        判定口径统一收敛到 ``src/self_identity.py``：ID 集合同时覆盖
        openDingTalkId / userId，姓名集合同时覆盖正式姓名 / 昵称。
        2026-11-06 事故的漏判点：消息 sender 是昵称、senderId 是 openDingTalkId，
        而旧逻辑只比 userId、姓名兜底又要求 sender_id 为空 → 本人消息被当成对方。
        """
        sid = str(message.sender_id or "").strip()
        name = normalize_name(message.sender_name)
        raw = message.raw if isinstance(message.raw, dict) else {}
        self_ids = getattr(self, "_self_ids", None) or {
            x for x in (self.current_user_id, self.current_user_user_id) if x
        }
        self_names = getattr(self, "_self_names", None) or {normalize_name(self.current_user_name)}

        if _check_self_message(sender_id=sid, sender_name=name, raw=raw,
                               self_ids=self_ids, self_names=self_names):
            return True

        # 强证据兜底：姓名命中（含昵称）但 sender_id 还不在已知自身 ID 集合时，
        # 若该消息实为刚发出的 AI 回复被 list-all 回灌，就把这个 ID 学成自身 ID。
        # 这样即使启动期 openDingTalkId 解析失败，一次回灌后自我检测即自愈，
        # 后续真人消息也不会再被误判为对方（防同名误杀：要求姓名命中 + DB 证据）。
        if (name and name in self_names and sid and sid not in self_ids
                and callable(getattr(self.store, "conv_conn", None))
                and self._check_if_bot_message(message)):
            self._self_ids = frozenset(set(self_ids) | {sid})
            logger.warning(
                "[自我检测] 从 AI 回复回灌中学习到自身 sender_id=%s（姓名=%s），"
                "后续同 ID 消息将按自我消息过滤",
                sid[:12], name,
            )
            return True

        raw_sender_id = next(
            (str(raw.get(k) or "") for k in
             ("senderOpenDingTalkId", "senderId", "openDingTalkId") if raw.get(k)),
            "",
        )
        # 所有判断都未命中时的诊断日志（帮助定位「明明是自己发的却漏判」的极端情况）
        logger.debug(
            "[自我检测] 未识别为自我消息 — sender_id=%s (self_ids=%s) | sender_name=%s (self_names=%s) | "
            "raw_sid=%s | msg_type=%s",
            sid[:30] if sid else "(空)",
            ",".join(sorted(x[:12] for x in self_ids)) or "(空)",
            name or "(空)",
            ",".join(sorted(self_names)) or "(空)",
            raw_sender_id[:30] if raw_sender_id else "(空)",
            message.msg_type,
        )
        return False

    def _is_self_sender(self, sender_id: str) -> bool:
        """判断 sender_id 是否是自己（openDingTalkId 或 userId）。"""
        if not sender_id:
            return False
        self_ids = getattr(self, "_self_ids", None) or {
            x for x in (self.current_user_id, self.current_user_user_id) if x
        }
        return str(sender_id).strip() in self_ids

    def _check_if_bot_message(self, msg: Message) -> bool:
        """判断自己发的消息是否是 AI 代发的。

        判断策略（按优先级）：
        1. 数据库中已有该消息且 role='assistant' → AI 代发
        2. 数据库中已有该消息且 is_bot=1 → AI 代发
        3. 兜底：通过内容匹配查找最近的 AI 回复
        """
        # 1. 通过 msg_id 检查数据库
        if msg.msg_id:
            try:
                cur = self.store.conv_conn(get_current_platform()).cursor()
                try:
                    cur.execute(
                        "SELECT role, is_bot FROM messages WHERE msg_id = ?",
                        (msg.msg_id,),
                    )
                    row = cur.fetchone()
                finally:
                    cur.close()
                if row:
                    return row["role"] == "assistant" or row["is_bot"] == 1
            except sqlite3.Error as e:
                logger.debug("[轮询器] bot 消息检查失败: %s", e)

        # 2. 通过内容+时间匹配查找（msg_id 不一致时的兜底）
        #    钉钉 list-all 抓回的消息会把发出时的 \n 转成空格，故用空白归一化比较，
        #    避免 LIKE 前缀因 \n↔空格 差异失配，导致 AI 回复被误判为 is_bot=0（伪真人消息）。
        if msg.content and msg.chat_id:
            try:
                cur = self.store.conv_conn(get_current_platform()).cursor()
                try:
                    ts_str = msg.timestamp.isoformat() if hasattr(msg.timestamp, 'isoformat') else str(msg.timestamp)
                    cur.execute(
                        "SELECT role, is_bot, content FROM messages "
                        "WHERE chat_id = ? AND role = 'assistant' "
                        "  AND ABS(julianday(timestamp) - julianday(?)) < 0.00139",
                        (msg.chat_id, ts_str),
                    )
                    msg_norm = _norm_ws(msg.content)
                    for row in cur.fetchall():
                        cand_norm = _norm_ws(row["content"])
                        # 双向前缀匹配（取前 60 归一化字符），兼容截断/格式差异
                        if cand_norm.startswith(msg_norm[:60]) or msg_norm.startswith(cand_norm[:60]):
                            return True
                finally:
                    cur.close()
            except sqlite3.Error as e:
                logger.debug("[轮询器] 内容匹配去重查询失败: %s", e)

        return False

    def _is_duplicate_self_message(self, msg: Message) -> bool:
        """判断自己发的消息是否已存在（防止 assistant 回复双写）。

        轮询器拉到同一回复的真实 DWS msg_id 时不应再存。
        匹配条件：同一 chat_id + role=assistant + 内容前缀匹配 + 时间接近（±120s）。
        修：只去前导 ## 标记（不去 **，中间成对 ** 是内容）。
        """
        if not msg.content or not msg.chat_id:
            return False
        try:
            cur = self.store.conv_conn(get_current_platform()).cursor()
            try:
                # 用时间窗口缩小匹配范围，避免误杀不同时间的相似回复
                ts_str = msg.timestamp.isoformat() if hasattr(msg.timestamp, 'isoformat') else str(msg.timestamp)
                cur.execute(
                    """SELECT content FROM messages
                       WHERE chat_id = ? AND role = 'assistant'
                         AND ABS(julianday(timestamp) - julianday(?)) < 0.00139""",
                    (msg.chat_id, ts_str),
                )
                # 0.00139 ≈ 120 秒 / 86400
                # 空白归一化比较，兼容 AI 回复发出(\n)与钉钉抓回(空格)的格式差异，
                # 否则 LIKE 失配会导致 AI 回复被重复入库（is_bot=1 + is_bot=0 两条）。
                msg_norm = _norm_ws(msg.content)
                for row in cur.fetchall():
                    cand_norm = _norm_ws(row["content"])
                    if cand_norm.startswith(msg_norm[:60]) or msg_norm.startswith(cand_norm[:60]):
                        return True
                return False
            finally:
                cur.close()
        except sqlite3.Error as e:
            logger.debug("[轮询器] 重复消息检查失败: %s", e)
            return False

    def _resolve_single_chat_peer(self, open_id: str, title: str) -> dict:
        """查找单聊对方的 userId / openDingTalkId。

        查找顺序：
        1. 数据库会话缓存（之前成功解析过）
        2. 外部好友映射表（手动添加的非组织成员）
        3. DWS chat_conversation_info（直接获取会话详情，含对方信息）
        4. DWS contact_user_search（组织内联系人，用 title 搜索）

        重要：所有 user_id 必须以 ``ou_`` 开头才合法。飞书 Bot/应用类型
        会话（cli_xxx）、会话级 chat_id（oc_xxx）等污染值会被过滤，
        避免后续 ``chat_message_list_direct`` 调用 ``lark-cli --user-id``
        时报 "invalid user ID format, should start with 'ou_'"。
        """
        def _is_valid_ou(value: str) -> bool:
            return bool(value) and str(value).startswith("ou_")

        def _mark_peer_resolve_failed(cid: str) -> None:
            """记一次对方信息解析失败，进入 TTL 负缓存（config.conv_info_negative_cache_ttl_seconds）。

            覆盖 chat_conversation_info / contact_user_search 的各类失败（外部好友、
            跨组织、瞬断、搜索无命中）：TTL 内不再重打这两个接口，避免每轮对不可
            解析会话空转。消息仍由 list-all 主通道投递、对方 ID 由消息 sender 兜底，
            不影响收发。权限类失败另有 _metadata_unavailable 做本次运行内跳过。
            """
            ttl = getattr(self.config, "conv_info_negative_cache_ttl_seconds", 0) or 0
            if ttl <= 0 or not cid:
                return
            with self._poll_shared_lock:
                self._peer_resolve_cooldown_until[cid] = time.time() + ttl

        def _clear_peer_resolve_cooldown(cid: str) -> None:
            """解析成功：清掉该会话可能残留的失败负缓存，恢复下一轮正常解析。"""
            with self._poll_shared_lock:
                self._peer_resolve_cooldown_until.pop(cid, None)

        # 1. 从数据库缓存取
        conv = self.store._conversation_repo.get_conversation(open_id)
        if conv:
            uid = conv.get("peer_user_id") or ""
            oid = conv.get("peer_open_dingtalk_id") or ""
            # 防御：DB 中可能残留 Bot/应用 ID（cli_xxx）或被误写的 chat_id（oc_xxx）
            # 两者均非合法 ou_ 格式，对 user_id 和 open_dingtalk_id 都要校验。
            if uid and not _is_valid_ou(uid):
                logger.debug(
                    "[轮询器] 过滤非法 peer_user_id=%s（仅 ou_ 格式合法），"
                    "降级为按 oid 解析", uid[:24],
                )
                uid = ""
            if oid and not _is_valid_ou(oid):
                logger.debug(
                    "[轮询器] 过滤非法 peer_open_dingtalk_id=%s（仅 ou_ 格式合法），"
                    "聊天对象可能是飞书 Bot", oid[:24],
                )
                oid = ""
            if uid or oid:
                # 纠错：external_friends 表是外部好友的权威来源。
                # DB 缓存可能在 external_friends 注册前被错误写入（如通过
                # contact_user_search 误匹配到机器人自己），导致 peer_open_dingtalk_id
                # 污染。这里交叉校验，若 external_friends 有不同值则覆盖纠正。
                if title:
                    ef = self.store._external_friend_repo.get_external_friend_by_name(title)
                    if ef:
                        ef_oid = ef.get("open_dingtalk_id", "")
                        if ef_oid and ef_oid != oid:
                            logger.debug(
                                "[轮询器] 纠错：外部好友 '%s' 的 peer_open_dingtalk_id "
                                "DB缓存=%s 外部好友=%s，以外部好友为准",
                                title, oid[:24], ef_oid[:24],
                            )
                            self.store._conversation_repo.upsert_conversation(
                                open_id, title, "single",
                                peer_open_dingtalk_id=ef_oid,
                            )
                            return {"user_id": uid, "open_dingtalk_id": ef_oid}
                return {"user_id": uid, "open_dingtalk_id": oid}

        # 2. 外部好友映射表（非组织内成员，如钉钉外部好友）
        if title:
            ef = self.store._external_friend_repo.get_external_friend_by_name(title)
            if ef:
                logger.debug("[轮询器] 通过映射找到外部好友 '%s'：%s",
                            title, ef.get("open_dingtalk_id"))
                self.store._conversation_repo.upsert_conversation(
                    open_id, title, "single",
                    peer_open_dingtalk_id=ef.get("open_dingtalk_id", ""),
                )
                return {
                    "user_id": "",
                    "open_dingtalk_id": ef.get("open_dingtalk_id", ""),
                }

        # 3. 用 chat_conversation_info 直接获取会话详情（最可靠的方式）
        #    注意：该接口需要组织级权限。外部好友 / 跨组织单聊会稳定返回权限错误，
        #    但这不代表"无法收发消息"——list-all 主通道仍能投递其消息，且对方
        #    openDingTalkId 可从消息的 sender 字段直接获取。因此该接口失败
        #    【绝不拉黑】，仅记入内存 _metadata_unavailable 避免每轮空转重试。
        #
        #    失败负缓存（TTL）：第 3/4 步（chat_conversation_info / contact_user_search）
        #    近期失败过 → TTL 内直接跳过两个元数据接口，把"每轮重打"降为"每 TTL 一次"。
        #    DB 缓存（第 1 步）与外部好友映射（第 2 步）是纯本地查询，不受影响。
        cooldown_ttl = getattr(self.config, "conv_info_negative_cache_ttl_seconds", 0) or 0
        if cooldown_ttl > 0:
            now_ts = time.time()
            with self._poll_shared_lock:
                until = self._peer_resolve_cooldown_until.get(open_id, 0.0)
            if until > now_ts:
                logger.debug(
                    "[轮询器] 跳过 %s 的对方信息解析（失败负缓存中，剩余 %.0fs，减少 DWS 调用）",
                    open_id[:30], until - now_ts,
                )
                return {"user_id": "", "open_dingtalk_id": ""}
        if open_id in self._metadata_unavailable:
            logger.debug("[轮询器] 跳过 chat_conversation_info（已知元数据不可用，外部好友/跨组织单聊常见）: %s", open_id[:30])
        else:
            try:
                conv_info = self.dws.chat_conversation_info(open_id)
                if conv_info:
                    # 单聊的会话详情里，title 通常是对方姓名
                    # 有些版本还会直接返回对方的 openDingTalkId 或 userId
                    remote_title = conv_info.get("title") or conv_info.get("name") or ""
                    remote_oid = conv_info.get("openDingTalkId") or conv_info.get("peerOpenDingTalkId") or ""
                    remote_uid = conv_info.get("userId") or conv_info.get("peerUserId") or ""

                    if remote_title and not title:
                        title = remote_title  # 补全 title，供后续搜索使用

                    # 过滤：userId/openDingTalkId 必须是 ou_ 前缀才合法。
                    # Bot/应用（cli_xxx）和会话级 chat_id（oc_xxx）都不是有效用户 ID。
                    if remote_uid and not _is_valid_ou(remote_uid):
                        logger.debug(
                            "[轮询器] 过滤非法 userId=%s（仅 ou_ 格式合法），"
                            "聊天对象可能是飞书 Bot，不存为 peer_user_id",
                            remote_uid[:24],
                        )
                        remote_uid = ""
                    if remote_oid and not _is_valid_ou(remote_oid):
                        logger.debug(
                            "[轮询器] 过滤非法 openDingTalkId=%s（仅 ou_ 格式合法），"
                            "聊天对象可能是飞书 Bot", remote_oid[:24],
                        )
                        remote_oid = ""

                    if remote_oid or remote_uid:
                        logger.debug("[轮询器] 通过会话详情解析到对方 %s：uid=%s, oid=%s",
                                    open_id, remote_uid, remote_oid)
                        self.store._conversation_repo.upsert_conversation(
                            open_id, title or remote_title,
                            "single",
                            peer_user_id=remote_uid,
                            peer_open_dingtalk_id=remote_oid,
                        )
                        _clear_peer_resolve_cooldown(open_id)
                        return {"user_id": remote_uid, "open_dingtalk_id": remote_oid}
            except (sqlite3.Error, RuntimeError, IMAdapterError) as e:
                if self._is_global_permission_error(e):
                    # 跨组织会话：当前 DWS profile 无该组织权限 → 抛出，
                    # 交由主循环统一持久化跳过（避免每轮重试反复触发权限验证/弹窗）
                    raise
                if self._is_permission_error(e):
                    # ⚠️ 关键修正：chat_conversation_info 权限失败 ≠ 无法收发消息。
                    # 外部好友 / 跨组织单聊调该接口必失败，但消息通道正常。
                    # 因此【不拉黑】，仅记入内存集合避免重复调用，改用消息 sender 兜底。
                    with self._poll_shared_lock:
                        self._metadata_unavailable.add(open_id)
                    logger.debug(
                        "[轮询器] chat_conversation_info 无权限（外部好友/跨组织单聊常见，"
                        "不影响收发），跳过元数据解析: %s | %s", open_id[:30], e
                    )
                    # 不 return，继续走第 4 步联系人搜索兜底
                # 权限/瞬断失败都进负缓存：TTL 内不再重打元数据接口（见 _mark_peer_resolve_failed）
                _mark_peer_resolve_failed(open_id)
            logger.debug("[轮询器] chat_conversation_info 未能解析 %s 的会话详情（尝试联系人搜索兜底）", open_id)

        # 4. 通过 DWS 联系人搜索查找（仅对组织内成员有效）
        if not title:
            logger.debug("[轮询器] 无法解析对方 %s：缺少标题（会话详情获取失败，且不是外部好友）", open_id)
            _mark_peer_resolve_failed(open_id)
            return {"user_id": "", "open_dingtalk_id": ""}
        try:
            results = self.dws.contact_user_search(title)
            if results:
                # ⚠️ 重名防护：组织内可能存在同名用户（如两个「张旭」）。
                # 若按姓名搜索返回多个候选，无法仅凭姓名确定唯一对象，
                # 此时【绝不】把 results[0] 写入 DB 缓存（否则会持久化错误的
                # peer_open_dingtalk_id，导致回复路由到错误的同名用户）。
                # 返回 best-effort 供本次回复尝试，但不 upsert 缓存；
                # 真正的唯一 peer 由消息 sender_id（discovery / 发送时 P2 纠错）解析。
                if len(results) > 1:
                    cand_ids = [
                        r.get("openDingTalkId") or r.get("userId") or "?"
                        for r in results
                    ]
                    # 候选可能很多（如组织内大量同名测试账号），只留前 3 个示例防日志刷屏
                    shown = ", ".join(cand_ids[:3])
                    if len(cand_ids) > 3:
                        shown += ", …(共 %d 个)" % len(cand_ids)
                    logger.warning(
                        "[轮询器] 联系人 '%s' 搜索命中 %d 个同名候选（%s），"
                        "跳过按姓名写库（改由消息 sender_id 唯一解析，避免回复错人）",
                        title, len(results), shown,
                    )
                    first = results[0]
                    uid = first.get("userId", "") if _is_valid_ou(first.get("userId", "")) else ""
                    oid = first.get("openDingTalkId", "")
                    return {"user_id": uid, "open_dingtalk_id": oid}  # 不缓存
                first = results[0]
                uid = first.get("userId", "") if _is_valid_ou(first.get("userId", "")) else ""
                oid = first.get("openDingTalkId", "")
                if uid or oid:
                    logger.debug("[轮询器] 通过联系人搜索解析到对方 '%s'：uid=%s, oid=%s", title, uid, oid)
                    self.store._conversation_repo.upsert_conversation(
                        open_id, title, "single",
                        peer_user_id=uid,
                        peer_open_dingtalk_id=oid,
                    )
                    _clear_peer_resolve_cooldown(open_id)
                    return {"user_id": uid, "open_dingtalk_id": oid}
        except (sqlite3.Error, RuntimeError, IMAdapterError) as e:
            logger.warning("搜索联系人 '%s' 失败：%s", title, e)
            _mark_peer_resolve_failed(open_id)

        logger.debug(
            "[轮询器] 无法解析对方 '%s'（会话 %s）："
            "未在联系人列表或外部好友映射中找到。"
            "如果是外部好友（非组织内成员），请通过 API 添加：POST /api/external-friends",
            title, open_id,
        )
        _mark_peer_resolve_failed(open_id)
        return {"user_id": "", "open_dingtalk_id": ""}
