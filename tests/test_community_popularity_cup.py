"""人气杯：候选生成、投票流转、冠军结算与解析测试。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from qqbot_app.community.audit import AuditService
from qqbot_app.community.commands import parse_community_command
from qqbot_app.community.domain_events import DomainEventService
from qqbot_app.community.extended_repository import ExtendedCommunityRepository
from qqbot_app.community.migrations import run_migrations
from qqbot_app.community.polls import PollService
from qqbot_app.community.popularity_cup import PopularityCupService
from qqbot_app.community.repository import CommunityRepository
from qqbot_app.community.waifu import load_roster
from qqbot_app.config import get_settings
from qqbot_app.plugin import db
from qqbot_app.plugin.community_extended_plugin import _feature_enabled

T0 = 1_792_000_000.0


@asynccontextmanager
async def cup_database(tmp_path: Path):
    original_db = db._db
    original_path = db.DB_PATH
    original_persist = db._PERSIST_HISTORY
    if original_db is not None:
        await db.close()
    db.DB_PATH = str(tmp_path / "cup.db")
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


def make_service() -> PopularityCupService:
    core = CommunityRepository()
    extended = ExtendedCommunityRepository()
    audit = AuditService(core)
    events = DomainEventService(extended)
    polls = PollService(extended, core, audit, events)
    return PopularityCupService(polls, load_roster)


def test_parse_cup_triggers():
    menu = parse_community_command("人气杯")
    assert menu is not None and menu.namespace == "popularity_cup" and menu.action == "menu"
    start = parse_community_command("人气杯 开始")
    assert start is not None and start.action == "start"
    vote = parse_community_command("人气杯 投 蕾姆")
    assert vote is not None and vote.action == "vote" and vote.args == {"name": "蕾姆"}
    results = parse_community_command("人气杯 结果")
    assert results is not None and results.action == "results"
    finish = parse_community_command("人气杯 结束")
    assert finish is not None and finish.action == "finish"
    for noise in ("人气杯赛", "人气杯投票活动正式开始", "人气"):
        command = parse_community_command(noise)
        assert not (command and command.namespace == "popularity_cup"), noise


def test_default_config_is_off():
    settings = get_settings()
    assert settings.community.features.popularity_cup is False


def test_feature_gate_follows_flag(monkeypatch):
    from qqbot_app.plugin import community_extended_plugin as module

    base = module._SETTINGS
    monkeypatch.setattr(
        module,
        "_SETTINGS",
        replace(base, features=replace(base.features, enabled=True, popularity_cup=True)),
    )
    assert _feature_enabled("popularity_cup")
    monkeypatch.setattr(
        module,
        "_SETTINGS",
        replace(base, features=replace(base.features, enabled=True, popularity_cup=False)),
    )
    assert not _feature_enabled("popularity_cup")


@pytest.mark.asyncio
async def test_lineup_is_deterministic_per_group_day(tmp_path):
    async with cup_database(tmp_path):
        service = make_service()
        a = service.lineup(10001, now=T0)
        b = service.lineup(10001, now=T0 + 3600)  # 同群同日
        c = service.lineup(10001, now=T0 + 86400)  # 次日
        d = service.lineup(10002, now=T0)  # 异群
        assert a.candidates == b.candidates
        assert a.candidates != c.candidates or a.seed_date != c.seed_date
        assert a.candidates != d.candidates  # Chosen fixtures exercise different group seeds.
        assert len(set(a.candidates)) == 8
        roster_names = {ch.name_cn for ch in load_roster().characters}
        assert set(a.candidates) <= roster_names


@pytest.mark.asyncio
async def test_cup_start_vote_and_results_flow(tmp_path):
    async with cup_database(tmp_path):
        service = make_service()
        intro = await service.start(10001, 20001, now=T0)
        assert "人气杯 · 开赛" in intro
        # 投票给第一位候选
        lineup = service.lineup(10001, now=T0)
        vote_text = await service.vote(10001, 30001, lineup.candidates[0], now=T0 + 60)
        assert "投出一票" in vote_text
        # 改票：投给第二位
        await service.vote(10001, 30001, lineup.candidates[1], now=T0 + 120)
        # 未匹配候选 → 可读报错
        with pytest.raises(ValueError, match="候选"):
            await service.vote(10001, 30002, "不存在的角色", now=T0 + 130)
        card = await service.results(10001, now=T0 + 200)
        rendered = str(card)
        assert "人气杯" in rendered and "票" in rendered


@pytest.mark.asyncio
async def test_finish_declares_champion_and_checks_permission(tmp_path):
    async with cup_database(tmp_path):
        service = make_service()
        await service.start(10001, 20001, now=T0)
        lineup = service.lineup(10001, now=T0)
        await service.vote(10001, 30001, lineup.candidates[0], now=T0 + 60)
        await service.vote(10001, 30002, lineup.candidates[0], now=T0 + 70)
        # 非发起者非管理员不能结束
        with pytest.raises(PermissionError):
            await service.finish_cup(10001, 29999, is_admin=False, now=T0 + 80)
        result = await service.finish_cup(10001, 20001, is_admin=False, now=T0 + 90)
        assert "冠军" in result and lineup.candidates[0] in result
        # 结束后结果卡仍可查（closed）
        card = await service.results(10001, now=T0 + 100)
        assert "人气杯" in str(card)


@pytest.mark.asyncio
async def test_only_one_cup_running_per_group(tmp_path):
    async with cup_database(tmp_path):
        service = make_service()
        await service.start(10001, 20001, now=T0)
        with pytest.raises(ValueError, match="人气杯"):
            await service.start(10001, 20002, now=T0 + 30)


@pytest.mark.asyncio
async def test_vote_without_running_cup_fails_readable(tmp_path):
    async with cup_database(tmp_path):
        service = make_service()
        with pytest.raises(ValueError, match="没有进行中的人气杯"):
            await service.vote(10001, 30001, "蕾姆", now=T0)


@pytest.mark.asyncio
async def test_concurrent_start_has_one_durable_cup_across_service_instances(tmp_path):
    import asyncio
    async with cup_database(tmp_path):
        services = [make_service() for _ in range(4)]
        outcomes = await asyncio.gather(*(s.start(1, index+10, now=T0) for index,s in enumerate(services)), return_exceptions=True)
        assert sum(isinstance(o,str) for o in outcomes) == 1
        assert all(isinstance(o,(str,ValueError)) for o in outcomes)
        polls = await ExtendedCommunityRepository().list_polls(1,statuses=('draft','open'))
        assert len(polls) == 1 and polls[0].status == 'open'
        assert (await make_service().running_cup(1,now=T0))[0].id == polls[0].id


@pytest.mark.asyncio
async def test_fake_title_does_not_impersonate_cup_and_history_beyond_twenty_is_visible(tmp_path):
    async with cup_database(tmp_path):
        service = make_service()
        polls = service._polls
        fake = await polls.create(1,2,title='人气杯 · 普通投票', options=['猫','狗'],now=T0)
        await polls.open(1,2,fake.id,now=T0)
        assert await service.running_cup(1,now=T0) is None
        await service.start(1,2,now=T0)
        cup = (await service.running_cup(1,now=T0))[0]
        await service.finish_cup(1,2,is_admin=False,now=T0+1)
        for i in range(22):
            ordinary = await polls.create(1,2,title=f'其他投票{i}',options=['猫','狗'],now=T0+i+2)
            await polls.open(1,2,ordinary.id,now=T0+i+2)
            await polls.close(1,2,ordinary.id,force=True,now=T0+i+3)
        assert (await polls.find_game_poll(1,'popularity_cup',closed=True)).id == cup.id
        assert '人气杯' in str(await service.results(1,now=T0+60))


@pytest.mark.asyncio
async def test_cup_expiry_closes_and_next_game_can_start(tmp_path):
    async with cup_database(tmp_path):
        service = make_service()
        await service.start(1,2,now=T0)
        first = (await service.running_cup(1,now=T0))[0]
        assert first.closes_at == T0+86400
        assert await service.running_cup(1,now=T0+86401) is None
        assert (await service._polls.find_game_poll(1,'popularity_cup',closed=True)).id == first.id
        await service.start(1,3,now=T0+86402)
        assert (await service.running_cup(1,now=T0+86403))[0].id != first.id


@pytest.mark.asyncio
async def test_menu_and_real_adapter(tmp_path,monkeypatch):
    from types import SimpleNamespace

    from qqbot_app.plugin import community_extended_plugin as adapter
    async with cup_database(tmp_path):
        service = make_service()
        monkeypatch.setattr(adapter, 'get_popularity_cup_service',lambda:service)
        base=adapter._SETTINGS
        monkeypatch.setattr(adapter,'_SETTINGS',replace(base,features=replace(base.features,enabled=True,popularity_cup=True)))
        sent=[]
        async def send(_bot,_event,text):
            sent.append(text)
        monkeypatch.setattr(adapter,'_send_text',send)
        event=SimpleNamespace(group_id=1,user_id=2)
        await adapter.handle_extended_command(object(),event,'popularity_cup','menu',{})
        assert '人气杯 开始' in sent[-1]
        assert any('人气杯' in line for line in adapter.extended_help_lines())


@pytest.mark.asyncio
async def test_cup_votes_are_exported_and_privacy_clear_removes_only_own_group(tmp_path):
    async with cup_database(tmp_path):
        service=make_service()
        for gid in [1,9]:
            await service.start(gid,2,now=T0)
            await service.vote(gid,3,service.lineup(gid,now=T0).candidates[0],now=T0+1)
        assert (await service._polls.export_user_data(1,3))[0]['vote']
        await service._polls.clear_user_data(1,3)
        assert (await service._polls.summary(1,(await service.running_cup(1,now=T0))[0].id)).voter_count == 0
        assert (await service._polls.summary(9,(await service.running_cup(9,now=T0))[0].id)).voter_count == 1


@pytest.mark.asyncio
async def test_early_finish_cancels_only_the_exact_cup_close_job(tmp_path):
    async with cup_database(tmp_path):
        service=make_service()
        await service.start(1,2,now=T0)
        cup=(await service.running_cup(1,now=T0))[0]
        await service._polls._jobs.schedule_job(1,'poll.close',f'poll-close:1:{cup.id}0',{'poll_id':cup.id*10},T0+86400,now=T0)
        await service.finish_cup(1,2,is_admin=False,now=T0+1)
        from qqbot_app.plugin import db
        jobs=await db.fetch_all('SELECT dedupe_key,status FROM community_jobs WHERE group_id=1')
        states={row[0]:row[1] for row in jobs}
        assert states[f'poll-close:1:{cup.id}']=='cancelled'
        assert states[f'poll-close:1:{cup.id}0']=='pending'


@pytest.mark.asyncio
async def test_automatic_cup_close_obeys_its_own_gate_and_announces_champion(tmp_path,monkeypatch):
    from types import SimpleNamespace

    from qqbot_app.community import runtime
    async with cup_database(tmp_path):
        service=make_service()
        await service.start(1,2,now=T0)
        cup=(await service.running_cup(1,now=T0))[0]
        await service.vote(1,3,service.lineup(1,now=T0).candidates[0],now=T0+1)
        monkeypatch.setattr(runtime,'_polls',service._polls)
        base=runtime.get_community_settings()
        settings=replace(base,features=replace(base.features,enabled=True,polls=True,popularity_cup=False))
        monkeypatch.setattr(runtime,'get_community_settings',lambda:settings)
        job=SimpleNamespace(group_id=1,payload={'poll_id':cup.id})
        disabled=await runtime._poll_close(job,object())
        assert not disabled.success
        assert (await service._polls.find_game_poll(1,'popularity_cup')).status=='open'
        settings=replace(base,features=replace(base.features,enabled=True,polls=False,popularity_cup=True))
        sent=[]
        async def send(_bot,gid,**kwargs):
            sent.append(kwargs['text'])
            from qqbot_app.community.models import JobResult
            return JobResult(True)
        monkeypatch.setattr(runtime,'_send_claimed_group_text',send)
        assert (await runtime._poll_close(job,object())).success
        assert '人气杯 · 冠军' in sent[-1] and service.lineup(1,now=T0).candidates[0] in sent[-1]
