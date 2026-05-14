"""Coverage for the complete Release 2-4 community ecosystem."""

from __future__ import annotations

import io
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from qqbot_app.community import achievements as achievements_module
from qqbot_app.community import capsules as capsules_module
from qqbot_app.community import knowledge as knowledge_module
from qqbot_app.community import media_actions as media_module
from qqbot_app.community import pet as pet_module
from qqbot_app.community import polls as polls_module
from qqbot_app.community.achievements import AchievementService
from qqbot_app.community.audit import AuditService
from qqbot_app.community.capsules import CapsuleService, parse_delivery_time
from qqbot_app.community.domain_events import DomainEventService, stable_event_id
from qqbot_app.community.extended_commands import parse_extended_command
from qqbot_app.community.extended_repository import ExtendedCommunityRepository
from qqbot_app.community.games import engine as games_module
from qqbot_app.community.games.engine import GameService
from qqbot_app.community.knowledge import KnowledgeService, contains_probable_secret
from qqbot_app.community.media_actions import MediaActionService, render_meme
from qqbot_app.community.media_archive import (
    archive_capsule_image,
    delete_archived_media,
)
from qqbot_app.community.migrations import MIGRATIONS, current_version, run_migrations
from qqbot_app.community.pet import GroupPetService
from qqbot_app.community.polls import PollService
from qqbot_app.community.privacy import PrivacyService
from qqbot_app.community.repository import CommunityRepository
from qqbot_app.community.social_actions import (
    SocialAction,
    SocialActionContext,
    choose_social_action,
)
from qqbot_app.config import get_settings
from qqbot_app.plugin import db


@asynccontextmanager
async def complete_database(tmp_path):
    original_db = db._db
    original_path = db.DB_PATH
    original_persist = db._PERSIST_HISTORY
    if original_db is not None:
        await db.close()
    db.DB_PATH = str(tmp_path / "complete-community.db")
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


def enabled_settings(**overrides):
    base = get_settings().community
    features = replace(
        base.features,
        enabled=True,
        privacy_center=True,
        highlights=True,
        group_reports=True,
        event_center=True,
        polls=True,
        achievements=True,
        group_pet=True,
        knowledge_base=True,
        time_capsules=True,
        mini_games=True,
        meme_workshop=True,
        voice_persona=True,
    )
    values = {
        "features": features,
        "poll_max_active_per_group": 20,
        "poll_max_options": 10,
        "poll_default_duration_minutes": 60,
        "achievement_daily_xp_cap": 20,
        "group_pet_daily_xp_cap": 20,
        "knowledge_max_items_per_group": 100,
        "knowledge_max_content_chars": 20_000,
        "time_capsule_max_days": 365,
        "time_capsule_max_per_user": 50,
        "mini_game_max_active_per_group": 5,
        "mini_game_default_timeout_seconds": 30,
        "meme_rate_limit_seconds": 0,
        "voice_rate_limit_seconds": 0,
    }
    values.update(overrides)
    return replace(base, **values)


def patch_settings(monkeypatch, settings):
    for module in (
        polls_module,
        achievements_module,
        pet_module,
        knowledge_module,
        capsules_module,
        games_module,
        media_module,
    ):
        monkeypatch.setattr(module, "get_community_settings", lambda s=settings: s)


def services(*, data_root: Path | None = None):
    core = CommunityRepository()
    extended = ExtendedCommunityRepository()
    audit = AuditService(core)
    privacy = PrivacyService(core, audit)
    events = DomainEventService(extended)
    return {
        "core": core,
        "extended": extended,
        "audit": audit,
        "privacy": privacy,
        "events": events,
        "polls": PollService(extended, core, audit, events),
        "achievements": AchievementService(extended, audit),
        "pet": GroupPetService(extended, core, audit, events),
        "knowledge": KnowledgeService(extended, audit, events),
        "capsules": CapsuleService(extended, core, audit, events, data_root=data_root),
        "games": GameService(extended, core, privacy, audit, events),
        "media": MediaActionService(extended),
    }


@pytest.mark.asyncio
async def test_complete_migration_versions_and_tables(tmp_path):
    async with complete_database(tmp_path):
        assert await current_version() == MIGRATIONS[-1].version
        assert tuple(m.version for m in MIGRATIONS) == tuple(range(1, 20))
        tables = {
            str(row[0]) for row in await db.fetch_all("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert {
            "community_domain_events",
            "community_domain_event_consumers",
            "polls",
            "poll_options",
            "poll_votes",
            "achievement_definitions",
            "achievement_daily_progress",
            "user_achievement_progress",
            "user_achievements",
            "group_seasons",
            "group_pet_state",
            "group_xp_ledger",
            "knowledge_items",
            "time_capsules",
            "game_sessions",
            "game_players",
            "game_moves",
            "community_media_usage",
            "community_delivery_claims",
            "community_group_preferences",
            "waifu_daily_results",
            "husbando_daily_results",
            "genshin_quiz_sessions",
            "daily_theme_results",
            "partner_collections",
            "partner_set_progress",
            "genshin_quiz_answers",
            "genshin_quiz_scores",
        } <= tables


@pytest.mark.asyncio
async def test_domain_events_retry_failed_consumers_and_keep_payload_bounded(tmp_path):
    async with complete_database(tmp_path):
        svc = services()
        calls: list[str] = []
        fail_once = {"value": True}

        async def consumer(event):
            calls.append(event.event_id)
            if fail_once["value"]:
                fail_once["value"] = False
                raise RuntimeError("temporary")

        svc["events"].register_consumer("test", consumer)
        event = await svc["events"].emit(
            "example.created",
            10001,
            20001,
            object_type="example",
            object_id="1",
            source_id="source",
            payload={
                "safe": "x" * 500,
                "access_token": "secret",
                "nested": {"ok": True},
            },
            now=100.0,
        )
        assert event.event_id == stable_event_id("example.created", 10001, "example", "1", "source")
        assert len(event.payload["safe"]) == 300
        assert "access_token" not in event.payload
        await svc["events"].emit(
            "example.created",
            10001,
            20001,
            object_type="example",
            object_id="1",
            source_id="source",
            now=101.0,
        )
        assert calls == [event.event_id, event.event_id]
        await svc["events"].emit(
            "example.created",
            10001,
            20001,
            object_type="example",
            object_id="1",
            source_id="source",
            now=102.0,
        )
        assert calls == [event.event_id, event.event_id]


@pytest.mark.asyncio
async def test_poll_modes_change_vote_close_and_action_are_idempotent(tmp_path, monkeypatch):
    settings = enabled_settings()
    patch_settings(monkeypatch, settings)
    async with complete_database(tmp_path):
        svc = services()
        action_calls: list[int] = []

        async def action(summary):
            action_calls.append(summary.poll.id)

        svc["polls"].register_action_handler("select_next_game", action)
        poll = await svc["polls"].create(
            10001,
            20001,
            title="下局玩什么",
            options=("王者", "火影", "睡觉"),
            action_type="select_next_game",
            now=100.0,
        )
        await svc["polls"].open(10001, 20001, poll.id, now=101.0)
        await svc["polls"].vote(10001, 20001, poll.id, choices=("A",), now=102.0)
        # Changing a vote overwrites instead of double-counting.
        await svc["polls"].vote(10001, 20001, poll.id, choices=("B",), now=103.0)
        await svc["polls"].vote(10001, 20002, poll.id, choices=("B",), now=104.0)
        summary = await svc["polls"].close(10001, 20001, poll.id, force=True, now=105.0)
        assert summary.counts == {"A": 0, "B": 2, "C": 0}
        assert summary.poll.result["winner"] == "B"
        assert action_calls == [poll.id]
        # Retrying a close does not replay its action.
        await svc["polls"].close(10001, 20001, poll.id, force=True, now=106.0)
        assert action_calls == [poll.id]

        yes_no = await svc["polls"].create(
            10001,
            20001,
            title="通过吗",
            options=(),
            poll_type="yes_no",
            min_voters=2,
            pass_ratio=0.75,
            now=200.0,
        )
        await svc["polls"].open(10001, 20001, yes_no.id, now=201.0)
        await svc["polls"].vote(10001, 1, yes_no.id, choices=("A",), now=202.0)
        await svc["polls"].vote(10001, 2, yes_no.id, choices=("B",), now=203.0)
        result = await svc["polls"].close(10001, 20001, yes_no.id, force=True, now=204.0)
        assert result.poll.result["passed"] is False

        multiple = await svc["polls"].create(
            10001, 20001, title="多选", options=("一", "二", "三"), poll_type="multiple", now=300.0
        )
        await svc["polls"].open(10001, 20001, multiple.id, now=301.0)
        await svc["polls"].vote(10001, 1, multiple.id, choices=("A", "C"), now=302.0)
        assert (await svc["polls"].summary(10001, multiple.id)).counts == {"A": 1, "B": 0, "C": 1}

        ranked = await svc["polls"].create(
            10001, 20001, title="排序", options=("一", "二", "三"), poll_type="ranked", now=400.0
        )
        await svc["polls"].open(10001, 20001, ranked.id, now=401.0)
        await svc["polls"].vote(10001, 1, ranked.id, ranking=("C", "A", "B"), now=402.0)
        counts = (await svc["polls"].summary(10001, ranked.id)).counts
        assert counts == {"A": 2, "B": 1, "C": 3}
        with pytest.raises(ValueError):
            await svc["polls"].vote(10001, 2, ranked.id, ranking=("A", "B"), now=403.0)
        assert await svc["polls"].remove_vote(10001, 1, ranked.id) is True
        assert await svc["polls"].remove_vote(10002, 1, ranked.id) is False


@pytest.mark.asyncio
async def test_achievement_progress_is_event_idempotent_and_daily_capped(tmp_path, monkeypatch):
    settings = enabled_settings(achievement_daily_xp_cap=2)
    patch_settings(monkeypatch, settings)
    async with complete_database(tmp_path):
        svc = services()
        await svc["achievements"].initialize()
        svc["events"].register_consumer("achievements", svc["achievements"].consume_event)
        base = datetime(2026, 8, 14, 10, 0, tzinfo=ZoneInfo(settings.timezone)).timestamp()
        for index in range(3):
            await svc["events"].emit(
                "highlight.published",
                10001,
                20001,
                object_type="highlight",
                object_id=str(index),
                source_id=str(index),
                now=base + index,
            )
        profile = await svc["achievements"].list_user(10001, 20001)
        row = next(item for item in profile if item["code"] == "group_history_curator")
        assert row["progress"] == 2
        assert row["awarded"] is False
        # A new local day can contribute again and awards once.
        await svc["events"].emit(
            "highlight.published",
            10001,
            20001,
            object_type="highlight",
            object_id="next-day",
            source_id="next-day",
            now=base + 86400,
        )
        profile = await svc["achievements"].list_user(10001, 20001)
        row = next(item for item in profile if item["code"] == "group_history_curator")
        assert row["progress"] == 3
        assert row["awarded"] is True
        assert (
            await svc["achievements"].equip(10001, 20001, "group_history_curator") == "group_history_curator"
        )
        assert await svc["achievements"].equip(10001, 20001, "") == ""
        with pytest.raises(ValueError):
            await svc["achievements"].equip(10002, 20001, "group_history_curator")


@pytest.mark.asyncio
async def test_group_pet_xp_seasons_story_and_cooldowns(tmp_path, monkeypatch):
    settings = enabled_settings(group_pet_daily_xp_cap=10, group_pet_season_days=30)
    patch_settings(monkeypatch, settings)
    async with complete_database(tmp_path):
        svc = services()
        svc["events"].register_consumer("pet", svc["pet"].consume_event)
        season = await svc["pet"].create_season(
            10001, 99999, name="江南夜游", starts_at=100.0, days=30, now=90.0
        )
        started = await svc["pet"].start_season(10001, season.id, actor_user_id=99999)
        assert started.status == "active"
        with pytest.raises(ValueError):
            await svc["pet"].start_season(10001, season.id, actor_user_id=99999)
        await svc["events"].emit(
            "event.attended",
            10001,
            20001,
            object_type="event",
            object_id="1",
            source_id="attendance",
            now=110.0,
        )
        state, active = await svc["pet"].status(10001, now=110.0)
        assert active is not None and active.id == season.id
        assert state.xp == 8
        # Duplicate source event cannot add XP twice.
        await svc["events"].emit(
            "event.attended",
            10001,
            20001,
            object_type="event",
            object_id="1",
            source_id="attendance",
            now=111.0,
        )
        assert (await svc["pet"].status(10001, now=111.0))[0].xp == 8
        fed = await svc["pet"].feed(10001, 20001, now=200.0)
        assert fed.energy == 100
        with pytest.raises(ValueError):
            await svc["pet"].feed(10001, 20001, now=201.0)
        played = await svc["pet"].play(10001, 20001, now=300.0)
        assert played.energy == 90 and played.intimacy >= 3
        ended = await svc["pet"].end_season(10001, season.id, actor_user_id=99999)
        assert ended.status == "completed"
        with pytest.raises(ValueError):
            await svc["pet"].cancel_season(10001, season.id, actor_user_id=99999)


@pytest.mark.asyncio
async def test_knowledge_library_is_reviewed_secret_safe_group_scoped_and_searchable(tmp_path, monkeypatch):
    settings = enabled_settings()
    patch_settings(monkeypatch, settings)
    async with complete_database(tmp_path):
        svc = services()
        await svc["knowledge"].initialize()
        with pytest.raises(PermissionError):
            await svc["knowledge"].create(10001, 20001, source_message_id=1, text="教程", reviewed=False)
        assert contains_probable_secret("api_key=super-secret") is True
        with pytest.raises(ValueError):
            await svc["knowledge"].create(
                10001,
                20001,
                source_message_id=2,
                text="api_key=super-secret",
                reviewed=True,
            )
        item = await svc["knowledge"].create(
            10001,
            20001,
            source_message_id=3,
            text="NoneBot 部署教程，使用 Docker Compose 启动机器人。",
            title="部署教程",
            source_url="https://example.test/guide",
            tags=("部署", "Docker"),
            reviewed=True,
            now=100.0,
        )
        duplicate = await svc["knowledge"].create(
            10001,
            20002,
            source_message_id=3,
            text="重复内容",
            title="重复",
            reviewed=True,
            now=101.0,
        )
        assert duplicate.id == item.id
        assert [row.id for row in await svc["knowledge"].search(10001, "部署教程")] == [item.id]
        assert await svc["knowledge"].search(10002, "部署教程") == []
        tagged = await svc["knowledge"].set_tags(10001, 20001, item.id, ("教程", "容器"))
        assert tagged.tags == ("教程", "容器")
        with pytest.raises(PermissionError):
            await svc["knowledge"].remove(10001, 20002, item.id)
        assert await svc["knowledge"].remove(10001, 20001, item.id) is True
        assert await svc["knowledge"].get(10001, item.id) is None


@pytest.mark.asyncio
async def test_capsule_time_parsing_jobs_cancel_and_media_cleanup(tmp_path, monkeypatch):
    settings = enabled_settings(time_capsule_media_archive=True)
    patch_settings(monkeypatch, settings)
    async with complete_database(tmp_path):
        svc = services(data_root=tmp_path)
        zone = settings.timezone
        base_dt = datetime(2026, 8, 14, 10, 0, tzinfo=ZoneInfo(zone))
        base = base_dt.timestamp()
        assert parse_delivery_time("30分钟后", timezone=zone, now=base) == base + 1800
        assert (
            datetime.fromtimestamp(
                parse_delivery_time("明天 20:00", timezone=zone, now=base), ZoneInfo(zone)
            ).hour
            == 20
        )
        assert (
            datetime.fromtimestamp(
                parse_delivery_time("周六 19:50", timezone=zone, now=base), ZoneInfo(zone)
            ).weekday()
            == 5
        )
        assert (
            datetime.fromtimestamp(
                parse_delivery_time("明年今天", timezone=zone, now=base), ZoneInfo(zone)
            ).year
            == 2027
        )
        with pytest.raises(ValueError):
            parse_delivery_time("有空的时候", timezone=zone, now=base)

        from PIL import Image

        image = Image.new("RGB", (16, 16), "white")
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        media_ref = archive_capsule_image(
            buffer.getvalue(),
            "image/png",
            group_id=10001,
            enabled=True,
            max_mb=1,
            data_root=tmp_path,
        )
        assert Path(media_ref).is_file()
        capsule = await svc["capsules"].create(
            10001,
            20001,
            target_type="user",
            target_user_id=20001,
            content_text="报名活动",
            deliver_at=base + 3600,
            media_ref=media_ref,
            now=base,
        )
        assert capsule.job_id is not None
        await svc["capsules"].cancel(10001, 20001, capsule.id, now=base + 1)
        assert not Path(media_ref).exists()
        refreshed = await svc["extended"].get_capsule(10001, capsule.id)
        assert refreshed is not None and refreshed.status == "cancelled" and not refreshed.media_ref
        assert (
            delete_archived_media("/tmp/not-under-root.png", data_root=tmp_path, scopes=("capsules",))
            is False
        )


async def _published_highlight(core, group_id, message_id, user_id, nick, text, now):
    from qqbot_app.community.models import HighlightSource

    highlight, _ = await core.create_highlight(
        group_id,
        HighlightSource(message_id, user_id, nick, text, now),
        user_id,
        category="quote",
        title=text[:20],
        now=now,
    )
    published, changed = await core.publish_highlight_direct(group_id, highlight.id, now=now + 0.1)
    assert changed and published is not None
    return published


@pytest.mark.asyncio
async def test_quote_quiz_and_story_chain_are_persistent_and_privacy_scoped(tmp_path, monkeypatch):
    settings = enabled_settings(mini_game_default_timeout_seconds=30)
    patch_settings(monkeypatch, settings)
    async with complete_database(tmp_path):
        svc = services()
        for index in range(4):
            await _published_highlight(
                svc["core"],
                10001,
                100 + index,
                20001 + index,
                f"群友{index}",
                f"经典语录 {index}",
                100.0 + index,
            )
        quiz = await svc["games"].create_quote_quiz(10001, 29999, "主持人", now=200.0)
        question = quiz.state["question"]
        correct = str(question["correct_key"])
        is_correct, player = await svc["games"].answer_quote(10001, 21000, "答题人", correct, now=201.0)
        assert is_correct and player.score == 1
        with pytest.raises(ValueError):
            await svc["games"].answer_quote(10001, 21000, "答题人", correct, now=202.0)
        revealed = await svc["games"].reveal_quote(10001, quiz.id, now=203.0)
        assert revealed["revealed"] is True
        completed = await svc["extended"].get_game_session(10001, quiz.id)
        assert completed is not None and completed.status == "completed"

        story = await svc["games"].create_story_chain(10001, 22000, "作者甲", title="江南奇遇", now=300.0)
        story = await svc["games"].add_story_line(10001, 22000, "作者甲", "小火猴捡到一张地图。", now=301.0)
        with pytest.raises(ValueError):
            await svc["games"].add_story_line(10001, 22000, "作者甲", "又接一句。", now=302.0)
        story = await svc["games"].add_story_line(10001, 22001, "作者乙", "地图指向江南古桥。", now=303.0)
        assert len(story.state["lines"]) == 2
        with pytest.raises(PermissionError):
            await svc["games"].finish_story(10001, 99998, now=304.0)
        completed_story = await svc["games"].finish_story(10001, 22000, now=305.0)
        assert completed_story.status == "completed"
        saved = await svc["games"].save_story_summary(
            10001, completed_story.id, "一场发生在江南古桥的虚构冒险。", now=306.0
        )
        assert saved.state["summary"].startswith("一场")
        assert await svc["games"].latest_story(10002) is None


@pytest.mark.asyncio
async def test_media_templates_voice_quota_and_social_action_selection(tmp_path, monkeypatch):
    settings = enabled_settings(meme_rate_limit_seconds=0, voice_rate_limit_seconds=60)
    patch_settings(monkeypatch, settings)
    async with complete_database(tmp_path):
        svc = services()
        from PIL import Image

        image = Image.new("RGB", (120, 90), "white")
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        source = buffer.getvalue()
        for template in ("caption", "grayscale", "news", "game_result", "sticker"):
            outputs = render_meme(
                source,
                template=template,
                top_text="上面",
                bottom_text="下面",
                sticker="典",
            )
            assert len(outputs) == 1 and outputs[0].startswith(b"\x89PNG")
        grid = render_meme(source, template="nine_grid")
        assert len(grid) == 9 and all(item.startswith(b"\x89PNG") for item in grid)
        with pytest.raises(ValueError):
            render_meme(source, template="caption", top_text="你妈死了")

        voice = await svc["media"].prepare_voice(10001, 20001, "活动马上开始")
        assert voice["text"] == "活动马上开始"
        with pytest.raises(ValueError):
            await svc["media"].prepare_voice(10001, 20002, "第二条", now=101.0)

        assert (
            choose_social_action(SocialActionContext(True, False, reactions_enabled=True))
            is SocialAction.REACTION
        )
        assert (
            choose_social_action(SocialActionContext(True, False, proactive_text_enabled=True))
            is SocialAction.TEXT
        )
        assert (
            choose_social_action(SocialActionContext(False, False, proactive_text_enabled=True))
            is SocialAction.SILENT
        )
        assert choose_social_action(SocialActionContext(True, False, serious=True)) is SocialAction.SILENT
        assert (
            choose_social_action(SocialActionContext(True, False, explicit_voice=True)) is SocialAction.VOICE
        )


def test_extended_command_parser_covers_all_namespaces():
    cases = {
        "/投票 创建 单选 下局玩什么 | 王者 | 火影": ("poll", "create"),
        "/我的成就": ("achievement", "mine"),
        "/小火猴 赛季 创建 夏日江南 30天": ("pet", "season_create"),
        "/资料 搜索 部署": ("knowledge", "search"),
        "/提醒 30分钟后 报名活动": ("capsule", "create"),
        "/游戏 猜谁说的": ("game", "quote_create"),
        "/表情包 字幕 上：稳了 下：寄了": ("meme", "create"),
        "/念一下 活动马上开始": ("voice", "speak"),
        "发个语音听听": ("voice", "speak"),
        "用语音说 部署完成": ("voice", "speak"),
    }
    from qqbot_app.community.commands import parse_community_command

    for text, expected in cases.items():
        command = parse_community_command(text)
        assert command is not None
        assert (command.namespace, command.action) == expected
        raw = text.removeprefix("/")
        assert parse_extended_command(raw) is not None


def test_voice_character_resolution_uses_group_catalog_and_documented_fallback():
    from qqbot_app.plugin.community_extended_plugin import _select_voice_character

    payload = [
        {
            "type": "featured",
            "characters": [
                {"character_id": "ai_char_7", "character_name": "活力少年"},
                {"character_id": "ai_char_9", "character_name": "沉稳大叔"},
            ],
        }
    ]
    assert _select_voice_character(payload, "沉稳大叔") == "ai_char_9"
    assert _select_voice_character(payload, "default") == "ai_char_7"
    assert _select_voice_character([], "default") == "ai_char_1"


@pytest.mark.asyncio
async def test_poll_tie_never_executes_whitelisted_action(tmp_path, monkeypatch):
    settings = enabled_settings()
    patch_settings(monkeypatch, settings)
    async with complete_database(tmp_path):
        svc = services()
        calls: list[int] = []

        async def action(summary):
            calls.append(summary.poll.id)

        svc["polls"].register_action_handler("select_report_theme", action)
        poll = await svc["polls"].create(
            10001,
            20001,
            title="群报主题",
            options=("江南", "赛博"),
            action_type="select_report_theme",
            now=100.0,
        )
        await svc["polls"].open(10001, 20001, poll.id, now=101.0)
        await svc["polls"].vote(10001, 20001, poll.id, choices=("A",), now=102.0)
        await svc["polls"].vote(10001, 20002, poll.id, choices=("B",), now=103.0)
        summary = await svc["polls"].close(10001, 20001, poll.id, force=True, now=104.0)
        assert summary.poll.result["tied"] is True
        assert summary.poll.result["winner"] == ""
        assert summary.poll.result["passed"] is False
        assert calls == []


def test_profile_community_labels_and_event_time_poll_parser():
    from qqbot_app.plugin.community_extended_plugin import _parse_poll_event_time
    from qqbot_app.profile_loader import PROFILE

    assert PROFILE.community.report_title
    assert PROFILE.community.highlight_title
    assert PROFILE.community.event_title
    assert PROFILE.community.pet_name
    timestamp = _parse_poll_event_time("2026-08-16 20:00")
    local = datetime.fromtimestamp(timestamp, ZoneInfo(get_settings().community.timezone))
    assert (local.year, local.month, local.day, local.hour, local.minute) == (2026, 8, 16, 20, 0)
    with pytest.raises(ValueError):
        _parse_poll_event_time("周六晚上")


@pytest.mark.asyncio
async def test_domain_event_pending_replay_recovers_after_restart(tmp_path):
    async with complete_database(tmp_path):
        extended = ExtendedCommunityRepository()
        first = DomainEventService(extended)
        event = await first.emit(
            "knowledge.created",
            10001,
            20001,
            object_type="knowledge",
            object_id="7",
            source_id="created",
            payload={"item_id": 7},
            now=100.0,
        )
        calls: list[str] = []
        restarted = DomainEventService(extended)

        async def consumer(value):
            calls.append(value.event_id)

        restarted.register_consumer("restarted", consumer)
        result = await restarted.replay_pending(consumer_names=("restarted",))
        assert result == {"restarted": 1}
        assert calls == [event.event_id]
        # A successful marker makes replay idempotent.
        assert await restarted.replay_pending(consumer_names=("restarted",)) == {"restarted": 0}
        assert calls == [event.event_id]
