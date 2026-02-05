"""Bounded SQLite evidence index with lexical recall and optional real embeddings.

The knowledge table remains authoritative. Derived rows are invalidated by a
source update/delete and every result is joined back to an active same-group
source after the last network await. No separate database connection is opened.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import time
import unicodedata
from collections import Counter, OrderedDict
from contextvars import ContextVar
from dataclasses import replace
from sqlite3 import OperationalError

from nonebot.log import logger

from ..plugin import db
from .embedding import validate_vector
from .models import EmbeddingProvider, EvidenceChunk, RetrievalDiagnostics, RetrievalSettings

_diagnostics: ContextVar[RetrievalDiagnostics | None] = ContextVar("retrieval_diagnostics", default=None)
_CJK_RE = re.compile(r"[\u3400-\u9fff]+")
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9_+.-]{1,60}")
_QUESTION_WORDS = re.compile(
    r"(?:请问|帮我|告诉我|能不能|有没有|可不可以|怎么|如何|什么|哪些|一下|本群|资料库|资料|教程里|是不是|可以|应该)"
)
_STOP_WORDS = frozenset({"the", "what", "how", "does", "with", "and", "for", "can", "you", "please"})
_DOC_COLUMNS = "id, group_id, title, summary, content, source_url, tags_json, updated_at"


def get_last_retrieval_diagnostics() -> RetrievalDiagnostics:
    """Per-task status, so simultaneous groups cannot overwrite each other's result."""
    return _diagnostics.get() or RetrievalDiagnostics()


def _normalized(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def query_terms(query: str) -> list[str]:
    """Use word boundaries plus Chinese n-grams; natural questions need not match verbatim."""
    value = _QUESTION_WORDS.sub(" ", _normalized(query))
    terms = [word for word in _WORD_RE.findall(value) if word not in _STOP_WORDS]
    for run in _CJK_RE.findall(value):
        if len(run) < 2:
            continue
        if len(run) <= 12:
            terms.append(run)
        for size in (3, 2):
            terms.extend(run[index : index + size] for index in range(len(run) - size + 1))
    return list(dict.fromkeys(terms))[:64]


def chunk_text(text: str, settings: RetrievalSettings) -> list[str]:
    """Prefer nearby paragraph/sentence boundaries and retain bounded overlapping context."""
    text = text.replace("\r\n", "\n").strip()
    chunks: list[str] = []
    start = 0
    while start < len(text) and len(chunks) < settings.max_chunks_per_document:
        end = min(len(text), start + settings.chunk_chars)
        if end < len(text):
            floor = start + settings.chunk_chars * 2 // 3
            boundary = max(text.rfind(mark, floor, end) for mark in ("\n", "。", "！", "？", ";", ". "))
            if boundary >= floor:
                end = boundary + 1
        part = text[start:end].strip()
        if part:
            chunks.append(part)
        if end >= len(text):
            break
        start = max(start + 1, end - settings.chunk_overlap)
    return chunks


def _signature(row: dict, settings: RetrievalSettings) -> str:
    content = [row[key] for key in ("title", "summary", "content", "source_url", "tags_json")]
    content.extend((settings.chunk_chars, settings.chunk_overlap, settings.max_chunks_per_document))
    return hashlib.sha256(json.dumps(content, ensure_ascii=False).encode()).hexdigest()


def _document_body(row: dict) -> str:
    # Metadata-only items do not acquire invented body text during indexing.
    body = row["content"].strip() or row["summary"].strip()
    if row["summary"].strip() and row["summary"].strip() not in body:
        body = row["summary"].strip() + "\n\n" + body
    return body


def _citation_id(document_id: int, ordinal: int, title: str, text: str, url: str) -> str:
    digest = hashlib.sha256(json.dumps([title, text, url], ensure_ascii=False).encode()).hexdigest()[:12]
    return f"K{document_id}-{ordinal + 1}-{digest}"


def _lexical_scores(rows: list[dict], query: str) -> dict[str, float]:
    terms = query_terms(query)
    if not terms or not rows:
        return {}
    frequencies: list[Counter] = []
    lengths: list[int] = []
    for row in rows:
        text, title = _normalized(row["text"]), _normalized(row["title"])
        tags = _normalized(row.get("tags_json", ""))
        counts: Counter = Counter()
        for term in terms:
            if term.isascii():
                pattern = r"(?<![a-z0-9_])" + re.escape(term) + r"(?![a-z0-9_])"
                count = (
                    len(re.findall(pattern, text))
                    + 2 * len(re.findall(pattern, title))
                    + len(re.findall(pattern, tags))
                )
            else:
                count = text.count(term) + 2 * title.count(term) + tags.count(term)
            if count:
                counts[term] = count
        frequencies.append(counts)
        lengths.append(max(1, len(text)))
    document_frequency = Counter(term for counts in frequencies for term in counts)
    average_length = sum(lengths) / len(lengths)
    scores: dict[str, float] = {}
    for row, counts, length in zip(rows, frequencies, lengths, strict=True):
        if not counts:
            continue
        bm25 = 0.0
        for term, frequency in counts.items():
            idf = math.log(
                1 + (len(rows) - document_frequency[term] + 0.5) / (document_frequency[term] + 0.5)
            )
            bm25 += idf * frequency * 2.2 / (frequency + 1.2 * (0.25 + 0.75 * length / average_length))
        coverage = len(counts) / len(terms)
        scores[row["citation_id"]] = min(1.0, 0.6 * coverage + 0.4 * bm25 / (bm25 + 2))
    return scores


def _cosine(left: list[float], right: list[float]) -> float:
    numerator = sum(a * b for a, b in zip(left, right, strict=True))
    denominator = math.sqrt(sum(a * a for a in left) * sum(b * b for b in right))
    return max(-1.0, min(1.0, numerator / denominator))


class KnowledgeRetriever:
    def __init__(
        self, settings: RetrievalSettings | None = None, embedding_provider: EmbeddingProvider | None = None
    ):
        self.settings = settings or RetrievalSettings()
        self.embedding_provider = embedding_provider
        self._index_lock = asyncio.Lock()
        self._query_cache: OrderedDict[tuple, tuple[float, list[float]]] = OrderedDict()

    async def initialize(self) -> None:
        """Create derived schema at startup without reading or embedding source text."""
        async with self._index_lock:
            await self._ensure_tables()

    async def _ensure_tables(self) -> None:
        async with db.transaction(immediate=True) as connection:
            await connection.execute("""CREATE TABLE IF NOT EXISTS retrieval_knowledge_documents(
                source_id INTEGER PRIMARY KEY REFERENCES knowledge_items(id) ON DELETE CASCADE,
                group_id INTEGER NOT NULL, signature TEXT NOT NULL, last_seen REAL NOT NULL)""")
            await connection.execute("""CREATE TABLE IF NOT EXISTS retrieval_knowledge_chunks(
                citation_id TEXT PRIMARY KEY,
                source_id INTEGER NOT NULL REFERENCES retrieval_knowledge_documents(source_id) ON DELETE CASCADE,
                group_id INTEGER NOT NULL, ordinal INTEGER NOT NULL, title TEXT NOT NULL,
                text TEXT NOT NULL, url TEXT NOT NULL, tags_json TEXT NOT NULL DEFAULT '[]')""")
            columns = await connection.execute("PRAGMA table_info(retrieval_knowledge_chunks)")
            if "tags_json" not in {row[1] for row in await columns.fetchall()}:
                await connection.execute(
                    "ALTER TABLE retrieval_knowledge_chunks ADD COLUMN tags_json TEXT NOT NULL DEFAULT '[]'"
                )
            await columns.close()
            await connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_retrieval_chunks_group ON retrieval_knowledge_chunks(group_id, source_id)"
            )
            await connection.execute("""CREATE TABLE IF NOT EXISTS retrieval_knowledge_embeddings(
                citation_id TEXT PRIMARY KEY REFERENCES retrieval_knowledge_chunks(citation_id) ON DELETE CASCADE,
                provider_key TEXT NOT NULL, vector_json TEXT NOT NULL, updated_at REAL NOT NULL)""")
            # Removal and edits invalidate text AND vectors immediately, rather
            # than trusting a cached visibility flag until the next index sweep.
            await connection.execute("""CREATE TRIGGER IF NOT EXISTS retrieval_knowledge_source_update
                AFTER UPDATE ON knowledge_items BEGIN
                    DELETE FROM retrieval_knowledge_documents WHERE source_id = old.id;
                END""")

    async def _select_documents(self, group_id: int, query: str) -> list[dict]:
        terms = query_terms(query)[:8]
        selected: list[dict] = []
        if terms:
            predicates = " OR ".join(
                "(title LIKE ? ESCAPE '\\' OR content LIKE ? ESCAPE '\\' OR summary LIKE ? ESCAPE '\\' OR tags_json LIKE ? ESCAPE '\\')"
                for _ in terms
            )
            values: list = [group_id]
            for term in terms:
                escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                values.extend([f"%{escaped}%"] * 4)
            values.append(self.settings.max_documents)
            selected = [
                dict(row)
                for row in await db.fetch_all(
                    f"SELECT {_DOC_COLUMNS} FROM knowledge_items WHERE group_id = ? AND status = 'active' AND ({predicates}) ORDER BY updated_at DESC, id DESC LIMIT ?",
                    tuple(values),
                )
            ]
        recent = await db.fetch_all(
            f"SELECT {_DOC_COLUMNS} FROM knowledge_items WHERE group_id = ? AND status = 'active' ORDER BY updated_at DESC, id DESC LIMIT ?",
            (group_id, self.settings.max_documents),
        )
        seen = {row["id"] for row in selected}
        selected.extend(dict(row) for row in recent if row["id"] not in seen)
        return selected[: self.settings.max_documents]

    async def _sync_index(self, group_id: int, documents: list[dict]) -> list[dict]:
        settings = self.settings
        document_chunks: dict[int, list[tuple]] = {}
        for row in documents:
            # Keep actual source text as evidence. Metadata alone is not a body.
            body = _document_body(row)
            document_chunks[row["id"]] = [
                (
                    _citation_id(row["id"], ordinal, row["title"], text, row["source_url"]),
                    row["id"],
                    group_id,
                    ordinal,
                    row["title"],
                    text,
                    row["source_url"],
                    row["tags_json"],
                )
                for ordinal, text in enumerate(chunk_text(body, settings))
            ]
        # Round-robin ensures long recent documents cannot consume the entire
        # block budget before the first block of other selected sources.
        wanted: list[tuple] = []
        for ordinal in range(settings.max_chunks_per_document):
            for blocks in document_chunks.values():
                if ordinal < len(blocks) and len(wanted) < settings.max_chunks_per_group:
                    wanted.append(blocks[ordinal])
        keep_ids = {block[0] for block in wanted}
        wanted_by_source: dict[int, list[tuple]] = {}
        for block in wanted:
            wanted_by_source.setdefault(block[1], []).append(block)
        now = time.time()
        async with db.transaction(immediate=True) as connection:
            # Re-read sources under the transaction: deletion/edit may have
            # happened while the bounded source list was being assembled.
            for row in documents:
                cursor = await connection.execute(
                    f"SELECT {_DOC_COLUMNS} FROM knowledge_items WHERE id = ? AND group_id = ? AND status = 'active'",
                    (row["id"], group_id),
                )
                fresh = await cursor.fetchone()
                await cursor.close()
                signature = _signature(row, settings)
                if fresh is None or _signature(dict(fresh), settings) != signature:
                    continue
                cursor = await connection.execute(
                    "SELECT signature FROM retrieval_knowledge_documents WHERE source_id = ? AND group_id = ?",
                    (row["id"], group_id),
                )
                existing = await cursor.fetchone()
                await cursor.close()
                if existing is not None and existing[0] != signature:
                    await connection.execute(
                        "DELETE FROM retrieval_knowledge_documents WHERE source_id = ? AND group_id = ?",
                        (row["id"], group_id),
                    )
                await connection.execute(
                    """INSERT INTO retrieval_knowledge_documents(source_id, group_id, signature, last_seen)
                    VALUES (?, ?, ?, ?) ON CONFLICT(source_id) DO UPDATE SET last_seen = excluded.last_seen""",
                    (row["id"], group_id, signature, now),
                )
                for block in wanted_by_source.get(row["id"], []):
                    await connection.execute(
                        """INSERT OR IGNORE INTO retrieval_knowledge_chunks(
                        citation_id, source_id, group_id, ordinal, title, text, url, tags_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        block,
                    )
            indexed = await connection.execute(
                "SELECT citation_id, source_id FROM retrieval_knowledge_chunks WHERE group_id = ?",
                (group_id,),
            )
            for citation_id, _source_id in await indexed.fetchall():
                if citation_id not in keep_ids:
                    await connection.execute(
                        "DELETE FROM retrieval_knowledge_chunks WHERE citation_id = ? AND group_id = ?",
                        (citation_id, group_id),
                    )
            await indexed.close()
            await connection.execute(
                """DELETE FROM retrieval_knowledge_documents WHERE group_id = ? AND NOT EXISTS(
                SELECT 1 FROM retrieval_knowledge_chunks c WHERE c.source_id = retrieval_knowledge_documents.source_id)""",
                (group_id,),
            )
            await connection.execute(
                """DELETE FROM retrieval_knowledge_documents WHERE group_id IN (
                SELECT group_id FROM retrieval_knowledge_documents GROUP BY group_id ORDER BY MAX(last_seen) DESC, group_id
                LIMIT -1 OFFSET ?)""",
                (settings.max_cached_groups,),
            )
        return [
            dict(row)
            for row in await db.fetch_all(
                """SELECT c.* FROM retrieval_knowledge_chunks c
            JOIN knowledge_items k ON k.id = c.source_id AND k.group_id = c.group_id
            WHERE c.group_id = ? AND k.status = 'active' ORDER BY k.updated_at DESC, c.source_id DESC, c.ordinal""",
                (group_id,),
            )
        ]

    async def _query_vector(self, group_id: int, query: str) -> list[float]:
        provider = self.embedding_provider
        assert provider is not None
        key = (group_id, provider.cache_key, hashlib.sha256(query.encode()).hexdigest())
        cached = self._query_cache.get(key)
        if cached and time.monotonic() - cached[0] < 300:
            self._query_cache.move_to_end(key)
            return cached[1]
        vectors = await provider.embed_texts([query])
        if len(vectors) != 1:
            raise ValueError("embedding query count mismatch")
        vector = validate_vector(vectors[0], max_dimensions=self.settings.max_embedding_dimensions)
        self._query_cache[key] = (time.monotonic(), vector)
        while len(self._query_cache) > 32:
            self._query_cache.popitem(last=False)
        return vector

    async def _semantic_scores(
        self, group_id: int, query: str, rows: list[dict], lexical: dict[str, float]
    ) -> dict[str, float]:
        provider = self.embedding_provider
        assert provider is not None
        settings = self.settings
        query_vector = await self._query_vector(group_id, query)
        # Actual response dimensions are also part of cache identity. Providers
        # changing dimension under the same model name cannot reuse old vectors.
        provider_key = f"{provider.cache_key}:d{len(query_vector)}"
        cache_rows = await db.fetch_all(
            """SELECT e.citation_id, e.vector_json FROM retrieval_knowledge_embeddings e
            JOIN retrieval_knowledge_chunks c ON c.citation_id = e.citation_id
            WHERE c.group_id = ? AND e.provider_key = ? LIMIT ?""",
            (group_id, provider_key, settings.embedding_cache_entries),
        )
        allowed = {row["citation_id"] for row in rows}
        vectors: dict[str, list[float]] = {}
        for cached in cache_rows:
            if cached["citation_id"] not in allowed:
                continue
            try:
                vectors[cached["citation_id"]] = validate_vector(
                    json.loads(cached["vector_json"]),
                    max_dimensions=settings.max_embedding_dimensions,
                    dimensions=len(query_vector),
                )
            except (ValueError, TypeError):
                continue
        lookup = {row["citation_id"]: row for row in rows}
        lexical_first = sorted(lexical, key=lambda key: (-lexical[key], key))[
            : settings.embedding_max_chunks_per_request // 2
        ]
        diverse = sorted(rows, key=lambda row: (row["ordinal"], -row["source_id"]))
        order = list(dict.fromkeys([*lexical_first, *(row["citation_id"] for row in diverse)]))
        missing = [lookup[key] for key in order if key not in vectors][
            : settings.embedding_max_chunks_per_request
        ]
        new_vectors: dict[str, list[float]] = {}
        for offset in range(0, len(missing), settings.embedding_batch_size):
            batch = missing[offset : offset + settings.embedding_batch_size]
            embedded = await provider.embed_texts([row["title"][:160] + "\n" + row["text"] for row in batch])
            if len(embedded) != len(batch):
                raise ValueError("embedding document count mismatch")
            for row, raw in zip(batch, embedded, strict=True):
                new_vectors[row["citation_id"]] = validate_vector(
                    raw, max_dimensions=settings.max_embedding_dimensions, dimensions=len(query_vector)
                )
        if new_vectors:
            async with db.transaction(immediate=True) as connection:
                for citation_id, vector in new_vectors.items():
                    # The source can disappear during a network call. INSERT
                    # SELECT avoids resurrecting its derived vector afterwards.
                    await connection.execute(
                        """INSERT INTO retrieval_knowledge_embeddings(citation_id, provider_key, vector_json, updated_at)
                        SELECT citation_id, ?, ?, ? FROM retrieval_knowledge_chunks WHERE citation_id = ? AND group_id = ?
                        ON CONFLICT(citation_id) DO UPDATE SET provider_key = excluded.provider_key,
                        vector_json = excluded.vector_json, updated_at = excluded.updated_at""",
                        (
                            provider_key,
                            json.dumps(vector, separators=(",", ":")),
                            time.time(),
                            citation_id,
                            group_id,
                        ),
                    )
                await connection.execute(
                    """DELETE FROM retrieval_knowledge_embeddings WHERE citation_id IN (
                    SELECT citation_id FROM retrieval_knowledge_embeddings ORDER BY updated_at DESC, citation_id LIMIT -1 OFFSET ?)""",
                    (settings.embedding_cache_entries,),
                )
        vectors.update(new_vectors)
        return {
            key: score
            for key, vector in vectors.items()
            if (score := _cosine(query_vector, vector)) >= settings.semantic_min_score
        }

    async def retrieve_knowledge(self, group_id: int, query: str, *, limit: int = 5) -> list[EvidenceChunk]:
        query = str(query).strip()[:500]
        _diagnostics.set(
            RetrievalDiagnostics(semantic_status="disabled" if self.embedding_provider is None else "pending")
        )
        if group_id <= 0 or not query or limit <= 0:
            return []
        try:
            async with self._index_lock:
                await self._ensure_tables()
                documents = await self._select_documents(group_id, query)
                rows = await self._sync_index(group_id, documents)
        except (RuntimeError, OperationalError) as exc:
            _diagnostics.set(RetrievalDiagnostics(semantic_status="database_unavailable"))
            logger.warning(f"retrieval unavailable group={group_id} error={type(exc).__name__}")
            return []
        lexical = _lexical_scores(rows, query)
        semantic: dict[str, float] = {}
        status = "disabled" if self.embedding_provider is None else "no_corpus"
        if self.embedding_provider is not None and rows:
            try:
                async with asyncio.timeout(self.settings.embedding_timeout_seconds):
                    semantic = await self._semantic_scores(group_id, query, rows, lexical)
                status = "success"
            except TimeoutError:
                status = "timeout"
            except Exception as exc:
                status = "failed"
                logger.warning(f"retrieval semantic fallback group={group_id} error={type(exc).__name__}")
        diagnostics = RetrievalDiagnostics(
            backend="hybrid" if status == "success" else "keyword",
            semantic_status=status,
            documents=len(documents),
            chunks=len(rows),
            keyword_matches=len(lexical),
            semantic_matches=len(semantic),
        )
        _diagnostics.set(diagnostics)
        # Reciprocal rank fusion rewards agreement without pretending lexical
        # BM25 and cosine similarity have the same uncalibrated numeric scale.
        fused: dict[str, float] = {}
        for scores in (lexical, semantic):
            for rank, key in enumerate(sorted(scores, key=lambda key: (-scores[key], key)), 1):
                fused[key] = fused.get(key, 0) + 1 / (60 + rank)
        lookup = {row["citation_id"]: row for row in rows}
        evidence = []
        for key in sorted(
            fused, key=lambda key: (-fused[key], -max(lexical.get(key, 0), semantic.get(key, 0)), key)
        ):
            row = lookup[key]
            evidence.append(
                EvidenceChunk(
                    citation_id=key,
                    source_id=f"knowledge:{row['source_id']}",
                    title=row["title"],
                    text=row["text"],
                    url=row["url"],
                    group_id=group_id,
                    score=round(max(lexical.get(key, 0), semantic.get(key, 0)), 6),
                )
            )
        visible = await self.filter_visible_evidence(group_id, evidence)
        return visible[: min(limit, 10)]

    async def filter_visible_evidence(
        self, group_id: int, evidence: list[EvidenceChunk]
    ) -> list[EvidenceChunk]:
        """Recheck before answer delivery too, if generation has awaited externally."""
        candidates = [item for item in evidence if item.group_id == group_id][
            : self.settings.max_chunks_per_group
        ]
        if not candidates:
            return []
        source_ids = set()
        for item in candidates:
            match = re.fullmatch(r"knowledge:(\d+)", item.source_id)
            if match:
                source_ids.add(int(match.group(1)))
        current: dict[str, tuple] = {}
        # Check authoritative source rows rather than cache membership: another
        # concurrent query may evict a bounded cache while this answer is awaited.
        ordered_ids = sorted(source_ids)
        for offset in range(0, len(ordered_ids), 300):
            batch = ordered_ids[offset : offset + 300]
            placeholders = ",".join("?" for _ in batch)
            rows = await db.fetch_all(
                f"SELECT {_DOC_COLUMNS} FROM knowledge_items WHERE group_id = ? AND status = 'active' AND id IN ({placeholders})",
                (group_id, *batch),
            )
            for raw in rows:
                row = dict(raw)
                for ordinal, text in enumerate(chunk_text(_document_body(row), self.settings)):
                    citation_id = _citation_id(row["id"], ordinal, row["title"], text, row["source_url"])
                    current[citation_id] = (row["id"], row["title"], text, row["source_url"])
        return [
            replace(
                item,
                source_id=f"knowledge:{current[item.citation_id][0]}",
                title=current[item.citation_id][1],
                text=current[item.citation_id][2],
                url=current[item.citation_id][3],
            )
            for item in candidates
            if item.citation_id in current and item.source_id == f"knowledge:{current[item.citation_id][0]}"
        ]
