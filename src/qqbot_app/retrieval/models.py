"""Evidence and resource limits shared by keyword and semantic retrieval."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class EvidenceChunk:
    citation_id: str
    source_id: str
    title: str
    text: str
    url: str
    group_id: int
    score: float


@dataclass(frozen=True)
class RetrievalSettings:
    max_documents: int = 200
    chunk_chars: int = 700
    chunk_overlap: int = 80
    max_chunks_per_document: int = 24
    max_chunks_per_group: int = 1200
    max_cached_groups: int = 8
    embedding_batch_size: int = 16
    embedding_max_chunks_per_request: int = 48
    embedding_timeout_seconds: float = 8.0
    max_embedding_dimensions: int = 4096
    embedding_cache_entries: int = 256
    semantic_min_score: float = 0.45

    def __post_init__(self) -> None:
        bounds = {
            "max_documents": (1, 500),
            "chunk_chars": (80, 2000),
            "max_chunks_per_document": (1, 64),
            "max_chunks_per_group": (1, 4000),
            "max_cached_groups": (1, 32),
            "embedding_batch_size": (1, 64),
            "embedding_max_chunks_per_request": (1, 256),
            "max_embedding_dimensions": (1, 8192),
            "embedding_cache_entries": (1, 2000),
        }
        for field, (minimum, maximum) in bounds.items():
            value = getattr(self, field)
            if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
                raise ValueError(f"{field} must be between {minimum} and {maximum}")
        if not 0 <= self.chunk_overlap < self.chunk_chars // 2:
            raise ValueError("chunk_overlap must be smaller than half of chunk_chars")
        if not 0 < self.embedding_timeout_seconds <= 60:
            raise ValueError("embedding_timeout_seconds must be between 0 and 60")
        if not 0 <= self.semantic_min_score <= 1:
            raise ValueError("semantic_min_score must be between 0 and 1")


class EmbeddingProvider(Protocol):
    """Real text embeddings; cache_key identifies endpoint/model/config, never secrets."""

    @property
    def cache_key(self) -> str: ...

    async def embed_texts(self, texts: list[str]) -> list[list[float]]: ...


@dataclass(frozen=True)
class RetrievalDiagnostics:
    backend: str = "keyword"
    semantic_status: str = "disabled"
    documents: int = 0
    chunks: int = 0
    keyword_matches: int = 0
    semantic_matches: int = 0
