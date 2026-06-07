"""Frozen-news retrieval uses real SQLite storage with synthetic editions/receipts."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from qqbot_app.news import repository, retrieval
from qqbot_app.plugin import db

GROUP = 10001
OTHER_GROUP = 10002
DAY = "2026-10-02"
EARLIER_DAY = "2026-10-01"
NOW = datetime(2026, 10, 2, 10, tzinfo=timezone.utc).timestamp()


@pytest.fixture
async def news_database(tmp_path, monkeypatch):
    # Match the existing news fixture: initialize the application's actual schema.
    await db.close()
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "news-retrieval.db"))
    monkeypatch.setattr(db, "_PERSIST_HISTORY", False)
    await db.init()
    await repository.ensure_schema()
    try:
        yield
    finally:
        await db.close()


def news_item(number: int) -> dict:
    """Source-owned quotations are distinct from the editor's summary and opinion."""
    source_id = f"s{number}"
    return {
        "title": f"合成新闻 {number}",
        "summary": f"第 {number} 个合成事件的摘要。",
        "impact": "这是编辑对影响的谨慎判断。",
        "event_date": DAY,
        "event_key": f"synthetic:model:release{number}",
        "importance": 4,
        "source_ids": [source_id],
        "evidence_ids": [f"{source_id}:p1"],
        "supporting_quotes": [
            {"source_id": source_id, "passage_id": f"{source_id}:p1", "quote": "合成资料的原文证据。"}
        ],
        "sources": [{"id": source_id, "url": f"https://example.invalid/releases/{number}", "official": True}],
    }


async def store_edition(
    *, day: str = DAY, count: int = 3, raw_payload: str | None = None,
    status: str = "ready", updated_at: float = NOW,
) -> None:
    payload = raw_payload if raw_payload is not None else json.dumps(
        {"items": [news_item(index) for index in range(1, count + 1)]}, ensure_ascii=False
    )
    async with db.transaction() as connection:
        await connection.execute(
            """INSERT INTO ai_news_editions
               (edition_key,kind,window_start,window_end,status,payload,published_at,created_at,updated_at)
               VALUES (?,'daily',?,?,?,?,?,?,?)""",
            (f"daily:{day}", f"{day}T00:00:00+08:00", f"{day}T08:50:00+08:00",
             status, payload, updated_at, updated_at, updated_at),
        )


async def store_receipt(
    *, group_id: int = GROUP, day: str = DAY, message_id: int = -701,
    status: str = "sent", updated_at: float = NOW, channel: str = "group",
    source: str = "ai_news.daily",
) -> None:
    async with db.transaction() as connection:
        await connection.execute(
            """INSERT INTO outbound_deliveries
               (delivery_key,channel,target_id,source,payload_sha256,status,message_id,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (f"ai-news:{group_id}:{day}", channel, group_id, source, "0" * 64,
             status, message_id, updated_at, updated_at),
        )


async def test_sent_edition_is_group_scoped_and_preserves_signed_reply_id(news_database):
    await store_edition()
    await store_receipt()
    edition = await retrieval.get_sent_edition(GROUP, reply_message_id=-701)
    assert edition is not None
    assert (edition.edition_key, edition.group_id, edition.message_id) == (f"daily:{DAY}", GROUP, -701)
    assert await retrieval.get_sent_edition(OTHER_GROUP) is None
    assert await retrieval.get_sent_edition(OTHER_GROUP, reply_message_id=-701) is None


@pytest.mark.parametrize("status", ["uncertain", "sending", "failed", "blocked"])
async def test_global_publication_never_substitutes_for_a_sent_receipt(news_database, status):
    await store_edition()
    await store_receipt(status=status)
    assert await retrieval.get_sent_edition(GROUP) is None
    assert await retrieval.get_sent_edition(GROUP, reply_message_id=-701) is None


async def test_latest_sent_edition_excludes_newer_uncertain_delivery(news_database):
    await store_edition(day=EARLIER_DAY)
    await store_receipt(day=EARLIER_DAY, message_id=-700, updated_at=NOW - 100)
    await store_edition()
    await store_receipt(status="uncertain")
    edition = await retrieval.get_sent_edition(GROUP)
    assert edition is not None and edition.edition_key == f"daily:{EARLIER_DAY}"


async def test_explicit_reply_never_falls_back_to_another_sent_edition(news_database):
    await store_edition(day=EARLIER_DAY)
    await store_receipt(day=EARLIER_DAY, message_id=-700, updated_at=NOW - 100)
    await store_edition()
    await store_receipt()
    quoted = await retrieval.get_sent_edition(GROUP, reply_message_id=-700)
    assert quoted is not None and quoted.edition_key == f"daily:{EARLIER_DAY}"
    assert await retrieval.get_sent_edition(GROUP, reply_message_id=-999) is None


async def test_day_filter_uses_requested_edition_without_falling_back(news_database):
    await store_edition(day=EARLIER_DAY)
    await store_receipt(day=EARLIER_DAY, message_id=-700, updated_at=NOW - 100)
    await store_edition()
    await store_receipt()
    today = await retrieval.get_sent_edition(GROUP, day=DAY)
    assert today is not None and today.edition_key == f"daily:{DAY}"
    assert await retrieval.get_sent_edition(GROUP, day="2026-10-03") is None
    assert await retrieval.get_sent_edition(GROUP, day=DAY, reply_message_id=-700) is None


@pytest.mark.parametrize("count", [0, 2])
async def test_missing_third_item_does_not_select_older_edition(news_database, count):
    await store_edition(day=EARLIER_DAY)
    await store_receipt(day=EARLIER_DAY, message_id=-700, updated_at=NOW - 100)
    await store_edition(count=count)
    await store_receipt()
    latest = await retrieval.get_sent_edition(GROUP)
    assert latest is not None and latest.edition_key == f"daily:{DAY}"
    assert retrieval.item_documents(latest, item_number=3) == []


async def test_item_documents_keep_numbering_evidence_and_editor_attribution(news_database):
    await store_edition()
    await store_receipt()
    edition = await retrieval.get_sent_edition(GROUP)
    assert edition is not None
    documents = retrieval.item_documents(edition, item_number=3)
    assert len(documents) == 1
    assert documents[0]["group_id"] == GROUP
    assert documents[0]["document_id"] == f"daily:{DAY}"
    assert documents[0]["chunk_id"] == "item:3"
    assert documents[0]["url"] == "https://example.invalid/releases/3"
    text = documents[0]["text"]
    assert "新闻第3条" in text and "不代表当前最新进展" in text
    assert "编辑解读（观点）" in text and "来源原文：合成资料的原文证据。" in text
    assert "合成新闻 1" not in text and "合成新闻 2" not in text


@pytest.mark.parametrize("item_number", [0, -1, 4])
async def test_invalid_or_absent_item_number_returns_no_documents(news_database, item_number):
    await store_edition()
    await store_receipt()
    edition = await retrieval.get_sent_edition(GROUP)
    assert edition is not None
    assert retrieval.item_documents(edition, item_number=item_number) == []


@pytest.mark.parametrize("missing_table", ["ai_news_editions", "outbound_deliveries"])
async def test_missing_table_returns_unavailable_without_schema_writes(news_database, missing_table):
    async with db.transaction() as connection:
        await connection.execute(f"DROP TABLE {missing_table}")
    assert await retrieval.get_sent_edition(GROUP) is None
    assert await db.fetch_one("SELECT name FROM sqlite_master WHERE name=?", (missing_table,)) is None


async def test_cleaned_up_edition_is_not_recalled(news_database):
    old = NOW - 31 * 86400
    await store_edition(updated_at=old)
    await store_receipt(updated_at=old)
    await repository.cleanup(NOW)
    assert await retrieval.get_sent_edition(GROUP) is None


async def test_expired_sent_receipt_is_not_recalled(news_database, monkeypatch):
    await store_edition()
    await store_receipt(updated_at=NOW - 31 * 86400)
    monkeypatch.setattr(db.time, "time", lambda: NOW)
    await db.trim_outbound_deliveries()
    assert await retrieval.get_sent_edition(GROUP) is None


@pytest.mark.parametrize("raw_payload", ["{broken", "null", "[]", '{"items":"bad"}', '{"items":["bad"]}'])
async def test_malformed_frozen_payload_cannot_become_evidence(news_database, raw_payload):
    await store_edition(raw_payload=raw_payload)
    await store_receipt()
    assert await retrieval.get_sent_edition(GROUP) is None


@pytest.mark.parametrize("sources", [[], [{}], [{"url": "file:///private/document"}], [{"url": "https:///missing-host"}],
                                      [{"url": "https://user:secret@example.invalid/news"}],
                                      [{"url": "https://[broken/news"}], 17, "bad", {"url": "https://example.invalid/news"}])
async def test_missing_or_invalid_source_urls_produce_no_documents(news_database, sources):
    item = {**news_item(1), "sources": sources}
    await store_edition(raw_payload=json.dumps({"items": [item]}))
    await store_receipt()
    edition = await retrieval.get_sent_edition(GROUP)
    assert edition is not None
    assert retrieval.item_documents(edition) == []


@pytest.mark.parametrize("quotes", [17, "bad", {"quote": "not a quote list"}])
async def test_broken_quote_container_does_not_crash_or_invent_quotes(news_database, quotes):
    item = {**news_item(1), "supporting_quotes": quotes}
    await store_edition(raw_payload=json.dumps({"items": [item]}))
    await store_receipt()
    edition = await retrieval.get_sent_edition(GROUP)
    assert edition is not None
    documents = retrieval.item_documents(edition)
    assert len(documents) == 1
    assert "来源原文：" not in documents[0]["text"]


@pytest.mark.parametrize("channel,source", [("private", "ai_news.daily"), ("group", "ai_news.admin")])
async def test_non_daily_group_receipts_cannot_prove_publication(news_database, channel, source):
    await store_edition()
    await store_receipt(channel=channel, source=source)
    assert await retrieval.get_sent_edition(GROUP) is None


async def test_latest_corrupt_payload_does_not_recall_older_edition(news_database):
    await store_edition(day=EARLIER_DAY)
    await store_receipt(day=EARLIER_DAY, message_id=-700, updated_at=NOW - 100)
    await store_edition(raw_payload="{broken")
    await store_receipt()
    assert await retrieval.get_sent_edition(GROUP) is None


async def test_unready_edition_is_not_evidence_even_with_sent_receipt(news_database):
    await store_edition(status="failed")
    await store_receipt()
    assert await retrieval.get_sent_edition(GROUP) is None
