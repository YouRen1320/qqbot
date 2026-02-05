"""Bounded OpenAI-compatible embedding transport, separate from chat models."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx


def validate_vector(raw: object, *, max_dimensions: int, dimensions: int | None = None) -> list[float]:
    if not isinstance(raw, list) or not raw or len(raw) > max_dimensions:
        raise ValueError("invalid embedding dimensions")
    if dimensions is not None and len(raw) != dimensions:
        raise ValueError("inconsistent embedding dimensions")
    if any(isinstance(item, bool) or not isinstance(item, (int, float)) for item in raw):
        raise ValueError("embedding contains non-numeric values")
    vector = [float(item) for item in raw]
    if not all(math.isfinite(value) for value in vector) or not any(vector):
        raise ValueError("embedding is non-finite or zero")
    # Scaling before normalization also handles extreme finite responses without
    # overflow in norm/dot-product arithmetic.
    scale = max(abs(value) for value in vector)
    scaled = [value / scale for value in vector]
    norm = math.sqrt(sum(value * value for value in scaled))
    return [value / norm for value in scaled]


@dataclass(frozen=True)
class OpenAICompatibleEmbeddingProvider:
    base_url: str
    api_key: str = field(repr=False)
    model: str
    dimensions: int | None = None
    timeout_seconds: float = 8.0
    max_batch_size: int = 64
    max_dimensions: int = 4096
    client: httpx.AsyncClient | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        url = urlsplit(self.base_url)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("embedding base_url must be a credential-free http(s) URL")
        if not self.model.strip() or not self.api_key.strip():
            raise ValueError("embedding model and api_key are required")
        if not 0 < self.timeout_seconds <= 60 or not 1 <= self.max_batch_size <= 64:
            raise ValueError("invalid embedding request bounds")
        if not 1 <= self.max_dimensions <= 8192:
            raise ValueError("invalid embedding dimension limit")
        if self.dimensions is not None and not 1 <= self.dimensions <= self.max_dimensions:
            raise ValueError("requested embedding dimensions exceed the limit")

    @property
    def cache_key(self) -> str:
        # Credentials never enter persisted cache identity or logs.
        identity = json.dumps([self.base_url.rstrip("/"), self.model, self.dimensions])
        return "http-embedding:" + hashlib.sha256(identity.encode()).hexdigest()[:32]

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if (
            not texts
            or len(texts) > self.max_batch_size
            or any(not text.strip() or len(text) > 4000 for text in texts)
        ):
            raise ValueError("embedding input exceeds batch/text bounds")
        body: dict = {"model": self.model, "input": texts, "encoding_format": "float"}
        if self.dimensions is not None:
            body["dimensions"] = self.dimensions
        async with asyncio.timeout(self.timeout_seconds):
            if self.client is not None:
                return await self._request(self.client, body, len(texts))
            async with httpx.AsyncClient(timeout=self.timeout_seconds, follow_redirects=False) as client:
                return await self._request(client, body, len(texts))

    async def _request(self, client: httpx.AsyncClient, body: dict, count: int) -> list[list[float]]:
        endpoint = self.base_url.rstrip("/") + "/embeddings"
        async with client.stream(
            "POST",
            endpoint,
            json=body,
            headers={"Authorization": f"Bearer {self.api_key}"},
            timeout=self.timeout_seconds,
            follow_redirects=False,
        ) as response:
            response.raise_for_status()
            # Bound response memory even if a compatible endpoint returns garbage.
            data = bytearray()
            async for part in response.aiter_bytes():
                data.extend(part)
                if len(data) > 4 * 1024 * 1024:
                    raise ValueError("embedding response exceeds size limit")
        payload = json.loads(data)
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or len(rows) != count:
            raise ValueError("embedding response count mismatch")
        ordered: dict[int, list[float]] = {}
        expected_dimensions = self.dimensions
        for row in rows:
            if not isinstance(row, dict) or type(row.get("index")) is not int:
                raise ValueError("embedding response lacks an integer index")
            index = row["index"]
            if index in ordered or not 0 <= index < count:
                raise ValueError("embedding response indexes are invalid")
            vector = validate_vector(
                row.get("embedding"), max_dimensions=self.max_dimensions, dimensions=expected_dimensions
            )
            expected_dimensions = len(vector)
            ordered[index] = vector
        return [ordered[index] for index in range(count)]
