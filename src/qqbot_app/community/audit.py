"""Privacy-preserving audit records for community state changes."""

from __future__ import annotations

from typing import Any

from .repository import CommunityRepository

_FORBIDDEN_KEY_PARTS = (
    "api_key",
    "authorization",
    "token",
    "secret",
    "password",
    "content",
    "message",
    "reasoning",
    "privacy",
)


def sanitize_details(details: dict[str, Any] | None) -> dict[str, Any]:
    """Keep only bounded diagnostic scalars; raw messages and preferences are never logged."""
    sanitized: dict[str, Any] = {}
    for raw_key, value in (details or {}).items():
        key = str(raw_key)[:60]
        folded = key.casefold()
        if any(part in folded for part in _FORBIDDEN_KEY_PARTS):
            continue
        if isinstance(value, bool | int | float) or value is None:
            sanitized[key] = value
        elif isinstance(value, str):
            sanitized[key] = value[:120]
        elif isinstance(value, list | tuple):
            safe_items = [item for item in value[:20] if isinstance(item, bool | int | float)]
            sanitized[key] = safe_items
    return sanitized


class AuditService:
    def __init__(self, repository: CommunityRepository):
        self._repository = repository

    async def record(
        self,
        group_id: int,
        actor_user_id: int,
        action: str,
        *,
        object_type: str = "",
        object_id: str = "",
        success: bool = True,
        details: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> int:
        return await self._repository.add_audit(
            group_id,
            actor_user_id,
            action,
            object_type=object_type,
            object_id=object_id,
            success=success,
            details=sanitize_details(details),
            now=now,
        )
