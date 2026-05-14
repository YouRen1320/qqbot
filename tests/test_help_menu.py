"""Menu contracts: exact routing, truthful switches, and reusable gameplay help."""

from dataclasses import fields, replace
from types import SimpleNamespace

import pytest

from qqbot_app.community.commands import parse_community_command
from qqbot_app.config import get_settings
from qqbot_app.help_menu import render_help_menu, resolve_menu_page
from qqbot_app.news.config import NewsSettings
from qqbot_app.profile_loader import PROFILE


@pytest.mark.parametrize(
    ("command", "page"),
    [
        ("菜单", "home"),
        ("HELP", "home"),
        (" /帮助 ", "home"),
        ("功能菜单", "home"),
        ("使用说明", "home"),
        ("玩法菜单", "games"),
        ("游戏菜单", "games"),
        ("／菜单   玩法", "games"),
        ("/工具菜单", "tools"),
        ("菜单 工具", "tools"),
        ("/隐私菜单", "privacy"),
        ("菜单 隐私", "privacy"),
        ("/菜单 首页", "home"),
    ],
)
def test_exact_menu_commands_bypass_community_command_fallback(command, page):
    assert resolve_menu_page(command) == page
    assert parse_community_command(command) is None


@pytest.mark.parametrize("text", ["今天的菜单不错", "帮我写个菜单功能", "你的菜单有个 bug", "怎么做隐私菜单"])
def test_ordinary_menu_discussion_does_not_trigger_even_when_addressed(text):
    assert resolve_menu_page(text) is None
    assert resolve_menu_page(text, at_me=True) is None


@pytest.mark.parametrize(
    ("text", "page"),
    [
        ("你会什么？", "home"),
        ("请给我菜单", "home"),
        ("看看你的玩法菜单", "games"),
        ("小火猴，发个工具菜单！", "tools"),
        ("@小火猴 隐私菜单", "privacy"),
        ("小火猴，/菜单 工具", "tools"),
        ("小火猴 HELP", "home"),
    ],
)
def test_addressed_requests_support_profile_names_without_ambient_substring_matching(text, page):
    names = ("小火猴", "@小火猴")
    assert resolve_menu_page(text, call_names=names) is None
    assert resolve_menu_page(text, at_me=True, call_names=names) == page


def settings_with_games(**changes):
    settings = get_settings()
    features = replace(
        settings.community.features,
        enabled=True,
        privacy_center=True,
        daily_waifu=True,
        daily_husbando=True,
        genshin_quiz=True,
        **changes,
    )
    return replace(settings, community=replace(settings.community, features=features))


def test_existing_feature_helpers_remain_the_authority_for_current_and_future_game_entries(monkeypatch):
    from qqbot_app.plugin import community_extended_plugin, community_plugin

    settings = settings_with_games()
    for module in (community_plugin, community_extended_plugin):
        monkeypatch.setattr(module, "_SETTINGS", settings.community)
    lines = community_plugin.help_lines()
    rendered = render_help_menu("games", settings=settings, profile=PROFILE, community_lines=lines)
    assert all(command in rendered for command in ("找老婆", "找老公", "原神抢答", "答A", "原神成绩"))
    assert "隐私状态" not in rendered
    future_lines = (*lines, "- 角色邂逅：/邂逅 咖啡厅")
    rendered = render_help_menu("games", settings=settings, profile=PROFILE, community_lines=future_lines)
    assert "/邂逅 咖啡厅" in rendered

    disabled = replace(
        settings.community.features, daily_waifu=False, daily_husbando=False, genshin_quiz=False
    )
    for module in (community_plugin, community_extended_plugin):
        monkeypatch.setattr(module, "_SETTINGS", replace(settings.community, features=disabled))
    rendered = render_help_menu(
        "games",
        settings=settings,
        profile=PROFILE,
        community_lines=community_plugin.help_lines(),
    )
    assert all(command not in rendered for command in ("找老婆", "找老公", "原神抢答"))


def test_master_switch_does_not_expose_stale_games_or_privacy_controls():
    settings = get_settings()
    settings = replace(
        settings,
        community=replace(
            settings.community,
            features=replace(settings.community.features, enabled=False),
        ),
    )
    for page in ("home", "games", "privacy"):
        rendered = render_help_menu(
            page,
            settings=settings,
            profile=PROFILE,
            community_lines=("- 今日老婆：今日老婆",),
        )
        assert "今日老婆" not in rendered
        assert "导出我的社区数据" not in rendered


def test_tool_menu_respects_switches_news_schedule_and_required_mentions():
    base = get_settings()
    disabled = replace(base.features, **{field.name: False for field in fields(base.features)})
    settings = replace(base, features=disabled)
    rendered = render_help_menu("tools", settings=settings, profile=PROFILE, news=NewsSettings())
    assert "群统计：@机器人" in rendered
    assert all(name not in rendered for name in ("生图", "看图", "AI 日报", "Loomy", "自助退群"))
    settings = replace(settings, features=replace(disabled, image_generation=True, vision=True))
    rendered = render_help_menu(
        "tools",
        settings=settings,
        profile=PROFILE,
        news=NewsSettings(enabled=True, hour=8, minute=30),
    )
    assert "生图" in rendered and "看图" in rendered
    assert "08:30（北京时间）" in rendered


def test_privacy_menu_describes_self_only_controls_and_preserves_custom_profile():
    settings = settings_with_games()
    profile = replace(PROFILE, display_name="自定义名字", help_menu_intro="自定义开场")
    home = render_help_menu("home", settings=settings, profile=profile)
    assert "自定义名字" in home and "自定义开场" in home
    privacy = render_help_menu("privacy", settings=settings, profile=profile)
    assert "导出我的社区数据" in privacy and "清除社区画像" in privacy
    assert "只作用于你自己" in privacy
    assert "安全管理记录不会一并删除" in privacy


def test_quiz_menu_uses_actual_timing_and_all_community_tools_remain_discoverable():
    settings = settings_with_games()
    settings = replace(
        settings,
        community=replace(
            settings.community,
            genshin_quiz_questions_per_game=5,
            genshin_quiz_round_seconds=40,
        ),
    )
    lines = ("- 原神问答：原神抢答", "- 资料库：回复消息说“收进资料库”", "- 提醒：/提醒 30分钟后 内容")
    games = render_help_menu("games", settings=settings, profile=PROFILE, community_lines=lines)
    tools = render_help_menu("tools", settings=settings, profile=PROFILE, community_lines=lines)
    assert "每局 5 题，每题 40 秒" in games
    assert "资料库" not in games and "提醒" not in games
    assert "收进资料库" in tools and "/提醒 30分钟后 内容" in tools


def test_homepage_keeps_recent_games_visible_when_many_community_features_are_active():
    settings = settings_with_games()
    lines = tuple(
        f"- {name}：指令"
        for name in (
            "名场面",
            "群报",
            "成就",
            "小火猴养成",
            "小游戏",
            "今日老婆",
            "今日老公",
            "原神问答",
        )
    )
    home = render_help_menu("home", settings=settings, profile=PROFILE, community_lines=lines)
    assert "今日老婆 / 今日老公 / 原神问答" in home
    assert "等 7 项" in home


def test_category_commands_stay_out_of_report_buffer_without_hiding_ordinary_chat():
    from qqbot_app.plugin.community_plugin import _is_report_control_message

    event = SimpleNamespace(is_tome=lambda: False)
    for command in ("玩法菜单", "工具菜单", "隐私菜单", "菜单 隐私", "／菜单 玩法"):
        assert _is_report_control_message(event, command)
    assert not _is_report_control_message(event, "这家店的菜单很好看")
