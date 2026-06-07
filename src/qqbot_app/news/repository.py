"""Additive SQLite storage for frozen editions, bounded retries, and expiring worker leases."""

import json
import uuid
from datetime import datetime, timezone


async def ensure_schema() -> None:
    from ..plugin import db

    async with db.transaction() as connection:
        await connection.execute("""CREATE TABLE IF NOT EXISTS ai_news_editions (
            edition_key TEXT PRIMARY KEY, kind TEXT NOT NULL, window_start TEXT NOT NULL,
            window_end TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
            lease_until REAL NOT NULL DEFAULT 0, owner TEXT NOT NULL DEFAULT '',
            payload TEXT NOT NULL DEFAULT '', message TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '', published_at REAL NOT NULL DEFAULT 0,
            created_at REAL NOT NULL, updated_at REAL NOT NULL
        )""")
        await connection.execute("CREATE TABLE IF NOT EXISTS ai_news_control (name TEXT PRIMARY KEY, value TEXT NOT NULL)")


async def get(key: str) -> dict | None:
    from ..plugin import db

    row = await db.fetch_one("SELECT * FROM ai_news_editions WHERE edition_key=?", (key,))
    return dict(row) if row else None


async def claim(key: str, kind: str, start: datetime, end: datetime, now: float) -> str | None:
    from ..plugin import db

    token = uuid.uuid4().hex
    async with db.transaction(immediate=True) as connection:
        await connection.execute("""INSERT OR IGNORE INTO ai_news_editions
            (edition_key,kind,window_start,window_end,created_at,updated_at) VALUES (?,?,?,?,?,?)""",
            (key, kind, start.isoformat(), end.isoformat(), now, now))
        cursor = await connection.execute("""UPDATE ai_news_editions SET status='collecting',
            attempts=attempts+1, owner=?, lease_until=?, updated_at=?
            WHERE edition_key=? AND status!='ready' AND attempts<3 AND retry_at<=? AND lease_until<=?""",
            (token, now + 600, now, key, now, now))
        return token if cursor.rowcount else None


async def save_ready(key: str, owner: str, payload: dict, message: str, now: float) -> None:
    from ..plugin import db

    async with db.transaction() as connection:
        cursor = await connection.execute("""UPDATE ai_news_editions SET status='ready',payload=?,message=?,
            error='',lease_until=0,updated_at=? WHERE edition_key=? AND owner=? AND status='collecting'""",
            (json.dumps(payload, ensure_ascii=False), message, now, key, owner))
        if cursor.rowcount != 1:
            raise RuntimeError("news_edition_lease_lost")


async def fail(key: str, owner: str, error: str, now: float) -> None:
    from ..plugin import db

    async with db.transaction() as connection:
        await connection.execute("""UPDATE ai_news_editions SET status='failed',error=?,
            retry_at=?,lease_until=0,updated_at=? WHERE edition_key=? AND owner=? AND status='collecting'""",
            (error[:100], now + 600, now, key, owner))


async def history(now: float) -> list[dict]:
    from ..plugin import db

    rows = await db.fetch_all("""SELECT payload FROM ai_news_editions
        WHERE kind='daily' AND published_at>0 AND published_at>=? ORDER BY published_at""", (now - 7 * 86400,))
    return [item for row in rows for item in json.loads(row["payload"])["items"]]


async def mark_published(key: str, now: float) -> None:
    from ..plugin import db

    async with db.transaction() as connection:
        await connection.execute("UPDATE ai_news_editions SET published_at=? WHERE edition_key=? AND published_at=0", (now, key))


async def cleanup(now: float) -> None:
    from ..plugin import db

    async with db.transaction() as connection:
        await connection.execute("DELETE FROM ai_news_editions WHERE updated_at<? AND lease_until<?", (now - 30 * 86400, now))
        oldest = datetime.fromtimestamp(now - 31 * 86400, timezone.utc).date().isoformat()
        for prefix in ("delivery-note:", "delivery-outcome:"):
            await connection.execute("DELETE FROM ai_news_control WHERE name LIKE ? AND name<?",
                                     (prefix + "%", prefix + oldest))


async def is_paused() -> bool:
    from ..plugin import db

    row = await db.fetch_one("SELECT value FROM ai_news_control WHERE name='paused'")
    return bool(row and row["value"] == "true")


async def set_paused(paused: bool) -> None:
    from ..plugin import db

    async with db.transaction() as connection:
        await connection.execute("INSERT OR REPLACE INTO ai_news_control VALUES ('paused', ?)", ("true" if paused else "false",))


async def record_delivery_note(day: str, group_id: int, reason: str) -> None:
    """Persist a non-secret skip/failure reason without claiming a remote send."""
    from ..plugin import db

    async with db.transaction() as connection:
        await connection.execute("INSERT OR REPLACE INTO ai_news_control VALUES (?, ?)",
                                 (f"delivery-note:{day}:{group_id}", reason[:120]))


async def get_delivery_note(day: str, group_id: int) -> str:
    from ..plugin import db

    row = await db.fetch_one("SELECT value FROM ai_news_control WHERE name=?", (f"delivery-note:{day}:{group_id}",))
    return row["value"] if row else ""


async def save_delivery_audit(day: str, summary: dict) -> bool:
    """An immutable daily result makes repeated scheduler ticks harmless."""
    from ..plugin import db

    async with db.transaction() as connection:
        cursor = await connection.execute("INSERT OR IGNORE INTO ai_news_control VALUES (?, ?)",
                                          (f"delivery-outcome:{day}", json.dumps(summary, ensure_ascii=False)))
        return cursor.rowcount == 1


async def get_delivery_audit(day: str) -> dict | None:
    from ..plugin import db

    row = await db.fetch_one("SELECT value FROM ai_news_control WHERE name=?", (f"delivery-outcome:{day}",))
    return json.loads(row["value"]) if row else None


async def latest_delivery_audit() -> dict | None:
    from ..plugin import db

    row = await db.fetch_one("SELECT value FROM ai_news_control WHERE name LIKE 'delivery-outcome:%' ORDER BY name DESC LIMIT 1")
    return json.loads(row["value"]) if row else None
