"""Embedding transport tests mock HTTP; no paid provider credentials are used."""

from __future__ import annotations

import asyncio
import json
import math

import httpx
import pytest

from qqbot_app.retrieval.embedding import OpenAICompatibleEmbeddingProvider, validate_vector


@pytest.mark.asyncio
async def test_http_embeddings_send_float_batch_reorder_indexes_and_keep_credentials_out_of_identity():
    calls = []

    async def handle(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0, 2]},
                    {"index": 0, "embedding": [3, 0]},
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAICompatibleEmbeddingProvider(
            "https://example.org/v1", "synthetic-secret", "test-embedding", dimensions=2, client=client
        )
        assert await provider.embed_texts(["hello", "world"]) == [[1.0, 0.0], [0.0, 1.0]]
        assert "synthetic-secret" not in repr(provider) and "synthetic-secret" not in provider.cache_key
        changed = OpenAICompatibleEmbeddingProvider(
            "https://example.org/v1", "another-secret", "test-embedding", dimensions=2
        )
        assert provider.cache_key == changed.cache_key
        assert (
            provider.cache_key
            != OpenAICompatibleEmbeddingProvider(
                "https://example.org/v1", "another-secret", "different-model", dimensions=2
            ).cache_key
        )
        assert (
            provider.cache_key
            != OpenAICompatibleEmbeddingProvider(
                "https://example.org/v1", "another-secret", "test-embedding", dimensions=3
            ).cache_key
        )
    request = calls[0]
    assert str(request.url) == "https://example.org/v1/embeddings"
    assert request.headers["authorization"] == "Bearer synthetic-secret"
    assert json.loads(request.content) == {
        "model": "test-embedding",
        "input": ["hello", "world"],
        "encoding_format": "float",
        "dimensions": 2,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"data": []},
        {"data": [{"index": 0, "embedding": [float("nan"), 0]}]},
        {"data": [{"index": 0, "embedding": [float("inf"), 0]}]},
        {"data": [{"index": 0, "embedding": [0, 0]}]},
        {"data": [{"index": 2, "embedding": [1, 0]}]},
        {"data": [{"index": True, "embedding": [1, 0]}]},
        {"data": [{"index": 0, "embedding": [1, 0, 0]}]},
    ],
)
async def test_http_rejects_invalid_vectors_dimensions_and_indexes(payload):
    # json.dumps allows the malformed NaN/Infinity fixtures deliberately.
    def handle(_request):
        return httpx.Response(200, content=json.dumps(payload), headers={"Content-Type": "application/json"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAICompatibleEmbeddingProvider(
            "https://example.org/v1", "fake", "test", dimensions=2, client=client
        )
        with pytest.raises(ValueError):
            await provider.embed_texts(["text"])


@pytest.mark.asyncio
async def test_http_total_timeout_is_bounded():
    async def handle(_request):
        await asyncio.sleep(1)
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1, 0]}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAICompatibleEmbeddingProvider(
            "https://example.org/v1", "fake", "test", timeout_seconds=0.01, client=client
        )
        with pytest.raises(TimeoutError):
            await provider.embed_texts(["text"])


@pytest.mark.asyncio
async def test_http_does_not_follow_redirects_and_response_size_is_bounded():
    calls = []

    def redirect(request):
        calls.append(request)
        return httpx.Response(302, headers={"location": "https://other.example.org/embeddings"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(redirect), follow_redirects=True) as client:
        provider = OpenAICompatibleEmbeddingProvider("https://example.org/v1", "fake", "test", client=client)
        with pytest.raises(httpx.HTTPStatusError):
            await provider.embed_texts(["text"])
    assert len(calls) == 1

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, content=b"x" * (4 * 1024 * 1024 + 1))
        )
    ) as client:
        provider = OpenAICompatibleEmbeddingProvider("https://example.org/v1", "fake", "test", client=client)
        with pytest.raises(ValueError, match="size limit"):
            await provider.embed_texts(["text"])


@pytest.mark.parametrize("vectors", [[1e308, 1e308], [1e-308, 1e-308]])
def test_extreme_finite_vectors_normalize_without_overflow(vectors):
    normalized = validate_vector(vectors, max_dimensions=2)
    assert all(math.isfinite(value) for value in normalized)
    assert sum(value * value for value in normalized) == pytest.approx(1.0)


@pytest.mark.parametrize(
    "base_url",
    ["https://user:secret@example.org/v1", "https://example.org/v1?api_key=secret", "file:///tmp/example"],
)
def test_credentials_or_unsupported_urls_are_rejected(base_url):
    with pytest.raises(ValueError):
        OpenAICompatibleEmbeddingProvider(base_url, "fake", "test")


@pytest.mark.asyncio
async def test_oversized_inputs_fail_before_http():
    provider = OpenAICompatibleEmbeddingProvider("https://example.org/v1", "fake", "test", max_batch_size=2)
    with pytest.raises(ValueError):
        await provider.embed_texts(["one", "two", "three"])
    with pytest.raises(ValueError):
        await provider.embed_texts(["x" * 4001])
