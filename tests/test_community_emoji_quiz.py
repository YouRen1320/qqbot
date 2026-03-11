"""表情猜角色：emoji 题库校验、emoji 局流程与解析测试。"""

from __future__ import annotations

import pytest

from qqbot_app.community.audit import AuditService
from qqbot_app.community.commands import parse_community_command
from qqbot_app.community.extended_repository import ExtendedCommunityRepository
from qqbot_app.community.genshin_quiz import GenshinQuizService, load_emoji_bank
from qqbot_app.community.repository import CommunityRepository
from qqbot_app.config import get_settings

T0 = 1_792_000_000.0


def make_emoji_service() -> GenshinQuizService:
    return GenshinQuizService(
        ExtendedCommunityRepository(), AuditService(CommunityRepository()), game="emoji"
    )


def test_emoji_bank_is_structurally_sound():
    bank = load_emoji_bank()
    assert bank.version
    assert len(bank.questions) >= 30
    ids = [q.id for q in bank.questions]
    assert len(ids) == len(set(ids))
    for q in bank.questions:
        assert q.category == "emoji"
        assert len(q.options) == 4 and len(set(q.options)) == 4
        assert q.answer in "ABCD"
        assert "bgm.tv/character/" in q.source_url or "表情" in q.explanation


def test_default_config_is_off():
    settings = get_settings()
    assert settings.community.features.emoji_quiz is False


def test_parse_emoji_quiz_trigger():
    command = parse_community_command("表情猜角色")
    assert command is not None and command.namespace == "genshin_quiz"
    assert command.action == "start" and command.args == {"game": "emoji"}
    for noise in ("表情猜角色们", "表情", "猜表情"):
        command = parse_community_command(noise)
        assert not (command and command.args.get("game") == "emoji"), noise


@pytest.mark.asyncio
async def test_emoji_game_full_flow(tmp_path):
    import asyncio
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def db_ctx(path):
        from qqbot_app.community.migrations import run_migrations
        from qqbot_app.plugin import db as db_mod

        original_db = db_mod._db
        original_path = db_mod.DB_PATH
        original_persist = db_mod._PERSIST_HISTORY
        if original_db is not None:
            await db_mod.close()
        db_mod.DB_PATH = str(path)
        db_mod._PERSIST_HISTORY = False
        db_mod._write_lock = asyncio.Lock()
        try:
            await db_mod.init()
            await run_migrations(now=T0)
            yield
        finally:
            await db_mod.close()
            db_mod._db = original_db
            db_mod.DB_PATH = original_path
            db_mod._PERSIST_HISTORY = original_persist

    async with db_ctx(tmp_path / "emoji.db"):
        service = make_emoji_service()
        intro = await service.start(10001, 20001, "阿岳", include_spoiler=False, now=T0)
        assert "表情猜角色" in intro
        ask = await service.tick(10001, now=T0 + 2)
        assert ask is not None and ask["kind"] == "ask"
        assert "表情猜角色" in ask["text"]
        await service.report_delivery(10001, ask, "sent", now=T0 + 2)
        session = await ExtendedCommunityRepository().get_quiz_session(10001)
        assert session.state["game"] == "emoji"
        answer = session.state["current"]["answer"]
        kind, text = await service.answer(10001, 30001, "小美", answer, now=T0 + 5)
        assert kind == "correct" and "+2 分" in text
        settlement = await service.finish_game(10001, 20001, is_admin=False, now=T0 + 20)
        assert "表情猜角色 · 结算" in settlement
