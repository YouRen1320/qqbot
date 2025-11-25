"""Safe-default configuration and deterministic community command tests."""

from __future__ import annotations

from dataclasses import replace

from qqbot_app.community.commands import parse_community_command
from qqbot_app.config import get_settings


def test_community_features_default_to_off():
    features = get_settings().community.features
    assert features.enabled is False
    assert features.privacy_center is True
    assert features.highlights is False
    assert features.group_reports is False
    assert features.event_center is False
    assert features.polls is False
    assert features.achievements is False
    assert features.group_pet is False
    assert features.knowledge_base is False
    assert features.time_capsules is False
    assert features.mini_games is False
    assert features.meme_workshop is False
    assert features.voice_persona is False


def test_community_configuration_dependencies_are_validated():
    settings = get_settings()
    invalid_features = replace(
        settings.community.features,
        enabled=True,
        privacy_center=False,
        group_reports=False,
    )
    invalid_community = replace(
        settings.community,
        features=invalid_features,
        report_auto_publish=True,
        timezone="Mars/Olympus",
        event_reminder_defaults=(30, 30, -1),
    )
    errors = replace(settings, community=invalid_community).startup_errors()
    assert "FEATURE_COMMUNITY_PRIVACY=true is required when FEATURE_COMMUNITY=true" in errors
    assert "REPORT_AUTO_PUBLISH requires FEATURE_GROUP_REPORTS=true" in errors
    assert "COMMUNITY_TIMEZONE must be a valid IANA timezone" in errors
    assert "EVENT_REMINDER_DEFAULTS must contain non-negative integers" in errors
    assert "EVENT_REMINDER_DEFAULTS must not contain duplicate values" in errors


def test_report_feature_still_requires_community_master_switch():
    settings = get_settings()
    features = replace(
        settings.community.features,
        enabled=False,
        group_reports=True,
    )
    errors = replace(
        settings,
        community=replace(settings.community, features=features),
    ).startup_errors()
    assert "FEATURE_GROUP_REPORTS=true requires FEATURE_COMMUNITY=true" in errors
    assert "FEATURE_GROUP_REPORTS is not available in the current community milestone" not in errors


def test_highlight_archive_and_essence_dependencies_are_validated():
    settings = get_settings()
    invalid = replace(
        settings.community,
        highlight_media_archive=True,
        highlight_sync_essence=True,
    )
    errors = replace(settings, community=invalid).startup_errors()
    assert "HIGHLIGHT_MEDIA_ARCHIVE=true requires FEATURE_IMAGE_MODERATION=true" in errors
    assert "HIGHLIGHT_MEDIA_ARCHIVE=true requires FEATURE_HIGHLIGHTS=true" in errors
    assert "HIGHLIGHT_SYNC_ESSENCE=true requires FEATURE_HIGHLIGHTS=true" in errors


def test_highlights_are_available_when_master_and_privacy_are_enabled():
    settings = get_settings()
    features = replace(
        settings.community.features,
        enabled=True,
        privacy_center=True,
        highlights=True,
    )
    errors = replace(
        settings,
        community=replace(settings.community, features=features),
    ).startup_errors()
    assert not any("FEATURE_HIGHLIGHTS" in error for error in errors)


def test_privacy_and_admin_commands_are_deterministic():
    command = parse_community_command("/群报退出")
    assert command is not None
    assert command.namespace == "privacy"
    assert command.action == "update"
    assert command.args == {"include_in_reports": False, "allow_public_quotes": False}

    natural = parse_community_command("小火猴，以后不要在群报里引用我")
    assert natural is not None
    assert natural.namespace == "privacy"
    assert natural.args == {"allow_public_quotes": False}

    role_card = parse_community_command("/角色卡关闭")
    assert role_card is not None
    assert role_card.namespace == "privacy"
    assert role_card.args == {"allow_profile_card": False}

    natural_role_card = parse_community_command("小火猴，不要公开我的成就卡")
    assert natural_role_card is not None
    assert natural_role_card.args == {"allow_profile_card": False}

    retry = parse_community_command("/社区任务 重试 42")
    assert retry is not None
    assert retry.action == "job_retry"
    assert retry.args == {"job_id": 42}


def test_malformed_explicit_commands_are_consumed_but_chat_is_untouched():
    invalid = parse_community_command("/社区任务 重试 abc")
    assert invalid is not None
    assert invalid.action == "invalid"

    for text in (
        "今天群报挺有意思",
        "隐私这个话题值得聊",
        "小火猴帮我总结一下",
        "/天气 上海",
        "不要主动放辣椒",
    ):
        assert parse_community_command(text) is None


def test_event_center_is_available_when_master_and_privacy_are_enabled():
    settings = get_settings()
    features = replace(
        settings.community.features,
        enabled=True,
        privacy_center=True,
        event_center=True,
    )
    errors = replace(
        settings,
        community=replace(settings.community, features=features),
    ).startup_errors()
    assert not any("FEATURE_EVENT_CENTER" in error for error in errors)


def test_event_commands_are_deterministic_and_avoid_discussion_false_positives():
    cases = {
        "/活动 列表": ("list", {}),
        "/活动 当前": ("current", {}),
        "/活动 创建": ("create_help", {}),
        '/活动 创建 "周六要塞" 2026-08-16 20:00 截止19:30 容量30': (
            "create",
            {
                "title": "周六要塞",
                "date": "2026-08-16",
                "time": "20:00",
                "deadline_time": "19:30",
                "capacity": 30,
            },
        ),
        "/活动 创建要塞 2026-08-16 20:00 截止19:30 容量30": (
            "create",
            {
                "title": "要塞",
                "date": "2026-08-16",
                "time": "20:00",
                "preset": "fortress",
                "deadline_time": "19:30",
                "capacity": 30,
            },
        ),
        "/活动 报名 12 火": ("register", {"event_id": 12, "preference": "火"}),
        "报名火要塞": (
            "register",
            {"event_id": 0, "preference": "火", "event_hint": "要塞"},
        ),
        "/活动 取消报名 12": (
            "cancel_registration",
            {"event_id": 12, "note": ""},
        ),
        "/活动 自动分组 12": ("auto_balance", {"event_id": 12, "note": ""}),
        "/活动 周期 12 weekly:SA:20:00": (
            "recurrence",
            {"event_id": 12, "recurrence_rule": "weekly:SA:20:00"},
        ),
    }
    for text, (action, args) in cases.items():
        command = parse_community_command(text)
        assert command is not None
        assert command.namespace == "event"
        assert command.action == action
        assert command.args == args

    for text in (
        "活动很好玩",
        "你觉得报名制度合理吗",
        "管理员在吗",
        "今天签到的人好多",
    ):
        assert parse_community_command(text) is None


def test_report_buffer_excludes_bot_controls_and_keeps_ordinary_group_chat():
    from qqbot_app.plugin.community_plugin import _is_report_control_message

    class Event:
        def __init__(self, at_bot: bool = False):
            self._at_bot = at_bot

        def is_tome(self):
            return self._at_bot

    assert _is_report_control_message(Event(True), "普通问题")
    assert _is_report_control_message(Event(), "菜单")
    assert _is_report_control_message(Event(), "小火猴你看这个")
    assert _is_report_control_message(Event(), "给我头衔 摸鱼王")
    assert not _is_report_control_message(Event(), "今晚大家一起打王者")


def test_complete_feature_dependencies_are_validated():
    settings = get_settings()
    features = replace(
        settings.community.features,
        enabled=True,
        privacy_center=True,
        time_capsules=True,
        meme_workshop=True,
    )
    community = replace(
        settings.community,
        features=features,
        time_capsule_media_archive=True,
    )
    errors = replace(
        settings,
        community=community,
        features=replace(settings.features, image_moderation=False),
    ).startup_errors()
    assert "TIME_CAPSULE_MEDIA_ARCHIVE=true requires FEATURE_IMAGE_MODERATION=true" in errors
    assert "FEATURE_MEME_WORKSHOP=true requires FEATURE_IMAGE_MODERATION=true" in errors


def test_complete_feature_limits_are_validated():
    settings = get_settings()
    broken = replace(
        settings.community,
        poll_max_options=1,
        group_pet_season_days=0,
        time_capsule_max_days=0,
        mini_game_default_timeout_seconds=1,
        voice_max_chars=0,
    )
    errors = replace(settings, community=broken).startup_errors()
    assert "POLL_MAX_OPTIONS must be between 2 and 20" in errors
    assert "GROUP_PET_SEASON_DAYS must be between 1 and 365" in errors
    assert "TIME_CAPSULE_MAX_DAYS must be between 1 and 3650" in errors
    assert "MINI_GAME_DEFAULT_TIMEOUT_SECONDS must be between 10 and 3600" in errors
    assert "VOICE_MAX_CHARS must be between 1 and 2000" in errors
