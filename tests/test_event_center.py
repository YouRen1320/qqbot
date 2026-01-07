"""Persistent activity-center lifecycle, scheduling, teams, and attendance tests."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from qqbot_app.community import events as events_module
from qqbot_app.community.audit import AuditService
from qqbot_app.community.events import EventError, EventService
from qqbot_app.community.migrations import run_migrations
from qqbot_app.community.repository import CommunityRepository
from qqbot_app.config import get_settings
from qqbot_app.plugin import db


@asynccontextmanager
async def community_database(tmp_path):
    original_db = db._db
    original_path = db.DB_PATH
    original_persist = db._PERSIST_HISTORY
    if original_db is not None:
        await db.close()
    db.DB_PATH = str(tmp_path / "community-events.db")
    db._PERSIST_HISTORY = False
    try:
        await db.init()
        await run_migrations()
        yield
    finally:
        await db.close()
        db._db = original_db
        db.DB_PATH = original_path
        db._PERSIST_HISTORY = original_persist


def event_settings(*, max_participants: int = 200):
    base = get_settings().community
    features = replace(
        base.features,
        enabled=True,
        privacy_center=True,
        event_center=True,
    )
    return replace(
        base,
        features=features,
        event_max_participants=max_participants,
        event_reminder_defaults=(1440, 120, 30, 5),
        event_attendance_grace_minutes=30,
    )


def services() -> tuple[CommunityRepository, EventService]:
    repository = CommunityRepository()
    return repository, EventService(repository, AuditService(repository))


@pytest.mark.asyncio
async def test_event_lifecycle_registration_waitlist_promotion_and_group_isolation(tmp_path, monkeypatch):
    monkeypatch.setattr(events_module, "get_community_settings", lambda: event_settings())
    async with community_database(tmp_path):
        repository, service = services()
        now = 1_700_000_000.0
        event, created = await service.create_draft(
            10001,
            40004,
            title="周六要塞",
            description="测试活动",
            start_at=now + 7200,
            registration_deadline=now + 3600,
            end_at=now + 10800,
            capacity=2,
            teams=[("火", 1), ("水", 1)],
            now=now,
        )
        assert created is True
        assert event.status == "draft"
        assert [team.display_name for team in await repository.list_event_teams(10001, event.id)] == [
            "火",
            "水",
        ]
        assert [
            item.minutes_before for item in await repository.list_event_reminder_rules(10001, event.id)
        ] == [1440, 120, 30, 5]
        assert await repository.get_event(99999, event.id) is None

        opened = await service.open_registration(10001, 40004, event.id, now=now + 10)
        assert opened.status == "open"
        jobs = await repository.claim_due("future-worker", now=now + 10, lease_seconds=30, limit=20)
        # The 24-hour reminder is already in the past; the remaining reminders/jobs are durable.
        assert jobs == []
        status_counts = await repository.status_counts(10001)
        assert status_counts["pending"] >= 5

        first = await service.register(
            10001,
            event.id,
            20001,
            "甲",
            preference="火",
            now=now + 20,
        )
        duplicate = await service.register(
            10001,
            event.id,
            20001,
            "甲",
            preference="火",
            now=now + 21,
        )
        second = await service.register(
            10001,
            event.id,
            20002,
            "乙",
            preference="火",
            now=now + 22,
        )
        third = await service.register(
            10001,
            event.id,
            20003,
            "丙",
            preference="水",
            now=now + 23,
        )
        assert first.participant.signup_status == "registered"
        assert first.participant.team_key == "fire"
        assert duplicate.changed is False
        assert second.participant.signup_status == "waitlisted"
        assert third.participant.signup_status == "registered"
        assert third.participant.team_key == "water"

        withdrawn = await service.withdraw(
            10001,
            event.id,
            20001,
            actor_user_id=20001,
            now=now + 30,
        )
        assert withdrawn.changed is True
        assert withdrawn.promoted is not None
        assert withdrawn.promoted.user_id == 20002
        assert withdrawn.promoted.signup_status == "registered"
        assert withdrawn.promoted.team_key == "fire"

        summary = await service.summary(10001, event.id)
        assert summary.registered_count == 2
        assert summary.waitlisted_count == 0

        cancelled = await service.cancel(10001, 40004, event.id, now=now + 40)
        assert cancelled.status == "cancelled"
        pending = await repository.status_counts(10001)
        assert pending.get("pending", 0) == 0
        assert pending.get("cancelled", 0) >= 5


@pytest.mark.asyncio
async def test_event_global_participant_limit_is_enforced_without_explicit_capacity(tmp_path, monkeypatch):
    monkeypatch.setattr(
        events_module,
        "get_community_settings",
        lambda: event_settings(max_participants=2),
    )
    async with community_database(tmp_path):
        _, service = services()
        now = 1_700_100_000.0
        event, _ = await service.create_draft(
            10001,
            40004,
            title="无限容量表面测试",
            start_at=now + 3600,
            registration_deadline=now + 1800,
            capacity=None,
            now=now,
        )
        await service.open_registration(10001, 40004, event.id, now=now + 1)
        for user_id in (20001, 20002):
            result = await service.register(
                10001, event.id, user_id, str(user_id), now=now + user_id % 10 + 2
            )
            assert result.participant.signup_status == "registered"
        third = await service.register(10001, event.id, 20003, "20003", now=now + 20)
        assert third.participant.signup_status == "waitlisted"


@pytest.mark.asyncio
async def test_registered_member_preference_update_does_not_lose_a_full_event_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(events_module, "get_community_settings", lambda: event_settings())
    async with community_database(tmp_path):
        _, service = services()
        now = 1_700_150_000.0
        event, _ = await service.create_draft(
            10001,
            40004,
            title="满员改偏好",
            start_at=now + 3600,
            registration_deadline=now + 1800,
            capacity=2,
            teams=[("火", 1), ("水", 1)],
            now=now,
        )
        await service.open_registration(10001, 40004, event.id, now=now + 1)
        await service.register(10001, event.id, 20001, "甲", preference="火", now=now + 2)
        await service.register(10001, event.id, 20002, "乙", preference="水", now=now + 3)

        random_preference = await service.register(
            10001,
            event.id,
            20001,
            "甲",
            preference="随机",
            now=now + 4,
        )
        assert random_preference.participant.signup_status == "registered"
        assert random_preference.participant.team_key == ""

        full_team_preference = await service.register(
            10001,
            event.id,
            20001,
            "甲",
            preference="水",
            now=now + 5,
        )
        assert full_team_preference.participant.signup_status == "registered"
        assert full_team_preference.participant.preference == "water"
        assert full_team_preference.participant.team_key == ""


@pytest.mark.asyncio
async def test_auto_balance_is_stable_preserves_manual_assignments_and_requires_confirmation(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(events_module, "get_community_settings", lambda: event_settings())
    async with community_database(tmp_path):
        repository, service = services()
        now = 1_700_200_000.0
        event, _ = await service.create_draft(
            10001,
            40004,
            title="平衡分组",
            start_at=now + 7200,
            registration_deadline=now + 3600,
            capacity=4,
            teams=[("火", 2), ("水", 2)],
            now=now,
        )
        await service.open_registration(10001, 40004, event.id, now=now + 1)
        for index, user_id in enumerate((20001, 20002, 20003, 20004), start=1):
            await service.register(
                10001,
                event.id,
                user_id,
                f"成员{index}",
                preference="",
                now=now + 10 + index,
            )
        manual = await service.assign_team(10001, 40004, event.id, 20001, "火", now=now + 30)
        assert manual.team_assignment_source == "manual"

        first = await service.auto_balance(10001, 40004, event.id, now=now + 40)
        second = await service.auto_balance(10001, 40004, event.id, now=now + 41)
        first_map = {item.user_id: item.team_key for item in first}
        second_map = {item.user_id: item.team_key for item in second}
        assert first_map == second_map
        assert 20001 not in first_map
        assert set(first_map) == {20002, 20003, 20004}

        before = await repository.get_event(10001, event.id)
        assert before is not None and before.team_config["teams_confirmed"] is False
        confirmed = await service.confirm_teams(10001, 40004, event.id, now=now + 50)
        assert confirmed.team_config["teams_confirmed"] is True
        participants = await repository.list_event_participants(10001, event.id, statuses=("registered",))
        by_user = {item.user_id: item for item in participants}
        assert by_user[20001].team_assignment_source == "manual"
        assert by_user[20001].team_key == "fire"
        assert all(by_user[user_id].team_assignment_source == "auto" for user_id in first_map)
        counts: dict[str, int] = {"fire": 0, "water": 0}
        for participant in participants:
            counts[participant.team_key] += 1
        assert counts == {"fire": 2, "water": 2}
        assert await repository.list_event_team_draft(10001, event.id) == []

        with pytest.raises(EventError, match="报名开始后"):
            await service.set_teams(10001, 40004, event.id, [("雷", 4)], now=now + 60)


@pytest.mark.asyncio
async def test_team_draft_confirmation_revalidates_manual_capacity_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(events_module, "get_community_settings", lambda: event_settings())
    async with community_database(tmp_path):
        repository, service = services()
        now = 1_700_250_000.0
        event, _ = await service.create_draft(
            10001,
            40004,
            title="草稿容量复核",
            start_at=now + 7200,
            registration_deadline=now + 3600,
            capacity=3,
            teams=[("火", 1), ("水", 2)],
            now=now,
        )
        await service.open_registration(10001, 40004, event.id, now=now + 1)
        for index, user_id in enumerate((20001, 20002, 20003), start=1):
            await service.register(
                10001,
                event.id,
                user_id,
                f"成员{index}",
                now=now + 10 + index,
            )
        await service.assign_team(10001, 40004, event.id, 20001, "水", now=now + 20)
        draft = await service.auto_balance(10001, 40004, event.id, now=now + 30)
        draft_by_user = {item.user_id: item.team_key for item in draft}
        fire_draft_user = next(user_id for user_id, team in draft_by_user.items() if team == "fire")
        assert fire_draft_user != 20001

        # The draft still plans to place another member in fire. Moving the
        # manual member there must make the old draft invalid at confirmation.
        await service.assign_team(10001, 40004, event.id, 20001, "火", now=now + 40)
        with pytest.raises(EventError, match="草稿已失效"):
            await service.confirm_teams(10001, 40004, event.id, now=now + 50)

        current = await repository.get_event_participant(10001, event.id, 20001)
        assert current is not None
        assert current.team_key == "fire"
        assert current.team_assignment_source == "manual"


@pytest.mark.asyncio
async def test_checkin_attendance_result_mvp_and_completion_preserve_facts(tmp_path, monkeypatch):
    monkeypatch.setattr(events_module, "get_community_settings", lambda: event_settings())
    async with community_database(tmp_path):
        repository, service = services()
        now = 1_700_300_000.0
        start_at = now + 3600
        event, _ = await service.create_draft(
            10001,
            40004,
            title="签到活动",
            start_at=start_at,
            registration_deadline=now + 1800,
            end_at=start_at + 7200,
            capacity=3,
            now=now,
        )
        await service.open_registration(10001, 40004, event.id, now=now + 1)
        for user_id, nick in ((20001, "甲"), (20002, "乙"), (20003, "丙")):
            await service.register(10001, event.id, user_id, nick, now=now + user_id % 10 + 2)

        early = await service.check_in(
            10001,
            event.id,
            20001,
            actor_user_id=20001,
            now=start_at - 1200,
        )
        late = await service.check_in(
            10001,
            event.id,
            20002,
            actor_user_id=20002,
            now=start_at + 1801,
        )
        assert early.attendance_status == "present"
        assert late.attendance_status == "late"
        assert (await repository.get_event(10001, event.id)).status == "running"

        absent_count = await service.close_attendance(10001, event.id, now=start_at + 1900)
        assert absent_count == 1
        absent = await repository.get_event_participant(10001, event.id, 20003)
        assert absent is not None and absent.attendance_status == "absent"

        await service.set_result(10001, 40004, event.id, "火要塞拿下", now=start_at + 2000)
        await service.set_mvp(10001, 40004, event.id, 20002, now=start_at + 2001)
        completed = await service.complete(10001, 40004, event.id, now=start_at + 2100)
        assert completed.status == "completed"
        assert completed.result_text == "火要塞拿下"
        assert completed.mvp_user_id == 20002

        facts = await service.report_facts(10001, start_at - 1, start_at + 1)
        assert facts["period"][0]["registered_count"] == 3
        assert facts["period"][0]["attendance_count"] == 2
        assert facts["period"][0]["result"] == "火要塞拿下"

        with pytest.raises(EventError, match="不能签到"):
            await service.check_in(
                10001,
                event.id,
                20003,
                actor_user_id=20003,
                now=start_at + 2200,
            )


@pytest.mark.asyncio
async def test_weekly_recurrence_is_idempotent_and_copies_teams_and_reminders(tmp_path, monkeypatch):
    monkeypatch.setattr(events_module, "get_community_settings", lambda: event_settings())
    async with community_database(tmp_path):
        repository, service = services()
        now = 1_700_400_000.0
        root, _ = await service.create_draft(
            10001,
            40004,
            title="每周要塞",
            start_at=now + 7 * 86400,
            registration_deadline=now + 7 * 86400 - 1800,
            end_at=now + 7 * 86400 + 3600,
            capacity=6,
            teams=[("火", 3), ("水", 3)],
            recurrence_rule="weekly:SA:20:00",
            now=now,
        )
        await service.open_registration(10001, 40004, root.id, now=now + 1)
        child, created = await service.create_next_occurrence(
            10001, root.id, current_start=root.start_at, now=now + 2
        )
        duplicate, created_again = await service.create_next_occurrence(
            10001, root.id, current_start=root.start_at, now=now + 3
        )
        assert created is True
        assert created_again is False
        assert duplicate.id == child.id
        assert child.parent_event_id == root.id
        assert child.status == "open"
        assert [team.display_name for team in await repository.list_event_teams(10001, child.id)] == [
            "火",
            "水",
        ]
        assert [
            item.minutes_before for item in await repository.list_event_reminder_rules(10001, child.id)
        ] == [1440, 120, 30, 5]


@pytest.mark.asyncio
async def test_runtime_reminder_mentions_only_opted_in_registered_members(tmp_path, monkeypatch):
    from dataclasses import replace

    from qqbot_app.community import config as community_config
    from qqbot_app.community import runtime
    from qqbot_app.community.models import CommunityJob
    from qqbot_app.config import get_settings

    settings = get_settings().community
    enabled_features = replace(
        settings.features,
        enabled=True,
        privacy_center=True,
        event_center=True,
    )
    enabled_settings = replace(settings, features=enabled_features)
    monkeypatch.setattr(community_config, "get_community_settings", lambda: enabled_settings)

    class Bot:
        def __init__(self):
            self.sent = []

        async def send_group_msg(self, **kwargs):
            self.sent.append(kwargs)
            return {"message_id": 1}

    async with community_database(tmp_path):
        await run_migrations()
        service = runtime.get_event_service()
        privacy = runtime.get_privacy_service()
        event, _ = await service.create_draft(
            10001,
            20001,
            title="提醒活动",
            start_at=10_000.0,
            registration_deadline=9_000.0,
            capacity=5,
            now=1_000.0,
        )
        await service.open_registration(10001, 20001, event.id, now=1_001.0)
        await service.register(10001, event.id, 24001, "甲", now=1_002.0)
        await service.register(10001, event.id, 24002, "乙", now=1_003.0)
        await privacy.update(10001, 24002, {"allow_proactive_interaction": False}, now=1_004.0)
        job = CommunityJob(
            id=1,
            group_id=10001,
            job_type="event.reminder",
            dedupe_key=f"event:{event.id}:reminder:30:10000",
            payload={
                "event_id": event.id,
                "scheduled_start": event.start_at,
                "minutes_before": 30,
                "mention_mode": "participants",
            },
            run_at=8_200.0,
            status="running",
            attempt_count=1,
            max_attempts=5,
            lease_owner="test",
            lease_until=9_000.0,
            last_error="",
            created_at=1_000.0,
            updated_at=1_000.0,
            completed_at=None,
        )
        bot = Bot()
        result = await runtime._event_reminder(job, bot)
        assert result.success is True
        assert len(bot.sent) == 1
        message = bot.sent[0]["message"]
        mentioned = [int(segment.data["qq"]) for segment in message if segment.type == "at"]
        assert mentioned == [24001]
        assert "all" not in str(message).casefold()

        stale = CommunityJob(
            **{
                **job.__dict__,
                "id": 2,
                "payload": {**job.payload, "scheduled_start": 99_999.0},
            }
        )
        result = await runtime._event_reminder(stale, bot)
        assert result.success is False
        assert result.retryable is False
        assert result.error_type == "stale_schedule"
        assert len(bot.sent) == 1


@pytest.mark.asyncio
async def test_runtime_registration_close_and_attendance_close_are_idempotent(tmp_path, monkeypatch):
    from qqbot_app.community import config as community_config
    from qqbot_app.community import runtime
    from qqbot_app.community.models import CommunityJob

    settings = event_settings()
    monkeypatch.setattr(events_module, "get_community_settings", lambda: settings)
    monkeypatch.setattr(community_config, "get_community_settings", lambda: settings)

    async with community_database(tmp_path):
        service = runtime.get_event_service()
        repository = runtime.get_repository()
        now = 1_700_500_000.0
        event, _ = await service.create_draft(
            10001,
            40004,
            title="运行时关闭测试",
            start_at=now + 3600,
            registration_deadline=now + 1200,
            capacity=3,
            now=now,
        )
        event = await service.open_registration(10001, 40004, event.id, now=now + 1)
        await service.register(10001, event.id, 20001, "甲", now=now + 2)
        await service.register(10001, event.id, 20002, "乙", now=now + 3)

        close_job = CommunityJob(
            id=10,
            group_id=10001,
            job_type="event.registration.close",
            dedupe_key=f"event:{event.id}:registration-close:{int(event.registration_deadline)}",
            payload={
                "event_id": event.id,
                "scheduled_deadline": event.registration_deadline,
            },
            run_at=event.registration_deadline or 0,
            status="running",
            attempt_count=1,
            max_attempts=5,
            lease_owner="test",
            lease_until=now + 1800,
            last_error="",
            created_at=now,
            updated_at=now,
            completed_at=None,
        )
        result = await runtime._event_registration_close(close_job, object())
        assert result.success is True
        assert (await repository.get_event(10001, event.id)).status == "closed"
        assert (await runtime._event_registration_close(close_job, object())).success is True

        await service.start(10001, event.id, actor_user_id=0, now=event.start_at)
        await service.check_in(
            10001,
            event.id,
            20001,
            actor_user_id=20001,
            now=event.start_at + 60,
        )
        attendance_job = CommunityJob(
            **{
                **close_job.__dict__,
                "id": 11,
                "job_type": "event.attendance.close",
                "dedupe_key": f"event:{event.id}:attendance:{int(event.start_at)}",
                "payload": {"event_id": event.id, "scheduled_start": event.start_at},
                "run_at": event.start_at + 1800,
            }
        )
        result = await runtime._event_attendance_close(attendance_job, object())
        assert result.success is True
        absent = await repository.get_event_participant(10001, event.id, 20002)
        assert absent is not None and absent.attendance_status == "absent"
        assert (await runtime._event_attendance_close(attendance_job, object())).success is True


@pytest.mark.asyncio
async def test_runtime_event_start_does_not_retry_ambiguous_send(tmp_path, monkeypatch):
    from qqbot_app.community import config as community_config
    from qqbot_app.community import runtime
    from qqbot_app.community.models import CommunityJob

    settings = event_settings()
    monkeypatch.setattr(events_module, "get_community_settings", lambda: settings)
    monkeypatch.setattr(community_config, "get_community_settings", lambda: settings)

    class Bot:
        def __init__(self, fail: bool):
            self.fail = fail
            self.sent = []

        async def send_group_msg(self, **kwargs):
            if self.fail:
                raise RuntimeError("temporary send failure")
            self.sent.append(kwargs)
            return {"message_id": 1}

    async with community_database(tmp_path):
        service = runtime.get_event_service()
        repository = runtime.get_repository()
        now = 1_700_600_000.0
        event, _ = await service.create_draft(
            10001,
            40004,
            title="开始通知测试",
            start_at=now + 600,
            registration_deadline=now + 300,
            now=now,
        )
        event = await service.open_registration(10001, 40004, event.id, now=now + 1)
        job = CommunityJob(
            id=20,
            group_id=10001,
            job_type="event.start",
            dedupe_key=f"event:{event.id}:start:{int(event.start_at)}",
            payload={"event_id": event.id, "scheduled_start": event.start_at},
            run_at=event.start_at,
            status="running",
            attempt_count=1,
            max_attempts=5,
            lease_owner="test",
            lease_until=event.start_at + 300,
            last_error="",
            created_at=now,
            updated_at=now,
            completed_at=None,
        )

        failed = await runtime._event_start(job, Bot(fail=True))
        assert failed.success is False and failed.retryable is False
        assert failed.error_type == "DeliveryUncertain"
        assert (await repository.get_event(10001, event.id)).status == "running"

        working = Bot(fail=False)
        retried = await runtime._event_start(job, working)
        assert retried.success is False and retried.retryable is False
        assert retried.error_type == "DeliveryUncertain"
        assert working.sent == []
        assert (await repository.get_event(10001, event.id)).status == "running"


@pytest.mark.asyncio
async def test_runtime_recurrence_handler_is_idempotent(tmp_path, monkeypatch):
    from qqbot_app.community import config as community_config
    from qqbot_app.community import runtime
    from qqbot_app.community.models import CommunityJob

    settings = event_settings()
    monkeypatch.setattr(events_module, "get_community_settings", lambda: settings)
    monkeypatch.setattr(community_config, "get_community_settings", lambda: settings)

    async with community_database(tmp_path):
        service = runtime.get_event_service()
        repository = runtime.get_repository()
        now = 1_700_700_000.0
        event, _ = await service.create_draft(
            10001,
            40004,
            title="周期运行时测试",
            start_at=now + 7 * 86400,
            registration_deadline=now + 7 * 86400 - 1800,
            recurrence_rule="weekly:SA:20:00",
            now=now,
        )
        event = await service.open_registration(10001, 40004, event.id, now=now + 1)
        job = CommunityJob(
            id=30,
            group_id=10001,
            job_type="event.recurrence.create",
            dedupe_key=f"event:{event.id}:recurrence:{int(event.start_at)}",
            payload={"event_id": event.id, "scheduled_start": event.start_at},
            run_at=now + 1,
            status="running",
            attempt_count=1,
            max_attempts=5,
            lease_owner="test",
            lease_until=now + 300,
            last_error="",
            created_at=now,
            updated_at=now,
            completed_at=None,
        )
        assert (await runtime._event_recurrence_create(job, object())).success is True
        assert (await runtime._event_recurrence_create(job, object())).success is True
        children = await repository.list_events(10001, statuses=("open",), limit=20)
        assert len([item for item in children if item.parent_event_id == event.id]) == 1


@pytest.mark.asyncio
async def test_event_job_handlers_reject_malformed_payloads_without_retry(monkeypatch):
    from types import SimpleNamespace

    from qqbot_app.community import config as community_config
    from qqbot_app.community import runtime

    monkeypatch.setattr(community_config, "get_community_settings", lambda: event_settings())
    job = SimpleNamespace(group_id=10001, payload={"event_id": "not-a-number"})

    for handler in (
        runtime._event_reminder,
        runtime._event_registration_close,
        runtime._event_start,
        runtime._event_attendance_close,
        runtime._event_recurrence_create,
    ):
        result = await handler(job, object())
        assert result.success is False
        assert result.retryable is False
        assert result.error_type == "invalid_payload"
