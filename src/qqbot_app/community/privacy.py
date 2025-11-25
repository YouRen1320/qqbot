"""Per-group community privacy service with a bounded, explicitly invalidated cache."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any

from .audit import AuditService
from .models import PrivacyPreferences
from .repository import CommunityRepository

_CACHE_TTL_SECONDS = 300.0
_ClearHook = Callable[[int, int], Awaitable[None]]
_UpdateHook = Callable[[int, int, dict[str, bool]], Awaitable[None]]
_ExportHook = Callable[[int, int], Awaitable[Any]]


class PrivacyService:
    """The sole source of defaults and permission checks for public community content."""

    def __init__(self, repository: CommunityRepository, audit: AuditService):
        self._repository = repository
        self._audit = audit
        self._cache: dict[tuple[int, int], tuple[float, PrivacyPreferences]] = {}
        self._clear_hooks: list[_ClearHook] = []
        self._update_hooks: list[_UpdateHook] = []
        self._export_hooks: dict[str, _ExportHook] = {}

    async def get(self, group_id: int, user_id: int, *, now: float | None = None) -> PrivacyPreferences:
        timestamp = time.time() if now is None else now
        key = (group_id, user_id)
        cached = self._cache.get(key)
        if cached and timestamp - cached[0] < _CACHE_TTL_SECONDS:
            return cached[1]
        preferences = await self._repository.get_privacy(group_id, user_id)
        self._cache[key] = (timestamp, preferences)
        return preferences

    async def update(
        self,
        group_id: int,
        user_id: int,
        changes: dict[str, bool],
        *,
        now: float | None = None,
    ) -> PrivacyPreferences:
        # Privacy-reducing changes clear derived public data first. If the process
        # crashes between steps, over-removal is safer than leaving opted-out data public.
        for hook in tuple(self._update_hooks):
            await hook(group_id, user_id, changes)
        preferences = await self._repository.set_privacy(group_id, user_id, changes, now=now)
        self._cache.pop((group_id, user_id), None)
        await self._audit.record(
            group_id,
            user_id,
            "privacy.updated",
            object_type="community_user",
            object_id=str(user_id),
            details={"field_count": len(changes)},
            now=now,
        )
        return preferences

    def invalidate(self, group_id: int, user_id: int) -> None:
        self._cache.pop((group_id, user_id), None)

    def register_clear_hook(self, hook: _ClearHook) -> None:
        if hook not in self._clear_hooks:
            self._clear_hooks.append(hook)

    def register_update_hook(self, hook: _UpdateHook) -> None:
        if hook not in self._update_hooks:
            self._update_hooks.append(hook)

    def register_export_hook(self, section: str, hook: _ExportHook) -> None:
        if not section or section == "privacy":
            raise ValueError("invalid community export section")
        self._export_hooks[section] = hook

    async def can_include_in_report(self, group_id: int, user_id: int) -> bool:
        return (await self.get(group_id, user_id)).include_in_reports

    async def can_quote_publicly(self, group_id: int, user_id: int) -> bool:
        preferences = await self.get(group_id, user_id)
        return preferences.include_in_reports and preferences.allow_public_quotes

    async def can_create_highlight(self, group_id: int, user_id: int) -> bool:
        return (await self.get(group_id, user_id)).allow_highlights

    async def can_show_public_stats(self, group_id: int, user_id: int) -> bool:
        return (await self.get(group_id, user_id)).allow_public_stats

    async def can_show_profile_card(self, group_id: int, user_id: int) -> bool:
        preferences = await self.get(group_id, user_id)
        return preferences.allow_public_stats and preferences.allow_profile_card

    def can_show_profile_card_cached(self, group_id: int, user_id: int) -> bool:
        """Fail closed for synchronous send guards after a privacy write invalidates the cache.

        Callers must first use the async permission check. A ready reply must
        not retain permission after a concurrent update, even when its SQLite
        delivery claim was already queued before that update committed.
        """
        cached = self._cache.get((group_id, user_id))
        return bool(
            cached and time.time() - cached[0] < _CACHE_TTL_SECONDS
            and cached[1].allow_public_stats and cached[1].allow_profile_card
        )

    async def can_proactively_interact(self, group_id: int, user_id: int) -> bool:
        return (await self.get(group_id, user_id)).allow_proactive_interaction

    async def clear_derived_profile(self, group_id: int, user_id: int) -> None:
        """Delete registered derived stores without touching safety or management audit logs."""
        for hook in tuple(self._clear_hooks):
            await hook(group_id, user_id)
        self.invalidate(group_id, user_id)
        await self._audit.record(
            group_id,
            user_id,
            "privacy.derived_profile_cleared",
            object_type="community_user",
            object_id=str(user_id),
        )

    async def export_user_data(self, group_id: int, user_id: int) -> dict[str, Any]:
        preferences = await self.get(group_id, user_id)
        payload: dict[str, Any] = {
            "privacy": {
                "include_in_reports": preferences.include_in_reports,
                "allow_public_quotes": preferences.allow_public_quotes,
                "allow_highlights": preferences.allow_highlights,
                "allow_public_stats": preferences.allow_public_stats,
                "allow_proactive_interaction": preferences.allow_proactive_interaction,
                "allow_profile_card": preferences.allow_profile_card,
                "updated_at": preferences.updated_at,
            },
            "highlights": [],
            "event_participation": [],
            "votes": [],
            "achievements": [],
            "capsules": [],
        }
        for section, hook in self._export_hooks.items():
            payload[section] = await hook(group_id, user_id)
        return payload
