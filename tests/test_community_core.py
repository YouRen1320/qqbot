"""Integration coverage for the shared SQLite community foundation."""

from __future__ import annotations

from contextlib import asynccontextmanager

import aiosqlite
import pytest

from qqbot_app.community.audit import AuditService
from qqbot_app.community.jobs import clear_handlers_for_testing
from qqbot_app.community.migrations import (
    CORE_STATEMENTS,
    MIGRATION_TABLE_SQL,
    MIGRATIONS,
    current_version,
    run_migrations,
)
from qqbot_app.community.privacy import PrivacyService
from qqbot_app.community.repository import CommunityRepository
from qqbot_app.community.scheduler import CommunityScheduler
from qqbot_app.plugin import db


@asynccontextmanager
async def community_database(tmp_path):
    """Temporarily point the application singleton at an isolated test database."""
    original_db = db._db
    original_path = db.DB_PATH
    original_persist = db._PERSIST_HISTORY
    if original_db is not None:
        await db.close()
    db.DB_PATH = str(tmp_path / "community.db")
    db._PERSIST_HISTORY = False
    try:
        await db.init()
        yield
    finally:
        await db.close()
        db._db = original_db
        db.DB_PATH = original_path
        db._PERSIST_HISTORY = original_persist


@pytest.mark.asyncio
async def test_migration_is_transactional_idempotent_and_preserves_data(tmp_path):
    async with community_database(tmp_path):
        expected_versions = tuple(item.version for item in MIGRATIONS)
        assert await run_migrations(now=100.0) == expected_versions
        repository = CommunityRepository()
        first = await repository.set_privacy(10001, 20001, {"allow_public_quotes": False}, now=101.0)
        assert first.allow_public_quotes is False

        assert await run_migrations(now=200.0) == ()
        assert await current_version() == expected_versions[-1]
        preserved = await repository.get_privacy(10001, 20001)
        assert preserved.allow_public_quotes is False

        foreign_keys = await db.fetch_one("PRAGMA foreign_keys")
        assert foreign_keys is not None and int(foreign_keys[0]) == 1
        tables = {
            str(row[0]) for row in await db.fetch_all("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert {
            "community_schema_migrations",
            "community_audit_log",
            "community_user_privacy",
            "community_jobs",
            "community_job_runs",
            "group_highlights",
            "highlight_votes",
            "highlight_removal_requests",
            "report_message_buffer",
            "report_daily_metrics",
            "report_daily_participants",
            "report_ingested_messages",
            "group_reports",
            "report_ai_usage",
            "community_events",
            "event_teams",
            "event_participants",
            "event_reminder_rules",
            "event_team_drafts",
            "report_publication_claims",
            "community_domain_events",
            "community_domain_event_consumers",
            "polls",
            "poll_options",
            "poll_votes",
            "achievement_definitions",
            "achievement_daily_progress",
            "user_achievement_progress",
            "user_achievements",
            "group_seasons",
            "group_pet_state",
            "group_xp_ledger",
            "knowledge_items",
            "time_capsules",
            "game_sessions",
            "game_players",
            "game_moves",
            "community_delivery_claims",
            "community_group_preferences",
        } <= tables


@pytest.mark.asyncio
async def test_shared_database_online_backup_contains_committed_community_data(tmp_path):
    async with community_database(tmp_path):
        await run_migrations()
        await CommunityRepository().set_privacy(10001, 20001, {"allow_highlights": False}, now=100.0)
        backup_path = tmp_path / "backups" / "community.db.bak"
        await db.backup_to(backup_path)

        backup = await aiosqlite.connect(backup_path)
        try:
            cursor = await backup.execute(
                "SELECT allow_highlights FROM community_user_privacy WHERE group_id = ? AND user_id = ?",
                (10001, 20001),
            )
            row = await cursor.fetchone()
            await cursor.close()
        finally:
            await backup.close()
        assert row is not None and int(row[0]) == 0


@pytest.mark.asyncio
async def test_existing_core_database_upgrades_to_highlights_without_data_loss(tmp_path):
    async with community_database(tmp_path):
        async with db.transaction(immediate=True) as connection:
            await connection.execute(MIGRATION_TABLE_SQL)
            for statement in CORE_STATEMENTS:
                await connection.execute(statement)
            await connection.execute(
                "INSERT INTO community_schema_migrations(version, name, applied_at) "
                "VALUES (1, 'community_core', 100)"
            )
            await connection.execute(
                """
                INSERT INTO community_user_privacy(
                    group_id, user_id, allow_highlights, updated_at
                ) VALUES (10001, 20001, 0, 100)
                """
            )

        expected_versions = tuple(item.version for item in MIGRATIONS if item.version > 1)
        assert await run_migrations(now=200.0) == expected_versions
        preserved = await CommunityRepository().get_privacy(10001, 20001)
        assert preserved.allow_highlights is False
        assert await current_version() == MIGRATIONS[-1].version


@pytest.mark.asyncio
async def test_privacy_is_group_scoped_cached_audited_and_exportable(tmp_path):
    async with community_database(tmp_path):
        await run_migrations()
        repository = CommunityRepository()
        audit = AuditService(repository)
        privacy = PrivacyService(repository, audit)

        changed = await privacy.update(
            10001,
            20001,
            {"include_in_reports": False, "allow_public_quotes": False},
            now=100.0,
        )
        assert changed.include_in_reports is False
        assert await privacy.can_quote_publicly(10001, 20001) is False
        assert await privacy.can_quote_publicly(10002, 20001) is True

        exported = await privacy.export_user_data(10001, 20001)
        assert exported["privacy"]["allow_public_quotes"] is False
        assert exported["highlights"] == []
        assert "audit" not in exported

        hooks: list[tuple[int, int]] = []

        async def clear_hook(group_id: int, user_id: int) -> None:
            hooks.append((group_id, user_id))

        privacy.register_clear_hook(clear_hook)
        await privacy.clear_derived_profile(10001, 20001)
        assert hooks == [(10001, 20001)]

        rows = await repository.recent_audit(10001)
        assert [row["action"] for row in rows] == [
            "privacy.derived_profile_cleared",
            "privacy.updated",
        ]
        assert rows[-1]["details"] == {"field_count": 2}
        assert await repository.recent_audit(10002) == []


@pytest.mark.asyncio
async def test_audit_service_drops_sensitive_details(tmp_path):
    async with community_database(tmp_path):
        await run_migrations()
        repository = CommunityRepository()
        audit = AuditService(repository)
        await audit.record(
            10001,
            20001,
            "example",
            details={
                "message_content": "private words",
                "access_token": "secret",
                "privacy_choice": False,
                "count": 3,
                "provider": "example-provider",
                "nested": {"unsafe": True},
            },
        )
        row = (await repository.recent_audit(10001))[0]
        assert row["details"] == {"count": 3, "provider": "example-provider"}


@pytest.mark.asyncio
async def test_jobs_are_deduplicated_leased_recovered_and_retried(tmp_path):
    async with community_database(tmp_path):
        await run_migrations()
        repository = CommunityRepository()
        first = await repository.schedule_job(
            10001, "report.publish", "report:10001:2026-08-14", {"kind": "daily"}, 100.0
        )
        duplicate = await repository.schedule_job(
            10001, "report.publish", "report:10001:2026-08-14", {"kind": "ignored"}, 100.0
        )
        assert duplicate.id == first.id
        assert duplicate.payload == {"kind": "daily"}

        worker_one = await repository.claim_due("worker-one", now=100.0, lease_seconds=30, limit=20)
        worker_two = await repository.claim_due("worker-two", now=100.0, lease_seconds=30, limit=20)
        assert [job.id for job in worker_one] == [first.id]
        assert worker_two == []

        recovered = await repository.claim_due("worker-two", now=131.0, lease_seconds=30, limit=20)
        assert [job.id for job in recovered] == [first.id]
        assert recovered[0].attempt_count == 2
        status = await repository.fail_job(
            first.id,
            "worker-two",
            now=131.0,
            retryable=True,
            error_type="TemporaryProviderError: details omitted",
        )
        assert status == "pending"

        assert await repository.claim_due("worker-three", now=250.9, lease_seconds=30, limit=20) == []
        third = await repository.claim_due("worker-three", now=251.0, lease_seconds=30, limit=20)
        assert [job.id for job in third] == [first.id]
        assert await repository.complete_job(first.id, "wrong-worker", now=252.0) is False
        assert await repository.complete_job(first.id, "worker-three", now=252.0) is True
        assert (await repository.status_counts(10001))["done"] == 1


@pytest.mark.asyncio
async def test_scheduler_fails_closed_for_unknown_job_handler(tmp_path):
    async with community_database(tmp_path):
        await run_migrations()
        clear_handlers_for_testing()
        repository = CommunityRepository()
        job = await repository.schedule_job(10001, "missing.handler", "missing:1", {}, 100.0, max_attempts=5)
        scheduler = CommunityScheduler(repository)
        scheduler._bot = object()
        scheduler._worker_id = "test-worker"
        assert await scheduler.run_once(now=100.0) == 1
        failed = await repository.list_failed_jobs(10001)
        assert [item.id for item in failed] == [job.id]
        assert failed[0].last_error == "handler_not_registered"


@pytest.mark.asyncio
async def test_privacy_rejects_unknown_fields(tmp_path):
    async with community_database(tmp_path):
        await run_migrations()
        with pytest.raises(ValueError, match="unsupported privacy fields"):
            await CommunityRepository().set_privacy(10001, 20001, {"raw_messages": True})
