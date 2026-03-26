"""主题老婆池：词表校验、主题抽取确定性、独立持久化与解析测试。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from qqbot_app.community.commands import parse_community_command
from qqbot_app.community.extended_repository import ExtendedCommunityRepository
from qqbot_app.community.husbando import HusbandoService, load_husbando_roster
from qqbot_app.community.migrations import run_migrations
from qqbot_app.community.partner_themes import THEMES, validate_themes
from qqbot_app.community.waifu import WaifuService, load_roster
from qqbot_app.config import get_settings
from qqbot_app.plugin import db
from qqbot_app.plugin.community_extended_plugin import _feature_enabled

T0 = 1_792_000_000.0


@asynccontextmanager
async def theme_database(tmp_path: Path):
    original_db = db._db
    original_path = db.DB_PATH
    original_persist = db._PERSIST_HISTORY
    if original_db is not None:
        await db.close()
    db.DB_PATH = str(tmp_path / "partner-themes.db")
    db._PERSIST_HISTORY = False
    # pytest-asyncio gives each test a fresh loop; rebuild the module-level write
    # lock inside this loop so concurrent transactions do not hit a stale binding.
    db._write_lock = __import__("asyncio").Lock()
    try:
        await db.init()
        await run_migrations(now=T0)
        yield
    finally:
        await db.close()
        db._db = original_db
        db.DB_PATH = original_path
        db._PERSIST_HISTORY = original_persist


def test_theme_vocabulary_is_closed():
    assert THEMES == ("原神", "动漫", "游戏", "白毛", "兽耳", "傲娇")
    assert validate_themes(["原神", "白毛"]) == ("原神", "白毛")
    assert validate_themes([]) == ()
    with pytest.raises(ValueError, match="未知主题"):
        validate_themes(["异世界"])
    with pytest.raises(ValueError, match="重复"):
        validate_themes(["白毛", "白毛"])
    with pytest.raises(ValueError, match="列表"):
        validate_themes("白毛")


def test_builtin_rosters_tag_pools_cover_themes():
    for loader in (load_roster, load_husbando_roster):
        roster = loader()
        for theme in THEMES:
            pool = [c for c in roster.characters if theme in c.tags]
            assert pool, f"{roster.version}: theme {theme} pool is empty"


def test_roster_loader_rejects_unknown_tags(tmp_path):
    good = json_load("src/qqbot_app/community/waifu_roster.json")
    good["characters"][0]["tags"] = ["异世界"]
    path = tmp_path / "bad-roster.json"
    path.write_text(__import__("json").dumps(good, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="未知主题"):
        load_roster(path)


def json_load(rel: str) -> dict:
    import json

    return json.loads((Path(__file__).parents[1] / rel).read_text(encoding="utf-8"))


def test_parse_theme_triggers():
    for theme in THEMES:
        command = parse_community_command(f"{theme}老婆")
        assert command is not None and command.namespace == "waifu"
        assert command.action == "draw" and command.args == {"theme": theme}
        husbando = parse_community_command(f"{theme}老公")
        assert husbando is not None and husbando.namespace == "husbando"
        assert husbando.args == {"theme": theme}
    for noise in ("原神老婆们", "白毛 老婆", "抽个原神老婆", "白毛老公们"):
        command = parse_community_command(noise)
        assert not (command and command.namespace in {"waifu", "husbando"}), noise


def test_waifu_theme_feature_gate(monkeypatch):
    from qqbot_app.plugin import community_extended_plugin as module

    base = module._SETTINGS
    monkeypatch.setattr(
        module,
        "_SETTINGS",
        replace(base, features=replace(base.features, enabled=True, daily_waifu=True)),
    )
    assert _feature_enabled("waifu")


@pytest.mark.asyncio
async def test_themed_draw_is_deterministic_and_independent_per_theme(tmp_path):
    async with theme_database(tmp_path):
        repo = ExtendedCommunityRepository()
        service = WaifuService(repo, roster=load_roster())
        first = await service.draw(10001, 20001, theme="白毛", now=T0)
        assert first.first_today and first.theme == "白毛"
        assert first.character is not None and "白毛" in first.character.tags

        again = await service.draw(10001, 20001, theme="白毛", now=T0 + 600)
        assert not again.first_today
        assert again.result.character_id == first.result.character_id
        assert again.result.query_count == 2

        other_theme = await service.draw(10001, 20001, theme="原神", now=T0 + 900)
        assert other_theme.first_today
        # 普通（无主题）抽取独立于主题抽取
        plain = await service.draw(10001, 20001, now=T0 + 1200)
        assert plain.first_today and plain.theme == ""
        rows = await db.fetch_all(
            "SELECT theme FROM daily_theme_results WHERE group_id = 10001 AND user_id = 20001"
        )
        assert {str(row[0]) for row in rows} == {"白毛", "原神"}


@pytest.mark.asyncio
async def test_themed_draw_restarts_and_prunes(tmp_path):
    async with theme_database(tmp_path):
        repo = ExtendedCommunityRepository()
        service = WaifuService(repo, roster=load_roster())
        first = await service.draw(10001, 20001, theme="兽耳", now=T0)
        assert first.first_today
        restarted = WaifuService(repo, roster=load_roster())
        again = await restarted.draw(10001, 20001, theme="兽耳", now=T0 + 3600)
        assert not again.first_today
        assert again.result.character_id == first.result.character_id

        # 迟到历史按保留策略清理
        deleted = await repo.prune_daily_theme_results(T0 + 180 * 86400 + 1)
        assert deleted == 1


@pytest.mark.asyncio
async def test_husbando_themed_draw_and_group_isolation(tmp_path):
    async with theme_database(tmp_path):
        service = HusbandoService(ExtendedCommunityRepository(), roster=load_husbando_roster())
        a = await service.draw(10001, 20001, theme="原神", now=T0)
        b = await service.draw(10002, 20001, theme="原神", now=T0 + 10)
        assert a.first_today and b.first_today
        assert a.character is not None and "原神" in a.character.tags
        rows = await db.fetch_all(
            "SELECT group_id FROM daily_theme_results WHERE kind = 'husbando' AND theme = '原神'"
        )
        assert {int(row[0]) for row in rows} == {10001, 10002}


@pytest.mark.asyncio
async def test_unknown_theme_fails_readable(tmp_path):
    async with theme_database(tmp_path):
        service = WaifuService(ExtendedCommunityRepository(), roster=load_roster())
        with pytest.raises(ValueError, match="未知主题"):
            await service.draw(10001, 20001, theme="异世界", now=T0)


@pytest.mark.asyncio
async def test_empty_theme_pool_fails_readable(tmp_path):
    async with theme_database(tmp_path):
        roster = load_husbando_roster()
        stripped = type(roster)(
            version=roster.version,
            characters=tuple(
                type(c)(
                    character_id=c.character_id,
                    name=c.name,
                    name_cn=c.name_cn,
                    work=c.work,
                    intro=c.intro,
                    tags=[],
                )
                for c in roster.characters
            ),
        )
        service = HusbandoService(ExtendedCommunityRepository(), roster=stripped)
        with pytest.raises(ValueError, match="暂无角色"):
            await service.draw(10001, 20001, theme="白毛", now=T0)


@pytest.mark.asyncio
async def test_theme_results_survive_with_config_defaults(tmp_path):
    async with theme_database(tmp_path):
        service = WaifuService(ExtendedCommunityRepository(), roster=load_roster())
        await service.draw(10001, 20001, theme="动漫", now=T0)
        settings = get_settings().community
        assert settings.features.daily_waifu is False  # 默认关闭，不改变既有语义
        # 主题抽取与普通抽取互相独立：主题先抽不影响普通首抽
        plain = await service.draw(10001, 20001, now=T0 + 100)
        assert plain.first_today and plain.theme == ""


@pytest.mark.asyncio
async def test_concurrent_theme_first_draw_has_one_winner(tmp_path):
    async with theme_database(tmp_path):
        service = WaifuService(ExtendedCommunityRepository(), roster=load_roster())
        results = await asyncio.gather(
            *(service.draw(10001, 20001, theme="白毛", now=T0) for _ in range(8))
        )
        assert sum(draw.first_today for draw in results) == 1
        assert len({draw.result.character_id for draw in results}) == 1
        row = await ExtendedCommunityRepository().get_daily_theme_result(
            "waifu", 10001, 20001, service.local_date(T0), "白毛"
        )
        assert row is not None and row.query_count == 8


@pytest.mark.asyncio
async def test_runtime_privacy_export_and_clear_cover_themes_in_only_own_group(tmp_path):
    from qqbot_app.community import runtime

    async with theme_database(tmp_path):
        ready = runtime._ready
        try:
            await runtime.initialize()
            for service in (runtime.get_waifu_service(), runtime.get_husbando_service()):
                for group_id, user_id in ((10001, 20001), (10002, 20001), (10001, 20002)):
                    await service.draw(group_id, user_id, theme="原神", now=T0)
            privacy = runtime.get_privacy_service()
            exported = await privacy.export_user_data(10001, 20001)
            assert {row["kind"] for row in exported["partner_themes"]} == {"waifu", "husbando"}
            await privacy.clear_derived_profile(10001, 20001)
            assert (await privacy.export_user_data(10001, 20001))["partner_themes"] == []
            repo = ExtendedCommunityRepository()
            assert len(await repo.export_user_theme_results(10002, 20001)) == 2
            assert len(await repo.export_user_theme_results(10001, 20002)) == 2
        finally:
            runtime._ready = ready


def test_theme_commands_are_visible_only_when_their_game_is_enabled(monkeypatch):
    from qqbot_app.help_menu import render_help_menu
    from qqbot_app.plugin import community_extended_plugin as module
    from qqbot_app.profile_loader import PROFILE

    settings = get_settings()
    community = replace(settings.community, features=replace(
        settings.community.features, enabled=True, daily_waifu=True, daily_husbando=False
    ))
    monkeypatch.setattr(module, "_SETTINGS", community)
    text = render_help_menu("games", settings=replace(settings, community=community),
                            profile=PROFILE, community_lines=module.extended_help_lines())
    assert "原神老婆" in text and "兽耳老婆" in text
    assert "原神老公" not in text
