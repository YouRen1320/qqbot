"""生日活动：寿星查询、纪念卡幂等领取、事实问答与解析测试。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from qqbot_app.community.birthdays import BirthdayService, _md, validate_birthday
from qqbot_app.community.commands import parse_community_command
from qqbot_app.community.extended_repository import ExtendedCommunityRepository
from qqbot_app.community.migrations import run_migrations
from qqbot_app.community.waifu import load_roster
from qqbot_app.config import get_settings
from qqbot_app.plugin import db
from qqbot_app.plugin.community_extended_plugin import _feature_enabled

T0 = 1_792_000_000.0  # 2026-10-15 前后（北京时间），实际断言以名单生日为准


@asynccontextmanager
async def birthday_database(tmp_path: Path):
    original_db = db._db
    original_path = db.DB_PATH
    original_persist = db._PERSIST_HISTORY
    if original_db is not None:
        await db.close()
    db.DB_PATH = str(tmp_path / "birthdays.db")
    db._PERSIST_HISTORY = False
    import asyncio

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


def make_service() -> BirthdayService:
    return BirthdayService(ExtendedCommunityRepository(), load_roster)


def first_birthday_character():
    roster = load_roster()
    for c in roster.characters:
        if c.birthday:
            return c
    pytest.fail("名单里没有任何生日数据")


def test_builtin_roster_birthdays_are_well_formed():
    roster = load_roster()
    with_birthday = [c for c in roster.characters if c.birthday]
    assert len(with_birthday) >= 40  # 大多数角色应有生日数据
    for c in with_birthday:
        mm, dd = c.birthday.split("-")
        assert 1 <= int(mm) <= 12 and 1 <= int(dd) <= 31


@pytest.mark.asyncio
async def test_today_celebrants_matches_birthday(tmp_path):
    async with birthday_database(tmp_path):
        service = make_service()
        character = first_birthday_character()
        mm, dd = character.birthday.split("-")
        tz = ZoneInfo(get_settings().community.timezone)
        now = datetime(2026, int(mm), int(dd), 12, 0, tzinfo=tz).timestamp()
        celebrants = service.today_celebrants(now=now)
        assert (character, "waifu") in celebrants
        assert _md(now) == character.birthday


@pytest.mark.asyncio
async def test_wish_card_contains_facts_and_quiz(tmp_path):
    async with birthday_database(tmp_path):
        service = make_service()
        character = first_birthday_character()
        text = service.render_wish(character, "waifu", now=T0)
        assert "生日" in text and character.name_cn in text
        assert character.work in text and character.intro in text
        assert f"https://bgm.tv/character/{character.character_id}" in text
        assert "出自哪部作品" in text and "答案：" in text
        # 同一天卡面确定（答案顺序不漂移）
        assert service.render_wish(character, "waifu", now=T0) == text


def test_fact_quiz_places_correct_answer_among_options():
    service = make_service()
    character = first_birthday_character()
    quiz = service._fact_quiz(character, seed_date="10-15")
    assert f"答：{character.work}" not in quiz  # 答案行只有字母，不泄漏选项文本
    assert f"{character.work}" in quiz
    assert quiz.count("   ") >= 4  # 四个选项


@pytest.mark.asyncio
async def test_wish_claim_is_idempotent(tmp_path):
    async with birthday_database(tmp_path):
        repo = ExtendedCommunityRepository()
        character = first_birthday_character()
        local_date = "2026-02-02"
        first = await repo.claim_birthday_wish(10001, 20001, character.character_id, local_date, now=T0)
        second = await repo.claim_birthday_wish(10001, 20001, character.character_id, local_date, now=T0 + 60)
        assert first is True and second is False
        # 不同角色/不同群/不同日期互不影响
        assert await repo.claim_birthday_wish(10001, 20001, character.character_id + 1, local_date, now=T0 + 70)
        assert await repo.claim_birthday_wish(10002, 20001, character.character_id, local_date, now=T0 + 80)
        assert await repo.claim_birthday_wish(10001, 20001, character.character_id, "2026-02-03", now=T0 + 90)


@pytest.mark.asyncio
async def test_prune_birthday_wishes(tmp_path):
    async with birthday_database(tmp_path):
        repo = ExtendedCommunityRepository()
        character = first_birthday_character()
        await repo.claim_birthday_wish(10001, 20001, character.character_id, "2026-01-01", now=1_000.0)
        await repo.claim_birthday_wish(10001, 20002, character.character_id, "2026-01-02", now=2_000.0)
        deleted = await repo.prune_birthday_wishes(1_500.0)
        assert deleted == 1


def test_parse_birthday_triggers():
    command = parse_community_command("今日生日")
    assert command is not None and command.namespace == "birthdays" and command.action == "today"
    for noise in ("今日生日会", "生日快乐", "我的生日", "/今日生日快乐"):
        command = parse_community_command(noise)
        assert not (command and command.namespace == "birthdays"), noise


def test_birthday_feature_gate_follows_flag(monkeypatch):
    from qqbot_app.plugin import community_extended_plugin as module

    base = module._SETTINGS
    monkeypatch.setattr(
        module,
        "_SETTINGS",
        replace(base, features=replace(base.features, enabled=True, birthdays=True)),
    )
    assert _feature_enabled("birthdays")
    monkeypatch.setattr(
        module,
        "_SETTINGS",
        replace(base, features=replace(base.features, enabled=True, birthdays=False)),
    )
    assert not _feature_enabled("birthdays")


@pytest.mark.parametrize("value", ["13-01", "02-30", "04-31", "00-10", "2-02", "hello"])
def test_invalid_calendar_birthdays_are_rejected(value):
    with pytest.raises(ValueError, match="有效"):
        validate_birthday(value)


def test_upcoming_uses_calendar_days_and_handles_leap_years():
    character = replace(first_birthday_character(), birthday="02-29")
    service = BirthdayService(None, lambda: SimpleNamespace(characters=(character,)))
    tz = ZoneInfo(get_settings().community.timezone)
    now = datetime(2027, 12, 31, tzinfo=tz).timestamp()
    assert service.upcoming_celebrants(now=now)[0][2] == 60
    assert service.local_date(now=now) == "2027-12-31"
    ordinary = replace(character, birthday="01-01")
    service = BirthdayService(None, lambda: SimpleNamespace(characters=(ordinary,)))
    assert service.upcoming_celebrants(now=now)[0][2] == 1
    assert service.upcoming_celebrants(now=datetime(2028, 1, 1, 12, tzinfo=tz).timestamp())[0][2] == 0


@pytest.mark.asyncio
async def test_real_birthday_handler_claims_once_and_falls_back_without_image(tmp_path, monkeypatch):
    from qqbot_app.plugin import community_extended_plugin as module

    async with birthday_database(tmp_path):
        service = make_service()
        character = first_birthday_character()
        month, day = map(int, character.birthday.split("-"))
        now = datetime(2028, month, day, 12, tzinfo=ZoneInfo(get_settings().community.timezone)).timestamp()
        repo = ExtendedCommunityRepository()
        monkeypatch.setattr(module.time, "time", lambda: now)
        monkeypatch.setattr(module, "get_birthdays_service", lambda: service)
        monkeypatch.setattr(module, "get_extended_repository", lambda: repo)
        monkeypatch.setattr(module, "has_cached_image", lambda _: True)
        monkeypatch.setattr(module, "load_character_image", AsyncMock(return_value=None))
        send, text_send = AsyncMock(), AsyncMock()
        monkeypatch.setattr(module.outbound, "send_event", send)
        monkeypatch.setattr(module, "_send_text", text_send)
        event = SimpleNamespace(group_id=10001, user_id=20001, message_id=42)
        await module._handle_birthdays(None, event, "today", {})
        count = len(service.today_celebrants(now=now))
        assert send.await_count == count and count > 0
        await module._handle_birthdays(None, event, "today", {})
        assert send.await_count == count and text_send.await_count == count
        assert "不会重复生成" in text_send.await_args.args[2]
        assert all(not any(s.type == "image" for s in call.args[2]) for call in send.await_args_list)


@pytest.mark.asyncio
async def test_runtime_birthday_rosters_and_privacy_are_complete(tmp_path):
    from qqbot_app.community import runtime

    async with birthday_database(tmp_path):
        ready = runtime._ready
        try:
            await runtime.initialize()
            assert len(runtime.get_birthdays_service().all_characters()) == 127
            repo = ExtendedCommunityRepository()
            for gid, uid in ((10001, 20001), (10002, 20001), (10001, 20002)):
                await repo.claim_birthday_wish(gid, uid, 35615, "2026-02-02", now=T0)
            privacy = runtime.get_privacy_service()
            assert len((await privacy.export_user_data(10001, 20001))["birthdays"]) == 1
            await privacy.clear_derived_profile(10001, 20001)
            assert (await privacy.export_user_data(10001, 20001))["birthdays"] == []
            assert len(await repo.export_user_birthday_wishes(10002, 20001)) == 1
            assert len(await repo.export_user_birthday_wishes(10001, 20002)) == 1
        finally:
            runtime._ready = ready
