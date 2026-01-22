"""Shared, non-monetized group pet and season service."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from .audit import AuditService
from .config import get_community_settings
from .domain_events import DomainEventService
from .extended_repository import ExtendedCommunityRepository
from .models import CommunityDomainEvent, GroupPetState, GroupSeason, PollSummary
from .repository import CommunityRepository

_EVENT_XP: dict[str, int] = {
    "highlight.published": 5,
    "event.registered": 1,
    "event.attended": 8,
    "event.completed": 10,
    "report.published": 10,
    "knowledge.created": 5,
    "poll.voted": 1,
    "poll.closed": 5,
    "game.completed": 5,
    "game.won": 5,
    "newcomer.helped": 5,
}


class GroupPetService:
    """Community progression without purchases, trading or random paid rewards."""

    def __init__(
        self,
        repository: ExtendedCommunityRepository,
        jobs: CommunityRepository,
        audit: AuditService,
        domain_events: DomainEventService,
    ):
        self._repository = repository
        self._jobs = jobs
        self._audit = audit
        self._domain_events = domain_events

    async def consume_event(self, event: CommunityDomainEvent) -> None:
        amount = _EVENT_XP.get(event.event_type, 0)
        if amount <= 0:
            return
        settings = get_community_settings()
        local_date = datetime.fromtimestamp(event.created_at, ZoneInfo(settings.timezone)).date().isoformat()
        user_id = event.actor_user_id if event.actor_user_id > 0 else 0
        season = await self._repository.active_season(event.group_id, now=event.created_at)
        _, state = await self._repository.award_pet_xp(
            event.group_id,
            user_id,
            source_type=event.event_type,
            source_id=event.event_id,
            amount=amount,
            local_date=local_date,
            daily_cap=settings.group_pet_daily_xp_cap,
            now=event.created_at,
        )
        if season is not None and user_id > 0:
            await self._domain_events.emit(
                "season.joined",
                event.group_id,
                user_id,
                object_type="season",
                object_id=str(season.id),
                source_id=event.event_id,
                payload={"season_id": season.id, "pet_level": state.level},
                now=event.created_at,
            )

    async def status(
        self, group_id: int, *, now: float | None = None
    ) -> tuple[GroupPetState, GroupSeason | None]:
        return (
            await self._repository.get_pet_state(group_id),
            await self._repository.active_season(group_id, now=now),
        )

    async def feed(self, group_id: int, user_id: int, *, now: float | None = None) -> GroupPetState:
        timestamp = time.time() if now is None else now
        allowed = await self._repository.consume_media_quota(
            group_id, user_id, "pet.feed", cooldown_seconds=6 * 3600, now=timestamp
        )
        if not allowed:
            raise ValueError("小火猴刚吃过，晚点再喂")
        state = await self._repository.update_pet_state(
            group_id, mood="happy", energy_delta=15, intimacy_delta=2, now=timestamp
        )
        await self._audit.record(
            group_id, user_id, "pet.fed", object_type="group_pet", object_id=str(group_id)
        )
        return state

    async def play(self, group_id: int, user_id: int, *, now: float | None = None) -> GroupPetState:
        timestamp = time.time() if now is None else now
        allowed = await self._repository.consume_media_quota(
            group_id, user_id, "pet.play", cooldown_seconds=2 * 3600, now=timestamp
        )
        if not allowed:
            raise ValueError("刚玩过，先让小火猴歇会儿")
        current = await self._repository.get_pet_state(group_id)
        if current.energy < 10:
            raise ValueError("小火猴没体力了，先喂点东西")
        state = await self._repository.update_pet_state(
            group_id, mood="excited", energy_delta=-10, intimacy_delta=3, now=timestamp
        )
        await self._audit.record(
            group_id, user_id, "pet.played", object_type="group_pet", object_id=str(group_id)
        )
        return state

    async def create_season(
        self,
        group_id: int,
        actor_user_id: int,
        *,
        name: str,
        starts_at: float | None = None,
        days: int | None = None,
        now: float | None = None,
    ) -> GroupSeason:
        timestamp = time.time() if now is None else now
        start = timestamp if starts_at is None else starts_at
        duration_days = days or get_community_settings().group_pet_season_days
        season = await self._repository.create_season(
            group_id,
            name=name or f"小火猴第 {len(await self._repository.list_seasons(group_id)) + 1} 赛季",
            starts_at=start,
            ends_at=start + duration_days * 86400,
            now=timestamp,
        )
        await self._jobs.schedule_job(
            group_id,
            "pet.season.start",
            f"pet-season-start:{group_id}:{season.id}",
            {"season_id": season.id},
            season.starts_at,
            replace_existing=True,
            now=timestamp,
        )
        await self._jobs.schedule_job(
            group_id,
            "pet.season.end",
            f"pet-season-end:{group_id}:{season.id}",
            {"season_id": season.id},
            season.ends_at,
            replace_existing=True,
            now=timestamp,
        )
        await self._audit.record(
            group_id,
            actor_user_id,
            "pet.season_created",
            object_type="season",
            object_id=str(season.id),
            details={"duration_days": duration_days},
            now=timestamp,
        )
        return season

    async def start_season(self, group_id: int, season_id: int, *, actor_user_id: int = 0) -> GroupSeason:
        changed = await self._repository.set_season_status(group_id, season_id, "active")
        if not changed:
            raise ValueError("赛季不存在或当前不能开始")
        await self._jobs.cancel_jobs_by_prefix(group_id, f"pet-season-start:{group_id}:{season_id}")
        season = await self._repository.get_season(group_id, season_id)
        assert season is not None
        await self._audit.record(
            group_id,
            actor_user_id,
            "pet.season_started",
            object_type="season",
            object_id=str(season_id),
        )
        return season

    async def end_season(self, group_id: int, season_id: int, *, actor_user_id: int = 0) -> GroupSeason:
        changed = await self._repository.set_season_status(group_id, season_id, "completed")
        if not changed:
            raise ValueError("赛季不存在或当前不能结束")
        await self._jobs.cancel_jobs_by_prefix(group_id, f"pet-season-end:{group_id}:{season_id}")
        season = await self._repository.get_season(group_id, season_id)
        assert season is not None
        await self._audit.record(
            group_id,
            actor_user_id,
            "pet.season_ended",
            object_type="season",
            object_id=str(season_id),
        )
        return season

    async def cancel_season(self, group_id: int, season_id: int, *, actor_user_id: int = 0) -> GroupSeason:
        changed = await self._repository.set_season_status(group_id, season_id, "cancelled")
        if not changed:
            raise ValueError("赛季不存在或已经结束")
        await self._jobs.cancel_jobs_by_prefix(group_id, f"pet-season-start:{group_id}:{season_id}")
        await self._jobs.cancel_jobs_by_prefix(group_id, f"pet-season-end:{group_id}:{season_id}")
        season = await self._repository.get_season(group_id, season_id)
        assert season is not None
        await self._audit.record(
            group_id,
            actor_user_id,
            "pet.season_cancelled",
            object_type="season",
            object_id=str(season_id),
        )
        return season

    async def list_seasons(self, group_id: int) -> list[GroupSeason]:
        return await self._repository.list_seasons(group_id)

    async def apply_story_poll(self, summary: PollSummary) -> None:
        poll = summary.poll
        season_id = int(poll.action_payload.get("season_id", 0) or 0)
        if season_id <= 0:
            return
        season = await self._repository.get_season(poll.group_id, season_id)
        if season is None or season.status not in {"planned", "active"}:
            return
        winner = str(poll.result.get("winner", ""))
        options = {item.option_key: item.label for item in summary.options}
        if winner not in options:
            return
        state: dict[str, Any] = dict(season.story_state)
        choices = list(state.get("choices", []))
        choices.append(
            {
                "poll_id": poll.id,
                "option_key": winner,
                "label": options[winner],
                "closed_at": poll.closed_at,
            }
        )
        state["choices"] = choices[-20:]
        await self._repository.update_season_story(poll.group_id, season_id, state)
        await self._audit.record(
            poll.group_id,
            0,
            "pet.story_choice_applied",
            object_type="season",
            object_id=str(season_id),
            details={"poll_id": poll.id},
        )

    async def export_user_data(self, group_id: int, user_id: int) -> dict[str, Any]:
        return {"xp_ledger": await self._repository.export_user_xp(group_id, user_id)}

    async def clear_user_data(self, group_id: int, user_id: int) -> None:
        await self._repository.clear_user_xp(group_id, user_id)
