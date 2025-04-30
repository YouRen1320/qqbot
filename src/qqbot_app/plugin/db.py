"""
SQLite 持久化 + 长记忆检索 —— 落盘历史 + FTS5 全文召回
- 用 aiosqlite，异步、轻
- history 保留最近 N 条/群；dialogue 归档与当前会话上下文分离
- 表设计：history(group_id, user_id, role, content, ts)
  - user_id=0 表示老数据没记录的（兼容首次迁移）
- FTS5 虚拟表 history_fts 跟 history 同步（trigram 分词，中文友好）
  - search_relevant() 按 query 召回 top-K 跨用户历史 → 作为"长记忆"喂给 AI
- 路径由 QQBOT_DB_PATH 配置；默认 ./data/qqbot.db
"""

import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

import aiosqlite
from nonebot.log import logger

from ..config import get_settings
from . import state

_SETTINGS = get_settings()
_PERSIST_HISTORY = _SETTINGS.features.persistent_history
DB_PATH = _SETTINGS.db_path
TRIM_KEEP = _SETTINGS.history_keep_per_group
LONG_MEM_TOP_K = 3  # FTS 召回的"长记忆"条数
LONG_MEM_EXCLUDE_RECENT_SEC = 60.0  # 排除最近 N 秒内的命中（避免召回刚说的）
USAGE_LOG_KEEP_DAYS = _SETTINGS.usage_log_keep_days

_db: aiosqlite.Connection | None = None
_fts_available = False
_write_lock = asyncio.Lock()

# ── fire-and-forget 任务追踪 ──────────────────────────────────────
# 防止 asyncio.create_task 的协程被 GC 回收（Python asyncio 已知陷阱）
_background_tasks: set[asyncio.Task] = set()


def fire_and_forget(coro, *, name: str = "") -> None:
    """提交后台任务并自动追踪，防止 GC 和异常静默。

    用法: db.fire_and_forget(db.admin_log(...), name="admin_log")
    替代: asyncio.create_task(db.admin_log(...))
    """
    task = asyncio.create_task(coro, name=name)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)

    def _log_exc(t: asyncio.Task) -> None:
        if t.cancelled():
            return
        exc = t.exception()
        if exc:
            logger.error(f"后台任务 {t.get_name() or 'unnamed'} 失败: {exc!r}")

    task.add_done_callback(_log_exc)


async def close() -> None:
    """Close the shared connection during an orderly application shutdown."""
    global _db, _fts_available
    if _db is not None:
        await _db.close()
        _db = None
    _fts_available = False


@asynccontextmanager
async def transaction(*, immediate: bool = False) -> AsyncIterator[aiosqlite.Connection]:
    """Serialize writes on the shared connection and own commit/rollback boundaries."""
    if _db is None:
        raise RuntimeError("SQLite is not initialized")
    async with _write_lock:
        await _db.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        try:
            yield _db
        except BaseException:
            await _db.rollback()
            raise
        else:
            await _db.commit()


async def fetch_one(sql: str, params: tuple = ()) -> aiosqlite.Row | None:
    """Run a parameterized repository read without exposing the connection object."""
    if _db is None:
        raise RuntimeError("SQLite is not initialized")
    cursor = await _db.execute(sql, params)
    try:
        return await cursor.fetchone()
    finally:
        await cursor.close()


async def fetch_all(sql: str, params: tuple = ()) -> list[aiosqlite.Row]:
    """Run a parameterized repository list query."""
    if _db is None:
        raise RuntimeError("SQLite is not initialized")
    cursor = await _db.execute(sql, params)
    try:
        return list(await cursor.fetchall())
    finally:
        await cursor.close()


async def backup_to(destination: str | Path) -> None:
    """Create a consistent online SQLite backup using SQLite's backup API."""
    if _db is None:
        raise RuntimeError("SQLite is not initialized")
    path = Path(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    async with _write_lock:
        target = await aiosqlite.connect(path)
        try:
            await _db.backup(target)
        finally:
            await target.close()


async def init() -> None:
    global _db, _fts_available

    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    _db = await aiosqlite.connect(DB_PATH)
    _db.row_factory = aiosqlite.Row
    await _db.execute("PRAGMA foreign_keys = ON")
    await _db.execute("PRAGMA busy_timeout = 5000")
    try:
        await _db.execute("PRAGMA journal_mode = WAL")
    except Exception as exc:
        logger.warning(f"SQLite WAL 启用失败，继续使用当前 journal mode: {type(exc).__name__}")
    await _db.execute(
        """
        CREATE TABLE IF NOT EXISTS history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            ts REAL NOT NULL
        )
        """
    )
    # 旧库无 user_id 列时补一下
    cursor = await _db.execute("PRAGMA table_info(history)")
    cols = {row[1] for row in await cursor.fetchall()}
    await cursor.close()
    if "user_id" not in cols:
        await _db.execute("ALTER TABLE history ADD COLUMN user_id INTEGER NOT NULL DEFAULT 0")
        logger.info("history 表已升级，新增 user_id 列（旧数据置 0）")
    await _db.execute("CREATE INDEX IF NOT EXISTS idx_hist_gid_ts ON history(group_id, ts)")
    await _db.execute("CREATE INDEX IF NOT EXISTS idx_hist_gid_uid_ts ON history(group_id, user_id, ts)")

    # V2 conversation state deliberately separates raw group history from turns
    # actually addressed to the persona. The legacy history table remains the
    # group transcript/archive and is never warm-loaded into model dialogue.
    await _db.execute(
        """
        CREATE TABLE IF NOT EXISTS dialogue_turns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            thread_id TEXT NOT NULL,
            group_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
            content TEXT NOT NULL,
            source_message_id INTEGER NOT NULL DEFAULT 0,
            ts REAL NOT NULL
        )
        """
    )
    # Old assistant rows have no reliable receipt link. Keep them as an archive,
    # rather than guessing that they were delivered and restoring them as context.
    cursor = await _db.execute("PRAGMA table_info(dialogue_turns)")
    dialogue_columns = {row[1] for row in await cursor.fetchall()}
    await cursor.close()
    for name, definition in (
        ("exchange_id", "TEXT NOT NULL DEFAULT ''"),
        ("delivery_status", "TEXT NOT NULL DEFAULT 'legacy_unknown'"),
        ("addressing", "TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in dialogue_columns:
            await _db.execute(f"ALTER TABLE dialogue_turns ADD COLUMN {name} {definition}")
    await _db.execute(
        "CREATE INDEX IF NOT EXISTS idx_dialogue_gid_uid_ts ON dialogue_turns(group_id, user_id, ts)"
    )
    await _db.execute(
        "CREATE INDEX IF NOT EXISTS idx_dialogue_thread_ts ON dialogue_turns(group_id, user_id, thread_id, ts)"
    )
    # Closing a conversation is durable metadata, not a deletion of its archive.
    await _db.execute(
        """
        CREATE TABLE IF NOT EXISTS chat_thread_closures (
            thread_id TEXT NOT NULL,
            group_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            closed_at REAL NOT NULL,
            PRIMARY KEY(thread_id, group_id, user_id)
        )
        """
    )
    await _db.execute(
        "CREATE INDEX IF NOT EXISTS idx_chat_thread_close_user ON chat_thread_closures(group_id, user_id, closed_at)"
    )
    # This incremental table links one generated reply to its eventual receipt;
    # it is distinct from the content-free, shared outbound transport ledger.
    await _db.execute(
        """
        CREATE TABLE IF NOT EXISTS chat_exchanges (
            exchange_id TEXT PRIMARY KEY,
            group_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            source_message_id INTEGER NOT NULL DEFAULT 0,
            thread_id TEXT NOT NULL,
            addressing TEXT NOT NULL DEFAULT '',
            mode TEXT NOT NULL DEFAULT '',
            reply_text TEXT NOT NULL DEFAULT '',
            delivery_key TEXT NOT NULL DEFAULT '',
            reply_message_id INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL CHECK(status IN (
                'generated', 'sent', 'uncertain', 'blocked', 'failed', 'interrupted'
            )),
            guard_reason TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    await _db.execute(
        "CREATE INDEX IF NOT EXISTS idx_chat_exchange_delivery ON chat_exchanges(delivery_key)"
    )
    await _db.execute(
        "CREATE INDEX IF NOT EXISTS idx_chat_exchange_group_time ON chat_exchanges(group_id, created_at)"
    )
    # A generated reply without a final receipt is not evidence of delivery.
    # Restart never replays it or invents a sent result from an old text match.
    await _db.execute(
        "UPDATE chat_exchanges SET status = 'interrupted', updated_at = ? WHERE status = 'generated'",
        (time.time(),),
    )
    await _db.execute(
        """
        CREATE TABLE IF NOT EXISTS global_users (
            user_id INTEGER PRIMARY KEY,
            last_nick TEXT NOT NULL DEFAULT '',
            message_count INTEGER NOT NULL DEFAULT 0,
            first_seen_ts REAL NOT NULL,
            last_seen_ts REAL NOT NULL
        )
        """
    )
    await _db.execute(
        """
        CREATE TABLE IF NOT EXISTS group_relationships (
            group_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            last_nick TEXT NOT NULL DEFAULT '',
            message_count INTEGER NOT NULL DEFAULT 0,
            first_seen_ts REAL NOT NULL,
            last_seen_ts REAL NOT NULL,
            PRIMARY KEY(group_id, user_id),
            FOREIGN KEY(user_id) REFERENCES global_users(user_id) ON DELETE CASCADE
        )
        """
    )
    await _db.execute(
        "CREATE INDEX IF NOT EXISTS idx_relationship_uid ON group_relationships(user_id, last_seen_ts)"
    )
    # One-time safe migration: carry over only QQ identity, last nickname, and
    # familiarity counts. Raw legacy messages never become V2 dialogue turns.
    social_count = await _db.execute("SELECT COUNT(*) FROM global_users")
    social_row = await social_count.fetchone()
    await social_count.close()
    if int((social_row or [0])[0] or 0) == 0:
        await _db.execute(
            """
            INSERT INTO global_users(
                user_id, last_nick, message_count, first_seen_ts, last_seen_ts
            )
            SELECT h.user_id,
                   COALESCE((
                       SELECT CASE
                           WHEN h2.content LIKE '[%]: %'
                           THEN substr(h2.content, 2, instr(h2.content, ']: ') - 2)
                           ELSE '' END
                       FROM history h2
                       WHERE h2.user_id = h.user_id AND h2.role = 'user'
                       ORDER BY h2.ts DESC LIMIT 1
                   ), ''),
                   COUNT(*), MIN(h.ts), MAX(h.ts)
            FROM history h
            WHERE h.role = 'user' AND h.user_id > 0
            GROUP BY h.user_id
            """
        )
        await _db.execute(
            """
            INSERT INTO group_relationships(
                group_id, user_id, last_nick, message_count, first_seen_ts, last_seen_ts
            )
            SELECT h.group_id, h.user_id,
                   COALESCE((
                       SELECT CASE
                           WHEN h2.content LIKE '[%]: %'
                           THEN substr(h2.content, 2, instr(h2.content, ']: ') - 2)
                           ELSE '' END
                       FROM history h2
                       WHERE h2.group_id = h.group_id
                         AND h2.user_id = h.user_id
                         AND h2.role = 'user'
                       ORDER BY h2.ts DESC LIMIT 1
                   ), ''),
                   COUNT(*), MIN(h.ts), MAX(h.ts)
            FROM history h
            WHERE h.role = 'user' AND h.user_id > 0
            GROUP BY h.group_id, h.user_id
            """
        )
        logger.info("V2 社交身份已从旧历史安全迁移（未迁移聊天正文）")

    # agent 管理操作日志(谁/什么时候/调了什么工具/参数/成功失败)
    # Used for post-event auditing and investigation of unexpected tool calls.
    await _db.execute(
        """
        CREATE TABLE IF NOT EXISTS admin_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER NOT NULL,
            actor_qq INTEGER NOT NULL DEFAULT 0,
            tool TEXT NOT NULL,
            args TEXT NOT NULL DEFAULT '{}',
            success INTEGER NOT NULL DEFAULT 0,
            msg TEXT NOT NULL DEFAULT '',
            ts REAL NOT NULL
        )
        """
    )
    await _db.execute("CREATE INDEX IF NOT EXISTS idx_admin_log_gid_ts ON admin_log(group_id, ts)")
    await _db.execute("CREATE INDEX IF NOT EXISTS idx_admin_log_tool_ts ON admin_log(tool, ts)")

    # AI 维修工操作日志(诊断 / 修复 / 巡逻 / 回滚)
    await _db.execute(
        """
        CREATE TABLE IF NOT EXISTS maintain_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            hint TEXT NOT NULL DEFAULT '',
            verdict TEXT NOT NULL DEFAULT '',
            cost_usd REAL NOT NULL DEFAULT 0,
            details TEXT NOT NULL DEFAULT '',
            ts REAL NOT NULL
        )
        """
    )
    await _db.execute("CREATE INDEX IF NOT EXISTS idx_maintain_log_ts ON maintain_log(ts)")
    await _db.execute("CREATE INDEX IF NOT EXISTS idx_maintain_log_kind ON maintain_log(kind, ts)")

    # token 用量日志（用于 admin /cost 查每日花销）
    await _db.execute(
        """
        CREATE TABLE IF NOT EXISTS usage_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER NOT NULL DEFAULT 0,
            profile TEXT NOT NULL,
            model TEXT NOT NULL,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            total_tokens INTEGER NOT NULL DEFAULT 0,
            ts REAL NOT NULL
        )
        """
    )
    await _db.execute("CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage_log(ts)")
    await _db.execute("CREATE INDEX IF NOT EXISTS idx_usage_gid_ts ON usage_log(group_id, ts)")

    # 点歌记录（用于点歌榜统计）
    await _db.execute(
        """
        CREATE TABLE IF NOT EXISTS music_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            song_name TEXT NOT NULL,
            singer TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '',
            ts REAL NOT NULL
        )
        """
    )
    await _db.execute("CREATE INDEX IF NOT EXISTS idx_music_gid_ts ON music_requests(group_id, ts)")

    # One row per logical model request.  This ledger deliberately excludes
    # prompts, replies, user IDs, provider URLs, and credentials.
    await _db.execute(
        """
        CREATE TABLE IF NOT EXISTS ai_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id TEXT NOT NULL UNIQUE,
            group_id INTEGER NOT NULL DEFAULT 0,
            route_mode TEXT NOT NULL,
            requested_profile TEXT NOT NULL,
            final_profile TEXT NOT NULL DEFAULT '',
            final_model TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL
                CHECK(status IN ('success', 'failed', 'timeout', 'cancelled')),
            latency_ms INTEGER NOT NULL DEFAULT 0,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            fallback_count INTEGER NOT NULL DEFAULT 0,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            total_tokens INTEGER NOT NULL DEFAULT 0,
            error_type TEXT NOT NULL DEFAULT '',
            ts REAL NOT NULL
        )
        """
    )
    await _db.execute("CREATE INDEX IF NOT EXISTS idx_ai_requests_ts ON ai_requests(ts)")
    await _db.execute(
        "CREATE INDEX IF NOT EXISTS idx_ai_requests_mode_ts ON ai_requests(route_mode, ts)"
    )

    # 成员长期记忆：只存说话人本人的稳定信息，按 (group_id, user_id) 隔离。
    await _db.execute(
        """
        CREATE TABLE IF NOT EXISTS member_memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'extracted' CHECK(source IN ('command', 'extracted')),
            created_ts REAL NOT NULL,
            updated_ts REAL NOT NULL
        )
        """
    )
    await _db.execute(
        "CREATE INDEX IF NOT EXISTS idx_member_memories_scope ON member_memories(group_id, user_id, updated_ts)"
    )

    # 群级共同记忆：群事件/梗/约定，注入给本群所有人；admin 行只能由管理员指令增删。
    await _db.execute(
        """
        CREATE TABLE IF NOT EXISTS group_memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'extracted' CHECK(source IN ('admin', 'extracted')),
            created_ts REAL NOT NULL,
            updated_ts REAL NOT NULL
        )
        """
    )
    await _db.execute(
        "CREATE INDEX IF NOT EXISTS idx_group_memories_scope ON group_memories(group_id, updated_ts)"
    )

    # Every outbound message is claimed before transport.  The ledger stores only
    # routing metadata and a payload digest, never private message content.
    await _db.execute(
        """
        CREATE TABLE IF NOT EXISTS outbound_deliveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            delivery_key TEXT NOT NULL UNIQUE,
            channel TEXT NOT NULL CHECK(channel IN ('group', 'private')),
            target_id INTEGER NOT NULL,
            source TEXT NOT NULL,
            payload_sha256 TEXT NOT NULL,
            status TEXT NOT NULL
                CHECK(status IN ('sending', 'sent', 'uncertain', 'failed', 'blocked')),
            attempt_count INTEGER NOT NULL DEFAULT 1,
            message_id INTEGER NOT NULL DEFAULT 0,
            error_type TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    await _db.execute(
        "CREATE INDEX IF NOT EXISTS idx_outbound_deliveries_status_time "
        "ON outbound_deliveries(status, updated_at)"
    )
    # A process exit while the adapter call was in flight is inherently ambiguous.
    # Never turn that ambiguity into an automatic duplicate after restart.
    await _db.execute(
        """
        UPDATE outbound_deliveries
        SET status = 'uncertain', error_type = 'process_restarted', updated_at = ?
        WHERE status = 'sending'
        """,
        (time.time(),),
    )

    _fts_available = False
    if _PERSIST_HISTORY:
        try:
            # FTS is optional even when history persistence is enabled; base history must still work.
            await _db.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS history_fts USING fts5(
                    content,
                    content='history',
                    content_rowid='id',
                    tokenize='trigram'
                )
                """
            )
            await _db.executescript(
                """
                CREATE TRIGGER IF NOT EXISTS history_ai_fts AFTER INSERT ON history BEGIN
                    INSERT INTO history_fts(rowid, content) VALUES (new.id, new.content);
                END;
                CREATE TRIGGER IF NOT EXISTS history_ad_fts AFTER DELETE ON history BEGIN
                    INSERT INTO history_fts(history_fts, rowid, content) VALUES('delete', old.id, old.content);
                END;
                CREATE TRIGGER IF NOT EXISTS history_au_fts AFTER UPDATE ON history BEGIN
                    INSERT INTO history_fts(history_fts, rowid, content) VALUES('delete', old.id, old.content);
                    INSERT INTO history_fts(rowid, content) VALUES (new.id, new.content);
                END;
                """
            )
            await _db.execute("INSERT INTO history_fts(history_fts) VALUES('rebuild')")
            _fts_available = True
        except Exception as e:
            logger.warning(f"FTS5/trigram 不可用，历史仍会保存但搜索功能关闭: {e}")

    await _db.commit()
    search_status = "enabled" if _fts_available else "disabled"
    logger.info(f"SQLite 初始化完成 path={DB_PATH} history_search={search_status}")


async def append(group_id: int, user_id: int, role: str, content: str, ts: float) -> None:
    if not _PERSIST_HISTORY:
        return
    if _db is None:
        return
    try:
        async with _write_lock:
            await _db.execute(
                "INSERT INTO history(group_id, user_id, role, content, ts) VALUES (?, ?, ?, ?, ?)",
                (group_id, user_id, role, content, ts),
            )
            await _db.commit()
    except Exception as e:
        logger.warning(f"history append 失败: {e}")


async def close_dialogue_thread(thread_id: str, group_id: int, user_id: int, ts: float) -> None:
    """Persist a stop without removing turns or storing additional chat text."""
    if _db is None or not thread_id:
        return
    async with transaction() as connection:
        await connection.execute(
            """
            INSERT INTO chat_thread_closures(thread_id, group_id, user_id, closed_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(thread_id, group_id, user_id) DO UPDATE
            SET closed_at = MAX(chat_thread_closures.closed_at, excluded.closed_at)
            """,
            (thread_id, group_id, user_id, ts),
        )


async def record_chat_exchange(
    *,
    exchange_id: str,
    group_id: int,
    user_id: int,
    source_message_id: int,
    thread_id: str,
    addressing: str,
    mode: str,
    reply_text: str,
    delivery_key: str,
    reply_message_id: int = 0,
    status: str = "generated",
    guard_reason: str = "",
    created_at: float | None = None,
    updated_at: float | None = None,
) -> None:
    """Persist a generation/receipt link only when chat-text persistence is enabled.

    Call once before transport and again with the actual child delivery key and
    receipt. UPSERT preserves the original creation time while replacing outcome
    fields; signed OneBot message IDs are identities, not positive counters.
    """
    if not _PERSIST_HISTORY or _db is None:
        return
    if not exchange_id.strip():
        raise ValueError("chat exchange_id is required")
    if status not in {"generated", "sent", "uncertain", "blocked", "failed", "interrupted"}:
        raise ValueError("unsupported chat exchange status")
    now = time.time()
    async with transaction() as connection:
        await connection.execute(
            """
            INSERT INTO chat_exchanges(
                exchange_id, group_id, user_id, source_message_id, thread_id,
                addressing, mode, reply_text, delivery_key, reply_message_id,
                status, guard_reason, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(exchange_id) DO UPDATE SET
                group_id = excluded.group_id, user_id = excluded.user_id,
                source_message_id = excluded.source_message_id,
                thread_id = excluded.thread_id, addressing = excluded.addressing,
                mode = excluded.mode, reply_text = excluded.reply_text,
                delivery_key = excluded.delivery_key,
                reply_message_id = excluded.reply_message_id,
                status = excluded.status, guard_reason = excluded.guard_reason,
                updated_at = excluded.updated_at
            """,
            (
                exchange_id, group_id, user_id, int(source_message_id or 0),
                thread_id, addressing, mode, reply_text, delivery_key,
                int(reply_message_id or 0), status, guard_reason,
                now if created_at is None else created_at,
                now if updated_at is None else updated_at,
            ),
        )


async def append_dialogue_turn(
    thread_id: str,
    group_id: int,
    user_id: int,
    role: str,
    content: str,
    ts: float,
    source_message_id: int = 0,
    *,
    exchange_id: str = "",
    delivery_status: str | None = None,
    addressing: str = "",
) -> None:
    """Archive dialogue turns with explicit evidence of their delivery state.

    Legacy callers may still archive assistant text, but only a new ``sent``
    assistant turn is eligible for automatic model-context restoration.
    """
    if not _PERSIST_HISTORY or _db is None:
        return
    if role not in {"user", "assistant"} or not content.strip():
        return
    status = delivery_status or ("received" if role == "user" else "legacy_unknown")
    try:
        async with transaction() as connection:
            await connection.execute(
                """
                INSERT INTO dialogue_turns(
                    thread_id, group_id, user_id, role, content, source_message_id,
                    ts, exchange_id, delivery_status, addressing
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    thread_id, group_id, user_id, role, content,
                    int(source_message_id or 0), ts, exchange_id, status, addressing,
                ),
            )
    except Exception as exc:
        logger.warning(f"dialogue_turn append 失败: {exc}")


async def observe_user(group_id: int, user_id: int, nick: str, ts: float) -> None:
    """Update global recognition and group-local familiarity without copying chat text."""
    if _db is None or user_id <= 0:
        return
    safe_nick = nick.replace("\n", " ").replace("\r", " ").strip()[:80]
    try:
        async with _write_lock:
            await _db.execute(
                """
                INSERT INTO global_users(user_id, last_nick, message_count, first_seen_ts, last_seen_ts)
                VALUES (?, ?, 1, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    last_nick=excluded.last_nick,
                    message_count=global_users.message_count + 1,
                    last_seen_ts=excluded.last_seen_ts
                """,
                (user_id, safe_nick, ts, ts),
            )
            await _db.execute(
                """
                INSERT INTO group_relationships(
                    group_id, user_id, last_nick, message_count, first_seen_ts, last_seen_ts
                ) VALUES (?, ?, ?, 1, ?, ?)
                ON CONFLICT(group_id, user_id) DO UPDATE SET
                    last_nick=excluded.last_nick,
                    message_count=group_relationships.message_count + 1,
                    last_seen_ts=excluded.last_seen_ts
                """,
                (group_id, user_id, safe_nick, ts, ts),
            )
            await _db.commit()
    except Exception as exc:
        logger.warning(f"social identity observe 失败: {exc}")


async def relationship_hint(group_id: int, user_id: int, fallback_nick: str) -> str:
    """Build a privacy-safe familiarity card; no message content crosses groups."""
    if _db is None:
        return ""
    try:
        cursor = await _db.execute(
            """
            SELECT g.last_nick, g.message_count, u.message_count,
                   (SELECT COUNT(*) FROM group_relationships x WHERE x.user_id = u.user_id)
            FROM global_users u
            JOIN group_relationships g ON g.user_id = u.user_id AND g.group_id = ?
            WHERE u.user_id = ?
            """,
            (group_id, user_id),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return ""
        nick = str(row[0] or fallback_nick).replace("\n", " ").replace("\r", " ")[:24]
        group_count = int(row[1] or 0)
        global_count = int(row[2] or 0)
        group_total = int(row[3] or 0)
        if group_count >= 20:
            local = "是这个群里的老熟人，可以更随意，但别乱编共同经历。"
        elif group_count >= 5:
            local = "在这个群聊过几次，可以稍微随意。"
        else:
            local = "在这个群还不算熟，先自然接话。"
        cross_group = ""
        if group_total > 1 and global_count > group_count:
            cross_group = (
                "你在其他共同群也见过同一 QQ，可以认得对方；"
                "绝不能透露、暗示或引用其他群的名称、群号、成员和聊天内容。"
            )
        return f"当前说话的人是 {nick}。{local}{cross_group}"
    except Exception as exc:
        logger.warning(f"relationship_hint 查询失败: {exc}")
        return ""


MEMBER_MEMORY_CAP = 30  # 每人每群最多保留的记忆条数，超出裁掉最旧的


async def store_member_memory(group_id: int, user_id: int, content: str, source: str) -> int | None:
    """Insert one memory and prune the oldest rows beyond the per-person cap."""
    if _db is None:
        return None
    now = time.time()
    try:
        async with _write_lock:
            cursor = await _db.execute(
                """
                INSERT INTO member_memories(group_id, user_id, content, source, created_ts, updated_ts)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (group_id, user_id, content, source, now, now),
            )
            row_id = cursor.lastrowid
            await cursor.close()
            await _db.execute(
                """
                DELETE FROM member_memories WHERE id IN (
                    SELECT id FROM member_memories
                    WHERE group_id = ? AND user_id = ?
                    ORDER BY updated_ts DESC, id DESC
                    LIMIT -1 OFFSET ?
                )
                """,
                (group_id, user_id, MEMBER_MEMORY_CAP),
            )
            await _db.commit()
            return row_id
    except Exception as exc:
        logger.warning(f"member_memories 写入失败: {exc}")
        return None


async def fetch_member_memories(group_id: int, user_id: int, limit: int = 100) -> list[dict]:
    """Active memories for one person in one group, newest first."""
    if _db is None:
        return []
    try:
        rows = await fetch_all(
            """
            SELECT id, content, source, created_ts, updated_ts
            FROM member_memories
            WHERE group_id = ? AND user_id = ?
            ORDER BY updated_ts DESC, id DESC
            LIMIT ?
            """,
            (group_id, user_id, limit),
        )
        return [
            {
                "id": int(row["id"]),
                "content": str(row["content"]),
                "source": str(row["source"]),
                "created_ts": float(row["created_ts"]),
                "updated_ts": float(row["updated_ts"]),
            }
            for row in rows
        ]
    except Exception as exc:
        logger.warning(f"member_memories 查询失败: {exc}")
        return []


async def replace_member_memory(group_id: int, user_id: int, memory_id: int, content: str) -> bool:
    """Rewrite one memory; ownership is enforced by the (group, user) scope columns."""
    if _db is None:
        return False
    try:
        async with _write_lock:
            cursor = await _db.execute(
                """
                UPDATE member_memories SET content = ?, updated_ts = ?
                WHERE id = ? AND group_id = ? AND user_id = ?
                """,
                (content, time.time(), memory_id, group_id, user_id),
            )
            updated = cursor.rowcount or 0
            await cursor.close()
            await _db.commit()
            return updated > 0
    except Exception as exc:
        logger.warning(f"member_memories 更新失败: {exc}")
        return False


async def delete_member_memories(
    group_id: int, user_id: int, *, memory_id: int | None = None, keyword: str | None = None
) -> int:
    """Delete all (or one id / keyword-matching) memories of one person in one group."""
    if _db is None:
        return 0
    try:
        async with _write_lock:
            if memory_id is not None:
                cursor = await _db.execute(
                    "DELETE FROM member_memories WHERE group_id = ? AND user_id = ? AND id = ?",
                    (group_id, user_id, memory_id),
                )
            elif keyword:
                escaped = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                cursor = await _db.execute(
                    """
                    DELETE FROM member_memories
                    WHERE group_id = ? AND user_id = ? AND content LIKE ? ESCAPE '\\'
                    """,
                    (group_id, user_id, f"%{escaped}%"),
                )
            else:
                cursor = await _db.execute(
                    "DELETE FROM member_memories WHERE group_id = ? AND user_id = ?",
                    (group_id, user_id),
                )
            removed = cursor.rowcount or 0
            await cursor.close()
            await _db.commit()
            return removed
    except Exception as exc:
        logger.warning(f"member_memories 删除失败: {exc}")
        return 0


async def count_member_memories(group_id: int, user_id: int) -> int:
    if _db is None:
        return 0
    try:
        row = await fetch_one(
            "SELECT COUNT(*) FROM member_memories WHERE group_id = ? AND user_id = ?",
            (group_id, user_id),
        )
        return int((row or [0])[0] or 0)
    except Exception as exc:
        logger.warning(f"member_memories 计数失败: {exc}")
        return 0


GROUP_EXTRACTED_CAP = 50  # 群级提取记忆上限；admin 行不参与自动裁剪


async def store_group_memory(group_id: int, content: str, source: str) -> int | None:
    """Insert one group memory; cap-prune touches only extracted rows, never admin rows."""
    if _db is None:
        return None
    now = time.time()
    try:
        async with _write_lock:
            cursor = await _db.execute(
                """
                INSERT INTO group_memories(group_id, content, source, created_ts, updated_ts)
                VALUES (?, ?, ?, ?, ?)
                """,
                (group_id, content, source, now, now),
            )
            row_id = cursor.lastrowid
            await cursor.close()
            await _db.execute(
                """
                DELETE FROM group_memories WHERE id IN (
                    SELECT id FROM group_memories
                    WHERE group_id = ? AND source = 'extracted'
                    ORDER BY updated_ts DESC, id DESC
                    LIMIT -1 OFFSET ?
                )
                """,
                (group_id, GROUP_EXTRACTED_CAP),
            )
            await _db.commit()
            return row_id
    except Exception as exc:
        logger.warning(f"group_memories 写入失败: {exc}")
        return None


async def fetch_group_memories(group_id: int, limit: int = 100) -> list[dict]:
    """Group memories newest first."""
    if _db is None:
        return []
    try:
        rows = await fetch_all(
            """
            SELECT id, content, source, created_ts, updated_ts
            FROM group_memories
            WHERE group_id = ?
            ORDER BY updated_ts DESC, id DESC
            LIMIT ?
            """,
            (group_id, limit),
        )
        return [
            {
                "id": int(row["id"]),
                "content": str(row["content"]),
                "source": str(row["source"]),
                "created_ts": float(row["created_ts"]),
                "updated_ts": float(row["updated_ts"]),
            }
            for row in rows
        ]
    except Exception as exc:
        logger.warning(f"group_memories 查询失败: {exc}")
        return []


async def replace_group_memory(group_id: int, memory_id: int, content: str) -> bool:
    """Rewrite one memory; only extracted rows are reachable so model output can never
    overwrite an admin-authored line."""
    if _db is None:
        return False
    try:
        async with _write_lock:
            cursor = await _db.execute(
                """
                UPDATE group_memories SET content = ?, updated_ts = ?
                WHERE id = ? AND group_id = ? AND source = 'extracted'
                """,
                (content, time.time(), memory_id, group_id),
            )
            updated = cursor.rowcount or 0
            await cursor.close()
            await _db.commit()
            return updated > 0
    except Exception as exc:
        logger.warning(f"group_memories 更新失败: {exc}")
        return False


async def delete_group_memories(
    group_id: int, *, memory_id: int | None = None, keyword: str | None = None
) -> int:
    """Delete all (or one id / keyword-matching) group memories of one group."""
    if _db is None:
        return 0
    try:
        async with _write_lock:
            if memory_id is not None:
                cursor = await _db.execute(
                    "DELETE FROM group_memories WHERE group_id = ? AND id = ?",
                    (group_id, memory_id),
                )
            elif keyword:
                escaped = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                cursor = await _db.execute(
                    """
                    DELETE FROM group_memories
                    WHERE group_id = ? AND content LIKE ? ESCAPE '\\'
                    """,
                    (group_id, f"%{escaped}%"),
                )
            else:
                cursor = await _db.execute(
                    "DELETE FROM group_memories WHERE group_id = ?",
                    (group_id,),
                )
            removed = cursor.rowcount or 0
            await cursor.close()
            await _db.commit()
            return removed
    except Exception as exc:
        logger.warning(f"group_memories 删除失败: {exc}")
        return 0


async def count_group_memories(group_id: int) -> int:
    if _db is None:
        return 0
    try:
        row = await fetch_one(
            "SELECT COUNT(*) FROM group_memories WHERE group_id = ?",
            (group_id,),
        )
        return int((row or [0])[0] or 0)
    except Exception as exc:
        logger.warning(f"group_memories 计数失败: {exc}")
        return 0


async def memory_stats() -> list[dict]:
    """Per-group memory aggregation for the admin observability command."""
    if _db is None:
        return []
    try:
        member_rows = await fetch_all(
            """
            SELECT group_id,
                   COUNT(*) AS rows_total,
                   COUNT(DISTINCT user_id) AS people,
                   MAX(updated_ts) AS latest
            FROM member_memories
            GROUP BY group_id
            """
        )
        group_rows = await fetch_all(
            """
            SELECT group_id,
                   COUNT(*) AS rows_total,
                   SUM(CASE WHEN source = 'admin' THEN 1 ELSE 0 END) AS admin_rows,
                   MAX(updated_ts) AS latest
            FROM group_memories
            GROUP BY group_id
            """
        )
        merged: dict[int, dict] = {}
        for row in member_rows:
            gid = int(row["group_id"])
            merged[gid] = {
                "group_id": gid,
                "member_rows": int(row["rows_total"] or 0),
                "member_people": int(row["people"] or 0),
                "member_latest": float(row["latest"] or 0.0),
                "group_rows": 0,
                "group_admin_rows": 0,
                "group_latest": 0.0,
            }
        for row in group_rows:
            gid = int(row["group_id"])
            entry = merged.setdefault(
                gid,
                {
                    "group_id": gid,
                    "member_rows": 0,
                    "member_people": 0,
                    "member_latest": 0.0,
                    "group_rows": 0,
                    "group_admin_rows": 0,
                    "group_latest": 0.0,
                },
            )
            entry["group_rows"] = int(row["rows_total"] or 0)
            entry["group_admin_rows"] = int(row["admin_rows"] or 0)
            entry["group_latest"] = float(row["latest"] or 0.0)
        return [merged[gid] for gid in sorted(merged)]
    except Exception as exc:
        logger.warning(f"memory_stats 聚合失败: {exc}")
        return []


async def recent_member_memories(group_id: int, limit: int = 10) -> list[dict]:
    """Latest personal memories across a group's members, with last known nick."""
    if _db is None:
        return []
    try:
        rows = await fetch_all(
            """
            SELECT m.user_id, m.content, m.source, m.updated_ts,
                   COALESCE(NULLIF(g.last_nick, ''), CAST(m.user_id AS TEXT)) AS nick
            FROM member_memories m
            LEFT JOIN group_relationships g
                ON g.group_id = m.group_id AND g.user_id = m.user_id
            WHERE m.group_id = ?
            ORDER BY m.updated_ts DESC, m.id DESC
            LIMIT ?
            """,
            (group_id, limit),
        )
        return [
            {
                "user_id": int(row["user_id"]),
                "nick": str(row["nick"]),
                "content": str(row["content"]),
                "source": str(row["source"]),
                "updated_ts": float(row["updated_ts"]),
            }
            for row in rows
        ]
    except Exception as exc:
        logger.warning(f"recent_member_memories 查询失败: {exc}")
        return []


async def trim(group_id: int, keep: int = TRIM_KEEP) -> None:
    """每群只保留最近 keep 条（按时间），跨用户合并算"""
    if not _PERSIST_HISTORY or keep <= 0:
        return
    if _db is None:
        return
    try:
        async with _write_lock:
            await _db.execute(
                """
                DELETE FROM history
                WHERE group_id = ? AND id NOT IN (
                    SELECT id FROM history WHERE group_id = ? ORDER BY ts DESC LIMIT ?
                )
                """,
                (group_id, group_id, keep),
            )
            await _db.commit()
    except Exception as e:
        logger.warning(f"history trim 失败: {e}")


async def search_relevant(
    group_id: int,
    query: str,
    limit: int = LONG_MEM_TOP_K,
    older_than_seconds: float = LONG_MEM_EXCLUDE_RECENT_SEC,
) -> list[dict]:
    """
    FTS5 跨用户召回群里历史相关消息（"长记忆"）
    - trigram 对 query 长度 < 3 没意义，跳过
    - 排除最近 older_than_seconds 秒内的（避免召回刚刚说的话）
    - 按 BM25 排序
    """
    if not _PERSIST_HISTORY or not _fts_available or _db is None or not query or len(query.strip()) < 3:
        return []
    try:
        # FTS5 query escape: 用双引号包成 phrase，内部的 " 替换掉防止语法炸
        safe_q = '"' + query.replace('"', " ").strip() + '"'
        cutoff = time.time() - older_than_seconds
        cursor = await _db.execute(
            """
            SELECT h.role, h.content
            FROM history h
            JOIN history_fts f ON f.rowid = h.id
            WHERE history_fts MATCH ?
              AND h.group_id = ?
              AND h.ts < ?
            ORDER BY rank
            LIMIT ?
            """,
            (safe_q, group_id, cutoff, limit),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [{"role": r, "content": c} for r, c in rows]
    except Exception as e:
        logger.warning(f"FTS search 失败 group={group_id} q={query[:30]!r}: {e}")
        return []


async def warm_load_into_memory() -> None:
    """Restore at most 24 turns from each latest thread only while it is active.

    Archives remain queryable. Legacy, uncertain and blocked assistant outputs
    never become evidence of what the bot has already said after a restart.
    """
    if _db is None:
        return
    try:
        now = time.time()
        closures = await fetch_all(
            """
            SELECT group_id, user_id, MAX(closed_at) FROM chat_thread_closures
            WHERE closed_at <= ? AND closed_at >= ? GROUP BY group_id, user_id
            """,
            (now, now - state.DIALOGUE_THREAD_TTL),
        )
        for gid, uid, closed_at in closures:
            key = (gid, uid)
            state.dialogue_scene_after[key] = float(closed_at)
            reopened = await fetch_one(
                """
                SELECT 1 FROM dialogue_turns t
                WHERE t.group_id = ? AND t.user_id = ? AND t.role = 'user'
                  AND t.addressing = 'direct' AND t.ts > ? AND t.ts <= ?
                  AND NOT EXISTS (
                      SELECT 1 FROM chat_thread_closures c WHERE c.thread_id = t.thread_id
                        AND c.group_id = t.group_id AND c.user_id = t.user_id
                  ) LIMIT 1
                """,
                (gid, uid, closed_at, now),
            )
            if reopened is None:
                state.dialogue_closed_until[key] = float(closed_at) + state.DIALOGUE_THREAD_TTL
                state.dialogue_history.pop(key, None)
                state.dialogue_thread_id.pop(key, None)
                state.dialogue_active_until.pop(key, None)
                state.last_bot_reply_at.pop(key, None)
            else:
                state.dialogue_closed_until.pop(key, None)
        if not _PERSIST_HISTORY:
            return
        # Thread ordering follows the input, not adapter completion time: an old
        # in-flight reply can finish after a newer user has opened another thread.
        rows = await fetch_all(
            """
            WITH latest AS (
                SELECT group_id, user_id, thread_id, ts,
                       ROW_NUMBER() OVER (
                           PARTITION BY group_id, user_id ORDER BY ts DESC, id DESC
                       ) AS position
                FROM dialogue_turns WHERE user_id > 0 AND role = 'user' AND ts <= ?
            )
            SELECT latest.group_id, latest.user_id, latest.thread_id, MAX(t.ts)
            FROM latest JOIN dialogue_turns t
              ON t.group_id = latest.group_id AND t.user_id = latest.user_id
                 AND t.thread_id = latest.thread_id
            WHERE latest.position = 1 AND t.ts <= ?
              AND ((t.role = 'assistant' AND t.delivery_status = 'sent')
                   OR (t.role = 'user' AND t.delivery_status IN ('received', 'legacy_unknown')))
              AND NOT EXISTS (
                  SELECT 1 FROM chat_thread_closures c WHERE c.thread_id = latest.thread_id
                    AND c.group_id = latest.group_id AND c.user_id = latest.user_id
              )
            GROUP BY latest.group_id, latest.user_id, latest.thread_id
            HAVING MAX(t.ts) >= ?
            """,
            (now, now, now - state.DIALOGUE_THREAD_TTL),
        )
        restored = 0
        for gid, uid, thread_id, newest_ts in rows:
            items = await fetch_all(
                """
                SELECT role, content, source_message_id, ts,
                       exchange_id, delivery_status, addressing
                FROM dialogue_turns
                WHERE group_id = ? AND user_id = ? AND thread_id = ? AND ts <= ?
                  AND ((role = 'assistant' AND delivery_status = 'sent')
                       OR (role = 'user' AND delivery_status IN ('received', 'legacy_unknown')))
                ORDER BY ts DESC, id DESC LIMIT ?
                """,
                (gid, uid, thread_id, now, min(24, getattr(state, "DIALOGUE_HISTORY_MAX_TURNS", 24))),
            )
            if not items:
                continue
            key = (gid, uid)
            state.dialogue_history[key].clear()
            for role, content, source_mid, ts, exchange_id, status, addressing in reversed(items):
                state.dialogue_history[key].append({
                    "role": role, "content": content, "thread_id": str(thread_id),
                    "source_message_id": int(source_mid), "exchange_id": str(exchange_id),
                    "delivery_status": str(status), "addressing": str(addressing),
                })
                if role == "assistant":
                    state.last_bot_reply_at[key] = float(ts)
            state.dialogue_thread_id[key] = str(thread_id)
            state.dialogue_active_until[key] = float(newest_ts) + state.DIALOGUE_THREAD_TTL
            restored += 1
        logger.info(f"dialogue warm_load 完成 active_threads={restored} turn_cap=24")
    except Exception as exc:
        logger.warning(f"warm_load 失败: {exc}")


async def log_usage(
    group_id: int,
    profile: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    total_tokens: int,
) -> None:
    """落盘每次 AI 调用的 token 用量（gid=0 表示非群聊场景）"""
    if _db is None:
        return
    try:
        async with _write_lock:
            await _db.execute(
                """
                INSERT INTO usage_log(group_id, profile, model, prompt_tokens, completion_tokens, total_tokens, ts)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (group_id, profile, model, prompt_tokens, completion_tokens, total_tokens, time.time()),
            )
            await _db.commit()
    except Exception as e:
        logger.warning(f"usage_log 落盘失败: {e}")


async def add_music_request(
    group_id: int, user_id: int, song_name: str, singer: str, source: str
) -> None:
    """落盘一次点歌（点歌榜统计用）；失败静默不影响点歌主流程。"""
    if _db is None:
        return
    try:
        async with _write_lock:
            await _db.execute(
                """
                INSERT INTO music_requests(group_id, user_id, song_name, singer, source, ts)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (group_id, user_id, song_name, singer, source, time.time()),
            )
            await _db.commit()
    except Exception as e:
        logger.warning(f"music_request 落盘失败: {e}")


async def music_leaderboard(
    group_id: int, days: int = 7, song_limit: int = 5, user_limit: int = 3
) -> tuple[list[dict], list[dict]]:
    """近 N 天该群的点歌榜: (歌曲TopN, 点歌人TopN)。"""
    since = time.time() - days * 86400
    songs = await fetch_all(
        """
        SELECT song_name, singer, COUNT(*) AS c FROM music_requests
        WHERE group_id=? AND ts>=? GROUP BY song_name, singer ORDER BY c DESC LIMIT ?
        """,
        (group_id, since, song_limit),
    )
    users = await fetch_all(
        """
        SELECT user_id, COUNT(*) AS c FROM music_requests
        WHERE group_id=? AND ts>=? GROUP BY user_id ORDER BY c DESC LIMIT ?
        """,
        (group_id, since, user_limit),
    )
    return [dict(r) for r in songs], [dict(r) for r in users]


async def log_ai_request(
    *,
    request_id: str,
    group_id: int,
    route_mode: str,
    requested_profile: str,
    final_profile: str,
    final_model: str,
    status: str,
    latency_ms: int,
    attempt_count: int,
    fallback_count: int,
    prompt_tokens: int,
    completion_tokens: int,
    total_tokens: int,
    error_type: str = "",
) -> None:
    """Persist privacy-safe model routing and performance metadata."""
    if _db is None:
        return
    try:
        async with _write_lock:
            await _db.execute(
                """
                INSERT INTO ai_requests(
                    request_id, group_id, route_mode, requested_profile,
                    final_profile, final_model, status, latency_ms,
                    attempt_count, fallback_count, prompt_tokens,
                    completion_tokens, total_tokens, error_type, ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(request_id) DO NOTHING
                """,
                (
                    request_id,
                    int(group_id),
                    route_mode[:32],
                    requested_profile[:32],
                    final_profile[:32],
                    final_model[:120],
                    status,
                    max(0, int(latency_ms)),
                    max(0, int(attempt_count)),
                    max(0, int(fallback_count)),
                    max(0, int(prompt_tokens)),
                    max(0, int(completion_tokens)),
                    max(0, int(total_tokens)),
                    error_type[:120],
                    time.time(),
                ),
            )
            await _db.commit()
    except Exception as exc:
        logger.warning(f"ai_requests 落盘失败: {exc}")


async def ai_request_metrics(*, since_ts: float) -> dict:
    """Aggregate latency and routing health without exposing message content."""
    rows = await fetch_all(
        """
        SELECT status, latency_ms, fallback_count, total_tokens
        FROM ai_requests
        WHERE ts >= ?
        ORDER BY latency_ms
        """,
        (since_ts,),
    )
    if not rows:
        return {
            "count": 0,
            "success_rate": 0.0,
            "p50_ms": 0,
            "p95_ms": 0,
            "fallback_rate": 0.0,
            "avg_tokens": 0.0,
            "statuses": {},
        }
    count = len(rows)
    latencies = [max(0, int(row[1] or 0)) for row in rows]
    statuses: dict[str, int] = {}
    fallback_calls = 0
    total_tokens = 0
    for row in rows:
        status = str(row[0])
        statuses[status] = statuses.get(status, 0) + 1
        fallback_calls += int(int(row[2] or 0) > 0)
        total_tokens += int(row[3] or 0)

    def percentile(fraction: float) -> int:
        index = max(0, min(count - 1, int((count - 1) * fraction + 0.999999)))
        return latencies[index]

    return {
        "count": count,
        "success_rate": statuses.get("success", 0) / count,
        "p50_ms": percentile(0.50),
        "p95_ms": percentile(0.95),
        "fallback_rate": fallback_calls / count,
        "avg_tokens": total_tokens / count,
        "statuses": statuses,
    }


async def usage_count_today(group_id: int, profile: str) -> int:
    """Count successful metered calls for one group/profile today."""
    if _db is None:
        # Paid features fail closed when their metering store is unavailable.
        return -1
    from datetime import datetime
    from datetime import time as dtime

    try:
        start_of_day = datetime.combine(datetime.now().date(), dtime.min).timestamp()
        cursor = await _db.execute(
            "SELECT COUNT(*) FROM usage_log WHERE group_id = ? AND profile = ? AND ts >= ?",
            (group_id, profile, start_of_day),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return int(row[0] or 0) if row else 0
    except Exception as e:
        logger.warning(f"usage_count_today 查询失败: {e}")
        return -1


async def usage_today() -> list[dict]:
    """
    返回今日按 group_id+profile 聚合的用量
    [{group_id, profile, model, calls, prompt, completion, total}, ...]
    """
    if _db is None:
        return []
    try:
        # 今天 00:00 的 unix 时间戳
        from datetime import datetime
        from datetime import time as dtime

        start_of_day = datetime.combine(datetime.now().date(), dtime.min).timestamp()
        cursor = await _db.execute(
            """
            SELECT group_id, profile, model,
                   COUNT(*) AS calls,
                   SUM(prompt_tokens) AS prompt,
                   SUM(completion_tokens) AS completion,
                   SUM(total_tokens) AS total
            FROM usage_log
            WHERE ts >= ?
            GROUP BY group_id, profile, model
            ORDER BY total DESC
            """,
            (start_of_day,),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [
            {
                "group_id": r[0],
                "profile": r[1],
                "model": r[2],
                "calls": r[3],
                "prompt": r[4] or 0,
                "completion": r[5] or 0,
                "total": r[6] or 0,
            }
            for r in rows
        ]
    except Exception as e:
        logger.warning(f"usage_today 查询失败: {e}")
        return []


async def admin_log(
    group_id: int,
    actor_qq: int,
    tool: str,
    args: dict,
    success: bool,
    msg: str = "",
) -> None:
    """落 agent 管理操作日志(谁触发了什么工具,成功/失败)"""
    if _db is None:
        return
    import json as _json

    try:
        async with _write_lock:
            await _db.execute(
                """
                INSERT INTO admin_log(group_id, actor_qq, tool, args, success, msg, ts)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    group_id,
                    actor_qq,
                    tool,
                    _json.dumps(args, ensure_ascii=False),
                    1 if success else 0,
                    msg[:500],
                    time.time(),
                ),
            )
            await _db.commit()
    except Exception as e:
        logger.warning(f"admin_log 落盘失败: {e}")


async def count_admin_actions_since(
    tool: str,
    group_id: int,
    since_ts: float,
    arg_key: str | None = None,
    arg_value=None,
) -> int:
    """统计指定时间后的成功管理动作；可按 JSON 参数中的一个键值过滤。"""
    rows = await admin_actions_rows_since(tool, since_ts, group_id=group_id)
    if arg_key is None:
        return len(rows)
    return sum(1 for args in rows if args.get(arg_key) == arg_value)


async def admin_actions_rows_since(
    tool: str,
    since_ts: float,
    group_id: int | None = None,
    limit: int = 1000,
) -> list[dict]:
    """返回指定时间后某工具成功动作的 args 列表（供内存状态重建，如回群窗口）。"""
    if _db is None:
        return []
    import json as _json

    try:
        if group_id is None:
            cursor = await _db.execute(
                "SELECT args FROM admin_log WHERE tool = ? AND success = 1 AND ts >= ? ORDER BY ts LIMIT ?",
                (tool, since_ts, limit),
            )
        else:
            cursor = await _db.execute(
                "SELECT args FROM admin_log "
                "WHERE tool = ? AND group_id = ? AND success = 1 AND ts >= ? "
                "ORDER BY ts LIMIT ?",
                (tool, group_id, since_ts, limit),
            )
        rows = await cursor.fetchall()
        await cursor.close()
        parsed: list[dict] = []
        for (raw_args,) in rows:
            try:
                parsed.append(_json.loads(raw_args or "{}"))
            except Exception:
                continue
        return parsed
    except Exception as e:
        logger.warning(f"admin_actions_rows_since 查询失败 tool={tool}: {e}")
        return []


async def history_recent(group_id: int | None = None, limit: int = 50) -> list[dict]:
    """给 self_maintain 用:拉最近 N 条聊天记录(可指定群; None = 所有群)"""
    if not _PERSIST_HISTORY or _db is None:
        return []
    try:
        if group_id is None:
            cursor = await _db.execute(
                "SELECT ts, group_id, user_id, role, content FROM history ORDER BY ts DESC LIMIT ?",
                (limit,),
            )
        else:
            cursor = await _db.execute(
                "SELECT ts, group_id, user_id, role, content FROM history "
                "WHERE group_id = ? ORDER BY ts DESC LIMIT ?",
                (group_id, limit),
            )
        rows = await cursor.fetchall()
        await cursor.close()
        from datetime import datetime

        return [
            {
                "ts_str": datetime.fromtimestamp(r[0]).strftime("%m-%d %H:%M:%S"),
                "group_id": r[1],
                "user_id": r[2],
                "role": r[3],
                "content": (r[4] or "")[:300],
            }
            for r in rows
        ]
    except Exception as e:
        logger.warning(f"history_recent 查询失败: {e}")
        return []


async def group_history_since(group_id: int, since_ts: float, limit: int = 100) -> list[dict]:
    """Return a chronological, bounded group transcript for an explicit recap request."""
    if not _PERSIST_HISTORY or _db is None:
        return []
    try:
        cursor = await _db.execute(
            "SELECT ts, user_id, role, content FROM history "
            "WHERE group_id = ? AND ts >= ? ORDER BY ts DESC LIMIT ?",
            (group_id, since_ts, limit),
        )
        rows = list(reversed(await cursor.fetchall()))
        await cursor.close()
        from datetime import datetime

        return [
            {
                "ts_str": datetime.fromtimestamp(row[0]).strftime("%H:%M"),
                "user_id": row[1],
                "role": row[2],
                "content": (row[3] or "")[:300],
            }
            for row in rows
        ]
    except Exception as exc:
        logger.warning(f"group_history_since 查询失败 group={group_id}: {exc}")
        return []


async def today_speaker_stats(group_id: int, since_ts: float) -> list[tuple[int, int]]:
    """Per-user user-role message counts since a timestamp, descending.

    Reads the persistent history table so restarts no longer reset the
    水群榜/我的发言 counters (chat-audit P1-14).
    """
    if not _PERSIST_HISTORY or _db is None:
        return []
    try:
        cursor = await _db.execute(
            "SELECT user_id, COUNT(*) FROM history "
            "WHERE group_id = ? AND ts >= ? AND role = 'user' "
            "GROUP BY user_id ORDER BY COUNT(*) DESC",
            (group_id, since_ts),
        )
        rows = [(int(row[0]), int(row[1])) for row in await cursor.fetchall()]
        await cursor.close()
        return rows
    except Exception as exc:
        logger.warning(f"today_speaker_stats 查询失败 group={group_id}: {exc}")
        return []


async def user_total_count(group_id: int, user_id: int) -> int:
    """All-time persisted user-role message count for one member."""
    if not _PERSIST_HISTORY or _db is None:
        return 0
    try:
        cursor = await _db.execute(
            "SELECT COUNT(*) FROM history WHERE group_id = ? AND user_id = ? AND role = 'user'",
            (group_id, user_id),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return int(row[0] or 0)
    except Exception as exc:
        logger.warning(f"user_total_count 查询失败 group={group_id} user={user_id}: {exc}")
        return 0


def _shanghai_midnight(now: float | None = None) -> float:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Asia/Shanghai")
    current = datetime.fromtimestamp(now or time.time(), tz)
    return current.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


async def maintain_log_recent(limit: int = 10) -> list[dict]:
    """给 self_maintain 看自己历史 — 避免重复修同样问题"""
    if _db is None:
        return []
    try:
        cursor = await _db.execute(
            "SELECT ts, kind, hint, verdict, cost_usd, details FROM maintain_log ORDER BY ts DESC LIMIT ?",
            (limit,),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        from datetime import datetime

        return [
            {
                "ts_str": datetime.fromtimestamp(r[0]).strftime("%m-%d %H:%M"),
                "kind": r[1],
                "hint": r[2],
                "verdict": r[3],
                "cost_usd": r[4],
                "details": (r[5] or "")[:300],
            }
            for r in rows
        ]
    except Exception as e:
        logger.warning(f"maintain_log_recent 查询失败: {e}")
        return []


async def maintain_log(
    kind: str,
    hint: str = "",
    verdict: str = "",
    cost_usd: float = 0.0,
    details: str = "",
) -> None:
    """落 AI 维修工操作日志(kind=diagnose/propose_fix/apply_fix/rollback/patrol/post_restart_ok)"""
    if _db is None:
        return
    try:
        async with _write_lock:
            await _db.execute(
                """
                INSERT INTO maintain_log(kind, hint, verdict, cost_usd, details, ts)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (kind, hint[:500], verdict[:100], float(cost_usd or 0), details[:2000], time.time()),
            )
            await _db.commit()
    except Exception as e:
        logger.warning(f"maintain_log 落盘失败: {e}")


async def maintain_cost_today() -> list[dict]:
    """按 kind 聚合今日 AI 维修工花费"""
    if _db is None:
        return []
    try:
        from datetime import datetime
        from datetime import time as dtime

        start_of_day = datetime.combine(datetime.now().date(), dtime.min).timestamp()
        cursor = await _db.execute(
            """
            SELECT kind, COUNT(*) AS calls, SUM(cost_usd) AS cost
            FROM maintain_log
            WHERE ts >= ?
            GROUP BY kind
            ORDER BY cost DESC
            """,
            (start_of_day,),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [{"kind": r[0], "calls": r[1], "cost": r[2] or 0.0} for r in rows]
    except Exception as e:
        logger.warning(f"maintain_cost_today 查询失败: {e}")
        return []


async def admin_log_recent(limit: int = 20, tool: str | None = None) -> list[dict]:
    """查最近 N 条 agent 工具操作; tool 可选过滤(精确匹配工具名)。
    返回字段: ts_str / tool / args / success / msg / actor_qq / group_id
    """
    if _db is None:
        return []
    try:
        if tool:
            cursor = await _db.execute(
                """
                SELECT ts, tool, args, success, msg, actor_qq, group_id FROM admin_log
                WHERE tool = ? ORDER BY ts DESC LIMIT ?
                """,
                (tool, limit),
            )
        else:
            cursor = await _db.execute(
                """
                SELECT ts, tool, args, success, msg, actor_qq, group_id FROM admin_log
                ORDER BY ts DESC LIMIT ?
                """,
                (limit,),
            )
        rows = await cursor.fetchall()
        await cursor.close()
        from datetime import datetime

        out: list[dict] = []
        for ts, t, a, s, m, q, g in rows:
            out.append(
                {
                    "ts_str": datetime.fromtimestamp(ts).strftime("%m-%d %H:%M"),
                    "tool": t,
                    "args": a,
                    "success": bool(s),
                    "msg": m,
                    "actor_qq": q,
                    "group_id": g,
                }
            )
        return out
    except Exception as e:
        logger.warning(f"admin_log_recent 查询失败: {e}")
        return []


async def moderation_context(
    group_id: int,
    user_id: int,
    since_seconds: float = 24 * 3600,
    limit: int = 5,
) -> list[str]:
    """返回与当前成员有关的近期自动管理事实，供聊天模型避免否认已执行动作。"""
    if _db is None:
        return []
    import json as _json

    try:
        cursor = await _db.execute(
            """
            SELECT ts, tool, args, success
            FROM admin_log
            WHERE group_id = ? AND ts >= ?
              AND tool IN (
                'punish_violation',
                'repeat_spam_mute',
                'image_moderation_action',
                'image_moderation_recall',
                'image_moderation_fallback_recall',
                'targeted_abuse_recall'
              )
            ORDER BY ts DESC
            LIMIT 50
            """,
            (group_id, time.time() - since_seconds),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        from datetime import datetime

        facts: list[str] = []
        for ts, tool, raw_args, success in rows:
            try:
                args = _json.loads(raw_args or "{}")
            except Exception:
                continue
            if int(args.get("target", 0) or 0) != int(user_id):
                continue
            action = str(args.get("action") or "")
            if tool == "punish_violation":
                desc = (
                    f"{args.get('kind') or '文字违规'}，"
                    f"第 {args.get('offense_count', '?')} 次，动作 {action or '已处理'}"
                )
            elif tool == "repeat_spam_mute":
                desc = (
                    f"重复刷屏，第 {args.get('offense_count', '?')} 次，"
                    f"禁言 {int(args.get('duration', 0) or 0) // 60} 分钟"
                )
            elif tool == "image_moderation_action":
                desc = f"违规图片，动作 {action or '已处理'}"
            elif tool in {"image_moderation_recall", "image_moderation_fallback_recall"}:
                desc = "疑似违规图片，已撤回但未计处罚"
            else:
                desc = f"针对性辱骂，第 {args.get('window_count', '?')} 次，已静默撤回"
            status = "成功" if success else "失败"
            facts.append(f"{datetime.fromtimestamp(ts).strftime('%m-%d %H:%M')}：{desc}（{status}）")
            if len(facts) >= limit:
                break
        return facts
    except Exception as e:
        logger.warning(f"moderation_context 查询失败 gid={group_id} uid={user_id}: {e}")
        return []


async def trim_usage_log() -> None:
    """删掉超过 USAGE_LOG_KEEP_DAYS 天的用量与匿名 AI 请求记录。"""
    if _db is None:
        return
    try:
        cutoff = time.time() - USAGE_LOG_KEEP_DAYS * 86400
        async with _write_lock:
            await _db.execute("DELETE FROM usage_log WHERE ts < ?", (cutoff,))
            await _db.execute("DELETE FROM ai_requests WHERE ts < ?", (cutoff,))
            await _db.commit()
    except Exception as e:
        logger.warning(f"usage_log trim 失败: {e}")


# admin_log 保留 90 天(跟 usage_log 一致); agent 操作量不大但月级累积仍需清理
ADMIN_LOG_KEEP_DAYS = 90


async def trim_admin_log() -> None:
    if _db is None:
        return
    try:
        cutoff = time.time() - ADMIN_LOG_KEEP_DAYS * 86400
        async with _write_lock:
            await _db.execute("DELETE FROM admin_log WHERE ts < ?", (cutoff,))
            await _db.commit()
    except Exception as e:
        logger.warning(f"admin_log trim 失败: {e}")


async def outbound_delivery_counts(*, since_ts: float) -> dict[str, int]:
    """Return privacy-safe delivery status counts for operational visibility."""
    rows = await fetch_all(
        """
        SELECT status, COUNT(*) AS count
        FROM outbound_deliveries
        WHERE updated_at >= ?
        GROUP BY status
        """,
        (since_ts,),
    )
    return {str(row[0]): int(row[1]) for row in rows}


async def trim_outbound_deliveries() -> None:
    """Bound ledger growth while retaining ambiguous outcomes for investigation."""
    if _db is None:
        return
    now = time.time()
    try:
        async with _write_lock:
            await _db.execute(
                """
                DELETE FROM outbound_deliveries
                WHERE (status = 'sent' AND updated_at < ?)
                   OR (status IN ('failed', 'blocked') AND updated_at < ?)
                   OR (status = 'uncertain' AND updated_at < ?)
                """,
                (now - 30 * 86400, now - 90 * 86400, now - 180 * 86400),
            )
            await _db.commit()
    except Exception as exc:
        logger.warning(f"outbound_deliveries trim 失败: {exc}")
