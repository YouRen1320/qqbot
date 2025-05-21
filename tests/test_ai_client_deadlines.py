"""Logical deadlines reserve provider recovery time and bound continuation work."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from qqbot_app.plugin import ai_client, db


def response(content="ok", *, finish_reason="stop"):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content, reasoning_content=None, provider_specific_fields={}),
                finish_reason=finish_reason,
            )
        ],
        usage=None,
    )


@pytest.fixture
def providers(monkeypatch):
    """Capture real trace aggregation without initializing a database or reaching a provider."""
    state = {"requests": [], "traces": []}
    for name, fallback in (("default", "secondary"), ("secondary", "tertiary"), ("tertiary", None)):
        monkeypatch.setitem(
            ai_client._PROFILES,
            name,
            {
                "api_key": f"{name}-key",
                "api_keys": (f"{name}-key", f"{name}-spare"),
                "api_base": f"https://{name}.test/v1",
                "model": f"{name}-model",
                "fallback": fallback,
            },
        )
    monkeypatch.setattr(ai_client, "_FALLBACK_BREAKER_THRESHOLD", 0)
    monkeypatch.setattr(ai_client, "_TIMEOUT", 30)

    def capture_request(**values):
        state["requests"].append(values)

        async def noop():
            pass

        return noop()

    original_persist = ai_client._RequestTrace.persist

    def capture_trace(trace, status, *, error_type=""):
        state["traces"].append(trace)
        original_persist(trace, status, error_type=error_type)

    monkeypatch.setattr(db, "log_ai_request", capture_request)
    monkeypatch.setattr(db, "fire_and_forget", lambda coroutine, **_kwargs: coroutine.close())
    monkeypatch.setattr(ai_client._RequestTrace, "persist", capture_trace)
    return state


async def test_slow_primary_leaves_time_for_successful_fallback(providers, monkeypatch):
    calls = []

    async def complete(**kwargs):
        calls.append(kwargs)
        if kwargs["api_base"] == "https://default.test/v1":
            await asyncio.Event().wait()
        return response("备用模型接住了")

    monkeypatch.setattr(ai_client, "acompletion", complete)
    started = time.monotonic()
    result = await ai_client.chat_completion(
        [],
        route_mode="casual",
        request_timeout_seconds=0.18,
        max_provider_fallbacks=1,
        max_keys_per_provider=1,
        provider_retries=0,
    )

    assert result == "备用模型接住了"
    assert time.monotonic() - started < 0.18
    assert [call["api_base"] for call in calls] == ["https://default.test/v1", "https://secondary.test/v1"]
    assert all(call["num_retries"] == 0 for call in calls)
    assert [attempt.status for attempt in providers["traces"][0].attempts] == ["timeout", "success"]
    request = providers["requests"][0]
    assert request["status"] == "success"
    assert request["final_profile"] == "secondary"
    assert request["attempt_count"] == 2
    assert request["fallback_count"] == 1
    assert request["error_type"] == ""


async def test_all_slow_providers_remain_inside_total_deadline(providers, monkeypatch):
    calls = []

    async def complete(**kwargs):
        calls.append(kwargs["api_base"])
        await asyncio.Event().wait()

    monkeypatch.setattr(ai_client, "acompletion", complete)
    started = time.monotonic()
    result = await ai_client.chat_completion(
        [],
        request_timeout_seconds=0.16,
        max_provider_fallbacks=1,
        max_keys_per_provider=1,
        provider_retries=0,
    )

    assert result is None
    assert time.monotonic() - started < 0.26
    assert calls == ["https://default.test/v1", "https://secondary.test/v1"]
    assert [attempt.status for attempt in providers["traces"][0].attempts] == ["timeout", "timeout"]
    request = providers["requests"][0]
    assert request["status"] == "timeout"
    assert request["error_type"] == "total_deadline"
    assert request["fallback_count"] == 1


async def test_caller_cancel_is_propagated_without_starting_fallback(providers, monkeypatch):
    started = asyncio.Event()
    calls = []

    async def complete(**kwargs):
        calls.append(kwargs["api_base"])
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(ai_client, "acompletion", complete)
    task = asyncio.create_task(
        ai_client.chat_completion(
            [], request_timeout_seconds=1, max_provider_fallbacks=1, max_keys_per_provider=1, provider_retries=0
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert calls == ["https://default.test/v1"]
    assert [attempt.status for attempt in providers["traces"][0].attempts] == ["cancelled"]
    request = providers["requests"][0]
    assert request["status"] == "cancelled"
    assert request["error_type"] == "caller_cancelled"
    assert request["fallback_count"] == 0


async def test_continuation_shares_remaining_budget_and_can_fall_back(providers, monkeypatch):
    calls = []

    async def complete(**kwargs):
        calls.append(kwargs["api_base"])
        if len(calls) == 1:
            return response("完整一句。半", finish_reason="length")
        if kwargs["api_base"] == "https://default.test/v1":
            await asyncio.Event().wait()
        return response("句。")

    monkeypatch.setattr(ai_client, "acompletion", complete)
    result = await ai_client.chat_completion(
        [],
        max_tokens=240,
        continue_on_length=True,
        request_timeout_seconds=0.18,
        max_provider_fallbacks=1,
        max_keys_per_provider=1,
        provider_retries=0,
    )

    assert result == "完整一句。半句。"
    assert calls == ["https://default.test/v1", "https://default.test/v1", "https://secondary.test/v1"]
    assert [attempt.status for attempt in providers["traces"][0].attempts] == ["success", "timeout", "success"]
    assert providers["requests"][0]["fallback_count"] == 1
    assert providers["requests"][0]["status"] == "success"


async def test_continuation_does_not_reset_logical_deadline(providers, monkeypatch):
    calls = []

    async def complete(**kwargs):
        calls.append(kwargs["api_base"])
        if len(calls) == 1:
            await asyncio.sleep(0.10)
            return response("完整一句。半", finish_reason="length")
        await asyncio.Event().wait()

    monkeypatch.setattr(ai_client, "acompletion", complete)
    started = time.monotonic()
    result = await ai_client.chat_completion(
        [],
        max_tokens=240,
        continue_on_length=True,
        request_timeout_seconds=0.22,
        max_provider_fallbacks=1,
        max_keys_per_provider=1,
        provider_retries=0,
    )

    assert result is None
    assert time.monotonic() - started < 0.29
    assert calls == ["https://default.test/v1", "https://default.test/v1", "https://secondary.test/v1"]
    assert [attempt.status for attempt in providers["traces"][0].attempts] == ["success", "timeout", "timeout"]
    assert providers["requests"][0]["error_type"] == "total_deadline"


async def test_continuation_cannot_extend_initial_provider_allowance(providers, monkeypatch):
    calls = []

    async def complete(**kwargs):
        calls.append(kwargs["api_base"])
        if len(calls) == 1:
            return response("")
        if len(calls) == 2:
            return response("完整一句。半", finish_reason="length")
        return response("")

    monkeypatch.setattr(ai_client, "acompletion", complete)
    result = await ai_client.chat_completion(
        [],
        max_tokens=240,
        continue_on_length=True,
        request_timeout_seconds=0.18,
        max_provider_fallbacks=1,
        max_keys_per_provider=1,
        provider_retries=0,
    )

    assert result == "完整一句。"
    assert calls == ["https://default.test/v1", "https://secondary.test/v1", "https://secondary.test/v1"]
    assert providers["requests"][0]["fallback_count"] == 1


async def test_native_media_retains_capability_filter_on_deadline(providers, monkeypatch):
    calls = []
    monkeypatch.setitem(
        ai_client._PROFILES,
        "omni",
        {
            "api_key": "dots-key",
            "api_base": "https://dots.test/v1",
            "model": "dots3-note-prev",
            "fallback": "secondary",
        },
    )
    monkeypatch.setattr(ai_client.omni_circuit, "is_open", lambda: False)

    async def native_media(**kwargs):
        calls.append(kwargs)
        await asyncio.Event().wait()

    async def unexpected_text(**_kwargs):
        pytest.fail("A text-only fallback cannot consume a native video request")

    monkeypatch.setattr(ai_client, "_call_dots_multimodal", native_media)
    monkeypatch.setattr(ai_client, "acompletion", unexpected_text)
    result = await ai_client.chat_completion(
        [{"role": "user", "content": [{"type": "video_url", "video_url": {"url": "https://media.test/a.mp4"}}]}],
        profile="omni",
        capability="video",
        request_timeout_seconds=0.04,
        max_provider_fallbacks=1,
        max_keys_per_provider=1,
        provider_retries=0,
    )

    assert result is None
    assert len(calls) == 1
    assert calls[0]["messages"][0]["content"][0]["type"] == "video_url"
    assert providers["requests"][0]["status"] == "timeout"
    assert providers["requests"][0]["fallback_count"] == 0
