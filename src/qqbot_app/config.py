"""Typed runtime configuration and safe-by-default feature switches."""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be one of: true, false, 1, 0, yes, no, on, off")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc


def _env_int_set(name: str) -> frozenset[int]:
    values: set[int] = set()
    for item in os.getenv(name, "").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            values.add(int(item))
        except ValueError as exc:
            raise ValueError(f"{name} contains a non-numeric value: {item!r}") from exc
    return frozenset(values)


def _env_str_set(name: str) -> frozenset[str]:
    return frozenset(item.strip().lower() for item in os.getenv(name, "").split(",") if item.strip())


def _env_int_tuple(name: str, default: tuple[int, ...]) -> tuple[int, ...]:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    values: list[int] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            values.append(int(item))
        except ValueError as exc:
            raise ValueError(f"{name} must contain comma-separated integers") from exc
    return tuple(values)


def _env_optional_int(name: str) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a numeric account ID") from exc


def _is_http_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _number_error(name: str, *, integer: bool, minimum: float) -> str | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        value = int(raw) if integer else float(raw)
    except ValueError:
        kind = "an integer" if integer else "a number"
        return f"{name} must be {kind}"
    if not integer and not math.isfinite(value):
        return f"{name} must be finite"
    if value < minimum:
        return f"{name} must be >= {minimum:g}"
    return None


@dataclass(frozen=True)
class FeatureSettings:
    """Optional capabilities; state-changing and costly features default off."""

    passive_chat: bool
    message_reactions: bool
    persistent_history: bool
    text_moderation: bool
    image_moderation: bool
    voice_moderation: bool
    group_tools: bool
    title_requests: bool
    group_events: bool
    self_maintain: bool
    image_generation: bool
    vision: bool
    video: bool
    audio_input: bool
    scheduler: bool
    gun_codes: bool
    loomy_remote: bool
    memory: bool
    group_memory: bool
    daily_topic: bool
    tts: bool
    mj_reaction: bool
    music: bool
    hotlists: bool
    bilibili: bool
    weather: bool


@dataclass(frozen=True)
class CommunityFeatureSettings:
    """Community capabilities are nested so the legacy feature surface stays bounded."""

    enabled: bool
    privacy_center: bool
    highlights: bool
    group_reports: bool
    event_center: bool
    polls: bool
    achievements: bool
    group_pet: bool
    knowledge_base: bool
    time_capsules: bool
    mini_games: bool
    collection_book: bool
    quote_quiz: bool
    affinity: bool
    daily_waifu: bool
    daily_husbando: bool
    popularity_cup: bool
    encounters: bool
    birthdays: bool
    emoji_quiz: bool
    fate_test: bool
    genshin_quiz: bool
    genshin_account: bool
    meme_workshop: bool
    voice_persona: bool


@dataclass(frozen=True)
class CommunitySettings:
    """Validated settings shared by the independently gated community services."""

    features: CommunityFeatureSettings
    timezone: str
    job_poll_seconds: int
    job_batch_size: int
    job_lease_seconds: int
    audit_keep_days: int
    highlight_min_votes: int
    highlight_max_per_day: int
    highlight_media_archive: bool
    highlight_media_max_mb: int
    highlight_sync_essence: bool
    report_timezone: str
    report_daily_hour: int
    report_weekly_weekday: int
    report_weekly_hour: int
    report_auto_publish: bool
    report_preview_ttl_minutes: int
    report_message_retention_days: int
    report_max_messages_per_day: int
    report_max_ai_calls_per_group_day: int
    report_include_quotes: bool
    report_max_public_quotes: int
    event_max_active_per_group: int
    event_max_participants: int
    event_reminder_defaults: tuple[int, ...]
    event_allow_member_create: bool
    event_allow_member_register_others: bool
    event_attendance_grace_minutes: int
    poll_max_active_per_group: int
    poll_max_options: int
    poll_default_duration_minutes: int
    achievement_daily_xp_cap: int
    achievement_public_by_default: bool
    group_pet_season_days: int
    group_pet_daily_xp_cap: int
    knowledge_max_items_per_group: int
    knowledge_max_content_chars: int
    time_capsule_max_days: int
    time_capsule_max_per_user: int
    time_capsule_media_archive: bool
    time_capsule_media_max_mb: int
    mini_game_max_active_per_group: int
    mini_game_default_timeout_seconds: int
    affinity_gift_points: int
    affinity_delegate_points: int
    affinity_reunion_points: int
    affinity_daily_cap: int
    affinity_gift_daily_limit: int
    genshin_quiz_questions_per_game: int
    genshin_quiz_round_seconds: int
    genshin_quiz_reveal_gap_seconds: int
    genshin_quiz_cooldown_seconds: int
    genshin_quiz_score_per_correct: int
    genshin_api_timeout_seconds: int
    genshin_api_cooldown_seconds: int
    genshin_api_max_per_group_day: int
    genshin_api_max_per_user_day: int
    waifu_image_max_mb: int
    waifu_history_keep_days: int
    meme_max_image_mb: int
    meme_rate_limit_seconds: int
    meme_temp_keep_minutes: int
    voice_max_chars: int
    voice_rate_limit_seconds: int
    voice_default_character: str
    social_action_cooldown_seconds: int


@dataclass(frozen=True)
class Settings:
    """Application settings sourced from environment variables."""

    enabled_groups: frozenset[int]
    admin_qq: int | None
    db_path: str
    daily_limit_per_group: int
    per_minute_limit: int
    quiet_hours_start_minutes: int
    quiet_hours_end_minutes: int
    history_keep_per_group: int
    usage_log_keep_days: int
    scheduled_message_hour: int
    daily_topic_hour: int
    tts_provider: str
    tts_api_key: str
    tts_base_url: str
    tts_model: str
    tts_voice: str
    tts_max_chars: int
    tts_rate_limit_seconds: int
    tts_timeout_seconds: int
    image_gen_daily_per_group: int
    music_daily_per_group: int
    hotlist_push_hour: int
    hotlist_push_minute: int
    ai_routing_v2_enabled: bool
    mj_reaction_cooldown_seconds: int
    profile_name: str
    profile_dir: str | None
    strict_config: bool
    allow_member_group_tools: bool
    group_tool_actions: frozenset[str]
    moderation_mode: str
    image_moderation_mode: str
    features: FeatureSettings
    community: CommunitySettings

    def startup_errors(self) -> list[str]:
        errors: list[str] = []
        # News owns its settings while sharing the application's strict startup validation.
        from .agent_config import get_agent_settings
        from .news.config import get_news_settings

        errors.extend(get_news_settings().errors())
        errors.extend(get_agent_settings().errors())
        if not self.enabled_groups:
            errors.append("ENABLED_GROUPS is empty; the bot would ignore every group")
        if any(group_id <= 0 for group_id in self.enabled_groups):
            errors.append("ENABLED_GROUPS must contain positive numeric IDs")
        if self.admin_qq is not None and self.admin_qq <= 0:
            errors.append("ADMIN_QQ must be a positive numeric ID")
        if not os.getenv("ONEBOT_ACCESS_TOKEN", "").strip():
            errors.append("configure ONEBOT_ACCESS_TOKEN")

        primary_keys = [
            item.strip()
            for item in (
                os.getenv("AI_PRIMARY_API_KEY", "")
                + ","
                + os.getenv("AI_PRIMARY_API_KEYS", "").replace("\n", ",")
            ).split(",")
            if item.strip()
        ]
        primary_key = primary_keys[0] if primary_keys else ""
        primary_base = os.getenv("AI_PRIMARY_BASE_URL", "https://api.openai.com/v1").strip()
        primary_model = os.getenv("AI_PRIMARY_MODEL", "gpt-4.1-mini").strip()
        if not primary_key:
            errors.append("configure AI_PRIMARY_API_KEY")
        if not _is_http_url(primary_base):
            errors.append("AI_PRIMARY_BASE_URL must be an absolute http(s) URL")
        if not primary_model:
            errors.append("configure AI_PRIMARY_MODEL")
        reasoning_effort = os.getenv("AI_REASONING_EFFORT", "").strip().lower()
        if reasoning_effort and reasoning_effort not in {
            "none",
            "minimal",
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
        }:
            errors.append("AI_REASONING_EFFORT must be one of: none, minimal, low, medium, high, xhigh, max")
        provider_prefix = os.getenv("AI_PROVIDER_PREFIX", "openai").strip()
        if not provider_prefix:
            errors.append("configure AI_PROVIDER_PREFIX")
        elif not re.fullmatch(r"[A-Za-z0-9_.-]+", provider_prefix):
            errors.append("AI_PROVIDER_PREFIX may contain only letters, numbers, '.', '_' and '-'")

        for name in (
            "AI_OMNI_BASE_URL",
            "AI_PRO_BASE_URL",
            "AI_AGENT_BASE_URL",
            "AI_IMAGE_INITIAL_BASE_URL",
        ):
            value = os.getenv(name, "").strip()
            if value and not _is_http_url(value):
                errors.append(f"{name} must be an absolute http(s) URL")

        for prefix in ("AI_SECONDARY", "AI_TERTIARY", "AI_FALLBACK"):
            provider = {
                f"{prefix}_API_KEY": os.getenv(f"{prefix}_API_KEY", "").strip(),
                f"{prefix}_BASE_URL": os.getenv(f"{prefix}_BASE_URL", "").strip(),
                f"{prefix}_MODEL": os.getenv(f"{prefix}_MODEL", "").strip(),
            }
            if any(provider.values()) and not all(provider.values()):
                errors.append(f"{prefix}_API_KEY, {prefix}_BASE_URL, and {prefix}_MODEL are all-or-none")
            base_url = provider[f"{prefix}_BASE_URL"]
            if base_url and not _is_http_url(base_url):
                errors.append(f"{prefix}_BASE_URL must be an absolute http(s) URL")

        if (
            self.features.group_tools
            or self.features.group_events
            or self.features.self_maintain
            or self.features.loomy_remote
            or self.features.group_memory
        ) and self.admin_qq is None:
            errors.append("ADMIN_QQ is required for privileged features")
        if self.allow_member_group_tools and not self.features.group_tools:
            errors.append("ALLOW_MEMBER_GROUP_TOOLS requires FEATURE_GROUP_TOOLS=true")
        if self.features.group_memory and not self.features.memory:
            errors.append("FEATURE_GROUP_MEMORY=true requires FEATURE_MEMORY=true")
        if self.features.daily_topic:
            quiet_start = self.quiet_hours_start_minutes
            quiet_end = self.quiet_hours_end_minutes
            if quiet_start != quiet_end:  # equal values disable quiet hours
                topic_min = self.daily_topic_hour * 60
                in_quiet = (
                    quiet_start <= topic_min < quiet_end
                    if quiet_start < quiet_end
                    else topic_min >= quiet_start or topic_min < quiet_end
                )
                if in_quiet:
                    errors.append(
                        "DAILY_TOPIC_HOUR must fall outside QUIET_HOURS; "
                        "a daily topic must not wake the group at night"
                    )
        valid_group_actions = {"mute", "kick", "recall", "title", "admin"}
        unknown_group_actions = self.group_tool_actions - valid_group_actions
        if unknown_group_actions:
            errors.append(
                "GROUP_TOOL_ACTIONS contains unsupported actions: " + ", ".join(sorted(unknown_group_actions))
            )
        if self.features.group_tools and not self.group_tool_actions:
            errors.append("GROUP_TOOL_ACTIONS must enable at least one of: mute, kick, recall, title, admin")

        if self.features.image_generation:
            # Media profiles follow the same override convention as omni/pro/agent:
            # blank credentials reuse the already validated primary provider.
            image_key = os.getenv("IMAGE_GEN_API_KEY", "").strip() or primary_key
            image_base = os.getenv("IMAGE_GEN_BASE_URL", "").strip() or primary_base
            if not image_key:
                errors.append(
                    "configure IMAGE_GEN_API_KEY or AI_PRIMARY_API_KEY when FEATURE_IMAGE_GENERATION=true"
                )
            if not _is_http_url(image_base):
                errors.append("IMAGE_GEN_BASE_URL or AI_PRIMARY_BASE_URL must be an absolute http(s) URL")
            if not os.getenv("IMAGE_GEN_MODEL", "gpt-image-1").strip():
                errors.append("IMAGE_GEN_MODEL is required when FEATURE_IMAGE_GENERATION=true")
            if self.image_gen_daily_per_group <= 0:
                errors.append(
                    "IMAGE_GEN_DAILY_PER_GROUP must be greater than 0 when FEATURE_IMAGE_GENERATION=true"
                )

        if self.features.music and self.music_daily_per_group <= 0:
            errors.append(
                "MUSIC_DAILY_PER_GROUP must be greater than 0 when FEATURE_MUSIC=true"
            )

        if self.moderation_mode not in {"observe", "enforce"}:
            errors.append("MODERATION_MODE must be one of: observe, enforce")
        if self.image_moderation_mode not in {"observe", "enforce"}:
            errors.append("IMAGE_MODERATION_MODE must be one of: observe, enforce")

        search_provider = os.getenv("SEARCH_PROVIDER", "tavily").strip().lower()
        if search_provider != "tavily":
            errors.append("SEARCH_PROVIDER currently supports only 'tavily'")

        if self.features.video:
            relay_base = os.getenv("FILE_RELAY_BASE_URL", "http://127.0.0.1:8080/file/").strip()
            if not _is_http_url(relay_base):
                errors.append("FILE_RELAY_BASE_URL must be an absolute http(s) URL")
            douyin_api = os.getenv("DOUYIN_API", "").strip()
            if douyin_api and not _is_http_url(douyin_api):
                errors.append("DOUYIN_API must be an absolute http(s) URL")

        if self.features.image_moderation:
            review_key = os.getenv("AI_IMAGE_REVIEW_API_KEY", "").strip() or primary_key
            review_base = os.getenv("AI_IMAGE_REVIEW_BASE_URL", "").strip() or primary_base
            review_model = os.getenv("AI_IMAGE_REVIEW_MODEL", "").strip()
            if not review_key:
                errors.append(
                    "configure AI_IMAGE_REVIEW_API_KEY or AI_PRIMARY_API_KEY when "
                    "FEATURE_IMAGE_MODERATION=true"
                )
            if not _is_http_url(review_base):
                errors.append(
                    "AI_IMAGE_REVIEW_BASE_URL or AI_PRIMARY_BASE_URL must be an absolute http(s) URL"
                )
            if not review_model:
                errors.append("AI_IMAGE_REVIEW_MODEL is required when FEATURE_IMAGE_MODERATION=true")
            initial_model = os.getenv("AI_IMAGE_INITIAL_MODEL", "").strip() or primary_model
            if review_model and review_model == initial_model:
                errors.append("AI_IMAGE_REVIEW_MODEL must differ from the initial omni model")

        breaker_error = _number_error("AI_PRIMARY_BREAKER_THRESHOLD", integer=True, minimum=0)
        if breaker_error:
            errors.append(breaker_error)
        media_timeout_error = _number_error("AI_MEDIA_TIMEOUT_SECONDS", integer=False, minimum=30)
        if media_timeout_error:
            errors.append(media_timeout_error)
        else:
            try:
                if float(os.getenv("AI_MEDIA_TIMEOUT_SECONDS", "180")) > 600:
                    errors.append("AI_MEDIA_TIMEOUT_SECONDS must be <= 600")
            except ValueError:
                pass
        chat_timeout_error = _number_error("AI_TIMEOUT_SECONDS", integer=False, minimum=5)
        if chat_timeout_error:
            errors.append(chat_timeout_error)
        else:
            try:
                if float(os.getenv("AI_TIMEOUT_SECONDS", "30")) > 120:
                    errors.append("AI_TIMEOUT_SECONDS must be <= 120")
            except ValueError:
                pass
        if self.features.tts:
            if self.tts_provider not in {"edge", "openai"}:
                errors.append("TTS_PROVIDER must be one of: edge, openai")
            if self.tts_provider == "openai" and not self.tts_api_key:
                errors.append("TTS_PROVIDER=openai requires TTS_API_KEY")
            if self.tts_max_chars < 1 or self.tts_max_chars > 500:
                errors.append("TTS_MAX_CHARS must be between 1 and 500")
            if self.tts_rate_limit_seconds < 0 or self.tts_rate_limit_seconds > 86400:
                errors.append("TTS_RATE_LIMIT_SECONDS must be between 0 and 86400")
            if self.tts_timeout_seconds < 5 or self.tts_timeout_seconds > 120:
                errors.append("TTS_TIMEOUT_SECONDS must be between 5 and 120")

        if self.features.loomy_remote:
            loomy_base = os.getenv("LOOMY_API_BASE_URL", "").strip()
            loomy_key = os.getenv("LOOMY_API_KEY", "").strip()
            if not _is_http_url(loomy_base):
                errors.append("LOOMY_API_BASE_URL must be an absolute http(s) URL")
            if len(loomy_key) < 32:
                errors.append("LOOMY_API_KEY must contain at least 32 characters")
            timeout_error = _number_error("LOOMY_TIMEOUT_SECONDS", integer=False, minimum=5)
            if timeout_error:
                errors.append(timeout_error)
            else:
                try:
                    if float(os.getenv("LOOMY_TIMEOUT_SECONDS", "180")) > 600:
                        errors.append("LOOMY_TIMEOUT_SECONDS must be <= 600")
                except ValueError:
                    pass

        if self.features.self_maintain:
            if not os.getenv("ANTHROPIC_API_KEY", "").strip():
                errors.append("ANTHROPIC_API_KEY is required when FEATURE_SELF_MAINTAIN=true")
            if not os.getenv("ANTHROPIC_MODEL", "").strip():
                errors.append("ANTHROPIC_MODEL is required when FEATURE_SELF_MAINTAIN=true")
            for name, integer, minimum in (
                ("MAINTAIN_THINKING_BUDGET", True, 1),
                ("MAINTAIN_MAX_TOKENS", True, 1),
                ("MAINTAIN_INPUT_USD_PER_M", False, 0),
                ("MAINTAIN_OUTPUT_USD_PER_M", False, 0),
                ("MAINTAIN_CACHE_READ_USD_PER_M", False, 0),
                ("MAINTAIN_CACHE_WRITE_USD_PER_M", False, 0),
            ):
                error = _number_error(name, integer=integer, minimum=minimum)
                if error:
                    errors.append(error)
            try:
                thinking = int(os.getenv("MAINTAIN_THINKING_BUDGET", "8000"))
                maximum = int(os.getenv("MAINTAIN_MAX_TOKENS", "16000"))
                if maximum <= thinking:
                    errors.append("MAINTAIN_MAX_TOKENS must be greater than MAINTAIN_THINKING_BUDGET")
            except ValueError:
                pass

        community = self.community
        community_features = community.features
        if community_features.enabled and not community_features.privacy_center:
            errors.append("FEATURE_COMMUNITY_PRIVACY=true is required when FEATURE_COMMUNITY=true")
        gated_community_features = {
            "FEATURE_HIGHLIGHTS": community_features.highlights,
            "FEATURE_GROUP_REPORTS": community_features.group_reports,
            "FEATURE_EVENT_CENTER": community_features.event_center,
            "FEATURE_POLLS": community_features.polls,
            "FEATURE_ACHIEVEMENTS": community_features.achievements,
            "FEATURE_GROUP_PET": community_features.group_pet,
            "FEATURE_KNOWLEDGE_BASE": community_features.knowledge_base,
            "FEATURE_TIME_CAPSULES": community_features.time_capsules,
            "FEATURE_MINI_GAMES": community_features.mini_games,
            "FEATURE_COLLECTION_BOOK": community_features.collection_book,
            "FEATURE_QUOTE_QUIZ": community_features.quote_quiz,
            "FEATURE_AFFINITY": community_features.affinity,
            "FEATURE_DAILY_WAIFU": community_features.daily_waifu,
            "FEATURE_DAILY_HUSBANDO": community_features.daily_husbando,
            "FEATURE_POPULARITY_CUP": community_features.popularity_cup,
            "FEATURE_ENCOUNTERS": community_features.encounters,
            "FEATURE_BIRTHDAYS": community_features.birthdays,
            "FEATURE_EMOJI_QUIZ": community_features.emoji_quiz,
            "FEATURE_FATE_TEST": community_features.fate_test,
            "FEATURE_GENSHIN_QUIZ": community_features.genshin_quiz,
            "FEATURE_GENSHIN_ACCOUNT": community_features.genshin_account,
            "FEATURE_MEME_WORKSHOP": community_features.meme_workshop,
            "FEATURE_VOICE_PERSONA": community_features.voice_persona,
        }
        for name, enabled in gated_community_features.items():
            if enabled and not community_features.enabled:
                errors.append(f"{name}=true requires FEATURE_COMMUNITY=true")
        if community.report_auto_publish and not community_features.group_reports:
            errors.append("REPORT_AUTO_PUBLISH requires FEATURE_GROUP_REPORTS=true")
        for name, timezone_name in (
            ("COMMUNITY_TIMEZONE", community.timezone),
            ("REPORT_TIMEZONE", community.report_timezone),
        ):
            try:
                ZoneInfo(timezone_name)
            except (ZoneInfoNotFoundError, ValueError):
                errors.append(f"{name} must be a valid IANA timezone")
        for name, value, minimum, maximum in (
            ("COMMUNITY_JOB_POLL_SECONDS", community.job_poll_seconds, 1, 3600),
            ("COMMUNITY_JOB_BATCH_SIZE", community.job_batch_size, 1, 100),
            ("COMMUNITY_JOB_LEASE_SECONDS", community.job_lease_seconds, 30, 3600),
            ("COMMUNITY_AUDIT_KEEP_DAYS", community.audit_keep_days, 1, 3650),
            ("HIGHLIGHT_MIN_VOTES", community.highlight_min_votes, 1, 1000),
            ("HIGHLIGHT_MAX_PER_DAY", community.highlight_max_per_day, 1, 10000),
            ("HIGHLIGHT_MEDIA_MAX_MB", community.highlight_media_max_mb, 1, 100),
            ("REPORT_DAILY_HOUR", community.report_daily_hour, 0, 23),
            ("REPORT_WEEKLY_WEEKDAY", community.report_weekly_weekday, 0, 6),
            ("REPORT_WEEKLY_HOUR", community.report_weekly_hour, 0, 23),
            ("REPORT_PREVIEW_TTL_MINUTES", community.report_preview_ttl_minutes, 1, 10080),
            ("REPORT_MESSAGE_RETENTION_DAYS", community.report_message_retention_days, 1, 365),
            ("REPORT_MAX_MESSAGES_PER_DAY", community.report_max_messages_per_day, 1, 100000),
            (
                "REPORT_MAX_AI_CALLS_PER_GROUP_DAY",
                community.report_max_ai_calls_per_group_day,
                0,
                100,
            ),
            ("REPORT_MAX_PUBLIC_QUOTES", community.report_max_public_quotes, 0, 20),
            ("EVENT_MAX_ACTIVE_PER_GROUP", community.event_max_active_per_group, 1, 1000),
            ("EVENT_MAX_PARTICIPANTS", community.event_max_participants, 1, 10000),
            (
                "EVENT_ATTENDANCE_GRACE_MINUTES",
                community.event_attendance_grace_minutes,
                0,
                1440,
            ),
            ("POLL_MAX_ACTIVE_PER_GROUP", community.poll_max_active_per_group, 1, 100),
            ("POLL_MAX_OPTIONS", community.poll_max_options, 2, 20),
            (
                "POLL_DEFAULT_DURATION_MINUTES",
                community.poll_default_duration_minutes,
                1,
                10080,
            ),
            ("ACHIEVEMENT_DAILY_XP_CAP", community.achievement_daily_xp_cap, 0, 10000),
            ("GROUP_PET_SEASON_DAYS", community.group_pet_season_days, 1, 365),
            ("GROUP_PET_DAILY_XP_CAP", community.group_pet_daily_xp_cap, 0, 10000),
            (
                "KNOWLEDGE_MAX_ITEMS_PER_GROUP",
                community.knowledge_max_items_per_group,
                1,
                100000,
            ),
            (
                "KNOWLEDGE_MAX_CONTENT_CHARS",
                community.knowledge_max_content_chars,
                100,
                1000000,
            ),
            ("TIME_CAPSULE_MAX_DAYS", community.time_capsule_max_days, 1, 3650),
            ("TIME_CAPSULE_MAX_PER_USER", community.time_capsule_max_per_user, 1, 1000),
            ("TIME_CAPSULE_MEDIA_MAX_MB", community.time_capsule_media_max_mb, 1, 50),
            (
                "MINI_GAME_MAX_ACTIVE_PER_GROUP",
                community.mini_game_max_active_per_group,
                1,
                100,
            ),
            (
                "AFFINITY_GIFT_POINTS",
                community.affinity_gift_points,
                1,
                10,
            ),
            (
                "AFFINITY_DELEGATE_POINTS",
                community.affinity_delegate_points,
                1,
                10,
            ),
            (
                "AFFINITY_REUNION_POINTS",
                community.affinity_reunion_points,
                0,
                5,
            ),
            (
                "AFFINITY_DAILY_CAP",
                community.affinity_daily_cap,
                1,
                100,
            ),
            (
                "AFFINITY_GIFT_DAILY_LIMIT",
                community.affinity_gift_daily_limit,
                1,
                20,
            ),
            (
                "MINI_GAME_DEFAULT_TIMEOUT_SECONDS",
                community.mini_game_default_timeout_seconds,
                10,
                3600,
            ),
            (
                "GENSHIN_QUIZ_QUESTIONS_PER_GAME",
                community.genshin_quiz_questions_per_game,
                1,
                20,
            ),
            (
                "GENSHIN_QUIZ_ROUND_SECONDS",
                community.genshin_quiz_round_seconds,
                10,
                120,
            ),
            (
                "GENSHIN_QUIZ_REVEAL_GAP_SECONDS",
                community.genshin_quiz_reveal_gap_seconds,
                2,
                60,
            ),
            (
                "GENSHIN_QUIZ_COOLDOWN_SECONDS",
                community.genshin_quiz_cooldown_seconds,
                0,
                86400,
            ),
            (
                "GENSHIN_QUIZ_SCORE_PER_CORRECT",
                community.genshin_quiz_score_per_correct,
                1,
                10,
            ),
            ("GENSHIN_API_TIMEOUT_SECONDS", community.genshin_api_timeout_seconds, 3, 30),
            ("GENSHIN_API_COOLDOWN_SECONDS", community.genshin_api_cooldown_seconds, 1, 60),
            ("GENSHIN_API_MAX_PER_GROUP_DAY", community.genshin_api_max_per_group_day, 1, 5000),
            ("GENSHIN_API_MAX_PER_USER_DAY", community.genshin_api_max_per_user_day, 1, 500),
            ("WAIFU_IMAGE_MAX_MB", community.waifu_image_max_mb, 1, 50),
            ("WAIFU_HISTORY_KEEP_DAYS", community.waifu_history_keep_days, 1, 3650),
            ("MEME_MAX_IMAGE_MB", community.meme_max_image_mb, 1, 50),
            ("MEME_RATE_LIMIT_SECONDS", community.meme_rate_limit_seconds, 0, 86400),
            ("MEME_TEMP_KEEP_MINUTES", community.meme_temp_keep_minutes, 1, 10080),
            ("VOICE_MAX_CHARS", community.voice_max_chars, 1, 2000),
            ("VOICE_RATE_LIMIT_SECONDS", community.voice_rate_limit_seconds, 0, 86400),
            (
                "SOCIAL_ACTION_COOLDOWN_SECONDS",
                community.social_action_cooldown_seconds,
                0,
                86400,
            ),
        ):
            if not minimum <= value <= maximum:
                errors.append(f"{name} must be between {minimum} and {maximum}")
        if any(value < 0 for value in community.event_reminder_defaults):
            errors.append("EVENT_REMINDER_DEFAULTS must contain non-negative integers")
        if len(set(community.event_reminder_defaults)) != len(community.event_reminder_defaults):
            errors.append("EVENT_REMINDER_DEFAULTS must not contain duplicate values")
        if community.highlight_media_archive:
            from pathlib import Path

            data_dir = Path(self.db_path).parent
            if data_dir.exists() and not os.access(data_dir, os.W_OK):
                errors.append("HIGHLIGHT_MEDIA_ARCHIVE=true requires a writable QQBOT_DB_PATH directory")
            if not self.features.image_moderation:
                errors.append("HIGHLIGHT_MEDIA_ARCHIVE=true requires FEATURE_IMAGE_MODERATION=true")
            if not community_features.highlights:
                errors.append("HIGHLIGHT_MEDIA_ARCHIVE=true requires FEATURE_HIGHLIGHTS=true")
        if community.highlight_sync_essence and not community_features.highlights:
            errors.append("HIGHLIGHT_SYNC_ESSENCE=true requires FEATURE_HIGHLIGHTS=true")
        if community.time_capsule_media_archive:
            from pathlib import Path

            data_dir = Path(self.db_path).parent
            if data_dir.exists() and not os.access(data_dir, os.W_OK):
                errors.append("TIME_CAPSULE_MEDIA_ARCHIVE=true requires a writable QQBOT_DB_PATH directory")
            if not self.features.image_moderation:
                errors.append("TIME_CAPSULE_MEDIA_ARCHIVE=true requires FEATURE_IMAGE_MODERATION=true")
            if not community_features.time_capsules:
                errors.append("TIME_CAPSULE_MEDIA_ARCHIVE=true requires FEATURE_TIME_CAPSULES=true")
        if community_features.meme_workshop:
            try:
                import PIL  # noqa: F401
            except ImportError:
                errors.append("FEATURE_MEME_WORKSHOP=true requires the media/Pillow extra")
            if not self.features.image_moderation:
                errors.append("FEATURE_MEME_WORKSHOP=true requires FEATURE_IMAGE_MODERATION=true")
        if community_features.group_pet and not community_features.achievements:
            # The pet can still run without public achievements, but its XP ledger consumes
            # the same domain-event stream; do not require the public badge UI.
            pass
        if not community.voice_default_character.strip():
            errors.append("VOICE_DEFAULT_CHARACTER must not be empty")

        for name, value, minimum, maximum in (
            ("DAILY_LIMIT_PER_GROUP", self.daily_limit_per_group, 0, 100000),
            ("PER_MINUTE_LIMIT", self.per_minute_limit, 0, 1000),
            ("QUIET_HOURS_START_MINUTES", self.quiet_hours_start_minutes, 0, 1439),
            ("QUIET_HOURS_END_MINUTES", self.quiet_hours_end_minutes, 0, 1439),
            ("HISTORY_KEEP_PER_GROUP", self.history_keep_per_group, 0, 1000000),
            ("USAGE_LOG_KEEP_DAYS", self.usage_log_keep_days, 1, 3650),
            ("SCHEDULED_MESSAGE_HOUR", self.scheduled_message_hour, 0, 23),
            ("DAILY_TOPIC_HOUR", self.daily_topic_hour, 0, 23),
            ("IMAGE_GEN_DAILY_PER_GROUP", self.image_gen_daily_per_group, 0, 1000),
            ("MUSIC_DAILY_PER_GROUP", self.music_daily_per_group, 0, 1000),
            ("HOTLIST_PUSH_HOUR", self.hotlist_push_hour, 0, 23),
            ("HOTLIST_PUSH_MINUTE", self.hotlist_push_minute, 0, 59),
            ("MJ_REACTION_COOLDOWN_SECONDS", self.mj_reaction_cooldown_seconds, 0, 3600),
        ):
            if not minimum <= value <= maximum:
                errors.append(f"{name} must be between {minimum} and {maximum}")
        for name in ("PORT", "QQBOT_BIND_PORT"):
            error = _number_error(name, integer=True, minimum=1)
            if error:
                errors.append(error)
            else:
                try:
                    if int(os.getenv(name, "8080")) > 65535:
                        errors.append(f"{name} must be <= 65535")
                except ValueError:
                    pass
        return errors


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings(
        enabled_groups=_env_int_set("ENABLED_GROUPS"),
        admin_qq=_env_optional_int("ADMIN_QQ"),
        db_path=os.getenv("QQBOT_DB_PATH", "./data/qqbot.db"),
        daily_limit_per_group=_env_int("DAILY_LIMIT_PER_GROUP", 300),
        per_minute_limit=_env_int("PER_MINUTE_LIMIT", 20),
        quiet_hours_start_minutes=_env_int("QUIET_HOURS_START_MINUTES", 0),
        quiet_hours_end_minutes=_env_int("QUIET_HOURS_END_MINUTES", 390),
        history_keep_per_group=_env_int("HISTORY_KEEP_PER_GROUP", 200),
        usage_log_keep_days=_env_int("USAGE_LOG_KEEP_DAYS", 90),
        scheduled_message_hour=_env_int("SCHEDULED_MESSAGE_HOUR", 10),
        daily_topic_hour=_env_int("DAILY_TOPIC_HOUR", 12),
        tts_provider=os.getenv("TTS_PROVIDER", "edge").strip().lower() or "edge",
        tts_api_key=os.getenv("TTS_API_KEY", "").strip(),
        tts_base_url=(os.getenv("TTS_BASE_URL", "https://api.siliconflow.cn/v1").strip() or "https://api.siliconflow.cn/v1").rstrip("/"),
        tts_model=os.getenv("TTS_MODEL", "").strip(),
        tts_voice=os.getenv("TTS_VOICE", "").strip(),
        tts_max_chars=_env_int("TTS_MAX_CHARS", 200),
        tts_rate_limit_seconds=_env_int("TTS_RATE_LIMIT_SECONDS", 60),
        tts_timeout_seconds=_env_int("TTS_TIMEOUT_SECONDS", 30),
        image_gen_daily_per_group=_env_int("IMAGE_GEN_DAILY_PER_GROUP", 0),
        music_daily_per_group=_env_int("MUSIC_DAILY_PER_GROUP", 30),
        hotlist_push_hour=_env_int("HOTLIST_PUSH_HOUR", 8),
        hotlist_push_minute=_env_int("HOTLIST_PUSH_MINUTE", 30),
        ai_routing_v2_enabled=_env_bool("AI_ROUTING_V2_ENABLED", True),
        mj_reaction_cooldown_seconds=_env_int("MJ_REACTION_COOLDOWN_SECONDS", 0),
        profile_name=os.getenv("QQBOT_PROFILE", "default").strip() or "default",
        profile_dir=os.getenv("QQBOT_PROFILE_DIR", "").strip() or None,
        strict_config=_env_bool("QQBOT_STRICT_CONFIG", True),
        allow_member_group_tools=_env_bool("ALLOW_MEMBER_GROUP_TOOLS", False),
        group_tool_actions=_env_str_set("GROUP_TOOL_ACTIONS"),
        moderation_mode=os.getenv("MODERATION_MODE", "enforce").strip().lower(),
        image_moderation_mode=os.getenv("IMAGE_MODERATION_MODE", "observe").strip().lower(),
        features=FeatureSettings(
            passive_chat=_env_bool("FEATURE_PASSIVE_CHAT", False),
            message_reactions=_env_bool("FEATURE_MESSAGE_REACTIONS", False),
            persistent_history=_env_bool("FEATURE_PERSISTENT_HISTORY", False),
            text_moderation=_env_bool("FEATURE_TEXT_MODERATION", False),
            image_moderation=_env_bool("FEATURE_IMAGE_MODERATION", False),
            voice_moderation=_env_bool("FEATURE_VOICE_MODERATION", False),
            group_tools=_env_bool("FEATURE_GROUP_TOOLS", False),
            title_requests=_env_bool("FEATURE_TITLE_REQUESTS", False),
            group_events=_env_bool("FEATURE_GROUP_EVENTS", False),
            self_maintain=_env_bool("FEATURE_SELF_MAINTAIN", False),
            image_generation=_env_bool("FEATURE_IMAGE_GENERATION", False),
            vision=_env_bool("FEATURE_VISION", False),
            video=_env_bool("FEATURE_VIDEO", False),
            audio_input=_env_bool("FEATURE_AUDIO_INPUT", False),
            scheduler=_env_bool("FEATURE_SCHEDULER", False),
            gun_codes=_env_bool("FEATURE_GUN_CODES", False),
            loomy_remote=_env_bool("FEATURE_LOOMY_REMOTE", False),
            memory=_env_bool("FEATURE_MEMORY", False),
            group_memory=_env_bool("FEATURE_GROUP_MEMORY", False),
            daily_topic=_env_bool("FEATURE_DAILY_TOPIC", False),
            tts=_env_bool("FEATURE_TTS", False),
            mj_reaction=_env_bool("FEATURE_MJ_REACTION", False),
            music=_env_bool("FEATURE_MUSIC", False),
            hotlists=_env_bool("FEATURE_HOTLISTS", False),
            bilibili=_env_bool("FEATURE_BILIBILI", False),
            weather=_env_bool("FEATURE_WEATHER", False),
        ),
        community=CommunitySettings(
            features=CommunityFeatureSettings(
                enabled=_env_bool("FEATURE_COMMUNITY", False),
                privacy_center=_env_bool("FEATURE_COMMUNITY_PRIVACY", True),
                highlights=_env_bool("FEATURE_HIGHLIGHTS", False),
                group_reports=_env_bool("FEATURE_GROUP_REPORTS", False),
                event_center=_env_bool("FEATURE_EVENT_CENTER", False),
                polls=_env_bool("FEATURE_POLLS", False),
                achievements=_env_bool("FEATURE_ACHIEVEMENTS", False),
                group_pet=_env_bool("FEATURE_GROUP_PET", False),
                knowledge_base=_env_bool("FEATURE_KNOWLEDGE_BASE", False),
                time_capsules=_env_bool("FEATURE_TIME_CAPSULES", False),
                mini_games=_env_bool("FEATURE_MINI_GAMES", False),
                collection_book=_env_bool("FEATURE_COLLECTION_BOOK", False),
                quote_quiz=_env_bool("FEATURE_QUOTE_QUIZ", False),
                affinity=_env_bool("FEATURE_AFFINITY", False),
                daily_waifu=_env_bool("FEATURE_DAILY_WAIFU", False),
                daily_husbando=_env_bool("FEATURE_DAILY_HUSBANDO", False),
                popularity_cup=_env_bool("FEATURE_POPULARITY_CUP", False),
                encounters=_env_bool("FEATURE_ENCOUNTERS", False),
                birthdays=_env_bool("FEATURE_BIRTHDAYS", False),
                emoji_quiz=_env_bool("FEATURE_EMOJI_QUIZ", False),
                fate_test=_env_bool("FEATURE_FATE_TEST", False),
                genshin_quiz=_env_bool("FEATURE_GENSHIN_QUIZ", False),
                genshin_account=_env_bool("FEATURE_GENSHIN_ACCOUNT", False),
                meme_workshop=_env_bool("FEATURE_MEME_WORKSHOP", False),
                voice_persona=_env_bool("FEATURE_VOICE_PERSONA", False),
            ),
            timezone=os.getenv("COMMUNITY_TIMEZONE", "Asia/Shanghai").strip() or "Asia/Shanghai",
            job_poll_seconds=_env_int("COMMUNITY_JOB_POLL_SECONDS", 30),
            job_batch_size=_env_int("COMMUNITY_JOB_BATCH_SIZE", 20),
            job_lease_seconds=_env_int("COMMUNITY_JOB_LEASE_SECONDS", 300),
            audit_keep_days=_env_int("COMMUNITY_AUDIT_KEEP_DAYS", 180),
            highlight_min_votes=_env_int("HIGHLIGHT_MIN_VOTES", 2),
            highlight_max_per_day=_env_int("HIGHLIGHT_MAX_PER_DAY", 20),
            highlight_media_archive=_env_bool("HIGHLIGHT_MEDIA_ARCHIVE", False),
            highlight_media_max_mb=_env_int("HIGHLIGHT_MEDIA_MAX_MB", 5),
            highlight_sync_essence=_env_bool("HIGHLIGHT_SYNC_ESSENCE", False),
            report_timezone=os.getenv("REPORT_TIMEZONE", "Asia/Shanghai").strip() or "Asia/Shanghai",
            report_daily_hour=_env_int("REPORT_DAILY_HOUR", 22),
            report_weekly_weekday=_env_int("REPORT_WEEKLY_WEEKDAY", 6),
            report_weekly_hour=_env_int("REPORT_WEEKLY_HOUR", 21),
            report_auto_publish=_env_bool("REPORT_AUTO_PUBLISH", False),
            report_preview_ttl_minutes=_env_int("REPORT_PREVIEW_TTL_MINUTES", 120),
            report_message_retention_days=_env_int("REPORT_MESSAGE_RETENTION_DAYS", 8),
            report_max_messages_per_day=_env_int("REPORT_MAX_MESSAGES_PER_DAY", 2000),
            report_max_ai_calls_per_group_day=_env_int("REPORT_MAX_AI_CALLS_PER_GROUP_DAY", 2),
            report_include_quotes=_env_bool("REPORT_INCLUDE_QUOTES", True),
            report_max_public_quotes=_env_int("REPORT_MAX_PUBLIC_QUOTES", 3),
            event_max_active_per_group=_env_int("EVENT_MAX_ACTIVE_PER_GROUP", 20),
            event_max_participants=_env_int("EVENT_MAX_PARTICIPANTS", 200),
            event_reminder_defaults=_env_int_tuple("EVENT_REMINDER_DEFAULTS", (1440, 120, 30, 5)),
            event_allow_member_create=_env_bool("EVENT_ALLOW_MEMBER_CREATE", False),
            event_allow_member_register_others=_env_bool("EVENT_ALLOW_MEMBER_REGISTER_OTHERS", False),
            event_attendance_grace_minutes=_env_int("EVENT_ATTENDANCE_GRACE_MINUTES", 30),
            poll_max_active_per_group=_env_int("POLL_MAX_ACTIVE_PER_GROUP", 5),
            poll_max_options=_env_int("POLL_MAX_OPTIONS", 10),
            poll_default_duration_minutes=_env_int("POLL_DEFAULT_DURATION_MINUTES", 120),
            achievement_daily_xp_cap=_env_int("ACHIEVEMENT_DAILY_XP_CAP", 20),
            achievement_public_by_default=_env_bool("ACHIEVEMENT_PUBLIC_BY_DEFAULT", True),
            group_pet_season_days=_env_int("GROUP_PET_SEASON_DAYS", 30),
            group_pet_daily_xp_cap=_env_int("GROUP_PET_DAILY_XP_CAP", 20),
            knowledge_max_items_per_group=_env_int("KNOWLEDGE_MAX_ITEMS_PER_GROUP", 5000),
            knowledge_max_content_chars=_env_int("KNOWLEDGE_MAX_CONTENT_CHARS", 20000),
            time_capsule_max_days=_env_int("TIME_CAPSULE_MAX_DAYS", 365),
            time_capsule_max_per_user=_env_int("TIME_CAPSULE_MAX_PER_USER", 50),
            time_capsule_media_archive=_env_bool("TIME_CAPSULE_MEDIA_ARCHIVE", False),
            time_capsule_media_max_mb=_env_int("TIME_CAPSULE_MEDIA_MAX_MB", 5),
            affinity_gift_points=_env_int("AFFINITY_GIFT_POINTS", 2),
            affinity_delegate_points=_env_int("AFFINITY_DELEGATE_POINTS", 3),
            affinity_reunion_points=_env_int("AFFINITY_REUNION_POINTS", 1),
            affinity_daily_cap=_env_int("AFFINITY_DAILY_CAP", 10),
            affinity_gift_daily_limit=_env_int("AFFINITY_GIFT_DAILY_LIMIT", 3),
            mini_game_max_active_per_group=_env_int("MINI_GAME_MAX_ACTIVE_PER_GROUP", 3),
            mini_game_default_timeout_seconds=_env_int("MINI_GAME_DEFAULT_TIMEOUT_SECONDS", 30),
            genshin_quiz_questions_per_game=_env_int("GENSHIN_QUIZ_QUESTIONS_PER_GAME", 10),
            genshin_quiz_round_seconds=_env_int("GENSHIN_QUIZ_ROUND_SECONDS", 25),
            genshin_quiz_reveal_gap_seconds=_env_int("GENSHIN_QUIZ_REVEAL_GAP_SECONDS", 5),
            genshin_quiz_cooldown_seconds=_env_int("GENSHIN_QUIZ_COOLDOWN_SECONDS", 600),
            genshin_quiz_score_per_correct=_env_int("GENSHIN_QUIZ_SCORE_PER_CORRECT", 2),
            genshin_api_timeout_seconds=_env_int("GENSHIN_API_TIMEOUT_SECONDS", 10),
            genshin_api_cooldown_seconds=_env_int("GENSHIN_API_COOLDOWN_SECONDS", 3),
            genshin_api_max_per_group_day=_env_int("GENSHIN_API_MAX_PER_GROUP_DAY", 300),
            genshin_api_max_per_user_day=_env_int("GENSHIN_API_MAX_PER_USER_DAY", 60),
            waifu_image_max_mb=_env_int("WAIFU_IMAGE_MAX_MB", 8),
            waifu_history_keep_days=_env_int("WAIFU_HISTORY_KEEP_DAYS", 180),
            meme_max_image_mb=_env_int("MEME_MAX_IMAGE_MB", 8),
            meme_rate_limit_seconds=_env_int("MEME_RATE_LIMIT_SECONDS", 60),
            meme_temp_keep_minutes=_env_int("MEME_TEMP_KEEP_MINUTES", 30),
            voice_max_chars=_env_int("VOICE_MAX_CHARS", 200),
            voice_rate_limit_seconds=_env_int("VOICE_RATE_LIMIT_SECONDS", 60),
            voice_default_character=(
                os.getenv("VOICE_DEFAULT_CHARACTER", "ai_char_1").strip() or "ai_char_1"
            ),
            social_action_cooldown_seconds=_env_int("SOCIAL_ACTION_COOLDOWN_SECONDS", 60),
        ),
    )
