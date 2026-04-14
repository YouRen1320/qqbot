"""角色邂逅：地点池、菜单渲染、解析、冷却与功能门测试。"""

from __future__ import annotations

import random
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from qqbot_app.community.commands import parse_community_command
from qqbot_app.community.config import get_community_settings
from qqbot_app.community.encounters import LOCATIONS, EncounterService, resolve_location
from qqbot_app.community.waifu import load_roster
from qqbot_app.config import get_settings
from qqbot_app.plugin.community_extended_plugin import _feature_enabled


def make_service() -> EncounterService:
    return EncounterService(load_roster)


def test_locations_have_valid_distinct_pools():
    roster_ids = {c.character_id for c in load_roster().characters}
    for key, location in LOCATIONS.items():
        ids = set(location.member_ids)
        assert ids <= roster_ids, f"{key}: {ids - roster_ids} 不在名单中"
        assert len(ids) >= 10, f"{key}: 池子太小"
        assert all(0 < len(s.format(who="测试")) < 80 for s in location.scenes)
    # 三个地点池不完全相同，保证“不同地点遇到不同角色”
    pools = [set(loc.member_ids) for loc in LOCATIONS.values()]
    assert pools[0] != pools[1] and pools[1] != pools[2]


def test_menu_lists_all_locations():
    menu = make_service().menu()
    for location in LOCATIONS.values():
        assert location.label in menu
    assert "邂逅 图书馆" in menu


def test_resolve_location_rejects_unknown():
    assert resolve_location("图书馆").key == "图书馆"
    with pytest.raises(ValueError, match="没有这个地方"):
        resolve_location("温泉")


def test_parse_encounter_triggers():
    menu = parse_community_command("角色邂逅")
    assert menu is not None and menu.namespace == "encounters" and menu.action == "menu"
    for text, location in (
        ("邂逅 图书馆", "图书馆"),
        ("邂逅 咖啡厅", "咖啡厅"),
        ("邂逅 冒险者公会", "冒险者公会"),
        ("/邂逅 图书馆", "图书馆"),
    ):
        command = parse_community_command(text)
        assert command is not None and command.namespace == "encounters", text
        assert command.action == "encounter" and command.args == {"location": location}
    for noise in ("邂逅", "来一场邂逅", "邂逅温泉", "角色邂逅们"):
        command = parse_community_command(noise)
        assert not (command and command.namespace == "encounters"), noise


def test_encounter_scene_contains_character_facts():
    service = make_service()
    rng = random.Random(42)
    for _ in range(6):
        character, text = service.encounter(LOCATIONS["咖啡厅"], rng=rng)
        assert character.name_cn in text
        assert character.work in text
        assert character.intro in text
        assert "bgm.tv/character/" in text
        assert "咖啡厅" in text


def test_encounter_is_rollable_across_pool():
    service = make_service()
    rng = random.Random(7)
    seen = set()
    for _ in range(30):
        character, _ = service.encounter(LOCATIONS["冒险者公会"], rng=rng)
        seen.add(character.character_id)
    # 可重掷：30 次邂逅应见到多名不同角色（非固定每日结果）
    assert len(seen) >= 5


def test_default_config_is_off():
    settings = get_settings()
    assert settings.community.features.encounters is False


def test_community_settings_expose_encounters_flag():
    settings = get_community_settings()
    assert hasattr(settings.features, "encounters")


def test_feature_gate_follows_flag(monkeypatch):
    from qqbot_app.plugin import community_extended_plugin as module

    base = module._SETTINGS
    monkeypatch.setattr(
        module,
        "_SETTINGS",
        replace(base, features=replace(base.features, enabled=True, encounters=True)),
    )
    assert _feature_enabled("encounters")
    monkeypatch.setattr(
        module,
        "_SETTINGS",
        replace(base, features=replace(base.features, enabled=True, encounters=False)),
    )
    assert not _feature_enabled("encounters")


@pytest.mark.asyncio
async def test_real_encounter_handler_sends_text_fallback_and_obeys_cooldown(monkeypatch):
    from qqbot_app.plugin import community_extended_plugin as module

    repo = SimpleNamespace(consume_media_quota=AsyncMock(side_effect=[True, False]))
    monkeypatch.setattr(module, "get_extended_repository", lambda: repo)
    monkeypatch.setattr(module, "get_encounter_service", make_service)
    monkeypatch.setattr(module, "has_cached_image", lambda _: True)
    monkeypatch.setattr(module, "load_character_image", AsyncMock(return_value=None))
    send = AsyncMock()
    text_send = AsyncMock()
    monkeypatch.setattr(module.outbound, "send_event", send)
    monkeypatch.setattr(module, "_send_text", text_send)
    event = SimpleNamespace(group_id=10001, user_id=20001, message_id=42)
    for _ in range(2):
        await module._handle_encounters(None, event, "encounter", {"location": "图书馆"})
    assert send.await_count == 1
    message = send.await_args.args[2]
    assert "虚构小剧场" in str(message) and not any(s.type == "image" for s in message)
    assert "1 分钟" in text_send.await_args.args[2]
    assert all(call.kwargs["cooldown_seconds"] == 60 for call in repo.consume_media_quota.await_args_list)
