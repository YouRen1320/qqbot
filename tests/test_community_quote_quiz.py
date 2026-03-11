"""台词猜角色：quote 题库校验、互斥开局、答题判定与解析测试。"""

from __future__ import annotations

import pytest

from qqbot_app.community.audit import AuditService
from qqbot_app.community.commands import parse_community_command
from qqbot_app.community.extended_repository import ExtendedCommunityRepository
from qqbot_app.community.genshin_quiz import GenshinQuizService, load_quote_bank
from qqbot_app.community.repository import CommunityRepository
from qqbot_app.config import get_settings

T0 = 1_792_000_000.0


def make_quote_service() -> GenshinQuizService:
    return GenshinQuizService(
        ExtendedCommunityRepository(), AuditService(CommunityRepository()), game="quote"
    )


def test_quote_bank_is_structurally_sound():
    bank = load_quote_bank()
    assert bank.version
    assert len(bank.questions) >= 30
    ids = [q.id for q in bank.questions]
    assert len(ids) == len(set(ids))
    for q in bank.questions:
        assert len(q.options) == 4 and len(set(q.options)) == 4
        assert q.answer in "ABCD"
        assert len(q.question.strip()) >= 5 and len(q.explanation.strip()) >= 5


def test_quote_bank_has_at_least_30_and_answer_within_options():
    bank = load_quote_bank()
    for q in bank.questions:
        assert q.options["ABCD".index(q.answer)]  # 答案对应的选项非空


def test_parse_quote_quiz_trigger():
    command = parse_community_command("台词猜角色")
    assert command is not None and command.namespace == "genshin_quiz"
    assert command.action == "start" and command.args == {"game": "quote"}
    for noise in ("台词猜", "台词猜角色们", "猜台词"):
        command = parse_community_command(noise)
        assert not (command and command.args.get("game") == "quote"), noise


def test_default_config_is_off():
    settings = get_settings()
    assert settings.community.features.quote_quiz is False


@pytest.mark.asyncio
async def test_quote_game_full_flow(tmp_path):
    from qqbot_app.community.migrations import run_migrations
    from qqbot_app.plugin import db

    original_db = db._db
    original_path = db.DB_PATH
    original_persist = db._PERSIST_HISTORY
    import asyncio

    if original_db is not None:
        await db.close()
    db.DB_PATH = str(tmp_path / "quote.db")
    db._PERSIST_HISTORY = False
    db._write_lock = asyncio.Lock()
    try:
        await db.init()
        await run_migrations(now=T0)
        service = make_quote_service()
        # 开局
        intro = await service.start(10001, 20001, "阿岳", include_spoiler=False, now=T0)
        assert "台词猜角色" in intro
        # 出第 1 题
        ask = await service.tick(10001, now=T0 + 2)
        assert ask is not None and ask["kind"] == "ask"
        assert "台词猜角色" in ask["text"] or "出自哪位角色" in ask["text"]
        await service.report_delivery(10001, ask, "sent", now=T0 + 2)
        # 读当前题答案并答对
        session = await ExtendedCommunityRepository().get_quiz_session(10001)
        assert session.state["game"] == "quote"
        answer = session.state["current"]["answer"]
        kind, text = await service.answer(10001, 30001, "小美", answer, now=T0 + 5)
        assert kind == "correct" and "+2 分" in text
        # 重复答题
        kind2, _ = await service.answer(10001, 30002, "路人", answer, now=T0 + 6)
        assert kind2 == "missed"
        # 结算（提前结束走同一结算）
        settlement = await service.finish_game(10001, 20001, is_admin=False, now=T0 + 20)
        assert "结算" in settlement
    finally:
        await db.close()
        db._db = original_db
        db.DB_PATH = original_path
        db._PERSIST_HISTORY = original_persist


@pytest.mark.asyncio
async def test_quote_and_genshin_games_are_mutually_exclusive(tmp_path):
    from qqbot_app.community.genshin_quiz import load_bank
    from qqbot_app.community.migrations import run_migrations
    from qqbot_app.plugin import db

    original_db = db._db
    original_path = db.DB_PATH
    original_persist = db._PERSIST_HISTORY
    import asyncio

    if original_db is not None:
        await db.close()
    db.DB_PATH = str(tmp_path / "mutual.db")
    db._PERSIST_HISTORY = False
    db._write_lock = asyncio.Lock()
    try:
        await db.init()
        await run_migrations(now=T0)
        quote_service = make_quote_service()
        genshin_service = GenshinQuizService(
            ExtendedCommunityRepository(), AuditService(CommunityRepository()), bank=load_bank()
        )
        await quote_service.start(10001, 20001, "阿岳", include_spoiler=False, now=T0)
        # 原神问答在台词局进行中开局 → 互斥拒绝
        with pytest.raises(ValueError, match="进行中"):
            await genshin_service.start(10001, 20002, "小美", include_spoiler=False, now=T0 + 5)
        # 反向同理
        await quote_service.finish_game(10001, 20001, is_admin=False, now=T0 + 10)
        # 冷却结束后原神问答可开；反向验证台词局再开被互斥拒绝
        await genshin_service.start(10001, 20002, "小美", include_spoiler=False, now=T0 + 615)
        with pytest.raises(ValueError, match="进行中"):
            await quote_service.start(10001, 20001, "阿岳", include_spoiler=False, now=T0 + 616)
    finally:
        await db.close()
        db._db = original_db
        db.DB_PATH = original_path
        db._PERSIST_HISTORY = original_persist


@pytest.mark.asyncio
async def test_real_command_adapter_starts_quote_with_genshin_disabled(tmp_path, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace

    from test_community_genshin_quiz import quiz_database

    from qqbot_app.plugin import community_extended_plugin as adapter
    async with quiz_database(tmp_path):
        service = GenshinQuizService(ExtendedCommunityRepository(), AuditService(CommunityRepository()))
        monkeypatch.setattr(adapter, 'get_genshin_quiz_service', lambda: service)
        base = adapter._SETTINGS
        monkeypatch.setattr(adapter, '_SETTINGS', replace(base, features=replace(base.features, enabled=True, genshin_quiz=False, quote_quiz=True)))
        sent = []
        async def send(_bot, _event, text):
            sent.append(text)
        monkeypatch.setattr(adapter, '_send_text', send)
        event = SimpleNamespace(group_id=10001, user_id=20001, sender=SimpleNamespace(card='玩家', nickname='玩家'))
        await adapter.handle_extended_command(object(), event, 'genshin_quiz', 'start', {'game':'quote'})
        assert '台词猜角色' in sent[-1]
        assert (await service._repository.get_quiz_session(10001)).state['game'] == 'quote'
        await adapter.handle_extended_command(object(), event, 'genshin_quiz', 'start', {})
        assert '没有在本群开启' in sent[-1]


@pytest.mark.asyncio
async def test_pacer_advances_only_the_enabled_game_and_resumes_quote_after_restart(tmp_path, monkeypatch):
    from dataclasses import replace

    from test_community_genshin_quiz import quiz_database

    from qqbot_app.community import runtime
    from qqbot_app.plugin import outbound
    async with quiz_database(tmp_path):
        repo = ExtendedCommunityRepository()
        starter = GenshinQuizService(repo, AuditService(CommunityRepository()))
        await starter.start(10001, 20001, '玩家', include_spoiler=False, game='quote', now=T0)
        await starter.start(10002, 20002, '玩家', include_spoiler=False, now=T0)
        # Fresh default service must use the saved game kind, not its constructor default.
        resumed = GenshinQuizService(repo, AuditService(CommunityRepository()))
        monkeypatch.setattr(runtime, '_genshin_quiz', resumed)
        base = runtime.get_community_settings()
        settings = replace(base, features=replace(base.features, enabled=True, genshin_quiz=False, quote_quiz=True))
        monkeypatch.setattr(runtime, 'get_community_settings', lambda: settings)
        monkeypatch.setattr(runtime.time, 'time', lambda: T0+2)
        sent = []
        async def send(_bot, gid, message, **kwargs):
            sent.append((gid,str(message)))
        monkeypatch.setattr(outbound, 'send_group', send)
        assert await runtime.run_quiz_tick(object(), now=T0+2) == 1
        assert len(sent) == 1 and sent[0][0] == 10001 and '台词猜角色' in sent[0][1]
        assert (await repo.get_quiz_session(10002)).round_no == 0
        settings = replace(base, features=replace(base.features, enabled=True, genshin_quiz=True, quote_quiz=False))
        assert await runtime.run_quiz_tick(object(), now=T0+3) == 1
        assert sent[-1][0] == 10002


@pytest.mark.asyncio
async def test_quote_settlement_uses_quote_label(tmp_path):
    from test_community_genshin_quiz import quiz_database
    async with quiz_database(tmp_path):
        service = make_quote_service()
        await service.start(1, 2, '玩家', include_spoiler=False, now=T0)
        settlement = await service.finish_game(1, 2, is_admin=False, now=T0+1)
        assert '【台词猜角色 · 结算】' in settlement
