"""对方基础档案自动注入层：获取 → 归一化 → 落库 → 每轮注入 → 跨轮复用。

对称 ``src/llm/rag_inject.py`` / ``memory_inject.py`` 的纯函数式设计：
- 不持有 agent 状态；结果通过返回值 / result 容器透传。
- 获取时机：每轮先看本地档案（复用），档案不存在或字段过少时才查通讯录；
  查到即落库，后续轮次零 CLI 开销。
- 对话增量：对方在消息里自述的字段由记忆提取链路搭车补齐（见 reply.py）；
  本模块负责把提取结果 merge 进档案，供下一轮注入。
- fail-soft：通讯录不可用 / 查无此人 / DB 异常一律跳过注入，不阻断主回复。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from src.contact_profile import (
    ContactProfile,
    normalize_dws_profile,
)
from src.exceptions import IMAdapterError
from src.llm.prompt_budget import PROFILE_MAX_CHARS, cap_text_by_lines

logger = logging.getLogger(__name__)

# 周期校对间隔：档案首次获取后，超过该天数且有对话时重查通讯录一次，
# 防止职位/办公地点/工号变动后长期用旧值误导 LLM。选 30 天是基于
# 「组织信息变动频率低 + 不能每轮触发 CLI」的权衡；重查仍只填空缺/更新已获取字段。
PROFILE_RECHECK_DAYS: int = 30


def _needs_recheck(profile: ContactProfile | None, *, now: datetime | None = None) -> bool:
    """档案是否需要周期校对（None / 时间解析失败 → 视为需要，保守刷新）。"""
    if profile is None or not profile.updated_at:
        return False  # 无档案由首次获取流程处理，不在此重复
    try:
        updated = datetime.fromisoformat(profile.updated_at)
    except (ValueError, TypeError):
        return True
    ref = now or datetime.now()
    return (ref - updated) >= timedelta(days=PROFILE_RECHECK_DAYS)


@dataclass
class ContactProfileInjectResult:
    injected: bool
    profile: ContactProfile | None = None
    fetched: bool = False          # 本轮是否触发了通讯录查询
    skipped_reason: str = ""       # "disabled" | "no-sender" | "cached" | "not-found" | ""
    block: str = ""                # 完整注入块文本，供 prompt_builder 抽独立消息提升权重


def _load_cached(agent, sender_id: str, sender_name: str, platform: str) -> ContactProfile | None:
    """读本地档案（跨轮复用）；无记录返回 None。"""
    store = getattr(agent, "store", None)
    repo = getattr(store, "_contact_profile_repo", None) if store else None
    if repo is None:
        return None
    row = repo.get(sender_id, sender_name, platform=platform)
    if not row:
        return None
    return ContactProfile.from_params(
        row,
        source=row.get("source", "cached"),
        updated_at=row.get("updated_at", ""),
    )


def _save_profile(agent, sender_id: str, sender_name: str, platform: str,
                  profile: ContactProfile) -> bool:
    store = getattr(agent, "store", None)
    repo = getattr(store, "_contact_profile_repo", None) if store else None
    if repo is None:
        return False
    return repo.upsert(
        sender_id=sender_id, sender_name=sender_name,
        params=profile.to_params(), source=profile.source, platform=platform,
    )


def inject_contact_profile(
    *,
    query: str,
    system_content: str,
    agent,
    sender_id: str = "",
    sender_name: str = "",
) -> tuple[str, ContactProfileInjectResult]:
    """主入口：注入对方基础档案，返回 (新 system_content, result)。

    查询策略（避免每轮 CLI 开销）：
    1. 本地缓存命中且未过期 → 直接复用（仍注入）；
    2. 缓存无记录 → 首次获取，查通讯录后落库；
    3. 缓存存在但 updated_at 超过 PROFILE_RECHECK_DAYS 且有对话 → 周期校对，
       用通讯录最新值刷新已获取字段（职位/办公地点会变）；
    4. 查不到 → 本轮不注入（缺失字段由 prompt 按需提示补充）。

    注意：即便缓存命中也**始终注入**——这是「后续复用、避免重复询问」的核心。
    校对无论成功失败都会刷新 updated_at（否则每轮都会重查通讯录）。
    """
    platform = getattr(agent, "platform_id", "") or ""
    name = (sender_name or "").strip()
    sid = (sender_id or "").strip()

    profile = _load_cached(agent, sid, name, platform)
    fetched = False
    recheck = _needs_recheck(profile)

    # 首次获取 / 周期校对：有 sender_name + 通讯录适配器时触发一次查询
    if name and (profile is None or recheck):
        dws = getattr(agent, "dws", None) or getattr(agent, "im_adapter", None)
        lookup = getattr(dws, "contact_profile_lookup", None) if dws else None
        if callable(lookup):
            try:
                data = lookup(name)
            except (OSError, ValueError, TypeError, IMAdapterError) as e:
                # CLI 子进程/网络异常归一为 OSError；IMAdapterError 为 dws 自定义基类。
                # 防御：通讯录是增益项，任何查询失败都不影响主回复链路。
                logger.debug("[联系人档案] 通讯录查询异常，跳过: %s", e)
                data = {}
            fetched = bool(data)
            if data:
                fresh = normalize_dws_profile(data)
                if fresh.has_any:
                    if profile is None:
                        profile = fresh
                    else:
                        # 校对：通讯录权威值覆盖旧的已获取字段，缺失项保留
                        profile.merge(fresh, prefer_other=True)
                    _save_profile(agent, sid, name, platform, profile)
                elif recheck and profile is not None:
                    # 查无此人但档案仍在：刷新时间戳，避免每轮重查
                    _save_profile(agent, sid, name, platform, profile)
            elif recheck and profile is not None:
                # 查询失败也刷新时间戳（下一轮 30 天后再试），防止每轮 CLI
                _save_profile(agent, sid, name, platform, profile)

    if profile is None or not profile.has_any:
        reason = "no-sender" if not (name or sid) else ("not-found" if fetched else "cached")
        return system_content, ContactProfileInjectResult(
            injected=False, fetched=fetched, skipped_reason=reason,
        )

    block = profile.context_block()
    if not block:
        return system_content, ContactProfileInjectResult(
            injected=False, profile=profile, fetched=fetched, skipped_reason="empty-block",
        )
    # 动态段配额：单字段已由 _safe_value 限长，这里兜底整块体积。
    block = cap_text_by_lines(block, PROFILE_MAX_CHARS)

    logger.info(
        "[联系人档案] 注入成功: platform=%s fields=%d fetched=%s",
        platform, len([v for v in profile.to_params().values() if v]), fetched,
    )
    return system_content + block, ContactProfileInjectResult(
        injected=True, profile=profile, fetched=fetched, block=block,
    )


def merge_conversation_fields(
    *,
    agent,
    sender_id: str = "",
    sender_name: str = "",
    extracted: dict,
) -> bool:
    """把对话抽取到的基础字段增量合并进档案（只填空缺，不覆盖通讯录权威值）。

    Returns: 是否实际写入。
    """
    if not extracted:
        return False
    platform = getattr(agent, "platform_id", "") or ""
    incoming = ContactProfile.from_params(extracted, source="conversation")
    if not incoming.has_any:
        return False

    cached = _load_cached(agent, (sender_id or "").strip(), (sender_name or "").strip(), platform)
    profile = cached or ContactProfile()
    if not profile.merge(incoming):
        # 无新字段：若是全新档案且 incoming 有值，仍需落库
        if cached is not None:
            return False
    profile.source = "conversation" if cached is None else (cached.source or "conversation")
    return _save_profile(agent, sender_id, sender_name, platform, profile)
