"""Security regression tests for public-template defaults."""

import asyncio
from dataclasses import replace

from qqbot_app.config import get_settings
from qqbot_app.plugin import admin, agent_tools, output_filter, self_maintain
from qqbot_app.profile_loader import PROFILE


def test_privileged_features_default_to_off():
    features = get_settings().features
    assert features.group_tools is False
    assert features.message_reactions is False
    assert features.self_maintain is False
    assert features.group_events is False
    assert features.persistent_history is False
    assert features.text_moderation is False
    assert features.loomy_remote is False
    assert features.audio_input is False
    assert features.memory is False
    assert features.group_memory is False
    assert features.daily_topic is False
    assert features.tts is False
    assert features.mj_reaction is False
    assert get_settings().ai_routing_v2_enabled is True
    assert get_settings().mj_reaction_cooldown_seconds == 0
    assert get_settings().tts_provider == "edge"
    assert get_settings().image_moderation_mode == "observe"
    assert get_settings().allow_member_group_tools is False


def test_group_memory_requires_memory_flag():
    settings = get_settings()
    broken = replace(
        settings,
        features=replace(settings.features, group_memory=True, memory=False),
    )
    assert any("FEATURE_GROUP_MEMORY" in error for error in broken.startup_errors())


def test_mj_reaction_cooldown_is_bounded():
    settings = get_settings()
    broken = replace(settings, mj_reaction_cooldown_seconds=3601)
    assert any("MJ_REACTION_COOLDOWN_SECONDS" in error for error in broken.startup_errors())


def test_tts_provider_requires_matching_config(monkeypatch):
    get_settings.cache_clear()
    try:
        monkeypatch.setenv("FEATURE_TTS", "true")
        monkeypatch.setenv("TTS_PROVIDER", "volc")
        get_settings.cache_clear()
        errors = get_settings().startup_errors()
        assert any("TTS_PROVIDER" in error for error in errors)

        monkeypatch.setenv("TTS_PROVIDER", "openai")
        get_settings.cache_clear()
        errors = get_settings().startup_errors()
        assert any("TTS_API_KEY" in error for error in errors)

        monkeypatch.setenv("TTS_API_KEY", "sk-test")
        get_settings.cache_clear()
        assert not any("TTS_" in error for error in get_settings().startup_errors())
    finally:
        get_settings.cache_clear()


def test_disabled_features_are_not_exposed_as_agent_tools():
    names = {item["function"]["name"] for item in agent_tools.get_tools_schema()}
    assert "generate_image_in_chat" not in names
    assert "set_group_avatar" not in names
    assert "search_history" not in names
    assert "web_search" not in names


def test_local_content_filter_is_opt_in(monkeypatch):
    monkeypatch.setattr(output_filter, "_CONTENT_FILTER_ENABLED", False)
    monkeypatch.setattr(
        output_filter,
        "is_output_blacklisted",
        lambda _text: (True, "test-rule"),
        raising=False,
    )
    assert output_filter.clean("ordinary reply") == "ordinary reply"

    monkeypatch.setattr(output_filter, "_CONTENT_FILTER_ENABLED", True)
    assert output_filter.clean("ordinary reply") is None


def test_admin_runtime_limits_are_bounded():
    assert admin._parse_limit_update(["daily", "200"]) == ("daily", 200)
    assert admin._parse_limit_update(["daily", "0"]) is None
    assert admin._parse_limit_update(["perminute", "1001"]) is None
    assert admin._parse_limit_update(["unknown", "5"]) is None


def test_strict_configuration_detects_partial_or_unsafe_profiles(monkeypatch):
    monkeypatch.setenv("AI_FALLBACK_API_KEY", "fallback-key")
    monkeypatch.delenv("AI_FALLBACK_BASE_URL", raising=False)
    monkeypatch.delenv("AI_FALLBACK_MODEL", raising=False)
    monkeypatch.setenv("AI_SECONDARY_API_KEY", "secondary-key")
    monkeypatch.delenv("AI_SECONDARY_BASE_URL", raising=False)
    monkeypatch.delenv("AI_SECONDARY_MODEL", raising=False)
    monkeypatch.setenv("AI_TERTIARY_API_KEY", "tertiary-key")
    monkeypatch.delenv("AI_TERTIARY_BASE_URL", raising=False)
    monkeypatch.delenv("AI_TERTIARY_MODEL", raising=False)
    monkeypatch.setenv("FEATURE_IMAGE_MODERATION", "true")
    monkeypatch.delenv("AI_IMAGE_REVIEW_API_KEY", raising=False)
    monkeypatch.delenv("AI_IMAGE_REVIEW_BASE_URL", raising=False)
    monkeypatch.delenv("AI_IMAGE_REVIEW_MODEL", raising=False)
    get_settings.cache_clear()
    try:
        errors = get_settings().startup_errors()
        assert any("AI_FALLBACK" in error and "all-or-none" in error for error in errors)
        assert any("AI_SECONDARY" in error and "all-or-none" in error for error in errors)
        assert any("AI_TERTIARY" in error and "all-or-none" in error for error in errors)
        # Blank media transport credentials safely reuse the validated primary profile.
        assert any("AI_IMAGE_REVIEW_MODEL" in error for error in errors)
    finally:
        get_settings.cache_clear()


def test_strict_configuration_rejects_unsupported_provider_and_bad_urls(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDER", "unknown")
    monkeypatch.setenv("AI_AGENT_BASE_URL", "not-a-url")
    monkeypatch.setenv("FEATURE_VIDEO", "true")
    monkeypatch.setenv("FILE_RELAY_BASE_URL", "relative/file/")
    get_settings.cache_clear()
    try:
        errors = get_settings().startup_errors()
        assert any("SEARCH_PROVIDER" in error for error in errors)
        assert any("AI_AGENT_BASE_URL" in error for error in errors)
        assert any("FILE_RELAY_BASE_URL" in error for error in errors)
    finally:
        get_settings.cache_clear()


def test_strict_configuration_rejects_invalid_reasoning_effort(monkeypatch):
    monkeypatch.setenv("AI_REASONING_EFFORT", "maximum")
    get_settings.cache_clear()
    try:
        errors = get_settings().startup_errors()
        assert any("AI_REASONING_EFFORT" in error for error in errors)
    finally:
        get_settings.cache_clear()


def test_primary_key_pool_can_supply_the_required_primary_key(monkeypatch):
    monkeypatch.setenv("ONEBOT_ACCESS_TOKEN", "test-onebot-token")
    monkeypatch.delenv("AI_PRIMARY_API_KEY", raising=False)
    monkeypatch.setenv("AI_PRIMARY_API_KEYS", "key-a,key-b,key-a")
    monkeypatch.setenv("ENABLED_GROUPS", "10001")
    get_settings.cache_clear()
    try:
        assert not any("AI_PRIMARY_API_KEY" in error for error in get_settings().startup_errors())
    finally:
        get_settings.cache_clear()


def test_media_timeout_must_stay_in_documented_range(monkeypatch):
    monkeypatch.setenv("AI_MEDIA_TIMEOUT_SECONDS", "10")
    get_settings.cache_clear()
    try:
        assert "AI_MEDIA_TIMEOUT_SECONDS must be >= 30" in get_settings().startup_errors()
    finally:
        get_settings.cache_clear()


def test_chat_timeout_must_stay_in_documented_range(monkeypatch):
    monkeypatch.setenv("AI_TIMEOUT_SECONDS", "2")
    get_settings.cache_clear()
    try:
        assert "AI_TIMEOUT_SECONDS must be >= 5" in get_settings().startup_errors()
    finally:
        get_settings.cache_clear()
    monkeypatch.setenv("AI_TIMEOUT_SECONDS", "300")
    get_settings.cache_clear()
    try:
        assert "AI_TIMEOUT_SECONDS must be <= 120" in get_settings().startup_errors()
    finally:
        get_settings.cache_clear()


def test_strict_configuration_requires_complete_loomy_profile(monkeypatch):
    monkeypatch.setenv("FEATURE_LOOMY_REMOTE", "true")
    monkeypatch.delenv("LOOMY_API_BASE_URL", raising=False)
    monkeypatch.setenv("LOOMY_API_KEY", "short")
    monkeypatch.setenv("LOOMY_TIMEOUT_SECONDS", "601")
    get_settings.cache_clear()
    try:
        errors = get_settings().startup_errors()
        assert any("LOOMY_API_BASE_URL" in error for error in errors)
        assert any("LOOMY_API_KEY" in error for error in errors)
        assert any("LOOMY_TIMEOUT_SECONDS" in error for error in errors)
    finally:
        get_settings.cache_clear()


def test_strict_configuration_rejects_non_finite_prices(monkeypatch):
    monkeypatch.setenv("FEATURE_SELF_MAINTAIN", "true")
    monkeypatch.setenv("MAINTAIN_INPUT_USD_PER_M", "nan")
    get_settings.cache_clear()
    try:
        assert "MAINTAIN_INPUT_USD_PER_M must be finite" in get_settings().startup_errors()
    finally:
        get_settings.cache_clear()


def test_minimal_chat_configuration_is_valid(monkeypatch):
    monkeypatch.setenv("ONEBOT_ACCESS_TOKEN", "test-onebot-token")
    monkeypatch.setenv("AI_PRIMARY_API_KEY", "test-primary-key")
    monkeypatch.setenv("ENABLED_GROUPS", "10001")
    for name in (
        "AI_SECONDARY_API_KEY",
        "AI_SECONDARY_BASE_URL",
        "AI_SECONDARY_MODEL",
        "AI_TERTIARY_API_KEY",
        "AI_TERTIARY_BASE_URL",
        "AI_TERTIARY_MODEL",
        "AI_FALLBACK_API_KEY",
        "AI_FALLBACK_BASE_URL",
        "AI_FALLBACK_MODEL",
        "FEATURE_IMAGE_MODERATION",
        "ALLOW_MEMBER_GROUP_TOOLS",
    ):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    try:
        assert get_settings().startup_errors() == []
    finally:
        get_settings.cache_clear()


def test_profile_is_externalized():
    assert PROFILE.display_name
    assert PROFILE.display_name in PROFILE.personality
    assert PROFILE.call_names
    assert PROFILE.trigger_keywords
    assert PROFILE.welcome_messages
    assert PROFILE.scheduled_messages


def test_self_maintain_rejects_path_traversal():
    ok, _ = self_maintain._is_allowed_path("src/qqbot_app/plugin/../../secrets.py")
    assert ok is False


async def test_member_cannot_trigger_mutating_agent_tool():
    class Bot:
        pass

    handlers = agent_tools.make_handlers(
        Bot(),
        group_id=10001,
        self_qq=30003,
        last_at_me_uid=20002,
    )
    result = await handlers["mute_user"]({"target_qq": 40004, "reason": "test"})
    assert result.startswith("拒绝")


async def test_admin_mutations_require_current_request_intent_and_grounded_target(monkeypatch):
    class Bot:
        def __init__(self):
            self.bans = []

        async def get_group_member_info(self, **_kwargs):
            return {"role": "member"}

        async def set_group_ban(self, **kwargs):
            self.bans.append(kwargs)

    bot = Bot()
    monkeypatch.setattr(
        agent_tools,
        "SETTINGS",
        replace(agent_tools.SETTINGS, group_tool_actions=frozenset({"mute", "kick", "recall"})),
    )

    async def allowed(*_args, **_kwargs):
        return True

    monkeypatch.setattr(agent_tools.management_permissions, "ensure_allowed", allowed)
    ungrounded = agent_tools.make_handlers(
        bot,
        group_id=10001,
        self_qq=30003,
        last_at_me_uid=99999,
        request_text="请禁言这个人",
    )
    result = await ungrounded["mute_user"]({"target_qq": 40004, "reason": "test"})
    assert "没有在当前请求中" in result

    no_intent = agent_tools.make_handlers(
        bot,
        group_id=10001,
        self_qq=30003,
        last_at_me_uid=99999,
        request_text="帮我处理一下",
        explicit_target_ids={40004},
    )
    result = await no_intent["mute_user"]({"target_qq": 40004, "reason": "test"})
    assert "没有明确要求禁言" in result

    grounded = agent_tools.make_handlers(
        bot,
        group_id=10001,
        self_qq=30003,
        last_at_me_uid=99999,
        request_text="请禁言这个人",
        explicit_target_ids={40004},
    )
    result = await grounded["mute_user"]({"target_qq": 40004, "reason": "test"})
    await asyncio.sleep(0)
    assert result.startswith("成功")
    assert bot.bans[-1]["user_id"] == 40004


async def test_agent_mutation_arguments_and_content_are_validated():
    class Bot:
        async def get_group_member_info(self, **_kwargs):
            return {"role": "member"}

    bot = Bot()
    handlers = agent_tools.make_handlers(
        bot,
        group_id=10002,
        self_qq=30003,
        last_at_me_uid=99999,
        request_text="把 QQ 40004 设为管理员，再把他的头衔和群名片改掉",
    )

    invalid_boolean = await handlers["set_group_admin"]({"target_qq": 40004, "enable": "false"})
    blocked_title = await handlers["set_special_title"]({"target_qq": 40004, "title": "智障"})
    blocked_card = await handlers["set_member_card"]({"target_qq": 40004, "card": "废物"})

    assert "enable 必须是 true 或 false" in invalid_boolean
    assert blocked_title.startswith("拒绝")
    assert "不合适内容" in blocked_card
