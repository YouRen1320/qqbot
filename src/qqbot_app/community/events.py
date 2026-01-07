"""Persistent, permission-neutral activity center domain service."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta
from time import time
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .audit import AuditService
from .config import get_community_settings
from .domain_events import DomainEventService
from .event_presets import EventPreset, get_preset
from .models import (
    CommunityEvent,
    EventParticipant,
    EventRegistrationResult,
    EventSummary,
    EventTeam,
    EventTeamDraft,
)
from .repository import CommunityRepository

_TEAM_KEY_RE = re.compile(r"[a-z][a-z0-9_-]{0,23}")
_WEEKLY_RULE_RE = re.compile(r"weekly:(MO|TU|WE|TH|FR|SA|SU):(\d{2}):(\d{2})", re.I)
_WEEKDAY_INDEX = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
_TEAM_ALIASES = {
    "火": "fire",
    "火要塞": "fire",
    "fire": "fire",
    "水": "water",
    "水要塞": "water",
    "water": "water",
    "雷": "thunder",
    "雷要塞": "thunder",
    "thunder": "thunder",
    "随机": "",
    "随便": "",
    "random": "",
}


class EventError(ValueError):
    """Expected user-facing event validation error."""


class EventNotFound(EventError):
    pass


class EventAmbiguous(EventError):
    pass


def parse_local_datetime(date_text: str, time_text: str, timezone: str) -> float:
    """Parse one explicit local date/time without guessing relative expressions."""
    try:
        zone = ZoneInfo(timezone)
        value = datetime.strptime(f"{date_text} {time_text}", "%Y-%m-%d %H:%M").replace(tzinfo=zone)
    except (ValueError, TypeError, ZoneInfoNotFoundError) as exc:
        raise EventError("时间格式应为 YYYY-MM-DD HH:MM") from exc
    return value.timestamp()


def validate_recurrence_rule(rule: str) -> str:
    value = (rule or "").strip().upper()
    if not value:
        return ""
    match = _WEEKLY_RULE_RE.fullmatch(value)
    if not match:
        raise EventError("周期格式应为 weekly:SA:20:00")
    hour, minute = int(match.group(2)), int(match.group(3))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise EventError("周期时间不合法")
    return value


def next_weekly_occurrence(rule: str, after: float, timezone: str) -> float:
    normalized = validate_recurrence_rule(rule)
    if not normalized:
        raise EventError("活动没有周期规则")
    match = _WEEKLY_RULE_RE.fullmatch(normalized)
    assert match is not None
    zone = ZoneInfo(timezone)
    local = datetime.fromtimestamp(after, zone)
    target_weekday = _WEEKDAY_INDEX[match.group(1).upper()]
    target_hour = int(match.group(2))
    target_minute = int(match.group(3))
    days = (target_weekday - local.weekday()) % 7
    candidate = (local + timedelta(days=days)).replace(
        hour=target_hour, minute=target_minute, second=0, microsecond=0
    )
    if candidate.timestamp() <= after:
        candidate += timedelta(days=7)
    return candidate.timestamp()


def normalize_preference(value: str) -> str:
    text = " ".join((value or "").strip().split())[:40]
    return _TEAM_ALIASES.get(text.casefold(), text)


def _validate_event_fields(
    *,
    title: str,
    description: str,
    timezone: str,
    start_at: float,
    registration_deadline: float | None,
    end_at: float | None,
    capacity: int | None,
    now: float,
) -> None:
    if not title.strip() or len(title.strip()) > 80:
        raise EventError("活动名称需为 1～80 字")
    if len(description) > 1000:
        raise EventError("活动描述最多 1000 字")
    try:
        ZoneInfo(timezone)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise EventError("活动时区不合法") from exc
    if start_at <= now:
        raise EventError("活动开始时间必须晚于当前时间")
    if registration_deadline is not None and registration_deadline > start_at:
        raise EventError("报名截止时间不能晚于活动开始时间")
    if end_at is not None and end_at <= start_at:
        raise EventError("活动结束时间必须晚于开始时间")
    if capacity is not None and capacity <= 0:
        raise EventError("活动容量必须大于 0")


def _team_key_from_display(display_name: str, index: int) -> str:
    folded = display_name.strip().casefold()
    alias = _TEAM_ALIASES.get(folded)
    if alias:
        return alias
    if _TEAM_KEY_RE.fullmatch(folded):
        return folded
    return f"team{index + 1}"


def normalize_teams(
    teams: list[tuple[str, int | None]], *, event_capacity: int | None
) -> list[tuple[str, str, int | None]]:
    if len(teams) > 20:
        raise EventError("一个活动最多 20 个队伍")
    normalized: list[tuple[str, str, int | None]] = []
    keys: set[str] = set()
    total = 0
    for index, (display_name, capacity) in enumerate(teams):
        display = " ".join(display_name.strip().split())[:20]
        if not display:
            raise EventError("队伍名称不能为空")
        if capacity is not None and capacity <= 0:
            raise EventError("队伍容量必须大于 0")
        key = _team_key_from_display(display, index)
        while key in keys:
            key = f"team{index + 1}_{len(keys) + 1}"
        keys.add(key)
        if capacity is not None:
            total += capacity
        normalized.append((key, display, capacity))
    if event_capacity is not None and total and total > event_capacity:
        raise EventError("队伍容量总和不能超过活动总容量")
    return normalized


def event_status_label(status: str) -> str:
    return {
        "draft": "草稿",
        "open": "报名中",
        "closed": "报名已关闭",
        "running": "进行中",
        "completed": "已完成",
        "cancelled": "已取消",
    }.get(status, status)


class EventService:
    """Activity lifecycle, registration, teams, reminders, and attendance."""

    def __init__(
        self,
        repository: CommunityRepository,
        audit: AuditService,
        domain_events: DomainEventService | None = None,
    ):
        self._repository = repository
        self._audit = audit
        self._domain_events = domain_events

    async def create_draft(
        self,
        group_id: int,
        creator_user_id: int,
        *,
        title: str,
        start_at: float,
        description: str = "",
        timezone: str | None = None,
        registration_deadline: float | None = None,
        end_at: float | None = None,
        capacity: int | None = None,
        allow_waitlist: bool = True,
        allow_member_signup: bool = True,
        recurrence_rule: str = "",
        preset: str = "",
        teams: list[tuple[str, int | None]] | None = None,
        parent_event_id: int | None = None,
        now: float | None = None,
    ) -> tuple[CommunityEvent, bool]:
        settings = get_community_settings()
        timestamp = time() if now is None else now
        zone = timezone or settings.timezone
        if capacity is not None and capacity > settings.event_max_participants:
            raise EventError("活动容量超过本群配置上限")
        recurrence = validate_recurrence_rule(recurrence_rule)
        _validate_event_fields(
            title=title,
            description=description,
            timezone=zone,
            start_at=start_at,
            registration_deadline=registration_deadline,
            end_at=end_at,
            capacity=capacity,
            now=timestamp,
        )
        event_preset: EventPreset | None = get_preset(preset) if preset else None
        raw_teams = list(teams or [])
        event_type = "generic"
        reminder_minutes = settings.event_reminder_defaults
        if event_preset is not None:
            event_type = event_preset.event_type
            reminder_minutes = event_preset.default_reminders
            if not raw_teams:
                raw_teams = [(item.display_name, item.capacity) for item in event_preset.teams]
        normalized_teams = normalize_teams(raw_teams, event_capacity=capacity)
        event, created = await self._repository.create_event(
            group_id,
            creator_user_id,
            event_type=event_type,
            title=title.strip(),
            description=description.strip(),
            timezone=zone,
            start_at=start_at,
            registration_deadline=registration_deadline,
            end_at=end_at,
            capacity=capacity,
            allow_waitlist=allow_waitlist,
            allow_member_signup=allow_member_signup,
            team_mode="balanced" if normalized_teams else "none",
            team_config={
                "teams_confirmed": False,
                "preset": event_preset.code if event_preset else "",
            },
            recurrence_rule=recurrence,
            parent_event_id=parent_event_id,
            teams=normalized_teams,
            reminder_minutes=tuple(reminder_minutes),
            max_active=settings.event_max_active_per_group,
            now=timestamp,
        )
        if created:
            await self._audit.record(
                group_id,
                creator_user_id,
                "event.created",
                object_type="event",
                object_id=str(event.id),
                details={"event_type": event.event_type},
                now=timestamp,
            )
            if self._domain_events is not None:
                await self._domain_events.emit(
                    "event.created",
                    group_id,
                    creator_user_id,
                    object_type="event",
                    object_id=str(event.id),
                    source_id="created",
                    payload={"event_type": event.event_type},
                    now=timestamp,
                )
        return event, created

    async def require_event(self, group_id: int, event_id: int) -> CommunityEvent:
        event = await self._repository.get_event(group_id, event_id)
        if event is None:
            raise EventNotFound("活动不存在")
        return event

    async def edit(
        self,
        group_id: int,
        actor_user_id: int,
        event_id: int,
        changes: dict[str, Any],
        *,
        now: float | None = None,
    ) -> CommunityEvent:
        timestamp = time() if now is None else now
        current = await self.require_event(group_id, event_id)
        normalized = dict(changes)
        if "recurrence_rule" in normalized:
            normalized["recurrence_rule"] = validate_recurrence_rule(str(normalized["recurrence_rule"]))
        candidate = {
            "title": str(normalized.get("title", current.title)),
            "description": str(normalized.get("description", current.description)),
            "timezone": current.timezone,
            "start_at": float(normalized.get("start_at", current.start_at)),
            "registration_deadline": normalized.get("registration_deadline", current.registration_deadline),
            "end_at": normalized.get("end_at", current.end_at),
            "capacity": normalized.get("capacity", current.capacity),
        }
        if candidate["registration_deadline"] is not None:
            candidate["registration_deadline"] = float(candidate["registration_deadline"])
        if candidate["end_at"] is not None:
            candidate["end_at"] = float(candidate["end_at"])
        if candidate["capacity"] is not None:
            candidate["capacity"] = int(candidate["capacity"])
            if candidate["capacity"] > get_community_settings().event_max_participants:
                raise EventError("活动容量超过本群配置上限")
        _validate_event_fields(now=timestamp, **candidate)
        try:
            updated = await self._repository.update_event(group_id, event_id, normalized, now=timestamp)
        except ValueError as exc:
            raise EventError(str(exc)) from exc
        if updated is None:
            raise EventError("当前活动状态不能编辑")
        if current.status in {"open", "closed"} and any(
            key in normalized for key in {"start_at", "registration_deadline", "end_at", "recurrence_rule"}
        ):
            await self.schedule_jobs(updated, now=timestamp)
        await self._audit.record(
            group_id,
            actor_user_id,
            "event.edited",
            object_type="event",
            object_id=str(event_id),
            details={"field_count": len(normalized)},
            now=timestamp,
        )
        return updated

    async def open_registration(
        self, group_id: int, actor_user_id: int, event_id: int, *, now: float | None = None
    ) -> CommunityEvent:
        timestamp = time() if now is None else now
        current = await self.require_event(group_id, event_id)
        deadline = current.registration_deadline or current.start_at
        if timestamp >= deadline or timestamp >= current.start_at:
            raise EventError("报名截止时间已过，不能开放")
        event = await self._repository.open_event(group_id, event_id, now=timestamp)
        if event is None:
            raise EventError("当前活动状态不能开放报名")
        await self.schedule_jobs(event, now=timestamp)
        await self._audit.record(
            group_id,
            actor_user_id,
            "event.opened",
            object_type="event",
            object_id=str(event_id),
            now=timestamp,
        )
        return event

    async def close_registration(
        self, group_id: int, actor_user_id: int, event_id: int, *, now: float | None = None
    ) -> CommunityEvent:
        timestamp = time() if now is None else now
        event = await self._repository.close_event_registration(group_id, event_id, now=timestamp)
        if event is None:
            raise EventError("当前活动不在报名中")
        await self._audit.record(
            group_id,
            actor_user_id,
            "event.registration_closed",
            object_type="event",
            object_id=str(event_id),
            now=timestamp,
        )
        return event

    async def cancel(
        self,
        group_id: int,
        actor_user_id: int,
        event_id: int,
        *,
        reason: str = "",
        now: float | None = None,
    ) -> CommunityEvent:
        timestamp = time() if now is None else now
        event = await self._repository.cancel_event(group_id, event_id, now=timestamp)
        if event is None:
            raise EventError("活动不存在或已结束")
        await self._repository.cancel_event_jobs(group_id, event_id, now=timestamp)
        await self._audit.record(
            group_id,
            actor_user_id,
            "event.cancelled",
            object_type="event",
            object_id=str(event_id),
            details={"reason_length": len(reason[:200])},
            now=timestamp,
        )
        return event

    async def start(
        self, group_id: int, event_id: int, *, actor_user_id: int = 0, now: float | None = None
    ) -> CommunityEvent:
        timestamp = time() if now is None else now
        current = await self.require_event(group_id, event_id)
        if current.status == "running":
            return current
        event = await self._repository.start_event(group_id, event_id, now=timestamp)
        if event is None:
            raise EventError("活动未开放或已经结束")
        await self._audit.record(
            group_id,
            actor_user_id,
            "event.started",
            object_type="event",
            object_id=str(event_id),
            now=timestamp,
        )
        return event

    async def complete(
        self, group_id: int, actor_user_id: int, event_id: int, *, now: float | None = None
    ) -> CommunityEvent:
        timestamp = time() if now is None else now
        current = await self.require_event(group_id, event_id)
        if current.status not in {"open", "closed", "running"}:
            raise EventError("活动需要先开放或开始后才能完成")
        event = await self._repository.complete_event(
            group_id,
            event_id,
            result_text=current.result_text,
            mvp_user_id=current.mvp_user_id,
            now=timestamp,
        )
        if event is None:
            raise EventError("当前活动不能完成")
        await self._repository.close_event_attendance(group_id, event_id, now=timestamp)
        await self._repository.cancel_event_jobs(group_id, event_id, now=timestamp)
        await self._audit.record(
            group_id,
            actor_user_id,
            "event.completed",
            object_type="event",
            object_id=str(event_id),
            now=timestamp,
        )
        if self._domain_events is not None:
            await self._domain_events.emit(
                "event.completed",
                group_id,
                event.creator_user_id,
                object_type="event",
                object_id=str(event_id),
                source_id="completed",
                payload={"completed_by": actor_user_id, "event_type": event.event_type},
                now=timestamp,
            )
        return event

    async def register(
        self,
        group_id: int,
        event_id: int,
        user_id: int,
        nick: str,
        *,
        preference: str = "",
        role_preference: str = "",
        note: str = "",
        registered_by_user_id: int | None = None,
        now: float | None = None,
    ) -> EventRegistrationResult:
        timestamp = time() if now is None else now
        event = await self.require_event(group_id, event_id)
        actor = registered_by_user_id or user_id
        if not event.allow_member_signup and actor == user_id:
            raise EventError("该活动不允许成员自助报名")
        try:
            result = await self._repository.register_event_participant(
                group_id,
                event_id,
                user_id,
                nick,
                preference=normalize_preference(preference),
                role_preference=role_preference.strip(),
                note=note.strip(),
                registered_by_user_id=actor,
                max_participants=get_community_settings().event_max_participants,
                now=timestamp,
            )
        except ValueError as exc:
            messages = {
                "event not found": "活动不存在",
                "event registration is not open": "活动当前不在报名中",
                "event registration deadline has passed": "报名截止时间已过",
                "event capacity reached": "活动已满且未开启候补",
            }
            raise EventError(messages.get(str(exc), str(exc))) from exc
        if result.changed:
            await self._audit.record(
                group_id,
                actor,
                "event.registered",
                object_type="event",
                object_id=str(event_id),
                details={"status": result.participant.signup_status},
                now=timestamp,
            )
            if self._domain_events is not None and result.participant.signup_status == "registered":
                await self._domain_events.emit(
                    "event.registered",
                    group_id,
                    user_id,
                    object_type="event",
                    object_id=str(event_id),
                    source_id=f"registered:{user_id}",
                    payload={"registered_by": actor},
                    now=timestamp,
                )
        return result

    async def withdraw(
        self,
        group_id: int,
        event_id: int,
        user_id: int,
        *,
        actor_user_id: int,
        leave: bool = False,
        note: str = "",
        now: float | None = None,
    ) -> EventRegistrationResult:
        timestamp = time() if now is None else now
        result = await self._repository.cancel_event_participation(
            group_id,
            event_id,
            user_id,
            leave=leave,
            note=note,
            now=timestamp,
        )
        if result is None:
            raise EventError("还没有报名这个活动")
        if result.changed:
            await self._audit.record(
                group_id,
                actor_user_id,
                "event.leave" if leave else "event.registration_cancelled",
                object_type="event",
                object_id=str(event_id),
                details={"promoted": bool(result.promoted)},
                now=timestamp,
            )
        return result

    async def set_teams(
        self,
        group_id: int,
        actor_user_id: int,
        event_id: int,
        teams: list[tuple[str, int | None]],
        *,
        now: float | None = None,
    ) -> list[EventTeam]:
        timestamp = time() if now is None else now
        event = await self.require_event(group_id, event_id)
        normalized = normalize_teams(teams, event_capacity=event.capacity)
        if not normalized:
            raise EventError("至少提供一个队伍")
        try:
            result = await self._repository.replace_event_teams(
                group_id,
                event_id,
                [
                    {"key": key, "name": display, "capacity": capacity}
                    for key, display, capacity in normalized
                ],
                team_mode="balanced",
                now=timestamp,
            )
        except ValueError as exc:
            raise EventError("报名开始后不能整体替换队伍") from exc
        await self._audit.record(
            group_id,
            actor_user_id,
            "event.teams_updated",
            object_type="event",
            object_id=str(event_id),
            details={"count": len(result)},
            now=timestamp,
        )
        return result

    @staticmethod
    def resolve_team_key(teams: list[EventTeam], value: str) -> str:
        folded = (value or "").strip().casefold()
        alias = _TEAM_ALIASES.get(folded, folded)
        for team in teams:
            if alias == team.team_key.casefold() or folded == team.display_name.casefold():
                return team.team_key
        raise EventError("没有这个队伍")

    async def assign_team(
        self,
        group_id: int,
        actor_user_id: int,
        event_id: int,
        user_id: int,
        team: str,
        *,
        now: float | None = None,
    ) -> EventParticipant:
        timestamp = time() if now is None else now
        teams = await self._repository.list_event_teams(group_id, event_id)
        team_key = self.resolve_team_key(teams, team)
        try:
            participant = await self._repository.assign_event_team(
                group_id,
                event_id,
                user_id,
                team_key,
                source="manual",
                now=timestamp,
            )
        except ValueError as exc:
            raise EventError("队伍不存在或人数已满") from exc
        if participant is None:
            raise EventError("目标不是已报名成员")
        await self._audit.record(
            group_id,
            actor_user_id,
            "event.team_assigned",
            object_type="event",
            object_id=str(event_id),
            details={"team": team_key},
            now=timestamp,
        )
        return participant

    async def auto_balance(
        self,
        group_id: int,
        actor_user_id: int,
        event_id: int,
        *,
        now: float | None = None,
    ) -> list[EventTeamDraft]:
        timestamp = time() if now is None else now
        teams = await self._repository.list_event_teams(group_id, event_id)
        if not teams:
            raise EventError("请先配置队伍")
        participants = await self._repository.list_event_participants(
            group_id, event_id, statuses=("registered",)
        )
        manual = {
            participant.user_id: participant.team_key
            for participant in participants
            if participant.team_key and participant.team_assignment_source == "manual"
        }
        counts = {team.team_key: 0 for team in teams}
        capacities = {team.team_key: team.capacity for team in teams}
        order = {team.team_key: team.sort_order for team in teams}
        for team_key in manual.values():
            if team_key in counts:
                counts[team_key] += 1
        assignments: dict[int, str] = {}
        candidates = [item for item in participants if item.user_id not in manual]
        candidates.sort(
            key=lambda item: hashlib.sha256(f"{event_id}:{item.user_id}".encode("utf-8")).hexdigest()
        )

        def has_space(team_key: str) -> bool:
            maximum = capacities[team_key]
            return maximum is None or counts[team_key] < maximum

        def choose_least() -> str:
            available = [team.team_key for team in teams if has_space(team.team_key)]
            if not available:
                raise EventError("队伍容量不足，无法完成分组")
            return min(
                available,
                key=lambda key: (
                    counts[key] / capacities[key] if capacities[key] else counts[key],
                    counts[key],
                    order[key],
                    key,
                ),
            )

        pending: list[EventParticipant] = []
        for participant in candidates:
            preference = normalize_preference(participant.preference)
            try:
                preferred_key = self.resolve_team_key(teams, preference) if preference else ""
            except EventError:
                preferred_key = ""
            if preferred_key and has_space(preferred_key):
                assignments[participant.user_id] = preferred_key
                counts[preferred_key] += 1
            else:
                pending.append(participant)
        for participant in pending:
            team_key = choose_least()
            assignments[participant.user_id] = team_key
            counts[team_key] += 1
        try:
            result = await self._repository.save_event_team_draft(
                group_id, event_id, assignments, now=timestamp
            )
        except ValueError as exc:
            raise EventError(str(exc)) from exc
        await self._audit.record(
            group_id,
            actor_user_id,
            "event.teams_balanced",
            object_type="event",
            object_id=str(event_id),
            details={"assigned": len(assignments)},
            now=timestamp,
        )
        return result

    async def confirm_teams(
        self, group_id: int, actor_user_id: int, event_id: int, *, now: float | None = None
    ) -> CommunityEvent:
        timestamp = time() if now is None else now
        try:
            event = await self._repository.confirm_event_team_draft(group_id, event_id, now=timestamp)
        except ValueError as exc:
            raise EventError("分组草稿已失效，请重新自动分组") from exc
        if event is None:
            raise EventError("没有待确认的分组草稿")
        await self._audit.record(
            group_id,
            actor_user_id,
            "event.teams_confirmed",
            object_type="event",
            object_id=str(event_id),
            now=timestamp,
        )
        return event

    async def check_in(
        self,
        group_id: int,
        event_id: int,
        user_id: int,
        *,
        actor_user_id: int,
        now: float | None = None,
    ) -> EventParticipant:
        timestamp = time() if now is None else now
        event = await self.require_event(group_id, event_id)
        if event.status in {"draft", "completed", "cancelled"}:
            raise EventError("当前活动不能签到")
        grace = get_community_settings().event_attendance_grace_minutes * 60
        earliest = event.start_at - 1800
        latest = event.end_at or event.start_at + max(grace, 4 * 3600)
        if not (earliest <= timestamp <= latest):
            raise EventError("当前不在活动签到时间内")
        if event.status in {"open", "closed"} and timestamp >= event.start_at:
            try:
                event = await self.start(group_id, event_id, actor_user_id=actor_user_id, now=timestamp)
            except EventError:
                pass
        attendance = "present" if timestamp <= event.start_at + grace else "late"
        participant = await self._repository.check_in_event_participant(
            group_id,
            event_id,
            user_id,
            attendance_status=attendance,
            now=timestamp,
        )
        if participant is None:
            raise EventError("只有已报名成员可以签到")
        await self._audit.record(
            group_id,
            actor_user_id,
            "event.checked_in",
            object_type="event",
            object_id=str(event_id),
            details={"attendance": attendance},
            now=timestamp,
        )
        if self._domain_events is not None:
            await self._domain_events.emit(
                "event.attended",
                group_id,
                user_id,
                object_type="event",
                object_id=str(event_id),
                source_id=f"attendance:{user_id}",
                payload={"attendance": attendance},
                now=timestamp,
            )
        return participant

    async def close_attendance(self, group_id: int, event_id: int, *, now: float | None = None) -> int:
        timestamp = time() if now is None else now
        return await self._repository.close_event_attendance(group_id, event_id, now=timestamp)

    async def set_result(
        self,
        group_id: int,
        actor_user_id: int,
        event_id: int,
        result_text: str,
        *,
        now: float | None = None,
    ) -> CommunityEvent:
        timestamp = time() if now is None else now
        value = " ".join((result_text or "").split())[:1000]
        if not value:
            raise EventError("活动结果不能为空")
        event = await self._repository.set_event_result(group_id, event_id, result_text=value, now=timestamp)
        if event is None:
            raise EventError("当前活动不能修改结果")
        await self._audit.record(
            group_id,
            actor_user_id,
            "event.result_updated",
            object_type="event",
            object_id=str(event_id),
            details={"length": len(value)},
            now=timestamp,
        )
        return event

    async def set_mvp(
        self,
        group_id: int,
        actor_user_id: int,
        event_id: int,
        user_id: int,
        *,
        now: float | None = None,
    ) -> CommunityEvent:
        timestamp = time() if now is None else now
        participant = await self._repository.get_event_participant(group_id, event_id, user_id)
        if participant is None or participant.signup_status != "registered":
            raise EventError("MVP 必须是已报名成员")
        event = await self._repository.set_event_result(
            group_id, event_id, mvp_user_id=user_id, now=timestamp
        )
        if event is None:
            raise EventError("当前活动不能设置 MVP")
        await self._audit.record(
            group_id,
            actor_user_id,
            "event.mvp_updated",
            object_type="event",
            object_id=str(event_id),
            now=timestamp,
        )
        return event

    async def summary(self, group_id: int, event_id: int) -> EventSummary:
        event = await self.require_event(group_id, event_id)
        counts = await self._repository.event_counts(group_id, event_id)
        teams = await self._repository.list_event_teams(group_id, event_id)
        participants = await self._repository.list_event_participants(
            group_id, event_id, statuses=("registered", "waitlisted", "leave")
        )
        return EventSummary(
            event=event,
            registered_count=counts.get("registered", 0),
            waitlisted_count=counts.get("waitlisted", 0),
            leave_count=counts.get("leave", 0),
            teams=tuple(teams),
            participants=tuple(participants),
        )

    async def resolve_context_event(
        self,
        group_id: int,
        *,
        purpose: str,
        event_hint: str = "",
        now: float | None = None,
    ) -> CommunityEvent:
        timestamp = time() if now is None else now
        events = await self._repository.list_context_events(
            group_id, now=timestamp, purpose=purpose, limit=20
        )
        hint = " ".join((event_hint or "").casefold().split())
        if hint:
            events = [
                event
                for event in events
                if hint in event.title.casefold() or hint in event.event_type.casefold()
            ]
        if not events:
            raise EventNotFound("当前没有符合条件的活动，请带活动编号")
        if len(events) > 1:
            raise EventAmbiguous("当前有多个活动，请带活动编号")
        return events[0]

    async def schedule_jobs(self, event: CommunityEvent, *, now: float | None = None) -> int:
        timestamp = time() if now is None else now
        if event.status not in {"open", "closed"}:
            return 0
        await self._repository.cancel_event_jobs(event.group_id, event.id, now=timestamp)
        scheduled = 0
        rules = await self._repository.list_event_reminder_rules(event.group_id, event.id)
        for rule in rules:
            if not rule.enabled:
                continue
            run_at = event.start_at - rule.minutes_before * 60
            if run_at <= timestamp:
                continue
            await self._repository.schedule_job(
                event.group_id,
                "event.reminder",
                f"event:{event.id}:reminder:{rule.minutes_before}:{int(event.start_at)}",
                {
                    "event_id": event.id,
                    "scheduled_start": event.start_at,
                    "minutes_before": rule.minutes_before,
                    "mention_mode": rule.mention_mode,
                },
                run_at,
                replace_existing=True,
                now=timestamp,
            )
            scheduled += 1
        if event.registration_deadline and event.registration_deadline > timestamp:
            await self._repository.schedule_job(
                event.group_id,
                "event.registration.close",
                f"event:{event.id}:registration-close:{int(event.registration_deadline)}",
                {
                    "event_id": event.id,
                    "scheduled_deadline": event.registration_deadline,
                },
                event.registration_deadline,
                replace_existing=True,
                now=timestamp,
            )
            scheduled += 1
        if event.start_at > timestamp:
            await self._repository.schedule_job(
                event.group_id,
                "event.start",
                f"event:{event.id}:start:{int(event.start_at)}",
                {"event_id": event.id, "scheduled_start": event.start_at},
                event.start_at,
                replace_existing=True,
                now=timestamp,
            )
            scheduled += 1
        grace = get_community_settings().event_attendance_grace_minutes * 60
        attendance_at = max(timestamp, event.start_at + grace)
        await self._repository.schedule_job(
            event.group_id,
            "event.attendance.close",
            f"event:{event.id}:attendance:{int(event.start_at)}",
            {"event_id": event.id, "scheduled_start": event.start_at},
            attendance_at,
            replace_existing=True,
            now=timestamp,
        )
        scheduled += 1
        if event.recurrence_rule:
            lead_at = max(timestamp, event.start_at - 3 * 86400)
            await self._repository.schedule_job(
                event.group_id,
                "event.recurrence.create",
                f"event:{event.id}:recurrence:{int(event.start_at)}",
                {"event_id": event.id, "scheduled_start": event.start_at},
                lead_at,
                replace_existing=True,
                now=timestamp,
            )
            scheduled += 1
        return scheduled

    async def create_next_occurrence(
        self,
        group_id: int,
        event_id: int,
        *,
        current_start: float | None = None,
        now: float | None = None,
    ) -> tuple[CommunityEvent, bool]:
        timestamp = time() if now is None else now
        current = await self.require_event(group_id, event_id)
        root_id = current.parent_event_id or current.id
        root = await self.require_event(group_id, root_id)
        rule = root.recurrence_rule or current.recurrence_rule
        base_start = current.start_at if current_start is None else current_start
        # Durable recurrence jobs may be delivered late after downtime. Skip any
        # already-missed occurrences instead of trying to create an event whose
        # start time is in the past and permanently failing the series.
        next_start = next_weekly_occurrence(
            rule,
            max(base_start + 1, timestamp),
            root.timezone,
        )
        deadline_offset = (
            root.start_at - root.registration_deadline if root.registration_deadline is not None else 0
        )
        end_offset = root.end_at - root.start_at if root.end_at is not None else None
        teams = await self._repository.list_event_teams(group_id, root.id)
        reminder_rules = await self._repository.list_event_reminder_rules(group_id, root.id)
        event, created = await self.create_draft(
            group_id,
            root.creator_user_id,
            title=root.title,
            start_at=next_start,
            description=root.description,
            timezone=root.timezone,
            registration_deadline=(next_start - deadline_offset if deadline_offset else None),
            end_at=(next_start + end_offset if end_offset is not None else None),
            capacity=root.capacity,
            allow_waitlist=root.allow_waitlist,
            allow_member_signup=root.allow_member_signup,
            recurrence_rule=rule,
            teams=[(team.display_name, team.capacity) for team in teams],
            parent_event_id=root_id,
            now=timestamp,
        )
        if created:
            await self._repository.replace_event_reminder_rules(
                group_id,
                event.id,
                [
                    {
                        "key": item.reminder_key,
                        "minutes_before": item.minutes_before,
                        "mention_mode": item.mention_mode,
                        "enabled": item.enabled,
                    }
                    for item in reminder_rules
                ],
            )
            event = await self.open_registration(group_id, root.creator_user_id, event.id, now=timestamp)
        return event, created

    async def create_next_recurrence(
        self, group_id: int, event_id: int, *, now: float | None = None
    ) -> tuple[CommunityEvent, bool]:
        return await self.create_next_occurrence(group_id, event_id, now=now)

    async def report_facts(
        self, group_id: int, period_start: float, period_end: float
    ) -> dict[str, list[dict[str, Any]]]:
        return await self._repository.report_event_facts(group_id, period_start, period_end)

    async def export_user_data(self, group_id: int, user_id: int) -> list[dict[str, Any]]:
        return await self._repository.export_user_event_data(group_id, user_id)
