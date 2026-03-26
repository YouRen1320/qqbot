"""今日老公：名单校验、确定性抽取、持久化与投递回退测试。"""

from __future__ import annotations

import random
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from qqbot_app.community import runtime as community_runtime
from qqbot_app.community.commands import parse_community_command
from qqbot_app.community.extended_repository import ExtendedCommunityRepository
from qqbot_app.community.husbando import HusbandoService, load_husbando_roster, repeat_draw_line
from qqbot_app.community.migrations import run_migrations
from qqbot_app.config import get_settings
from qqbot_app.plugin import db
from qqbot_app.plugin.community_extended_plugin import _feature_enabled
from qqbot_app.plugin.waifu_media import has_cached_image, load_character_image

DATE = "2026-10-03"


@pytest.mark.asyncio
async def test_husbando_result_type_and_waifu_data_are_independent(tmp_path):
    from qqbot_app.community.models import DailyHusbandoResult, DailyWaifuResult
    from qqbot_app.community.waifu import WaifuService

    async with husbando_database(tmp_path):
        repo = ExtendedCommunityRepository()
        husband = service_with_roster(tmp_path)
        wife = WaifuService(repo)
        first = await husband.draw(10001, 20001, now=1_792_000_000.0)
        repeated = await husband.draw(10001, 20001, now=1_792_000_001.0)
        stored = await repo.get_daily_husbando(10001, 20001, first.local_date)
        assert all(isinstance(result, DailyHusbandoResult) for result in (first.result, repeated.result, stored))
        waifu = await wife.draw(10001, 20001, now=1_792_000_002.0)
        assert isinstance(waifu.result, DailyWaifuResult)
        await husband.clear_user_data(10001, 20001)
        assert await repo.get_daily_husbando(10001, 20001, first.local_date) is None
        kept = await repo.get_daily_waifu(10001, 20001, first.local_date)
        assert kept is not None and kept.character_id == waifu.result.character_id


@asynccontextmanager
async def husbando_database(tmp_path):
    original_db = db._db
    original_path = db.DB_PATH
    original_persist = db._PERSIST_HISTORY
    if original_db is not None:
        await db.close()
    db.DB_PATH = str(tmp_path / "husbando.db")
    db._PERSIST_HISTORY = False
    try:
        await db.init()
        await run_migrations(now=100.0)
        yield
    finally:
        await db.close()
        db._db = original_db
        db.DB_PATH = original_path
        db._PERSIST_HISTORY = original_persist


def service_with_roster(tmp_path: Path) -> HusbandoService:
    roster = load_husbando_roster()  # 内置名单本身就是最真实的夹具
    return HusbandoService(ExtendedCommunityRepository(), roster=roster)


def test_builtin_roster_is_structurally_sound():
    roster = load_husbando_roster()
    assert roster.version
    assert len(roster.characters) >= 40
    ids = [item.character_id for item in roster.characters]
    assert len(ids) == len(set(ids))
    for item in roster.characters:
        assert item.character_id > 0
        assert item.name and item.name_cn and item.work
        assert 0 < len(item.intro) <= 80
        assert f"https://bgm.tv/character/{item.character_id}"


def test_parse_husbando_triggers_are_exact_matches():
    for text in ("今日老公", "找老公", "/今日老公", "/找老公", "／找老公"):
        command = parse_community_command(text)
        assert command is not None and command.namespace == "husbando"
        assert command.action == "draw"
    for noise in ("我想找老公", "老婆", "今日老公们", "帮我找老公", "今天天气好"):
        assert parse_community_command(noise) is None


@pytest.mark.asyncio
async def test_draw_is_deterministic_persistent_and_per_day(tmp_path):
    async with husbando_database(tmp_path):
        service = service_with_roster(tmp_path)
        first = await service.draw(10001, 20001, now=1_792_000_000.0)
        assert first.first_today
        assert first.character is not None

        again = await service.draw(10001, 20001, now=1_792_000_600.0)
        assert not again.first_today
        assert again.result.character_id == first.result.character_id
        assert again.result.query_count == 2

        # 结果按“群 + 用户”隔离，另一人独立抽取
        other = await service.draw(10001, 20002, now=1_792_000_900.0)
        assert other.first_today
        # 换日后是全新抽取
        next_day = await service.draw(10001, 20001, now=1_792_086_400.0)
        assert next_day.first_today
        assert next_day.result.local_date != first.result.local_date

        # 进程重启等价于换一个服务实例：持久化结果不变
        restarted = HusbandoService(ExtendedCommunityRepository(), roster=load_husbando_roster())
        after_restart = await restarted.draw(10001, 20001, now=1_792_100_000.0)
        assert after_restart.result.character_id == next_day.result.character_id
        assert not after_restart.first_today

        # 同种子可复现：相同 (群, 用户, 日期) 重放得到同一角色
        replay_rng = random.Random(f"husbando:10001:20001:{first.result.local_date}")
        roster = service.roster()
        expected = roster.characters[replay_rng.randrange(len(roster.characters))]
        assert expected.character_id == first.result.character_id


@pytest.mark.asyncio
async def test_draw_day_boundary_follows_beijing_time(tmp_path):
    async with husbando_database(tmp_path):
        service = service_with_roster(tmp_path)
        settings = get_settings().community
        tz = ZoneInfo(settings.timezone)
        before = datetime(2026, 10, 3, 23, 59, 50, tzinfo=tz).timestamp()
        after = datetime(2026, 10, 4, 0, 0, 10, tzinfo=tz).timestamp()
        assert service.local_date(before) == "2026-10-03"
        assert service.local_date(after) == "2026-10-04"


@pytest.mark.asyncio
async def test_empty_roster_pool_fails_with_readable_error(tmp_path):
    from qqbot_app.community.husbando import HusbandoRoster

    async with husbando_database(tmp_path):
        service = HusbandoService(ExtendedCommunityRepository(), roster=HusbandoRoster("empty-1", ()))
        with pytest.raises(ValueError, match="名单为空"):
            await service.draw(10001, 20001, now=1_792_000_000.0)


@pytest.mark.asyncio
async def test_same_user_in_two_groups_has_independent_results(tmp_path):
    async with husbando_database(tmp_path):
        service = service_with_roster(tmp_path)
        a = await service.draw(10001, 20001, now=1_792_000_000.0)
        b = await service.draw(10002, 20001, now=1_792_000_100.0)
        assert a.first_today and b.first_today
        rows = await db.fetch_all(
            "SELECT group_id FROM husbando_daily_results WHERE user_id = ? AND local_date = ?",
            (20001, a.result.local_date),
        )
        assert {int(row[0]) for row in rows} == {10001, 10002}


@pytest.mark.asyncio
async def test_repeat_draw_line_covers_roster_change(tmp_path):
    async with husbando_database(tmp_path):
        service = service_with_roster(tmp_path)
        character = service.roster().characters[0]
        assert character.name_cn in repeat_draw_line(character)
        assert "明天" in repeat_draw_line(None)


@pytest.mark.asyncio
async def test_export_and_clear_husbando_user_data(tmp_path):
    async with husbando_database(tmp_path):
        service = service_with_roster(tmp_path)
        await service.draw(10001, 20001, now=1_792_000_000.0)
        exported = await service.export_user_data(10001, 20001)
        assert len(exported) == 1
        assert exported[0]["query_count"] == 1

        await service.clear_user_data(10001, 20001)
        assert await service.export_user_data(10001, 20001) == []
        fresh = await service.draw(10001, 20001, now=1_792_000_100.0)
        assert fresh.first_today


@pytest.mark.asyncio
async def test_prune_husbando_history_drops_only_old_rows(tmp_path):
    async with husbando_database(tmp_path):
        repository = ExtendedCommunityRepository()
        await repository.record_daily_husbando(10001, 20001, "2026-01-01", 3, "v1", now=1_000.0)
        await repository.record_daily_husbando(10001, 20002, DATE, 4, "v1", now=1_792_000_000.0)
        deleted = await repository.prune_husbando_history(1_792_000_000.0 - 86400)
        assert deleted == 1
        remaining = await db.fetch_all("SELECT user_id FROM husbando_daily_results")
        assert [int(row[0]) for row in remaining] == [20002]


@pytest.mark.asyncio
async def test_concurrent_first_draw_keeps_single_winner(tmp_path):
    async with husbando_database(tmp_path):
        repository = ExtendedCommunityRepository()
        result, inserted = await repository.record_daily_husbando(
            10001, 20001, DATE, 74243, "v1", now=1_792_000_000.0
        )
        assert inserted and result.character_id == 74243
        result, inserted = await repository.record_daily_husbando(
            10001, 20001, DATE, 20012, "v1", now=1_792_000_100.0
        )
        assert not inserted and result.character_id == 74243
        assert result.query_count == 2


def test_husbando_feature_gate_follows_flag(monkeypatch):
    from qqbot_app.plugin import community_extended_plugin as module

    base = module._SETTINGS
    on = replace(
        base,
        features=replace(base.features, enabled=True, daily_husbando=True),
    )
    off = replace(
        base,
        features=replace(base.features, enabled=True, daily_husbando=False),
    )
    monkeypatch.setattr(module, "_SETTINGS", on)
    assert _feature_enabled("husbando")
    monkeypatch.setattr(module, "_SETTINGS", off)
    assert not _feature_enabled("husbando")


class _FakeImageResponse:
    def __init__(self, content: bytes, status: int = 200):
        self.content = content
        self.status_code = status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError("http error")


class _FakeImageClient:
    payload = b"\xff\xd8\xff" + b"fakejpeg" * 10

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        _FakeImageClient.calls.append(kwargs)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def get(self, url: str) -> _FakeImageResponse:
        _FakeImageClient.urls.append(url)
        return _FakeImageResponse(_FakeImageClient.payload)


_FakeImageClient.calls = []
_FakeImageClient.urls = []


@pytest.mark.asyncio
async def test_character_image_downloads_caches_and_rejects_garbage(tmp_path, monkeypatch):
    from qqbot_app.plugin import waifu_media

    monkeypatch.setattr(waifu_media, "_cache_path", lambda cid: tmp_path / "husbando" / f"{cid}.jpg")
    monkeypatch.setattr(waifu_media.httpx, "AsyncClient", _FakeImageClient)
    _FakeImageClient.calls.clear()
    _FakeImageClient.urls.clear()
    assert not has_cached_image(74243)

    first = await load_character_image(74243, max_mb=8)
    assert first == _FakeImageClient.payload
    assert _FakeImageClient.urls == [
        "https://api.bgm.tv/v0/characters/74243/image?type=large"
    ]
    agent = str(_FakeImageClient.calls[0]["headers"]["User-Agent"])
    assert "https://github.com/YouRen1320/qqbot" in agent

    # 第二次命中本地缓存，不再外呼
    second = await load_character_image(74243, max_mb=8)
    assert second == first
    assert len(_FakeImageClient.urls) == 1
    assert has_cached_image(74243)
    assert not has_cached_image(0)

    # 非 2xx / 非法图片一律回退 None
    assert await load_character_image(0, max_mb=8) is None

    async def broken_get(self, url: str) -> _FakeImageResponse:
        return _FakeImageResponse(b"", status=404)

    monkeypatch.setattr(_FakeImageClient, "get", broken_get)
    assert await load_character_image(86246, max_mb=8) is None


@pytest.mark.asyncio
async def test_handle_husbando_sends_image_first_and_text_on_repeat(tmp_path, monkeypatch):
    from qqbot_app.community.husbando import HusbandoCharacter, HusbandoRoster
    from qqbot_app.plugin import community_extended_plugin as module

    async with husbando_database(tmp_path):
        roster = HusbandoRoster(
            version="test-1",
            characters=(
                HusbandoCharacter(
                    character_id=74243,
                    name="レム",
                    name_cn="五条悟",
                    work="咒术回战",
                    intro="白发最强咒术师，摘下眼罩世界都要抖三抖。",
                ),
            ),
        )
        service = HusbandoService(ExtendedCommunityRepository(), roster=roster)
        monkeypatch.setattr(community_runtime, "_husbando", service)
        monkeypatch.setattr(module, "_SETTINGS", replace(
            module._SETTINGS,
            features=replace(module._SETTINGS.features, enabled=True, daily_husbando=True),
        ))

        async def fake_image(character_id: int, *, max_mb: int) -> bytes | None:
            assert character_id == 74243
            return b"\xff\xd8\xffjpeg"

        monkeypatch.setattr(module, "load_character_image", fake_image)
        sent = []

        async def fake_send_event(bot, event, message, *, source):
            sent.append((message, source))

        monkeypatch.setattr(module.outbound, "send_event", fake_send_event)

        event = SimpleNamespace(group_id=10001, user_id=20001, message_id=4242)
        await module._handle_husbando(None, event, "draw", {})
        assert len(sent) == 1
        message, source = sent[0]
        assert source == "community.husbando"
        rendered = str(message)
        assert "【今日老公】" in rendered
        assert "五条悟" in rendered
        assert "bgm.tv/character/74243" in rendered
        assert "base64://" in rendered  # 首抽带图

        # 当日重复：只回一句短文本，不再发图
        await module._handle_husbando(None, event, "draw", {})
        assert len(sent) == 2
        assert "base64://" not in str(sent[1][0])
        assert "今天签的还是他哦" in str(sent[1][0])


@pytest.mark.asyncio
async def test_handle_husbando_text_only_when_download_quota_denied(tmp_path, monkeypatch):
    from qqbot_app.community.husbando import HusbandoCharacter, HusbandoRoster
    from qqbot_app.plugin import community_extended_plugin as module

    class _DeniedQuotaRepo:
        def __init__(self):
            self.calls = []

        async def consume_media_quota(self, group_id, user_id, action_type, *, cooldown_seconds, now=None):
            self.calls.append((group_id, user_id, action_type, cooldown_seconds))
            return False

    async with husbando_database(tmp_path):
        roster = HusbandoRoster(
            version="test-1",
            characters=(
                HusbandoCharacter(
                    character_id=74243,
                    name="レム",
                    name_cn="五条悟",
                    work="咒术回战",
                    intro="蓝发鬼族女仆。",
                ),
            ),
        )
        service = HusbandoService(ExtendedCommunityRepository(), roster=roster)
        stub = _DeniedQuotaRepo()
        monkeypatch.setattr(community_runtime, "_husbando", service)
        monkeypatch.setattr(module, "get_extended_repository", lambda: stub)
        monkeypatch.setattr(module, "_SETTINGS", replace(
            module._SETTINGS,
            features=replace(module._SETTINGS.features, enabled=True, daily_husbando=True),
        ))

        async def unexpected_download(character_id: int, *, max_mb: int) -> bytes | None:
            raise AssertionError("配额被拒时不应尝试下载")

        monkeypatch.setattr(module, "load_character_image", unexpected_download)
        sent = []

        async def fake_send_event(bot, event, message, *, source):
            sent.append((message, source))

        monkeypatch.setattr(module.outbound, "send_event", fake_send_event)
        event = SimpleNamespace(group_id=10001, user_id=20007, message_id=4247)
        await module._handle_husbando(None, event, "draw", {})
        assert stub.calls == [(10001, 20007, "husbando_image_download", 10)]
        rendered = str(sent[0][0])
        assert "base64://" not in rendered
        assert "【今日老公】" in rendered
        assert "图片传输失败" in rendered


@pytest.mark.asyncio
async def test_handle_husbando_falls_back_to_text_when_image_fails(tmp_path, monkeypatch):
    from qqbot_app.community.husbando import HusbandoCharacter, HusbandoRoster
    from qqbot_app.plugin import community_extended_plugin as module

    async with husbando_database(tmp_path):
        roster = HusbandoRoster(
            version="test-1",
            characters=(
                HusbandoCharacter(
                    character_id=20012,
                    name="殺せんせー",
                    name_cn="杀老师",
                    work="暗杀教室",
                    intro="自称超生物的最强班主任。",
                ),
            ),
        )
        service = HusbandoService(ExtendedCommunityRepository(), roster=roster)
        monkeypatch.setattr(community_runtime, "_husbando", service)

        async def broken_image(character_id: int, *, max_mb: int) -> bytes | None:
            return None

        monkeypatch.setattr(module, "load_character_image", broken_image)
        monkeypatch.setattr(module, "_SETTINGS", replace(
            module._SETTINGS,
            features=replace(module._SETTINGS.features, enabled=True, daily_husbando=True),
        ))
        sent = []

        async def fake_send_event(bot, event, message, *, source):
            sent.append((message, source))

        monkeypatch.setattr(module.outbound, "send_event", fake_send_event)
        event = SimpleNamespace(group_id=10001, user_id=20003, message_id=4243)
        await module._handle_husbando(None, event, "draw", {})
        rendered = str(sent[0][0])
        assert "base64://" not in rendered
        assert "bgm.tv/character/20012" in rendered
        assert "图片传输失败" in rendered
