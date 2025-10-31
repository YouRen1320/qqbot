"""每日主动话题：兜底轮换、模型生成、避重与 scheduler 派发测试。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime

from qqbot_app.config import get_settings
from qqbot_app.plugin import daily_topic, db, scheduler


@asynccontextmanager
async def memory_database(tmp_path):
    original_db = db._db
    original_persist = db._PERSIST_HISTORY
    original_path = db.DB_PATH
    db._db = None
    db._PERSIST_HISTORY = True
    db.DB_PATH = str(tmp_path / "memory.db")
    await db.init()
    try:
        yield
    finally:
        await db.close()
        db._db = original_db
        db._PERSIST_HISTORY = original_persist
        db.DB_PATH = original_path


class FakeBot:
    self_id = "30003"

    def __init__(self):
        self.sent = []

    async def send_group_msg(self, group_id=None, message=None):
        self.sent.append((group_id, str(message)))
        return {"message_id": 100 + len(self.sent)}


def test_fallback_topic_is_seeded_and_avoids_recent():
    daily_topic._reset_for_test()
    first = daily_topic.fallback_topic(10001, "2026-08-17", [])
    assert first in daily_topic.FALLBACK_TOPICS
    # 同一天同一群结果稳定
    assert daily_topic.fallback_topic(10001, "2026-08-17", []) == first
    # 避开最近用过的话题
    second = daily_topic.fallback_topic(10001, "2026-08-18", [first])
    assert second != first
    # 全部都最近用过时仍能给出一个
    exhausted = daily_topic.fallback_topic(10001, "2026-08-19", list(daily_topic.FALLBACK_TOPICS))
    assert exhausted in daily_topic.FALLBACK_TOPICS


async def test_topic_for_prefers_model_output_and_records_recent(monkeypatch):
    daily_topic._reset_for_test()

    async def fake_completion(messages, **kwargs):
        return "最近有没有什么好玩的事？说来听听。"

    monkeypatch.setattr(daily_topic.ai_client, "chat_completion", fake_completion)
    topic = await daily_topic.topic_for(10001, "2026-08-17")
    assert topic == "最近有没有什么好玩的事？说来听听。"

    # 第二次调用的 prompt 带上最近话题避重
    calls = []

    async def recording_completion(messages, **kwargs):
        calls.append(messages)
        return "今天谁被整笑了？发出来乐乐。"

    monkeypatch.setattr(daily_topic.ai_client, "chat_completion", recording_completion)
    await daily_topic.topic_for(10001, "2026-08-18")
    assert any("最近有没有什么好玩的事" in str(m) for m in calls[0])


async def test_topic_for_falls_back_on_model_failure(monkeypatch):
    daily_topic._reset_for_test()

    async def broken_completion(messages, **kwargs):
        return None

    monkeypatch.setattr(daily_topic.ai_client, "chat_completion", broken_completion)
    topic = await daily_topic.topic_for(10001, "2026-08-17")
    assert topic in daily_topic.FALLBACK_TOPICS


async def test_topic_for_includes_group_memory_when_enabled(tmp_path, monkeypatch):
    daily_topic._reset_for_test()
    prompts = []

    async def fake_completion(messages, **kwargs):
        prompts.append(messages)
        return None

    monkeypatch.setattr(daily_topic.ai_client, "chat_completion", fake_completion)

    class _Features:
        group_memory = True

    class _Settings:
        features = _Features()

    monkeypatch.setattr(daily_topic, "get_settings", lambda: _Settings())
    async with memory_database(tmp_path):
        await db.store_group_memory(10001, "每周五组织水友赛", "admin")
        await daily_topic.topic_for(10001, "2026-08-17")

    assert any("每周五组织水友赛" in str(m) for m in prompts)


async def test_scheduler_daily_topic_fires_once_per_day(monkeypatch):
    daily_topic._reset_for_test()
    scheduler._fired.clear()
    monkeypatch.setattr(scheduler, "DAILY_TOPIC_HOUR", 12)

    async def fixed_topic(group_id, today):
        return "今日话题：最近有什么让你上头的事？"

    monkeypatch.setattr(daily_topic, "topic_for", fixed_topic)
    bot = FakeBot()
    now = datetime(2026, 8, 17, 12, 2)

    await scheduler._tick_daily_topic(bot, now, "2026-08-17")
    assert len(bot.sent) == 1
    assert bot.sent[0][0] == 10001  # conftest ENABLED_GROUPS

    # 同一天窗口内重复 tick 不再发送
    await scheduler._tick_daily_topic(bot, now, "2026-08-17")
    assert len(bot.sent) == 1


async def test_scheduler_daily_topic_ignores_other_hours(monkeypatch):
    scheduler._fired.clear()
    monkeypatch.setattr(scheduler, "DAILY_TOPIC_HOUR", 12)
    bot = FakeBot()
    await scheduler._tick_daily_topic(bot, datetime(2026, 8, 17, 15, 0), "2026-08-17")
    assert bot.sent == []


def test_daily_topic_config_defaults_and_validation():
    settings = get_settings()
    assert settings.features.daily_topic is False
    assert settings.daily_topic_hour == 12
    broken = replace(settings, daily_topic_hour=24)
    assert any("DAILY_TOPIC_HOUR" in error for error in broken.startup_errors())


def test_daily_topic_hour_must_stay_outside_quiet_hours():
    settings = get_settings()  # 默认静默 00:00-06:30
    assert settings.quiet_hours_start_minutes == 0 and settings.quiet_hours_end_minutes == 390

    night = replace(settings, features=replace(settings.features, daily_topic=True), daily_topic_hour=3)
    assert any("QUIET_HOURS" in error for error in night.startup_errors())

    noon = replace(settings, features=replace(settings.features, daily_topic=True), daily_topic_hour=12)
    assert not any("QUIET_HOURS" in error for error in noon.startup_errors())

    # 静默时段禁用（起止相等）时不限制
    disabled = replace(
        settings,
        features=replace(settings.features, daily_topic=True),
        daily_topic_hour=3,
        quiet_hours_start_minutes=300,
        quiet_hours_end_minutes=300,
    )
    assert not any("QUIET_HOURS" in error for error in disabled.startup_errors())


async def test_filtered_model_output_falls_back(monkeypatch):
    daily_topic._reset_for_test()

    async def raw_completion(messages, **kwargs):
        return "被过滤掉的话题"

    monkeypatch.setattr(daily_topic.ai_client, "chat_completion", raw_completion)
    monkeypatch.setattr(daily_topic.output_filter, "clean", lambda reply, max_len=None: None)
    topic = await daily_topic.topic_for(10001, "2026-08-17")
    assert topic in daily_topic.FALLBACK_TOPICS


async def test_overlong_model_output_falls_back_whole(monkeypatch):
    daily_topic._reset_for_test()

    async def raw_completion(messages, **kwargs):
        return "很长" * 100  # 200 字，超过 TOPIC_MAX_LEN

    monkeypatch.setattr(daily_topic.ai_client, "chat_completion", raw_completion)
    topic = await daily_topic.topic_for(10001, "2026-08-17")
    # 不允许半句话截断：超长整条弃用换兜底
    assert topic in daily_topic.FALLBACK_TOPICS
    assert len(topic) <= 40
