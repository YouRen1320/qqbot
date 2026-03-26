"""收藏册：登记幂等、套装进度、排行、隐私与解析测试。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from qqbot_app.community.collection import SET_DEFINITIONS, CollectionService
from qqbot_app.community.commands import parse_community_command
from qqbot_app.community.extended_repository import ExtendedCommunityRepository
from qqbot_app.community.husbando import load_husbando_roster
from qqbot_app.community.migrations import run_migrations
from qqbot_app.community.waifu import load_roster
from qqbot_app.config import get_settings
from qqbot_app.plugin import db
from qqbot_app.plugin.community_extended_plugin import _feature_enabled

T0 = 1_792_000_000.0


@asynccontextmanager
async def collection_database(tmp_path: Path):
    original_db = db._db
    original_path = db.DB_PATH
    original_persist = db._PERSIST_HISTORY
    if original_db is not None:
        await db.close()
    db.DB_PATH = str(tmp_path / "collection-book.db")
    db._PERSIST_HISTORY = False
    # pytest-asyncio gives each test a fresh loop; rebuild the module-level write
    # lock inside this loop so concurrent transactions do not hit a stale binding.
    db._write_lock = asyncio.Lock()
    try:
        await db.init()
        await run_migrations(now=T0)
        yield
    finally:
        await db.close()
        db._db = original_db
        db.DB_PATH = original_path
        db._PERSIST_HISTORY = original_persist


def make_service() -> CollectionService:
    return CollectionService(
        ExtendedCommunityRepository(), {"waifu": load_roster, "husbando": load_husbando_roster}
    )


def test_parse_collection_triggers():
    mine = parse_community_command("我的收藏")
    assert mine is not None and mine.namespace == "collection" and mine.action == "mine"
    ranking = parse_community_command("收藏榜")
    assert ranking is not None and ranking.namespace == "collection" and ranking.action == "ranking"
    for noise in ("我的收藏册", "收藏榜第一名", "收藏", "/我的收藏XX"):
        command = parse_community_command(noise)
        assert not (command and command.namespace == "collection"), noise


def test_collection_feature_gate_follows_flag(monkeypatch):
    from qqbot_app.plugin import community_extended_plugin as module

    base = module._SETTINGS
    monkeypatch.setattr(
        module,
        "_SETTINGS",
        replace(base, features=replace(base.features, enabled=True, collection_book=True)),
    )
    assert _feature_enabled("collection")
    monkeypatch.setattr(
        module,
        "_SETTINGS",
        replace(base, features=replace(base.features, enabled=True, collection_book=False)),
    )
    assert not _feature_enabled("collection")


def test_default_config_is_off():
    settings = get_settings()
    assert settings.community.features.collection_book is False


@pytest.mark.asyncio
async def test_meet_recording_is_idempotent(tmp_path):
    async with collection_database(tmp_path):
        repo = ExtendedCommunityRepository()
        await repo.record_partner_meet("waifu", 10001, 20001, 35615, "daily", now=T0)
        await repo.record_partner_meet("waifu", 10001, 20001, 35615, "daily", now=T0 + 60)
        rows = await repo.list_partner_collection("waifu", 10001, 20001)
        assert len(rows) == 1
        assert rows[0].meet_count == 2
        assert rows[0].source == "daily"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["waifu", "husbando"])
@pytest.mark.parametrize("enabled", [False, True])
async def test_draw_command_records_only_when_collection_enabled(tmp_path, monkeypatch, kind, enabled):
    async with collection_database(tmp_path):
        from qqbot_app.community.husbando import HusbandoService
        from qqbot_app.community.waifu import WaifuService
        from qqbot_app.plugin import community_extended_plugin as module

        repo = ExtendedCommunityRepository()
        service = (WaifuService(repo, roster=load_roster()) if kind == "waifu" else
                   HusbandoService(repo, roster=load_husbando_roster()))
        monkeypatch.setattr(module, "_SETTINGS", replace(module._SETTINGS,
            features=replace(module._SETTINGS.features, enabled=True, collection_book=enabled)))
        monkeypatch.setattr(module, f"get_{kind}_service", lambda: service)
        monkeypatch.setattr(module, "get_collection_service", make_service)
        monkeypatch.setattr(module, "has_cached_image", lambda _: True)
        monkeypatch.setattr(module, "load_character_image", AsyncMock(return_value=None))
        monkeypatch.setattr(module, "_send_text", AsyncMock())
        sender = AsyncMock()
        monkeypatch.setattr(module.outbound, "send_event", sender)
        handler = getattr(module, f"_handle_{kind}")
        for uid, theme in ((20001, ""), (20002, "原神")):
            event = SimpleNamespace(group_id=10001, user_id=uid, message_id=42)
            for _ in range(2):
                await handler(None, event, "draw", {"theme": theme})
            draw = await service.draw(10001, uid, theme=theme)
            rows = await repo.list_partner_collection(kind, 10001, uid)
            if enabled:
                assert len(rows) == 1 and rows[0].character_id == draw.result.character_id
                assert rows[0].meet_count == 2
                assert rows[0].source == (f"theme:{theme}" if theme else "daily")
            else:
                assert rows == []
        assert sender.await_count == 2  # new cards; repeats use the short-text path


@pytest.mark.asyncio
async def test_groups_are_isolated(tmp_path):
    async with collection_database(tmp_path):
        repo = ExtendedCommunityRepository()
        await repo.record_partner_meet("waifu", 10001, 20001, 35615, "daily", now=T0)
        rows = await repo.list_partner_collection("waifu", 10002, 20001)
        assert rows == []


@pytest.mark.asyncio
async def test_set_completion_all_mode_is_idempotent(tmp_path):
    async with collection_database(tmp_path):
        service = make_service()
        repo = ExtendedCommunityRepository()
        roster = load_roster()
        white_hair_ids = [c.character_id for c in roster.characters if "白毛" in c.tags]
        now = T0
        for index, cid in enumerate(white_hair_ids):
            await repo.record_partner_meet("waifu", 10001, 20001, cid, "daily", now=now + index)
            await service._refresh_set_progress(10001, 20001, "waifu", now=now + index)
        completed = await repo.completed_partner_sets("waifu", 10001, 20001)
        assert "white_hair" in completed
        # 已完成集合再次刷新不会重复记录（幂等）
        await service._refresh_set_progress(10001, 20001, "waifu", now=now + 999)
        rows = await db.fetch_all(
            "SELECT set_key FROM partner_set_progress WHERE set_key = 'white_hair'"
        )
        assert len(rows) == 1


@pytest.mark.asyncio
async def test_threshold_set_requires_minimum_meets(tmp_path):
    async with collection_database(tmp_path):
        service = make_service()
        repo = ExtendedCommunityRepository()
        roster = load_roster()
        game_ids = [c.character_id for c in roster.characters if "游戏" in c.tags]
        threshold = next(
            d.threshold for d in SET_DEFINITIONS if d.key == "game_fan"
        )
        for index, cid in enumerate(game_ids[: threshold - 1]):
            await repo.record_partner_meet("waifu", 10001, 20001, cid, "daily", now=T0 + index)
            await service._refresh_set_progress(10001, 20001, "waifu", now=T0 + index)
        assert "game_fan" not in await repo.completed_partner_sets("waifu", 10001, 20001)
        # 补齐到门槛
        for index, cid in enumerate(game_ids[threshold - 1 : threshold]):
            await repo.record_partner_meet("waifu", 10001, 20001, cid, "daily", now=T0 + 100 + index)
            await service._refresh_set_progress(10001, 20001, "waifu", now=T0 + 100 + index)
        assert "game_fan" in await repo.completed_partner_sets("waifu", 10001, 20001)


@pytest.mark.asyncio
async def test_ranking_orders_by_distinct_characters(tmp_path):
    async with collection_database(tmp_path):
        repo = ExtendedCommunityRepository()
        roster = load_roster()
        ids = [c.character_id for c in roster.characters][:5]
        # 20001 收 3 位，20002 收 5 位
        for cid in ids[:3]:
            await repo.record_partner_meet("waifu", 10001, 20001, cid, "daily", now=T0)
        for cid in ids:
            await repo.record_partner_meet("waifu", 10001, 20002, cid, "daily", now=T0)
        rows = await repo.list_partner_collection_ranking("waifu", 10001)
        assert [row.user_id for row in rows] == [20002, 20001]
        assert [row.distinct for row in rows] == [5, 3]


@pytest.mark.asyncio
async def test_privacy_export_and_clear(tmp_path):
    async with collection_database(tmp_path):
        service = make_service()
        repo = ExtendedCommunityRepository()
        await repo.record_partner_meet("waifu", 10001, 20001, 35615, "daily", now=T0)
        exported = await service.export_user_data(10001, 20001)
        assert len(exported) == 1 and exported[0]["character_id"] == 35615
        await service.clear_user_data(10001, 20001)
        assert await service.export_user_data(10001, 20001) == []


@pytest.mark.asyncio
async def test_collection_ranking_filters_privacy_before_limit(tmp_path):
    from qqbot_app.community.repository import CommunityRepository

    async with collection_database(tmp_path):
        repo = ExtendedCommunityRepository()
        for uid in (20001, 20002):
            await repo.record_partner_meet("waifu", 10001, uid, 35615, "daily", now=T0)
        await CommunityRepository().set_privacy(10001, 20001, {"allow_public_stats": False}, now=T0)
        rows = await repo.list_partner_collection_ranking("waifu", 10001, limit=1)
        assert [row.user_id for row in rows] == [20002]
        await repo.record_partner_meet("waifu", 10002, 20001, 35615, "daily", now=T0)
        assert [r.user_id for r in await repo.list_partner_collection_ranking("waifu", 10002)] == [20001]


@pytest.mark.asyncio
async def test_clear_during_set_refresh_does_not_restore_completion(tmp_path, monkeypatch):
    async with collection_database(tmp_path):
        repo = ExtendedCommunityRepository()
        service = CollectionService(repo, {"waifu": load_roster, "husbando": load_husbando_roster})
        ids = [c.character_id for c in load_roster().characters if "白毛" in c.tags]
        for cid in ids:
            await repo.record_partner_meet("waifu", 10001, 20001, cid, "daily", now=T0)
        original = repo.mark_partner_set_completed

        async def clear_then_finish(*args, **kwargs):
            await repo.clear_user_collections(10001, 20001)
            return await original(*args, **kwargs)

        monkeypatch.setattr(repo, "mark_partner_set_completed", clear_then_finish)
        await service._refresh_set_progress(10001, 20001, "waifu", now=T0)
        assert await repo.list_partner_collection("waifu", 10001, 20001) == []
        assert await repo.export_user_collection_sets(10001, 20001) == []


@pytest.mark.asyncio
async def test_collection_failure_preserves_draw_reply(tmp_path, monkeypatch):
    from qqbot_app.community.waifu import WaifuService
    from qqbot_app.plugin import community_extended_plugin as module

    async with collection_database(tmp_path):
        service = WaifuService(ExtendedCommunityRepository(), roster=load_roster())
        monkeypatch.setattr(module, "get_waifu_service", lambda: service)
        monkeypatch.setattr(module, "_SETTINGS", replace(module._SETTINGS,
            features=replace(module._SETTINGS.features, enabled=True, collection_book=True)))
        collection = SimpleNamespace(record_meet=AsyncMock(side_effect=RuntimeError("offline")))
        monkeypatch.setattr(module, "get_collection_service", lambda: collection)
        monkeypatch.setattr(module, "has_cached_image", lambda _: True)
        monkeypatch.setattr(module, "load_character_image", AsyncMock(return_value=None))
        send = AsyncMock()
        monkeypatch.setattr(module.outbound, "send_event", send)
        await module._handle_waifu(None, SimpleNamespace(group_id=10001, user_id=20001, message_id=42), "draw", {})
        assert send.await_count == 1
        assert (await service.draw(10001, 20001)).first_today is False
