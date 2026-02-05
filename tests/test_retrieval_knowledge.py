"""Evidence retrieval checks use invented groups/content and a temporary database."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from qqbot_app.community.extended_repository import ExtendedCommunityRepository
from qqbot_app.community.migrations import run_migrations
from qqbot_app.plugin import db
from qqbot_app.retrieval import KnowledgeRetriever, RetrievalSettings, get_last_retrieval_diagnostics
from qqbot_app.retrieval.service import chunk_text


@pytest.fixture
async def repository(tmp_path, monkeypatch):
    original_db = db._db
    if original_db is not None:
        await db.close()
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "retrieval-test.db"))
    monkeypatch.setattr(db, "_PERSIST_HISTORY", False)
    await db.init()
    await run_migrations()
    try:
        yield ExtendedCommunityRepository()
    finally:
        await db.close()
        db._db = original_db


async def add(repository, text, *, group_id=10001, title="群内教程", url="", tags=(), now=100.0):
    return await repository.create_knowledge_item(
        group_id,
        20001,
        source_message_id=0,
        item_type="guide",
        title=title,
        content=text,
        source_url=url,
        tags=tags,
        now=now,
    )


class SemanticProvider:
    """Hand-authored test embeddings model a real semantic-provider boundary."""

    cache_key = "synthetic-semantic-model-v1"

    def __init__(self, *, dimensions=2):
        self.calls = []
        self.dimensions = dimensions

    async def embed_texts(self, texts):
        self.calls.append(list(texts))
        return [
            ([1.0, 0.0] if any(word in text for word in ("车辆", "汽车", "Docker")) else [0.0, 1.0])
            + [0.0] * (self.dimensions - 2)
            for text in texts
        ]


@pytest.mark.asyncio
async def test_chinese_question_uses_terms_and_preserves_group_source_and_stable_citation(repository):
    item = await add(
        repository,
        "Docker 部署步骤：先复制配置文件，再运行 compose 启动服务。",
        url="https://example.org/deploy",
        title="容器启动手册",
    )
    await add(repository, "Docker 部署密钥：不属于第一个群。", group_id=10002)
    service = KnowledgeRetriever()
    first = await service.retrieve_knowledge(10001, "请问 Docker 应该怎么部署？")
    assert len(first) == 1
    assert first[0].source_id == f"knowledge:{item.id}"
    assert first[0].group_id == 10001 and first[0].url == "https://example.org/deploy"
    assert "配置文件" in first[0].text and "密钥" not in first[0].text
    # Re-instantiating the service reconstructs the same stable content identity.
    again = await KnowledgeRetriever().retrieve_knowledge(10001, "Docker 部署")
    assert first[0].citation_id == again[0].citation_id
    assert get_last_retrieval_diagnostics().semantic_status == "disabled"


@pytest.mark.asyncio
async def test_no_match_does_not_return_recent_irrelevant_material(repository):
    await add(repository, "青团需要蒸十分钟。", title="食谱")
    assert await KnowledgeRetriever().retrieve_knowledge(10001, "Docker 服务怎么重启") == []


@pytest.mark.asyncio
async def test_older_matching_source_is_not_lost_to_recent_document_budget(repository):
    wanted = await add(repository, "Docker 部署必须检查配置。", now=1)
    for index in range(8):
        await add(repository, f"水果口味记录第 {index} 次", now=100 + index)
    settings = replace(RetrievalSettings(), max_documents=2)
    evidence = await KnowledgeRetriever(settings).retrieve_knowledge(10001, "Docker 怎么部署")
    assert evidence[0].source_id == f"knowledge:{wanted.id}"
    assert get_last_retrieval_diagnostics().documents <= 2


@pytest.mark.asyncio
async def test_block_limits_and_later_paragraph_retrieval(repository):
    text = "这是背景说明。" * 30 + "\n\nDocker 部署要先确认配置文件。\n\n" + "后续参考内容。" * 30
    await add(repository, text)
    settings = replace(
        RetrievalSettings(),
        chunk_chars=120,
        chunk_overlap=20,
        max_chunks_per_document=5,
        max_chunks_per_group=3,
    )
    service = KnowledgeRetriever(settings)
    evidence = await service.retrieve_knowledge(10001, "Docker 部署配置", limit=10)
    assert evidence and all(len(item.text) <= 120 for item in evidence)
    count = await db.fetch_one("SELECT COUNT(*) FROM retrieval_knowledge_chunks WHERE group_id = ?", (10001,))
    assert count[0] <= 3
    assert len(chunk_text("文字" * 1000, settings)) == 5


@pytest.mark.asyncio
async def test_semantic_synonym_recall_uses_vectors_without_keyword_overlap(repository):
    item = await add(repository, "汽车维护应定期更换机油。", title="维护建议")
    await add(repository, "青团需要蒸十分钟。", title="食谱")
    provider = SemanticProvider()
    evidence = await KnowledgeRetriever(embedding_provider=provider).retrieve_knowledge(10001, "车辆怎么保养")
    assert [entry.source_id for entry in evidence] == [f"knowledge:{item.id}"]
    assert evidence[0].score == 1.0
    diagnostics = get_last_retrieval_diagnostics()
    assert (
        diagnostics.backend == "hybrid"
        and diagnostics.keyword_matches == 0
        and diagnostics.semantic_matches == 1
    )


@pytest.mark.asyncio
async def test_removed_source_immediately_deletes_text_vectors_and_cannot_be_reused(repository):
    item = await add(repository, "Docker 部署的明确步骤。")
    service = KnowledgeRetriever(embedding_provider=SemanticProvider())
    evidence = await service.retrieve_knowledge(10001, "Docker 部署")
    assert evidence
    assert (await db.fetch_one("SELECT COUNT(*) FROM retrieval_knowledge_embeddings"))[0] > 0
    await repository.remove_knowledge_item(10001, item.id)
    assert (await db.fetch_one("SELECT COUNT(*) FROM retrieval_knowledge_chunks"))[0] == 0
    assert (await db.fetch_one("SELECT COUNT(*) FROM retrieval_knowledge_embeddings"))[0] == 0
    assert await service.filter_visible_evidence(10001, evidence) == []
    assert await service.retrieve_knowledge(10001, "Docker 部署") == []


@pytest.mark.asyncio
async def test_deletion_during_embedding_does_not_resurrect_or_return_source(repository):
    item = await add(repository, "Docker 部署步骤。")

    class DeletingProvider(SemanticProvider):
        async def embed_texts(self, texts):
            if len(self.calls) == 1:
                await repository.remove_knowledge_item(10001, item.id)
            return await super().embed_texts(texts)

    evidence = await KnowledgeRetriever(embedding_provider=DeletingProvider()).retrieve_knowledge(
        10001, "Docker 部署"
    )
    assert evidence == []
    assert (await db.fetch_one("SELECT COUNT(*) FROM retrieval_knowledge_embeddings"))[0] == 0


@pytest.mark.asyncio
async def test_edit_invalidates_old_citation_and_vectors(repository):
    item = await add(repository, "Docker 部署旧步骤。")
    service = KnowledgeRetriever(embedding_provider=SemanticProvider())
    first = await service.retrieve_knowledge(10001, "Docker 部署")
    async with db.transaction() as connection:
        await connection.execute(
            "UPDATE knowledge_items SET content = ? WHERE id = ? AND group_id = ?",
            ("Docker 部署新步骤。", item.id, 10001),
        )
    assert await service.filter_visible_evidence(10001, first) == []
    updated = await service.retrieve_knowledge(10001, "Docker 部署")
    assert updated[0].citation_id != first[0].citation_id and "新步骤" in updated[0].text


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["error", "timeout", "nan", "infinity", "dimension"])
async def test_embedding_failure_is_observable_and_keeps_keyword_results(repository, failure):
    await add(repository, "Docker 部署明确步骤。")

    class FailingProvider(SemanticProvider):
        async def embed_texts(self, texts):
            if failure == "error":
                raise RuntimeError("simulated provider failure")
            if failure == "timeout":
                await asyncio.sleep(1)
            if failure in {"nan", "infinity"}:
                return [[float("nan" if failure == "nan" else "inf"), 1.0] for _ in texts]
            if failure == "dimension" and self.calls:
                return [[1.0, 0.0, 0.0] for _ in texts]
            return await super().embed_texts(texts)

    settings = replace(RetrievalSettings(), embedding_timeout_seconds=0.01)
    evidence = await KnowledgeRetriever(settings, FailingProvider()).retrieve_knowledge(10001, "Docker 部署")
    assert evidence and "明确步骤" in evidence[0].text
    diagnostics = get_last_retrieval_diagnostics()
    assert diagnostics.backend == "keyword" and diagnostics.semantic_status == (
        "timeout" if failure == "timeout" else "failed"
    )


@pytest.mark.asyncio
async def test_provider_model_and_dimension_changes_rebuild_cached_vectors(repository):
    await add(repository, "Docker 部署明确步骤。")
    first = SemanticProvider()
    await KnowledgeRetriever(embedding_provider=first).retrieve_knowledge(10001, "Docker 部署")
    same = SemanticProvider()
    await KnowledgeRetriever(embedding_provider=same).retrieve_knowledge(10001, "Docker 部署")
    assert len(same.calls) == 1  # Query only; same document vector is durable.
    changed_dimension = SemanticProvider(dimensions=3)
    await KnowledgeRetriever(embedding_provider=changed_dimension).retrieve_knowledge(10001, "Docker 部署")
    assert len(changed_dimension.calls) == 2
    changed_model = SemanticProvider(dimensions=3)
    changed_model.cache_key = "synthetic-semantic-model-v2"
    await KnowledgeRetriever(embedding_provider=changed_model).retrieve_knowledge(10001, "Docker 部署")
    assert len(changed_model.calls) == 2
    stored = await db.fetch_one("SELECT provider_key FROM retrieval_knowledge_embeddings")
    assert stored[0] == "synthetic-semantic-model-v2:d3"


@pytest.mark.asyncio
async def test_embedding_batches_cache_and_group_index_are_bounded(repository):
    for index in range(5):
        await add(repository, f"Docker 部署步骤第 {index} 条。", now=index)
    settings = replace(
        RetrievalSettings(),
        max_documents=3,
        max_chunks_per_group=3,
        embedding_max_chunks_per_request=3,
        embedding_batch_size=2,
        embedding_cache_entries=2,
        max_cached_groups=1,
    )
    provider = SemanticProvider()
    service = KnowledgeRetriever(settings, provider)
    await service.retrieve_knowledge(10001, "Docker 部署")
    assert all(len(batch) <= 2 for batch in provider.calls)
    assert (await db.fetch_one("SELECT COUNT(*) FROM retrieval_knowledge_embeddings"))[0] <= 2
    assert (await db.fetch_one("SELECT COUNT(*) FROM retrieval_knowledge_chunks"))[0] <= 3
    await add(repository, "Docker 部署第二群步骤。", group_id=10002)
    second = await service.retrieve_knowledge(10002, "Docker 部署")
    assert all(chunk.group_id == 10002 for chunk in second)
    assert (await db.fetch_one("SELECT COUNT(DISTINCT group_id) FROM retrieval_knowledge_documents"))[0] == 1


@pytest.mark.asyncio
async def test_visibility_filter_cannot_accept_another_groups_evidence(repository):
    await add(repository, "Docker 部署步骤。")
    service = KnowledgeRetriever()
    evidence = await service.retrieve_knowledge(10001, "Docker 部署")
    assert await service.filter_visible_evidence(10002, evidence) == []


@pytest.mark.asyncio
async def test_valid_evidence_survives_cache_eviction_by_another_query(repository):
    wanted = await add(repository, "Docker 部署步骤。", now=1)
    await add(repository, "青团蒸十分钟。", title="食谱", now=2)
    settings = replace(RetrievalSettings(), max_documents=1)
    service = KnowledgeRetriever(settings)
    first = await service.retrieve_knowledge(10001, "Docker 部署")
    assert first[0].source_id == f"knowledge:{wanted.id}"
    assert await service.retrieve_knowledge(10001, "青团蒸多久")
    assert (
        await db.fetch_one(
            "SELECT COUNT(*) FROM retrieval_knowledge_chunks WHERE source_id = ?", (wanted.id,)
        )
    )[0] == 0
    assert await service.filter_visible_evidence(10001, first) == first


@pytest.mark.asyncio
async def test_tag_search_uses_metadata_without_inventing_an_evidence_body(repository):
    item = await add(repository, "先复制配置再启动。", tags=("Docker",))
    evidence = await KnowledgeRetriever().retrieve_knowledge(10001, "Docker")
    assert evidence[0].source_id == f"knowledge:{item.id}" and evidence[0].text == "先复制配置再启动。"


@pytest.mark.asyncio
async def test_fts_tags_column_and_legacy_index_upgrade_preserve_sources(repository):
    item = await add(repository, "Docker 部署步骤。", tags=("container",))
    async with db.transaction() as connection:
        await connection.execute(
            "CREATE VIRTUAL TABLE knowledge_items_fts USING fts5(title, summary, content, tags, content='knowledge_items', content_rowid='id', tokenize='trigram')"
        )
    assert await repository.ensure_knowledge_fts() is True
    assert [row.id for row in await repository.search_knowledge(10001, "container")] == [item.id]
    columns = {row[1] for row in await db.fetch_all("PRAGMA table_info(knowledge_items_fts)")}
    assert "tags_json" in columns and "tags" not in columns
    await repository.update_knowledge_tags(10001, item.id, ("compose",))
    assert await repository.search_knowledge(10001, "container") == []
    assert [row.id for row in await repository.search_knowledge(10001, "compose")] == [item.id]
    await repository.remove_knowledge_item(10001, item.id)
    assert await repository.search_knowledge(10001, "compose") == []


@pytest.mark.parametrize(
    "changes",
    [
        {"max_documents": 0},
        {"chunk_overlap": 400},
        {"embedding_timeout_seconds": float("nan")},
        {"semantic_min_score": float("inf")},
    ],
)
def test_invalid_resource_settings_are_rejected(changes):
    with pytest.raises(ValueError):
        replace(RetrievalSettings(), **changes)
