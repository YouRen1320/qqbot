"""Correlate a reactive reply with its input and remember only confirmed sends.

Each handler has its own context. A delayed reply keeps its original thread ID,
so completion after a topic change cannot repopulate the new short-term thread.
"""

from __future__ import annotations

import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Awaitable, Callable

from nonebot.log import logger

from . import conversation, db, delivery, state
from .safety import record_speaker


@dataclass(frozen=True)
class ReplyContext:
    group_id: int
    user_id: int
    source_message_id: int
    thread_id: str
    addressing: str
    user_text: str = ""
    nick: str = ""
    mode: str = "deterministic"
    guard_reason: str = ""


reply_context: ContextVar[ReplyContext | None] = ContextVar("chat_reply_context", default=None)
MemoryHook = Callable[[ReplyContext, str], Awaitable[None]]


def update_context(**changes) -> None:
    """Attach the chosen mode and quality decision without mutating another task."""
    context = reply_context.get()
    if context is not None:
        reply_context.set(replace(context, **changes))


async def remember_confirmed(
    context: ReplyContext, reply: str, receipt: delivery.DeliveryReceipt, exchange_id: str
) -> bool:
    """Archive a confirmed response; add it to runtime only if its thread is current."""
    if receipt.status != "sent":
        return False
    now = time.time()
    current = conversation.append_turn(
        context.group_id,
        context.user_id,
        "assistant",
        reply,
        expected_thread_id=context.thread_id,
    )
    if current:
        conversation.mark_assistant_reply(
            context.group_id,
            context.user_id,
            expected_thread_id=context.thread_id,
        )
    await db.append(context.group_id, context.user_id, "assistant", reply, now)
    await db.append_dialogue_turn(
        context.thread_id,
        context.group_id,
        context.user_id,
        "assistant",
        reply,
        now,
        source_message_id=receipt.message_id,
        exchange_id=exchange_id,
        delivery_status="sent",
        addressing=context.addressing,
    )
    state.recent_bot_replies[context.group_id].append(reply)
    state.group_last_reply_at[context.group_id] = now
    record_speaker(context.group_id, is_self=True)
    return True


async def send_reply(
    bot,
    event,
    reply: str,
    at_me: bool,
    sender_uid: int,
    delivery_mode: delivery.DeliveryMode = "auto",
    *,
    memory_hook: MemoryHook | None = None,
    source: str = "chat.reply",
    allow_closed_thread: bool = False,
) -> delivery.DeliveryReceipt:
    """Persist generated output separately from what the adapter confirms as sent."""
    group_id = int(event.group_id)
    user_id = int(sender_uid)
    context = reply_context.get()
    if context is None or (context.group_id, context.user_id, context.source_message_id) != (
        group_id,
        user_id,
        int(event.message_id),
    ):
        context = ReplyContext(
            group_id,
            user_id,
            int(event.message_id),
            state.dialogue_thread_id.get((group_id, user_id), ""),
            "direct" if at_me else "ambient",
        )
    suppressed = context.addressing == "ambient" and conversation.volunteer_suppressed(group_id, user_id)
    if not context.thread_id and not suppressed:
        context = replace(context, thread_id=conversation.current_thread_id(group_id, user_id))
    exchange_id = uuid.uuid4().hex
    base_key = f"chat:{exchange_id}"
    fields = {
        "exchange_id": exchange_id,
        "group_id": group_id,
        "user_id": user_id,
        "source_message_id": context.source_message_id,
        "thread_id": context.thread_id,
        "addressing": context.addressing,
        "mode": context.mode,
        "reply_text": reply,
        "delivery_key": base_key,
        "guard_reason": context.guard_reason,
    }
    # A generated response is diagnostic evidence, never conversational memory.
    await db.record_chat_exchange(**fields, status="generated")

    def may_dispatch() -> bool:
        current_id = state.dialogue_thread_id.get((group_id, user_id))
        if context.addressing == "ambient" and conversation.volunteer_suppressed(group_id, user_id):
            return False
        return current_id == context.thread_id or (allow_closed_thread and current_id is None)

    if suppressed or not may_dispatch():
        # A stop or a newer conversation supersedes an in-flight model response.
        receipt = delivery.DeliveryReceipt("blocked", base_key, error_type="superseded_thread")
        fields["guard_reason"] = "superseded_thread"
        await db.record_chat_exchange(**fields, status=receipt.status)
        return receipt
    receipt = await delivery.send_segments(
        bot,
        event,
        reply,
        at_me,
        sender_uid,
        delivery_mode,
        delivery_key=base_key,
        source=source,
        allow_faces=False if source == "chat.repeat_follow" else None,
        before_dispatch=may_dispatch,
    )
    fields["delivery_key"] = receipt.delivery_key
    if receipt.error_type == "superseded_thread":
        fields["guard_reason"] = "superseded_thread"
    await db.record_chat_exchange(
        **fields,
        status=receipt.status,
        reply_message_id=receipt.message_id,
    )
    remembered = await remember_confirmed(context, reply, receipt, exchange_id)
    if (
        remembered
        and memory_hook is not None
        and context.user_text
        and context.mode in {"casual", "detailed", "tool"}
        and not context.guard_reason
    ):
        await memory_hook(context, reply)
    logger.info(
        f"chat_exchange id={exchange_id} gid={group_id} mode={context.mode} "
        f"addressing={context.addressing} status={receipt.status} "
        f"guard={fields['guard_reason'] or 'none'}"
    )
    return receipt
