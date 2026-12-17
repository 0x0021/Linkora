"""Repository：联系人基础档案（按平台会话库物理隔离）。

与 external_friend_repo 对称：``contact_profiles`` 属会话数据，
走 ``store.conv_conn(platform)`` + ``write_with_retry`` 写闸门。
key 用 ``sender_key``：优先 sender_id，为空时回退 sender_name。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from typing import TYPE_CHECKING, Optional

from src.memory.platform_context import get_current_platform

if TYPE_CHECKING:
    from src.memory.sqlite_store import SQLiteStore

logger = logging.getLogger(__name__)


class ContactProfileRepo:
    """对方基础档案读写（六字段 + 来源 + 更新时间）。"""

    def __init__(self, store: "SQLiteStore") -> None:
        self.store = store

    def _cc(self, platform: str = "") -> sqlite3.Connection:
        return self.store.conv_conn(platform or get_current_platform())

    @staticmethod
    def sender_key(sender_id: str = "", sender_name: str = "") -> str:
        """稳定 key：优先 sender_id，缺失时回退姓名；都为空返回空串。"""
        return (sender_id or "").strip() or (sender_name or "").strip()

    def get(self, sender_id: str = "", sender_name: str = "", *,
            platform: str = "") -> Optional[dict]:
        key = self.sender_key(sender_id, sender_name)
        if not key:
            return None
        cur = self._cc(platform).cursor()
        try:
            cur.execute("SELECT * FROM contact_profiles WHERE sender_key = ?", (key,))
            row = cur.fetchone()
            return dict(row) if row else None
        except sqlite3.Error as e:
            logger.warning("[联系人档案] 读取失败 key=%s: %s", key[:30], e)
            return None
        finally:
            cur.close()

    def upsert(self, *, sender_id: str = "", sender_name: str = "",
               params: dict, source: str = "", platform: str = "") -> bool:
        """写入/更新档案（只写非空字段由调用方 merge 保证）。

        Returns: 是否写入成功。
        """
        key = self.sender_key(sender_id, sender_name)
        if not key:
            return False
        now = datetime.now().isoformat(timespec="seconds")

        def _do_write(conn: sqlite3.Connection) -> None:
            cur = conn.cursor()
            try:
                cur.execute(
                    """INSERT INTO contact_profiles
                       (sender_key, sender_name, name, title, gender, office_location,
                        employee_id, email, source, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(sender_key) DO UPDATE SET
                         sender_name=excluded.sender_name,
                         name=CASE WHEN excluded.name<>'' THEN excluded.name ELSE contact_profiles.name END,
                         title=CASE WHEN excluded.title<>'' THEN excluded.title ELSE contact_profiles.title END,
                         gender=CASE WHEN excluded.gender<>'' THEN excluded.gender ELSE contact_profiles.gender END,
                         office_location=CASE WHEN excluded.office_location<>'' THEN excluded.office_location ELSE contact_profiles.office_location END,
                         employee_id=CASE WHEN excluded.employee_id<>'' THEN excluded.employee_id ELSE contact_profiles.employee_id END,
                         email=CASE WHEN excluded.email<>'' THEN excluded.email ELSE contact_profiles.email END,
                         source=excluded.source,
                         updated_at=excluded.updated_at""",
                    (
                        key, sender_name or "",
                        params.get("name", ""), params.get("title", ""),
                        params.get("gender", ""), params.get("office_location", ""),
                        params.get("employee_id", ""), params.get("email", ""),
                        source, now, now,
                    ),
                )
            finally:
                cur.close()
            conn.commit()

        try:
            self.store.write_with_retry(_do_write, platform or get_current_platform())
            return True
        except sqlite3.Error as e:
            logger.warning("[联系人档案] 写入失败 key=%s: %s", key[:30], e)
            return False

    def list_all(self, *, platform: str = "") -> list[dict]:
        cur = self._cc(platform).cursor()
        try:
            cur.execute("SELECT * FROM contact_profiles ORDER BY updated_at DESC")
            return [dict(r) for r in cur.fetchall()]
        finally:
            cur.close()
