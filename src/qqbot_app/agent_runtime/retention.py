"""Bound raw checkpoint retention in the dedicated single-instance SQLite store."""

from __future__ import annotations

import time
from typing import Any


async def _ensure_index(saver: Any) -> None:
    await saver.conn.execute(
        "CREATE TABLE IF NOT EXISTS qqbot_task_retention ("
        "task_id TEXT PRIMARY KEY, touched_at REAL NOT NULL, terminal_status TEXT NOT NULL DEFAULT '', "
        "group_id INTEGER NOT NULL DEFAULT 0, user_id INTEGER NOT NULL DEFAULT 0)"
    )
    cursor = await saver.conn.execute("PRAGMA table_info(qqbot_task_retention)")
    columns = {row[1] for row in await cursor.fetchall()}
    await cursor.close()
    if "terminal_status" not in columns:
        await saver.conn.execute("ALTER TABLE qqbot_task_retention ADD COLUMN terminal_status TEXT NOT NULL DEFAULT ''")
    for name in ("group_id", "user_id"):
        if name not in columns:
            await saver.conn.execute(f"ALTER TABLE qqbot_task_retention ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
    await saver.conn.execute("CREATE INDEX IF NOT EXISTS idx_qqbot_task_group ON qqbot_task_retention(group_id)")


async def register_task(saver: Any, task_id: str, group_id: int, user_id: int) -> None:
    """Record task metadata only; other checkpoint providers own their retention."""
    if saver is None or not hasattr(saver, "conn") or not hasattr(saver, "lock"):
        return
    await saver.setup()
    async with saver.lock:
        await _ensure_index(saver)
        await saver.conn.execute(
            "INSERT INTO qqbot_task_retention(task_id, touched_at, group_id, user_id) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(task_id) DO UPDATE SET touched_at = excluded.touched_at, "
            "group_id = excluded.group_id, user_id = excluded.user_id",
            (task_id, time.time(), group_id, user_id),
        )
        await saver.conn.commit()


async def terminal_status(saver: Any, task_id: str, *, write: str = "") -> str:
    """Cancellation/delivery tombstones survive a failed graph-state update."""
    if saver is None or not hasattr(saver, "conn") or not hasattr(saver, "lock"):
        return ""
    await saver.setup()
    async with saver.lock:
        await _ensure_index(saver)
        if write:
            await saver.conn.execute(
                "INSERT INTO qqbot_task_retention(task_id, touched_at, terminal_status) VALUES (?, ?, ?) "
                "ON CONFLICT(task_id) DO UPDATE SET touched_at = excluded.touched_at, "
                "terminal_status = excluded.terminal_status",
                (task_id, time.time(), write),
            )
            await saver.conn.commit()
        cursor = await saver.conn.execute("SELECT terminal_status FROM qqbot_task_retention WHERE task_id = ?", (task_id,))
        row = await cursor.fetchone()
        await cursor.close()
        return str(row[0]) if row else ""


async def prune_tasks(
    saver: Any, *, active_ids: set[str], max_age_seconds: float, max_tasks: int, now: float | None,
) -> int:
    if max_age_seconds <= 0 or max_tasks < 1:
        raise ValueError("Checkpoint retention budgets must be positive")
    if saver is None or not hasattr(saver, "conn") or not hasattr(saver, "lock"):
        return 0
    await saver.setup()
    async with saver.lock:
        await _ensure_index(saver)
        cursor = await saver.conn.execute(
            "SELECT task_id, touched_at FROM qqbot_task_retention ORDER BY touched_at DESC, task_id DESC"
        )
        rows = await cursor.fetchall()
        await cursor.close()
        cutoff = (time.time() if now is None else now) - max_age_seconds
        expired = [
            task_id for index, (task_id, touched_at) in enumerate(rows)
            if task_id not in active_ids and (index >= max_tasks or touched_at < cutoff)
        ]
        # Delete both snapshots and pending writes; retaining writes alone retains source text too.
        await saver.conn.executemany(
            "DELETE FROM checkpoints WHERE thread_id = ?", [(f"qqbot-task:{task_id}",) for task_id in expired]
        )
        await saver.conn.executemany(
            "DELETE FROM writes WHERE thread_id = ?", [(f"qqbot-task:{task_id}",) for task_id in expired]
        )
        await saver.conn.executemany("DELETE FROM qqbot_task_retention WHERE task_id = ?", [(value,) for value in expired])
        await saver.conn.commit()
        return len(expired)


async def purge_group_tasks(saver: Any, group_id: int) -> int:
    """Delete derived group state only; caller must cancel and await all its writers.

    No graph/runtime initialization is required, so privacy cleanup works when
    the feature is disabled. Unscoped legacy task rows are cleared conservatively
    too: they cannot prove that their private checkpoint belongs to another group.
    """
    if group_id <= 0:
        raise ValueError("Privacy cleanup requires a group ID")
    if saver is None or not hasattr(saver, "conn") or not hasattr(saver, "lock"):
        return 0
    await saver.setup()
    async with saver.lock:
        await _ensure_index(saver)
        cursor = await saver.conn.execute(
            "SELECT task_id FROM qqbot_task_retention WHERE group_id IN (?, 0)", (group_id,)
        )
        task_ids = [row[0] for row in await cursor.fetchall()]
        await cursor.close()
        await saver.conn.executemany(
            "DELETE FROM checkpoints WHERE thread_id = ?", [(f"qqbot-task:{task_id}",) for task_id in task_ids]
        )
        await saver.conn.executemany(
            "DELETE FROM writes WHERE thread_id = ?", [(f"qqbot-task:{task_id}",) for task_id in task_ids]
        )
        await saver.conn.executemany("DELETE FROM qqbot_task_retention WHERE task_id = ?", [(value,) for value in task_ids])
        await saver.conn.commit()
        return len(task_ids)
