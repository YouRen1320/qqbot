"""Bounded repairs retain original evidence and never bypass independent approval."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import httpx
import pytest

from qqbot_app.news import editor, sources

END = datetime(2026, 10, 2, 8, 50, tzinfo=ZoneInfo("Asia/Shanghai"))
START = END - timedelta(days=1)
ARTICLES = [
    sources.Article(f"s{i}", f"Official model release {i}", f"https://openai.com/index/release-{i}/",
                    (END - timedelta(hours=1)).isoformat(),
                    "The new model is available today with downloadable open weights. " * 3, True, "国际")
    for i in (1, 2)
]


def draft(index=1):
    return {"title": "模型开放下载", "summary": "官方发布新模型，并开放模型权重下载。", "impact": "开发者可评估本地部署。",
            "source_ids": [f"s{index}"], "event_date": END.date().isoformat(),
            "event_key": f"example:model{index}:release", "importance": 4,
            "evidence_ids": [f"s{index}:p1"]}


def approval(*indices):
    return {"approved_keys": [draft(index)["event_key"] for index in indices],
            "impacts": {draft(index)["event_key"]: "有助于开发者评估本地部署的可行性。" for index in indices}}


async def run_edit():
    return await editor.edit(sources.Collection(ARTICLES, [], ["cn_news", "global_news"]), START, END, [], 8)


@pytest.mark.parametrize("bad_data,error", [
    ({"items": "unexpected"}, "model_invalid_items"),
    ({"items": [{**draft(), "summary": "长" * 106}]}, "model_invalid_text"),
    ({"items": [draft()] * 9}, "model_invalid_items"),
])
async def test_draft_repair_keeps_source_window_and_still_requires_review(monkeypatch, bad_data, error):
    model = AsyncMock(side_effect=[bad_data, {"items": [draft()]}, approval(1)])
    monkeypatch.setattr(editor, "_model", model)
    result = await run_edit()
    assert result["model_corrections"] == [{"stage": "editor", "error": error}]
    first, correction, review = model.await_args_list
    assert first.args[0] == correction.args[0] == editor.EDITOR_PROMPT
    assert correction.args[1]["articles"] == first.args[1]["articles"]
    assert correction.args[1]["window_start"] == first.args[1]["window_start"]
    assert correction.args[1]["history"] == first.args[1]["history"]
    assert correction.args[1]["correction"]["invalid_output"] == bad_data
    assert review.args[0] == editor.REVIEW_PROMPT
    assert result["items"][0]["supporting_quotes"][0]["quote"] in ARTICLES[0].evidence
    assert result["items"][0]["impact"] == approval(1)["impacts"][draft()["event_key"]]
    assert model.await_count == 3


@pytest.mark.parametrize("error", ["model_empty", "model_invalid_json", "model_invalid_object"])
async def test_empty_or_invalid_json_has_one_evidence_bound_repair(monkeypatch, error):
    model = AsyncMock(side_effect=[sources.NewsError(error), {"items": [draft()]}, approval(1)])
    monkeypatch.setattr(editor, "_model", model)
    assert len((await run_edit())["items"]) == 1
    assert model.await_args_list[1].args[1]["correction"]["invalid_output"] is None
    assert model.await_count == 3


async def test_corrected_draft_cannot_manufacture_supporting_evidence(monkeypatch):
    forged = {**draft(), "evidence_ids": ["s1:invented"]}
    model = AsyncMock(side_effect=[{"items": "invalid"}, {"items": [forged]}])
    monkeypatch.setattr(editor, "_model", model)
    with pytest.raises(sources.NewsError, match="model_unknown_evidence"):
        await run_edit()
    assert model.await_count == 2


async def test_format_failure_cannot_be_changed_into_no_news(monkeypatch):
    model = AsyncMock(side_effect=[{"items": "invalid"}, {"items": []}])
    monkeypatch.setattr(editor, "_model", model)
    with pytest.raises(sources.NewsError, match="model_repair_empty"):
        await run_edit()
    assert model.await_count == 2


async def test_shared_repair_budget_does_not_make_a_fourth_model_call(monkeypatch):
    model = AsyncMock(side_effect=[{"items": "invalid"}, {"items": [draft()]}, {"approved_keys": "invalid"}])
    monkeypatch.setattr(editor, "_model", model)
    with pytest.raises(sources.NewsError, match="review_invalid"):
        await run_edit()
    assert model.await_count == 3


async def test_independently_approved_story_survives_other_bad_impact(monkeypatch):
    reviewed = approval(1, 2)
    reviewed["impacts"][draft(1)["event_key"]] = "预计2028年市场翻倍。"
    model = AsyncMock(side_effect=[{"items": [draft(1), draft(2)]}, reviewed])
    monkeypatch.setattr(editor, "_model", model)
    result = await run_edit()
    assert [item["event_key"] for item in result["items"]] == [draft(2)["event_key"]]
    assert result["model_corrections"] == []
    assert model.await_count == 2


async def test_all_bad_impacts_get_one_review_repair_using_same_drafts(monkeypatch):
    reviewed = approval(1)
    reviewed["impacts"][draft()["event_key"]] = "预计2028年市场翻倍。"
    model = AsyncMock(side_effect=[{"items": [draft()]}, reviewed, approval(1)])
    monkeypatch.setattr(editor, "_model", model)
    result = await run_edit()
    assert result["model_corrections"] == [{"stage": "review", "error": "review_invalid_impact"}]
    assert model.await_args_list[2].args[0] == editor.REVIEW_PROMPT
    assert model.await_args_list[2].args[1]["items"] == model.await_args_list[1].args[1]["items"]
    assert result["items"][0]["impact"] == approval(1)["impacts"][draft()["event_key"]]


async def test_review_rejecting_every_story_cannot_be_repaired_into_approval(monkeypatch):
    model = AsyncMock(side_effect=[{"items": [draft()]}, {"approved_keys": []}])
    monkeypatch.setattr(editor, "_model", model)
    with pytest.raises(sources.NewsError, match="review_rejected_all"):
        await run_edit()
    assert model.await_count == 2


async def test_malformed_candidate_does_not_trigger_repair_of_a_good_story(monkeypatch):
    malformed = {**draft(2), "source_ids": ["unknown"]}
    model = AsyncMock(side_effect=[{"items": [malformed, draft()]}, approval(1)])
    monkeypatch.setattr(editor, "_model", model)
    result = await run_edit()
    assert len(result["items"]) == 1
    assert result["model_corrections"] == []
    assert model.await_count == 2


def test_normalized_empty_text_is_rejected_and_original_draft_is_immutable():
    original = draft()
    snapshot = deepcopy(original)
    editor.validate_items({"items": [original]}, ARTICLES, START, END, [], 8)
    assert original == snapshot
    blank = {**draft(), "summary": "<b> </b>"}
    with pytest.raises(sources.NewsError, match="model_invalid_text"):
        editor.validate_items({"items": [blank]}, ARTICLES, START, END, [], 8)


async def test_transport_failure_is_not_retried_as_a_format_failure(monkeypatch):
    model = AsyncMock(side_effect=TimeoutError("transport"))
    monkeypatch.setattr(editor, "_model", model)
    with pytest.raises(TimeoutError):
        await run_edit()
    assert model.await_count == 1


def test_collection_addition_preserves_positional_callers_and_independent_defaults():
    first = sources.Collection([], [], [])
    second = sources.Collection([], [], [])
    first.source_diagnostics.append({"source": "test"})
    assert second.source_diagnostics == []


async def test_collection_http_diagnostics_are_concurrent_and_privacy_safe(monkeypatch):
    request_secret = "never-log-api-secret"
    monkeypatch.setenv("SEARCH_API_KEY", request_secret)

    async def respond(request):
        await asyncio.sleep(0)
        if request.method == "GET":
            return httpx.Response(403, text="sensitive response body")
        query = json.loads(request.content)["query"]
        if query.startswith("中国 AI"):
            return httpx.Response(429, text=request_secret)
        return httpx.Response(200, json={"results": [{
            "title": ARTICLES[0].title, "url": ARTICLES[0].url,
            "published_date": ARTICLES[0].published_at, "content": ARTICLES[0].evidence,
        }]})

    client_class = httpx.AsyncClient
    monkeypatch.setattr(sources.httpx, "AsyncClient", lambda **kwargs: client_class(
        **kwargs, transport=httpx.MockTransport(respond)))
    logs = Mock()
    monkeypatch.setattr(sources, "logger", logs)
    collection = await sources.collect(START, END)
    diagnostics = {item["source"]: item for item in collection.source_diagnostics}
    assert diagnostics["cn_official"]["error"] == "http_status"
    assert diagnostics["cn_official"]["http_status"] == 429
    assert diagnostics["global_official"]["http_status"] == 200
    assert diagnostics["cn_news"]["http_status"] == 200
    assert diagnostics["OpenAI"]["http_status"] == 403
    assert diagnostics["global_news"]["article_count"] == 1
    assert all(item["elapsed_ms"] >= 0 for item in diagnostics.values())
    diagnostic_text = repr(collection.source_diagnostics) + repr(logs.mock_calls)
    for secret in (request_secret, "sensitive response body", "https://", ARTICLES[0].evidence):
        assert secret not in diagnostic_text


async def test_source_failures_remain_logged_when_regional_collection_aborts(monkeypatch):
    monkeypatch.setattr(sources, "_search", AsyncMock(side_effect=httpx.ReadTimeout("https://private-host/token")))
    monkeypatch.setattr(sources, "_feed", AsyncMock(return_value=[]))
    logs = Mock()
    monkeypatch.setattr(sources, "logger", logs)
    with pytest.raises(sources.NewsError, match="regional_search_unavailable"):
        await sources.collect(START, END)
    assert logs.warning.call_count == 4
    assert all(call.args[3] == "timeout" for call in logs.warning.call_args_list)
    assert "https://" not in repr(logs.mock_calls)


@pytest.mark.parametrize("body", [[], {"results": ["not a result object"]}])
async def test_bad_search_response_is_a_classified_error(monkeypatch, body):
    monkeypatch.setenv("SEARCH_API_KEY", "never-log-api-secret")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body))) as client:
        with pytest.raises(sources.NewsError, match="search_invalid_response"):
            await sources._search(client, "AI news", (), START, END)


@pytest.mark.parametrize("domain", [
    "t.me", "telegram.me", "x.com", "twitter.com", "reddit.com",
    "youtube.com", "youtu.be", "tiktok.com", "bilibili.com",
])
@pytest.mark.parametrize("prefix", ["", "www."])
def test_social_repost_is_not_eligible_news_evidence(domain, prefix):
    url = f"https://{prefix}{domain}/post/model-release"
    row = {"title": ARTICLES[0].title, "url": url,
           "published_date": ARTICLES[0].published_at, "content": ARTICLES[0].evidence}
    # The URL remains a valid public HTTPS link; eligibility is a news-source policy.
    assert sources.canonical_url(url) == url
    assert sources.make_article(row, START, END, "国际") is None


@pytest.mark.parametrize("url", [
    "https://openai.com/index/release-1/",
    "https://blog.google/technology/ai/model-release/",
    "https://www.reuters.com/technology/model-release/",
    "https://notreddit.com/news/model-release/",
])
def test_original_announcements_and_news_sites_remain_eligible(url):
    row = {"title": ARTICLES[0].title, "url": url,
           "published_date": ARTICLES[0].published_at, "content": ARTICLES[0].evidence}
    assert sources.make_article(row, START, END, "国际") is not None


@pytest.mark.parametrize("claim", ["全球首个", "世界首创", "全球第一", "world's first", "first-ever"])
def test_unattributed_global_first_is_rejected_without_losing_other_story(claim):
    misleading = {**draft(2), "summary": f"新平台是{claim}临床评测平台。"}
    result = editor.validate_items({"items": [misleading, draft()]}, ARTICLES, START, END, [], 8)
    assert [item["event_key"] for item in result] == [draft()["event_key"]]
    with pytest.raises(sources.NewsError, match="model_unattributed_claim"):
        editor.validate_items({"items": [misleading]}, ARTICLES, START, END, [], 8)


@pytest.mark.parametrize("summary", [
    "官方称，新平台是全球首个临床评测平台。",
    "该公司表示，新平台是世界首创的临床评测平台。",
    "新平台号称全球首个临床评测平台。",
    "据该公司介绍，新平台是全球首个临床评测平台。",
    "According to its developer, this is the world's first clinical evaluation platform.",
    "The company claims its tool is the world's first clinical evaluation platform.",
])
def test_clear_same_sentence_attribution_keeps_global_first(summary):
    item = {**draft(), "summary": summary}
    assert len(editor.validate_items({"items": [item]}, ARTICLES, START, END, [], 8)) == 1


def test_summary_attribution_cannot_launder_an_unqualified_headline_claim():
    item = {**draft(), "title": "全球首个临床评测平台发布", "summary": "官方称新平台是全球首个临床评测平台。"}
    with pytest.raises(sources.NewsError, match="model_unattributed_claim"):
        editor.validate_items({"items": [item]}, ARTICLES, START, END, [], 8)


def test_unrelated_historical_marketing_does_not_reject_a_factual_new_event():
    article = sources.Article("s1", ARTICLES[0].title, ARTICLES[0].url, ARTICLES[0].published_at,
                              ARTICLES[0].evidence + " An earlier product was self-described as the world's first.", True, "国际")
    assert len(editor.validate_items({"items": [draft()]}, [article], START, END, [], 8)) == 1


async def test_unattributed_claim_is_not_repaired_into_factual_approval(monkeypatch):
    model = AsyncMock(return_value={"items": [{**draft(), "summary": "平台是全球首个临床评测平台。"}]})
    monkeypatch.setattr(editor, "_model", model)
    with pytest.raises(sources.NewsError, match="model_unattributed_claim"):
        await run_edit()
    assert model.await_count == 1


def test_recent_article_publication_cannot_override_an_old_draft_event_date():
    article = sources.Article("s1", ARTICLES[0].title, ARTICLES[0].url, ARTICLES[0].published_at,
                              "该公司今年3月推出平台；本次报道回顾其发展历程。" * 5, False, "国内")
    item = {**draft(), "event_date": "2026-03-15"}
    assert editor.validate_items({"items": [item]}, [article], START, END, [], 8) == []


async def test_independent_date_rejection_sees_original_historical_passage(monkeypatch):
    article = sources.Article("s1", ARTICLES[0].title, ARTICLES[0].url, ARTICLES[0].published_at,
                              "该公司今年3月推出平台，号称全球首个。今日采访回顾其临床评测。" * 3, False, "国内")

    async def model(system, payload, max_tokens):
        if system == editor.EDITOR_PROMPT:
            return {"items": [{**draft(), "title": "临床评测平台今日发布"}]}
        # The independent reviewer receives the full original evidence, not just a model paraphrase.
        assert payload["items"][0]["sources"][0]["evidence"] == article.evidence
        assert "今年3月" in payload["items"][0]["supporting_quotes"][0]["quote"]
        return {"approved_keys": [], "rejected": [{"event_key": draft()["event_key"], "reason": "原始发布在3月"}]}

    call = AsyncMock(side_effect=model)
    monkeypatch.setattr(editor, "_model", call)
    with pytest.raises(sources.NewsError, match="review_rejected_all"):
        await editor.edit(sources.Collection([article], [], ["cn_news", "global_news"]), START, END, [], 8)
    assert call.await_count == 2
