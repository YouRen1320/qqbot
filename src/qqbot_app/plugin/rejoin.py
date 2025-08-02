"""被踢成员回群窗口。

群被爆破后，把观测到的受害者登记为 48 小时白名单：这些人重新申请加群时
自动同意（机器人需为群主/管理员）。登记落在 admin_log（tool=rejoin_victim），
重启后按时间窗重建，不依赖进程内存。

数据来源：admin_abuse 处置时传入的受害者名单。
"""

from __future__ import annotations

import asyncio
import time

from nonebot.adapters.onebot.v11 import Bot, GroupRequestEvent
from nonebot.log import logger

from . import db, outbound
from .delivery import build_safe_message

WINDOW_SEC = 48 * 3600
REGISTER_TOOL = "rejoin_victim"
APPROVED_TOOL = "rejoin_approved"

# gid -> {uid: 登记时间}
_victims: dict[int, dict[int, float]] = {}
_loaded = False
_load_lock = asyncio.Lock()


async def _ensure_loaded() -> None:
    global _loaded
    if _loaded:
        return
    async with _load_lock:
        if _loaded:
            return
        rows = await db.admin_actions_rows_since(REGISTER_TOOL, since_ts=time.time() - WINDOW_SEC)
        for args in rows:
            try:
                gid = int(args["group_id"])
                uid = int(args["target"])
                ts = float(args.get("registered_at") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            _victims.setdefault(gid, {})[uid] = ts
        _loaded = True


async def register_victims(group_id: int, victims: list[int], now: float | None = None) -> int:
    """登记受害者并持久化；返回新增数量。"""
    await _ensure_loaded()
    ts = now if now is not None else time.time()
    book = _victims.setdefault(int(group_id), {})
    added = 0
    self_qq = 0
    for uid in victims:
        uid = int(uid)
        if uid <= 0 or uid in book:
            continue
        book[uid] = ts
        added += 1
        asyncio.create_task(
            db.admin_log(
                int(group_id),
                self_qq,
                REGISTER_TOOL,
                {"target": uid, "group_id": int(group_id), "registered_at": ts},
                True,
                "",
            )
        )
    if added:
        logger.info(f"rejoin: 群 {group_id} 新登记 {added} 名受害者，{WINDOW_SEC // 3600}h 内申请自动通过")
    return added


def is_victim(group_id: int, user_id: int, now: float | None = None) -> bool:
    ts = _victims.get(int(group_id), {}).get(int(user_id))
    if ts is None:
        return False
    current = now if now is not None else time.time()
    return current - ts <= WINDOW_SEC


async def handle_group_add_request(bot: Bot, event: GroupRequestEvent) -> bool:
    """自动同意回群窗口内受害者的加群申请；返回 True 表示已处理。"""
    await _ensure_loaded()
    group_id = int(getattr(event, "group_id", 0) or 0)
    user_id = int(getattr(event, "user_id", 0) or 0)
    if not group_id or not user_id or not is_victim(group_id, user_id):
        return False
    try:
        await event.approve(bot)
    except Exception as exc:
        logger.warning(f"rejoin: 自动通过失败 gid={group_id} uid={user_id}: {exc}")
        return False
    logger.info(f"rejoin: 自动通过受害者回群 gid={group_id} uid={user_id}")
    try:
        await outbound.send_group(
            bot,
            group_id,
            build_safe_message(f"欢迎回来，QQ {user_id}（爆破事件受害者自动通过）。"),
            source="moderation.rejoin",
        )
    except Exception:
        pass
    asyncio.create_task(
        db.admin_log(
            group_id,
            int(bot.self_id),
            APPROVED_TOOL,
            {"target": user_id},
            True,
            "",
        )
    )
    return True


def _reset_for_test() -> None:
    global _loaded
    _victims.clear()
    _loaded = False
