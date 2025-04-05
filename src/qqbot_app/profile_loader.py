"""Load an editable bot profile without coupling identity to business code."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .config import get_settings


@dataclass(frozen=True)
class CommunityProfileLabels:
    report_title: str
    highlight_title: str
    event_title: str
    pet_name: str


@dataclass(frozen=True)
class BotProfile:
    display_name: str
    short_name: str
    aliases: tuple[str, ...]
    call_names: tuple[str, ...]
    self_reference_terms: tuple[str, ...]
    trigger_keywords: dict[str, float]
    personality: str
    agent_tools_hint: str
    help_menu_intro: str
    self_portrait_prompt: str
    welcome_messages: tuple[str, ...]
    scheduled_messages: dict[str, tuple[str, ...]]
    community: CommunityProfileLabels

    @property
    def plain_at_patterns(self) -> tuple[str, ...]:
        patterns: list[str] = []
        for alias in self.aliases:
            patterns.extend((f"@{alias}", f"＠{alias}"))
        return tuple(patterns)


def _profile_dir() -> Path:
    settings = get_settings()
    if settings.profile_dir:
        return Path(settings.profile_dir).expanduser().resolve()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", settings.profile_name):
        raise RuntimeError("QQBOT_PROFILE may contain only letters, numbers, '_' and '-'")
    return Path(__file__).parent / "profiles" / settings.profile_name


def _required_text(path: Path) -> str:
    if not path.is_file():
        raise RuntimeError(f"profile file is missing: {path}")
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise RuntimeError(f"profile file is empty: {path}")
    return text


def load_profile() -> BotProfile:
    directory = _profile_dir()
    config_path = directory / "profile.toml"
    if not config_path.is_file():
        raise RuntimeError(f"profile configuration is missing: {config_path}")
    with config_path.open("rb") as fh:
        raw = tomllib.load(fh)
    identity = raw.get("identity", {})
    messages = raw.get("messages", {})
    community_raw = raw.get("community", {})
    trigger_keywords = {
        str(key).casefold(): float(value) for key, value in raw.get("trigger_keywords", {}).items()
    }
    if any(value < 0 or value > 1 for value in trigger_keywords.values()):
        raise RuntimeError("profile trigger probabilities must be between 0 and 1")
    welcome_messages = tuple(
        str(value).strip() for value in messages.get("welcome", []) if str(value).strip()
    )
    if not welcome_messages:
        welcome_messages = ("欢迎加入，进群后请先查看群公告。",)
    scheduled_messages: dict[str, tuple[str, ...]] = {}
    schedule_raw = raw.get("scheduled_messages", {})
    if not isinstance(schedule_raw, dict):
        raise RuntimeError("profile scheduled_messages must be a TOML table")
    for key, value in schedule_raw.items():
        schedule_key = str(key).strip()
        try:
            date.fromisoformat(schedule_key if len(schedule_key) == 10 else f"2000-{schedule_key}")
        except ValueError as exc:
            raise RuntimeError(
                f"scheduled message key must be MM-DD or YYYY-MM-DD: {schedule_key!r}"
            ) from exc
        values = value if isinstance(value, list) else [value]
        candidates = tuple(str(item).strip() for item in values if str(item).strip())
        if not candidates:
            raise RuntimeError(f"scheduled message list is empty: {schedule_key!r}")
        scheduled_messages[schedule_key] = candidates
    aliases = tuple(str(v).strip() for v in identity.get("aliases", ["bot"]) if str(v).strip())
    call_names = tuple(
        str(v).strip().casefold() for v in identity.get("call_names", aliases) if str(v).strip()
    )
    return BotProfile(
        display_name=str(identity.get("display_name", "Group Chat Bot")),
        short_name=str(identity.get("short_name", "Bot")),
        aliases=aliases,
        call_names=call_names,
        self_reference_terms=tuple(
            str(v).casefold() for v in identity.get("self_reference_terms", ["bot", "机器人"])
        ),
        trigger_keywords=trigger_keywords,
        personality=_required_text(directory / "personality.txt"),
        agent_tools_hint=_required_text(directory / "agent_tools_hint.txt"),
        help_menu_intro=str(raw.get("help", {}).get("intro", "可用功能：")),
        self_portrait_prompt=_required_text(directory / "self_portrait_prompt.txt"),
        welcome_messages=welcome_messages,
        scheduled_messages=scheduled_messages,
        community=CommunityProfileLabels(
            report_title=str(community_raw.get("report_title", "群报")).strip() or "群报",
            highlight_title=str(community_raw.get("highlight_title", "群史")).strip() or "群史",
            event_title=str(community_raw.get("event_title", "活动中心")).strip() or "活动中心",
            pet_name=str(community_raw.get("pet_name", "小火猴")).strip() or "小火猴",
        ),
    )


PROFILE = load_profile()


def reload_profile() -> BotProfile:
    """热重载 Profile（管理命令 /reload profile 调用）。

    注意：image_gen.py 等模块在 import 时缓存了 PROFILE 字段（如 self_portrait_prompt），
    这些缓存不会自动更新。如需完整生效需重启或额外处理。
    """
    global PROFILE
    PROFILE = load_profile()
    return PROFILE
