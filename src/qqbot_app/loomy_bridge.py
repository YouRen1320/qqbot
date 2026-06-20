"""Restricted OpenAI-compatible bridge for Loomy's local OpenCode server.

The bridge deliberately exposes only text chat.  Every tool reported by the
current Loomy runtime is disabled for each request, and each temporary session
is removed after its response has been collected.
"""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import subprocess
import time
import uuid
from dataclasses import dataclass
from typing import Literal, Protocol

import httpx
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

_LOOMY_PROCESS = "/Applications/Loomy.app/Contents/MacOS/Loomy"
_SERVER_RE = re.compile(r"^opencode serve --hostname=127\.0\.0\.1 --port=(\d+)$")
_FIXED_TOOL_IDS = frozenset(
    {
        "invalid",
        "question",
        "bash",
        "read",
        "glob",
        "grep",
        "edit",
        "write",
        "task",
        "webfetch",
        "todowrite",
        "websearch",
        "codesearch",
        "skill",
        "apply_patch",
        "loomy_glasses",
        "loomy_websearch",
        "loomy_config",
        "loomy_soul",
        "loomy_image",
    }
)
_BRIDGE_SYSTEM = (
    "你通过一个仅限文字聊天的安全网关回复 QQ 消息。所有工具均已禁用。"
    "不得声称已经读取文件、操作电脑、访问账号或执行外部动作；只输出最终纯文本回答。"
)


class LoomyUnavailable(RuntimeError):
    """Loomy is closed, restarting, or otherwise unreachable."""


class LoomyProtocolError(RuntimeError):
    """Loomy's local API returned an unexpected response."""


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1, max_length=16_000)


class ChatCompletionRequest(BaseModel):
    # Ignore harmless OpenAI options so the existing LiteLLM caller can use this
    # endpoint, while rejecting streaming and all client-supplied tool access.
    model_config = ConfigDict(extra="ignore")

    model: str = Field(default="loomy", min_length=1, max_length=100)
    messages: list[ChatMessage] = Field(min_length=1, max_length=40)
    stream: bool = False
    tools: list[dict] | None = None


@dataclass(frozen=True)
class BridgeSettings:
    api_key: str
    host: str = "127.0.0.1"
    port: int = 18_766
    backend_timeout: float = 180.0
    max_input_chars: int = 32_000

    @classmethod
    def from_env(cls) -> BridgeSettings:
        api_key = os.getenv("LOOMY_BRIDGE_API_KEY", "").strip()
        if len(api_key) < 32:
            raise ValueError("LOOMY_BRIDGE_API_KEY must contain at least 32 characters")
        host = os.getenv("LOOMY_BRIDGE_HOST", "127.0.0.1").strip()
        if host not in {"127.0.0.1", "localhost"}:
            raise ValueError("LOOMY_BRIDGE_HOST must remain loopback-only")
        port = int(os.getenv("LOOMY_BRIDGE_PORT", "18766"))
        timeout = float(os.getenv("LOOMY_BRIDGE_BACKEND_TIMEOUT", "180"))
        if not 1 <= port <= 65_535:
            raise ValueError("LOOMY_BRIDGE_PORT must be between 1 and 65535")
        if not 5 <= timeout <= 600:
            raise ValueError("LOOMY_BRIDGE_BACKEND_TIMEOUT must be between 5 and 600 seconds")
        return cls(api_key=api_key, host=host, port=port, backend_timeout=timeout)


class CompletionBackend(Protocol):
    async def health(self) -> dict: ...

    async def complete(self, messages: list[ChatMessage]) -> str: ...


class LoomyBackend:
    """Discover Loomy's changing localhost port and call only safe endpoints."""

    def __init__(self, timeout: float = 180.0):
        self.timeout = timeout

    @staticmethod
    def _process_rows() -> list[tuple[int, int, str]]:
        result = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,command="],
            check=True,
            capture_output=True,
            text=True,
            timeout=3,
        )
        rows: list[tuple[int, int, str]] = []
        for raw in result.stdout.splitlines():
            parts = raw.strip().split(maxsplit=2)
            if len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
                continue
            rows.append((int(parts[0]), int(parts[1]), parts[2]))
        return rows

    async def _discover_base_url(self) -> str:
        try:
            rows = await asyncio.to_thread(self._process_rows)
        except (OSError, subprocess.SubprocessError) as exc:
            raise LoomyUnavailable("cannot inspect Loomy process") from exc

        commands = {pid: command for pid, _ppid, command in rows}
        candidates: list[tuple[int, int]] = []
        for pid, ppid, command in rows:
            match = _SERVER_RE.fullmatch(command)
            if match and commands.get(ppid) == _LOOMY_PROCESS:
                candidates.append((pid, int(match.group(1))))

        if not candidates:
            raise LoomyUnavailable("Loomy local server is not running")

        timeout = httpx.Timeout(2.0, connect=1.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            for _pid, port in sorted(candidates, reverse=True):
                base_url = f"http://127.0.0.1:{port}"
                try:
                    response = await client.get(f"{base_url}/global/health")
                    payload = response.json()
                except (httpx.HTTPError, ValueError):
                    continue
                if response.status_code == 200 and payload.get("healthy") is True:
                    return base_url
        raise LoomyUnavailable("Loomy local server did not pass its health check")

    async def health(self) -> dict:
        base_url = await self._discover_base_url()
        async with httpx.AsyncClient(timeout=3.0) as client:
            response = await client.get(f"{base_url}/global/health")
            response.raise_for_status()
            payload = response.json()
        return {"healthy": payload.get("healthy") is True, "version": payload.get("version", "unknown")}

    @staticmethod
    def _build_prompt(messages: list[ChatMessage]) -> tuple[str, str]:
        system_parts = [_BRIDGE_SYSTEM]
        transcript: list[str] = []
        labels = {"user": "用户", "assistant": "助手"}
        for message in messages:
            if message.role == "system":
                system_parts.append(message.content)
            else:
                transcript.append(f"[{labels[message.role]}]\n{message.content}")
        if not transcript:
            raise LoomyProtocolError("at least one user or assistant message is required")
        return "\n\n".join(system_parts), "\n\n".join(transcript)

    async def _disabled_tools(self, client: httpx.AsyncClient, base_url: str) -> dict[str, bool]:
        config_response = await client.get(f"{base_url}/config")
        config_response.raise_for_status()
        configured_model = str(config_response.json().get("model", ""))
        if "/" not in configured_model:
            raise LoomyProtocolError("Loomy did not report a provider/model pair")
        provider, model = configured_model.split("/", 1)
        tools_response = await client.get(
            f"{base_url}/experimental/tool/ids",
            params={"provider": provider, "model": model},
        )
        tools_response.raise_for_status()
        tool_ids = tools_response.json()
        if not isinstance(tool_ids, list) or not all(isinstance(item, str) for item in tool_ids):
            raise LoomyProtocolError("Loomy did not report a valid tool list")
        # Dynamic discovery makes newly added Loomy tools fail closed as well.
        return {tool_id: False for tool_id in _FIXED_TOOL_IDS.union(tool_ids)}

    async def complete(self, messages: list[ChatMessage]) -> str:
        base_url = await self._discover_base_url()
        system_prompt, user_prompt = self._build_prompt(messages)
        timeout = httpx.Timeout(self.timeout, connect=3.0)
        session_id = ""
        async with httpx.AsyncClient(timeout=timeout) as client:
            try:
                disabled_tools = await self._disabled_tools(client, base_url)
                session_response = await client.post(
                    f"{base_url}/session",
                    json={"title": f"QQ bridge {time.strftime('%Y-%m-%d %H:%M:%S')}"},
                )
                session_response.raise_for_status()
                session_id = str(session_response.json().get("id", ""))
                if not session_id.startswith("ses_"):
                    raise LoomyProtocolError("Loomy returned an invalid session ID")

                response = await client.post(
                    f"{base_url}/session/{session_id}/message",
                    json={
                        "agent": "loomy",
                        "system": system_prompt,
                        "tools": disabled_tools,
                        "parts": [{"type": "text", "text": user_prompt}],
                    },
                )
                response.raise_for_status()
                payload = response.json()
                parts = payload.get("parts", [])
                if any(part.get("type") == "tool" for part in parts if isinstance(part, dict)):
                    raise LoomyProtocolError("Loomy attempted a disabled tool call")
                texts = [
                    part.get("text", "").strip()
                    for part in parts
                    if isinstance(part, dict) and part.get("type") == "text"
                ]
                content = "\n".join(text for text in texts if text).strip()
                if not content:
                    raise LoomyProtocolError("Loomy returned no text")
                return content
            except httpx.TimeoutException as exc:
                raise LoomyUnavailable("Loomy request timed out") from exc
            except httpx.HTTPError as exc:
                raise LoomyUnavailable("Loomy local API request failed") from exc
            finally:
                if session_id:
                    try:
                        await client.delete(f"{base_url}/session/{session_id}", timeout=5.0)
                    except httpx.HTTPError:
                        pass


def create_bridge_app(
    settings: BridgeSettings | None = None,
    backend: CompletionBackend | None = None,
) -> FastAPI:
    settings = settings or BridgeSettings.from_env()
    backend = backend or LoomyBackend(settings.backend_timeout)
    semaphore = asyncio.Semaphore(1)
    app = FastAPI(title="Restricted Loomy Bridge", docs_url=None, redoc_url=None, openapi_url=None)

    def authorize(authorization: str | None) -> None:
        expected = f"Bearer {settings.api_key}"
        if authorization is None or not secrets.compare_digest(authorization, expected):
            raise HTTPException(status_code=401, detail="invalid API key")

    @app.get("/health")
    async def health(authorization: str | None = Header(default=None)) -> dict:
        authorize(authorization)
        try:
            loomy = await backend.health()
        except LoomyUnavailable:
            raise HTTPException(status_code=503, detail="Loomy is offline") from None
        return {"status": "ok", "loomy": loomy}

    @app.get("/v1/models")
    async def models(authorization: str | None = Header(default=None)) -> dict:
        authorize(authorization)
        return {"object": "list", "data": [{"id": "loomy", "object": "model", "owned_by": "local"}]}

    @app.post("/v1/chat/completions")
    async def chat_completion(
        request: ChatCompletionRequest,
        authorization: str | None = Header(default=None),
    ) -> dict:
        authorize(authorization)
        if request.stream:
            raise HTTPException(status_code=400, detail="streaming is not supported")
        if request.tools:
            raise HTTPException(status_code=400, detail="tools are not supported")
        if sum(len(message.content) for message in request.messages) > settings.max_input_chars:
            raise HTTPException(status_code=413, detail="message history is too large")

        try:
            await asyncio.wait_for(semaphore.acquire(), timeout=0.05)
        except TimeoutError:
            raise HTTPException(status_code=429, detail="Loomy is busy") from None
        try:
            content = await backend.complete(request.messages)
        except LoomyUnavailable:
            raise HTTPException(status_code=503, detail="Loomy is offline or unavailable") from None
        except LoomyProtocolError:
            raise HTTPException(status_code=502, detail="Loomy returned an invalid response") from None
        finally:
            semaphore.release()

        return {
            "id": f"chatcmpl-loomy-{uuid.uuid4().hex}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": "loomy",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }

    return app


def main() -> None:
    import uvicorn

    settings = BridgeSettings.from_env()
    uvicorn.run(
        create_bridge_app(settings),
        host=settings.host,
        port=settings.port,
        log_level="info",
        access_log=False,
    )


if __name__ == "__main__":
    main()
