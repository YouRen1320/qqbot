"""Route explicit knowledge/news questions through a bounded evidence workflow.

The graph generates answers; this adapter owns QQ quotas, source visibility and
receipt-aware delivery. Ordinary banter never enters the graph.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import OrderedDict
from contextlib import AsyncExitStack
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from nonebot.log import logger

from ..agent_config import AgentSettings, get_agent_settings
from ..config import get_settings
from ..news.retrieval import SentEdition, get_sent_edition, item_documents
from . import chat_grounding, chat_reply, conversation, output_filter, state
from .safety import can_reply, is_group_enabled

_KNOWLEDGE = re.compile(r"群资料|本群资料|资料库|(?:查|搜|找).{0,8}资料|从.{0,8}资料(?:里|中)")
_NEWS = re.compile(r"新闻|要闻|日报|播报")
_FOLLOWUP = re.compile(r"第.{1,3}条|这条|那条|这期|那期|来源|解释|解读|意思|总结|改写|翻译|核实|真假|最新|进展|展开|详细|为什么|怎么|继续")
_CURRENT = re.compile(r"核实|核验|查证|真假|真的假的|是真的吗|最新|新进展|现在|后来|目前")
_ITEM = re.compile(r"第\s*(\d{1,2}|[一二三四五六七八九十])\s*条")
_CONTEXT_FOLLOWUP = re.compile(r"^(?:那|这|它|继续|详细|展开|为什么|怎么|来源|第.{1,3}条)")
_DIGITS = dict(zip("一二三四五六七八九十", range(1, 11), strict=True))

live_news_context: ContextVar[str] = ContextVar("knowledge_live_news_context", default="")
_workflow: Any = None
_lifecycle: AsyncExitStack | None = None
_janitor: asyncio.Task | None = None
_initialize_lock = asyncio.Lock()
_contexts: OrderedDict[tuple[int, int, str], "FollowupContext"] = OrderedDict()
_bound_sources: dict[tuple[int, int, int, str], SentEdition] = {}
_knowledge_evidence: dict[tuple[int, int, int, str], list] = {}
_cancellations: dict[tuple[int, int, str], set[asyncio.Event]] = {}
_handlers: set[asyncio.Task] = set()
_handler_scopes: dict[asyncio.Task, int] = {}
_handler_count = 0
_clearing_groups: set[int] = set()


def _knowledge_enabled() -> bool:
    features = get_settings().community.features
    return features.enabled and features.knowledge_base


@dataclass(frozen=True)
class FollowupContext:
    kind: str
    query: str
    edition_key: str = ""
    item_number: int | None = None
    expires_at: float = 0


def _request_key(request) -> tuple[int, int, int, str]:
    return request.group_id, request.user_id, request.source_message_id, request.thread_id


def _is_current(request) -> bool:
    key = (request.group_id, request.user_id)
    return (
        is_group_enabled(request.group_id)
        and request.group_id not in _clearing_groups
        and (request.kind != "knowledge" or _knowledge_enabled())
        and state.dialogue_thread_id.get(key) == request.thread_id
        and conversation.is_thread_active(*key)
    )


def cancel_thread(group_id: int, user_id: int, thread_id: str) -> None:
    """Invalidate ongoing graph work synchronously before stop acknowledgement I/O."""
    key = (group_id, user_id, thread_id)
    for cancellation in _cancellations.get(key, ()):
        cancellation.set()
    _contexts.pop(key, None)


def _remember_context(key, context: FollowupContext) -> None:
    now = time.time()
    for old_key, old in list(_contexts.items()):
        if old.expires_at <= now:
            _contexts.pop(old_key, None)
    _contexts[key] = context
    _contexts.move_to_end(key)
    while len(_contexts) > 128:
        _contexts.popitem(last=False)


async def _retrieve(request):
    from ..agent_runtime import Evidence
    from ..retrieval import get_last_retrieval_diagnostics, retrieve_knowledge

    key = _request_key(request)
    settings = get_agent_settings()
    if request.kind == "news":
        edition = _bound_sources.get(key)
        if edition is None:
            return []
        match = _ITEM.search(request.query)
        number = _item_number(match.group(1)) if match else None
        return [Evidence(**document) for document in item_documents(edition, item_number=number)]
    chunks = await retrieve_knowledge(request.group_id, request.query, limit=settings.max_evidence)
    _knowledge_evidence[key] = chunks
    diagnostics = get_last_retrieval_diagnostics()
    logger.info(
        f"knowledge_retrieval backend={diagnostics.backend} semantic={diagnostics.semantic_status} "
        f"documents={diagnostics.documents} evidence={len(chunks)}"
    )
    return [
        Evidence(chunk.group_id, chunk.text, chunk.title, f"群资料 {chunk.source_id}",
                 chunk.url, chunk.source_id, chunk.citation_id)
        for chunk in chunks
    ]


async def _generate(request, messages):
    from ..agent_runtime import to_model_messages
    from .ai_client import chat_completion

    settings = get_agent_settings()
    return await chat_completion(
        to_model_messages(messages), profile="pro", group_id=request.group_id,
        temperature=0.2, max_tokens=settings.max_output_tokens, route_mode="knowledge_agent",
        request_timeout_seconds=min(35, settings.timeout_seconds), max_provider_fallbacks=1,
        max_keys_per_provider=1, provider_retries=0, continue_on_length=False,
    )


def _telemetry(event) -> None:
    # Source text and member identifiers stay out of stage logs and external tracing.
    logger.info(
        f"knowledge_task task={event.task_id} stage={event.stage} status={event.status} "
        f"latency_ms={event.latency_ms} evidence={event.evidence_count}"
    )


async def initialize(settings: AgentSettings | None = None) -> None:
    global _workflow, _lifecycle, _janitor
    settings = settings or get_agent_settings()
    if not settings.enabled or _workflow is not None:
        return
    async with _initialize_lock:
        if _workflow is not None:
            return
        from langgraph.checkpoint.memory import InMemorySaver

        from ..agent_runtime import KnowledgeWorkflow
        from ..retrieval import OpenAICompatibleEmbeddingProvider, configure_retrieval

        lifecycle = AsyncExitStack()
        try:
            if settings.persist_checkpoints:
                from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

                path = Path(settings.checkpoint_path)
                path.parent.mkdir(parents=True, exist_ok=True)
                # SQLite sidecars inherit the main file's mode at creation.
                # Protect the file before setup creates WAL/SHM, not afterwards.
                path.touch(mode=0o600, exist_ok=True)
                path.chmod(0o600)
                saver = await lifecycle.enter_async_context(AsyncSqliteSaver.from_conn_string(str(path)))
                await saver.setup()
                for private_path in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
                    if private_path.exists():
                        private_path.chmod(0o600)
            else:
                saver = InMemorySaver()
            embedding = (
                OpenAICompatibleEmbeddingProvider(
                    settings.embedding_base_url, settings.embedding_api_key, settings.embedding_model,
                ) if settings.embedding_model else None
            )
            retriever = configure_retrieval(embedding_provider=embedding)
            if _knowledge_enabled():
                await retriever.initialize()
            _workflow = KnowledgeWorkflow(
                _retrieve, _generate, is_current=_is_current, checkpointer=saver,
                max_concurrency=settings.max_concurrency, timeout_seconds=settings.timeout_seconds,
                # Knowledge retrieval has its own 5-chunk budget; a daily edition
                # may have eight numbered items, all of which must stay visible.
                max_chunks=8, max_evidence_chars=24000, telemetry=_telemetry,
                checkpoint_max_age_seconds=settings.checkpoint_keep_hours * 3600,
                checkpoint_max_tasks=500 if settings.persist_checkpoints else 50,
            )
            _lifecycle = lifecycle
            register_privacy_hooks()
            await _workflow.prune_checkpoints()
            _janitor = asyncio.create_task(_prune_loop(settings), name="knowledge_checkpoint_retention")
            logger.info(
                f"knowledge_agent initialized checkpoint={'sqlite' if settings.persist_checkpoints else 'memory'} "
                f"semantic={'configured' if embedding else 'disabled'} concurrency={settings.max_concurrency}"
            )
        except BaseException:
            _workflow = None
            await lifecycle.aclose()
            raise


async def _prune_loop(settings: AgentSettings) -> None:
    while True:
        await asyncio.sleep(900)
        try:
            if _workflow is not None:
                await _workflow.prune_checkpoints()
        except Exception as exc:
            logger.warning(f"knowledge_checkpoint_cleanup error={type(exc).__name__}")


async def shutdown() -> None:
    global _workflow, _lifecycle, _janitor
    for events in _cancellations.values():
        for event in events:
            event.set()
    pending = {task for task in _handlers | set(_handler_scopes)
               if task is not asyncio.current_task() and not task.done()}
    if pending:
        _done, pending = await asyncio.wait(pending, timeout=10)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    if _janitor is not None:
        _janitor.cancel()
        await asyncio.gather(_janitor, return_exceptions=True)
        _janitor = None
    if _lifecycle is not None:
        await _lifecycle.aclose()
        _lifecycle = None
    _workflow = None
    _contexts.clear()


def register_privacy_hooks() -> None:
    """Keep privacy deletion available even after the optional agent is disabled."""
    from ..community import get_privacy_service

    get_privacy_service().register_clear_hook(clear_group_tasks)


async def clear_group_tasks(group_id: int, _user_id: int) -> None:
    """Drop this group's derived tasks, including copies of another member's sources."""
    _clearing_groups.add(group_id)
    try:
        for key in tuple(_contexts):
            if key[0] == group_id:
                cancel_thread(*key)
        for key, events in tuple(_cancellations.items()):
            if key[0] == group_id:
                for event in events:
                    event.set()
        pending = {task for task, scope in _handler_scopes.items()
                   if scope == group_id and task is not asyncio.current_task() and not task.done()}
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if _workflow is not None:
            await _workflow.purge_group(group_id)
        settings = get_agent_settings()
        path = Path(settings.checkpoint_path)
        if path.is_file() and (_workflow is None or not hasattr(_workflow._checkpointer, "conn")):
            from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

            from ..agent_runtime.retention import purge_group_tasks

            async with AsyncSqliteSaver.from_conn_string(str(path)) as saver:
                await purge_group_tasks(saver, group_id)
    finally:
        _clearing_groups.discard(group_id)


def _item_number(value: str) -> int:
    return _DIGITS[value] if value in _DIGITS else int(value)


async def try_handle(
    bot, event, text: str, *, targeted: bool, reply_message_id: int = 0, send_reply: Callable,
) -> bool:
    """Bound admission and the entire handler, including visibility checks/delivery."""
    global _handler_count
    live_news_context.set("")
    settings = get_agent_settings()
    context = chat_reply.reply_context.get()
    if not settings.enabled or not targeted or context is None:
        return False
    if context.group_id in _clearing_groups:
        return bool(_KNOWLEDGE.search(text) or (_NEWS.search(text) and _FOLLOWUP.search(text)))
    if _handler_count >= settings.max_concurrency:
        # Preserve unrelated chat/news/search routes even while evidence work is busy.
        candidate = bool(_KNOWLEDGE.search(text) or (_NEWS.search(text) and _FOLLOWUP.search(text))
                         or (reply_message_id and _FOLLOWUP.search(text)))
        previous = _contexts.get((context.group_id, context.user_id, context.thread_id))
        candidate = candidate or bool(previous and _CONTEXT_FOLLOWUP.search(text) and _FOLLOWUP.search(text))
        if _CURRENT.search(text) and not (
            _ITEM.search(text) or reply_message_id or previous or re.search(r"这期|那期|每日新闻|新闻图片|日报", text)
        ):
            candidate = False
        if (not candidate or chat_grounding.is_news_feature_discussion(text)
            or (_KNOWLEDGE.search(text) and not _knowledge_enabled())
            or text.startswith("/")
            or (chat_grounding.transforms_provided_content(text) and not _ITEM.search(text) and not reply_message_id)
            or (settings.allowed_groups and context.group_id not in settings.allowed_groups)):
            return False
        ok, _reason = can_reply(context.group_id)
        if ok:
            try:
                async with asyncio.timeout(5):
                    await send_reply(bot, event, "资料问答正忙，稍后再问。", at_me=True,
                                     sender_uid=context.user_id, source="chat.knowledge")
            except TimeoutError:
                pass
        return True
    _handler_count += 1
    handler = asyncio.current_task()
    if handler is not None:
        _handler_scopes[handler] = context.group_id
    try:
        # The graph owns its 45-second computation budget; transport/settlement
        # has 20 extra seconds. Cancellation in transport remains a reserved send.
        async with asyncio.timeout(_adapter_timeout_seconds(settings)):
            return await _try_handle(bot, event, text, targeted=targeted,
                                     reply_message_id=reply_message_id, send_reply=send_reply)
    except TimeoutError:
        logger.warning("knowledge_handler status=timeout")
        return True
    finally:
        _handler_count -= 1
        if handler is not None:
            _handler_scopes.pop(handler, None)


def _adapter_timeout_seconds(settings: AgentSettings) -> float:
    return settings.timeout_seconds + 20


async def _try_handle(
    bot, event, text: str, *, targeted: bool, reply_message_id: int = 0, send_reply: Callable,
) -> bool:
    """Return handled only for a grounded request; current-news checks use web search."""
    live_news_context.set("")
    settings = get_agent_settings()
    context = chat_reply.reply_context.get()
    if (
        not settings.enabled or not targeted or context is None or not context.thread_id
        or (settings.allowed_groups and context.group_id not in settings.allowed_groups)
        or text.startswith(("/", "收录资料", "删除资料", "审核资料"))
    ):
        return False
    key = (context.group_id, context.user_id, context.thread_id)
    previous = _contexts.get(key)
    if previous and previous.expires_at <= time.time():
        _contexts.pop(key, None)
        previous = None
    knowledge = bool(_KNOWLEDGE.search(text))
    if knowledge and re.search(r"资料库.{0,8}(?:功能|怎么用|如何使用|怎么开启|怎么关闭)|(?:开启|关闭)资料库", text):
        return False
    continuation = bool(previous and _CONTEXT_FOLLOWUP.search(text) and _FOLLOWUP.search(text))
    if not knowledge and previous and not continuation:
        _contexts.pop(key, None)
        previous = None
    news_candidate = bool(_NEWS.search(text) and _FOLLOWUP.search(text))
    quote_candidate = bool(reply_message_id and _FOLLOWUP.search(text))
    edition = None
    kind = "knowledge" if knowledge or (continuation and previous.kind == "knowledge") else ""
    if kind == "knowledge" and not _knowledge_enabled():
        return False
    if not kind:
        if chat_grounding.is_news_feature_discussion(text):
            return False
        if chat_grounding.transforms_provided_content(text) and not _ITEM.search(text) and not reply_message_id:
            return False
        explicit_news_reference = bool(
            _ITEM.search(text) or reply_message_id or (continuation and previous.kind == "news")
            or re.search(r"这(?:期|条)|那(?:期|条)|(?:每日|每天|今日|昨天的?)新闻|新闻图片|日报", text)
        )
        if _CURRENT.search(text) and not explicit_news_reference:
            return False
    if not kind and (news_candidate or quote_candidate or (continuation and previous.kind == "news")):
        day = ""
        if "今天" in text or "今日" in text:
            day = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
        elif "昨天" in text or "昨日" in text:
            day = (datetime.now(ZoneInfo("Asia/Shanghai")).date() - timedelta(days=1)).isoformat()
        elif "前天" in text:
            day = (datetime.now(ZoneInfo("Asia/Shanghai")).date() - timedelta(days=2)).isoformat()
        elif continuation and previous and previous.edition_key and not reply_message_id:
            day = previous.edition_key.removeprefix("daily:")
        edition = await get_sent_edition(context.group_id, reply_message_id=reply_message_id, day=day)
        # A generic quote of another message is not a daily-news request.
        if edition is None and not news_candidate and not (continuation and previous.kind == "news"):
            return False
        kind = "news"
    if not kind:
        return False
    match = _ITEM.search(text)
    number = _item_number(match.group(1)) if match else (
        previous.item_number if continuation and previous and previous.kind == "news" else None
    )
    if kind == "news" and edition is not None and _CURRENT.search(text):
        selected = item_documents(edition, item_number=number)
        if selected:
            live_news_context.set(
                "\n[用户追问本群已收到的新闻；以下仅为搜索线索，不是本轮核验结果]\n"
                + "\n".join(f"{item['title']}，原期刊截至 {edition.window_end}" for item in selected)
            )
            return False
    ok, _reason = can_reply(context.group_id)
    if not ok:
        return True
    chat_reply.update_context(mode="knowledge", guard_reason="")
    if kind == "news" and (edition is None or not item_documents(edition, item_number=number)):
        reply = "没找到这条新闻的已发送定稿和来源；请引用本群收到的新闻图片，并说明第几条。"
        await send_reply(bot, event, reply, at_me=True, sender_uid=context.user_id, source="chat.knowledge")
        return True
    try:
        await initialize(settings)
    except Exception as exc:
        logger.warning(f"knowledge_initialize error={type(exc).__name__}")
        await send_reply(bot, event, "资料问答暂时不可用，稍后再试。", at_me=True,
                         sender_uid=context.user_id, source="chat.knowledge")
        return True
    from ..agent_runtime import WorkflowRequest
    from ..retrieval import filter_visible_evidence

    query = text
    if kind == "knowledge" and continuation and previous:
        # Retrieval takes the first 500 characters; prioritize the newest question.
        query = f"当前问题：{text}\n先前主题：{previous.query[:200]}"
    if kind == "news" and number is not None and match is None:
        query = f"新闻第{number}条。{text}"
    request = WorkflowRequest(context.group_id, context.user_id, context.source_message_id,
                              context.thread_id, query[:4000], kind)
    source_key = _request_key(request)
    if edition is not None:
        _bound_sources[source_key] = edition
    cancellation = asyncio.Event()
    _cancellations.setdefault(key, set()).add(cancellation)
    handler = asyncio.current_task()
    if handler is not None:
        _handlers.add(handler)
    try:
        result = await _workflow.run(request, cancel_event=cancellation)
        if not _is_current(request) or result.status in {"cancelled", "superseded"}:
            return True
        reply = result.text
        if result.ready:
            if kind == "knowledge":
                visible = await filter_visible_evidence(context.group_id, _knowledge_evidence.get(source_key, []))
                allowed_ids = {chunk.citation_id for chunk in visible}
                if any(citation.chunk_id not in allowed_ids for citation in result.citations):
                    reply = "引用的资料刚被修改或删除了，请再查一次。"
                    chat_reply.update_context(guard_reason="source_changed")
            else:
                current_edition = await get_sent_edition(context.group_id, reply_message_id=edition.message_id)
                if current_edition != edition:
                    reply = "这期新闻资料已不可用，请重新引用新闻图片。"
                    chat_reply.update_context(guard_reason="source_changed")
            if not chat_reply.reply_context.get().guard_reason:
                cleaned = output_filter.clean(reply, max_len=2400)
                guarded = conversation.guard_action_claim(cleaned or "", [], current_text=text)
                if not cleaned or guarded != cleaned:
                    reply = "这次回答没有通过输出检查，请换个问法再试。"
                    chat_reply.update_context(guard_reason="invalid_output")
                else:
                    reply = cleaned
            if not chat_reply.reply_context.get().guard_reason:
                sources = []
                for citation in result.citations:
                    sources.append(f"{citation.marker} {citation.title} · {citation.source}"
                                   + (f"\n{citation.url}" if citation.url else ""))
                reply += "\n\n来源：\n" + "\n".join(sources)
        elif result.status != "no_evidence":
            reply = {
                "busy": "资料问答正忙，稍后再问。", "timeout": "这次检索超时了，请稍后再试。",
                "invalid_citations": "这次回答的引用没通过检查，我先不发这个结论。",
            }.get(result.status, "资料问答暂时没完成，请稍后再试。")
            chat_reply.update_context(guard_reason=result.status)
        validated_answer = result.ready and not chat_reply.reply_context.get().guard_reason
        if result.ready and not validated_answer:
            # A sent fallback is not delivery of the graph's rejected answer.
            await _workflow.cancel(result.task_id)
        if validated_answer:
            # Reserve before dispatch: a crash after QQ receives the answer must
            # never leave a ready checkpoint eligible for a new send.
            if not await _workflow.mark_delivery_attempted(result.task_id):
                logger.warning(f"knowledge_delivery task={result.task_id} status=reservation_rejected")
                return True
        receipt = await send_reply(bot, event, reply, at_me=True, sender_uid=context.user_id,
                                   delivery_mode="quote", source="chat.knowledge")
        logger.info(f"knowledge_delivery task={result.task_id} status={receipt.status}")
        if receipt.status == "sent":
            if validated_answer:
                await _workflow.mark_delivered(result.task_id)
            if validated_answer:
                topic_query = previous.query if kind == "knowledge" and continuation and previous else text[:600]
                _remember_context(key, FollowupContext(kind, topic_query, edition.edition_key if edition else "",
                                                       number, time.time() + state.DIALOGUE_THREAD_TTL))
        elif receipt.status == "uncertain" and validated_answer:
            await _workflow.mark_delivery_uncertain(result.task_id)
        return True
    finally:
        if handler is not None:
            _handlers.discard(handler)
        _bound_sources.pop(source_key, None)
        _knowledge_evidence.pop(source_key, None)
        events = _cancellations.get(key)
        if events is not None:
            events.discard(cancellation)
            if not events:
                _cancellations.pop(key, None)
