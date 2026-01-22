"""Persistent reminders and time capsules backed by durable community jobs."""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..config import get_settings
from .audit import AuditService
from .config import get_community_settings
from .domain_events import DomainEventService
from .extended_repository import ExtendedCommunityRepository
from .media_archive import delete_archived_media
from .models import TimeCapsule
from .repository import CommunityRepository

_RELATIVE_RE = re.compile(r"^(\d{1,5}|[一二两三四五六七八九十百]+)\s*(分钟|小时|天|周|个月|月|年)后$")
_ABSOLUTE_RE = re.compile(r"^(?:(\d{4})-)?(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})$")
_WEEK_RE = re.compile(r"^(下)?周([一二三四五六日天])\s*(\d{1,2}):(\d{2})$")
_DAY_RE = re.compile(r"^(今天|明天|后天)\s*(\d{1,2}):(\d{2})$")
_WEEKDAYS = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
_CN_NUMBERS = {
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}


def _parse_positive_integer(value: str) -> int:
    if value.isdigit():
        return int(value)
    if value in _CN_NUMBERS:
        return _CN_NUMBERS[value]
    if value.startswith("十") and len(value) == 2 and value[1] in _CN_NUMBERS:
        return 10 + _CN_NUMBERS[value[1]]
    if "十" in value:
        left, right = value.split("十", 1)
        tens = _CN_NUMBERS.get(left, 1)
        ones = _CN_NUMBERS.get(right, 0) if right else 0
        return tens * 10 + ones
    raise ValueError("不支持的中文数字")


def parse_delivery_time(value: str, *, timezone: str, now: float | None = None) -> float:
    """Parse a deliberately small, unambiguous Chinese reminder time grammar."""
    timestamp = time.time() if now is None else now
    text = " ".join(value.strip().split())
    relative = _RELATIVE_RE.fullmatch(text)
    if relative:
        amount = _parse_positive_integer(relative.group(1))
        seconds = {
            "分钟": 60,
            "小时": 3600,
            "天": 86400,
            "周": 7 * 86400,
            "个月": 30 * 86400,
            "月": 30 * 86400,
            "年": 365 * 86400,
        }[relative.group(2)]
        return timestamp + amount * seconds

    zone = ZoneInfo(timezone)
    local_now = datetime.fromtimestamp(timestamp, zone)
    absolute = _ABSOLUTE_RE.fullmatch(text)
    if absolute:
        year = int(absolute.group(1) or local_now.year)
        month, day, hour, minute = map(int, absolute.groups()[1:])
        candidate = datetime(year, month, day, hour, minute, tzinfo=zone)
        if absolute.group(1) is None and candidate.timestamp() <= timestamp:
            candidate = candidate.replace(year=year + 1)
        return candidate.timestamp()

    day = _DAY_RE.fullmatch(text)
    if day:
        delta = {"今天": 0, "明天": 1, "后天": 2}[day.group(1)]
        hour, minute = int(day.group(2)), int(day.group(3))
        candidate = (local_now + timedelta(days=delta)).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        if candidate.timestamp() <= timestamp:
            raise ValueError("提醒时间必须晚于当前时间")
        return candidate.timestamp()

    if text in {"明年今天", "一年后"}:
        try:
            candidate = local_now.replace(year=local_now.year + 1)
        except ValueError:  # February 29.
            candidate = local_now.replace(year=local_now.year + 1, day=28)
        return candidate.timestamp()

    week = _WEEK_RE.fullmatch(text)
    if week:
        force_next_week = bool(week.group(1))
        target = _WEEKDAYS[week.group(2)]
        hour = int(week.group(3))
        minute = int(week.group(4))
        delta = (target - local_now.weekday()) % 7
        if force_next_week:
            delta = delta + 7 if delta > 0 else 7
        elif delta == 0 and (hour, minute) <= (local_now.hour, local_now.minute):
            delta = 7
        candidate = (local_now + timedelta(days=delta)).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        return candidate.timestamp()
    raise ValueError("时间格式不明确，请使用“30分钟后”“周六 19:50”“明天 20:00”或“2026-08-20 20:00”")


class CapsuleService:
    def __init__(
        self,
        repository: ExtendedCommunityRepository,
        jobs: CommunityRepository,
        audit: AuditService,
        events: DomainEventService,
        *,
        data_root: Path | None = None,
    ):
        self._repository = repository
        self._jobs = jobs
        self._audit = audit
        self._events = events
        self._data_root = (data_root or Path(get_settings().db_path).parent).resolve()

    def _delete_archived_media(self, media_ref: str) -> bool:
        return delete_archived_media(
            media_ref,
            data_root=self._data_root,
            scopes=("capsules",),
        )

    async def create(
        self,
        group_id: int,
        creator_user_id: int,
        *,
        target_type: str,
        target_user_id: int,
        content_text: str,
        deliver_at: float,
        media_ref: str = "",
        now: float | None = None,
    ) -> TimeCapsule:
        settings = get_community_settings()
        timestamp = time.time() if now is None else now
        if deliver_at - timestamp > settings.time_capsule_max_days * 86400:
            raise ValueError(f"提醒最多可以设置到 {settings.time_capsule_max_days} 天后")
        capsule = await self._repository.create_capsule(
            group_id,
            creator_user_id,
            target_type=target_type,
            target_user_id=target_user_id,
            content_text=content_text,
            deliver_at=deliver_at,
            media_ref=media_ref,
            max_per_user=settings.time_capsule_max_per_user,
            now=timestamp,
        )
        job = await self._jobs.schedule_job(
            group_id,
            "capsule.deliver",
            f"capsule-deliver:{group_id}:{capsule.id}",
            {"capsule_id": capsule.id},
            deliver_at,
            max_attempts=5,
            now=timestamp,
        )
        await self._repository.set_capsule_job(group_id, capsule.id, job.id)
        capsule = await self._repository.get_capsule(group_id, capsule.id)
        assert capsule is not None
        await self._audit.record(
            group_id,
            creator_user_id,
            "capsule.created",
            object_type="capsule",
            object_id=str(capsule.id),
            details={"target_type": target_type, "job_id": job.id},
            now=timestamp,
        )
        return capsule

    async def cancel(
        self,
        group_id: int,
        requester_user_id: int,
        capsule_id: int,
        *,
        is_admin: bool = False,
        now: float | None = None,
    ) -> TimeCapsule:
        existing = await self._repository.get_capsule(group_id, capsule_id)
        capsule = await self._repository.cancel_capsule(
            group_id,
            capsule_id,
            requester_user_id,
            admin=is_admin,
            now=now,
        )
        if existing is not None and existing.media_ref:
            self._delete_archived_media(existing.media_ref)
            await self._repository.clear_capsule_media_ref(group_id, capsule_id)
            refreshed = await self._repository.get_capsule(group_id, capsule_id)
            if refreshed is not None:
                capsule = refreshed
        await self._audit.record(
            group_id,
            requester_user_id,
            "capsule.cancelled",
            object_type="capsule",
            object_id=str(capsule_id),
        )
        return capsule

    async def list(self, group_id: int, user_id: int) -> list[TimeCapsule]:
        return await self._repository.list_capsules(group_id, user_id)

    async def mark_delivered(self, group_id: int, capsule_id: int, *, now: float | None = None) -> bool:
        existing = await self._repository.get_capsule(group_id, capsule_id)
        changed = await self._repository.mark_capsule_delivered(group_id, capsule_id, now=now)
        if changed:
            if existing is not None and existing.media_ref:
                self._delete_archived_media(existing.media_ref)
                await self._repository.clear_capsule_media_ref(group_id, capsule_id)
            capsule = await self._repository.get_capsule(group_id, capsule_id)
            if capsule is not None:
                await self._events.emit(
                    "capsule.delivered",
                    group_id,
                    capsule.creator_user_id,
                    object_type="capsule",
                    object_id=str(capsule_id),
                    source_id="delivered",
                    now=now,
                )
        return changed

    async def export_user_data(self, group_id: int, user_id: int) -> list[dict[str, Any]]:
        return await self._repository.export_user_capsules(group_id, user_id)

    async def clear_user_data(self, group_id: int, user_id: int) -> None:
        pending = await self._repository.list_capsules(group_id, user_id, statuses=("scheduled",), limit=1000)
        for capsule in pending:
            if capsule.media_ref:
                self._delete_archived_media(capsule.media_ref)
        await self._repository.clear_user_capsules(group_id, user_id)
        for capsule in pending:
            if capsule.media_ref:
                await self._repository.clear_capsule_media_ref(group_id, capsule.id)
