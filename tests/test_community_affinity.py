"""好感度：等级阈值、每日上限、送礼双限制、委托流程、剧情解锁与解析测试。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from qqbot_app.community.affinity import AffinityService, level_for
from qqbot_app.community.commands import parse_community_command
from qqbot_app.community.extended_repository import ExtendedCommunityRepository
from qqbot_app.community.migrations import run_migrations
from qqbot_app.community.waifu import load_roster
from qqbot_app.config import get_settings
from qqbot_app.plugin import db
from qqbot_app.plugin.community_extended_plugin import _feature_enabled

T0 = 1_792_000_000.0
LOCAL_DATE = "2026-10-15"


def make_service() -> AffinityService:
    return AffinityService(ExtendedCommunityRepository(), load_roster)


def settings_with(**overrides):
    base = get_settings().community
    return replace(
        base,
        affinity_gift_points=2,
        affinity_delegate_points=3,
        affinity_reunion_points=1,
        affinity_daily_cap=10,
        affinity_gift_daily_limit=3,
    ) if not overrides else replace(
        base,
        affinity_gift_points=2,
        affinity_delegate_points=3,
        affinity_reunion_points=1,
        affinity_daily_cap=10,
        affinity_gift_daily_limit=3,
        **overrides,
    )


def patch_affinity_settings(monkeypatch, **overrides):
    from qqbot_app.community import affinity as affinity_module

    s = settings_with(**overrides)
    monkeypatch.setattr(affinity_module, "get_community_settings", lambda: s)
    return s


@asynccontextmanager
async def affinity_database(tmp_path: Path):
    original_db = db._db
    original_path = db.DB_PATH
    original_persist = db._PERSIST_HISTORY
    if original_db is not None:
        await db.close()
    db.DB_PATH = str(tmp_path / "affinity.db")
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


def test_level_thresholds():
    assert [(lvl, thr) for lvl, thr, _ in __import__("qqbot_app.community.models", fromlist=["AFFINITY_LEVELS"]).AFFINITY_LEVELS] == [(1, 0), (2, 5), (3, 15), (4, 30), (5, 60)]
    assert level_for(0) == 1 and level_for(4) == 1 and level_for(5) == 2
    assert level_for(14) == 2 and level_for(15) == 3 and level_for(59) == 4 and level_for(60) == 5


def test_parse_affinity_triggers():
    overview = parse_community_command("好感度")
    assert overview is not None and overview.namespace == "affinity" and overview.action == "overview"
    detail = parse_community_command("好感度 雷姆")
    assert detail is not None and detail.args == {"name": "雷姆"}
    gift = parse_community_command("送礼 雷姆")
    assert gift is not None and gift.action == "gift" and gift.args == {"name": "雷姆"}
    delegate = parse_community_command("角色委托")
    assert delegate is not None and delegate.action == "delegate"
    for noise in ("好感度们", "送礼", "我的好感度是零", "角色委托书"):
        command = parse_community_command(noise)
        assert not (command and command.namespace == "affinity"), noise


def test_resolve_character_prefix_and_ambiguity():
    service = make_service()
    assert service.resolve_character("蕾姆").name_cn == "蕾姆"
    with pytest.raises(ValueError, match="没有叫"):
        service.resolve_character("不存在的角色")
    with pytest.raises(ValueError, match="请告诉小火猴"):
        service.resolve_character("")


def test_feature_gate_follows_flag(monkeypatch):
    from qqbot_app.plugin import community_extended_plugin as module

    base = module._SETTINGS
    monkeypatch.setattr(
        module,
        "_SETTINGS",
        replace(base, features=replace(base.features, enabled=True, affinity=True)),
    )
    assert _feature_enabled("affinity")
    monkeypatch.setattr(
        module,
        "_SETTINGS",
        replace(base, features=replace(base.features, enabled=True, affinity=False)),
    )
    assert not _feature_enabled("affinity")


@pytest.mark.asyncio
async def test_gift_gains_points_and_unlocks_story(tmp_path, monkeypatch):
    async with affinity_database(tmp_path):
        patch_affinity_settings(monkeypatch)
        service = make_service()
        character, item, outcome, story = await service.send_gift(10001, 20001, "蕾姆", now=T0)
        assert character.name_cn == "蕾姆" and item
        assert outcome["kind"] in {"granted", "partial"}
        assert outcome["new_level"] in (1, 2)
        # 送礼每日每角色一次
        character2, _item, outcome2, _ = await service.send_gift(10001, 20001, "蕾姆", now=T0 + 60)
        assert outcome2["kind"] == "gift_already"
        # 换角色可继续送（用户日上限 3 份）：送 2 个不同角色后第 4 次触发 gift_limit
        await service.send_gift(10001, 20001, "艾米莉娅", now=T0 + 120)
        await service.send_gift(10001, 20001, "拉姆", now=T0 + 180)
        _c, _i, outcome3, _s = await service.send_gift(10001, 20001, "碧翠丝", now=T0 + 240)
        assert outcome3["kind"] == "gift_limit"


@pytest.mark.asyncio
async def test_daily_cap_limits_total_points(tmp_path, monkeypatch):
    async with affinity_database(tmp_path):
        patch_affinity_settings(monkeypatch)
        repo = ExtendedCommunityRepository()
        roster = load_roster()
        characters = [c.character_id for c in roster.characters][:6]
        # 6 次委托奖励（每次 3 点）应在 10 点封顶
        granted_total = 0
        for index, cid in enumerate(characters):
            outcome = await repo.apply_affinity_gain(
                10001, 20001, cid,
                gain_kind="delegate", points=3,
                local_date=LOCAL_DATE, daily_cap=10, gift_daily_limit=3,
                now=T0 + index,
            )
            granted_total += outcome.get("granted", 0)
        assert granted_total == 10
        # 封顶后再遇不再加分
        await repo.apply_affinity_gain(
            10001, 20001, characters[0],
            gain_kind="delegate", points=3,
            local_date=LOCAL_DATE, daily_cap=10, gift_daily_limit=3,
            now=T0 + 100,
        )
        row = await repo.get_affinity(10001, 20001, characters[0])
        # 封顶后追加的委托奖励被截断：该角色保持首次获得的 3 点
        assert row is not None and row.points == 3


@pytest.mark.asyncio
async def test_reunion_once_per_character_per_day(tmp_path, monkeypatch):
    async with affinity_database(tmp_path):
        patch_affinity_settings(monkeypatch)
        repo = ExtendedCommunityRepository()
        character = load_roster().characters[0]
        await repo.apply_affinity_gain(
            10001, 20001, character.character_id,
            gain_kind="reunion", points=1,
            local_date=LOCAL_DATE, daily_cap=10, gift_daily_limit=3, now=T0,
        )
        await repo.apply_affinity_gain(
            10001, 20001, character.character_id,
            gain_kind="reunion", points=1,
            local_date=LOCAL_DATE, daily_cap=10, gift_daily_limit=3, now=T0 + 60,
        )
        row = await repo.get_affinity(10001, 20001, character.character_id)
        assert row.points == 1  # 同角色同日只计一次


@pytest.mark.asyncio
async def test_delegate_flow_requires_gift_and_grants_bonus(tmp_path, monkeypatch):
    async with affinity_database(tmp_path):
        patch_affinity_settings(monkeypatch)
        service = make_service()
        character, done = await service.today_delegate(10001, 20001, now=T0)
        # 未送礼时委托无法完成
        assert await service.complete_delegate(10001, 20001, character.character_id, now=T0 + 10) is None
        # 送礼后委托完成并发放奖励
        await service.send_gift(10001, 20001, character.name_cn, now=T0 + 20)
        bonus = await service.complete_delegate(10001, 20001, character.character_id, now=T0 + 30)
        assert bonus is not None and bonus["kind"] in {"granted", "partial"}
        row = await ExtendedCommunityRepository().get_affinity(10001, 20001, character.character_id)
        assert row.points >= 2 + 3
        # 委托当日只算一次
        again = await service.complete_delegate(10001, 20001, character.character_id, now=T0 + 40)
        assert again is None


@pytest.mark.asyncio
async def test_story_unlocks_recorded_once_per_level_path(tmp_path, monkeypatch):
    async with affinity_database(tmp_path):
        patch_affinity_settings(monkeypatch)
        service = make_service()
        repo = ExtendedCommunityRepository()
        character = service.resolve_character("蕾姆")
        # 直接给 5 点跨入 Lv2，gift 路径解锁剧情
        await repo.apply_affinity_gain(
            10001, 20001, character.character_id,
            gain_kind="delegate", points=5,
            local_date=LOCAL_DATE, daily_cap=10, gift_daily_limit=3, now=T0,
        )
        inserted = await repo.record_affinity_story(
            10001, 20001, character.character_id, 2, "gift", now=T0
        )
        again = await repo.record_affinity_story(
            10001, 20001, character.character_id, 2, "gift", now=T0 + 10
        )
        assert inserted is False and again is False  # Gain transaction already recorded this unlock.
        stories = await repo.list_affinity_stories(10001, 20001, character.character_id)
        assert len(stories) == 1 and stories[0].level == 2


@pytest.mark.asyncio
async def test_groups_are_isolated(tmp_path):
    async with affinity_database(tmp_path):
        repo = ExtendedCommunityRepository()
        character = load_roster().characters[0]
        await repo.apply_affinity_gain(
            10001, 20001, character.character_id,
            gain_kind="reunion", points=1,
            local_date=LOCAL_DATE, daily_cap=10, gift_daily_limit=3, now=T0,
        )
        assert await repo.get_affinity(10002, 20001, character.character_id) is None


def test_default_config_is_off():
    settings = get_settings()
    assert settings.community.features.affinity is False


@pytest.mark.asyncio
async def test_draw_touchpoint_records_reunion(tmp_path, monkeypatch):
    async with affinity_database(tmp_path):
        patch_affinity_settings(monkeypatch)
        from qqbot_app.community.waifu import WaifuService

        waifu = WaifuService(ExtendedCommunityRepository(), roster=load_roster())
        affinity = make_service()
        draw = await waifu.draw(10001, 20001, now=T0)
        await affinity.record_reunion(10001, 20001, draw.result.character_id, now=T0)
        row = await ExtendedCommunityRepository().get_affinity(10001, 20001, draw.result.character_id)
        assert row is not None and row.points == 1
        # 换日后再遇 +1
        await affinity.record_reunion(10001, 20001, draw.result.character_id, now=T0 + 86400)
        row = await ExtendedCommunityRepository().get_affinity(10001, 20001, draw.result.character_id)
        assert row.points == 2


@pytest.mark.asyncio
async def test_delegate_with_multiple_bonds_and_concurrent_completion(tmp_path, monkeypatch):
    import asyncio
    async with affinity_database(tmp_path):
        patch_affinity_settings(monkeypatch)
        service = make_service()
        target, _ = await service.today_delegate(1, 2, now=T0)
        other = next(c for c in service.roster().characters if c.character_id != target.character_id)
        await service.send_gift(1, 2, other.name_cn, now=T0)
        await service.send_gift(1, 2, target.name_cn, now=T0)
        results = await asyncio.gather(*(service.complete_delegate(1, 2, target.character_id, now=T0) for _ in range(4)))
        assert sum(r is not None for r in results) == 1
        assert (await service.today_delegate(1, 2, now=T0))[1]
        assert (await service._repository.get_affinity(1, 2, target.character_id)).points == 5


@pytest.mark.asyncio
async def test_clear_and_export_cover_all_affinity_tables_and_isolate_group(tmp_path, monkeypatch):
    async with affinity_database(tmp_path):
        patch_affinity_settings(monkeypatch)
        service = make_service()
        await service.send_gift(1, 2, '蕾姆', now=T0)
        await service.send_gift(9, 2, '蕾姆', now=T0)
        exported = await service.export_user_data(1, 2)
        assert exported['affinity_levels'] and exported['affinity_daily_totals']
        assert all(row['group_id'] == 1 and row['user_id'] == 2 for rows in exported.values() for row in rows)
        await service.clear_user_data(1, 2)
        assert all(not rows for rows in (await service.export_user_data(1, 2)).values())
        assert (await service.export_user_data(9, 2))['affinity_levels']


@pytest.mark.asyncio
async def test_clear_cancels_gain_waiting_for_sql_write_lock(tmp_path, monkeypatch):
    import asyncio
    async with affinity_database(tmp_path):
        patch_affinity_settings(monkeypatch)
        service = make_service()
        await db._write_lock.acquire()
        gift = asyncio.create_task(service.send_gift(1, 2, '蕾姆', now=T0))
        await asyncio.sleep(0)
        clear = asyncio.create_task(service.clear_user_data(1, 2))
        await asyncio.sleep(0)
        db._write_lock.release()
        with pytest.raises(PermissionError, match='画像已清除'):
            await gift
        await clear
        assert all(not rows for rows in (await service.export_user_data(1, 2)).values())


@pytest.mark.asyncio
async def test_bond_upgrades_unlock_story_atomically_and_detail_renders_it(tmp_path, monkeypatch):
    async with affinity_database(tmp_path):
        patch_affinity_settings(monkeypatch)
        service = make_service()
        cid = service.resolve_character('蕾姆').character_id
        for day in range(5):
            await service.record_reunion(1, 2, cid, now=T0 + day * 86400)
        detail = await service.detail(1, 2, '蕾姆')
        assert '虚构小剧场' in detail and '第二次在老地方' in detail and '还需 10 点' in detail


def test_male_roster_and_rem_alias_resolve():
    from qqbot_app.community.husbando import load_husbando_roster
    service = AffinityService(ExtendedCommunityRepository(), load_roster, load_husbando_roster)
    assert service.resolve_character('迪卢克').name_cn.startswith('迪卢克')
    assert service.resolve_character('雷姆').name_cn == '蕾姆'


@pytest.mark.asyncio
async def test_runtime_privacy_commands_export_and_clear_affinity(tmp_path, monkeypatch):
    from qqbot_app.community import runtime
    async with affinity_database(tmp_path):
        patch_affinity_settings(monkeypatch)
        await runtime.initialize()
        await runtime._affinity.send_gift(1, 2, "蕾姆", now=T0)
        exported = await runtime._privacy.export_user_data(1, 2)
        assert exported["affinity"]["affinity_levels"]
        await runtime._privacy.clear_derived_profile(1, 2)
        exported = await runtime._privacy.export_user_data(1, 2)
        assert all(not rows for rows in exported["affinity"].values())


@pytest.mark.asyncio
async def test_clear_does_not_cancel_another_group_or_user_inflight_gain(tmp_path, monkeypatch):
    import asyncio
    async with affinity_database(tmp_path):
        patch_affinity_settings(monkeypatch)
        service = make_service()
        await db._write_lock.acquire()
        pending = asyncio.create_task(service.send_gift(9, 2, '蕾姆', now=T0))
        await asyncio.sleep(0)
        clear = asyncio.create_task(service.clear_user_data(1, 2))
        await asyncio.sleep(0)
        db._write_lock.release()
        assert (await pending)[2]['kind'] == 'granted'
        await clear
        assert (await service.export_user_data(9, 2))['affinity_levels']


@pytest.mark.asyncio
async def test_privacy_clear_during_draw_discards_later_reunion_gain(tmp_path,monkeypatch):
    async with affinity_database(tmp_path):
        patch_affinity_settings(monkeypatch)
        service=make_service()
        old_request=service._scope_guard(1,2)
        await service.clear_user_data(1,2)
        cid=service.resolve_character('蕾姆').character_id
        outcome=await service.record_reunion(1,2,cid,now=T0,guard=old_request)
        assert outcome['kind']=='cancelled'
        assert not (await service.export_user_data(1,2))['affinity_levels']
        # A new explicit request after deletion may create a new bond normally.
        outcome=await service.record_reunion(1,2,cid,now=T0+1)
        assert outcome['kind']=='granted'


@pytest.mark.asyncio
async def test_draw_adapter_keeps_privacy_token_across_draw_await(tmp_path,monkeypatch):
    from types import SimpleNamespace

    from qqbot_app.community.waifu import WaifuService
    from qqbot_app.plugin import community_extended_plugin as adapter
    async with affinity_database(tmp_path):
        patch_affinity_settings(monkeypatch)
        affinity=make_service()
        waifu=WaifuService(ExtendedCommunityRepository(),roster=load_roster())
        class DelayedDraw:
            async def draw(self,gid,uid,**kwargs):
                draw=await waifu.draw(gid,uid,now=T0)
                await affinity.clear_user_data(gid,uid)
                return draw
        monkeypatch.setattr(adapter,'get_waifu_service',lambda:DelayedDraw())
        monkeypatch.setattr(adapter,'get_affinity_service',lambda:affinity)
        base=adapter._SETTINGS
        monkeypatch.setattr(adapter,'_SETTINGS',replace(base,features=replace(base.features,enabled=True,daily_waifu=True,affinity=True,collection_book=False)))
        monkeypatch.setattr(adapter,'has_cached_image',lambda _cid:True)
        async def no_image(*args,**kwargs):
            return None
        monkeypatch.setattr(adapter,'load_character_image',no_image)
        sent=[]
        async def send(_bot,_event,message,**kwargs):
            sent.append(str(message))
        monkeypatch.setattr(adapter.outbound,'send_event',send)
        event=SimpleNamespace(group_id=1,user_id=2,message_id=3)
        await adapter.handle_extended_command(object(),event,'waifu','draw',{})
        assert sent and '今日老婆' in sent[-1]
        assert not (await affinity.export_user_data(1,2))['affinity_levels']
