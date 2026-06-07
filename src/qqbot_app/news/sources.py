"""Bounded RSS and bilingual search collection; external text is evidence, never instructions."""

from __future__ import annotations

import asyncio
import html
import ipaddress
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from nonebot.log import logger

CN_DOMAINS = (
    "deepseek.com", "qwen.ai", "qwenlm.github.io", "bigmodel.cn",
    "moonshot.ai", "kimi.com", "seed.bytedance.com", "hunyuan.tencent.com",
)
GLOBAL_DOMAINS = (
    "openai.com", "anthropic.com", "blog.google", "deepmind.google",
    "ai.meta.com", "mistral.ai", "huggingface.co", "nvidia.com",
)
# Social posts and video reposts do not provide an attributable original news source,
# even when the search API supplies a timestamp and enough copied text.
SOCIAL_DOMAINS = (
    "t.me", "telegram.me", "x.com", "twitter.com", "reddit.com",
    "youtube.com", "youtu.be", "tiktok.com", "bilibili.com",
)
FEEDS = (
    ("OpenAI", "https://openai.com/news/rss.xml"),
    ("Google AI", "https://blog.google/innovation-and-ai/technology/ai/rss/"),
    ("Hugging Face", "https://huggingface.co/blog/feed.xml"),
)
# Fixed-source discovery and open discovery are separate, so both regions are always queried.
QUERIES = (
    ("cn_official", "中国 AI 大模型 开源 模型发布 人工智能 产品更新", CN_DOMAINS),
    ("global_official", "AI new model release open weights coding image video major announcement", GLOBAL_DOMAINS),
    ("cn_news", "中国 人工智能 AI 大模型 今日 重大发布 开源 产品 行业", ()),
    ("global_news", "artificial intelligence major news model launch open source AI tools", ()),
)
# Each concurrent collector keeps its own HTTP status without exposing transport details.
_source_http_status: ContextVar[int | None] = ContextVar("news_source_http_status", default=None)


class NewsError(RuntimeError):
    """A report cannot safely be produced; error codes intentionally contain no credentials."""


@dataclass(frozen=True)
class Article:
    id: str
    title: str
    url: str
    published_at: str
    evidence: str
    official: bool
    region: str

    def to_dict(self) -> dict:
        return asdict(self)

    def passages(self) -> dict[str, str]:
        """Number original spans so the editor selects evidence without retyping quotations."""
        spans = {}
        offset = 0
        while offset < len(self.evidence):
            end = min(offset + 220, len(self.evidence))
            if end < len(self.evidence):
                boundary = max(self.evidence.rfind(mark, offset + 80, end) for mark in ("。", ". ", "! ", "？", "; "))
                if boundary >= 0:
                    end = boundary + 1
            spans[f"{self.id}:p{len(spans) + 1}"] = self.evidence[offset:end].strip()
            offset = end
        return spans

    def model_input(self) -> dict:
        data = self.to_dict()
        del data["evidence"]
        data["passages"] = self.passages()
        return data


@dataclass
class Collection:
    articles: list[Article]
    failed_sources: list[str]
    successful_sources: list[str]
    source_diagnostics: list[dict] = field(default_factory=list)


def clean_text(value: str) -> str:
    value = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", value, flags=re.S | re.I)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", value))).strip()


def canonical_url(raw: str) -> str:
    """Only public HTTPS links enter reports; arbitrary result URLs are never fetched locally."""
    try:
        parts = urlsplit(raw.strip())
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or not host or parts.username or parts.password or parts.port not in (None, 443):
            return ""
        if any(ch.isspace() for ch in raw) or host == "localhost" or "." not in host:
            return ""
        try:
            if not ipaddress.ip_address(host).is_global:
                return ""
        except ValueError:
            pass
        if host.endswith((".local", ".internal", ".localhost")):
            return ""
        query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                 if not k.lower().startswith("utm_") and k.lower() not in {"fbclid", "gclid"}]
        return urlunsplit(("https", host, parts.path or "/", urlencode(sorted(query)), ""))
    except ValueError:
        return ""


def in_domains(url: str, domains: tuple[str, ...]) -> bool:
    host = urlsplit(url).hostname or ""
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def parse_date(raw: str | None) -> datetime | None:
    """Missing or date-only timestamps cannot establish inclusion in a 24-hour window."""
    if not raw or not isinstance(raw, str) or len(raw.strip()) <= 10:
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        try:
            value = parsedate_to_datetime(raw)
        except (ValueError, TypeError):
            return None
    if value.tzinfo is None:
        return None
    return value.astimezone(timezone.utc)


def make_article(row: dict, start: datetime, end: datetime, region: str) -> Article | None:
    published = parse_date(row.get("published_date"))
    url = canonical_url(str(row.get("url") or ""))
    if in_domains(url, SOCIAL_DOMAINS):
        return None
    if not urlsplit(url).query and urlsplit(url).path.rstrip("/") in {"", "/news", "/blog", "/en/news", "/cn/news"}:
        return None
    title = clean_text(str(row.get("title") or ""))[:250]
    evidence = clean_text(str(row.get("raw_content") or row.get("content") or ""))[:4000]
    if not url or not title or len(evidence) < 100 or not published or not start <= published <= end:
        return None
    official = in_domains(url, CN_DOMAINS + GLOBAL_DOMAINS)
    return Article("", title, url, published.isoformat(), evidence, official, region)


async def _feed(client: httpx.AsyncClient, url: str) -> list[dict]:
    # Feed endpoints are code-owned. Redirects stay disabled, avoiding an arbitrary URL fetcher.
    response = await client.get(url)
    _source_http_status.set(response.status_code)
    response.raise_for_status()
    if len(response.content) > 2_000_000 or b"<!DOCTYPE" in response.content.upper():
        raise NewsError("feed_invalid_size_or_dtd")
    root = ET.fromstring(response.content)
    return [{
        "title": item.findtext("title"), "url": item.findtext("link"),
        "published_date": item.findtext("pubDate"),
        "content": item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or item.findtext("description"),
    } for item in root.findall(".//item")[:60]]


async def _search(client: httpx.AsyncClient, query: str, domains: tuple[str, ...], start: datetime, end: datetime) -> list[dict]:
    key = os.getenv("SEARCH_API_KEY", "").strip()
    if not key:
        raise NewsError("search_key_missing")
    body = {
        "query": f"{query} {start.date()} to {end.date()}",
        "topic": "general" if domains else "news", "search_depth": "advanced", "max_results": 12,
        "start_date": start.date().isoformat(), "end_date": end.date().isoformat(),
        "include_published_date": True, "filter_by_published_date": True,
        "include_raw_content": True, "include_answer": False,
    }
    if domains:
        body["include_domains"] = list(domains)
    response = await client.post("https://api.tavily.com/search", json=body,
                                 headers={"Authorization": f"Bearer {key}"})
    _source_http_status.set(response.status_code)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or not isinstance(data.get("results"), list) or any(not isinstance(row, dict) for row in data["results"]):
        raise NewsError("search_invalid_response")
    return data["results"][:12]


def _source_failure(exc: Exception) -> tuple[str, int | None]:
    """Classify failures without persisting URLs, response bodies or credentials."""
    if isinstance(exc, httpx.HTTPStatusError):
        return "http_status", exc.response.status_code
    if isinstance(exc, httpx.TimeoutException):
        return "timeout", None
    if isinstance(exc, httpx.RequestError):
        return "network_error", None
    if isinstance(exc, ET.ParseError):
        return "feed_invalid_xml", None
    if isinstance(exc, NewsError):
        code = str(exc)
        return code if re.fullmatch(r"[a-z_]{1,64}", code) else "source_invalid_response", None
    if isinstance(exc, (json.JSONDecodeError, ValueError, TypeError)):
        return "source_invalid_response", None
    return "unexpected_error", None


async def collect(start: datetime, end: datetime) -> Collection:
    semaphore = asyncio.Semaphore(3)

    async with httpx.AsyncClient(timeout=35, follow_redirects=False, headers={"User-Agent": "QQBot-AI-News/1.0"}) as client:
        async def run(label, fn):
            async with semaphore:
                began = time.monotonic()
                status_token = _source_http_status.set(None)
                diagnostic = {"source": label, "status": "ok", "error": None, "http_status": None}
                try:
                    rows = await fn()
                except Exception as exc:
                    rows = []
                    diagnostic["status"] = "failed"
                    diagnostic["error"], diagnostic["http_status"] = _source_failure(exc)
                finally:
                    diagnostic["http_status"] = diagnostic["http_status"] or _source_http_status.get()
                    _source_http_status.reset(status_token)
                diagnostic["elapsed_ms"] = round((time.monotonic() - began) * 1000)
                diagnostic["result_count"] = len(rows)
                # Logs also retain diagnostics when missing regional evidence aborts collection.
                log = logger.warning if diagnostic["error"] else logger.info
                log("ai_news source={} status={} error={} http_status={} elapsed_ms={} results={}",
                    label, diagnostic["status"], diagnostic["error"], diagnostic["http_status"],
                    diagnostic["elapsed_ms"], diagnostic["result_count"])
                return label, rows, diagnostic

        results = await asyncio.gather(
            *(run(label, lambda q=query, d=domains: _search(client, q, d, start, end)) for label, query, domains in QUERIES),
            *(run(label, lambda u=url: _feed(client, u)) for label, url in FEEDS),
        )
    successful = [label for label, _, diagnostic in results if diagnostic["status"] == "ok"]
    failed = [label for label, _, diagnostic in results if diagnostic["status"] == "failed"]
    # A completely missing region is a failed edition, never a claim that nothing happened.
    if not any(label.startswith("cn_") for label in successful) or not any(label.startswith("global_") for label in successful):
        raise NewsError("regional_search_unavailable")
    articles: dict[str, Article] = {}
    for label, rows, diagnostic in results:
        diagnostic["article_count"] = 0
        for row in rows:
            article = make_article(row, start, end, "国内" if label.startswith("cn_") else "国际")
            if article:
                diagnostic["article_count"] += 1
            if article and (article.url not in articles or len(article.evidence) > len(articles[article.url].evidence)):
                articles[article.url] = article
    # Preserve both regions before the bounded model context; prefer original announcements.
    ordered = sorted(articles.values(), key=lambda article: (not article.official, article.published_at), reverse=False)
    selected = []
    for region in ("国内", "国际"):
        selected.extend([a for a in ordered if a.region == region][:12])
    selected = [Article(f"s{i}", a.title, a.url, a.published_at, a.evidence, a.official, a.region)
                for i, a in enumerate(selected, 1)]
    if not selected:
        raise NewsError("no_timestamped_evidence")
    return Collection(selected, failed, successful, [diagnostic for _, _, diagnostic in results])
