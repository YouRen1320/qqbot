"""Profile-neutral activity presets; deployments may still rename teams in commands."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class EventPresetTeam:
    key: str
    display_name: str
    capacity: int | None = None


@dataclass(frozen=True)
class EventPreset:
    code: str
    display_name: str
    event_type: str
    teams: tuple[EventPresetTeam, ...]
    default_reminders: tuple[int, ...]
    attendance_enabled: bool = True


PRESETS: dict[str, EventPreset] = {
    "fortress": EventPreset(
        code="fortress",
        display_name="要塞",
        event_type="fortress",
        teams=(
            EventPresetTeam("fire", "火"),
            EventPresetTeam("water", "水"),
            EventPresetTeam("thunder", "雷"),
        ),
        default_reminders=(1440, 120, 30, 5),
    ),
}

_PRESET_ALIASES = {
    "要塞": "fortress",
    "fortress": "fortress",
}


def get_preset(value: str) -> EventPreset | None:
    code = _PRESET_ALIASES.get((value or "").strip().casefold())
    return PRESETS.get(code or "")
