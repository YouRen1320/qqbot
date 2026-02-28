"""Exercise real graph nodes with injected retrieval/model calls, without QQ."""

import asyncio
import json
import time
from dataclasses import asdict

import pytest
from langchain_core.messages import HumanMessage, SystemMessage

from qqbot_app.agent_runtime import Evidence, KnowledgeWorkflow, WorkflowRequest, to_model_messages


def request(*, group_id=10001, query="这份配装推荐什么？", kind="knowledge"):
    return WorkflowRequest(group_id, 20001, -123, "conversation-a", query, kind)


async def retrieve(req):
    return [Evidence(req.group_id, "轻装配置适合快速撤离。", "配装攻略", "群资料库", "https://example.test/guide", "doc-1", "chunk-1")]


async def generate(_request, _messages):
    return "攻略推荐轻装配置。[K1]"


def workflow(**kwargs):
    return KnowledgeWorkflow(kwargs.pop("retrieve", retrieve), kwargs.pop("generate", generate), is_current=kwargs.pop("is_current", lambda _req: True), **kwargs)


@pytest.mark.asyncio
async def test_real_graph_uses_document_prompt_messages_and_grounded_citations():
    captured = []

    async def model(req, messages):
        captured.extend(messages)
        assert req.source_message_id == -123
        return "攻略推荐轻装配置。[K1]"

    graph = workflow(generate=model)
    result = await graph.run(request())
    assert {"retrieve", "evidence_gate", "generate", "validate_citations"} <= set(graph.graph.get_graph().nodes)
    assert result.ready
    assert result.citations[0].marker == "[K1]"
    assert result.citations[0].url == "https://example.test/guide"
    assert result.citations[0].document_id == "doc-1"
    assert isinstance(captured[0], SystemMessage)
    assert isinstance(captured[1], HumanMessage)
    payload = json.loads(captured[1].content)
    assert payload["evidence"][0]["content"] == "轻装配置适合快速撤离。"
    assert to_model_messages(captured)[1]["role"] == "user"
    assert [value.stage for value in result.stages] == ["retrieve", "evidence_gate", "generate", "validate_citations"]


@pytest.mark.asyncio
async def test_empty_evidence_fails_closed_without_model_call():
    async def empty(_req):
        return []

    async def forbidden(*_args):
        raise AssertionError("No evidence must never invoke a model")

    result = await workflow(retrieve=empty, generate=forbidden).run(request())
    assert result.status == "no_evidence"
    assert not result.citations
    assert "没找到" in result.text


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [
    "攻略推荐轻装配置。", "推荐重装。[K99]", "推荐重装。[N1]", "推荐重装。[X1]",
    "推荐轻装。[K1] 参考 https://evil.test/fake", "", "x" * 8001 + "[K1]",
])
async def test_missing_unknown_or_unregistered_citations_never_escape(answer):
    async def model(*_args):
        return answer

    result = await workflow(generate=model).run(request())
    assert result.status == "invalid_citations"
    assert result.text == ""
    assert result.citations == ()


@pytest.mark.asyncio
async def test_news_has_its_own_marker_and_trusted_source_url():
    async def model(_req, messages):
        assert '"marker": "[N1]"' in messages[1].content
        return "发布了新能力。[N1] https://example.test/guide"

    result = await workflow(generate=model).run(request(kind="news"))
    assert result.ready
    assert result.citations[0].marker == "[N1]"


@pytest.mark.asyncio
async def test_news_without_registered_source_url_fails_before_generation():
    async def no_source(req):
        return [Evidence(req.group_id, "听说发布了新模型", "传闻", "群聊天")]

    async def forbidden(*_args):
        raise AssertionError("News must have a registered source URL")

    assert (await workflow(retrieve=no_source, generate=forbidden).run(request(kind="news"))).status == "no_evidence"


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["https://[broken", "https://:password@example.test/guide", "https:///guide"])
@pytest.mark.parametrize("kind", ["knowledge", "news"])
async def test_malformed_or_credentialed_source_links_do_not_fail_the_whole_retrieval(url, kind):
    calls = []

    async def bad_link(req):
        return [Evidence(req.group_id, "资料推荐轻装。", "攻略", "群资料", url)]

    async def model(*_args):
        calls.append(True)
        return "资料推荐轻装。[K1]"

    result = await workflow(retrieve=bad_link, generate=model).run(request(kind=kind))
    if kind == "news":
        assert result.status == "no_evidence"
        assert not calls
    else:
        assert result.ready
        assert result.citations[0].url == ""


@pytest.mark.asyncio
async def test_news_dirty_link_does_not_hide_another_valid_evidence_source():
    async def mixed(req):
        return [
            Evidence(req.group_id, "无效来源传闻", "传闻", "新闻", "https://[broken"),
            Evidence(req.group_id, "官方公布能力更新。", "发布", "新闻", "https://example.test/release"),
        ]

    async def model(*_args):
        return "公布了能力更新。[N1]"

    result = await workflow(retrieve=mixed, generate=model).run(request(kind="news"))
    assert result.ready
    assert len(result.citations) == 1
    assert result.citations[0].url == "https://example.test/release"


@pytest.mark.asyncio
async def test_foreign_group_evidence_is_rejected_before_generation():
    async def foreign(_req):
        return [Evidence(90009, "别的群私有内容", "私有资料", "群资料库")]

    async def forbidden(*_args):
        raise AssertionError("Foreign group must not reach a model")

    result = await workflow(retrieve=foreign, generate=forbidden).run(request())
    assert result.status == "failed"
    assert result.error_type == "_EvidenceScopeError"
    assert "私有" not in result.text


@pytest.mark.asyncio
async def test_evidence_deduplication_and_prompt_budget():
    async def oversized(req):
        item = Evidence(req.group_id, "a" * 4000, "长资料", "群资料", document_id="doc")
        return [item, item, Evidence(req.group_id, "b" * 3000, "第二份", "群资料")]

    async def model(_req, messages):
        docs = json.loads(messages[1].content)["evidence"]
        assert len(docs) == 2
        assert sum(len(value["content"]) for value in docs) == 3500
        return "资料描述了配置。[K1][K2]"

    assert (await workflow(retrieve=oversized, generate=model, max_evidence_chars=3500).run(request())).ready


@pytest.mark.asyncio
async def test_request_before_or_during_thread_change_cannot_produce_ready_reply():
    current = False
    assert (await workflow(is_current=lambda _req: current).run(request())).status == "superseded"
    current = True
    entered = asyncio.Event()
    stopped = asyncio.Event()

    async def slow_model(*_args):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    task = asyncio.create_task(workflow(generate=slow_model, is_current=lambda _req: current).run(request()))
    await asyncio.wait_for(entered.wait(), 1)
    current = False
    assert (await asyncio.wait_for(task, 1)).status == "superseded"
    assert stopped.is_set()


@pytest.mark.asyncio
async def test_explicit_cancel_stops_model_and_never_returns_generated_answer():
    entered = asyncio.Event()
    stopped = asyncio.Event()
    cancel = asyncio.Event()

    async def slow_model(*_args):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    task = asyncio.create_task(workflow(generate=slow_model).run(request(), cancel_event=cancel))
    await asyncio.wait_for(entered.wait(), 1)
    cancel.set()
    result = await asyncio.wait_for(task, 1)
    assert result.status == "cancelled"
    assert result.text == ""
    assert stopped.is_set()


@pytest.mark.asyncio
async def test_end_to_end_timeout_covers_retrieval_and_releases_concurrency():
    async def slow_retrieve(_req):
        await asyncio.sleep(10)
        return []

    graph = workflow(retrieve=slow_retrieve, timeout_seconds=0.04, max_concurrency=1)
    started = time.monotonic()
    assert (await graph.run(request())).status == "timeout"
    assert time.monotonic() - started < 0.5
    graph._retrieve = retrieve
    assert (await graph.run(request())).ready


@pytest.mark.asyncio
async def test_concurrency_is_bounded_and_parallel_tasks_have_independent_ids():
    entered = asyncio.Event()
    release = asyncio.Event()
    active = 0
    maximum = 0

    async def waiting(req):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        entered.set()
        try:
            await release.wait()
            return await retrieve(req)
        finally:
            active -= 1

    graph = workflow(retrieve=waiting, max_concurrency=1)
    first = asyncio.create_task(graph.run(request()))
    await asyncio.wait_for(entered.wait(), 1)
    rejected = await graph.run(request(query="第二个请求"))
    assert rejected.status == "busy"
    release.set()
    finished = await first
    assert finished.ready
    assert rejected.task_id != finished.task_id
    assert maximum == 1


@pytest.mark.asyncio
async def test_telemetry_has_no_private_identifiers_or_content_and_failures_are_isolated():
    events = []

    def telemetry(event):
        events.append(asdict(event))
        raise RuntimeError("Exporter unavailable")

    result = await workflow(telemetry=telemetry).run(request(query="群友私有问题"))
    assert result.ready
    assert len(events) == 4
    assert set(events[0]) == {"task_id", "stage", "status", "latency_ms", "evidence_count"}
    output = json.dumps(events)
    assert "群友私有问题" not in output
    assert "20001" not in output
    assert "10001" not in output


@pytest.mark.parametrize("changes", [{"group_id": 0}, {"query": ""}, {"thread_id": ""}, {"kind": "arbitrary"}])
def test_requests_require_explicit_isolation_and_bounded_input(changes):
    values = asdict(request())
    values.update(changes)
    with pytest.raises(ValueError):
        WorkflowRequest(**values)
