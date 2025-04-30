"""Regression tests for the two independent persisted-history queries."""

from __future__ import annotations

import time

import pytest

from qqbot_app.plugin import db


@pytest.mark.asyncio
async def test_history_recent_and_group_history_since_are_independent(tmp_path, monkeypatch):
    original_db = db._db
    original_persist = db._PERSIST_HISTORY
    original_path = db.DB_PATH
    db._db = None
    db._PERSIST_HISTORY = True
    db.DB_PATH = str(tmp_path / "history.db")
    try:
        await db.init()
        now = time.time()
        await db.append(100, 11, "user", "older group message", now - 200)
        await db.append(100, 12, "assistant", "newer group reply", now - 100)
        await db.append(200, 21, "user", "other group", now - 50)
        await db.append(100, 13, "user", "latest group message", now - 10)

        recent = await db.history_recent(group_id=100, limit=2)
        assert [row["content"] for row in recent] == [
            "latest group message",
            "newer group reply",
        ]
        assert recent[0]["group_id"] == 100
        assert recent[0]["user_id"] == 13
        assert recent[0]["role"] == "user"

        all_recent = await db.history_recent(limit=3)
        assert [row["content"] for row in all_recent] == [
            "latest group message",
            "other group",
            "newer group reply",
        ]

        recap = await db.group_history_since(100, now - 150, limit=100)
        assert [row["content"] for row in recap] == [
            "newer group reply",
            "latest group message",
        ]
        assert recap[0]["user_id"] == 12
        assert recap[0]["role"] == "assistant"
    finally:
        await db.close()
        db._db = original_db
        db._PERSIST_HISTORY = original_persist
        db.DB_PATH = original_path


@pytest.mark.asyncio
async def test_history_queries_fail_closed_without_persistence_or_connection(monkeypatch):
    original_db = db._db
    original_persist = db._PERSIST_HISTORY
    try:
        db._db = None
        db._PERSIST_HISTORY = True
        assert await db.history_recent() == []
        assert await db.group_history_since(100, 0) == []

        db._PERSIST_HISTORY = False
        assert await db.history_recent() == []
        assert await db.group_history_since(100, 0) == []
    finally:
        db._db = original_db
        db._PERSIST_HISTORY = original_persist


@pytest.fixture
async def persistent_dialogue_db(tmp_path, monkeypatch):
    from collections import defaultdict

    from qqbot_app.plugin import state

    await db.close()
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "dialogue.db"))
    monkeypatch.setattr(db, "_PERSIST_HISTORY", True)
    monkeypatch.setattr(state, "dialogue_history", defaultdict(list))
    monkeypatch.setattr(state, "dialogue_thread_id", {})
    monkeypatch.setattr(state, "dialogue_active_until", defaultdict(float))
    monkeypatch.setattr(state, "last_bot_reply_at", defaultdict(float))
    monkeypatch.setattr(state, "dialogue_closed_until", {})
    monkeypatch.setattr(state, "dialogue_scene_after", {})
    await db.init()
    yield state
    await db.close()


async def test_old_dialogue_schema_migrates_without_guessing_delivery(tmp_path, monkeypatch):
    import sqlite3
    from collections import defaultdict

    from qqbot_app.plugin import state

    await db.close()
    path = tmp_path / "legacy.db"
    now = time.time()
    with sqlite3.connect(path) as connection:
        connection.execute(
            """CREATE TABLE dialogue_turns (
                id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL,
                group_id INTEGER NOT NULL, user_id INTEGER NOT NULL, role TEXT NOT NULL,
                content TEXT NOT NULL, source_message_id INTEGER NOT NULL DEFAULT 0, ts REAL NOT NULL
            )"""
        )
        connection.executemany(
            "INSERT INTO dialogue_turns(thread_id, group_id, user_id, role, content, source_message_id, ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [("old-thread", 100, 11, "user", "old question", -200, now - 2),
             ("old-thread", 100, 11, "assistant", "delivery not known", -300, now - 1)],
        )
    monkeypatch.setattr(db, "DB_PATH", str(path))
    monkeypatch.setattr(db, "_PERSIST_HISTORY", True)
    monkeypatch.setattr(state, "dialogue_history", defaultdict(list))
    monkeypatch.setattr(state, "dialogue_thread_id", {})
    monkeypatch.setattr(state, "dialogue_active_until", defaultdict(float))
    monkeypatch.setattr(state, "last_bot_reply_at", defaultdict(float))
    monkeypatch.setattr(state, "dialogue_closed_until", {})
    monkeypatch.setattr(state, "dialogue_scene_after", {})
    try:
        await db.init()
        rows = await db.fetch_all(
            "SELECT id, content, source_message_id, delivery_status, exchange_id, addressing FROM dialogue_turns ORDER BY id"
        )
        assert [tuple(row) for row in rows] == [
            (1, "old question", -200, "legacy_unknown", "", ""),
            (2, "delivery not known", -300, "legacy_unknown", "", ""),
        ]
        await db.warm_load_into_memory()
        assert [turn["content"] for turn in state.dialogue_history[(100, 11)]] == ["old question"]
    finally:
        await db.close()


async def test_warmload_only_latest_active_thread_with_confirmed_assistants(persistent_dialogue_db):
    state = persistent_dialogue_db
    now = time.time()
    await db.append_dialogue_turn("past", 100, 11, "assistant", "old thread", now - 100, delivery_status="sent")
    await db.append_dialogue_turn("current", 100, 11, "user", "new topic", now - 20, source_message_id=-12)
    await db.append_dialogue_turn(
        "current", 100, 11, "assistant", "confirmed reply", now - 19, source_message_id=-13,
        delivery_status="sent", exchange_id="e1", addressing="name",
    )
    for offset, status in enumerate(("uncertain", "blocked", "failed", "legacy_unknown")):
        await db.append_dialogue_turn("current", 100, 11, "assistant", status, now - 10 + offset, delivery_status=status)
    await db.append_dialogue_turn("expired", 100, 12, "user", "expired question", now - 181)
    await db.warm_load_into_memory()
    turns = state.dialogue_history[(100, 11)]
    assert [turn["content"] for turn in turns] == ["new topic", "confirmed reply"]
    assert turns[-1]["source_message_id"] == -13
    assert turns[-1]["exchange_id"] == "e1"
    assert turns[-1]["addressing"] == "name"
    assert state.dialogue_thread_id[(100, 11)] == "current"
    assert (100, 12) not in state.dialogue_thread_id
    assert state.last_bot_reply_at[(100, 11)] == now - 19


async def test_warmload_turn_cap_does_not_delete_archived_turns(persistent_dialogue_db):
    state = persistent_dialogue_db
    now = time.time()
    for index in range(35):
        await db.append_dialogue_turn("active", 100, 11, "user", f"question {index}", now - 40 + index)
    await db.warm_load_into_memory()
    turns = state.dialogue_history[(100, 11)]
    assert len(turns) == 24
    assert turns[0]["content"] == "question 11"
    count = await db.fetch_one("SELECT COUNT(*) FROM dialogue_turns")
    assert count[0] == 35


async def test_exchange_upsert_preserves_creation_time_and_signed_identity(persistent_dialogue_db):
    fields = dict(
        exchange_id="exchange-1", group_id=100, user_id=11, source_message_id=-200,
        thread_id="thread-1", addressing="quote", mode="casual", reply_text="reply",
        delivery_key="chat:exchange-1", created_at=10.0,
    )
    await db.record_chat_exchange(**fields, status="generated", updated_at=11.0)
    fields.update(delivery_key="chat:exchange-1:text", created_at=20.0)
    await db.record_chat_exchange(**fields, status="sent", reply_message_id=-300, updated_at=21.0)
    row = await db.fetch_one(
        "SELECT source_message_id, reply_message_id, status, delivery_key, created_at, updated_at FROM chat_exchanges"
    )
    assert tuple(row) == (-200, -300, "sent", "chat:exchange-1:text", 10.0, 21.0)


async def test_restart_marks_unfinished_exchange_interrupted_without_resend(persistent_dialogue_db):
    await db.record_chat_exchange(
        exchange_id="unfinished", group_id=100, user_id=11, source_message_id=-200,
        thread_id="active", addressing="name", mode="casual", reply_text="not confirmed",
        delivery_key="chat:unfinished", status="generated",
    )
    await db.close()
    await db.init()
    row = await db.fetch_one("SELECT status, reply_message_id FROM chat_exchanges")
    assert tuple(row) == ("interrupted", 0)
    assert await db.fetch_all("SELECT * FROM outbound_deliveries") == []


async def test_new_chat_text_respects_persistence_switch(persistent_dialogue_db, monkeypatch):
    monkeypatch.setattr(db, "_PERSIST_HISTORY", False)
    await db.record_chat_exchange(
        exchange_id="private", group_id=100, user_id=11, source_message_id=0,
        thread_id="active", addressing="name", mode="casual", reply_text="do not save",
        delivery_key="chat:private",
    )
    await db.append_dialogue_turn("active", 100, 11, "assistant", "do not save", time.time(), delivery_status="sent")
    assert await db.fetch_all("SELECT * FROM chat_exchanges") == []
    assert await db.fetch_all("SELECT * FROM dialogue_turns") == []


async def test_restart_does_not_restore_closed_thread_and_keeps_stop_window(persistent_dialogue_db):
    state = persistent_dialogue_db
    now = time.time()
    await db.append_dialogue_turn("closed", 100, 11, "user", "question", now - 10, addressing="direct")
    await db.append_dialogue_turn("closed", 100, 11, "assistant", "reply", now - 9, delivery_status="sent")
    await db.close_dialogue_thread("closed", 100, 11, now - 8)
    await db.close()
    await db.init()
    await db.warm_load_into_memory()
    assert (100, 11) not in state.dialogue_thread_id
    assert state.dialogue_closed_until[(100, 11)] == now - 8 + state.DIALOGUE_THREAD_TTL
    assert state.dialogue_scene_after[(100, 11)] == now - 8
    rows = await db.fetch_all("SELECT content FROM dialogue_turns ORDER BY id")
    assert [row[0] for row in rows] == ["question", "reply"]


async def test_new_direct_thread_after_stop_is_restored_without_suppression(persistent_dialogue_db):
    state = persistent_dialogue_db
    now = time.time()
    await db.append_dialogue_turn("closed", 100, 11, "user", "old question", now - 20, addressing="direct")
    await db.close_dialogue_thread("closed", 100, 11, now - 15)
    await db.append_dialogue_turn("new", 100, 11, "user", "call again", now - 10, addressing="direct")
    await db.append_dialogue_turn("new", 100, 11, "assistant", "new reply", now - 9, delivery_status="sent")
    await db.warm_load_into_memory()
    assert state.dialogue_thread_id[(100, 11)] == "new"
    assert (100, 11) not in state.dialogue_closed_until
    assert [turn["content"] for turn in state.dialogue_history[(100, 11)]] == ["call again", "new reply"]


async def test_old_reply_completing_late_cannot_outrank_new_user_thread(persistent_dialogue_db):
    state = persistent_dialogue_db
    now = time.time()
    await db.append_dialogue_turn("old", 100, 11, "user", "old input", now - 20, addressing="direct")
    await db.close_dialogue_thread("old", 100, 11, now - 15)
    await db.append_dialogue_turn("current", 100, 11, "user", "new input", now - 10, addressing="direct")
    await db.append_dialogue_turn("old", 100, 11, "assistant", "old late completion", now - 1, delivery_status="sent")
    await db.warm_load_into_memory()
    assert state.dialogue_thread_id[(100, 11)] == "current"
    assert [turn["content"] for turn in state.dialogue_history[(100, 11)]] == ["new input"]
    assert (100, 11) not in state.dialogue_closed_until
