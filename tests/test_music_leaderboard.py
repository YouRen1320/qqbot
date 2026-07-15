"""点歌榜: db 记录与统计的集成测试(临时db)。"""

from __future__ import annotations

import time

import pytest

from qqbot_app.plugin import db


@pytest.fixture()
async def temp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test_music.db"))
    await db.init()
    yield
    await db.close() if hasattr(db, "close") else None


async def test_music_leaderboard_empty(temp_db):
    songs, users = await db.music_leaderboard(12345)
    assert songs == []
    assert users == []


async def test_music_request_and_leaderboard(temp_db):
    now = time.time()
    old_ts = now - 30 * 86400  # 30天前, 应被排除
    await db.add_music_request(12345, 100, "晴天", "周杰伦", "qq_soso")
    await db.add_music_request(12345, 100, "晴天", "周杰伦", "qq_soso")
    await db.add_music_request(12345, 200, "丑八怪", "薛之谦", "qq_soso")
    # 直接写一条 30 天前的旧记录
    async with db._write_lock:
        await db._db.execute(
            "INSERT INTO music_requests(group_id, user_id, song_name, singer, source, ts) VALUES(?,?,?,?,?,?)",
            (12345, 100, "老歌", "老人", "kugou", old_ts),
        )
        await db._db.commit()

    songs, users = await db.music_leaderboard(12345, days=7)
    assert len(songs) == 2
    assert songs[0]["song_name"] == "晴天" and songs[0]["c"] == 2
    assert songs[1]["song_name"] == "丑八怪"
    assert users[0]["user_id"] == 100 and users[0]["c"] == 2
    # 其他群不串数据
    songs2, _ = await db.music_leaderboard(99999)
    assert songs2 == []
