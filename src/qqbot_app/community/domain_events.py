"""Persisted, idempotent community domain-event fan-out.

Events are facts emitted by deterministic services. Consumers may update achievements,
pet XP or other derived state, but an event itself is stored once and never inferred
from model output.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

from nonebot.log import logger

from .extended_repository import ExtendedCommunityRepository
from .models import CommunityDomainEvent

EventConsumer = Callable[[CommunityDomainEvent], Awaitable[None]]


def stable_event_id(
    event_type: str,
    group_id: int,
    object_type: str,
    object_id: str,
    source_id: str,
) -> str:
    raw = f"{event_type}|{group_id}|{object_type}|{object_id}|{source_id}".encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:24]
    return f"{event_type}:{digest}"


class DomainEventService:
    def __init__(self, repository: ExtendedCommunityRepository):
        self._repository = repository
        self._consumers: dict[str, EventConsumer] = {}

    def register_consumer(self, name: str, consumer: EventConsumer) -> None:
        value = name.strip()
        if not value or len(value) > 80:
            raise ValueError("consumer name must contain 1-80 characters")
        self._consumers[value] = consumer

    async def replay_pending(
        self,
        *,
        consumer_names: tuple[str, ...] | None = None,
        limit_per_consumer: int = 500,
    ) -> dict[str, int]:
        """Replay events missing a successful consumer marker after restart or failure."""
        names = consumer_names or tuple(self._consumers)
        processed: dict[str, int] = {}
        for name in names:
            consumer = self._consumers.get(name)
            if consumer is None:
                continue
            count = 0
            events = await self._repository.pending_domain_events_for_consumer(name, limit=limit_per_consumer)
            for event in events:
                try:
                    await consumer(event)
                except Exception as exc:
                    await self._repository.mark_domain_event_consumer(
                        event.event_id,
                        name,
                        success=False,
                        error_type=type(exc).__name__,
                    )
                    logger.warning(
                        f"community domain replay failed event={event.event_type} "
                        f"consumer={name} error={type(exc).__name__}"
                    )
                else:
                    await self._repository.mark_domain_event_consumer(event.event_id, name, success=True)
                    count += 1
            processed[name] = count
        return processed

    async def emit(
        self,
        event_type: str,
        group_id: int,
        actor_user_id: int,
        *,
        object_type: str,
        object_id: str,
        source_id: str,
        payload: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> CommunityDomainEvent:
        timestamp = time.time() if now is None else now
        sanitized_payload = self._sanitize_payload(payload or {})
        event = CommunityDomainEvent(
            event_id=stable_event_id(event_type, group_id, object_type, object_id, source_id),
            event_type=event_type[:80],
            group_id=group_id,
            actor_user_id=actor_user_id,
            object_type=object_type[:40],
            object_id=object_id[:100],
            payload=sanitized_payload,
            created_at=timestamp,
        )
        created = await self._repository.add_domain_event(event)
        # A repeated caller may be recovering after a consumer failed. Consumers that
        # already succeeded are skipped, while failed/unprocessed consumers are retried.
        for name, consumer in tuple(self._consumers.items()):
            if await self._repository.domain_event_consumer_processed(event.event_id, name):
                continue
            try:
                await consumer(event)
            except Exception as exc:
                await self._repository.mark_domain_event_consumer(
                    event.event_id,
                    name,
                    success=False,
                    error_type=type(exc).__name__,
                    now=timestamp,
                )
                logger.warning(
                    f"community domain consumer failed event={event.event_type} "
                    f"consumer={name} error={type(exc).__name__}"
                )
            else:
                await self._repository.mark_domain_event_consumer(
                    event.event_id, name, success=True, now=timestamp
                )
        if created:
            logger.info(
                f"community domain event type={event.event_type} group={group_id} "
                f"object={event.object_type}:{event.object_id}"
            )
        return event

    @staticmethod
    def _sanitize_payload(payload: dict[str, Any]) -> dict[str, Any]:
        """Keep bounded structured facts, never raw messages or secrets."""
        forbidden = ("token", "secret", "password", "authorization", "reasoning")
        result: dict[str, Any] = {}
        for raw_key, value in payload.items():
            key = str(raw_key)[:60]
            if any(part in key.casefold() for part in forbidden):
                continue
            if isinstance(value, (bool, int, float)) or value is None:
                result[key] = value
            elif isinstance(value, str):
                result[key] = value[:300]
            elif isinstance(value, (list, tuple)):
                items: list[Any] = []
                for item in value[:100]:
                    if isinstance(item, (bool, int, float)) or item is None:
                        items.append(item)
                    elif isinstance(item, str):
                        items.append(item[:100])
                result[key] = items
            elif isinstance(value, dict):
                # Nested action metadata is supported but bounded by a serialization check.
                try:
                    encoded = json.dumps(value, ensure_ascii=False)
                except (TypeError, ValueError):
                    continue
                if len(encoded) <= 2000:
                    result[key] = value
        return result
