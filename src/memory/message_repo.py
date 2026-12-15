"""Repository for message repo operations — extracted from SQLiteStore.

Design: receives SQLiteStore instance as constructor parameter, uses
self.store.conn for per-thread connection access. Zero behavior change.
"""

from __future__ import annotations

import logging
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from src.models import Message
from src.memory.platform_context import get_current_platform
from src.memory.image_cleanup import purge_orphan_images
from src.paths import data_path

if TYPE_CHECKING:
    from src.memory.sqlite_store import SQLiteStore

logger = logging.getLogger(__name__)

# ---- 摘要取材的「元消息」噪声过滤（P0）------------------------------------
# 以下三类消息**不是真实对话内容**，而是本系统自己写回 messages 表的中间产物：
#   1) role='system'：系统落库的摘要/提示消息；
#   2) content 以「【对话摘要】」开头：历史版本把生成的摘要回写进会话正文；
#   3) content 以「📋 …对话摘要…」开头：主动触达 digest 汇总推送后，
#      推送副本被当作普通消息回灌到主人的会话里（内含**其他所有会话**的人和事）。
# 若把它们当对话正文再次喂给 LLM，摘要会把完全不相关的会话内容复述进去，
# 且每轮都会把上一轮的污染再放大一次（已在 dingtalk 主库观测到 379 条未归档噪声，
# 横跨 344 个会话）。故凡是为摘要取材的 SQL，都必须带上本谓词。
# 注意：谓词内列名不带表别名，以便同时用于无别名查询与 m.* 别名子查询。
_SUMMARY_NOISE_SQL = (
    " AND role != 'system'"
    " AND content NOT LIKE '【对话摘要%'"
    " AND content NOT LIKE '📋 %对话摘要%'"
)

# 跨时区比较的统一基准（P0）：messages.timestamp 与 conversations.last_summary_at
# 历史上**不同基准不同格式**，直接字符串比较会静默失效，是「摘要取值范围不对」的元凶：
#   - ``messages.timestamp``：应用层写入 —— 本地时间、ISO 'T' 分隔
#     （'2026-09-04T14:20:12'，也可能带 '+08:00' 或微秒）；
#   - ``conversations.last_summary_at``：SQLite ``datetime('now')`` 写入 —— **UTC**、
#     空格分隔（'2026-09-04 06:20:17'）；另有部分历史行是应用层写入的本地 ISO。
# 直接比较时 'T'(0x54) > ' '(0x20) 恒成立 → 时间部分失效、范围退化成「当天 0 点起」，
# 再叠加 8 小时时区差 → 每次摘要都会把上次摘要前若干小时的旧内容重复纳入。
#
# 统一做法：**两侧都归算到 UTC** 再比较。
#   - timestamp 侧：SQLite 把 naive 串视为本地时间，``datetime(x,'utc')`` 可正确转换；
#     带时区后缀的串按其偏移原样归算，两种形态都能对齐。
#   - last_summary_at 侧：naive 语义取决于格式 —— 空格分隔者是 UTC（须显式补 'Z'，
#     否则 SQLite 会误当本地时间再减 8 小时），'T' 分隔者是本地时间。
_TIMESTAMP_UTC_SQL = "datetime(timestamp, 'utc')"
_TIMESTAMP_UTC_ALIAS_SQL = "datetime(m.timestamp, 'utc')"
_LAST_SUMMARY_AT_UTC_SQL = (
    "(CASE WHEN c.last_summary_at LIKE '%T%' "
    "THEN datetime(c.last_summary_at, 'utc') "
    "ELSE datetime(c.last_summary_at || 'Z', 'utc') END)"
)


def _normalize_since_to_utc(since: object) -> str:
    """把 conversations.last_summary_at 归一成 UTC 的 ``'YYYY-MM-DD HH:MM:SS'``。

    与 SQL 侧 ``datetime(timestamp, 'utc')`` 的输出同基准同格式，使比较等价（详见
    模块顶部「跨时区比较的统一基准」注释）。入参为空或无法解析时返回空串（调用方
    据此回退为「最近 N 条」）。

    识别两种存储形态：
      - 含 ``'T'``：应用层写入的本地 ISO（与 messages.timestamp 同源），naive 时按本地解释；
      - 空格分隔：SQLite ``datetime('now')`` 产物，语义就是 UTC。
    """
    if since is None or since == "":
        return ""
    text = str(since).replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except (ValueError, TypeError):
        logger.debug("summary: 无法解析 last_summary_at=%r，回退为无下界", since)
        return ""
    if dt.tzinfo is None:
        dt = dt.astimezone() if "T" in text else dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _parse_iso_ts(value: object) -> "datetime | None":
    """把 SQLite 存的时间字符串解析为带时区的 datetime（UTC）；无法解析返回 None。"""
    if not value:
        return None
    text = str(value)
    try:
        ts = text
        if ts.endswith("Z"):
            ts = ts[:-1] + "+00:00"
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        return None


def _parse_local_iso_ts(value: object) -> "datetime | None":
    """把 messages.timestamp 解析为带时区的 datetime：**naive 串按本地时间解释**。

    messages.timestamp 由应用层写入（本地时间，可能带 tz 后缀或微秒），而
    ``_parse_iso_ts`` 把 naive 串按 UTC 解释——那对 ``last_summary_at``（SQLite
    ``datetime('now')`` 产物、语义即 UTC）是对的，用在这里会整体偏 8 小时，
    令「静默触发」等基于最后消息时间的判定失真（该摘的迟迟不摘）。
    """
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()  # naive → 按本地时区解释，再归一到 UTC 参与比较
    return dt.astimezone(timezone.utc)


class MessageRepo:
    """Repository extracted from SQLiteStore for message operations."""

    def __init__(self, store: "SQLiteStore") -> None:
        self.store = store

    def _write(self, fn, platform: str = "") -> None:
        """执行一次写操作：进程内写闸门 + 锁失败自愈重试（委托 store 层）。

        【P0 2026-10-05】**所有**写路径必须走本方法，不得直接 ``self._cc().execute(...)``。

        事故背景：``e2997cb``(2026-09-18) 之前读游标从不关闭，悬着的 WAL 读事务
        **意外充当了写入闸门**，所以从不报 database is locked。该提交修好游标泄漏后
        闸门被拆除，而写入侧未同步补上闸门 → 跨线程/跨进程写锁争用全面爆发。

        本项目此后的写入侧闸门由两层构成，**缺一不可**：
          1. ``store._write_gate()``  进程内写串行化（SQLite 同时只允许一个写者）
          2. ``store.write_with_retry()``  闸门 + 锁失败丢连接重建 + 退避重试

        历史教训：首次修复只包了 ``conversation_repo`` 的 3 个写方法，漏掉本类
        全部 13 个，导致 ``cleanup_old_messages`` 等仍在闸门外并发写 → 单进程下
        依然撞锁（2026-10-05 10:52 现场）。**收口必须做全，不是挑几个高频点。**
        """
        self.store.write_with_retry(fn, platform or get_current_platform())

    def _cc(self) -> sqlite3.Connection:
        """会话库连接：平台取自当前平台上下文（contextvar）。

        message_repo 全部方法只碰会话相关表，且总是在平台处理上下文内被调用
        （poller 每轮 / runtime 平台回调已设置 current_platform），故无需逐方法传 platform。
        """
        return self.store.conv_conn(get_current_platform())

    def _cc_for(self, platform: str = "") -> sqlite3.Connection:
        """会话库连接：platform 显式给定时优先，否则回退当前平台上下文。

        供 Web 层使用——Web 的平台由请求参数决定（缺省回退 dingtalk），与 src 端
        contextvar 的缺省语义不同，故由调用方显式传入避免路由到错误的会话库。
        """
        return self.store.conv_conn(platform) if platform else self._cc()

    def is_message_processed(self, msg_id: str) -> bool:
        cur = self._cc().cursor()
        cur.execute("SELECT 1 FROM dedup_messages WHERE msg_id = ?", (msg_id,))
        return cur.fetchone() is not None

    def mark_message_processed(self, msg_id: str, chat_id: str) -> None:
        def _do_write(conn: sqlite3.Connection) -> None:
            cur = conn.cursor()
            try:
                now = datetime.now().isoformat()
                cur.execute(
                    "INSERT OR IGNORE INTO dedup_messages (msg_id, chat_id, processed_at) VALUES (?, ?, ?)",
                    (msg_id, chat_id, now),
                )
            finally:
                cur.close()
            conn.commit()

        self._write(_do_write)

    def load_recent_processed_msg_ids(self, hours: int = 24) -> set[str]:
        """启动时从 DB 加载最近 N 小时的已处理消息 ID，避免重启后重复处理。"""
        cur = self._cc().cursor()
        since = (datetime.now() - timedelta(hours=hours)).isoformat()
        cur.execute(
            "SELECT msg_id FROM dedup_messages WHERE processed_at >= ?",
            (since,)
        )
        return {row[0] for row in cur.fetchall()}

    def cleanup_processed_msgs(self, hours: int = 72) -> None:
        """清理 N 小时前的已处理记录（释放空间）。"""

        def _do_write(conn: sqlite3.Connection) -> None:
            cur = conn.cursor()
            try:
                before = (datetime.now() - timedelta(hours=hours)).isoformat()
                cur.execute("DELETE FROM dedup_messages WHERE processed_at < ?", (before,))
            finally:
                cur.close()
            conn.commit()

        self._write(_do_write)

    def cleanup_old_messages(self, retention_days: int = 90) -> dict:
        """清理超过保留期的旧消息记录，防止 messages 表无限增长。

        Args:
            retention_days: 消息保留天数，超出此时间的消息将被删除。

        Returns:
            dict with keys: deleted_count, before_ts
        """
        before = (datetime.now() - timedelta(days=retention_days)).isoformat()
        # P0-1: 使用 store 级锁保证清理操作原子性，避免与其他清理线程竞态
        # 【P0 2026-10-05】写入走 _write（进程内写闸门 + 锁失败自愈）。
        #
        # 关键修复：**磁盘 IO 必须移出事务**。原实现在 DELETE + commit 之前就调用
        # purge_orphan_images（扫描并 unlink 文件），整个磁盘操作期间 SQLite 写锁
        # 一直被持有；images 目录大时可达数秒，期间所有其他写者全部撞锁
        # （2026-10-05 10:52 现场：消息清理直接抛 database is locked）。
        # 改为：闸门内只做「查 → 删 → commit」，commit 之后闸门释放再做磁盘清理。
        image_paths: list[str] = []
        count = 0

        def _do_write(conn: sqlite3.Connection) -> None:
            nonlocal count, image_paths
            cur = conn.cursor()
            try:
                cur.execute("SELECT COUNT(*) FROM messages WHERE created_at < ?", (before,))
                count = cur.fetchone()[0]
                if count > 0:
                    # 收集待删消息引用的本地图片（相对 data/tmp_images 的 POSIX 路径），
                    # 删行后一并清理磁盘文件，避免「消息已删、图片成孤儿文件永久累积」的磁盘泄漏。
                    # 文件名含 msg_id（ocr_<msg_id>.png / card_<key>.png），与消息 1:1，可直接删除。
                    cur.execute(
                        "SELECT image_path FROM messages WHERE created_at < ? AND image_path != ''",
                        (before,),
                    )
                    image_paths = [r[0] for r in cur.fetchall()]
                    cur.execute("DELETE FROM messages WHERE created_at < ?", (before,))
            finally:
                cur.close()
            conn.commit()

        with self.store._lock:
            self._write(_do_write)

        # 闸门外做磁盘 IO：不持 SQLite 写锁
        if count > 0 and image_paths:
            removed_files = purge_orphan_images(
                self.store.db_path, image_paths, base_dir=str(data_path("tmp_images"))
            )
            logger.info("清理 %d 条旧消息记录（%s 天前），删除孤儿图片 %d 个",
                        count, retention_days, removed_files)
        return {"deleted_count": count, "before_ts": before}

    # ============ 死信队列（P0-2）============

    def save_message(self, message: Message, role: str = "user", skip_reason: str = "") -> None:
        """保存一条消息，同时更新会话统计（写 messages + conversations 跨表事务）。

        两表写入在**同一事务**内完成：任一失败则全部回滚。

        OA审批系统推送消息使用独立会话（chat_id = 'system:oa_approval'），
        避免与"工作通知"群混在一起。

        【P0 2026-10-05】写入走 ``_write``（进程内写闸门 + 锁失败自愈重试）。
        本方法是**全仓最高频的写入口**（每条落库消息都调），此前用
        ``with self._cc() as _conn`` 事务上下文绕过闸门，是锁争用的主要来源之一。
        """
        def _do_write(conn: sqlite3.Connection) -> None:
            cur = conn.cursor()
            now = datetime.now().isoformat()
            chat_name = message.chat_name.strip() if message.chat_name else ""

            # OA审批消息使用独立会话
            if message.sender_name == "OA审批":
                effective_chat_id = "system:oa_approval"
                effective_chat_name = "OA审批"
                effective_chat_type = "other"
            else:
                effective_chat_id = message.chat_id
                effective_chat_name = chat_name
                effective_chat_type = message.chat_type or "single"
            try:
                cur.execute(
                    """INSERT OR IGNORE INTO messages
                       (chat_id, chat_type, msg_id, sender_id, sender_name, content, msg_type, timestamp, role, image_path, is_bot, skip_reason, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        effective_chat_id,
                        effective_chat_type,
                        message.msg_id,
                        message.sender_id,
                        message.sender_name,
                        message.content,
                        message.msg_type,
                        message.timestamp.isoformat(),
                        role,
                        message.image_path or "",
                        int(message.is_bot),
                        skip_reason or "",
                        now,
                    ),
                )
                if cur.rowcount > 0:
                    last_message_time = (
                        message.timestamp.isoformat() if message.timestamp else now
                    )
                    cur.execute(
                        """INSERT INTO conversations
                           (chat_id, chat_name, chat_type, peer_user_id, peer_open_dingtalk_id, last_message_time, message_count, created_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                           ON CONFLICT(chat_id) DO UPDATE SET
                               chat_name = COALESCE(NULLIF(excluded.chat_name, ''), conversations.chat_name),
                               chat_type = excluded.chat_type,
                               last_message_time = excluded.last_message_time,
                               message_count = COALESCE(conversations.message_count, 0) + 1,
                               updated_at = excluded.updated_at""",
                        (
                            effective_chat_id,
                            effective_chat_name,
                            effective_chat_type,
                            "",
                            "",
                            last_message_time,
                            now,
                            now,
                        ),
                    )
            finally:
                cur.close()
            conn.commit()

        self._write(_do_write)

    def update_message_content(self, msg_id: str, content: str) -> None:
        """更新消息内容（用于 OCR 异步识别完成后更新）。"""
        if not msg_id or not content:
            return
        with self.store._lock:
            cur = self._cc().cursor()
            cur.execute(
                "UPDATE messages SET content = ? WHERE msg_id = ?",
                (content, msg_id),
            )
            self._cc().commit()

    def update_message_image_path(self, msg_id: str, image_path: str) -> None:
        """更新消息的图片相对路径（OCR 完成后写入，供消息记录页缩略图展示）。"""
        if not msg_id:
            return
        with self.store._lock:
            cur = self._cc().cursor()
            cur.execute(
                "UPDATE messages SET image_path = ? WHERE msg_id = ?",
                (image_path or "", msg_id),
            )
            self._cc().commit()

    def backfill_missing_image_path(self, msg_id: str, image_path: str, platform: str = "") -> int:
        """幂等回填图片路径：仅当该消息 image_path 为空时才写入（避免覆盖已存在的真值）。

        用于会话浏览路由的磁盘兜底匹配——OCR 回调未回写 image_path 时，按发送者+时间戳
        从磁盘匹配最近图片文件并回填。落在正确的 conv_conn 会话库（按平台隔离），主键用
        msg_id（与全代码库一致）。

        Returns:
            受影响行数（0 表示无需回填或消息不存在）。
        """
        if not msg_id or not image_path:
            return 0
        with self.store._lock:
            conn = self._cc_for(platform)
            cur = conn.cursor()
            cur.execute(
                "UPDATE messages SET image_path = ? "
                "WHERE msg_id = ? AND (image_path = '' OR image_path IS NULL)",
                (image_path, msg_id),
            )
            n = cur.rowcount
            conn.commit()
            return n

    def fix_self_message_roles(self, current_user_id: str, current_user_name: str, current_user_user_id: str = "") -> int:
        """修复因早期 bug 导致方向错误的数据：自己发的消息 role='user' → 'assistant'。

        匹配条件（满足其一即可）：
        - sender_id 等于 current_user_id（通常是 openDingTalkId）
        - sender_id 等于 current_user_user_id（userId）
        - sender_name 等于 current_user_name（去除首尾空格后比较）

        Returns:
            更新的消息行数
        """
        if not current_user_id and not current_user_user_id and not current_user_name:
            return 0
        with self.store._lock:
            cur = self._cc().cursor()
            params: list[str] = []
            conditions: list[str] = []
            if current_user_id:
                conditions.append("sender_id = ?")
                params.append(current_user_id)
            if current_user_user_id:
                conditions.append("sender_id = ?")
                params.append(current_user_user_id)
            if current_user_name:
                conditions.append("TRIM(sender_name) = ?")
                params.append(current_user_name.strip())
            where = f"role = 'user' AND ({' OR '.join(conditions)})"
            cur.execute(
                f"UPDATE messages SET role = 'assistant' WHERE {where}",
                params,
            )
            updated = cur.rowcount
            self._cc().commit()
            if updated:
                logger.info("[SQLiteStore] 修复方向错误消息 %d 条", updated)
            return updated

    def delete_message(self, msg_id: str) -> bool:
        """删除消息记录（用于消息撤回）。返回是否删除成功。

        Bug4 根治：删除消息时必须同步减少所属会话的 message_count，
        否则撤回越多次数越虚高（曾出现 stored=1251 而真实仅 555 的情况），
        进而误导 get_conversations_needing_summary 等依赖计数的逻辑。
        """
        if not msg_id:
            return False
        # 【P0 2026-10-05】写入走 _write（进程内写闸门 + 锁失败自愈），
        # 且**磁盘 IO 移出事务**：原实现在 commit 之前调用 purge_orphan_images
        # （扫描并 unlink 文件），整个磁盘操作期间 SQLite 写锁一直持有。
        chat_id: str | None = None
        image_path = ""
        deleted = False

        def _do_write(conn: sqlite3.Connection) -> None:
            nonlocal chat_id, image_path, deleted
            cur = conn.cursor()
            try:
                # 先查所属会话与图片路径，便于同步扣减 message_count 并清理磁盘孤儿图片
                cur.execute(
                    "SELECT chat_id, image_path FROM messages WHERE msg_id = ?", (msg_id,)
                )
                row = cur.fetchone()
                chat_id = row["chat_id"] if row else None
                image_path = (row["image_path"] or "") if row else ""
                cur.execute("DELETE FROM messages WHERE msg_id = ?", (msg_id,))
                deleted = cur.rowcount > 0
                if deleted and chat_id:
                    cur.execute(
                        "UPDATE conversations SET message_count = MAX(0, COALESCE(message_count, 0) - 1) "
                        "WHERE chat_id = ?",
                        (str(chat_id),),
                    )
            finally:
                cur.close()
            conn.commit()

        with self.store._lock:
            self._write(_do_write)

        # 闸门外做磁盘 IO：不持 SQLite 写锁
        if deleted and image_path:
            purge_orphan_images(
                self.store.db_path, [image_path], base_dir=str(data_path("tmp_images"))
            )
        return deleted

    def mark_message_withdrawn(self, msg_id: str) -> bool:
        """标记消息为已撤回（软删除：保留记录但标记 is_withdrawn=1）。

        相比 delete_message（硬删），撤回标记保留消息行，
        让 Web 消息记录能看到「该消息已撤回」的占位提示。
        返回是否标记成功。
        """
        if not msg_id:
            return False
        with self.store._lock:
            cur = self._cc().cursor()
            cur.execute(
                "UPDATE messages SET is_withdrawn = 1 WHERE msg_id = ? AND is_withdrawn = 0",
                (msg_id,),
            )
            marked = cur.rowcount > 0
            self._cc().commit()
            return marked

    def update_message(self, msg_id: str, content: str) -> bool:
        """更新消息（用于消息编辑）。返回是否更新成功。"""
        if not msg_id or not content:
            return False
        with self.store._lock:
            cur = self._cc().cursor()
            cur.execute(
                "UPDATE messages SET content = ? WHERE msg_id = ?",
                (content, msg_id),
            )
            self._cc().commit()
            return cur.rowcount > 0

    def get_message_by_id(self, msg_id: str) -> Message | None:
        """根据 msg_id 查询单条消息。"""
        if not msg_id:
            return None
        with self.store._lock:
            cur = self._cc().cursor()
            # 【bug fix】messages 表只有 11 个原始列。get_message_by_id 之前 SELECT 了 13 个
            # 其中 5 个（raw/is_bot/role/is_archived/image_path）不在表里，
            # 任何调用都 OperationalError。修法：只 SELECT 表里实际存在的列。
            # 额外字段（raw/is_bot/role/is_archived/image_path）赋默认值。
            cur.execute(
                "SELECT msg_id, chat_id, chat_type, sender_id, sender_name, "
                "content, msg_type, timestamp "
                "FROM messages WHERE msg_id = ?",
                (msg_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            return Message(
                msg_id=row[0],
                chat_id=row[1],
                chat_type=row[2],
                chat_name="",  # messages 表不存 chat_name
                sender_id=row[3] or "",
                sender_name=row[4] or "",
                content=row[5] or "",
                msg_type=row[6] or "text",
                timestamp=datetime.fromisoformat(row[7]) if row[7] else datetime.now(),
                raw={},  # messages 表不存 raw
                is_bot=False,  # messages 表不存 is_bot
                role="",  # 不从 messages 表读 role（避免下标偏移）
                image_path="",  # messages 表不存 image_path
            )

    def get_conversation_history(self, chat_id: str, limit: int = 20,
                                  days: int = 1, include_archived: bool = False,
                                  session_gap_minutes: int = 0,
                                  before_ts: datetime | None = None) -> list[Message]:
        """获取会话历史消息（按时间倒序，最新在前）。

        Args:
            chat_id: 会话ID
            limit: 最大消息条数
            days: 只取最近 N 天的消息（默认 1 天，即只取当天）
            include_archived: 是否包含已归档消息（默认 False，LLM上下文只用非归档）
            session_gap_minutes: 会话间隔切分阈值（分钟）。>0 时，从最新消息往回扫，
                一旦相邻两条消息间隔超过此阈值就截断，只保留最近一段连续对话，
                避免将陈年无关旧话题带入当前上下文。0 表示禁用。
            before_ts: 只取严格早于该时刻的消息。调用方传当前待回复消息的 timestamp，
                用于排除「已落库但还没轮到处理」的当前消息及「处理期间刚到达」的
                后续消息（2026-12-15 原样复述事故：后续消息被当成历史喂给 LLM，
                模型直接把它当作回复原样吐回）。
        """
        if not chat_id:
            return []
        with self.store._lock:
            cur = self._cc().cursor()

            # 计算日期范围
            start_date = (datetime.now() - timedelta(days=days - 1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            ).isoformat()

            # 参数化查询：archive / before_ts 条件通过占位符传入，避免字符串拼接 SQL
            if include_archived:
                archive_clause = ""
                archive_params: list = []
            else:
                archive_clause = "AND is_archived = ?"
                archive_params = [0]
            if before_ts is not None:
                # DB 存的是本地 naive ISO 字符串；平台侧 timestamp 可能带时区，
                # 统一转成同一时区再比较，否则 lexicographic 比较会错切。
                if isinstance(before_ts, datetime):
                    if before_ts.tzinfo is not None:
                        before_ts = before_ts.astimezone().replace(tzinfo=None)
                    before_value = before_ts.isoformat()
                else:
                    before_value = str(before_ts)
                archive_clause += " AND timestamp < ?"
                archive_params.append(before_value)
            cur.execute(
                f"""SELECT * FROM messages
                   WHERE chat_id = ? AND timestamp >= ? {archive_clause}
                   ORDER BY timestamp DESC LIMIT ?""",
                [str(chat_id), start_date, *archive_params, limit],
            )
            rows = cur.fetchall()
            if not rows:
                return []

            # 一次性获取会话信息，避免循环内重复查询
            chat_id_str = str(chat_id)
            cur.execute("SELECT * FROM conversations WHERE chat_id = ?", (chat_id_str,))
            conv_row = cur.fetchone()
            conv = dict(conv_row) if conv_row else None

            # SQL 已 ORDER BY timestamp DESC（最新在前），直接按序构建即可；
            # 不要再次 reversed，否则会变成正序，违背 docstring "按时间倒序" 契约
            messages = []
            for row in rows:
                try:
                    ts = datetime.fromisoformat(row["timestamp"])
                except (ValueError, TypeError) as _exc:
                    logger.warning(f"get_conversation_history: swallowed exception: {_exc}")
                    ts = datetime.now()
                # 防御性兜底：历史里若残留 OCR 占位符("[图片识别中...]")，回放时剔除，
                # 避免把"识别中"状态泄漏给 LLM 上下文，造成答非所问 / 上下文断链。
                raw_content = row["content"] or ""
                if "[图片识别中...]" in raw_content:
                    raw_content = raw_content.replace("[图片识别中...]", "").strip()
                messages.append(Message(
                    msg_id=row["msg_id"] or f"local-{row['id']}",
                    chat_id=row["chat_id"],
                    chat_type=(row["chat_type"] or "") or (conv or {}).get("chat_type", "single"),
                    chat_name=(conv or {}).get("chat_name") or None,
                    sender_id=row["sender_id"] or "",
                    sender_name=row["sender_name"] or "",
                    content=raw_content,
                    msg_type=row["msg_type"] or "text",
                    timestamp=ts,
                    raw={},
                    role=row["role"] or "user",
                ))

            # 会话间隔切分：messages 已按时间倒序（index 0 最新）。
            # 从最新往回扫，若相邻两条（较新 messages[i-1] 与较旧 messages[i]）
            # 时间间隔 > 阈值，则在此断开，只保留最近一段连续对话。
            if session_gap_minutes and session_gap_minutes > 0 and len(messages) > 1:
                gap = timedelta(minutes=session_gap_minutes)
                cut = len(messages)
                for i in range(1, len(messages)):
                    if messages[i - 1].timestamp - messages[i].timestamp > gap:
                        cut = i
                        break
                if cut < len(messages):
                    messages = messages[:cut]
            return messages

    def get_conversations_needing_summary(self, max_messages: int = 50,
                                          summary_interval_hours: int = 24,
                                          only_recent_days: int | None = 0) -> list[dict]:
        """获取需要摘要的会话列表（消息数超过阈值，且不在近期已摘要名单内）。

        通过 last_summary_at 过滤，避免同一批超长会话每轮/每次重启被反复全量重摘要
        （原实现 message_count 不减，导致永续心跳式轰炸免费 LLM 接口）。

        【P0 2026-10-05 锁争用止血】``only_recent_days``（0 = 仅今日）：
        额外要求 ``last_message_time`` 在最近 N 天内。展示摘要的取材窗口本就只取
        **今天 00:00 起**的消息（``_collect_window_messages``），对「今天没消息」的
        会话重摘必然取不到素材——实测真实库 942 个候选里**今日有消息的仅 4 个**
        （7 天内 89 个）。不收紧则每轮为 938 个注定空转的会话白跑「读窗口 + 读摘要」，
        长期持有 WAL 读事务，与轮询器争写锁（2026-10-05 事故：5 分钟 382 次
        database is locked，轮询停摆）。

        传 ``None`` 关闭该过滤（恢复旧的全量行为），供需要全量回溯的场景使用。
        """
        cur = self._cc().cursor()
        try:
            sql = (
                "SELECT chat_id, chat_name, chat_type, message_count FROM conversations "
                "WHERE message_count >= ? "
                "AND (last_summary_at IS NULL "
                "     OR last_summary_at < datetime('now', ?)) "
            )
            params: list = [max_messages, f"-{summary_interval_hours} hours"]
            if only_recent_days is not None:
                # 用 localtime 与取材窗口（当天 00:00 起）对齐，避免时区错位
                sql += "AND last_message_time >= datetime('now', 'localtime', ?) "
                params.append(f"-{int(only_recent_days)} days")
            sql += "ORDER BY message_count DESC"
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]
        finally:
            cur.close()

    def get_recent_unarchived_messages(self, chat_id: str, limit: int = 40) -> list[Message]:
        """获取会话最近的非归档消息（按时间正序），用于增量摘要。

        只取 is_archived=0 的消息，避免把已压缩的历史反复重喂给 LLM，
        既减少 token 消耗，也让每次摘要只处理「上次摘要以来的增量」。

        同时排除摘要元消息（见 ``_SUMMARY_NOISE_SQL``）：本类是定时摘要链路的取材入口，
        若不排除，历史摘要与 digest 回灌会把其他会话的内容混进本会话摘要。
        """
        cur = self._cc().cursor()
        try:
            cur.execute(
                "SELECT * FROM messages WHERE chat_id = ? AND is_archived = 0 "
                + _SUMMARY_NOISE_SQL
                + " ORDER BY timestamp DESC LIMIT ?",
                (str(chat_id), limit),
            )
            rows = list(cur.fetchall())
        finally:
            # 显式关闭：本方法被摘要调度器在长生命周期连接上反复调用，残留游标会持 WAL
            # 读锁，导致该连接后续写库报 "database is locked"（SQLITE_BUSY_SNAPSHOT）。
            cur.close()
        rows.reverse()  # 转为时间正序，便于拼接对话
        messages = []
        for row in rows:
            try:
                ts = datetime.fromisoformat(row["timestamp"])
            except (ValueError, TypeError) as _exc:
                logger.warning(f"get_recent_unarchived_messages: swallowed exception: {_exc}")
                ts = datetime.now()
            messages.append(Message(
                msg_id=row["msg_id"] or f"local-{row['id']}",
                chat_id=row["chat_id"],
                chat_type=(row["chat_type"] or ""),
                chat_name=None,
                sender_id=row["sender_id"] or "",
                sender_name=row["sender_name"] or "",
                content=row["content"] or "",
                msg_type=row["msg_type"] or "text",
                timestamp=ts,
                raw={},
                role=row["role"] or "user",
            ))
        return messages

    def get_full_conversation_history(self, chat_id: str) -> list[Message]:
        """获取会话的完整消息历史（按时间顺序）。"""
        cur = self._cc().cursor()
        cur.execute(
            "SELECT * FROM messages WHERE chat_id = ? ORDER BY timestamp ASC",
            (str(chat_id),),
        )
        rows = cur.fetchall()
        # 注意：SQL 已是 ORDER BY timestamp ASC（时间正序，与 docstring "按时间顺序" 一致），
        # 不要再加 reversed/rows.reverse()，否则会变成倒序与文档矛盾
        messages = []
        for row in rows:
            try:
                ts = datetime.fromisoformat(row["timestamp"])
            except (ValueError, TypeError) as _exc:
                logger.warning(f"get_full_conversation_history: swallowed exception: {_exc}")
                ts = datetime.now()
            messages.append(Message(
                msg_id=row["msg_id"] or f"local-{row['id']}",
                chat_id=row["chat_id"],
                chat_type=(row["chat_type"] or ""),
                chat_name=None,
                sender_id=row["sender_id"] or "",
                sender_name=row["sender_name"] or "",
                content=row["content"] or "",
                msg_type=row["msg_type"] or "text",
                timestamp=ts,
                raw={},
                role=row["role"] or "user",
            ))
        return messages

    def summarize_and_compress(self, chat_id: str, summary_text: str,
                               keep_ratio: float = 0.4) -> int:
        """用摘要压缩会话历史：旧消息标记为归档，插入摘要消息。

        旧消息不删除，只标记 is_archived=1：
        - LLM 上下文只取非归档消息（省 token）
        - 前端消息记录仍可查看完整历史

        Args:
            chat_id: 会话ID
            summary_text: 生成的摘要文本
            keep_ratio: 保留消息的比例（0.0-1.0）

        Returns:
            归档的消息数量
        """
        if not chat_id or not summary_text:
            return 0

        with self.store._lock:
            cur = self._cc().cursor()

            cur.execute(
                "SELECT id, msg_id, timestamp FROM messages "
                "WHERE chat_id = ? AND is_archived = 0 "
                "ORDER BY timestamp ASC",
                (str(chat_id),),
            )
            rows = cur.fetchall()
            if len(rows) <= 1:
                return 0

            keep_count = max(1, int(len(rows) * keep_ratio))
            archive_rows = rows[:-keep_count]

            if not archive_rows:
                return 0

            archive_ids = [row["id"] for row in archive_rows]
            placeholders = ",".join(["?"] * len(archive_ids))
            cur.execute(
                f"UPDATE messages SET is_archived = 1 WHERE id IN ({placeholders})",
                archive_ids,
            )

            first_timestamp = rows[0]["timestamp"]
            try:
                ts = datetime.fromisoformat(first_timestamp)
            except (ValueError, TypeError) as _exc:
                logger.warning(f"summarize_and_compress: swallowed exception: {_exc}")
                ts = datetime.now()

            summary_msg_id = f"summary-{uuid.uuid4().hex[:12]}"
            cur.execute(
                """INSERT INTO messages
                   (chat_id, chat_type, msg_id, sender_id, sender_name, content, msg_type, timestamp, role, created_at, is_archived)
                   VALUES (?, 'summary', ?, 'system', '系统', ?, 'system', ?, 'system', ?, 0)""",
                (str(chat_id), summary_msg_id, summary_text, ts.isoformat(), datetime.now().isoformat()),
            )
            # 摘要消息也是 messages 表中的一行, message_count 语义是会话总消息数,
            # 故需同步 +1 (不变式: message_count == count(messages) 对所有路径成立)
            cur.execute(
                "UPDATE conversations SET message_count = COALESCE(message_count, 0) + 1 "
                "WHERE chat_id = ?",
                (str(chat_id),),
            )

            self._cc().commit()

            # 记录本次摘要时间，防止该会话在 summary_interval_hours 内被反复重摘要
            # 注意: 压缩只是把旧消息标记 is_archived=1(不删行)，message_count 语义是
            # 会话总消息数(含归档，因为归档消息仍在 messages 表中)，故此处**不能**减 message_count
            # (早前曾错误地 -归档数, 导致计数低于真实总行数, 见 commit ec52931 回归分析)。
            # 真正需要减 message_count 的只有硬删消息(delete_message/撤回)，那边已处理。
            try:
                # 写入侧改用 SQLite datetime('now') (UTC, 格式与查询侧 datetime('now','-24 hours')
                # 完全一致), 消除原 datetime.now() 本地时间 vs SQLite UTC 的时区/格式双不一致
                # (原写法在 UTC+8 下防重窗口实际≈32h 而非 24h)
                cur.execute(
                    "UPDATE conversations SET last_summary_at = datetime('now') WHERE chat_id = ?",
                    (str(chat_id),),
                )
                self._cc().commit()
            except Exception as e:
                logger.debug("[摘要] 更新 last_summary_at 失败（不影响压缩）: %s", e)

            logger.debug("[摘要] 会话 %s 已压缩：归档 %d 条旧消息，生成摘要", chat_id[:20], len(archive_rows))
            return len(archive_rows)

    def mark_conversation_summarized(self, chat_id: str) -> None:
        """记录会话已摘要（写入 last_summary_at），供防重摘要过滤。"""
        try:
            with self.store._lock:
                cur = self._cc().cursor()
                # 写入侧改用 SQLite datetime('now') (UTC), 与查询侧 datetime('now','-24 hours') 同基准
                cur.execute(
                    "UPDATE conversations SET last_summary_at = datetime('now') WHERE chat_id = ?",
                    (str(chat_id),),
                )
                self._cc().commit()
        except Exception as e:
            logger.debug("[摘要] 更新 last_summary_at 失败（不影响流程）: %s", e)

    # ============ 计数 / 聚合（供 Web 状态与统计面板） ============

    # ---- 动态摘要（信号驱动）辅助 ----
    def _rows_to_messages(self, rows: list) -> "list[Message]":
        """把 messages 行集转为时间正序的 Message 列表（集中复用映射，避免重复构造）。"""
        messages: "list[Message]" = []
        for row in rows:
            try:
                ts = datetime.fromisoformat(row["timestamp"])
            except (ValueError, TypeError) as _exc:
                logger.warning(f"dynamic_summary: 解析 timestamp 失败，回退当前时间: {_exc}")
                ts = datetime.now()
            messages.append(Message(
                msg_id=row["msg_id"] or f"local-{row['id']}",
                chat_id=row["chat_id"],
                chat_type=(row["chat_type"] or ""),
                chat_name=None,
                sender_id=row["sender_id"] or "",
                sender_name=row["sender_name"] or "",
                content=row["content"] or "",
                msg_type=row["msg_type"] or "text",
                timestamp=ts,
                raw={},
                role=row["role"] or "user",
            ))
        return messages

    def get_chats_needing_dynamic_summary(self, quiet_minutes: int = 10,
                                          min_messages: int = 3,
                                          max_messages_per_chat: int = 100,
                                          max_age_hours: int = 24,
                                          scan_days: int = 7,
                                          min_message_count: int = 1,
                                          platform: str = "") -> list[dict]:
        """找出满足动态摘要信号条件的会话（仅评估，不调 LLM）。

        触发条件（满足其一即需摘要）：
          1) 静默触发：距最后一条消息 ≥ quiet_minutes 且自上次摘要以来有 ≥ min_messages 条新消息；
          2) 体量触发：自上次摘要以来未摘要消息数 ≥ max_messages_per_chat；
          3) 陈旧触发：距上次摘要 ≥ max_age_hours 且有任意新内容。
        """
        cur = self._cc().cursor()
        cur.execute(
            """SELECT c.chat_id, c.chat_name,
                      (SELECT COUNT(*) FROM messages m
                         WHERE m.chat_id = c.chat_id AND m.is_archived = 0
                           AND (c.last_summary_at IS NULL OR """
                      + _TIMESTAMP_UTC_ALIAS_SQL
                      + " >= "
                      + _LAST_SUMMARY_AT_UTC_SQL
                      + ")"
                      + _SUMMARY_NOISE_SQL
                      + """) AS unsummarized,
                      (SELECT MAX(timestamp) FROM messages m WHERE m.chat_id = c.chat_id) AS last_msg_ts,
                      c.last_summary_at AS last_summary_at
               FROM conversations c
               WHERE c.updated_at >= datetime('now', ?)
                 AND c.message_count >= ?
               ORDER BY c.message_count DESC""",
            (f"-{scan_days} days", min_message_count),
        )
        rows = cur.fetchall()
        now = datetime.now(timezone.utc)
        out: list[dict] = []
        for r in rows:
            unsummarized = int(r["unsummarized"] or 0)
            if unsummarized < min_messages:
                continue
            # timestamp 是应用层写入的本地时间，须按本地解释（用 _parse_iso_ts 会偏 8 小时）
            last_msg_ts = _parse_local_iso_ts(r["last_msg_ts"])
            # last_summary_at 由 SQLite datetime('now') 写入，语义即 UTC
            last_summary_at = _parse_iso_ts(r["last_summary_at"])
            quiet_ok = last_msg_ts is not None and (now - last_msg_ts).total_seconds() >= quiet_minutes * 60
            volume_ok = unsummarized >= max_messages_per_chat
            stale_ok = last_summary_at is None or (now - last_summary_at).total_seconds() >= max_age_hours * 3600
            if quiet_ok or volume_ok or stale_ok:
                out.append({
                    "chat_id": r["chat_id"],
                    "chat_name": r["chat_name"] or (r["chat_id"] or "")[:20],
                    "unsummarized": unsummarized,
                })
        return out

    def collect_dynamic_summary_messages(self, chat_id: str, max_messages: int = 100,
                                         platform: str = "") -> "list[Message]":
        """收集「自上次摘要以来」的未归档消息（时间正序），供动态摘要使用。

        以 conversations.last_summary_at 为起点收集增量；无起点时回退为最近 N 条。
        做到「只摘要真正新增的内容」，取代原固定时间窗盲取。

        排除摘要元消息（见 ``_SUMMARY_NOISE_SQL``），否则上轮摘要/digest 回灌会被
        当成对话正文，把其他会话的人和事复述进本会话摘要。
        """
        cur = self._cc().cursor()
        cur.execute("SELECT last_summary_at FROM conversations WHERE chat_id = ?", (str(chat_id),))
        row = cur.fetchone()
        # last_summary_at 与 messages.timestamp 基准/格式均不同，须归算到 UTC 再比较
        since = _normalize_since_to_utc(row["last_summary_at"]) if row else ""
        if since:
            # 取「最新」的 max_messages 条：增量超限时宁可丢最旧的、也不能丢最新的
            #（旧实现 ORDER BY ASC LIMIT 在超量时保留最旧、丢掉最新，新内容永远摘不到）
            cur.execute(
                "SELECT * FROM messages WHERE chat_id = ? AND is_archived = 0 AND "
                + _TIMESTAMP_UTC_SQL
                + " >= ? "
                + _SUMMARY_NOISE_SQL
                + " ORDER BY timestamp DESC LIMIT ?",
                (str(chat_id), since, max_messages),
            )
        else:
            cur.execute(
                "SELECT * FROM messages WHERE chat_id = ? AND is_archived = 0 "
                + _SUMMARY_NOISE_SQL
                + " ORDER BY timestamp DESC LIMIT ?",
                (str(chat_id), max_messages),
            )
        # 两条分支都按 DESC 取，统一 reverse 成时间正序（便于拼接对话）
        rows = list(cur.fetchall())
        rows.reverse()
        return self._rows_to_messages(rows)

    def count_messages(self, platform: str = "") -> int:
        """当前平台会话库的消息总条数。"""
        cur = self._cc_for(platform).cursor()
        cur.execute("SELECT COUNT(*) FROM messages")
        return cur.fetchone()[0]

    def count_messages_by_role(self, role: str, platform: str = "") -> int:
        """按 role 统计消息条数（如 role='assistant' 即 AI 回复数）。"""
        cur = self._cc_for(platform).cursor()
        cur.execute("SELECT COUNT(*) AS cnt FROM messages WHERE role = ?", (role,))
        return cur.fetchone()["cnt"]

    def count_messages_with_content(self, platform: str = "") -> int:
        """有正文（content 非 NULL）的消息条数，供画像样本量标注。"""
        cur = self._cc_for(platform).cursor()
        cur.execute("SELECT COUNT(*) FROM messages WHERE content IS NOT NULL")
        return cur.fetchone()[0]

    def count_messages_from_sender(self, sender_name: str, platform: str = "") -> int:
        """统计指定发送者发出的有效历史消息数（排除空正文与 '[自动回复]' 前缀）。"""
        cur = self._cc_for(platform).cursor()
        cur.execute(
            "SELECT COUNT(*) FROM messages "
            "WHERE sender_name = ? AND content IS NOT NULL "
            "AND content NOT LIKE '[自动回复]%'",
            (sender_name,),
        )
        return cur.fetchone()[0]

    def count_dedup_messages(self, platform: str = "") -> int:
        """去重表条数；同时作为会话库连通性的廉价探针。"""
        cur = self._cc_for(platform).cursor()
        cur.execute("SELECT COUNT(*) FROM dedup_messages")
        return cur.fetchone()[0]

    def get_last_processed_at(self, platform: str = "") -> str | None:
        """最近一次消息处理时间（dedup_messages.processed_at 最大值），无记录返回 None。"""
        cur = self._cc_for(platform).cursor()
        cur.execute("SELECT processed_at FROM dedup_messages ORDER BY processed_at DESC LIMIT 1")
        row = cur.fetchone()
        return row["processed_at"] if row else None

    def get_daily_message_trend(self, days: int, platform: str = "") -> list[dict]:
        """最近 N 天按自然日聚合的消息条数，按日期升序，返回 [{day, cnt}]。"""
        cur = self._cc_for(platform).cursor()
        cur.execute(
            """SELECT DATE(timestamp) as day, COUNT(*) as cnt
               FROM messages
               WHERE timestamp >= date('now', ?)
               GROUP BY day
               ORDER BY day""",
            (f"-{days} days",),
        )
        return [dict(row) for row in cur.fetchall()]

    def get_message_type_breakdown(self, platform: str = "") -> list[dict]:
        """按 (sender_name, msg_type, chat_type) 分组的消息条数，供调用方归类为展示类别。"""
        cur = self._cc_for(platform).cursor()
        cur.execute(
            """SELECT sender_name, msg_type, chat_type, COUNT(*) as cnt
               FROM messages
               GROUP BY sender_name, msg_type, chat_type"""
        )
        return [dict(row) for row in cur.fetchall()]

    def get_top_senders(self, limit: int = 10, platform: str = "") -> list[dict]:
        """用户侧消息（role 为 'user' 或空）的高频发送者 TOP N，返回 [{sender_name, cnt}]。

        过滤掉系统推送发送者（如 'OA审批', '钉钉人事旗舰版' 等），避免系统消息干扰统计。
        """
        cur = self._cc_for(platform).cursor()
        # 系统发送者白名单（根据实际业务场景调整）
        system_senders = ('OA审批', '钉钉人事旗舰版', '智能人事', '系统', '钉钉', '钉钉机器人')
        cur.execute(
            """SELECT sender_name, COUNT(*) as cnt
               FROM messages
               WHERE (role = 'user' OR role = '')
                 AND sender_name NOT IN ({})
               GROUP BY sender_name
               ORDER BY cnt DESC
               LIMIT ?""".format(','.join(['?'] * len(system_senders))),
            list(system_senders) + [limit],
        )
        return [dict(row) for row in cur.fetchall()]

    def get_recent_user_contents(self, limit: int = 500, platform: str = "") -> list[str]:
        """最近 N 条用户侧消息正文（时间倒序），供关键词分词统计；NULL 归一化为空串。"""
        cur = self._cc_for(platform).cursor()
        cur.execute(
            """SELECT content FROM messages
               WHERE role = 'user' OR role = ''
               ORDER BY timestamp DESC
               LIMIT ?""",
            (limit,),
        )
        return [row["content"] or "" for row in cur.fetchall()]

    # ============ 带会话名的消息列表（供 Web 会话/消息面板） ============

    #: 会话面板消息列表列（含 conversations.chat_name）
    _MESSAGE_VIEW_COLUMNS = (
        "m.id, m.chat_id, m.chat_type, m.msg_id, m.sender_id, m.sender_name, m.content, "
        "m.msg_type, m.timestamp, m.role, m.image_path, m.is_bot, m.is_archived, "
        "m.is_withdrawn, m.skip_reason, c.chat_name"
    )

    #: 消息 CSV 导出列（顺序即导出表头顺序，调用方直接复用以保持契约稳定）
    EXPORT_COLUMNS: tuple[str, ...] = (
        "id", "chat_id", "chat_type", "msg_id", "sender_id", "sender_name",
        "content", "msg_type", "timestamp", "role", "is_bot", "is_archived",
        "is_withdrawn", "skip_reason", "chat_name",
    )

    def list_messages_with_chat_name(self, chat_id: str = "", limit: int = 50,
                                     platform: str = "") -> list[dict]:
        """按时间倒序取消息并左连出会话名；chat_id 为空时跨全部会话取最近 limit 条。"""
        cur = self._cc_for(platform).cursor()
        if chat_id:
            cur.execute(
                f"""SELECT {self._MESSAGE_VIEW_COLUMNS}
                    FROM messages m
                    LEFT JOIN conversations c ON m.chat_id = c.chat_id
                    WHERE m.chat_id = ?
                    ORDER BY m.timestamp DESC LIMIT ?""",
                (chat_id, limit),
            )
        else:
            cur.execute(
                f"""SELECT {self._MESSAGE_VIEW_COLUMNS}
                    FROM messages m
                    LEFT JOIN conversations c ON m.chat_id = c.chat_id
                    ORDER BY m.timestamp DESC LIMIT ?""",
                (limit,),
            )
        return [dict(row) for row in cur.fetchall()]

    def export_messages(self, chat_id: str = "", limit: int = 1000,
                        platform: str = "") -> list[dict]:
        """导出消息记录：chat_id 为空时导出全部会话，时间倒序，最多 limit 条。

        每行是以 ``EXPORT_COLUMNS`` 为键的 dict，列顺序由 ``EXPORT_COLUMNS`` 决定。
        """
        cols = ", ".join(
            f"c.{k}" if k == "chat_name" else f"m.{k}" for k in self.EXPORT_COLUMNS
        )
        cur = self._cc_for(platform).cursor()
        if chat_id:
            cur.execute(
                f"""SELECT {cols}
                    FROM messages m
                    LEFT JOIN conversations c ON m.chat_id = c.chat_id
                    WHERE m.chat_id = ?
                    ORDER BY m.timestamp DESC LIMIT ?""",
                (chat_id, limit),
            )
        else:
            cur.execute(
                f"""SELECT {cols}
                    FROM messages m
                    LEFT JOIN conversations c ON m.chat_id = c.chat_id
                    ORDER BY m.timestamp DESC LIMIT ?""",
                (limit,),
            )
        return [{k: row[k] for k in self.EXPORT_COLUMNS} for row in cur.fetchall()]

    # ============ 决策追踪持久化 ============

