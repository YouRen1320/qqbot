"""Exercise the real graph/SQLite adapter with synthetic data and fake QQ receipts."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from qqbot_app.agent_config import AgentSettings
from qqbot_app.community.extended_repository import ExtendedCommunityRepository
from qqbot_app.community.migrations import run_migrations
from qqbot_app.news.retrieval import SentEdition
from qqbot_app.plugin import chat_reply, conversation, db, state
from qqbot_app.plugin import knowledge_agent as agent
from qqbot_app.plugin.delivery import DeliveryReceipt


@pytest.fixture
async def adapter(tmp_path, monkeypatch):
    await agent.shutdown()
    await db.close()
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "adapter.db"))
    monkeypatch.setattr(db, "_PERSIST_HISTORY", True)
    await db.init()
    await run_migrations()
    state.dialogue_thread_id.clear()
    state.dialogue_active_until.clear()
    settings = AgentSettings(enabled=True, allowed_groups=frozenset({10001}))
    monkeypatch.setattr(agent, "get_agent_settings", lambda: settings)
    monkeypatch.setattr(agent, "is_group_enabled", lambda gid: gid == 10001)
    monkeypatch.setattr(agent, "_knowledge_enabled", lambda: True)
    monkeypatch.setattr(agent, "can_reply", lambda gid: (True, ""))
    thread = conversation.current_thread_id(10001, 20001)
    token = chat_reply.reply_context.set(chat_reply.ReplyContext(10001, 20001, -301, thread, "direct"))
    generated = []

    async def generate(request, messages):
        generated.append((request, messages))
        return "先复制配置文件，再启动服务。[K1]" if request.kind == "knowledge" else "这是已发送定稿的解释。[N1]"

    monkeypatch.setattr(agent, "_generate", generate)
    await agent.initialize(settings)
    sent = []
    outcomes = ["sent"]

    async def send(bot, event, text, **kwargs):
        sent.append((text, kwargs))
        return DeliveryReceipt(outcomes[0], "synthetic", message_id=-555)

    async def ask(text, *, targeted=True, reply_message_id=0):
        return await agent.try_handle(None, SimpleNamespace(), text, targeted=targeted,
                                      reply_message_id=reply_message_id, send_reply=send)

    repository = ExtendedCommunityRepository()
    try:
        yield SimpleNamespace(ask=ask, repository=repository, generated=generated, sent=sent,
                              outcomes=outcomes, thread=thread, settings=settings)
    finally:
        await agent.shutdown()
        await db.close()
        chat_reply.reply_context.reset(token)
        state.dialogue_thread_id.clear()
        state.dialogue_active_until.clear()


async def add(repository, *, group_id=10001, content="Docker 部署：先复制配置文件，再启动服务。"):
    return await repository.create_knowledge_item(
        group_id, 20001, source_message_id=-12, item_type="guide", title="容器部署手册",
        content=content, source_url="https://example.invalid/deploy", now=time.time(),
    )


def edition(group_id=10001, message_id=-701):
    return SentEdition("daily:2026-10-02", group_id, message_id, "2026-10-01T08:50:00+08:00",
                       "2026-10-02T08:50:00+08:00", (
        {"title": "合成新闻", "summary": "这是已核查的合成事实。", "sources": [
            {"url": "https://example.invalid/news"}], "supporting_quotes": []},
    ))


async def test_explicit_knowledge_uses_real_graph_and_program_bound_sources(adapter):
    item = await add(adapter.repository)
    await add(adapter.repository, group_id=10002, content="Docker 部署：外群秘密。")
    assert await adapter.ask("查群资料，Docker 怎么部署？")
    assert len(adapter.generated) == 1
    assert "外群秘密" not in str(adapter.generated[0][1])
    reply, options = adapter.sent[0]
    assert "[K1]" in reply and "https://example.invalid/deploy" in reply
    assert f"knowledge:{item.id}" in reply and options["source"] == "chat.knowledge"
    saved = list(agent._workflow._checkpointer.storage)
    task_id = saved[0].removeprefix("qqbot-task:")
    assert (await agent._workflow.inspect(task_id)).delivered


@pytest.mark.parametrize("text,targeted", [("查群资料，Docker怎么部署", False), ("哈哈游戏第3条规则", True),
                                           ("/资料搜索 Docker", True), ("收录资料 Docker", True),
                                           ("今天有什么AI新闻", True), ("最新新闻进展", True),
                                           ("核实新闻真假", True), ("新闻怎么改成图片", True),
                                           ("你有资料库功能吗", True),
                                           ("翻译这段新闻：A new model was released.", True)])
async def test_non_agent_requests_keep_existing_route(adapter, text, targeted):
    assert not await adapter.ask(text, targeted=targeted)
    assert adapter.generated == [] and adapter.sent == []


async def test_group_scope_and_disabled_feature_keep_existing_route(adapter, monkeypatch):
    monkeypatch.setattr(agent, "get_agent_settings", lambda: replace(adapter.settings, enabled=False))
    assert not await adapter.ask("查群资料Docker")
    monkeypatch.setattr(agent, "get_agent_settings", lambda: replace(adapter.settings, allowed_groups=frozenset({10002})))
    assert not await adapter.ask("查群资料Docker")


async def test_no_relevant_evidence_skips_model(adapter):
    await adapter.repository.create_knowledge_item(
        10001, 20001, source_message_id=0, item_type="guide", title="苹果派手册",
        content="苹果派烤制教程。", now=time.time(),
    )
    assert await adapter.ask("查群资料，Docker怎么部署？")
    assert adapter.generated == []
    assert "没找到相关内容" in adapter.sent[0][0]


async def test_source_deleted_during_generation_blocks_old_answer(adapter, monkeypatch):
    item = await add(adapter.repository)

    async def generate(request, messages):
        async with db.transaction() as connection:
            await connection.execute("DELETE FROM knowledge_items WHERE id=?", (item.id,))
        return "旧部署答案。[K1]"

    agent._workflow._generate = generate
    assert await adapter.ask("查群资料Docker部署")
    assert "修改或删除" in adapter.sent[0][0]
    assert "旧部署答案" not in adapter.sent[0][0]
    assert chat_reply.reply_context.get().guard_reason == "source_changed"
    task_id = next(iter(agent._workflow._checkpointer.storage)).removeprefix("qqbot-task:")
    view = await agent._workflow.inspect(task_id)
    assert view.cancelled and not view.delivered


async def test_stop_cancels_model_and_never_sends_late_answer(adapter):
    await add(adapter.repository)
    began = asyncio.Event()
    cancelled = asyncio.Event()

    async def generate(request, messages):
        began.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    agent._workflow._generate = generate
    pending = asyncio.create_task(adapter.ask("查群资料Docker部署"))
    await asyncio.wait_for(began.wait(), 1)
    agent.cancel_thread(10001, 20001, adapter.thread)
    conversation.close_thread(10001, 20001)
    assert await asyncio.wait_for(pending, 2)
    assert cancelled.is_set() and adapter.sent == []


async def test_uncertain_receipt_never_becomes_delivered_or_followup_context(adapter):
    await add(adapter.repository)
    adapter.outcomes[0] = "uncertain"
    assert await adapter.ask("查群资料Docker部署")
    saved = list(agent._workflow._checkpointer.storage)
    task_id = saved[0].removeprefix("qqbot-task:")
    view = await agent._workflow.inspect(task_id)
    assert not view.delivered and view.delivery_uncertain
    assert (await agent._workflow.resume(task_id)).status == "superseded"
    assert agent._contexts == {}


async def test_news_quote_uses_exact_signed_receipt_and_sources(adapter, monkeypatch):
    calls = []
    frozen = edition()

    async def read(group_id, **kwargs):
        calls.append((group_id, kwargs))
        return frozen if kwargs.get("reply_message_id") == -701 else None

    monkeypatch.setattr(agent, "get_sent_edition", read)
    assert await adapter.ask("解释第1条", reply_message_id=-701)
    assert all(call[0] == 10001 and call[1]["reply_message_id"] == -701 for call in calls)
    assert "截至2026-10-02" in adapter.sent[0][0] and "https://example.invalid/news" in adapter.sent[0][0]


async def test_explicit_missing_news_quote_does_not_fall_back(adapter, monkeypatch):
    async def missing(group_id, **kwargs):
        assert kwargs["reply_message_id"] == -702
        return None

    monkeypatch.setattr(agent, "get_sent_edition", missing)
    assert await adapter.ask("新闻第1条是什么意思", reply_message_id=-702)
    assert adapter.generated == [] and "没找到" in adapter.sent[0][0]


async def test_latest_news_check_keeps_web_search_and_only_adds_subject_hint(adapter, monkeypatch):
    async def read(group_id, **kwargs):
        return edition()

    monkeypatch.setattr(agent, "get_sent_edition", read)
    assert not await adapter.ask("新闻第1条最新进展", reply_message_id=-701)
    assert "仅为搜索线索" in agent.live_news_context.get()
    assert adapter.generated == [] and adapter.sent == []


async def test_missing_ninth_item_does_not_answer_with_another_item(adapter, monkeypatch):
    async def read(group_id, **kwargs):
        return edition()

    monkeypatch.setattr(agent, "get_sent_edition", read)
    assert await adapter.ask("新闻第9条解释一下")
    assert adapter.generated == [] and "没找到" in adapter.sent[0][0]


async def test_filtered_output_uses_safe_fallback_without_type_error(adapter, monkeypatch):
    await add(adapter.repository)
    monkeypatch.setattr(agent.output_filter, "clean", lambda *args, **kwargs: None)
    assert await adapter.ask("查群资料Docker部署")
    assert "输出检查" in adapter.sent[0][0]
    assert "来源：" not in adapter.sent[0][0]


async def test_repeated_knowledge_followups_retain_original_subject(adapter):
    await add(adapter.repository)
    assert await adapter.ask("查群资料，Docker怎么部署？")
    assert await adapter.ask("为什么要这样？")
    assert await adapter.ask("那怎么设置？")
    assert all("Docker" in request.query for request, _messages in adapter.generated)
    saved_context = agent._contexts[(10001, 20001, adapter.thread)]
    assert "Docker" in saved_context.query


async def test_whole_edition_exposes_all_eight_numbered_items(adapter, monkeypatch):
    frozen = replace(edition(), items=tuple(
        {"title": f"合成事件{number}", "summary": f"独立合成事件{number}的摘要。",
         "sources": [{"url": f"https://example.invalid/news/{number}"}]} for number in range(1, 9)
    ))

    async def read(group_id, **kwargs):
        return frozen

    monkeypatch.setattr(agent, "get_sent_edition", read)
    assert await adapter.ask("总结这期新闻")
    prompt = str(adapter.generated[0][1])
    assert all(f"合成事件{number}" in prompt for number in range(1, 9))
    assert '"marker": "[N8]"' in prompt


async def test_checkpoint_main_and_sidecars_are_private_before_first_task(adapter, tmp_path):
    await agent.shutdown()
    path = tmp_path / "persistent.db"
    settings = replace(adapter.settings, persist_checkpoints=True, checkpoint_path=str(path))
    await agent.initialize(settings)
    for candidate in (path, tmp_path / "persistent.db-wal", tmp_path / "persistent.db-shm"):
        assert candidate.exists() and candidate.stat().st_mode & 0o777 == 0o600


async def test_existing_knowledge_switch_blocks_stored_sources(adapter, monkeypatch):
    await add(adapter.repository)
    monkeypatch.setattr(agent, "_knowledge_enabled", lambda: False)
    assert not await adapter.ask("查群资料Docker部署")
    assert adapter.generated == [] and adapter.sent == []


async def test_long_initial_question_does_not_hide_current_followup(adapter):
    await add(adapter.repository)
    assert await adapter.ask("查群资料Docker部署" + "背景补充。" * 160)
    assert await adapter.ask("那怎么设置日志轮转？")
    request, _messages = adapter.generated[-1]
    assert "日志轮转" in request.query[:500]
    assert "Docker" in request.query


async def test_handler_timeout_also_bounds_post_generation_visibility(adapter, monkeypatch):
    import qqbot_app.retrieval as retrieval

    await add(adapter.repository)
    began = asyncio.Event()
    stopped = asyncio.Event()

    async def stuck(group_id, evidence):
        began.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(retrieval, "filter_visible_evidence", stuck)
    monkeypatch.setattr(agent, "_adapter_timeout_seconds", lambda settings: .1)
    pending = asyncio.create_task(adapter.ask("查群资料Docker部署"))
    await asyncio.wait_for(began.wait(), 1)
    assert await asyncio.wait_for(pending, 1)
    assert stopped.is_set() and adapter.sent == [] and agent._handler_count == 0


async def test_admission_is_held_until_delivery_settles(adapter):
    await add(adapter.repository)
    began = asyncio.Event()
    release = asyncio.Event()
    sends_started = 0

    async def slow_send(*args, **kwargs):
        nonlocal sends_started
        sends_started += 1
        if sends_started == 2:
            began.set()
        await release.wait()
        return DeliveryReceipt("sent", "synthetic-slow", message_id=-300)

    async def run():
        return await agent.try_handle(None, SimpleNamespace(), "查群资料Docker部署", targeted=True,
                                      send_reply=slow_send)

    first, second = asyncio.create_task(run()), asyncio.create_task(run())
    await asyncio.wait_for(began.wait(), 1)
    assert agent._handler_count == 2
    assert await adapter.ask("查群资料Docker部署")
    assert "正忙" in adapter.sent[-1][0]
    assert len(adapter.generated) == 2
    assert not await adapter.ask("最新新闻进展")
    release.set()
    assert all(await asyncio.gather(first, second)) and agent._handler_count == 0


async def test_delivery_reservation_precedes_adapter_call(adapter):
    await add(adapter.repository)
    captured = []

    async def send(*args, **kwargs):
        task_id = next(iter(agent._workflow._checkpointer.storage)).removeprefix("qqbot-task:")
        view = await agent._workflow.inspect(task_id)
        captured.append(view)
        assert view.delivery_attempted and not view.delivered
        assert (await agent._workflow.resume(task_id)).status == "superseded"
        return DeliveryReceipt("sent", "synthetic-reservation", message_id=-300)

    assert await agent.try_handle(None, SimpleNamespace(), "查群资料Docker部署", targeted=True, send_reply=send)
    assert (await agent._workflow.inspect(captured[0].task_id)).delivered


async def test_privacy_hook_cancels_active_group_and_removes_checkpoint_copies(adapter):
    await add(adapter.repository)
    assert await adapter.ask("查群资料Docker部署")
    prior = next(iter(agent._workflow._checkpointer.storage)).removeprefix("qqbot-task:")
    began = asyncio.Event()

    async def stuck(request, messages):
        began.set()
        await asyncio.Event().wait()

    agent._workflow._generate = stuck
    pending = asyncio.create_task(adapter.ask("查群资料Docker部署"))
    await asyncio.wait_for(began.wait(), 1)
    await asyncio.wait_for(agent.clear_group_tasks(10001, 20001), 2)
    await asyncio.gather(pending, return_exceptions=True)
    assert await agent._workflow.inspect(prior) is None
    assert not any(snapshots for namespaces in agent._workflow._checkpointer.storage.values()
                   for snapshots in namespaces.values())
    assert agent._contexts == {} and agent._handler_count == 0
    assert len(adapter.sent) == 1
