"""Parameterized repository methods for community state and durable jobs."""

from __future__ import annotations

import hashlib
import json
from time import time
from typing import Any

import aiosqlite

from ..plugin import db
from .models import (
    CommunityEvent,
    CommunityJob,
    EventParticipant,
    EventRegistrationResult,
    EventReminderRule,
    EventTeam,
    EventTeamDraft,
    GroupReport,
    Highlight,
    HighlightSource,
    PrivacyPreferences,
    ReportMessage,
)

_PRIVACY_COLUMNS = (
    "include_in_reports",
    "allow_public_quotes",
    "allow_highlights",
    "allow_public_stats",
    "allow_proactive_interaction",
    "allow_profile_card",
)
_RETRY_DELAYS = (30.0, 120.0, 600.0, 1800.0)


def retry_delay(attempt_count: int) -> float:
    """Return the bounded delay after a failed claimed attempt."""
    index = max(0, min(attempt_count - 1, len(_RETRY_DELAYS) - 1))
    return _RETRY_DELAYS[index]


def _privacy_from_row(group_id: int, user_id: int, row) -> PrivacyPreferences:
    if row is None:
        return PrivacyPreferences(group_id=group_id, user_id=user_id)
    return PrivacyPreferences(
        group_id=int(row[0]),
        user_id=int(row[1]),
        include_in_reports=bool(row[2]),
        allow_public_quotes=bool(row[3]),
        allow_highlights=bool(row[4]),
        allow_public_stats=bool(row[5]),
        allow_proactive_interaction=bool(row[6]),
        allow_profile_card=bool(row[7]),
        updated_at=float(row[8]),
    )


def _job_from_row(row) -> CommunityJob:
    payload = json.loads(row[4] or "{}")
    if not isinstance(payload, dict):
        payload = {}
    return CommunityJob(
        id=int(row[0]),
        group_id=int(row[1]),
        job_type=str(row[2]),
        dedupe_key=str(row[3]),
        payload=payload,
        run_at=float(row[5]),
        status=str(row[6]),
        attempt_count=int(row[7]),
        max_attempts=int(row[8]),
        lease_owner=str(row[9]),
        lease_until=float(row[10]) if row[10] is not None else None,
        last_error=str(row[11]),
        created_at=float(row[12]),
        updated_at=float(row[13]),
        completed_at=float(row[14]) if row[14] is not None else None,
    )


_JOB_SELECT = """
SELECT id, group_id, job_type, dedupe_key, payload_json, run_at, status,
       attempt_count, max_attempts, lease_owner, lease_until, last_error,
       created_at, updated_at, completed_at
FROM community_jobs
"""

_HIGHLIGHT_SELECT = """
SELECT h.id, h.group_id, h.source_message_id, h.source_user_id,
       h.source_nick_snapshot, h.source_text_snapshot, h.source_time,
       h.media_kind, h.media_ref, h.media_summary, h.category, h.title,
       h.nominator_user_id, h.status, h.vote_count, h.synced_essence,
       h.created_at, h.published_at, h.deleted_at, h.delete_reason
FROM group_highlights h
"""


def _highlight_from_row(row) -> Highlight:
    return Highlight(
        id=int(row[0]),
        group_id=int(row[1]),
        source_message_id=int(row[2]),
        source_user_id=int(row[3]),
        source_nick_snapshot=str(row[4]),
        source_text_snapshot=str(row[5]),
        source_time=float(row[6]),
        media_kind=str(row[7]),
        media_ref=str(row[8]),
        media_summary=str(row[9]),
        category=str(row[10]),
        title=str(row[11]),
        nominator_user_id=int(row[12]),
        status=str(row[13]),
        vote_count=int(row[14]),
        synced_essence=bool(row[15]),
        created_at=float(row[16]),
        published_at=float(row[17]) if row[17] is not None else None,
        deleted_at=float(row[18]) if row[18] is not None else None,
        delete_reason=str(row[19]),
    )


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _report_from_row(row) -> GroupReport:
    facts = json.loads(row[6] or "{}")
    if not isinstance(facts, dict):
        facts = {}
    return GroupReport(
        id=int(row[0]),
        group_id=int(row[1]),
        report_type=str(row[2]),
        period_start=float(row[3]),
        period_end=float(row[4]),
        status=str(row[5]),
        facts=facts,
        content_text=str(row[7]),
        image_path=str(row[8]),
        ai_model=str(row[9]),
        ai_calls=int(row[10]),
        created_at=float(row[11]),
        previewed_at=float(row[12]) if row[12] is not None else None,
        published_at=float(row[13]) if row[13] is not None else None,
        publish_message_id=int(row[14]),
    )


_REPORT_SELECT = """
SELECT id, group_id, report_type, period_start, period_end, status,
       facts_json, content_text, image_path, ai_model, ai_calls, created_at,
       previewed_at, published_at, publish_message_id
FROM group_reports
"""

_EVENT_SELECT = """
SELECT id, group_id, creator_user_id, event_type, title, description, timezone,
       start_at, registration_deadline, end_at, capacity, status,
       allow_waitlist, allow_member_signup, team_mode, team_config_json,
       recurrence_rule, parent_event_id, card_message_id, result_text,
       mvp_user_id, created_at, updated_at, opened_at, cancelled_at, completed_at
FROM community_events
"""

_EVENT_TEAM_SELECT = """
SELECT event_id, team_key, display_name, capacity, sort_order, metadata_json
FROM event_teams
"""

_EVENT_PARTICIPANT_SELECT = """
SELECT event_id, user_id, nick_snapshot, signup_status, preference, team_key,
       team_assignment_source, role_preference, note, registered_by_user_id,
       registered_at, updated_at, checked_in_at, attendance_status
FROM event_participants
"""

_EVENT_TEAM_DRAFT_SELECT = """
SELECT event_id, user_id, team_key, created_at
FROM event_team_drafts
"""


def _event_from_row(row) -> CommunityEvent:
    team_config = json.loads(row[15] or "{}")
    if not isinstance(team_config, dict):
        team_config = {}
    return CommunityEvent(
        id=int(row[0]),
        group_id=int(row[1]),
        creator_user_id=int(row[2]),
        event_type=str(row[3]),
        title=str(row[4]),
        description=str(row[5]),
        timezone=str(row[6]),
        start_at=float(row[7]),
        registration_deadline=float(row[8]) if row[8] is not None else None,
        end_at=float(row[9]) if row[9] is not None else None,
        capacity=int(row[10]) if row[10] is not None else None,
        status=str(row[11]),
        allow_waitlist=bool(row[12]),
        allow_member_signup=bool(row[13]),
        team_mode=str(row[14]),
        team_config=team_config,
        recurrence_rule=str(row[16]),
        parent_event_id=int(row[17]) if row[17] is not None else None,
        card_message_id=int(row[18]),
        result_text=str(row[19]),
        mvp_user_id=int(row[20]),
        created_at=float(row[21]),
        updated_at=float(row[22]),
        opened_at=float(row[23]) if row[23] is not None else None,
        cancelled_at=float(row[24]) if row[24] is not None else None,
        completed_at=float(row[25]) if row[25] is not None else None,
    )


def _event_team_from_row(row) -> EventTeam:
    metadata = json.loads(row[5] or "{}")
    if not isinstance(metadata, dict):
        metadata = {}
    return EventTeam(
        event_id=int(row[0]),
        team_key=str(row[1]),
        display_name=str(row[2]),
        capacity=int(row[3]) if row[3] is not None else None,
        sort_order=int(row[4]),
        metadata=metadata,
    )


def _event_participant_from_row(row) -> EventParticipant:
    return EventParticipant(
        event_id=int(row[0]),
        user_id=int(row[1]),
        nick_snapshot=str(row[2]),
        signup_status=str(row[3]),
        preference=str(row[4]),
        team_key=str(row[5]),
        team_assignment_source=str(row[6]),
        role_preference=str(row[7]),
        note=str(row[8]),
        registered_by_user_id=int(row[9]),
        registered_at=float(row[10]),
        updated_at=float(row[11]),
        checked_in_at=float(row[12]) if row[12] is not None else None,
        attendance_status=str(row[13]),
    )


def _event_team_draft_from_row(row) -> EventTeamDraft:
    return EventTeamDraft(
        event_id=int(row[0]),
        user_id=int(row[1]),
        team_key=str(row[2]),
        created_at=float(row[3]),
    )


class CommunityRepository:
    """Repository boundary around the application's single SQLite connection."""

    async def get_privacy(self, group_id: int, user_id: int) -> PrivacyPreferences:
        row = await db.fetch_one(
            """
            SELECT group_id, user_id, include_in_reports, allow_public_quotes,
                   allow_highlights, allow_public_stats, allow_proactive_interaction,
                   allow_profile_card, updated_at
            FROM community_user_privacy
            WHERE group_id = ? AND user_id = ?
            """,
            (group_id, user_id),
        )
        return _privacy_from_row(group_id, user_id, row)

    async def set_privacy(
        self,
        group_id: int,
        user_id: int,
        changes: dict[str, bool],
        *,
        now: float | None = None,
    ) -> PrivacyPreferences:
        unknown = set(changes) - set(_PRIVACY_COLUMNS)
        if unknown:
            raise ValueError("unsupported privacy fields: " + ", ".join(sorted(unknown)))
        updated_at = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """
                SELECT group_id, user_id, include_in_reports, allow_public_quotes,
                       allow_highlights, allow_public_stats, allow_proactive_interaction,
                       allow_profile_card, updated_at
                FROM community_user_privacy
                WHERE group_id = ? AND user_id = ?
                """,
                (group_id, user_id),
            )
            row = await cursor.fetchone()
            await cursor.close()
            current = _privacy_from_row(group_id, user_id, row)
            values = {name: bool(getattr(current, name)) for name in _PRIVACY_COLUMNS}
            values.update(changes)
            await connection.execute(
                """
                INSERT INTO community_user_privacy(
                    group_id, user_id, include_in_reports, allow_public_quotes,
                    allow_highlights, allow_public_stats, allow_proactive_interaction,
                    allow_profile_card, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_id, user_id) DO UPDATE SET
                    include_in_reports = excluded.include_in_reports,
                    allow_public_quotes = excluded.allow_public_quotes,
                    allow_highlights = excluded.allow_highlights,
                    allow_public_stats = excluded.allow_public_stats,
                    allow_proactive_interaction = excluded.allow_proactive_interaction,
                    allow_profile_card = excluded.allow_profile_card,
                    updated_at = excluded.updated_at
                """,
                (
                    group_id,
                    user_id,
                    int(values["include_in_reports"]),
                    int(values["allow_public_quotes"]),
                    int(values["allow_highlights"]),
                    int(values["allow_public_stats"]),
                    int(values["allow_proactive_interaction"]),
                    int(values["allow_profile_card"]),
                    updated_at,
                ),
            )
        return await self.get_privacy(group_id, user_id)

    async def add_audit(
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
        encoded = json.dumps(details or {}, ensure_ascii=False, separators=(",", ":"))
        async with db.transaction() as connection:
            cursor = await connection.execute(
                """
                INSERT INTO community_audit_log(
                    group_id, actor_user_id, action, object_type, object_id,
                    success, details_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    group_id,
                    actor_user_id,
                    action[:80],
                    object_type[:40],
                    object_id[:80],
                    int(success),
                    encoded[:2000],
                    time() if now is None else now,
                ),
            )
            return int(cursor.lastrowid or 0)

    async def recent_audit(self, group_id: int, limit: int = 20) -> list[dict[str, Any]]:
        rows = await db.fetch_all(
            """
            SELECT id, actor_user_id, action, object_type, object_id, success,
                   details_json, created_at
            FROM community_audit_log
            WHERE group_id = ?
            ORDER BY id DESC LIMIT ?
            """,
            (group_id, max(1, min(limit, 100))),
        )
        return [
            {
                "id": int(row[0]),
                "actor_user_id": int(row[1]),
                "action": str(row[2]),
                "object_type": str(row[3]),
                "object_id": str(row[4]),
                "success": bool(row[5]),
                "details": json.loads(row[6] or "{}"),
                "created_at": float(row[7]),
            }
            for row in rows
        ]

    async def schedule_job(
        self,
        group_id: int,
        job_type: str,
        dedupe_key: str,
        payload: dict[str, Any],
        run_at: float,
        *,
        max_attempts: int = 5,
        replace_existing: bool = False,
        now: float | None = None,
    ) -> CommunityJob:
        if not job_type or len(job_type) > 80:
            raise ValueError("job_type must contain 1-80 characters")
        if not dedupe_key or len(dedupe_key) > 200:
            raise ValueError("dedupe_key must contain 1-200 characters")
        if max_attempts < 1 or max_attempts > 20:
            raise ValueError("max_attempts must be between 1 and 20")
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > 32768:
            raise ValueError("job payload must not exceed 32 KiB")
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                """
                INSERT INTO community_jobs(
                    group_id, job_type, dedupe_key, payload_json, run_at,
                    max_attempts, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(dedupe_key) DO NOTHING
                """,
                (
                    group_id,
                    job_type,
                    dedupe_key,
                    encoded,
                    run_at,
                    max_attempts,
                    timestamp,
                    timestamp,
                ),
            )
            if replace_existing:
                await connection.execute(
                    """
                    UPDATE community_jobs
                    SET payload_json = ?, run_at = ?, status = 'pending',
                        attempt_count = 0, max_attempts = ?, lease_owner = '',
                        lease_until = NULL, last_error = '', completed_at = NULL,
                        updated_at = ?
                    WHERE dedupe_key = ? AND group_id = ? AND job_type = ?
                      AND status IN ('pending', 'failed', 'cancelled')
                    """,
                    (
                        encoded,
                        run_at,
                        max_attempts,
                        timestamp,
                        dedupe_key,
                        group_id,
                        job_type,
                    ),
                )
            cursor = await connection.execute(_JOB_SELECT + " WHERE dedupe_key = ?", (dedupe_key,))
            row = await cursor.fetchone()
            await cursor.close()
        if row is None:
            raise RuntimeError("scheduled job could not be read back")
        job = _job_from_row(row)
        if job.group_id != group_id or job.job_type != job_type:
            raise ValueError("dedupe_key already belongs to a different job scope")
        return job

    async def claim_due(
        self,
        worker_id: str,
        *,
        now: float,
        lease_seconds: int,
        limit: int,
    ) -> list[CommunityJob]:
        if not worker_id or len(worker_id) > 100:
            raise ValueError("worker_id must contain 1-100 characters")
        claimed_ids: list[int] = []
        lease_until = now + lease_seconds
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                """
                UPDATE community_jobs
                SET status = CASE WHEN attempt_count >= max_attempts THEN 'failed' ELSE 'pending' END,
                    lease_owner = '', lease_until = NULL, updated_at = ?,
                    last_error = CASE WHEN attempt_count >= max_attempts
                                      THEN 'lease_expired_max_attempts' ELSE last_error END
                WHERE status = 'running' AND lease_until IS NOT NULL AND lease_until <= ?
                """,
                (now, now),
            )
            cursor = await connection.execute(
                """
                SELECT id FROM community_jobs
                WHERE status = 'pending' AND run_at <= ?
                ORDER BY run_at, id LIMIT ?
                """,
                (now, max(1, min(limit, 100))),
            )
            ids = [int(row[0]) for row in await cursor.fetchall()]
            await cursor.close()
            for job_id in ids:
                updated = await connection.execute(
                    """
                    UPDATE community_jobs
                    SET status = 'running', attempt_count = attempt_count + 1,
                        lease_owner = ?, lease_until = ?, updated_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (worker_id, lease_until, now, job_id),
                )
                if updated.rowcount != 1:
                    continue
                await connection.execute(
                    "INSERT INTO community_job_runs(job_id, started_at) VALUES (?, ?)",
                    (job_id, now),
                )
                claimed_ids.append(job_id)
            rows = []
            for job_id in claimed_ids:
                selected = await connection.execute(_JOB_SELECT + " WHERE id = ?", (job_id,))
                row = await selected.fetchone()
                await selected.close()
                if row is not None:
                    rows.append(row)
        return [_job_from_row(row) for row in rows]

    async def complete_job(self, job_id: int, worker_id: str, *, now: float) -> bool:
        async with db.transaction(immediate=True) as connection:
            updated = await connection.execute(
                """
                UPDATE community_jobs
                SET status = 'done', lease_owner = '', lease_until = NULL,
                    last_error = '', updated_at = ?, completed_at = ?
                WHERE id = ? AND status = 'running' AND lease_owner = ?
                """,
                (now, now, job_id, worker_id),
            )
            if updated.rowcount != 1:
                return False
            await connection.execute(
                """
                UPDATE community_job_runs
                SET finished_at = ?, success = 1, error_type = ''
                WHERE id = (SELECT id FROM community_job_runs
                            WHERE job_id = ? AND finished_at IS NULL ORDER BY id DESC LIMIT 1)
                """,
                (now, job_id),
            )
            return True

    async def fail_job(
        self,
        job_id: int,
        worker_id: str,
        *,
        now: float,
        retryable: bool,
        error_type: str,
    ) -> str:
        error_type = (error_type or "handler_error")[:120]
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """
                SELECT attempt_count, max_attempts FROM community_jobs
                WHERE id = ? AND status = 'running' AND lease_owner = ?
                """,
                (job_id, worker_id),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return "unchanged"
            attempts, maximum = int(row[0]), int(row[1])
            should_retry = retryable and attempts < maximum
            status = "pending" if should_retry else "failed"
            next_run = now + retry_delay(attempts) if should_retry else now
            await connection.execute(
                """
                UPDATE community_jobs
                SET status = ?, run_at = ?, lease_owner = '', lease_until = NULL,
                    last_error = ?, updated_at = ?
                WHERE id = ? AND status = 'running' AND lease_owner = ?
                """,
                (status, next_run, error_type, now, job_id, worker_id),
            )
            await connection.execute(
                """
                UPDATE community_job_runs
                SET finished_at = ?, success = 0, error_type = ?
                WHERE id = (SELECT id FROM community_job_runs
                            WHERE job_id = ? AND finished_at IS NULL ORDER BY id DESC LIMIT 1)
                """,
                (now, error_type, job_id),
            )
            return status

    async def cancel_job(self, group_id: int, job_id: int, *, now: float | None = None) -> bool:
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            updated = await connection.execute(
                """
                UPDATE community_jobs
                SET status = 'cancelled', lease_owner = '', lease_until = NULL, updated_at = ?
                WHERE group_id = ? AND id = ? AND status IN ('pending', 'failed')
                """,
                (timestamp, group_id, job_id),
            )
            return updated.rowcount == 1

    async def retry_failed_job(self, group_id: int, job_id: int, *, now: float | None = None) -> bool:
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            updated = await connection.execute(
                """
                UPDATE community_jobs
                SET status = 'pending', attempt_count = 0, run_at = ?,
                    lease_owner = '', lease_until = NULL, last_error = '', updated_at = ?
                WHERE group_id = ? AND id = ? AND status = 'failed'
                """,
                (timestamp, timestamp, group_id, job_id),
            )
            return updated.rowcount == 1

    async def list_failed_jobs(self, group_id: int, limit: int = 20) -> list[CommunityJob]:
        rows = await db.fetch_all(
            _JOB_SELECT + " WHERE group_id = ? AND status = 'failed' ORDER BY updated_at DESC LIMIT ?",
            (group_id, max(1, min(limit, 100))),
        )
        return [_job_from_row(row) for row in rows]

    async def status_counts(self, group_id: int) -> dict[str, int]:
        rows = await db.fetch_all(
            "SELECT status, COUNT(*) FROM community_jobs WHERE group_id = ? GROUP BY status",
            (group_id,),
        )
        counts = {str(row[0]): int(row[1]) for row in rows}
        privacy_row = await db.fetch_one(
            """
            SELECT COUNT(*) FROM community_user_privacy
            WHERE group_id = ? AND (
                include_in_reports = 0 OR allow_public_quotes = 0 OR allow_highlights = 0
                OR allow_public_stats = 0 OR allow_proactive_interaction = 0
            )
            """,
            (group_id,),
        )
        counts["privacy_opt_out"] = int(privacy_row[0]) if privacy_row else 0
        highlight_rows = await db.fetch_all(
            """
            SELECT status, COUNT(*) FROM group_highlights
            WHERE group_id = ? GROUP BY status
            """,
            (group_id,),
        )
        for row in highlight_rows:
            counts[f"highlight_{row[0]}"] = int(row[1])
        report_rows = await db.fetch_all(
            """
            SELECT status, COUNT(*) FROM group_reports
            WHERE group_id = ? GROUP BY status
            """,
            (group_id,),
        )
        for row in report_rows:
            counts[f"report_{row[0]}"] = int(row[1])
        event_rows = await db.fetch_all(
            """
            SELECT status, COUNT(*) FROM community_events
            WHERE group_id = ? GROUP BY status
            """,
            (group_id,),
        )
        for row in event_rows:
            counts[f"event_{row[0]}"] = int(row[1])
        return counts

    async def prune_audit(self, cutoff: float) -> int:
        async with db.transaction(immediate=True) as connection:
            deleted = await connection.execute(
                "DELETE FROM community_audit_log WHERE created_at < ?", (cutoff,)
            )
            return max(0, deleted.rowcount)

    async def create_highlight(
        self,
        group_id: int,
        source: HighlightSource,
        nominator_user_id: int,
        *,
        category: str,
        title: str,
        media_ref: str = "",
        now: float | None = None,
        max_per_day: int = 20,
        day_start: float | None = None,
        day_end: float | None = None,
    ) -> tuple[Highlight, bool]:
        """Create one bounded candidate, idempotent by group and source message."""
        timestamp = time() if now is None else now
        period_start = timestamp - (timestamp % 86400) if day_start is None else day_start
        period_end = period_start + 86400 if day_end is None else day_end
        async with db.transaction(immediate=True) as connection:
            duplicate_cursor = await connection.execute(
                _HIGHLIGHT_SELECT + " WHERE h.group_id = ? AND h.source_message_id = ?",
                (group_id, source.message_id),
            )
            duplicate = await duplicate_cursor.fetchone()
            await duplicate_cursor.close()
            if duplicate is not None:
                existing = _highlight_from_row(duplicate)
                if existing.status not in {"pending", "published"}:
                    raise ValueError("removed or rejected highlights cannot be re-added")
                return existing, False
            count_cursor = await connection.execute(
                """
                SELECT COUNT(*) FROM group_highlights
                WHERE group_id = ? AND created_at >= ? AND created_at < ?
                  AND status != 'removed'
                """,
                (group_id, period_start, period_end),
            )
            count_row = await count_cursor.fetchone()
            await count_cursor.close()
            if int(count_row[0] if count_row else 0) >= max_per_day:
                raise ValueError("highlight daily limit reached")
            inserted = await connection.execute(
                """
                INSERT INTO group_highlights(
                    group_id, source_message_id, source_user_id, source_nick_snapshot,
                    source_text_snapshot, source_time, media_kind, media_ref,
                    media_summary, category, title, nominator_user_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_id, source_message_id) WHERE source_message_id > 0
                DO NOTHING
                """,
                (
                    group_id,
                    source.message_id,
                    source.user_id,
                    source.nick[:80],
                    source.text[:2000],
                    source.sent_at,
                    source.media_kind[:20],
                    media_ref[:500],
                    source.media_summary[:300],
                    category[:30],
                    title[:120],
                    nominator_user_id,
                    timestamp,
                ),
            )
            cursor = await connection.execute(
                _HIGHLIGHT_SELECT + " WHERE h.group_id = ? AND h.source_message_id = ?",
                (group_id, source.message_id),
            )
            row = await cursor.fetchone()
            await cursor.close()
        if row is None:
            raise RuntimeError("highlight could not be read back")
        return _highlight_from_row(row), inserted.rowcount == 1

    async def get_highlight(self, group_id: int, highlight_id: int) -> Highlight | None:
        """Return a visible candidate/item only while its source user still allows it."""
        row = await db.fetch_one(
            _HIGHLIGHT_SELECT
            + """
            LEFT JOIN community_user_privacy p
              ON p.group_id = h.group_id AND p.user_id = h.source_user_id
            WHERE h.group_id = ? AND h.id = ?
              AND h.status IN ('pending', 'published')
              AND COALESCE(p.allow_highlights, 1) = 1
            """,
            (group_id, highlight_id),
        )
        return _highlight_from_row(row) if row is not None else None

    async def get_highlight_internal(self, group_id: int, highlight_id: int) -> Highlight | None:
        row = await db.fetch_one(
            _HIGHLIGHT_SELECT + " WHERE h.group_id = ? AND h.id = ?",
            (group_id, highlight_id),
        )
        return _highlight_from_row(row) if row is not None else None

    async def list_highlights(
        self,
        group_id: int,
        *,
        limit: int = 10,
        query: str = "",
        category: str = "",
        user_id: int | None = None,
        published_only: bool = True,
    ) -> list[Highlight]:
        conditions = ["h.group_id = ?", "COALESCE(p.allow_highlights, 1) = 1"]
        params: list[Any] = [group_id]
        conditions.append(
            "h.status = 'published'" if published_only else "h.status IN ('pending','published')"
        )
        if query:
            conditions.append("(h.source_text_snapshot LIKE ? ESCAPE '\\' OR h.title LIKE ? ESCAPE '\\')")
            pattern = f"%{_escape_like(query[:80])}%"
            params.extend((pattern, pattern))
        if category:
            conditions.append("h.category = ?")
            params.append(category)
        if user_id is not None:
            conditions.append("(h.source_user_id = ? OR h.nominator_user_id = ?)")
            params.extend((user_id, user_id))
        params.append(max(1, min(limit, 50)))
        rows = await db.fetch_all(
            _HIGHLIGHT_SELECT
            + """
            LEFT JOIN community_user_privacy p
              ON p.group_id = h.group_id AND p.user_id = h.source_user_id
            WHERE """
            + " AND ".join(conditions)
            + " ORDER BY COALESCE(h.published_at, h.created_at) DESC, h.id DESC LIMIT ?",
            tuple(params),
        )
        return [_highlight_from_row(row) for row in rows]

    async def random_highlight(self, group_id: int, *, exclude_ids: tuple[int, ...] = ()) -> Highlight | None:
        conditions = [
            "h.group_id = ?",
            "h.status = 'published'",
            "COALESCE(p.allow_highlights, 1) = 1",
        ]
        params: list[Any] = [group_id]
        bounded_excludes = tuple(dict.fromkeys(exclude_ids))[:20]
        if bounded_excludes:
            conditions.append("h.id NOT IN (" + ",".join("?" for _ in bounded_excludes) + ")")
            params.extend(bounded_excludes)
        row = await db.fetch_one(
            _HIGHLIGHT_SELECT
            + """
            LEFT JOIN community_user_privacy p
              ON p.group_id = h.group_id AND p.user_id = h.source_user_id
            WHERE """
            + " AND ".join(conditions)
            + " ORDER BY RANDOM() LIMIT 1",
            tuple(params),
        )
        return _highlight_from_row(row) if row is not None else None

    async def set_highlight_vote(
        self,
        group_id: int,
        highlight_id: int,
        voter_user_id: int,
        *,
        enabled: bool,
        min_votes: int,
        now: float | None = None,
    ) -> tuple[Highlight | None, bool]:
        timestamp = time() if now is None else now
        published_now = False
        async with db.transaction(immediate=True) as connection:
            existing = await connection.execute(
                "SELECT status FROM group_highlights WHERE group_id = ? AND id = ?",
                (group_id, highlight_id),
            )
            state = await existing.fetchone()
            await existing.close()
            if state is None or str(state[0]) not in {"pending", "published"}:
                return None, False
            if enabled:
                await connection.execute(
                    """
                    INSERT INTO highlight_votes(
                        highlight_id, voter_user_id, vote, created_at, updated_at
                    ) VALUES (?, ?, 1, ?, ?)
                    ON CONFLICT(highlight_id, voter_user_id) DO UPDATE SET updated_at = excluded.updated_at
                    """,
                    (highlight_id, voter_user_id, timestamp, timestamp),
                )
            else:
                await connection.execute(
                    "DELETE FROM highlight_votes WHERE highlight_id = ? AND voter_user_id = ?",
                    (highlight_id, voter_user_id),
                )
            count_cursor = await connection.execute(
                "SELECT COUNT(*) FROM highlight_votes WHERE highlight_id = ? AND vote = 1",
                (highlight_id,),
            )
            count_row = await count_cursor.fetchone()
            await count_cursor.close()
            vote_count = int(count_row[0] if count_row else 0)
            await connection.execute(
                "UPDATE group_highlights SET vote_count = ? WHERE group_id = ? AND id = ?",
                (vote_count, group_id, highlight_id),
            )
            if enabled and vote_count >= min_votes:
                published = await connection.execute(
                    """
                    UPDATE group_highlights SET status = 'published', published_at = ?
                    WHERE group_id = ? AND id = ? AND status = 'pending'
                    """,
                    (timestamp, group_id, highlight_id),
                )
                published_now = published.rowcount == 1
            selected = await connection.execute(
                _HIGHLIGHT_SELECT + " WHERE h.group_id = ? AND h.id = ?",
                (group_id, highlight_id),
            )
            row = await selected.fetchone()
            await selected.close()
        return (_highlight_from_row(row) if row is not None else None), published_now

    async def publish_highlight_direct(
        self, group_id: int, highlight_id: int, *, now: float | None = None
    ) -> tuple[Highlight | None, bool]:
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            updated = await connection.execute(
                """
                UPDATE group_highlights SET status = 'published', published_at = ?
                WHERE group_id = ? AND id = ? AND status = 'pending'
                """,
                (timestamp, group_id, highlight_id),
            )
            cursor = await connection.execute(
                _HIGHLIGHT_SELECT + " WHERE h.group_id = ? AND h.id = ?",
                (group_id, highlight_id),
            )
            row = await cursor.fetchone()
            await cursor.close()
        return (_highlight_from_row(row) if row is not None else None), updated.rowcount == 1

    async def remove_highlight(
        self,
        group_id: int,
        highlight_id: int,
        actor_user_id: int,
        *,
        is_admin: bool = False,
        reason: str = "",
        rejected: bool = False,
        now: float | None = None,
    ) -> tuple[bool, str, int]:
        """Remove public snapshots and return changed, old media path, source message id."""
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """
                SELECT source_user_id, media_ref, source_message_id, status
                FROM group_highlights WHERE group_id = ? AND id = ?
                """,
                (group_id, highlight_id),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None or str(row[3]) in {"removed", "rejected"}:
                return False, "", 0
            if not is_admin and int(row[0]) != actor_user_id:
                raise PermissionError("only the source author or an administrator may remove it")
            status = "rejected" if rejected else "removed"
            updated = await connection.execute(
                """
                UPDATE group_highlights
                SET status = ?, source_nick_snapshot = '', source_text_snapshot = '',
                    media_ref = '', media_summary = '', title = '', deleted_at = ?,
                    delete_reason = ?, vote_count = 0
                WHERE group_id = ? AND id = ? AND status IN ('pending', 'published')
                """,
                (status, timestamp, reason[:200], group_id, highlight_id),
            )
            if updated.rowcount == 1:
                await connection.execute(
                    "DELETE FROM highlight_votes WHERE highlight_id = ?", (highlight_id,)
                )
            return updated.rowcount == 1, str(row[1]), int(row[2])

    async def set_highlight_essence_synced(self, group_id: int, highlight_id: int, synced: bool) -> bool:
        async with db.transaction() as connection:
            updated = await connection.execute(
                "UPDATE group_highlights SET synced_essence = ? WHERE group_id = ? AND id = ?",
                (int(synced), group_id, highlight_id),
            )
            return updated.rowcount == 1

    async def set_highlight_media_ref(
        self, group_id: int, highlight_id: int, media_ref: str, media_summary: str
    ) -> bool:
        async with db.transaction() as connection:
            updated = await connection.execute(
                """
                UPDATE group_highlights SET media_ref = ?, media_summary = ?
                WHERE group_id = ? AND id = ? AND status IN ('pending', 'published')
                """,
                (media_ref[:500], media_summary[:300], group_id, highlight_id),
            )
            return updated.rowcount == 1

    async def remove_user_highlights(
        self,
        group_id: int,
        user_id: int,
        *,
        reason: str,
        now: float | None = None,
    ) -> list[tuple[str, int, int, bool]]:
        """Clear a source user's public snapshots and return media/message identifiers."""
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """
                SELECT media_ref, source_message_id, id, synced_essence FROM group_highlights
                WHERE group_id = ? AND source_user_id = ?
                  AND status IN ('pending', 'published')
                """,
                (group_id, user_id),
            )
            rows = await cursor.fetchall()
            await cursor.close()
            for row in rows:
                if not bool(row[3]) or int(row[1]) <= 0:
                    continue
                highlight_id = int(row[2])
                await connection.execute(
                    """
                    INSERT INTO community_jobs(
                        group_id, job_type, dedupe_key, payload_json, run_at,
                        max_attempts, created_at, updated_at
                    ) VALUES (?, 'highlight.essence.remove', ?, ?, ?, 3, ?, ?)
                    ON CONFLICT(dedupe_key) DO NOTHING
                    """,
                    (
                        group_id,
                        f"highlight:essence:remove:{highlight_id}",
                        json.dumps(
                            {"highlight_id": highlight_id, "message_id": int(row[1])},
                            separators=(",", ":"),
                        ),
                        timestamp,
                        timestamp,
                        timestamp,
                    ),
                )
            await connection.execute(
                """
                DELETE FROM highlight_votes
                WHERE highlight_id IN (
                    SELECT id FROM group_highlights
                    WHERE group_id = ? AND source_user_id = ?
                )
                """,
                (group_id, user_id),
            )
            await connection.execute(
                """
                UPDATE group_highlights
                SET status = 'removed', source_nick_snapshot = '', source_text_snapshot = '',
                    media_ref = '', media_summary = '', title = '', deleted_at = ?,
                    delete_reason = ?, vote_count = 0
                WHERE group_id = ? AND source_user_id = ?
                  AND status IN ('pending', 'published')
                """,
                (timestamp, reason[:200], group_id, user_id),
            )
        return [(str(row[0]), int(row[1]), int(row[2]), bool(row[3])) for row in rows]

    async def delete_user_highlight_votes(self, group_id: int, user_id: int) -> int:
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """
                SELECT v.highlight_id FROM highlight_votes v
                JOIN group_highlights h ON h.id = v.highlight_id
                WHERE h.group_id = ? AND v.voter_user_id = ?
                """,
                (group_id, user_id),
            )
            ids = [int(row[0]) for row in await cursor.fetchall()]
            await cursor.close()
            deleted = await connection.execute(
                """
                DELETE FROM highlight_votes
                WHERE voter_user_id = ? AND highlight_id IN (
                    SELECT id FROM group_highlights WHERE group_id = ?
                )
                """,
                (user_id, group_id),
            )
            for highlight_id in ids:
                await connection.execute(
                    """
                    UPDATE group_highlights SET vote_count = (
                        SELECT COUNT(*) FROM highlight_votes
                        WHERE highlight_id = ? AND vote = 1
                    ) WHERE id = ?
                    """,
                    (highlight_id, highlight_id),
                )
            return max(0, deleted.rowcount)

    async def export_user_highlights(self, group_id: int, user_id: int) -> list[dict[str, Any]]:
        rows = await db.fetch_all(
            """
            SELECT id, category, title, status, vote_count, created_at, published_at
            FROM group_highlights
            WHERE group_id = ? AND source_user_id = ?
              AND status IN ('pending', 'published')
            ORDER BY id
            """,
            (group_id, user_id),
        )
        return [
            {
                "id": int(row[0]),
                "category": str(row[1]),
                "title": str(row[2]),
                "status": str(row[3]),
                "vote_count": int(row[4]),
                "created_at": float(row[5]),
                "published_at": float(row[6]) if row[6] is not None else None,
            }
            for row in rows
        ]

    async def export_user_highlight_votes(self, group_id: int, user_id: int) -> list[dict[str, Any]]:
        rows = await db.fetch_all(
            """
            SELECT v.highlight_id, v.created_at, v.updated_at
            FROM highlight_votes v
            JOIN group_highlights h ON h.id = v.highlight_id
            WHERE h.group_id = ? AND v.voter_user_id = ?
              AND h.status IN ('pending', 'published')
            ORDER BY v.highlight_id
            """,
            (group_id, user_id),
        )
        return [
            {
                "highlight_id": int(row[0]),
                "created_at": float(row[1]),
                "updated_at": float(row[2]),
            }
            for row in rows
        ]

    async def ingest_report_message(
        self,
        message: ReportMessage,
        *,
        local_date: str,
        local_hour: int,
        day_start: float,
        day_end: float,
        max_samples: int,
    ) -> bool:
        """Count a reviewed message once and keep a deterministic bounded sample."""
        content = " ".join(message.content.split())[:1000]
        if not content or message.message_id <= 0:
            return False
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        async with db.transaction(immediate=True) as connection:
            seen = await connection.execute(
                """
                INSERT INTO report_ingested_messages(group_id, message_id, local_date, created_at)
                VALUES (?, ?, ?, ?) ON CONFLICT(group_id, message_id) DO NOTHING
                """,
                (message.group_id, message.message_id, local_date, message.created_at),
            )
            if seen.rowcount != 1:
                return False
            participant = await connection.execute(
                """
                INSERT INTO report_daily_participants(group_id, local_date, user_id)
                VALUES (?, ?, ?) ON CONFLICT DO NOTHING
                """,
                (message.group_id, local_date, message.user_id),
            )
            cursor = await connection.execute(
                """
                SELECT message_count, participant_count, metrics_json
                FROM report_daily_metrics WHERE group_id = ? AND local_date = ?
                """,
                (message.group_id, local_date),
            )
            metric_row = await cursor.fetchone()
            await cursor.close()
            metrics = json.loads(metric_row[2] or "{}") if metric_row else {}
            if not isinstance(metrics, dict):
                metrics = {}
            hours = metrics.get("hour_counts")
            if not isinstance(hours, dict):
                hours = {}
            hour_key = str(max(0, min(local_hour, 23)))
            hours[hour_key] = int(hours.get(hour_key, 0) or 0) + 1
            metrics["hour_counts"] = hours
            message_count = int(metric_row[0]) + 1 if metric_row else 1
            participant_count = int(metric_row[1]) if metric_row else 0
            if participant.rowcount == 1:
                participant_count += 1
            peak_hour = min(
                (int(key) for key, value in hours.items() if int(value) == max(hours.values())),
                default=local_hour,
            )
            encoded_metrics = json.dumps(metrics, ensure_ascii=False, separators=(",", ":"))
            await connection.execute(
                """
                INSERT INTO report_daily_metrics(
                    group_id, local_date, message_count, participant_count,
                    peak_hour, metrics_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_id, local_date) DO UPDATE SET
                    message_count = excluded.message_count,
                    participant_count = excluded.participant_count,
                    peak_hour = excluded.peak_hour,
                    metrics_json = excluded.metrics_json,
                    updated_at = excluded.updated_at
                """,
                (
                    message.group_id,
                    local_date,
                    message_count,
                    participant_count,
                    peak_hour,
                    encoded_metrics,
                    message.created_at,
                ),
            )
            count_cursor = await connection.execute(
                """
                SELECT COUNT(*) FROM report_message_buffer
                WHERE group_id = ? AND created_at >= ? AND created_at < ?
                """,
                (message.group_id, day_start, day_end),
            )
            sample_count = int((await count_cursor.fetchone())[0])
            await count_cursor.close()
            keep = sample_count < max_samples
            replace_id = 0
            if not keep:
                # Stable reservoir sampling avoids an unbounded hot-path table while
                # preserving later messages as possible report topic candidates.
                ticket = int(digest[:16], 16) % message_count
                keep = ticket < max_samples
                if keep:
                    offset = int(digest[16:32], 16) % max_samples
                    victim = await connection.execute(
                        """
                        SELECT id FROM report_message_buffer
                        WHERE group_id = ? AND created_at >= ? AND created_at < ?
                        ORDER BY id LIMIT 1 OFFSET ?
                        """,
                        (message.group_id, day_start, day_end, offset),
                    )
                    victim_row = await victim.fetchone()
                    await victim.close()
                    replace_id = int(victim_row[0]) if victim_row else 0
            if replace_id:
                await connection.execute("DELETE FROM report_message_buffer WHERE id = ?", (replace_id,))
            if keep:
                await connection.execute(
                    """
                    INSERT INTO report_message_buffer(
                        group_id, message_id, user_id, nick_snapshot, content,
                        content_hash, message_kind, reply_to_message_id,
                        eligible_for_quote, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        message.group_id,
                        message.message_id,
                        message.user_id,
                        message.nick_snapshot[:80],
                        content,
                        digest,
                        message.message_kind[:20],
                        message.reply_to_message_id,
                        int(message.eligible_for_quote),
                        message.created_at,
                    ),
                )
        return True

    async def report_period_facts(
        self,
        group_id: int,
        period_start: float,
        period_end: float,
        *,
        start_local_date: str | None = None,
        end_local_date: str | None = None,
    ) -> dict[str, Any]:
        if start_local_date and end_local_date:
            rows = await db.fetch_all(
                """
                SELECT message_count, participant_count, metrics_json
                FROM report_daily_metrics
                WHERE group_id = ? AND local_date >= ? AND local_date <= ?
                ORDER BY local_date
                """,
                (group_id, start_local_date, end_local_date),
            )
            participant_row = await db.fetch_one(
                """
                SELECT COUNT(DISTINCT user_id)
                FROM report_daily_participants
                WHERE group_id = ? AND local_date >= ? AND local_date <= ?
                """,
                (group_id, start_local_date, end_local_date),
            )
        else:
            # Compatibility fallback for callers that do not have a local timezone.
            # ReportService always passes explicit local dates so privacy updates made
            # after the period cannot move a metric into another report.
            rows = await db.fetch_all(
                """
                SELECT message_count, participant_count, metrics_json
                FROM report_daily_metrics
                WHERE group_id = ? AND updated_at >= ? AND updated_at <= ?
                ORDER BY local_date
                """,
                (group_id, period_start, period_end),
            )
            participant_row = await db.fetch_one(
                """
                SELECT COUNT(DISTINCT user_id) FROM report_daily_participants p
                WHERE p.group_id = ? AND p.local_date IN (
                    SELECT local_date FROM report_daily_metrics
                    WHERE group_id = ? AND updated_at >= ? AND updated_at <= ?
                )
                """,
                (group_id, group_id, period_start, period_end),
            )
        hour_counts = {str(hour): 0 for hour in range(24)}
        message_count = 0
        for row in rows:
            message_count += int(row[0])
            metrics = json.loads(row[2] or "{}")
            for hour, count in (metrics.get("hour_counts", {}) if isinstance(metrics, dict) else {}).items():
                if str(hour).isdigit() and 0 <= int(hour) <= 23:
                    hour_counts[str(int(hour))] += int(count)
        peak_hour = max(range(24), key=lambda hour: (hour_counts[str(hour)], -hour))
        return {
            "message_count": message_count,
            "participant_count": int(participant_row[0]) if participant_row else 0,
            "peak_hour": peak_hour if message_count else None,
            "hour_counts": hour_counts,
        }

    async def report_samples(
        self, group_id: int, period_start: float, period_end: float, *, limit: int = 500
    ) -> list[dict[str, Any]]:
        rows = await db.fetch_all(
            """
            SELECT b.user_id, b.nick_snapshot, b.content, b.eligible_for_quote, b.created_at
            FROM report_message_buffer b
            LEFT JOIN community_user_privacy p
              ON p.group_id = b.group_id AND p.user_id = b.user_id
            WHERE b.group_id = ? AND b.created_at >= ? AND b.created_at <= ?
              AND COALESCE(p.include_in_reports, 1) = 1
            ORDER BY b.created_at LIMIT ?
            """,
            (group_id, period_start, period_end, max(1, min(limit, 5000))),
        )
        return [
            {
                "user_id": int(row[0]),
                "nick": str(row[1]),
                "content": str(row[2]),
                "eligible_for_quote": bool(row[3]),
                "created_at": float(row[4]),
            }
            for row in rows
        ]

    async def report_highlights(
        self,
        group_id: int,
        period_start: float,
        period_end: float,
        *,
        limit: int = 3,
    ) -> list[dict[str, Any]]:
        """Return bounded, privacy-eligible published highlights for one report period."""
        bounded = max(0, min(limit, 20))
        if bounded == 0:
            return []
        rows = await db.fetch_all(
            """
            SELECT h.id, h.title, h.category, h.source_nick_snapshot,
                   h.source_text_snapshot, h.vote_count, h.source_time
            FROM group_highlights h
            LEFT JOIN community_user_privacy p
              ON p.group_id = h.group_id AND p.user_id = h.source_user_id
            WHERE h.group_id = ? AND h.status = 'published'
              AND h.source_time >= ? AND h.source_time <= ?
              AND COALESCE(p.include_in_reports, 1) = 1
              AND COALESCE(p.allow_public_quotes, 1) = 1
              AND COALESCE(p.allow_highlights, 1) = 1
            ORDER BY h.vote_count DESC, h.published_at DESC, h.id DESC
            LIMIT ?
            """,
            (group_id, period_start, period_end, bounded),
        )
        return [
            {
                "id": int(row[0]),
                "title": str(row[1]),
                "category": str(row[2]),
                "nick": str(row[3]),
                "text": str(row[4])[:60],
                "vote_count": int(row[5]),
                "source_time": float(row[6]),
            }
            for row in rows
        ]

    async def report_quotes(
        self, group_id: int, period_start: float, period_end: float, *, limit: int
    ) -> list[dict[str, Any]]:
        bounded = max(0, limit)
        if bounded == 0:
            return []
        highlight_rows = await db.fetch_all(
            """
            SELECT h.source_user_id, h.source_nick_snapshot, h.source_text_snapshot
            FROM group_highlights h
            LEFT JOIN community_user_privacy p
              ON p.group_id = h.group_id AND p.user_id = h.source_user_id
            WHERE h.group_id = ? AND h.status = 'published'
              AND h.source_time >= ? AND h.source_time <= ?
              AND h.source_text_snapshot != ''
              AND COALESCE(p.include_in_reports, 1) = 1
              AND COALESCE(p.allow_public_quotes, 1) = 1
              AND COALESCE(p.allow_highlights, 1) = 1
            ORDER BY h.vote_count DESC, h.published_at DESC, h.id DESC
            """,
            (group_id, period_start, period_end),
        )
        buffer_rows = await db.fetch_all(
            """
            SELECT b.user_id, b.nick_snapshot, b.content
            FROM report_message_buffer b
            LEFT JOIN community_user_privacy p
              ON p.group_id = b.group_id AND p.user_id = b.user_id
            WHERE b.group_id = ? AND b.created_at >= ? AND b.created_at <= ?
              AND b.eligible_for_quote = 1
              AND COALESCE(p.include_in_reports, 1) = 1
              AND COALESCE(p.allow_public_quotes, 1) = 1
            ORDER BY b.created_at DESC
            """,
            (group_id, period_start, period_end),
        )
        quotes: list[dict[str, Any]] = []
        users: set[int] = set()
        for row in [*highlight_rows, *buffer_rows]:
            user_id = int(row[0])
            if user_id in users:
                continue
            users.add(user_id)
            quotes.append({"user_id": user_id, "nick": str(row[1]), "text": str(row[2])[:60]})
            if len(quotes) >= bounded:
                break
        return quotes

    async def reserve_report_ai_call(self, group_id: int, local_date: str, cap: int, *, now: float) -> bool:
        if cap <= 0:
            return False
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                """
                INSERT INTO report_ai_usage(group_id, local_date, call_count, updated_at)
                VALUES (?, ?, 0, ?) ON CONFLICT DO NOTHING
                """,
                (group_id, local_date, now),
            )
            updated = await connection.execute(
                """
                UPDATE report_ai_usage SET call_count = call_count + 1, updated_at = ?
                WHERE group_id = ? AND local_date = ? AND call_count < ?
                """,
                (now, group_id, local_date, cap),
            )
            return updated.rowcount == 1

    async def save_report(
        self,
        group_id: int,
        report_type: str,
        period_start: float,
        period_end: float,
        facts: dict[str, Any],
        content_text: str,
        *,
        ai_model: str = "",
        ai_calls: int = 0,
        now: float,
    ) -> GroupReport:
        encoded = json.dumps(facts, ensure_ascii=False, separators=(",", ":"))
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                """
                INSERT INTO group_reports(
                    group_id, report_type, period_start, period_end, status,
                    facts_json, content_text, ai_model, ai_calls, created_at
                ) VALUES (?, ?, ?, ?, 'ready', ?, ?, ?, ?, ?)
                ON CONFLICT(group_id, report_type, period_start, period_end) DO UPDATE SET
                    status = 'ready', facts_json = excluded.facts_json,
                    content_text = excluded.content_text, ai_model = excluded.ai_model,
                    ai_calls = group_reports.ai_calls + excluded.ai_calls,
                    previewed_at = NULL, published_at = NULL, publish_message_id = 0
                WHERE group_reports.status != 'published'
                """,
                (
                    group_id,
                    report_type,
                    period_start,
                    period_end,
                    encoded,
                    content_text[:12000],
                    ai_model[:100],
                    ai_calls,
                    now,
                ),
            )
            cursor = await connection.execute(
                _REPORT_SELECT
                + " WHERE group_id = ? AND report_type = ? AND period_start = ? AND period_end = ?",
                (group_id, report_type, period_start, period_end),
            )
            row = await cursor.fetchone()
            await cursor.close()
        if row is None:
            raise RuntimeError("report could not be read back")
        return _report_from_row(row)

    async def latest_report(self, group_id: int) -> GroupReport | None:
        row = await db.fetch_one(
            _REPORT_SELECT + " WHERE group_id = ? ORDER BY created_at DESC, id DESC LIMIT 1",
            (group_id,),
        )
        return _report_from_row(row) if row else None

    async def report_for_period(
        self,
        group_id: int,
        report_type: str,
        period_start: float,
        period_end: float,
        *,
        published_only: bool = False,
    ) -> GroupReport | None:
        status_clause = " AND status = 'published'" if published_only else ""
        row = await db.fetch_one(
            _REPORT_SELECT
            + " WHERE group_id = ? AND report_type = ? AND period_start = ? AND period_end = ?"
            + status_clause,
            (group_id, report_type, period_start, period_end),
        )
        return _report_from_row(row) if row else None

    async def latest_published_report(self, group_id: int, *, report_type: str = "") -> GroupReport | None:
        if report_type:
            row = await db.fetch_one(
                _REPORT_SELECT
                + " WHERE group_id = ? AND status = 'published' AND report_type = ? "
                + "ORDER BY published_at DESC, id DESC LIMIT 1",
                (group_id, report_type),
            )
        else:
            row = await db.fetch_one(
                _REPORT_SELECT
                + " WHERE group_id = ? AND status = 'published' "
                + "ORDER BY published_at DESC, id DESC LIMIT 1",
                (group_id,),
            )
        return _report_from_row(row) if row else None

    async def mark_report_previewed(self, group_id: int, report_id: int, *, now: float) -> bool:
        async with db.transaction() as connection:
            updated = await connection.execute(
                """
                UPDATE group_reports SET previewed_at = ?
                WHERE id = ? AND group_id = ? AND status = 'ready'
                """,
                (now, report_id, group_id),
            )
            return updated.rowcount == 1

    async def reject_report(self, group_id: int, report_id: int) -> bool:
        async with db.transaction() as connection:
            updated = await connection.execute(
                """
                UPDATE group_reports SET status = 'rejected'
                WHERE id = ? AND group_id = ? AND status = 'ready'
                """,
                (report_id, group_id),
            )
            return updated.rowcount == 1

    async def claim_report_publication(
        self,
        group_id: int,
        report_id: int,
        actor_user_id: int,
        *,
        now: float,
    ) -> bool:
        """Acquire an at-most-once publication claim before sending to QQ."""
        async with db.transaction(immediate=True) as connection:
            report_cursor = await connection.execute(
                "SELECT status FROM group_reports WHERE id = ? AND group_id = ?",
                (report_id, group_id),
            )
            report_row = await report_cursor.fetchone()
            await report_cursor.close()
            if report_row is None or str(report_row[0]) != "ready":
                return False
            inserted = await connection.execute(
                """
                INSERT INTO report_publication_claims(
                    report_id, group_id, claimed_by_user_id, claimed_at
                ) VALUES (?, ?, ?, ?) ON CONFLICT(report_id) DO NOTHING
                """,
                (report_id, group_id, max(0, actor_user_id), now),
            )
            return inserted.rowcount == 1

    async def release_report_publication_claim(self, group_id: int, report_id: int) -> bool:
        """Release a claim only after a known send failure so a later retry is possible."""
        async with db.transaction(immediate=True) as connection:
            deleted = await connection.execute(
                """
                DELETE FROM report_publication_claims
                WHERE report_id = ? AND group_id = ? AND completed_at IS NULL
                """,
                (report_id, group_id),
            )
            return deleted.rowcount == 1

    async def publish_report(self, group_id: int, report_id: int, message_id: int, *, now: float) -> bool:
        async with db.transaction(immediate=True) as connection:
            updated = await connection.execute(
                """
                UPDATE group_reports
                SET status = 'published', published_at = ?, publish_message_id = ?
                WHERE id = ? AND group_id = ? AND status = 'ready' AND published_at IS NULL
                """,
                (now, max(0, message_id), report_id, group_id),
            )
            if updated.rowcount == 1:
                await connection.execute(
                    """
                    UPDATE report_publication_claims
                    SET completed_at = ?, publish_message_id = ?
                    WHERE report_id = ? AND group_id = ?
                    """,
                    (now, max(0, message_id), report_id, group_id),
                )
                return True
            return False

    async def clear_user_report_data(self, group_id: int, user_id: int) -> None:
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """
                SELECT DISTINCT local_date FROM report_daily_participants
                WHERE group_id = ? AND user_id = ?
                """,
                (group_id, user_id),
            )
            dates = [str(row[0]) for row in await cursor.fetchall()]
            await cursor.close()
            await connection.execute(
                "DELETE FROM report_message_buffer WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            )
            await connection.execute(
                "DELETE FROM report_daily_participants WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            )
            for local_date in dates:
                await connection.execute(
                    """
                    UPDATE report_daily_metrics SET participant_count = (
                        SELECT COUNT(*) FROM report_daily_participants
                        WHERE group_id = ? AND local_date = ?
                    ) WHERE group_id = ? AND local_date = ?
                    """,
                    (group_id, local_date, group_id, local_date),
                )

    async def export_user_report_data(self, group_id: int, user_id: int) -> list[dict[str, Any]]:
        rows = await db.fetch_all(
            """
            SELECT message_id, content, eligible_for_quote, created_at
            FROM report_message_buffer
            WHERE group_id = ? AND user_id = ? ORDER BY created_at
            """,
            (group_id, user_id),
        )
        return [
            {
                "message_id": int(row[0]),
                "content": str(row[1]),
                "eligible_for_quote": bool(row[2]),
                "created_at": float(row[3]),
            }
            for row in rows
        ]

    async def prune_report_buffer(self, cutoff: float) -> int:
        async with db.transaction(immediate=True) as connection:
            deleted = await connection.execute(
                "DELETE FROM report_message_buffer WHERE created_at < ?", (cutoff,)
            )
            await connection.execute("DELETE FROM report_ingested_messages WHERE created_at < ?", (cutoff,))
            return max(0, deleted.rowcount)

    async def create_event(
        self,
        group_id: int,
        creator_user_id: int,
        *,
        event_type: str,
        title: str,
        description: str,
        timezone: str,
        start_at: float,
        registration_deadline: float | None,
        end_at: float | None,
        capacity: int | None,
        allow_waitlist: bool,
        allow_member_signup: bool,
        team_mode: str,
        team_config: dict[str, Any] | None,
        recurrence_rule: str = "",
        parent_event_id: int | None = None,
        teams: list[tuple[str, str, int | None]] | None = None,
        reminder_minutes: tuple[int, ...] = (),
        max_active: int = 20,
        now: float | None = None,
    ) -> tuple[CommunityEvent, bool]:
        timestamp = time() if now is None else now
        encoded_team_config = json.dumps(team_config or {}, ensure_ascii=False, separators=(",", ":"))
        normalized_teams = list(teams or [])
        normalized_reminders = tuple(sorted({max(0, int(value)) for value in reminder_minutes}, reverse=True))
        async with db.transaction(immediate=True) as connection:
            if parent_event_id is not None:
                duplicate = await connection.execute(
                    _EVENT_SELECT + " WHERE group_id = ? AND parent_event_id = ? AND start_at = ?",
                    (group_id, parent_event_id, start_at),
                )
                duplicate_row = await duplicate.fetchone()
                await duplicate.close()
                if duplicate_row is not None:
                    return _event_from_row(duplicate_row), False
            cursor = await connection.execute(
                """
                SELECT COUNT(*) FROM community_events
                WHERE group_id = ? AND status IN ('draft', 'open', 'closed', 'running')
                """,
                (group_id,),
            )
            active_count = int((await cursor.fetchone())[0])
            await cursor.close()
            if active_count >= max_active:
                raise ValueError("active event limit reached")
            try:
                cursor = await connection.execute(
                    """
                    INSERT INTO community_events(
                        group_id, creator_user_id, event_type, title, description,
                        timezone, start_at, registration_deadline, end_at, capacity,
                        status, allow_waitlist, allow_member_signup, team_mode,
                        team_config_json, recurrence_rule, parent_event_id,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        group_id,
                        creator_user_id,
                        event_type[:40],
                        title[:80],
                        description[:1000],
                        timezone[:80],
                        start_at,
                        registration_deadline,
                        end_at,
                        capacity,
                        int(allow_waitlist),
                        int(allow_member_signup),
                        team_mode,
                        encoded_team_config[:4000],
                        recurrence_rule[:100],
                        parent_event_id,
                        timestamp,
                        timestamp,
                    ),
                )
            except aiosqlite.IntegrityError:
                if parent_event_id is None:
                    raise
                duplicate = await connection.execute(
                    _EVENT_SELECT + " WHERE group_id = ? AND parent_event_id = ? AND start_at = ?",
                    (group_id, parent_event_id, start_at),
                )
                duplicate_row = await duplicate.fetchone()
                await duplicate.close()
                if duplicate_row is None:
                    raise
                return _event_from_row(duplicate_row), False
            event_id = int(cursor.lastrowid or 0)
            for index, (team_key, display_name, team_capacity) in enumerate(normalized_teams):
                await connection.execute(
                    """
                    INSERT INTO event_teams(
                        event_id, team_key, display_name, capacity, sort_order, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, '{}')
                    """,
                    (event_id, team_key[:32], display_name[:40], team_capacity, index),
                )
            for minutes_before in normalized_reminders:
                await connection.execute(
                    """
                    INSERT INTO event_reminder_rules(
                        event_id, reminder_key, minutes_before, mention_mode, enabled
                    ) VALUES (?, ?, ?, ?, 1)
                    """,
                    (
                        event_id,
                        f"before_{minutes_before}",
                        minutes_before,
                        "none" if minutes_before >= 1440 else "participants",
                    ),
                )
            selected = await connection.execute(
                _EVENT_SELECT + " WHERE id = ? AND group_id = ?", (event_id, group_id)
            )
            row = await selected.fetchone()
            await selected.close()
        if row is None:
            raise RuntimeError("event could not be read back")
        return _event_from_row(row), True

    async def get_event(self, group_id: int, event_id: int) -> CommunityEvent | None:
        row = await db.fetch_one(_EVENT_SELECT + " WHERE group_id = ? AND id = ?", (group_id, event_id))
        return _event_from_row(row) if row else None

    async def list_events(
        self,
        group_id: int,
        *,
        statuses: tuple[str, ...] = (),
        limit: int = 20,
    ) -> list[CommunityEvent]:
        bounded = max(1, min(limit, 100))
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            rows = await db.fetch_all(
                _EVENT_SELECT
                + f" WHERE group_id = ? AND status IN ({placeholders}) "
                + "ORDER BY start_at, id LIMIT ?",
                (group_id, *statuses, bounded),
            )
        else:
            rows = await db.fetch_all(
                _EVENT_SELECT
                + " WHERE group_id = ? ORDER BY "
                + "CASE WHEN status IN ('open','closed','running','draft') THEN 0 ELSE 1 END, "
                + "start_at DESC, id DESC LIMIT ?",
                (group_id, bounded),
            )
        return [_event_from_row(row) for row in rows]

    async def find_current_event(
        self,
        group_id: int,
        *,
        now: float,
        purpose: str,
    ) -> CommunityEvent | None:
        if purpose == "signup":
            row = await db.fetch_one(
                _EVENT_SELECT
                + " WHERE group_id = ? AND status = 'open' "
                + "AND (registration_deadline IS NULL OR registration_deadline >= ?) "
                + "ORDER BY start_at, id LIMIT 1",
                (group_id, now),
            )
        elif purpose == "checkin":
            row = await db.fetch_one(
                _EVENT_SELECT
                + " WHERE group_id = ? AND status IN ('open','closed','running') "
                + "AND start_at <= ? ORDER BY start_at DESC, id DESC LIMIT 1",
                (group_id, now + 3600),
            )
        else:
            row = await db.fetch_one(
                _EVENT_SELECT
                + " WHERE group_id = ? AND status IN ('draft','open','closed','running') "
                + "ORDER BY start_at, id LIMIT 1",
                (group_id,),
            )
        return _event_from_row(row) if row else None

    async def update_event(
        self,
        group_id: int,
        event_id: int,
        changes: dict[str, Any],
        *,
        now: float | None = None,
    ) -> CommunityEvent | None:
        columns = {
            "title": "title",
            "description": "description",
            "start_at": "start_at",
            "registration_deadline": "registration_deadline",
            "end_at": "end_at",
            "capacity": "capacity",
            "recurrence_rule": "recurrence_rule",
            "allow_waitlist": "allow_waitlist",
            "allow_member_signup": "allow_member_signup",
            "team_mode": "team_mode",
            "team_config": "team_config_json",
        }
        unknown = set(changes) - set(columns)
        if unknown:
            raise ValueError("unsupported event fields: " + ", ".join(sorted(unknown)))
        if not changes:
            return await self.get_event(group_id, event_id)
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in changes.items():
            assignments.append(f"{columns[key]} = ?")
            if key in {"allow_waitlist", "allow_member_signup"}:
                values.append(int(bool(value)))
            elif key == "team_config":
                values.append(json.dumps(value or {}, ensure_ascii=False, separators=(",", ":"))[:4000])
            elif key == "title":
                values.append(str(value)[:80])
            elif key == "description":
                values.append(str(value)[:1000])
            elif key == "recurrence_rule":
                values.append(str(value)[:100])
            else:
                values.append(value)
        timestamp = time() if now is None else now
        values.extend((timestamp, group_id, event_id))
        async with db.transaction(immediate=True) as connection:
            updated = await connection.execute(
                "UPDATE community_events SET "
                + ", ".join(assignments)
                + ", updated_at = ? WHERE group_id = ? AND id = ? "
                + "AND status IN ('draft','open','closed')",
                tuple(values),
            )
            if updated.rowcount != 1:
                return None
            selected = await connection.execute(
                _EVENT_SELECT + " WHERE group_id = ? AND id = ?", (group_id, event_id)
            )
            row = await selected.fetchone()
            await selected.close()
        return _event_from_row(row) if row else None

    async def replace_event_teams(
        self,
        group_id: int,
        event_id: int,
        teams: list[dict[str, Any]],
        *,
        team_mode: str = "manual",
        now: float | None = None,
    ) -> list[EventTeam]:
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            selected = await connection.execute(
                "SELECT status FROM community_events WHERE group_id = ? AND id = ?",
                (group_id, event_id),
            )
            event_row = await selected.fetchone()
            await selected.close()
            if event_row is None:
                raise ValueError("event not found")
            participant_count_cursor = await connection.execute(
                """
                SELECT COUNT(*) FROM event_participants
                WHERE event_id = ? AND signup_status IN ('registered', 'waitlisted')
                """,
                (event_id,),
            )
            participant_count = int((await participant_count_cursor.fetchone())[0])
            await participant_count_cursor.close()
            if participant_count:
                raise ValueError("teams cannot be replaced after registration starts")
            await connection.execute("DELETE FROM event_team_drafts WHERE event_id = ?", (event_id,))
            await connection.execute("DELETE FROM event_teams WHERE event_id = ?", (event_id,))
            for index, item in enumerate(teams):
                await connection.execute(
                    """
                    INSERT INTO event_teams(
                        event_id, team_key, display_name, capacity, sort_order, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        str(item["key"])[:32],
                        str(item["name"])[:40],
                        item.get("capacity"),
                        index,
                        json.dumps(
                            item.get("metadata") or {},
                            ensure_ascii=False,
                            separators=(",", ":"),
                        )[:2000],
                    ),
                )
            await connection.execute(
                "UPDATE community_events SET team_mode = ?, updated_at = ? WHERE id = ?",
                (team_mode if teams else "none", timestamp, event_id),
            )
        return await self.list_event_teams(group_id, event_id)

    async def list_event_teams(self, group_id: int, event_id: int) -> list[EventTeam]:
        rows = await db.fetch_all(
            _EVENT_TEAM_SELECT
            + " WHERE event_id = ? AND EXISTS ("
            + "SELECT 1 FROM community_events e WHERE e.id = event_teams.event_id AND e.group_id = ?) "
            + "ORDER BY sort_order, team_key",
            (event_id, group_id),
        )
        return [_event_team_from_row(row) for row in rows]

    async def replace_event_reminder_rules(
        self,
        group_id: int,
        event_id: int,
        rules: list[dict[str, Any]],
    ) -> list[EventReminderRule]:
        async with db.transaction(immediate=True) as connection:
            selected = await connection.execute(
                "SELECT 1 FROM community_events WHERE group_id = ? AND id = ?",
                (group_id, event_id),
            )
            exists = await selected.fetchone()
            await selected.close()
            if exists is None:
                raise ValueError("event not found")
            await connection.execute("DELETE FROM event_reminder_rules WHERE event_id = ?", (event_id,))
            for item in rules:
                await connection.execute(
                    """
                    INSERT INTO event_reminder_rules(
                        event_id, reminder_key, minutes_before, mention_mode, enabled
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        str(item["key"])[:40],
                        int(item["minutes_before"]),
                        str(item.get("mention_mode") or "participants"),
                        int(bool(item.get("enabled", True))),
                    ),
                )
        return await self.list_event_reminder_rules(group_id, event_id)

    async def list_event_reminder_rules(self, group_id: int, event_id: int) -> list[EventReminderRule]:
        rows = await db.fetch_all(
            """
            SELECT r.event_id, r.reminder_key, r.minutes_before, r.mention_mode, r.enabled
            FROM event_reminder_rules r
            JOIN community_events e ON e.id = r.event_id
            WHERE r.event_id = ? AND e.group_id = ?
            ORDER BY r.minutes_before DESC, r.reminder_key
            """,
            (event_id, group_id),
        )
        return [
            EventReminderRule(
                event_id=int(row[0]),
                reminder_key=str(row[1]),
                minutes_before=int(row[2]),
                mention_mode=str(row[3]),
                enabled=bool(row[4]),
            )
            for row in rows
        ]

    async def open_event(
        self, group_id: int, event_id: int, *, now: float | None = None
    ) -> CommunityEvent | None:
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            updated = await connection.execute(
                """
                UPDATE community_events
                SET status = 'open', opened_at = COALESCE(opened_at, ?), updated_at = ?
                WHERE group_id = ? AND id = ? AND status IN ('draft', 'closed')
                """,
                (timestamp, timestamp, group_id, event_id),
            )
            if updated.rowcount != 1:
                selected = await connection.execute(
                    _EVENT_SELECT + " WHERE group_id = ? AND id = ?", (group_id, event_id)
                )
                row = await selected.fetchone()
                await selected.close()
                return _event_from_row(row) if row and str(row[11]) == "open" else None
            selected = await connection.execute(
                _EVENT_SELECT + " WHERE group_id = ? AND id = ?", (group_id, event_id)
            )
            row = await selected.fetchone()
            await selected.close()
        return _event_from_row(row) if row else None

    async def close_event_registration(
        self, group_id: int, event_id: int, *, now: float | None = None
    ) -> CommunityEvent | None:
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            updated = await connection.execute(
                """
                UPDATE community_events SET status = 'closed', updated_at = ?
                WHERE group_id = ? AND id = ? AND status = 'open'
                """,
                (timestamp, group_id, event_id),
            )
            if updated.rowcount != 1:
                return None
        return await self.get_event(group_id, event_id)

    async def start_event(
        self, group_id: int, event_id: int, *, now: float | None = None
    ) -> CommunityEvent | None:
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                """
                UPDATE community_events SET status = 'running', updated_at = ?
                WHERE group_id = ? AND id = ? AND status IN ('open', 'closed')
                """,
                (timestamp, group_id, event_id),
            )
        event = await self.get_event(group_id, event_id)
        return event if event and event.status == "running" else None

    async def cancel_event(
        self, group_id: int, event_id: int, *, now: float | None = None
    ) -> CommunityEvent | None:
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            updated = await connection.execute(
                """
                UPDATE community_events
                SET status = 'cancelled', cancelled_at = ?, updated_at = ?
                WHERE group_id = ? AND id = ?
                  AND status IN ('draft', 'open', 'closed', 'running')
                """,
                (timestamp, timestamp, group_id, event_id),
            )
            if updated.rowcount != 1:
                return None
        return await self.get_event(group_id, event_id)

    async def complete_event(
        self,
        group_id: int,
        event_id: int,
        *,
        result_text: str = "",
        mvp_user_id: int = 0,
        now: float | None = None,
    ) -> CommunityEvent | None:
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            updated = await connection.execute(
                """
                UPDATE community_events
                SET status = 'completed', result_text = ?, mvp_user_id = ?,
                    completed_at = ?, updated_at = ?
                WHERE group_id = ? AND id = ?
                  AND status IN ('open', 'closed', 'running')
                """,
                (
                    result_text[:1000],
                    max(0, mvp_user_id),
                    timestamp,
                    timestamp,
                    group_id,
                    event_id,
                ),
            )
            if updated.rowcount != 1:
                return None
        return await self.get_event(group_id, event_id)

    async def set_event_result(
        self,
        group_id: int,
        event_id: int,
        *,
        result_text: str | None = None,
        mvp_user_id: int | None = None,
        now: float | None = None,
    ) -> CommunityEvent | None:
        assignments: list[str] = []
        values: list[Any] = []
        if result_text is not None:
            assignments.append("result_text = ?")
            values.append(result_text[:1000])
        if mvp_user_id is not None:
            assignments.append("mvp_user_id = ?")
            values.append(max(0, mvp_user_id))
        if not assignments:
            return await self.get_event(group_id, event_id)
        timestamp = time() if now is None else now
        values.extend((timestamp, group_id, event_id))
        async with db.transaction(immediate=True) as connection:
            updated = await connection.execute(
                "UPDATE community_events SET "
                + ", ".join(assignments)
                + ", updated_at = ? WHERE group_id = ? AND id = ? "
                + "AND status != 'cancelled'",
                tuple(values),
            )
            if updated.rowcount != 1:
                return None
        return await self.get_event(group_id, event_id)

    async def set_event_card_message(
        self, group_id: int, event_id: int, message_id: int, *, now: float | None = None
    ) -> bool:
        async with db.transaction() as connection:
            updated = await connection.execute(
                """
                UPDATE community_events SET card_message_id = ?, updated_at = ?
                WHERE group_id = ? AND id = ?
                """,
                (max(0, message_id), time() if now is None else now, group_id, event_id),
            )
            return updated.rowcount == 1

    async def get_event_participant(
        self, group_id: int, event_id: int, user_id: int
    ) -> EventParticipant | None:
        row = await db.fetch_one(
            _EVENT_PARTICIPANT_SELECT
            + " WHERE event_id = ? AND user_id = ? AND EXISTS ("
            + "SELECT 1 FROM community_events e WHERE e.id = event_participants.event_id "
            + "AND e.group_id = ?)",
            (event_id, user_id, group_id),
        )
        return _event_participant_from_row(row) if row else None

    async def list_event_participants(
        self,
        group_id: int,
        event_id: int,
        *,
        statuses: tuple[str, ...] = (),
    ) -> list[EventParticipant]:
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            rows = await db.fetch_all(
                _EVENT_PARTICIPANT_SELECT
                + f" WHERE event_id = ? AND signup_status IN ({placeholders}) "
                + "AND EXISTS (SELECT 1 FROM community_events e "
                + "WHERE e.id = event_participants.event_id AND e.group_id = ?) "
                + "ORDER BY registered_at, user_id",
                (event_id, *statuses, group_id),
            )
        else:
            rows = await db.fetch_all(
                _EVENT_PARTICIPANT_SELECT
                + " WHERE event_id = ? AND EXISTS (SELECT 1 FROM community_events e "
                + "WHERE e.id = event_participants.event_id AND e.group_id = ?) "
                + "ORDER BY registered_at, user_id",
                (event_id, group_id),
            )
        return [_event_participant_from_row(row) for row in rows]

    @staticmethod
    async def _promote_waitlisted_in_connection(
        connection,
        event: CommunityEvent,
        *,
        now: float,
    ) -> EventParticipant | None:
        registered_cursor = await connection.execute(
            "SELECT COUNT(*) FROM event_participants WHERE event_id = ? AND signup_status = 'registered'",
            (event.id,),
        )
        registered_count = int((await registered_cursor.fetchone())[0])
        await registered_cursor.close()
        if event.capacity is not None and registered_count >= event.capacity:
            return None
        teams_cursor = await connection.execute(
            _EVENT_TEAM_SELECT + " WHERE event_id = ? ORDER BY sort_order, team_key", (event.id,)
        )
        team_rows = await teams_cursor.fetchall()
        await teams_cursor.close()
        teams = {_event_team_from_row(row).team_key: _event_team_from_row(row) for row in team_rows}
        counts_cursor = await connection.execute(
            """
            SELECT team_key, COUNT(*) FROM event_participants
            WHERE event_id = ? AND signup_status = 'registered' AND team_key != ''
            GROUP BY team_key
            """,
            (event.id,),
        )
        team_counts = {str(row[0]): int(row[1]) for row in await counts_cursor.fetchall()}
        await counts_cursor.close()
        wait_cursor = await connection.execute(
            _EVENT_PARTICIPANT_SELECT
            + " WHERE event_id = ? AND signup_status = 'waitlisted' ORDER BY registered_at, user_id",
            (event.id,),
        )
        waiting_rows = await wait_cursor.fetchall()
        await wait_cursor.close()
        for row in waiting_rows:
            candidate = _event_participant_from_row(row)
            team_key = candidate.preference if candidate.preference in teams else ""
            if team_key:
                team = teams[team_key]
                if team.capacity is not None and team_counts.get(team_key, 0) >= team.capacity:
                    continue
            await connection.execute(
                """
                UPDATE event_participants
                SET signup_status = 'registered', team_key = ?,
                    team_assignment_source = ?, updated_at = ?, attendance_status = 'unknown'
                WHERE event_id = ? AND user_id = ? AND signup_status = 'waitlisted'
                """,
                (team_key, "preference" if team_key else "", now, event.id, candidate.user_id),
            )
            selected = await connection.execute(
                _EVENT_PARTICIPANT_SELECT + " WHERE event_id = ? AND user_id = ?",
                (event.id, candidate.user_id),
            )
            promoted_row = await selected.fetchone()
            await selected.close()
            return _event_participant_from_row(promoted_row) if promoted_row else None
        return None

    async def register_event_participant(
        self,
        group_id: int,
        event_id: int,
        user_id: int,
        nick: str,
        *,
        registered_by_user_id: int,
        preference: str = "",
        role_preference: str = "",
        note: str = "",
        max_participants: int | None = None,
        now: float | None = None,
    ) -> EventRegistrationResult:
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            event_cursor = await connection.execute(
                _EVENT_SELECT + " WHERE group_id = ? AND id = ?", (group_id, event_id)
            )
            event_row = await event_cursor.fetchone()
            await event_cursor.close()
            if event_row is None:
                raise ValueError("event not found")
            event = _event_from_row(event_row)
            if event.status != "open":
                raise ValueError("event registration is not open")
            if event.registration_deadline is not None and timestamp > event.registration_deadline:
                raise ValueError("event registration deadline has passed")
            teams_cursor = await connection.execute(_EVENT_TEAM_SELECT + " WHERE event_id = ?", (event_id,))
            teams = {
                team.team_key: team
                for team in (_event_team_from_row(row) for row in await teams_cursor.fetchall())
            }
            await teams_cursor.close()
            requested_team = preference if preference in teams else ""
            existing_cursor = await connection.execute(
                _EVENT_PARTICIPANT_SELECT + " WHERE event_id = ? AND user_id = ?",
                (event_id, user_id),
            )
            existing_row = await existing_cursor.fetchone()
            await existing_cursor.close()
            existing = _event_participant_from_row(existing_row) if existing_row else None
            if (
                existing
                and existing.signup_status in {"registered", "waitlisted"}
                and existing.preference == preference
                and existing.role_preference == role_preference
            ):
                return EventRegistrationResult(existing, changed=False)
            count_cursor = await connection.execute(
                "SELECT COUNT(*) FROM event_participants "
                "WHERE event_id = ? AND signup_status = 'registered' AND user_id != ?",
                (event_id, user_id),
            )
            registered_count = int((await count_cursor.fetchone())[0])
            await count_cursor.close()
            hard_limit = event.capacity
            if max_participants is not None:
                hard_limit = max_participants if hard_limit is None else min(hard_limit, max_participants)
            existing_registered = bool(existing and existing.signup_status == "registered")
            global_available = existing_registered or hard_limit is None or registered_count < hard_limit
            team_available = True
            if requested_team:
                team = teams[requested_team]
                if team.capacity is not None:
                    team_count_cursor = await connection.execute(
                        """
                        SELECT COUNT(*) FROM event_participants
                        WHERE event_id = ? AND signup_status = 'registered'
                          AND team_key = ? AND user_id != ?
                        """,
                        (event_id, requested_team, user_id),
                    )
                    team_count = int((await team_count_cursor.fetchone())[0])
                    await team_count_cursor.close()
                    team_available = team_count < team.capacity
            if existing_registered:
                signup_status = "registered"
                if existing and existing.team_assignment_source == "manual":
                    team_key = existing.team_key
                    assignment_source = "manual"
                elif requested_team and team_available:
                    team_key = requested_team
                    assignment_source = "preference"
                elif requested_team:
                    # A preference update must not silently evict an already
                    # registered member merely because the requested team is full.
                    team_key = existing.team_key if existing else ""
                    assignment_source = existing.team_assignment_source if existing else ""
                else:
                    team_key = ""
                    assignment_source = ""
            elif global_available and team_available:
                signup_status = "registered"
                team_key = requested_team
                assignment_source = "preference" if requested_team else ""
            elif event.allow_waitlist:
                signup_status = "waitlisted"
                team_key = ""
                assignment_source = ""
            else:
                raise ValueError("event capacity reached")
            registered_at = existing.registered_at if existing else timestamp
            await connection.execute(
                """
                INSERT INTO event_participants(
                    event_id, user_id, nick_snapshot, signup_status, preference,
                    team_key, team_assignment_source, role_preference, note,
                    registered_by_user_id, registered_at, updated_at,
                    checked_in_at, attendance_status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'unknown')
                ON CONFLICT(event_id, user_id) DO UPDATE SET
                    nick_snapshot = excluded.nick_snapshot,
                    signup_status = excluded.signup_status,
                    preference = excluded.preference,
                    team_key = excluded.team_key,
                    team_assignment_source = excluded.team_assignment_source,
                    role_preference = excluded.role_preference,
                    note = excluded.note,
                    registered_by_user_id = excluded.registered_by_user_id,
                    updated_at = excluded.updated_at,
                    checked_in_at = NULL,
                    attendance_status = 'unknown'
                """,
                (
                    event_id,
                    user_id,
                    nick[:80],
                    signup_status,
                    preference[:40],
                    team_key,
                    assignment_source,
                    role_preference[:40],
                    note[:200],
                    registered_by_user_id,
                    registered_at,
                    timestamp,
                ),
            )
            selected = await connection.execute(
                _EVENT_PARTICIPANT_SELECT + " WHERE event_id = ? AND user_id = ?",
                (event_id, user_id),
            )
            row = await selected.fetchone()
            await selected.close()
        if row is None:
            raise RuntimeError("participant could not be read back")
        return EventRegistrationResult(_event_participant_from_row(row), changed=True)

    async def cancel_event_participation(
        self,
        group_id: int,
        event_id: int,
        user_id: int,
        *,
        leave: bool = False,
        note: str = "",
        now: float | None = None,
    ) -> EventRegistrationResult | None:
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            event_cursor = await connection.execute(
                _EVENT_SELECT + " WHERE group_id = ? AND id = ?", (group_id, event_id)
            )
            event_row = await event_cursor.fetchone()
            await event_cursor.close()
            if event_row is None:
                return None
            event = _event_from_row(event_row)
            participant_cursor = await connection.execute(
                _EVENT_PARTICIPANT_SELECT + " WHERE event_id = ? AND user_id = ?",
                (event_id, user_id),
            )
            participant_row = await participant_cursor.fetchone()
            await participant_cursor.close()
            if participant_row is None:
                return None
            participant = _event_participant_from_row(participant_row)
            if participant.signup_status not in {"registered", "waitlisted"}:
                return EventRegistrationResult(participant, changed=False)
            new_status = "leave" if leave else "cancelled"
            attendance = "excused" if leave else "unknown"
            await connection.execute(
                """
                UPDATE event_participants
                SET signup_status = ?, attendance_status = ?, team_key = '',
                    team_assignment_source = '', note = ?, updated_at = ?
                WHERE event_id = ? AND user_id = ?
                """,
                (new_status, attendance, note[:200], timestamp, event_id, user_id),
            )
            await connection.execute(
                "DELETE FROM event_team_drafts WHERE event_id = ? AND user_id = ?",
                (event_id, user_id),
            )
            selected = await connection.execute(
                _EVENT_PARTICIPANT_SELECT + " WHERE event_id = ? AND user_id = ?",
                (event_id, user_id),
            )
            row = await selected.fetchone()
            await selected.close()
            promoted = None
            if participant.signup_status == "registered":
                promoted = await self._promote_waitlisted_in_connection(connection, event, now=timestamp)
        if row is None:
            return None
        return EventRegistrationResult(_event_participant_from_row(row), changed=True, promoted=promoted)

    async def assign_event_team(
        self,
        group_id: int,
        event_id: int,
        user_id: int,
        team_key: str,
        *,
        source: str = "manual",
        now: float | None = None,
    ) -> EventParticipant | None:
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            team_cursor = await connection.execute(
                """
                SELECT t.capacity FROM event_teams t
                JOIN community_events e ON e.id = t.event_id
                WHERE t.event_id = ? AND t.team_key = ? AND e.group_id = ?
                """,
                (event_id, team_key, group_id),
            )
            team_row = await team_cursor.fetchone()
            await team_cursor.close()
            if team_row is None:
                raise ValueError("team not found")
            capacity = int(team_row[0]) if team_row[0] is not None else None
            if capacity is not None:
                count_cursor = await connection.execute(
                    """
                    SELECT COUNT(*) FROM event_participants
                    WHERE event_id = ? AND signup_status = 'registered'
                      AND team_key = ? AND user_id != ?
                    """,
                    (event_id, team_key, user_id),
                )
                current_count = int((await count_cursor.fetchone())[0])
                await count_cursor.close()
                if current_count >= capacity:
                    raise ValueError("team capacity reached")
            updated = await connection.execute(
                """
                UPDATE event_participants
                SET team_key = ?, team_assignment_source = ?, updated_at = ?
                WHERE event_id = ? AND user_id = ? AND signup_status = 'registered'
                """,
                (team_key, source[:20], timestamp, event_id, user_id),
            )
            if updated.rowcount != 1:
                return None
            await connection.execute(
                "DELETE FROM event_team_drafts WHERE event_id = ? AND user_id = ?",
                (event_id, user_id),
            )
            config_cursor = await connection.execute(
                "SELECT team_config_json FROM community_events WHERE id = ?", (event_id,)
            )
            config_row = await config_cursor.fetchone()
            await config_cursor.close()
            config = json.loads(config_row[0] or "{}") if config_row else {}
            if not isinstance(config, dict):
                config = {}
            config["teams_confirmed"] = False
            await connection.execute(
                "UPDATE community_events SET team_config_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(config, ensure_ascii=False, separators=(",", ":")), timestamp, event_id),
            )
            selected = await connection.execute(
                _EVENT_PARTICIPANT_SELECT + " WHERE event_id = ? AND user_id = ?",
                (event_id, user_id),
            )
            row = await selected.fetchone()
            await selected.close()
        return _event_participant_from_row(row) if row else None

    async def check_in_event_participant(
        self,
        group_id: int,
        event_id: int,
        user_id: int,
        *,
        attendance_status: str,
        now: float | None = None,
    ) -> EventParticipant | None:
        if attendance_status not in {"present", "late"}:
            raise ValueError("invalid attendance status")
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            updated = await connection.execute(
                """
                UPDATE event_participants
                SET checked_in_at = ?, attendance_status = ?, updated_at = ?
                WHERE event_id = ? AND user_id = ? AND signup_status = 'registered'
                  AND EXISTS (SELECT 1 FROM community_events e
                              WHERE e.id = event_participants.event_id AND e.group_id = ?)
                """,
                (timestamp, attendance_status, timestamp, event_id, user_id, group_id),
            )
            if updated.rowcount != 1:
                return None
            selected = await connection.execute(
                _EVENT_PARTICIPANT_SELECT + " WHERE event_id = ? AND user_id = ?",
                (event_id, user_id),
            )
            row = await selected.fetchone()
            await selected.close()
        return _event_participant_from_row(row) if row else None

    async def close_event_attendance(self, group_id: int, event_id: int, *, now: float | None = None) -> int:
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            updated = await connection.execute(
                """
                UPDATE event_participants
                SET attendance_status = 'absent', updated_at = ?
                WHERE event_id = ? AND signup_status = 'registered'
                  AND attendance_status = 'unknown'
                  AND EXISTS (SELECT 1 FROM community_events e
                              WHERE e.id = event_participants.event_id AND e.group_id = ?)
                """,
                (timestamp, event_id, group_id),
            )
            return max(0, updated.rowcount)

    async def cancel_jobs_by_prefix(self, group_id: int, prefix: str, *, now: float | None = None) -> int:
        timestamp = time() if now is None else now
        escaped = _escape_like(prefix)
        async with db.transaction(immediate=True) as connection:
            updated = await connection.execute(
                """
                UPDATE community_jobs
                SET status = 'cancelled', lease_owner = '', lease_until = NULL, updated_at = ?
                WHERE group_id = ? AND dedupe_key LIKE ? ESCAPE '\\'
                  AND status IN ('pending', 'failed')
                """,
                (timestamp, group_id, escaped + "%"),
            )
            return max(0, updated.rowcount)

    async def list_context_events(
        self,
        group_id: int,
        *,
        now: float,
        purpose: str,
        limit: int = 3,
    ) -> list[CommunityEvent]:
        bounded = max(1, min(limit, 10))
        if purpose == "signup":
            rows = await db.fetch_all(
                _EVENT_SELECT
                + " WHERE group_id = ? AND status = 'open' "
                + "AND (registration_deadline IS NULL OR registration_deadline >= ?) "
                + "AND start_at > ? ORDER BY start_at, id LIMIT ?",
                (group_id, now, now, bounded),
            )
        elif purpose == "checkin":
            rows = await db.fetch_all(
                _EVENT_SELECT
                + " WHERE group_id = ? AND status IN ('open','closed','running') "
                + "AND start_at <= ? AND COALESCE(end_at, start_at + 14400) >= ? "
                + "ORDER BY start_at DESC, id DESC LIMIT ?",
                (group_id, now + 1800, now, bounded),
            )
        else:
            rows = await db.fetch_all(
                _EVENT_SELECT
                + " WHERE group_id = ? AND status IN ('draft','open','closed','running') "
                + "ORDER BY start_at, id LIMIT ?",
                (group_id, bounded),
            )
        return [_event_from_row(row) for row in rows]

    async def event_counts(self, group_id: int, event_id: int) -> dict[str, int]:
        rows = await db.fetch_all(
            """
            SELECT p.signup_status, COUNT(*)
            FROM event_participants p
            JOIN community_events e ON e.id = p.event_id
            WHERE e.group_id = ? AND p.event_id = ?
            GROUP BY p.signup_status
            """,
            (group_id, event_id),
        )
        return {str(row[0]): int(row[1]) for row in rows}

    async def save_event_team_draft(
        self,
        group_id: int,
        event_id: int,
        assignments: dict[int, str],
        *,
        now: float | None = None,
    ) -> list[EventTeamDraft]:
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            event_cursor = await connection.execute(
                "SELECT status, team_config_json FROM community_events WHERE group_id = ? AND id = ?",
                (group_id, event_id),
            )
            event_row = await event_cursor.fetchone()
            await event_cursor.close()
            if event_row is None or str(event_row[0]) in {"completed", "cancelled"}:
                raise ValueError("event not available")
            teams_cursor = await connection.execute(
                "SELECT team_key, capacity FROM event_teams WHERE event_id = ?", (event_id,)
            )
            teams = {
                str(row[0]): (int(row[1]) if row[1] is not None else None)
                for row in await teams_cursor.fetchall()
            }
            await teams_cursor.close()
            if not teams:
                raise ValueError("event has no teams")
            participant_cursor = await connection.execute(
                """
                SELECT user_id, team_key, team_assignment_source
                FROM event_participants
                WHERE event_id = ? AND signup_status = 'registered'
                """,
                (event_id,),
            )
            participant_rows = await participant_cursor.fetchall()
            await participant_cursor.close()
            registered = {int(row[0]) for row in participant_rows}
            counts = {key: 0 for key in teams}
            for row in participant_rows:
                if str(row[2]) == "manual" and str(row[1]) in counts:
                    counts[str(row[1])] += 1
            for user_id, team_key in assignments.items():
                if user_id not in registered:
                    raise ValueError("draft contains unavailable participant")
                if team_key not in teams:
                    raise ValueError("draft contains unknown team")
                counts[team_key] += 1
            for team_key, count in counts.items():
                capacity = teams[team_key]
                if capacity is not None and count > capacity:
                    raise ValueError("draft exceeds team capacity")
            await connection.execute("DELETE FROM event_team_drafts WHERE event_id = ?", (event_id,))
            for user_id, team_key in assignments.items():
                await connection.execute(
                    """
                    INSERT INTO event_team_drafts(event_id, user_id, team_key, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (event_id, user_id, team_key, timestamp),
                )
            config = json.loads(event_row[1] or "{}")
            if not isinstance(config, dict):
                config = {}
            config["teams_confirmed"] = False
            await connection.execute(
                "UPDATE community_events SET team_config_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(config, ensure_ascii=False, separators=(",", ":")), timestamp, event_id),
            )
            rows_cursor = await connection.execute(
                _EVENT_TEAM_DRAFT_SELECT + " WHERE event_id = ? ORDER BY user_id",
                (event_id,),
            )
            rows = await rows_cursor.fetchall()
            await rows_cursor.close()
        return [_event_team_draft_from_row(row) for row in rows]

    async def list_event_team_draft(self, group_id: int, event_id: int) -> list[EventTeamDraft]:
        rows = await db.fetch_all(
            _EVENT_TEAM_DRAFT_SELECT
            + " WHERE event_id = ? AND EXISTS ("
            + "SELECT 1 FROM community_events e WHERE e.id = event_team_drafts.event_id "
            + "AND e.group_id = ?) ORDER BY user_id",
            (event_id, group_id),
        )
        return [_event_team_draft_from_row(row) for row in rows]

    async def confirm_event_team_draft(
        self, group_id: int, event_id: int, *, now: float | None = None
    ) -> CommunityEvent | None:
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            event_cursor = await connection.execute(
                "SELECT status, team_config_json FROM community_events WHERE group_id = ? AND id = ?",
                (group_id, event_id),
            )
            event_row = await event_cursor.fetchone()
            await event_cursor.close()
            if event_row is None or str(event_row[0]) in {"completed", "cancelled"}:
                return None
            draft_cursor = await connection.execute(
                "SELECT user_id, team_key FROM event_team_drafts WHERE event_id = ?",
                (event_id,),
            )
            draft_rows = await draft_cursor.fetchall()
            await draft_cursor.close()
            if not draft_rows:
                return None

            teams_cursor = await connection.execute(
                "SELECT team_key, capacity FROM event_teams WHERE event_id = ?",
                (event_id,),
            )
            teams = {
                str(row[0]): (int(row[1]) if row[1] is not None else None)
                for row in await teams_cursor.fetchall()
            }
            await teams_cursor.close()
            if not teams:
                raise ValueError("event has no teams")

            participants_cursor = await connection.execute(
                """
                SELECT user_id, signup_status, team_key, team_assignment_source
                FROM event_participants WHERE event_id = ?
                """,
                (event_id,),
            )
            participant_rows = await participants_cursor.fetchall()
            await participants_cursor.close()
            participants = {
                int(row[0]): {
                    "status": str(row[1]),
                    "team_key": str(row[2]),
                    "source": str(row[3]),
                }
                for row in participant_rows
            }

            counts = {team_key: 0 for team_key in teams}
            for participant in participants.values():
                if (
                    participant["status"] == "registered"
                    and participant["source"] == "manual"
                    and participant["team_key"] in counts
                ):
                    counts[participant["team_key"]] += 1
            for user_id_raw, team_key_raw in draft_rows:
                user_id = int(user_id_raw)
                team_key = str(team_key_raw)
                participant = participants.get(user_id)
                if (
                    participant is None
                    or participant["status"] != "registered"
                    or participant["source"] == "manual"
                ):
                    raise ValueError("draft participant changed before confirmation")
                if team_key not in teams:
                    raise ValueError("draft contains unknown team")
                counts[team_key] += 1
            for team_key, count in counts.items():
                capacity = teams[team_key]
                if capacity is not None and count > capacity:
                    raise ValueError("draft exceeds team capacity")

            await connection.execute(
                """
                UPDATE event_participants
                SET team_key = '', team_assignment_source = '', updated_at = ?
                WHERE event_id = ? AND team_assignment_source = 'auto'
                """,
                (timestamp, event_id),
            )
            for row in draft_rows:
                updated = await connection.execute(
                    """
                    UPDATE event_participants
                    SET team_key = ?, team_assignment_source = 'auto', updated_at = ?
                    WHERE event_id = ? AND user_id = ? AND signup_status = 'registered'
                      AND team_assignment_source != 'manual'
                    """,
                    (str(row[1]), timestamp, event_id, int(row[0])),
                )
                if updated.rowcount != 1:
                    raise ValueError("draft participant changed before confirmation")
            await connection.execute("DELETE FROM event_team_drafts WHERE event_id = ?", (event_id,))
            config = json.loads(event_row[1] or "{}")
            if not isinstance(config, dict):
                config = {}
            config["teams_confirmed"] = True
            await connection.execute(
                "UPDATE community_events SET team_config_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(config, ensure_ascii=False, separators=(",", ":")), timestamp, event_id),
            )
            selected = await connection.execute(
                _EVENT_SELECT + " WHERE group_id = ? AND id = ?", (group_id, event_id)
            )
            selected_row = await selected.fetchone()
            await selected.close()
        return _event_from_row(selected_row) if selected_row else None

    async def cancel_event_jobs(self, group_id: int, event_id: int, *, now: float | None = None) -> int:
        return await self.cancel_jobs_by_prefix(group_id, f"event:{event_id}:", now=now)

    async def report_event_facts(
        self,
        group_id: int,
        period_start: float,
        period_end: float,
        *,
        upcoming_limit: int = 5,
    ) -> dict[str, list[dict[str, Any]]]:
        period_rows = await db.fetch_all(
            """
            SELECT e.id, e.title, e.status, e.start_at, e.result_text,
                   SUM(CASE WHEN p.signup_status = 'registered' THEN 1 ELSE 0 END),
                   SUM(CASE WHEN p.attendance_status IN ('present','late') THEN 1 ELSE 0 END)
            FROM community_events e
            LEFT JOIN event_participants p ON p.event_id = e.id
            WHERE e.group_id = ? AND e.status != 'cancelled'
              AND e.start_at >= ? AND e.start_at <= ?
            GROUP BY e.id ORDER BY e.start_at, e.id
            """,
            (group_id, period_start, period_end),
        )
        upcoming_rows = await db.fetch_all(
            """
            SELECT e.id, e.title, e.status, e.start_at,
                   SUM(CASE WHEN p.signup_status = 'registered' THEN 1 ELSE 0 END)
            FROM community_events e
            LEFT JOIN event_participants p ON p.event_id = e.id
            WHERE e.group_id = ? AND e.status IN ('open','closed','running')
              AND e.start_at > ?
            GROUP BY e.id ORDER BY e.start_at, e.id LIMIT ?
            """,
            (group_id, period_end, max(0, min(upcoming_limit, 20))),
        )
        return {
            "period": [
                {
                    "id": int(row[0]),
                    "title": str(row[1]),
                    "status": str(row[2]),
                    "start_at": float(row[3]),
                    "result": str(row[4]),
                    "registered_count": int(row[5] or 0),
                    "attendance_count": int(row[6] or 0),
                }
                for row in period_rows
            ],
            "upcoming": [
                {
                    "id": int(row[0]),
                    "title": str(row[1]),
                    "status": str(row[2]),
                    "start_at": float(row[3]),
                    "registered_count": int(row[4] or 0),
                }
                for row in upcoming_rows
            ],
        }

    async def export_user_event_data(self, group_id: int, user_id: int) -> list[dict[str, Any]]:
        rows = await db.fetch_all(
            """
            SELECT e.id, e.title, e.status, e.start_at, p.signup_status,
                   p.preference, p.team_key, p.attendance_status, p.registered_at,
                   p.checked_in_at
            FROM event_participants p
            JOIN community_events e ON e.id = p.event_id
            WHERE e.group_id = ? AND p.user_id = ?
            ORDER BY e.start_at, e.id
            """,
            (group_id, user_id),
        )
        return [
            {
                "event_id": int(row[0]),
                "title": str(row[1]),
                "event_status": str(row[2]),
                "start_at": float(row[3]),
                "signup_status": str(row[4]),
                "preference": str(row[5]),
                "team_key": str(row[6]),
                "attendance_status": str(row[7]),
                "registered_at": float(row[8]),
                "checked_in_at": float(row[9]) if row[9] is not None else None,
            }
            for row in rows
        ]
