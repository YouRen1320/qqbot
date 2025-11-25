"""Durable community job handler registry."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from .models import CommunityJob, JobResult

JobHandler = Callable[[CommunityJob, Any], Awaitable[JobResult]]
_HANDLERS: dict[str, JobHandler] = {}


def register_handler(job_type: str, handler: JobHandler, *, replace: bool = False) -> None:
    if not job_type or len(job_type) > 80:
        raise ValueError("job_type must contain 1-80 characters")
    if job_type in _HANDLERS and not replace:
        raise ValueError(f"job handler already registered: {job_type}")
    _HANDLERS[job_type] = handler


def get_handler(job_type: str) -> JobHandler | None:
    return _HANDLERS.get(job_type)


def clear_handlers_for_testing() -> None:
    _HANDLERS.clear()
