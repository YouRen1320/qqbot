"""Use actual SQLite LangGraph checkpoints to verify explicit recovery semantics."""

import asyncio
import time

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from qqbot_app.agent_runtime import Evidence, KnowledgeWorkflow, WorkflowRequest, purge_group_tasks


def request(group_id=10001):
    return WorkflowRequest(group_id, 20001, 55, "conversation-a", "攻略推荐什么？")


async def retrieve(req):
    return [Evidence(req.group_id, "攻略推荐轻装。", "配装攻略", "群资料库")]


async def generate(*_args):
    return "攻略推荐轻装。[K1]"


def workflow(saver, **kwargs):
    return KnowledgeWorkflow(
        kwargs.pop("retrieve", retrieve), kwargs.pop("generate", generate),
        is_current=kwargs.pop("is_current", lambda _req: True), checkpointer=saver, **kwargs,
    )


@pytest.mark.asyncio
async def test_ready_checkpoint_survives_reopen_without_any_automatic_generation_or_delivery(tmp_path):
    path = str(tmp_path / "checkpoints.db")
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        graph = workflow(saver)
        result = await graph.run(request())
        assert result.ready
        view = await graph.inspect(result.task_id)
        assert view.status == "ready"
        assert view.has_generated_text
        assert not view.delivered
        assert view.next_steps == ()

    async def forbidden(*_args):
        raise AssertionError("Completed checkpoints must not invoke the model or retriever again")

    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        graph = workflow(saver, retrieve=forbidden, generate=forbidden)
        resumed = await graph.resume(result.task_id)
        assert resumed.ready
        assert resumed.text == result.text
        assert resumed.citations == result.citations
        assert await graph.mark_delivered(result.task_id)
        assert (await graph.inspect(result.task_id)).delivered
        assert (await graph.resume(result.task_id)).status == "superseded"
        assert not await graph.mark_delivered(result.task_id)


@pytest.mark.asyncio
async def test_timeout_resumes_saved_next_node_without_retrieving_twice(tmp_path):
    retrieved = 0
    entered = asyncio.Event()

    async def counted(req):
        nonlocal retrieved
        retrieved += 1
        return await retrieve(req)

    async def slow(*_args):
        entered.set()
        await asyncio.Event().wait()

    path = str(tmp_path / "checkpoints.db")
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        graph = workflow(saver, retrieve=counted, generate=slow, timeout_seconds=0.2)
        result = await graph.run(request())
        assert entered.is_set()
        assert result.status == "timeout"
        assert (await graph.inspect(result.task_id)).next_steps == ("generate",)
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        resumed = await workflow(saver, retrieve=counted).resume(result.task_id)
        assert resumed.ready
        assert retrieved == 1


@pytest.mark.asyncio
async def test_cancelled_checkpoint_cannot_resume_even_when_conversation_is_still_current(tmp_path):
    entered = asyncio.Event()
    cancel = asyncio.Event()

    async def slow(*_args):
        entered.set()
        await asyncio.Event().wait()

    path = str(tmp_path / "checkpoints.db")
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        graph = workflow(saver, generate=slow)
        task = asyncio.create_task(graph.run(request(), cancel_event=cancel))
        await asyncio.wait_for(entered.wait(), 1)
        cancel.set()
        result = await task
        assert result.status == "cancelled"
        assert (await graph.inspect(result.task_id)).cancelled
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        assert (await workflow(saver).resume(result.task_id)).status == "cancelled"


@pytest.mark.asyncio
async def test_obsolete_conversation_checkpoint_cannot_resume_or_deliver(tmp_path):
    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "checkpoints.db")) as saver:
        graph = workflow(saver)
        result = await graph.run(request())
        graph._is_current = lambda _req: False
        assert (await graph.resume(result.task_id)).status == "superseded"
        assert not await graph.mark_delivered(result.task_id)


@pytest.mark.asyncio
async def test_explicit_cancel_of_completed_undelivered_task_is_durable(tmp_path):
    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "checkpoints.db")) as saver:
        graph = workflow(saver)
        result = await graph.run(request())
        assert await graph.cancel(result.task_id)
        assert (await graph.resume(result.task_id)).status == "cancelled"
        assert not await graph.mark_delivered(result.task_id)


@pytest.mark.asyncio
async def test_cancel_tombstone_survives_graph_update_failure_and_reopen(tmp_path, monkeypatch):
    path = str(tmp_path / "checkpoints.db")
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        graph = workflow(saver)
        result = await graph.run(request())

        async def broken_update(*_args, **_kwargs):
            raise RuntimeError("Checkpoint state update unavailable")

        monkeypatch.setattr(graph.graph, "aupdate_state", broken_update)
        assert await graph.cancel(result.task_id)
        assert (await graph.inspect(result.task_id)).cancelled
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        assert (await workflow(saver).resume(result.task_id)).status == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("break_graph_update", [False, True])
async def test_uncertain_delivery_tombstone_is_distinct_and_blocks_recovery_after_reopen(
    tmp_path, monkeypatch, break_graph_update,
):
    path = str(tmp_path / "checkpoints.db")
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        graph = workflow(saver)
        result = await graph.run(request())
        if break_graph_update:
            async def broken_update(*_args, **_kwargs):
                raise RuntimeError("Checkpoint state update unavailable")

            monkeypatch.setattr(graph.graph, "aupdate_state", broken_update)
        assert await graph.mark_delivery_uncertain(result.task_id)
        assert not await graph.mark_delivery_uncertain(result.task_id)
        view = await graph.inspect(result.task_id)
        assert view.delivery_uncertain
        assert not view.cancelled
        assert not view.delivered
        assert not await graph.cancel(result.task_id)
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        graph = workflow(saver)
        resumed = await graph.resume(result.task_id)
        assert resumed.status == "superseded"
        assert resumed.error_type == "DeliveryUncertain"
        assert resumed.text == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("break_graph_update", [False, True])
async def test_attempted_delivery_claim_blocks_recovery_without_receipt_after_reopen(
    tmp_path, monkeypatch, break_graph_update,
):
    path = str(tmp_path / "checkpoints.db")
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        graph = workflow(saver)
        result = await graph.run(request())
        if break_graph_update:
            async def broken_update(*_args, **_kwargs):
                raise RuntimeError("Checkpoint state update unavailable")

            monkeypatch.setattr(graph.graph, "aupdate_state", broken_update)
        assert await graph.mark_delivery_attempted(result.task_id)
        assert not await graph.mark_delivery_attempted(result.task_id)
        view = await graph.inspect(result.task_id)
        assert view.delivery_attempted
        assert not view.delivery_uncertain
        assert not view.delivered
        assert not await graph.cancel(result.task_id)
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        graph = workflow(saver)
        resumed = await graph.resume(result.task_id)
        assert resumed.status == "superseded"
        assert resumed.error_type == "DeliveryAttempted"
        assert resumed.text == ""
        assert await graph.mark_delivered(result.task_id)
        assert (await graph.inspect(result.task_id)).delivered


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain", [False, True])
async def test_confirmed_sent_settles_attempted_or_uncertain_even_when_graph_update_fails(
    tmp_path, monkeypatch, uncertain,
):
    path = str(tmp_path / "checkpoints.db")
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        graph = workflow(saver)
        result = await graph.run(request())
        assert await graph.mark_delivery_attempted(result.task_id)
        if uncertain:
            assert await graph.mark_delivery_uncertain(result.task_id)

        async def broken_update(*_args, **_kwargs):
            raise RuntimeError("Checkpoint state update unavailable")

        monkeypatch.setattr(graph.graph, "aupdate_state", broken_update)
        assert await graph.mark_delivered(result.task_id)
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        graph = workflow(saver)
        view = await graph.inspect(result.task_id)
        assert view.delivered
        assert view.delivery_attempted
        assert not view.delivery_uncertain
        assert (await graph.resume(result.task_id)).status == "superseded"


@pytest.mark.asyncio
async def test_in_memory_attempt_claim_is_atomic_and_requires_confirmed_receipt_to_settle():
    graph = workflow(InMemorySaver())
    result = await graph.run(request())
    claims = await asyncio.gather(
        graph.mark_delivery_attempted(result.task_id), graph.mark_delivery_attempted(result.task_id),
    )
    assert sorted(claims) == [False, True]
    assert (await graph.resume(result.task_id)).error_type == "DeliveryAttempted"
    assert await graph.mark_delivery_uncertain(result.task_id)
    assert (await graph.resume(result.task_id)).error_type == "DeliveryUncertain"
    assert await graph.mark_delivered(result.task_id)
    assert (await graph.inspect(result.task_id)).delivered


@pytest.mark.asyncio
async def test_uncertain_delivery_also_blocks_in_memory_recovery():
    graph = workflow(InMemorySaver())
    result = await graph.run(request())
    assert await graph.mark_delivery_uncertain(result.task_id)
    assert (await graph.inspect(result.task_id)).delivery_uncertain
    assert (await graph.resume(result.task_id)).error_type == "DeliveryUncertain"


@pytest.mark.asyncio
async def test_task_checkpoint_retention_deletes_snapshots_and_pending_writes(tmp_path):
    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "checkpoints.db")) as saver:
        graph = workflow(saver)
        first = await graph.run(request())
        second = await graph.run(request())
        assert await graph.prune_checkpoints(max_tasks=1) == 1
        assert await graph.inspect(first.task_id) is None
        assert (await graph.inspect(second.task_id)).status == "ready"
        cursor = await saver.conn.execute("SELECT count(*) FROM writes WHERE thread_id = ?", (f"qqbot-task:{first.task_id}",))
        assert (await cursor.fetchone())[0] == 0
        await cursor.close()
        assert await graph.prune_checkpoints(now=10**12) == 1
        assert await graph.inspect(second.task_id) is None


@pytest.mark.asyncio
async def test_active_task_is_excluded_from_retention_and_duplicate_resume(tmp_path):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow(*_args):
        entered.set()
        await release.wait()
        return "攻略推荐轻装。[K1]"

    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "checkpoints.db")) as saver:
        graph = workflow(saver, generate=slow)
        task = asyncio.create_task(graph.run(request()))
        await asyncio.wait_for(entered.wait(), 1)
        task_id = next(iter(graph._active))
        assert await graph.prune_checkpoints(now=10**12) == 0
        assert (await graph.resume(task_id)).status == "busy"
        release.set()
        assert (await task).ready


@pytest.mark.asyncio
async def test_no_checkpoint_provider_returns_explicit_recovery_failure():
    graph = workflow(None)
    result = await graph.run(request())
    assert result.ready
    assert await graph.inspect(result.task_id) is None
    assert (await graph.resume(result.task_id)).error_type == "CheckpointUnavailable"
    assert not await graph.mark_delivered(result.task_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", [True, False])
async def test_constructor_retention_limit_applies_automatically(persistent, tmp_path):
    async def exercise(saver):
        graph = workflow(saver, checkpoint_max_age_seconds=86400, checkpoint_max_tasks=1)
        first = await graph.run(request())
        second = await graph.run(request())
        assert first.ready and second.ready
        assert await graph.inspect(first.task_id) is None
        assert (await graph.inspect(second.task_id)).status == "ready"

    if persistent:
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "checkpoints.db")) as saver:
            await exercise(saver)
    else:
        await exercise(InMemorySaver())


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", [True, False])
async def test_group_purge_removes_only_its_derived_state_and_blocks_old_recovery(persistent, tmp_path):
    async def exercise(saver):
        graph = workflow(saver)
        first = await graph.run(request(10001))
        second = await graph.run(request(10002))
        assert await graph.purge_group(10001) == 1
        assert await graph.inspect(first.task_id) is None
        assert (await graph.resume(first.task_id)).error_type == "CheckpointUnavailable"
        assert (await graph.resume(second.task_id)).ready
        assert await graph.purge_group(10001) == 0
        return first.task_id, second.task_id

    if persistent:
        path = str(tmp_path / "checkpoints.db")
        async with AsyncSqliteSaver.from_conn_string(path) as saver:
            first, second = await exercise(saver)
        async with AsyncSqliteSaver.from_conn_string(path) as saver:
            graph = workflow(saver)
            assert await graph.inspect(first) is None
            assert (await graph.inspect(second)).status == "ready"
            for table in ("checkpoints", "writes"):
                cursor = await saver.conn.execute(f"SELECT count(*) FROM {table} WHERE thread_id = ?", (f"qqbot-task:{first}",))
                assert (await cursor.fetchone())[0] == 0
                await cursor.close()
            cursor = await saver.conn.execute("SELECT count(*) FROM qqbot_task_retention WHERE group_id=10001")
            assert (await cursor.fetchone())[0] == 0
            await cursor.close()
    else:
        await exercise(InMemorySaver())


@pytest.mark.asyncio
async def test_disabled_feature_can_purge_existing_sqlite_without_graph_initialization(tmp_path):
    path = str(tmp_path / "checkpoints.db")
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        graph = workflow(saver)
        first = await graph.run(request(10001))
        second = await graph.run(request(10002))
        await saver.conn.execute("CREATE TABLE unrelated_receipts (status TEXT)")
        await saver.conn.execute("INSERT INTO unrelated_receipts VALUES ('sent')")
        await saver.conn.commit()
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        assert await purge_group_tasks(saver, 10001) == 1
        assert await saver.aget_tuple({"configurable": {"thread_id": f"qqbot-task:{first.task_id}"}}) is None
        assert await saver.aget_tuple({"configurable": {"thread_id": f"qqbot-task:{second.task_id}"}}) is not None
        cursor = await saver.conn.execute("SELECT status FROM unrelated_receipts")
        assert (await cursor.fetchone())[0] == "sent"
        await cursor.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", [True, False])
async def test_purge_waits_for_cancelled_group_writers_and_rejects_concurrent_new_tasks(persistent, tmp_path):
    async def exercise(saver):
        entered = asyncio.Event()
        cleaning = asyncio.Event()
        cleanup_complete = asyncio.Event()

        async def slow(req, _messages):
            if req.group_id != 10001:
                return "攻略推荐轻装。[K1]"
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await cleanup_complete.wait()

        graph = workflow(saver, generate=slow)
        running = asyncio.create_task(graph.run(request(10001)))
        await asyncio.wait_for(entered.wait(), 1)
        target_id = next(iter(graph._active))
        purge = asyncio.create_task(graph.purge_group(10001))
        await asyncio.wait_for(cleaning.wait(), 1)
        assert not purge.done()
        assert (await graph.run(request(10001))).status == "cancelled"
        assert (await graph.run(request(10002))).ready
        cleanup_complete.set()
        assert await asyncio.wait_for(purge, 1) == 1
        assert (await running).status == "cancelled"
        assert await graph.inspect(target_id) is None
        assert target_id not in graph._active
        graph._generate = generate
        assert (await graph.run(request(10001))).ready

    if persistent:
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "checkpoints.db")) as saver:
            await exercise(saver)
    else:
        await exercise(InMemorySaver())


@pytest.mark.asyncio
async def test_new_group_tasks_after_purge_remain_recoverable_after_sqlite_reopen(tmp_path):
    path = str(tmp_path / "checkpoints.db")
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        graph = workflow(saver)
        await graph.run(request())
        await graph.purge_group(10001)
        fresh = await graph.run(request())
        assert fresh.ready
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        assert (await workflow(saver).resume(fresh.task_id)).ready


@pytest.mark.asyncio
async def test_scope_migration_adds_metadata_only_without_changing_existing_index(tmp_path):
    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "checkpoints.db")) as saver:
        await saver.setup()
        await saver.conn.execute(
            "CREATE TABLE qqbot_task_retention (task_id TEXT PRIMARY KEY, touched_at REAL NOT NULL, "
            "terminal_status TEXT NOT NULL DEFAULT '')"
        )
        await saver.conn.execute("INSERT INTO qqbot_task_retention VALUES ('legacy', ?, 'delivered')", (time.time(),))
        await saver.conn.commit()
        result = await workflow(saver).run(request())
        assert result.ready
        cursor = await saver.conn.execute("PRAGMA table_info(qqbot_task_retention)")
        assert {row[1] for row in await cursor.fetchall()} == {"task_id", "touched_at", "terminal_status", "group_id", "user_id"}
        await cursor.close()
        cursor = await saver.conn.execute("SELECT group_id,user_id FROM qqbot_task_retention WHERE task_id=?", (result.task_id,))
        assert tuple(await cursor.fetchone()) == (10001, 20001)
        await cursor.close()
        cursor = await saver.conn.execute("SELECT terminal_status,group_id,user_id FROM qqbot_task_retention WHERE task_id='legacy'")
        assert tuple(await cursor.fetchone()) == ("delivered", 0, 0)
        await cursor.close()
        # Unknown legacy scope is conservatively derived cache; known other groups survive.
        assert await purge_group_tasks(saver, 10002) == 1
        assert (await workflow(saver).inspect(result.task_id)).status == "ready"
