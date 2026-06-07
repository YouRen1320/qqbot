"""Read frozen news only through this group's confirmed delivery receipt."""

from __future__ import annotations

import json
from dataclasses import dataclass
from urllib.parse import urlparse


@dataclass(frozen=True)
class SentEdition:
    edition_key: str
    group_id: int
    message_id: int
    window_start: str
    window_end: str
    items: tuple[dict, ...]


def _safe_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
        return (parsed.scheme in {"http", "https"} and bool(parsed.hostname)
                and not parsed.username and not parsed.password)
    except ValueError:
        return False


async def get_sent_edition(
    group_id: int, *, reply_message_id: int = 0, day: str = ""
) -> SentEdition | None:
    from ..plugin import db

    tables = await db.fetch_all(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('ai_news_editions','outbound_deliveries')"
    )
    if len(tables) != 2:
        return None
    # published_at is global and includes uncertain sends. Only the receipt for
    # this exact group and, when supplied, exact quoted message proves delivery.
    row = await db.fetch_one(
        """SELECT e.edition_key,e.window_start,e.window_end,e.payload,d.message_id
           FROM ai_news_editions e JOIN outbound_deliveries d
             ON d.delivery_key='ai-news:' || CAST(d.target_id AS TEXT) || ':' || substr(e.edition_key,7)
           WHERE e.kind='daily' AND e.status='ready' AND e.edition_key LIKE 'daily:%'
             AND d.channel='group' AND d.target_id=? AND d.source='ai_news.daily' AND d.status='sent'
             AND (?=0 OR d.message_id=?) AND (?='' OR e.edition_key='daily:' || ?)
           ORDER BY d.updated_at DESC,e.edition_key DESC LIMIT 1""",
        (group_id, reply_message_id, reply_message_id, day, day),
    )
    if row is None:
        return None
    try:
        payload = json.loads(row["payload"])
        items = payload.get("items", [])
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            return None
    except (ValueError, TypeError, AttributeError):
        return None
    return SentEdition(
        row["edition_key"], group_id, int(row["message_id"]), row["window_start"], row["window_end"], tuple(items[:8])
    )


def item_documents(edition: SentEdition, *, item_number: int | None = None) -> list[dict]:
    """Keep original numbering; never replace a missing item with another edition."""
    documents = []
    for index, item in enumerate(edition.items, 1):
        if item_number is not None and index != item_number:
            continue
        sources = item.get("sources") or []
        if not isinstance(sources, list):
            continue
        sources = [source for source in sources if isinstance(source, dict)]
        urls = [str(source.get("url", "")) for source in sources]
        urls = [url for url in urls if _safe_url(url)]
        if not urls:
            continue
        quotes = item.get("supporting_quotes") or []
        if not isinstance(quotes, list):
            quotes = []
        quotes = [str(quote.get("quote", ""))[:700] for quote in quotes if isinstance(quote, dict)]
        text = (
            f"本群已收到的新闻第{index}条：{str(item.get('title', ''))[:200]}\n"
            f"报道统计窗口：{edition.window_start} 至 {edition.window_end}（不代表当前最新进展）\n"
            f"事件日期：{str(item.get('event_date', '日期不明'))[:80]}\n"
            f"已核查摘要：{str(item.get('summary', ''))[:1600]}\n"
            f"编辑解读（观点）：{str(item.get('impact', ''))[:500]}\n"
            + "\n".join("来源原文：" + quote for quote in quotes[:3])
        )
        documents.append(
            {"group_id": edition.group_id, "title": str(item.get("title", "")), "text": text,
             "source": f"新闻第{index}条 · 截至{edition.window_end}", "url": urls[0],
             "document_id": edition.edition_key, "chunk_id": f"item:{index}"}
        )
    return documents
