"""Group-scoped UID association and atomic updates over the shared SQLite connection."""

from __future__ import annotations

import json
import math
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..plugin import db


@dataclass(frozen=True)
class GenshinBinding:
    group_id: int
    user_id: int
    uid: str
    binding_id: str
    bound_at: float
    snapshot: dict[str, Any]
    fetched_at: float
    next_fetch_at: float


def _binding(row) -> GenshinBinding | None:
    if row is None:
        return None
    return GenshinBinding(*row[:5], json.loads(row[5]), float(row[6]), float(row[7]))


class _Superseded(Exception):
    """Roll back a mutation when a scope was revoked before its commit."""


def _require_current(guard: Callable[[], bool]) -> None:
    if not guard():
        raise _Superseded


async def _consistent_read(sql: str, parameters: tuple):
    # The application shares one SQLite connection. A plain concurrent SELECT
    # can see another coroutine's uncommitted writes on that same connection.
    async with db.transaction() as connection:
        cursor = await connection.execute(sql, parameters)
        try:
            return await cursor.fetchone()
        finally:
            await cursor.close()


class GenshinRepository:
    async def get_binding(self, group_id: int, user_id: int) -> GenshinBinding | None:
        return _binding(await _consistent_read(
            """SELECT group_id, user_id, uid, binding_id, verified_at, snapshot_json, fetched_at, next_fetch_at
               FROM genshin_bindings WHERE group_id = ? AND user_id = ?""", (group_id, user_id)
        ))

    async def bind_uid(
        self, group_id: int, user_id: int, uid: str, *, clock: Callable[[], float],
        is_current: Callable[[], bool],
    ) -> GenshinBinding | None:
        try:
            return await self._bind_uid(group_id, user_id, uid, clock=clock, is_current=is_current)
        except _Superseded:
            return None

    async def _bind_uid(
        self, group_id: int, user_id: int, uid: str, *, clock: Callable[[], float],
        is_current: Callable[[], bool],
    ) -> GenshinBinding | None:
        async with db.transaction(immediate=True) as connection:
            _require_current(is_current)
            cursor = await connection.execute(
                """SELECT group_id, user_id, uid, binding_id, verified_at, snapshot_json, fetched_at, next_fetch_at
                   FROM genshin_bindings WHERE group_id = ? AND user_id = ?""", (group_id, user_id),
            )
            existing = _binding(await cursor.fetchone())
            await cursor.close()
            if existing and existing.uid == uid:
                _require_current(is_current)
                return existing
            cursor = await connection.execute(
                """SELECT MAX(created_at) FROM community_media_usage
                   WHERE group_id = ? AND actor_user_id = ? AND action_type = 'genshin_bind'""",
                (group_id, user_id),
            )
            row = await cursor.fetchone()
            await cursor.close()
            now = clock()
            if row and row[0] is not None and now - float(row[0]) < 15:
                return None
            binding_id = uuid.uuid4().hex
            # Retain the v17 physical column for database rollback compatibility.
            # It stores association time now; public objects/exports say bound_at.
            await connection.execute(
                """INSERT INTO genshin_bindings
                   (group_id, user_id, uid, binding_id, verified_at, snapshot_json, fetched_at, next_fetch_at)
                   VALUES (?, ?, ?, ?, ?, '{}', 0, 0)
                   ON CONFLICT(group_id, user_id) DO UPDATE SET
                   uid=excluded.uid, binding_id=excluded.binding_id, verified_at=excluded.verified_at,
                   snapshot_json='{}', fetched_at=0, next_fetch_at=0""",
                (group_id, user_id, uid, binding_id, now),
            )
            await connection.execute(
                """INSERT INTO community_media_usage(group_id, action_type, actor_user_id, created_at)
                   VALUES (?, 'genshin_bind', ?, ?)""", (group_id, user_id, now),
            )
            await connection.execute("DELETE FROM community_media_usage WHERE created_at < ?", (now - 7 * 86400,))
            _require_current(is_current)
        return GenshinBinding(group_id, user_id, uid, binding_id, now, {}, 0, 0)

    async def update_snapshot(
        self, binding: GenshinBinding, snapshot: dict, *, now: float, next_fetch_at: float,
        is_current: Callable[[], bool] = lambda: True,
    ) -> bool:
        try:
            return await self._update_snapshot(
                binding, snapshot, now=now, next_fetch_at=next_fetch_at, is_current=is_current,
            )
        except _Superseded:
            return False

    async def _update_snapshot(
        self, binding: GenshinBinding, snapshot: dict, *, now: float, next_fetch_at: float,
        is_current: Callable[[], bool],
    ) -> bool:
        # An in-flight HTTP request can finish after unbind, privacy deletion or
        # a replacement UID. Only the exact original binding may be updated.
        async with db.transaction(immediate=True) as connection:
            if not is_current():
                return False
            cursor = await connection.execute(
                """UPDATE genshin_bindings SET snapshot_json = ?, fetched_at = ?, next_fetch_at = ?
                   WHERE group_id = ? AND user_id = ? AND binding_id = ?""",
                (json.dumps(snapshot, ensure_ascii=False, allow_nan=False), now, next_fetch_at,
                 binding.group_id, binding.user_id, binding.binding_id),
            )
            changed = cursor.rowcount > 0
            await cursor.close()
            _require_current(is_current)
        return changed

    async def clear_user_data(self, group_id: int, user_id: int) -> set[str]:
        uids: set[str] = set()
        async with db.transaction(immediate=True) as connection:
            for table in ("genshin_bindings", "genshin_binding_challenges"):
                cursor = await connection.execute(
                    f"DELETE FROM {table} WHERE group_id = ? AND user_id = ? RETURNING uid", (group_id, user_id),
                )
                uids.update(str(row[0]) for row in await cursor.fetchall())
                await cursor.close()
        return uids

    async def clear_snapshot(self, group_id: int, user_id: int) -> None:
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                """UPDATE genshin_bindings SET snapshot_json = '{}', fetched_at = 0
                   WHERE group_id = ? AND user_id = ?""", (group_id, user_id),
            )

    async def reserve_request(
        self, uid: str, group_id: int, user_id: int, *, clock: Callable[[], float], cooldown: int,
        group_daily_limit: int, user_daily_limit: int,
    ) -> tuple[str, int]:
        """Return a lease or wait seconds; serialize TTL and both rolling-day budgets."""
        async with db.transaction(immediate=True) as connection:
            now = clock()
            await connection.execute("DELETE FROM genshin_api_state WHERE updated_at < ?", (now - 2 * 86400,))
            cursor = await connection.execute("SELECT next_request_at FROM genshin_api_state WHERE uid = ?", (uid,))
            row = await cursor.fetchone()
            await cursor.close()
            if row and float(row[0]) > now:
                return "", max(1, math.ceil(float(row[0]) - now))
            cursor = await connection.execute(
                """SELECT MAX(CASE WHEN group_id = ? THEN created_at END),
                          SUM(CASE WHEN group_id = ? THEN 1 ELSE 0 END),
                          SUM(CASE WHEN actor_user_id = ? THEN 1 ELSE 0 END)
                   FROM community_media_usage WHERE action_type = 'genshin_network' AND created_at > ?""",
                (group_id, group_id, user_id, now - 86400),
            )
            usage = await cursor.fetchone()
            await cursor.close()
            if usage[0] is not None and now - float(usage[0]) < cooldown:
                return "", max(1, math.ceil(cooldown - (now - float(usage[0]))))
            if int(usage[1] or 0) >= group_daily_limit or int(usage[2] or 0) >= user_daily_limit:
                return "", 86400
            request_id = uuid.uuid4().hex
            await connection.execute(
                """INSERT INTO genshin_api_state(uid, request_id, next_request_at, updated_at)
                   VALUES (?, ?, ?, ?) ON CONFLICT(uid) DO UPDATE SET
                   request_id=excluded.request_id, next_request_at=excluded.next_request_at,
                   updated_at=excluded.updated_at""", (uid, request_id, now + 120, now),
            )
            await connection.execute(
                """INSERT INTO community_media_usage(group_id, action_type, actor_user_id, created_at)
                   VALUES (?, 'genshin_network', ?, ?)""", (group_id, user_id, now),
            )
            await connection.execute("DELETE FROM community_media_usage WHERE created_at < ?", (now - 7 * 86400,))
        return request_id, 0

    async def finish_request(self, uid: str, request_id: str, *, next_request_at: float, now: float) -> None:
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                """UPDATE genshin_api_state SET next_request_at = ?, updated_at = ?
                   WHERE uid = ? AND request_id = ?""", (next_request_at, now, uid, request_id),
            )
