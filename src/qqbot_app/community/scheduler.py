"""Single-instance durable community job scheduler with leases and bounded retries."""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from nonebot.log import logger

from .config import get_community_settings
from .jobs import get_handler
from .models import JobResult
from .repository import CommunityRepository


class CommunityScheduler:
    """Poll durable jobs only while a supported bot connection is available."""

    def __init__(self, repository: CommunityRepository):
        self._repository = repository
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._worker_id = ""
        self._bot = None
        self._last_maintenance_date = ""

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self, bot) -> bool:
        if self.running:
            return False
        self._bot = bot
        self._worker_id = f"community:{getattr(bot, 'self_id', 'unknown')}:{uuid.uuid4().hex[:12]}"
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="community-job-scheduler")
        logger.info("community scheduler started")
        return True

    async def stop(self) -> None:
        task = self._task
        if task is None:
            return
        self._stop_event.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        self._task = None
        self._bot = None
        logger.info("community scheduler stopped")

    async def run_once(self, *, now: float | None = None) -> int:
        if self._bot is None:
            return 0
        settings = get_community_settings()
        timestamp = time.time() if now is None else now
        await self._maintenance(timestamp)
        jobs = await self._repository.claim_due(
            self._worker_id,
            now=timestamp,
            lease_seconds=settings.job_lease_seconds,
            limit=settings.job_batch_size,
        )
        for job in jobs:
            handler = get_handler(job.job_type)
            if handler is None:
                await self._repository.fail_job(
                    job.id,
                    self._worker_id,
                    now=timestamp,
                    retryable=False,
                    error_type="handler_not_registered",
                )
                continue
            try:
                result = await handler(job, self._bot)
                if not isinstance(result, JobResult):
                    result = JobResult(False, retryable=False, error_type="invalid_handler_result")
            except Exception as exc:
                logger.warning(
                    f"community job handler failed type={job.job_type} id={job.id} error={type(exc).__name__}"
                )
                result = JobResult(False, retryable=True, error_type=type(exc).__name__)
            if result.success:
                await self._repository.complete_job(job.id, self._worker_id, now=timestamp)
            else:
                await self._repository.fail_job(
                    job.id,
                    self._worker_id,
                    now=timestamp,
                    retryable=result.retryable,
                    error_type=result.error_type,
                )
        return len(jobs)

    async def _maintenance(self, now: float) -> None:
        settings = get_community_settings()
        local_date = datetime.fromtimestamp(now, ZoneInfo(settings.timezone)).date().isoformat()
        if local_date == self._last_maintenance_date:
            return
        cutoff = now - settings.audit_keep_days * 86400
        deleted = await self._repository.prune_audit(cutoff)
        from .runtime import get_extended_repository

        waifu_deleted = await get_extended_repository().prune_waifu_history(
            now - settings.waifu_history_keep_days * 86400
        )
        husbando_deleted = await get_extended_repository().prune_husbando_history(
            now - settings.waifu_history_keep_days * 86400
        )
        theme_deleted = await get_extended_repository().prune_daily_theme_results(
            now - settings.waifu_history_keep_days * 86400
        )
        birthday_deleted = await get_extended_repository().prune_birthday_wishes(now - 400 * 86400)
        report_deleted = 0
        report_scheduled = 0
        if settings.features.group_reports:
            from ..config import get_settings
            from .runtime import get_report_service

            report_service = get_report_service()
            report_deleted = await report_service.cleanup(now=now)
            report_scheduled = await report_service.schedule_periodic_jobs(
                get_settings().enabled_groups, now=now
            )
        self._last_maintenance_date = local_date
        logger.info(
            f"community maintenance complete audit_deleted={deleted} "
            f"waifu_deleted={waifu_deleted} husbando_deleted={husbando_deleted} theme_deleted={theme_deleted} "
            f"birthday_deleted={birthday_deleted} report_deleted={report_deleted} report_jobs={report_scheduled}"
        )

    async def _loop(self) -> None:
        poll_seconds = get_community_settings().job_poll_seconds
        while not self._stop_event.is_set():
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"community scheduler tick failed error={type(exc).__name__}")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=poll_seconds)
            except TimeoutError:
                pass
