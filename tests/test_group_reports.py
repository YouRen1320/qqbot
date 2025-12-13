"""Release 1 privacy-safe report generation and publication coverage."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from test_community_core import community_database

from qqbot_app.community import reports as reports_module
from qqbot_app.community.audit import AuditService
from qqbot_app.community.migrations import run_migrations
from qqbot_app.community.models import HighlightSource, ReportMessage
from qqbot_app.community.privacy import PrivacyService
from qqbot_app.community.reports import ReportService, period_for_today, validate_model_report
from qqbot_app.community.repository import CommunityRepository
from qqbot_app.config import get_settings
from qqbot_app.plugin import db


def report_settings():
    base = get_settings().community
    features = replace(
        base.features,
        enabled=True,
        privacy_center=True,
        highlights=True,
        group_reports=True,
        event_center=True,
    )
    return replace(
        base,
        features=features,
        report_max_messages_per_day=20,
        report_max_public_quotes=3,
        report_max_ai_calls_per_group_day=2,
        report_include_quotes=True,
    )


async def make_service(monkeypatch, *, event_facts=None):
    settings = report_settings()
    monkeypatch.setattr(reports_module, "get_community_settings", lambda: settings)
    await run_migrations()
    repository = CommunityRepository()
    audit = AuditService(repository)
    privacy = PrivacyService(repository, audit)
    return (
        repository,
        privacy,
        ReportService(
            repository,
            privacy,
            audit,
            event_facts=event_facts,
        ),
    )


@pytest.mark.asyncio
async def test_report_generation_refuses_when_feature_is_disabled(tmp_path, monkeypatch):
    async with community_database(tmp_path):
        await run_migrations()
        base = get_settings().community
        disabled = replace(
            base,
            features=replace(base.features, enabled=True, privacy_center=True, group_reports=False),
        )
        monkeypatch.setattr(reports_module, "get_community_settings", lambda: disabled)
        repository = CommunityRepository()
        audit = AuditService(repository)
        service = ReportService(repository, PrivacyService(repository, audit), audit)
        start, end = period_for_today(1_765_000_000.0, "Asia/Shanghai")
        with pytest.raises(ValueError, match="disabled"):
            await service.generate(10001, "daily", start, end, now=end)


@pytest.mark.asyncio
async def test_report_capture_is_deduplicated_bounded_and_privacy_aware(tmp_path, monkeypatch):
    async with community_database(tmp_path):
        repository, privacy, service = await make_service(monkeypatch)
        start, end = period_for_today(1_765_000_000.0, "Asia/Shanghai")

        assert await service.capture(
            ReportMessage(10001, 1, 20001, "甲", "今晚打王者", created_at=start + 100)
        )
        assert not await service.capture(
            ReportMessage(10001, 1, 20001, "甲", "重复消息", created_at=start + 101)
        )
        await privacy.update(
            10001,
            20002,
            {"allow_public_quotes": False},
            now=start + 102,
        )
        assert await service.capture(
            ReportMessage(10001, 2, 20002, "乙", "周六参加要塞", created_at=start + 200)
        )
        await privacy.update(
            10001,
            20003,
            {"include_in_reports": False},
            now=start + 202,
        )
        assert not await service.capture(
            ReportMessage(10001, 3, 20003, "丙", "不应采集", created_at=start + 300)
        )

        facts = await repository.report_period_facts(
            10001,
            start,
            end,
            start_local_date="2025-12-05",
            end_local_date="2025-12-05",
        )
        # Use the actual local date from the sample timestamps instead of relying on the
        # human-readable epoch above.
        if facts["message_count"] == 0:
            from datetime import datetime
            from zoneinfo import ZoneInfo

            date = datetime.fromtimestamp(start + 100, ZoneInfo("Asia/Shanghai")).date().isoformat()
            facts = await repository.report_period_facts(
                10001,
                start,
                end,
                start_local_date=date,
                end_local_date=date,
            )
        assert facts["message_count"] == 2
        assert facts["participant_count"] == 2
        quotes = await repository.report_quotes(10001, start, end, limit=3)
        assert quotes == [{"user_id": 20001, "nick": "甲", "text": "今晚打王者"}]
        assert len(await repository.report_samples(10001, start, end)) == 2


@pytest.mark.asyncio
async def test_report_prefers_published_highlights_and_includes_event_facts(tmp_path, monkeypatch):
    async with community_database(tmp_path):

        async def event_facts(group_id: int, period_start: float, period_end: float):
            assert group_id == 10001
            return {
                "period": [
                    {
                        "id": 12,
                        "title": "周六要塞",
                        "status": "completed",
                        "start_at": period_start + 100,
                        "result": "火要塞拿下",
                        "registered_count": 24,
                        "attendance_count": 22,
                    }
                ],
                "upcoming": [
                    {
                        "id": 13,
                        "title": "周三天地",
                        "status": "open",
                        "start_at": period_end + 3600,
                        "registered_count": 18,
                    }
                ],
            }

        repository, _privacy, service = await make_service(monkeypatch, event_facts=event_facts)
        start, end = period_for_today(1_765_000_000.0, "Asia/Shanghai")
        await service.capture(ReportMessage(10001, 11, 20001, "甲", "我就打一把", created_at=start + 100))
        source = HighlightSource(
            message_id=11,
            user_id=20001,
            nick="甲",
            text="我就打一把",
            sent_at=start + 100,
        )
        highlight, _ = await repository.create_highlight(
            10001,
            source,
            20002,
            category="funny",
            title="经典睡觉宣言",
            max_per_day=20,
            day_start=start,
            day_end=end,
            now=start + 110,
        )
        published, published_now = await repository.publish_highlight_direct(
            10001, highlight.id, now=start + 120
        )
        assert published is not None and published_now is True

        report = await service.generate(10001, "daily", start, end, llm=None, now=end)
        assert report.facts["highlights"][0]["id"] == highlight.id
        assert report.facts["events"][0]["title"] == "周六要塞"
        assert report.facts["todos"][0].endswith("周三天地（已报名 18 人）")
        assert "名场面" in report.content_text
        assert "火要塞拿下" in report.content_text
        assert "下一步提醒" in report.content_text


@pytest.mark.asyncio
async def test_invalid_model_facts_fall_back_to_deterministic_report(tmp_path, monkeypatch):
    async with community_database(tmp_path):
        _repository, _privacy, service = await make_service(monkeypatch)
        start, end = period_for_today(1_765_000_000.0, "Asia/Shanghai")
        await service.capture(ReportMessage(10001, 21, 20001, "甲", "部署问题解决了", created_at=start + 100))
        calls = 0

        async def hallucinating_llm(_messages, _group_id):
            nonlocal calls
            calls += 1
            return json.dumps(
                {
                    "headline": "今日 999 条消息",
                    "overview": "一共有 999 人参加",
                    "message_count": 999,
                    "participant_count": 999,
                    "peak_window": "",
                    "quotes": [{"nick": "不存在", "text": "编造内容"}],
                },
                ensure_ascii=False,
            )

        report = await service.generate(
            10001,
            "daily",
            start,
            end,
            llm=hallucinating_llm,
            now=end,
        )
        assert calls == 2
        assert report.ai_calls == 2
        assert report.ai_model == ""
        assert report.facts["message_count"] == 1
        assert "本期共 1 条有效消息" in report.content_text
        assert "999" not in report.content_text
        assert "编造内容" not in report.content_text


@pytest.mark.asyncio
async def test_provider_exception_falls_back_to_deterministic_report(tmp_path, monkeypatch):
    async with community_database(tmp_path):
        _repository, _privacy, service = await make_service(monkeypatch)
        start, end = period_for_today(1_765_000_000.0, "Asia/Shanghai")
        await service.capture(ReportMessage(10001, 31, 20001, "甲", "活动准备好了", created_at=start + 100))
        calls = 0

        async def unavailable_llm(_messages, _group_id):
            nonlocal calls
            calls += 1
            raise RuntimeError("provider unavailable")

        report = await service.generate(
            10001,
            "daily",
            start,
            end,
            llm=unavailable_llm,
            now=end,
        )
        assert calls == 2
        assert report.ai_calls == 2
        assert report.ai_model == ""
        assert "本期共 1 条有效消息" in report.content_text


def test_model_report_validation_rejects_altered_quotes_and_numbers():
    facts = {
        "message_count": 2,
        "participant_count": 2,
        "peak_window": "20:00-21:00",
        "quotes": [{"nick": "甲", "text": "原话"}],
    }
    valid = {
        "headline": "今晚群里挺热闹",
        "overview": "大家围绕活动和游戏聊得很集中",
        "message_count": 2,
        "participant_count": 2,
        "peak_window": "20:00-21:00",
        "quotes": [{"nick": "甲", "text": "原话"}],
    }
    assert validate_model_report(valid, facts)
    assert not validate_model_report({**valid, "message_count": 3}, facts)
    assert not validate_model_report({**valid, "quotes": [{"nick": "甲", "text": "被改写"}]}, facts)
    assert not validate_model_report({**valid, "overview": "一共有 2 个人"}, facts)


@pytest.mark.asyncio
async def test_report_publication_claim_is_at_most_once_and_releasable(tmp_path, monkeypatch):
    async with community_database(tmp_path):
        repository, _privacy, service = await make_service(monkeypatch)
        start, end = period_for_today(1_765_000_000.0, "Asia/Shanghai")
        report = await service.generate(10001, "daily", start, end, now=end)
        assert await repository.claim_report_publication(10001, report.id, 20001, now=end + 1)
        assert not await repository.claim_report_publication(10001, report.id, 20002, now=end + 2)
        assert await repository.release_report_publication_claim(10001, report.id)
        assert await repository.claim_report_publication(10001, report.id, 20002, now=end + 3)
        assert await repository.publish_report(10001, report.id, 777, now=end + 4)
        assert not await repository.publish_report(10001, report.id, 778, now=end + 5)
        published = await repository.report_for_period(10001, "daily", start, end, published_only=True)
        assert published is not None
        assert published.publish_message_id == 777


@pytest.mark.asyncio
async def test_report_periodic_jobs_are_deduplicated_and_reactivated(tmp_path, monkeypatch):
    async with community_database(tmp_path):
        repository, _privacy, service = await make_service(monkeypatch)
        now = 1_765_000_000.0
        assert await service.schedule_periodic_jobs((10001,), now=now) == 2
        assert await service.schedule_periodic_jobs((10001,), now=now) == 2
        rows = await db.fetch_all(
            "SELECT id, dedupe_key, status FROM community_jobs WHERE group_id = ? "
            "AND dedupe_key LIKE 'report:%' ORDER BY id",
            (10001,),
        )
        assert len(rows) == 2
        first_id = int(rows[0][0])
        assert await repository.cancel_job(10001, first_id)
        assert await service.schedule_periodic_jobs((10001,), now=now) == 2
        refreshed = await db.fetch_one("SELECT status FROM community_jobs WHERE id = ?", (first_id,))
        assert refreshed is not None and str(refreshed[0]) == "pending"
