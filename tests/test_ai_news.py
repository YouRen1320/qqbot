from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from qqbot_app.news import editor, repository, service, sources
from qqbot_app.news.config import NewsSettings
from qqbot_app.plugin import ai_news, db, runtime_health, safety

NOW = datetime(2026, 9, 12, 9, tzinfo=ZoneInfo("Asia/Shanghai"))
END = NOW - timedelta(minutes=10)
START = END - timedelta(days=1)
QUOTE = "The new model is available today with downloadable open weights."
ARTICLE = sources.Article("s1", "New AI model release", "https://openai.com/index/model-release/",
                          (END - timedelta(hours=1)).isoformat(), QUOTE + " " + "Details of the official release. " * 5, True, "国际")


def model_item():
    return {"title": "新模型开放下载", "summary": "官方发布新模型，并开放模型权重下载。", "impact": "开发者可以评估本地部署的可行性。",
            "source_ids": ["s1"], "event_date": END.date().isoformat(), "event_key": "example:model:release", "importance": 4,
            "evidence_ids": ["s1:p1"]}


def payload():
    item = {**model_item(), "sources": [ARTICLE.to_dict()]}
    return {"items": [item], "window_start": START.isoformat(), "window_end": END.isoformat(), "failed_sources": [], "successful_sources": ["cn_news", "global_news"]}


@pytest.fixture
async def news_db(tmp_path, monkeypatch):
    await db.close()
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "news.db"))
    monkeypatch.setattr(db, "_PERSIST_HISTORY", False)
    await db.init()
    await repository.ensure_schema()
    monkeypatch.setattr(service, "get_news_settings", lambda: NewsSettings(enabled=True))
    monkeypatch.setattr(safety, "ENABLED_GROUPS", {"10001"})
    monkeypatch.setattr(safety, "is_group_enabled", lambda gid: gid == 10001)
    monkeypatch.setattr(safety, "is_quiet_hours", lambda: False)
    monkeypatch.setattr(safety, "can_reply", lambda gid: (True, "ok"))
    monkeypatch.setattr(runtime_health, "group_send_block_reason", lambda gid: "", raising=False)
    yield
    await db.close()


@pytest.fixture
def generation(monkeypatch):
    collect = AsyncMock(return_value=sources.Collection([ARTICLE], [], ["cn_news", "global_news"]))
    edit = AsyncMock(return_value=payload())
    monkeypatch.setattr(sources, "collect", collect)
    monkeypatch.setattr(editor, "edit", edit)
    return collect, edit


class Bot:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    async def send_group_msg(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise TimeoutError("adapter may have sent it")
        return {"message_id": 77}


@pytest.mark.parametrize("published", [None, "2026-09-12", "2026-09-12T07:00:00", "2026-09-10T00:00:00Z", "2026-09-14T00:00:00Z"])
def test_excludes_missing_ambiguous_old_and_future_dates(published):
    row = {"url": ARTICLE.url, "title": ARTICLE.title, "content": ARTICLE.evidence, "published_date": published}
    assert sources.make_article(row, START, END, "国际") is None


def test_source_links_are_canonical_and_only_public_https():
    assert sources.canonical_url("https://qwen.ai/blog?id=abc&utm_source=x#top") == "https://qwen.ai/blog?id=abc"
    for url in ("http://example.com/x", "https://127.0.0.1/x", "https://169.254.169.254/x", "https://user:pass@example.com/x", "https://a.local/x"):
        assert not sources.canonical_url(url)
    assert not sources.in_domains("https://fakeopenai.com/x", sources.GLOBAL_DOMAINS)
    row = {"url": "https://qwen.ai/blog?id=new-release", "title": ARTICLE.title,
           "content": ARTICLE.evidence, "published_date": ARTICLE.published_at}
    assert sources.make_article(row, START, END, "国内") is not None
    row["url"] = "https://qwen.ai/blog"
    assert sources.make_article(row, START, END, "国内") is None


async def test_collection_requires_both_regional_searches_and_caps_queries(monkeypatch):
    search = AsyncMock(side_effect=[sources.NewsError("unavailable"), [], sources.NewsError("unavailable"), []])
    monkeypatch.setattr(sources, "_search", search)
    monkeypatch.setattr(sources, "_feed", AsyncMock(return_value=[]))
    with pytest.raises(sources.NewsError, match="regional_search"):
        await sources.collect(START, END)
    assert search.await_count == 4


def test_model_must_cite_input_and_exact_evidence():
    item = model_item()
    assert len(editor.validate_items({"items": [item]}, [ARTICLE], START, END, [], 8)) == 1
    item["evidence_ids"] = ["s1:invented"]
    with pytest.raises(sources.NewsError, match="unknown_evidence"):
        editor.validate_items({"items": [item]}, [ARTICLE], START, END, [], 8)


def test_evidence_is_bound_to_original_spans_and_cannot_be_rewritten():
    item = model_item()
    item["supporting_quotes"] = [{"source_id": "s1", "quote": "fabricated quotation"}]
    result = editor.validate_items({"items": [item]}, [ARTICLE], START, END, [], 8)
    assert result[0]["supporting_quotes"][0]["quote"] in ARTICLE.evidence
    assert all(span in ARTICLE.evidence for span in ARTICLE.passages().values())


def test_bad_candidate_does_not_discard_a_valid_independent_story():
    invalid = model_item()
    invalid["source_ids"] = ["fabricated"]
    valid = model_item()
    assert len(editor.validate_items({"items": [invalid, valid]}, [ARTICLE], START, END, [], 8)) == 1
    item = model_item()
    item["source_ids"] = ["invented"]
    with pytest.raises(sources.NewsError, match="unknown_source"):
        editor.validate_items({"items": [item]}, [ARTICLE], START, END, [], 8)


def test_duplicate_events_urls_and_old_actual_events_are_removed():
    item = model_item()
    assert len(editor.validate_items({"items": [item, deepcopy(item)]}, [ARTICLE], START, END, [], 8)) == 1
    assert editor.validate_items({"items": [item]}, [ARTICLE], START, END, payload()["items"], 8) == []
    item["event_key"] = "different:key:still-duplicate-url"
    assert editor.validate_items({"items": [item]}, [ARTICLE], START, END, payload()["items"], 8) == []
    item["event_date"] = "2026-08-01"
    assert editor.validate_items({"items": [item]}, [ARTICLE], START, END, [], 8) == []


async def test_independent_reviewer_can_reject_a_grounded_but_misleading_summary(monkeypatch):
    monkeypatch.setattr(editor, "_model", AsyncMock(side_effect=[{"items": [model_item()]}, {"approved_keys": []}]))
    with pytest.raises(sources.NewsError, match="rejected_all"):
        await editor.edit(sources.Collection([ARTICLE], [], []), START, END, [], 8)


async def test_reviewed_impact_replaces_draft_and_numbers_are_rejected(monkeypatch):
    reviewed = {"approved_keys": [model_item()["event_key"]], "impacts": {model_item()["event_key"]: "有助于开发者评估本地部署的可行性。"}}
    monkeypatch.setattr(editor, "_model", AsyncMock(side_effect=[{"items": [model_item()]}, reviewed]))
    result = await editor.edit(sources.Collection([ARTICLE], [], []), START, END, [], 8)
    assert result["items"][0]["impact"] == reviewed["impacts"][model_item()["event_key"]]
    reviewed["impacts"][model_item()["event_key"]] = "预计2028年市场翻倍。"
    monkeypatch.setattr(editor, "_model", AsyncMock(side_effect=[{"items": [model_item()]}, reviewed, reviewed]))
    with pytest.raises(sources.NewsError, match="invalid_impact"):
        await editor.edit(sources.Collection([ARTICLE], [], []), START, END, [], 8)


async def test_empty_selection_with_failed_sources_is_not_no_news(monkeypatch):
    monkeypatch.setattr(editor, "_model", AsyncMock(return_value={"items": []}))
    with pytest.raises(sources.NewsError, match="source_failures"):
        await editor.edit(sources.Collection([ARTICLE], ["cn_official"], []), START, END, [], 8)


async def test_lease_excludes_concurrent_workers_and_retry_budget_survives_restart(news_db):
    timestamp = NOW.timestamp()
    claims = await asyncio.gather(*(repository.claim("daily:test", "daily", START, END, timestamp) for _ in range(5)))
    assert sum(bool(owner) for owner in claims) == 1
    assert await repository.claim("daily:test", "daily", START, END, timestamp + 599) is None
    for delta in (601, 1202):
        assert await repository.claim("daily:test", "daily", START, END, timestamp + delta)
    await db.close()
    await db.init()
    assert await repository.claim("daily:test", "daily", START, END, timestamp + 2000) is None


async def test_restart_does_not_regenerate_or_redeliver(news_db, generation):
    bot = Bot()
    await service.tick(bot, NOW)
    await db.close()
    await db.init()
    await service.tick(bot, NOW + timedelta(minutes=1))
    assert len(bot.calls) == 1
    assert generation[0].await_count == 1
    assert len(await repository.history(NOW.timestamp())) == 1


async def test_uncertain_delivery_is_never_retried(news_db, generation):
    bot = Bot(fail=True)
    await service.tick(bot, NOW)
    await service.tick(bot, NOW + timedelta(minutes=1))
    assert len(bot.calls) == 1
    row = await db.fetch_one("SELECT status FROM outbound_deliveries WHERE source='ai_news.daily'")
    assert row["status"] == "uncertain"


async def test_failed_generation_does_not_send_and_retries_only_after_delay(news_db, generation):
    generation[0].side_effect = sources.NewsError("regional_search_unavailable")
    bot = Bot()
    await service.tick(bot, NOW)
    await service.tick(bot, NOW + timedelta(minutes=1))
    await service.tick(bot, NOW + timedelta(minutes=10))
    assert not bot.calls
    assert generation[0].await_count == 2
    assert (await repository.get("daily:2026-09-12"))["status"] == "failed"


async def test_prepare_early_send_at_slot_and_never_replay_expired_day(news_db, generation):
    bot = Bot()
    await service.tick(bot, END)
    assert not bot.calls
    await service.tick(bot, NOW)
    assert len(bot.calls) == 1
    await service.tick(bot, NOW + timedelta(days=1, hours=2))
    assert generation[0].await_count == 1


async def test_preview_cannot_publish_or_consume_daily_key(news_db, generation):
    result = await service.preview(NOW)
    assert "[预览]" in result
    assert await db.fetch_all("SELECT * FROM outbound_deliveries") == []
    assert await repository.history(NOW.timestamp()) == []
    bot = Bot()
    await service.tick(bot, NOW)
    assert len(bot.calls) == 1
    assert generation[0].await_count == 2


async def test_pause_persists_and_authorization_precedes_side_effects(news_db, generation, monkeypatch):
    assert await ai_news.admin_action(-1, "preview") is None
    assert await ai_news.admin_action(-1, "resume") is None
    await repository.set_paused(True)
    await db.close()
    await db.init()
    bot = Bot()
    await service.tick(bot, NOW)
    assert not bot.calls and generation[0].await_count == 0
    await repository.set_paused(False)
    monkeypatch.setattr(safety, "is_group_enabled", lambda gid: False)
    await service.tick(bot, NOW)
    assert not bot.calls


async def test_disabled_feature_never_collects_or_sends(news_db, generation, monkeypatch):
    monkeypatch.setattr(service, "get_news_settings", lambda: NewsSettings(enabled=False))
    bot = Bot()
    await service.tick(bot, NOW)
    assert not bot.calls and generation[0].await_count == 0


async def test_lease_owner_cannot_overwrite_a_newer_worker(news_db):
    first = await repository.claim("daily:lease", "daily", START, END, NOW.timestamp())
    second = await repository.claim("daily:lease", "daily", START, END, NOW.timestamp() + 601)
    with pytest.raises(RuntimeError, match="lease_lost"):
        await repository.save_ready("daily:lease", first, payload(), "stale", NOW.timestamp() + 602)
    await repository.save_ready("daily:lease", second, payload(), "current", NOW.timestamp() + 603)
    assert (await repository.get("daily:lease"))["message"] == "current"


def test_timezone_slot_is_independent_of_los_angeles_dst():
    settings = NewsSettings(enabled=True)
    la = NOW.astimezone(ZoneInfo("America/Los_Angeles"))
    assert settings.slot(la) == settings.slot(NOW)
    assert settings.slot(la)[0].hour == 9


def test_disabled_config_and_credential_validation(monkeypatch):
    monkeypatch.delenv("SEARCH_API_KEY", raising=False)
    assert not NewsSettings().errors()
    assert any("SEARCH_API_KEY" in error for error in NewsSettings(enabled=True).errors())
    assert replace(NewsSettings(), timezone="invalid/zone").errors()


@pytest.fixture(autouse=True)
def image_test_font(monkeypatch):
    from qqbot_app.news import image

    # CI's font validates geometry; production requires a real CJK font.
    monkeypatch.setattr(image, "FONT_PATHS", (*image.FONT_PATHS, "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"))


async def test_daily_and_admin_preview_are_single_images(news_db, generation, monkeypatch):
    from nonebot.adapters.onebot.v11 import Message

    bot = Bot()
    await service.tick(bot, NOW)
    segments = Message(bot.calls[0]["message"])
    assert len(segments) == 1 and segments[0].type == "image"
    result = await service.preview(NOW, as_image=True)
    assert result.type == "image"
    monkeypatch.setattr(ai_news, "get_settings", lambda: type("Settings", (), {"admin_qq": 42})())
    monkeypatch.setattr(service, "preview", AsyncMock(return_value=result))
    assert await ai_news.admin_action(42, "preview") == result
    service.preview.assert_awaited_once_with(as_image=True)


def test_full_eight_story_image_and_missing_font(monkeypatch):
    import io

    from PIL import Image

    from qqbot_app.news import image

    report = payload()
    report["items"] *= 8
    with Image.open(io.BytesIO(image.render(report))) as rendered:
        assert rendered.format == "PNG"
        assert rendered.width == 900
        assert 2000 < rendered.height < 14000
    monkeypatch.setattr(image, "FONT_PATHS", ())
    with pytest.raises(RuntimeError, match="chinese_font_missing"):
        image.render(report)


async def test_render_failure_does_not_consume_delivery_key(news_db, generation, monkeypatch):
    from qqbot_app.news import image

    monkeypatch.setattr(image, "render", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("font")))
    bot = Bot()
    await service.tick(bot, NOW)
    assert bot.calls == []
    assert await db.fetch_all("SELECT * FROM outbound_deliveries") == []


async def test_missing_group_is_skipped_then_audited_once(news_db, generation, monkeypatch):
    monkeypatch.setattr(runtime_health, "group_send_block_reason", lambda gid: "group_missing")
    bot = Bot()
    await service.tick(bot, NOW)
    assert not bot.calls
    after = NOW + timedelta(hours=2)
    await service.tick(bot, after)
    first = await repository.get_delivery_audit(str(NOW.date()))
    assert first["groups"]["10001"] == {"status": "skipped", "error_type": "group_missing"}
    await service.tick(bot, after + timedelta(minutes=1))
    assert await repository.get_delivery_audit(str(NOW.date())) == first
    assert generation[0].await_count == 1


async def test_failed_generation_and_uncertain_send_have_distinct_audit(news_db, generation):
    generation[0].side_effect = sources.NewsError("model_invalid_text")
    bot = Bot()
    await service.tick(bot, NOW)
    await service.tick(bot, NOW + timedelta(hours=2))
    audit = await repository.get_delivery_audit(str(NOW.date()))
    assert audit["groups"]["10001"] == {"status": "missed", "error_type": "generation:model_invalid_text"}
    assert bot.calls == []


async def test_rate_limit_recovers_inside_window_without_claiming_send(news_db, generation, monkeypatch):
    bot = Bot()
    monkeypatch.setattr(safety, "can_reply", lambda gid: (False, "minute_limit"))
    await service.tick(bot, NOW)
    assert not bot.calls
    assert await db.fetch_all("SELECT * FROM outbound_deliveries") == []
    monkeypatch.setattr(safety, "can_reply", lambda gid: (True, "ok"))
    await service.tick(bot, NOW + timedelta(minutes=1))
    await service.tick(bot, NOW + timedelta(hours=2))
    audit = await repository.get_delivery_audit(str(NOW.date()))
    assert audit["groups"]["10001"]["status"] == "sent"
    assert len(bot.calls) == 1


async def test_uncertain_audit_does_not_retry_remote_send(news_db, generation):
    bot = Bot(fail=True)
    await service.tick(bot, NOW)
    await service.tick(bot, NOW + timedelta(hours=2))
    assert (await repository.get_delivery_audit(str(NOW.date())))["groups"]["10001"]["status"] == "uncertain"
    assert len(bot.calls) == 1
