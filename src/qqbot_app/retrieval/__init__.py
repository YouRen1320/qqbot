"""Group-scoped retrieval; keyword works without an embedding account."""

from .embedding import OpenAICompatibleEmbeddingProvider
from .models import EmbeddingProvider, EvidenceChunk, RetrievalDiagnostics, RetrievalSettings
from .service import KnowledgeRetriever, get_last_retrieval_diagnostics

_retriever = KnowledgeRetriever()


def configure_retrieval(
    *, settings: RetrievalSettings | None = None, embedding_provider: EmbeddingProvider | None = None
) -> KnowledgeRetriever:
    global _retriever
    _retriever = KnowledgeRetriever(settings or RetrievalSettings(), embedding_provider)
    return _retriever


async def retrieve_knowledge(group_id: int, query: str, *, limit: int = 5) -> list[EvidenceChunk]:
    return await _retriever.retrieve_knowledge(group_id, query, limit=limit)


async def filter_visible_evidence(group_id: int, evidence: list[EvidenceChunk]) -> list[EvidenceChunk]:
    return await _retriever.filter_visible_evidence(group_id, evidence)


__all__ = [
    "EmbeddingProvider",
    "EvidenceChunk",
    "KnowledgeRetriever",
    "OpenAICompatibleEmbeddingProvider",
    "RetrievalDiagnostics",
    "RetrievalSettings",
    "configure_retrieval",
    "filter_visible_evidence",
    "get_last_retrieval_diagnostics",
    "retrieve_knowledge",
]
