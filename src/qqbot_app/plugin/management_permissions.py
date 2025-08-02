"""Fail-closed runtime capability checks for state-changing group actions."""

from __future__ import annotations

import json
import time
from pathlib import Path

from nonebot.adapters.onebot.v11 import Bot
from nonebot.log import logger

from ..config import get_settings

_SETTINGS = get_settings()
_ROLES: dict[int, str] = {}
_CHECKED_AT: dict[int, float] = {}
_ROLE_TTL_SEC = 300.0


def _capability_path() -> Path:
    db_path = Path(_SETTINGS.db_path)
    return db_path.parent / "management_capabilities.json"


def role_for(group_id: int) -> str:
    return _ROLES.get(group_id, "unknown")


def can_manage(group_id: int) -> bool:
    """Only a verified owner/admin role may perform destructive group actions."""
    return _SETTINGS.features.group_tools and role_for(group_id) in {"owner", "admin"}


def snapshot() -> dict:
    groups = []
    for group_id in sorted(_SETTINGS.enabled_groups):
        role = role_for(group_id)
        groups.append(
            {
                "group_id": group_id,
                "role": role,
                "management_allowed": role in {"owner", "admin"},
                "checked_at": _CHECKED_AT.get(group_id, 0.0),
            }
        )
    return {
        "generated_at": time.time(),
        "feature_group_tools": _SETTINGS.features.group_tools,
        "actions": sorted(_SETTINGS.group_tool_actions),
        "groups": groups,
    }


def _persist_snapshot() -> None:
    path = _capability_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(snapshot(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)
    except Exception as exc:
        logger.warning(f"写入群管理权限快照失败: {exc}")


async def refresh_group(bot: Bot, group_id: int) -> str:
    """Refresh one group's bot role; errors are stored as unknown and deny actions."""
    role = "unknown"
    try:
        info = await bot.get_group_member_info(
            group_id=group_id,
            user_id=int(bot.self_id),
            no_cache=True,
        )
        candidate = str((info or {}).get("role", "unknown")).lower()
        if candidate in {"owner", "admin", "member"}:
            role = candidate
    except Exception as exc:
        logger.warning(f"群管理权限预检失败 group_id={group_id}: {exc}")
    _ROLES[group_id] = role
    _CHECKED_AT[group_id] = time.time()
    allowed = role in {"owner", "admin"}
    logger.info(f"management_preflight group_id={group_id} role={role} allowed={str(allowed).lower()}")
    _persist_snapshot()
    return role


async def refresh_all(bot: Bot) -> dict:
    for group_id in sorted(_SETTINGS.enabled_groups):
        await refresh_group(bot, group_id)
    return snapshot()


async def ensure_allowed(bot: Bot, group_id: int) -> bool:
    checked = _CHECKED_AT.get(group_id, 0.0)
    if time.time() - checked >= _ROLE_TTL_SEC:
        await refresh_group(bot, group_id)
    return can_manage(group_id)
