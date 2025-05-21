from __future__ import annotations

import time

import pytest

from qqbot_app.plugin import db


@pytest.fixture
async def telemetry_db(tmp_path, monkeypatch):
    await db.close()
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "telemetry.db"))
    monkeypatch.setattr(db, "_PERSIST_HISTORY", False)
    await db.init()
    yield
    await db.close()


@pytest.mark.asyncio
async def test_ai_request_metrics_are_content_free_and_aggregated(telemetry_db):
    rows = (
        ("a", "success", 100, 0, 100),
        ("b", "success", 200, 1, 200),
        ("c", "timeout", 1000, 0, 0),
    )
    for request_id, status, latency_ms, fallback_count, total_tokens in rows:
        await db.log_ai_request(
            request_id=request_id,
            group_id=100000001,
            route_mode="casual",
            requested_profile="default",
            final_profile="default" if status == "success" else "",
            final_model="test-model" if status == "success" else "",
            status=status,
            latency_ms=latency_ms,
            attempt_count=1 + fallback_count,
            fallback_count=fallback_count,
            prompt_tokens=max(0, total_tokens - 20),
            completion_tokens=min(20, total_tokens),
            total_tokens=total_tokens,
            error_type="total_deadline" if status == "timeout" else "",
        )

    metrics = await db.ai_request_metrics(since_ts=time.time() - 60)
    assert metrics["count"] == 3
    assert metrics["success_rate"] == pytest.approx(2 / 3)
    assert metrics["fallback_rate"] == pytest.approx(1 / 3)
    assert metrics["p50_ms"] == 200
    assert metrics["p95_ms"] == 1000
    assert metrics["avg_tokens"] == 100
    assert metrics["statuses"] == {"success": 2, "timeout": 1}

    columns = {str(row[1]) for row in await db.fetch_all("PRAGMA table_info(ai_requests)")}
    assert not columns.intersection({"content", "prompt", "reply", "user_id", "api_key", "api_base"})
