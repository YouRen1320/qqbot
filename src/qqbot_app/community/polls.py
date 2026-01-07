"""Deterministic, group-scoped proposal and voting service."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from .audit import AuditService
from .config import get_community_settings
from .domain_events import DomainEventService
from .extended_repository import ExtendedCommunityRepository
from .models import Poll, PollSummary, PollVote
from .repository import CommunityRepository

PollActionHandler = Callable[[PollSummary], Awaitable[None]]


class PollService:
    """Manage votes; model output is never used to establish vote facts."""

    def __init__(
        self,
        repository: ExtendedCommunityRepository,
        jobs: CommunityRepository,
        audit: AuditService,
        events: DomainEventService,
    ):
        self._repository = repository
        self._jobs = jobs
        self._audit = audit
        self._events = events
        self._action_handlers: dict[str, PollActionHandler] = {}

    def register_action_handler(self, action_type: str, handler: PollActionHandler) -> None:
        if action_type not in {
            "select_report_theme",
            "select_next_game",
            "select_event_time",
            "select_pet_story_choice",
        }:
            raise ValueError("poll action is not whitelisted")
        self._action_handlers[action_type] = handler

    async def create(
        self,
        group_id: int,
        creator_user_id: int,
        *,
        title: str,
        options: Iterable[str],
        poll_type: str = "single",
        description: str = "",
        duration_minutes: int | None = None,
        closes_at: float | None = None,
        anonymous_display: bool = True,
        min_voters: int = 1,
        pass_ratio: float | None = None,
        action_type: str = "",
        action_payload: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> Poll:
        settings = get_community_settings()
        timestamp = time.time() if now is None else now
        duration = duration_minutes or settings.poll_default_duration_minutes
        close_time = closes_at if closes_at is not None else timestamp + duration * 60
        poll = await self._repository.create_poll(
            group_id,
            creator_user_id,
            title=title,
            description=description,
            poll_type=poll_type,
            options=options,
            closes_at=close_time,
            anonymous_display=anonymous_display,
            min_voters=min_voters,
            pass_ratio=pass_ratio,
            action_type=action_type,
            action_payload=action_payload,
            max_active=settings.poll_max_active_per_group,
            max_options=settings.poll_max_options,
            now=timestamp,
        )
        await self._audit.record(
            group_id,
            creator_user_id,
            "poll.created",
            object_type="poll",
            object_id=str(poll.id),
            details={
                "poll_type": poll.poll_type,
                "option_count": len(await self._repository.list_poll_options(group_id, poll.id)),
            },
            now=timestamp,
        )
        return poll

    async def open(
        self, group_id: int, actor_user_id: int, poll_id: int, *, now: float | None = None
    ) -> Poll:
        timestamp = time.time() if now is None else now
        poll = await self._repository.open_poll(group_id, poll_id, now=timestamp)
        job = await self._jobs.schedule_job(
            group_id,
            "poll.close",
            f"poll-close:{group_id}:{poll.id}",
            {"poll_id": poll.id},
            poll.closes_at,
            replace_existing=True,
            now=timestamp,
        )
        await self._audit.record(
            group_id,
            actor_user_id,
            "poll.opened",
            object_type="poll",
            object_id=str(poll.id),
            details={"job_id": job.id},
            now=timestamp,
        )
        return poll

    async def vote(
        self,
        group_id: int,
        user_id: int,
        poll_id: int,
        *,
        choices: Iterable[str] = (),
        ranking: Iterable[str] = (),
        now: float | None = None,
    ) -> PollVote:
        timestamp = time.time() if now is None else now
        vote = await self._repository.cast_poll_vote(
            group_id,
            poll_id,
            user_id,
            choices=choices,
            ranking=ranking,
            now=timestamp,
        )
        await self._audit.record(
            group_id,
            user_id,
            "poll.voted",
            object_type="poll",
            object_id=str(poll_id),
            details={"choice_count": len(vote.choices) or len(vote.ranking)},
            now=timestamp,
        )
        await self._events.emit(
            "poll.voted",
            group_id,
            user_id,
            object_type="poll",
            object_id=str(poll_id),
            source_id=f"vote:{user_id}:{vote.updated_at:.6f}",
            payload={"user_id": user_id},
            now=timestamp,
        )
        return vote

    async def remove_vote(self, group_id: int, user_id: int, poll_id: int) -> bool:
        changed = await self._repository.remove_poll_vote(group_id, poll_id, user_id)
        if changed:
            await self._audit.record(
                group_id, user_id, "poll.unvoted", object_type="poll", object_id=str(poll_id)
            )
        return changed

    async def close(
        self,
        group_id: int,
        actor_user_id: int,
        poll_id: int,
        *,
        force: bool = False,
        now: float | None = None,
    ) -> PollSummary:
        timestamp = time.time() if now is None else now
        before = await self._repository.get_poll(group_id, poll_id)
        if before is None:
            raise ValueError("投票不存在")
        transitioned = before.status == "open"
        summary = await self._repository.close_poll(group_id, poll_id, force=force, now=timestamp)
        if transitioned:
            await self._audit.record(
                group_id,
                actor_user_id,
                "poll.closed",
                object_type="poll",
                object_id=str(poll_id),
                details={
                    "voter_count": summary.voter_count,
                    "passed": bool(summary.poll.result.get("passed")),
                },
                now=timestamp,
            )
            await self._events.emit(
                "poll.closed",
                group_id,
                actor_user_id,
                object_type="poll",
                object_id=str(poll_id),
                source_id="closed",
                payload={
                    "winner": str(summary.poll.result.get("winner", "")),
                    "passed": bool(summary.poll.result.get("passed")),
                    "voter_count": summary.voter_count,
                },
                now=timestamp,
            )
        action_type = summary.poll.action_type
        if action_type and summary.poll.result.get("passed"):
            handler = self._action_handlers.get(action_type)
            claim_type = "poll.action"
            claim_id = f"{poll_id}:{action_type}"
            if handler is not None and not await self._repository.delivery_completed(
                group_id, claim_type, claim_id
            ):
                claimed = await self._repository.claim_delivery(
                    group_id, claim_type, claim_id, lease_seconds=300, now=timestamp
                )
                if not claimed:
                    raise RuntimeError("poll action is already being processed")
                try:
                    await handler(summary)
                except Exception:
                    await self._repository.release_delivery(group_id, claim_type, claim_id, now=timestamp)
                    raise
                await self._repository.complete_delivery(group_id, claim_type, claim_id, now=timestamp)
        return summary

    async def cancel(
        self, group_id: int, actor_user_id: int, poll_id: int, *, now: float | None = None
    ) -> bool:
        timestamp = time.time() if now is None else now
        changed = await self._repository.cancel_poll(group_id, poll_id, now=timestamp)
        await self._jobs.cancel_jobs_by_prefix(group_id, f"poll-close:{group_id}:{poll_id}", now=timestamp)
        await self._audit.record(
            group_id,
            actor_user_id,
            "poll.cancelled",
            object_type="poll",
            object_id=str(poll_id),
            success=changed,
            now=timestamp,
        )
        return changed

    async def options(self, group_id: int, poll_id: int):
        """Option rows for one poll (cup needs label→key mapping)."""
        return await self._repository.list_poll_options(group_id, poll_id)

    async def cancel_scheduled_close(self, group_id: int, poll_id: int, *, now: float) -> None:
        await self._repository.cancel_poll_close_job(group_id, poll_id, now=now)

    async def find_game_poll(self, group_id: int, game: str, *, closed: bool = False) -> Poll | None:
        """Look up the marked game directly; unrelated recent polls cannot hide it."""
        return await self._repository.find_game_poll(group_id, game, closed=closed)

    async def summary(self, group_id: int, poll_id: int, *, viewer_user_id: int = 0) -> PollSummary:
        return await self._repository.poll_summary(group_id, poll_id, viewer_user_id=viewer_user_id)

    async def list(self, group_id: int, *, include_closed: bool = False) -> list[Poll]:
        statuses = ("open", "draft", "closed") if include_closed else ("open", "draft")
        return await self._repository.list_polls(group_id, statuses=statuses)

    async def export_user_data(self, group_id: int, user_id: int) -> list[dict[str, Any]]:
        polls = await self._repository.list_polls(
            group_id, statuses=("draft", "open", "closed", "cancelled"), limit=500
        )
        result: list[dict[str, Any]] = []
        for poll in polls:
            vote = await self._repository.get_poll_vote(group_id, poll.id, user_id)
            if poll.creator_user_id != user_id and vote is None:
                continue
            result.append(
                {
                    "id": poll.id,
                    "title": poll.title,
                    "status": poll.status,
                    "created_by_me": poll.creator_user_id == user_id,
                    "vote": {
                        "choices": list(vote.choices),
                        "ranking": list(vote.ranking),
                    }
                    if vote
                    else None,
                    "created_at": poll.created_at,
                    "closed_at": poll.closed_at,
                }
            )
        return result

    async def clear_user_data(self, group_id: int, user_id: int) -> None:
        await self._repository.clear_user_poll_data(group_id, user_id)
