"""Security and compatibility checks for the local Loomy bridge."""

import asyncio

import httpx

from qqbot_app.loomy_bridge import BridgeSettings, ChatMessage, create_bridge_app


class FakeBackend:
    def __init__(self):
        self.calls = 0

    async def health(self) -> dict:
        return {"healthy": True, "version": "test"}

    async def complete(self, messages: list[ChatMessage]) -> str:
        self.calls += 1
        return f"echo:{messages[-1].content}"


def _settings() -> BridgeSettings:
    return BridgeSettings(api_key="k" * 32, backend_timeout=10)


async def test_bridge_requires_bearer_key_and_returns_openai_shape():
    backend = FakeBackend()
    transport = httpx.ASGITransport(app=create_bridge_app(_settings(), backend))
    async with httpx.AsyncClient(transport=transport, base_url="http://bridge.test") as client:
        unauthorized = await client.post(
            "/v1/chat/completions",
            json={"model": "loomy", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert unauthorized.status_code == 401

        response = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {_settings().api_key}"},
            json={"model": "loomy", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "echo:hi"
    assert backend.calls == 1


async def test_bridge_rejects_streaming_tools_and_oversized_history():
    backend = FakeBackend()
    settings = BridgeSettings(api_key="k" * 32, backend_timeout=10, max_input_chars=4)
    transport = httpx.ASGITransport(app=create_bridge_app(settings, backend))
    headers = {"Authorization": f"Bearer {settings.api_key}"}
    async with httpx.AsyncClient(transport=transport, base_url="http://bridge.test") as client:
        streaming = await client.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": "loomy", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
        )
        tools = await client.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": "loomy",
                "tools": [{"type": "function"}],
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        oversized = await client.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": "loomy", "messages": [{"role": "user", "content": "hello"}]},
        )
    assert streaming.status_code == 400
    assert tools.status_code == 400
    assert oversized.status_code == 413
    assert backend.calls == 0


async def test_bridge_allows_only_one_active_completion():
    started = asyncio.Event()
    release = asyncio.Event()

    class SlowBackend(FakeBackend):
        async def complete(self, messages: list[ChatMessage]) -> str:
            started.set()
            await release.wait()
            return "done"

    backend = SlowBackend()
    settings = _settings()
    transport = httpx.ASGITransport(app=create_bridge_app(settings, backend))
    headers = {"Authorization": f"Bearer {settings.api_key}"}
    payload = {"model": "loomy", "messages": [{"role": "user", "content": "hi"}]}
    async with httpx.AsyncClient(transport=transport, base_url="http://bridge.test") as client:
        first = asyncio.create_task(client.post("/v1/chat/completions", headers=headers, json=payload))
        await started.wait()
        second = await client.post("/v1/chat/completions", headers=headers, json=payload)
        release.set()
        first_response = await first
    assert second.status_code == 429
    assert first_response.status_code == 200
