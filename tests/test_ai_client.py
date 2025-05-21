"""Provider routing and agent fallback regressions."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from qqbot_app.plugin import ai_client


def _response(
    content="ok",
    tool_calls=None,
    reasoning_content=None,
    *,
    finish_reason="stop",
):
    message = SimpleNamespace(
        content=content,
        tool_calls=tool_calls or [],
        reasoning_content=reasoning_content,
        provider_specific_fields={},
    )
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason=finish_reason)],
        usage=None,
    )


def _tool_call(call_id="call-1", name="mute_user", arguments='{"user_id": 123}'):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=arguments),
    )


@pytest.mark.asyncio
async def test_chat_completion_falls_back_on_empty_primary(monkeypatch):
    calls = []

    async def fake_completion(**kwargs):
        calls.append(kwargs)
        if kwargs["api_base"] == ai_client._PROFILES["default"]["api_base"]:
            return _response(content="")
        return _response(content="fallback reply")

    monkeypatch.setattr(ai_client, "acompletion", fake_completion)
    monkeypatch.setitem(ai_client._PROFILES["default"], "api_key", "primary")
    monkeypatch.setitem(
        ai_client._PROFILES,
        "fallback",
        {"api_key": "sol", "api_base": "https://sol.test/v1", "model": "sol", "fallback": None},
    )
    monkeypatch.setitem(ai_client._PROFILES["default"], "fallback", "fallback")

    result = await ai_client.chat_completion([], profile="default")

    assert result == "fallback reply"
    assert [call["api_base"] for call in calls] == [
        ai_client._PROFILES["default"]["api_base"],
        "https://sol.test/v1",
    ]


@pytest.mark.asyncio
async def test_chat_completion_continues_once_after_length_limit(monkeypatch):
    calls = []
    responses = iter(
        [
            _response(content="第一句。叶片还沾", finish_reason="length"),
            _response(content="着晨露。", finish_reason="stop"),
        ]
    )

    async def fake_completion(**kwargs):
        calls.append(kwargs)
        return next(responses)

    monkeypatch.setattr(ai_client, "acompletion", fake_completion)
    monkeypatch.setitem(ai_client._PROFILES["default"], "api_key", "test-key")
    monkeypatch.setitem(ai_client._PROFILES["default"], "fallback", None)

    result = await ai_client.chat_completion(
        [{"role": "user", "content": "增加细节"}],
        profile="default",
        max_tokens=240,
        continue_on_length=True,
    )

    assert result == "第一句。叶片还沾着晨露。"
    assert len(calls) == 2
    assert calls[1]["messages"][-2] == {
        "role": "assistant",
        "content": "第一句。叶片还沾",
    }
    assert "直接继续" in calls[1]["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_chat_completion_drops_tail_if_bounded_continuation_is_also_cut(monkeypatch):
    responses = iter(
        [
            _response(content="完整一句。半", finish_reason="length"),
            _response(content="句话。又断", finish_reason="length"),
        ]
    )

    async def fake_completion(**_kwargs):
        return next(responses)

    monkeypatch.setattr(ai_client, "acompletion", fake_completion)
    monkeypatch.setitem(ai_client._PROFILES["default"], "api_key", "test-key")
    monkeypatch.setitem(ai_client._PROFILES["default"], "fallback", None)

    result = await ai_client.chat_completion(
        [{"role": "user", "content": "继续"}],
        profile="default",
        max_tokens=5,
        continue_on_length=True,
    )

    assert result == "完整一句。半句话。"


def test_token_cap_is_length_limit_fallback_when_provider_omits_reason():
    assert ai_client._is_length_limited(
        finish_reason="",
        completion_tokens=240,
        max_tokens=240,
    )
    assert not ai_client._is_length_limited(
        finish_reason="stop",
        completion_tokens=239,
        max_tokens=240,
    )


@pytest.mark.asyncio
async def test_chat_completion_uses_four_provider_chain(monkeypatch):
    calls = []

    async def fake_completion(**kwargs):
        calls.append(kwargs)
        if kwargs["api_base"] != "https://deepseek.test/v1":
            return _response(content="")
        return _response(content="deepseek reply")

    monkeypatch.setattr(ai_client, "acompletion", fake_completion)
    monkeypatch.setitem(
        ai_client._PROFILES,
        "default",
        {
            "api_key": "dots-key",
            "api_base": "https://dots.test/v1",
            "model": "dots3-note-prev",
            "fallback": "secondary",
        },
    )
    monkeypatch.setitem(
        ai_client._PROFILES,
        "secondary",
        {
            "api_key": "grok-key",
            "api_base": "https://speed.test/v1",
            "model": "grok-4.5",
            "fallback": "tertiary",
        },
    )
    monkeypatch.setitem(
        ai_client._PROFILES,
        "tertiary",
        {
            "api_key": "claude-key",
            "api_base": "https://claude.test/v1",
            "model": "claude-sonnet-4-5",
            "fallback": "fallback",
        },
    )
    monkeypatch.setitem(
        ai_client._PROFILES,
        "fallback",
        {
            "api_key": "deepseek-key",
            "api_base": "https://deepseek.test/v1",
            "model": "deepseek-v4-flash",
            "fallback": None,
        },
    )

    result = await ai_client.chat_completion([], profile="default")

    assert result == "deepseek reply"
    assert [call["api_base"] for call in calls] == [
        "https://dots.test/v1",
        "https://speed.test/v1",
        "https://claude.test/v1",
        "https://deepseek.test/v1",
    ]


@pytest.mark.asyncio
async def test_optimized_request_caps_fallbacks_and_disables_internal_retry(monkeypatch):
    calls = []
    persisted = []

    async def fake_completion(**kwargs):
        calls.append(kwargs)
        return _response(content="")

    monkeypatch.setattr(ai_client, "acompletion", fake_completion)
    monkeypatch.setattr(
        ai_client._RequestTrace,
        "persist",
        lambda self, status, *, error_type="": persisted.append(
            (status, error_type, len(self.attempts))
        ),
    )
    for name, fallback in (("default", "secondary"), ("secondary", "tertiary"), ("tertiary", None)):
        key = f"{name}-key"
        monkeypatch.setitem(
            ai_client._PROFILES,
            name,
            {
                "api_key": key,
                "api_keys": (key, f"{key}-spare") if name == "default" else (key,),
                "api_base": f"https://{name}.test/v1",
                "model": f"{name}-model",
                "fallback": fallback,
            },
        )

    result = await ai_client.chat_completion(
        [],
        profile="default",
        route_mode="casual",
        max_provider_fallbacks=1,
        max_keys_per_provider=1,
        provider_retries=0,
    )

    assert result is None
    assert [call["api_base"] for call in calls] == [
        "https://default.test/v1",
        "https://secondary.test/v1",
    ]
    assert all(call["num_retries"] == 0 for call in calls)
    assert calls[0]["api_key"] in {"default-key", "default-key-spare"}
    assert persisted == [("failed", "", 2)]


@pytest.mark.asyncio
async def test_logical_request_deadline_is_recorded_without_provider_cascade(monkeypatch):
    persisted = []

    async def slow_completion(**_kwargs):
        await asyncio.sleep(1)
        return _response()

    monkeypatch.setattr(ai_client, "acompletion", slow_completion)
    monkeypatch.setitem(
        ai_client._PROFILES,
        "default",
        {
            "api_key": "test-key",
            "api_base": "https://slow.test/v1",
            "model": "slow-model",
            "fallback": None,
        },
    )
    monkeypatch.setattr(
        ai_client._RequestTrace,
        "persist",
        lambda self, status, *, error_type="": persisted.append(
            (status, error_type, [item.status for item in self.attempts])
        ),
    )

    result = await ai_client.chat_completion(
        [],
        request_timeout_seconds=0.01,
        max_provider_fallbacks=0,
        provider_retries=0,
    )

    assert result is None
    assert persisted == [("timeout", "total_deadline", ["timeout"])]


@pytest.mark.asyncio
async def test_dots_uses_documented_header_and_thinking_switch(monkeypatch):
    calls = []

    async def fake_completion(**kwargs):
        calls.append(kwargs)
        return _response(reasoning_content="thinking")

    monkeypatch.setattr(ai_client, "acompletion", fake_completion)
    monkeypatch.setitem(
        ai_client._PROFILES,
        "default",
        {
            "api_key": "dots-key",
            "api_base": "https://note3-prev-api.askdiandian.com/v1",
            "model": "dots3-note-prev",
            "fallback": None,
        },
    )

    await ai_client.chat_completion([], profile="default", thinking="enabled", reasoning_effort="high")

    assert calls[0]["extra_headers"] == {"api-key": "dots-key"}
    assert calls[0]["extra_body"] == {"chat_template_kwargs": {"enable_thinking": True}}
    assert "reasoning_effort" not in calls[0]


@pytest.mark.asyncio
async def test_dots_native_video_uses_documented_content_and_key_header(monkeypatch):
    calls = []

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [
                    {
                        "message": {
                            "content": "video understood",
                            "reasoning_content": "thinking",
                        }
                    }
                ],
                "usage": {},
            }

    class Client:
        async def post(self, url, **kwargs):
            calls.append((url, kwargs))
            return Response()

    monkeypatch.setattr(ai_client, "get_shared_client", lambda: Client())
    monkeypatch.setitem(
        ai_client._PROFILES,
        "omni",
        {
            "api_key": "dots-key",
            "api_keys": ("dots-key",),
            "api_base": "https://note3-prev-api.askdiandian.com/v1",
            "model": "dots3-note-prev",
            "fallback": None,
        },
    )
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "video_url", "video_url": {"url": "https://media.test/a.mp4"}},
                {"type": "text", "text": "总结"},
            ],
        }
    ]

    result = await ai_client.chat_completion(
        messages,
        profile="omni",
        thinking="enabled",
        capability="video",
    )

    assert result == "video understood"
    _, request = calls[0]
    assert request["headers"]["api-key"] == "dots-key"
    assert request["json"]["messages"] == messages
    assert request["json"]["chat_template_kwargs"] == {"enable_thinking": True}


@pytest.mark.asyncio
async def test_primary_key_pool_rotates_after_retryable_failure(monkeypatch):
    calls = []

    async def fake_completion(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise ai_client.AuthenticationError(
                "bad key",
                llm_provider="openai",
                model="dots3-note-prev",
            )
        return _response(content="second key works")

    monkeypatch.setattr(ai_client, "acompletion", fake_completion)
    monkeypatch.setitem(
        ai_client._PROFILES,
        "default",
        {
            "api_key": "key-a",
            "api_keys": ("key-a", "key-b", "key-c"),
            "api_base": "https://note3-prev-api.askdiandian.com/v1",
            "model": "dots3-note-prev",
            "fallback": None,
        },
    )
    ai_client._key_pool_cursor["default"] = 0

    result = await ai_client.chat_completion([], profile="default", thinking="enabled")

    assert result == "second key works"
    assert [call["api_key"] for call in calls] == ["key-a", "key-b"]
    assert [call["extra_headers"]["api-key"] for call in calls] == ["key-a", "key-b"]


@pytest.mark.asyncio
async def test_agent_fallback_does_not_repeat_completed_tool(monkeypatch):
    calls = []
    tool = _tool_call()

    async def fake_completion(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return _response(content="", tool_calls=[tool])
        if len(calls) in {2, 3}:
            raise RuntimeError("primary unavailable")
        return _response(content="操作结果已确认")

    executed = []

    async def handler(args):
        executed.append(args)
        return "工具成功"

    monkeypatch.setattr(ai_client, "acompletion", fake_completion)
    monkeypatch.setitem(ai_client._PROFILES["agent"], "api_key", "claude")
    monkeypatch.setitem(ai_client._PROFILES["agent"], "fallback", "secondary")
    monkeypatch.setitem(
        ai_client._PROFILES,
        "secondary",
        {
            "api_key": "claude",
            "api_base": "https://claude.test/v1",
            "model": "claude-sonnet-4-5",
            "fallback": "fallback",
        },
    )
    monkeypatch.setitem(
        ai_client._PROFILES,
        "fallback",
        {"api_key": "sol", "api_base": "https://sol.test/v1", "model": "sol", "fallback": None},
    )
    messages = [{"role": "user", "content": "禁言 123"}]

    result, completed = await ai_client.chat_with_tools(
        messages,
        tools=[{"type": "function", "function": {"name": "mute_user"}}],
        tool_handlers={"mute_user": handler},
        profile="agent",
    )

    assert result == "操作结果已确认"
    assert len(executed) == 1
    assert completed == [{"name": "mute_user", "args": {"user_id": 123}, "result": "工具成功"}]
    assert any(item.get("role") == "assistant" and item.get("tool_calls") for item in messages)
    assert any(item.get("role") == "tool" and item.get("tool_call_id") == "call-1" for item in messages)
    assert len(calls) == 4


@pytest.mark.asyncio
async def test_deepseek_casual_explicitly_disables_thinking(monkeypatch):
    calls = []

    async def fake_completion(**kwargs):
        calls.append(kwargs)
        return _response()

    monkeypatch.setattr(ai_client, "acompletion", fake_completion)
    monkeypatch.setitem(ai_client._PROFILES["default"], "api_key", "test-key")
    monkeypatch.setitem(ai_client._PROFILES["default"], "api_base", "https://api.deepseek.com")
    monkeypatch.setitem(ai_client._PROFILES["default"], "model", "deepseek-v4-flash")
    monkeypatch.setitem(ai_client._PROFILES["default"], "fallback", None)

    await ai_client.chat_completion(
        [],
        profile="default",
        thinking="disabled",
        reasoning_effort=None,
        temperature=1.2,
    )

    assert calls[0].get("extra_body", {}).get("thinking") == {"type": "disabled"}
    assert calls[0]["temperature"] == 1.2
    assert "reasoning_effort" not in calls[0]


@pytest.mark.asyncio
async def test_deepseek_detailed_enables_thinking_without_temperature(monkeypatch):
    calls = []

    async def fake_completion(**kwargs):
        calls.append(kwargs)
        return _response()

    monkeypatch.setattr(ai_client, "acompletion", fake_completion)
    monkeypatch.setitem(ai_client._PROFILES["pro"], "api_key", "test-key")
    monkeypatch.setitem(ai_client._PROFILES["pro"], "api_base", "https://api.deepseek.com")
    monkeypatch.setitem(ai_client._PROFILES["pro"], "model", "deepseek-v4-flash")
    monkeypatch.setitem(ai_client._PROFILES["pro"], "fallback", None)

    await ai_client.chat_completion(
        [],
        profile="pro",
        thinking="enabled",
        reasoning_effort="high",
        temperature=None,
    )

    assert calls[0].get("extra_body", {}).get("thinking") == {"type": "enabled"}
    assert calls[0].get("extra_body", {}).get("reasoning_effort") == "high"
    assert "temperature" not in calls[0]


@pytest.mark.asyncio
async def test_fallback_rebuilds_provider_kwargs(monkeypatch):
    calls = []

    async def fake_completion(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return _response(content="")
        return _response(content="fallback")

    monkeypatch.setattr(ai_client, "acompletion", fake_completion)
    monkeypatch.setitem(
        ai_client._PROFILES,
        "default",
        {
            "api_key": "deepseek-key",
            "api_base": "https://api.deepseek.com",
            "model": "deepseek-v4-flash",
            "fallback": "fallback",
        },
    )
    monkeypatch.setitem(
        ai_client._PROFILES,
        "fallback",
        {
            "api_key": "other-key",
            "api_base": "https://other.example/v1",
            "model": "other-model",
            "fallback": None,
        },
    )

    result = await ai_client.chat_completion([], thinking="disabled", temperature=1.2)

    assert result == "fallback"
    assert calls[0].get("extra_body", {}).get("thinking") == {"type": "disabled"}
    assert "extra_body" not in calls[1]
    assert calls[1]["temperature"] == 1.2


@pytest.mark.asyncio
async def test_agent_defaults_to_thinking_disabled(monkeypatch):
    calls = []

    async def fake_completion(**kwargs):
        calls.append(kwargs)
        return _response(content="无需操作")

    monkeypatch.setattr(ai_client, "acompletion", fake_completion)
    monkeypatch.setitem(ai_client._PROFILES["agent"], "api_key", "test-key")
    monkeypatch.setitem(ai_client._PROFILES["agent"], "api_base", "https://api.deepseek.com")
    monkeypatch.setitem(ai_client._PROFILES["agent"], "model", "deepseek-v4-flash")
    monkeypatch.setitem(ai_client._PROFILES["agent"], "fallback", None)

    await ai_client.chat_with_tools([], [], {})

    assert calls[0].get("extra_body", {}).get("thinking") == {"type": "disabled"}
    assert "reasoning_effort" not in calls[0]


@pytest.mark.asyncio
async def test_agent_preserves_reasoning_content_when_present(monkeypatch):
    calls = []
    tool = _tool_call()

    async def fake_completion(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return _response(content="", tool_calls=[tool], reasoning_content="hidden chain")
        return _response(content="已完成")

    async def handler(_args):
        return "工具成功"

    monkeypatch.setattr(ai_client, "acompletion", fake_completion)
    monkeypatch.setitem(ai_client._PROFILES["agent"], "api_key", "test-key")
    monkeypatch.setitem(ai_client._PROFILES["agent"], "fallback", None)
    messages = [{"role": "user", "content": "禁言 123"}]

    await ai_client.chat_with_tools(
        messages,
        tools=[{"type": "function", "function": {"name": "mute_user"}}],
        tool_handlers={"mute_user": handler},
    )

    assistant = next(message for message in messages if message["role"] == "assistant")
    assert assistant["reasoning_content"] == "hidden chain"


@pytest.mark.asyncio
async def test_explicit_agent_intent_requires_first_tool_then_allows_final_answer(monkeypatch):
    calls = []
    tool = _tool_call(name="web_search", arguments='{"query": "today news"}')

    async def fake_completion(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return _response(content="", tool_calls=[tool])
        return _response(content="搜索完成")

    async def handler(_args):
        return "search results"

    monkeypatch.setattr(ai_client, "acompletion", fake_completion)
    monkeypatch.setitem(ai_client._PROFILES["agent"], "api_key", "test-key")
    monkeypatch.setitem(ai_client._PROFILES["agent"], "fallback", None)

    result, completed = await ai_client.chat_with_tools(
        [{"role": "user", "content": "搜一下今天的新闻"}],
        tools=[{"type": "function", "function": {"name": "web_search"}}],
        tool_handlers={"web_search": handler},
        require_initial_tool_call=True,
    )

    assert result == "搜索完成"
    assert [call["tool_choice"] for call in calls] == ["required", "none"]
    assert [item["name"] for item in completed] == ["web_search"]


@pytest.mark.asyncio
async def test_agent_deduplicates_same_tool_and_arguments_across_model_turns(monkeypatch):
    calls = 0
    tool_calls = [
        _tool_call(call_id="first", name="web_search", arguments='{"query": "today news"}'),
        _tool_call(call_id="second", name="web_search", arguments='{"query": "today news"}'),
    ]

    async def fake_completion(**_kwargs):
        nonlocal calls
        calls += 1
        if calls <= 2:
            return _response(content="", tool_calls=[tool_calls[calls - 1]])
        return _response(content="搜索完成")

    executions = []

    async def handler(args):
        executions.append(args)
        return "search results"

    monkeypatch.setattr(ai_client, "acompletion", fake_completion)
    monkeypatch.setitem(ai_client._PROFILES["agent"], "api_key", "test-key")
    monkeypatch.setitem(ai_client._PROFILES["agent"], "fallback", None)

    result, completed = await ai_client.chat_with_tools(
        [{"role": "user", "content": "搜一下今天的新闻"}],
        tools=[{"type": "function", "function": {"name": "web_search"}}],
        tool_handlers={"web_search": handler},
        require_initial_tool_call=True,
    )

    assert result == "搜索完成"
    assert executions == [{"query": "today news"}]
    assert len(completed) == 1
