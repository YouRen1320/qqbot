"""Deliver model replies without coupling transport details to chat orchestration."""

from __future__ import annotations

import base64
import random
import re
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Literal

from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message, MessageSegment
from nonebot.log import logger

from ..community.models import CommunityCard
from ..community.rendering import render_card_text
from ..profile_loader import PROFILE
from . import db, outbound, output_filter, recall
from .runtime_health import safe_api_error_type

DeliveryMode = Literal["auto", "direct", "quote"]
DeliveryStyle = Literal["direct", "quote", "at"]
DeliveryStatus = Literal["sent", "uncertain", "blocked", "failed"]


@dataclass(frozen=True)
class DeliveryReceipt:
    """One immutable outcome; an uncertain send never counts as already said."""

    status: DeliveryStatus
    delivery_key: str
    message_id: int = 0
    error_type: str = ""
    kind: str = "text"
    text: str = ""


def _branch_key(base: str, kind: str) -> str:
    """Different transports/payloads need distinct durable claims."""
    return f"{base}:{kind}"


def _failed_receipt(exc: Exception, *, key: str, kind: str, text: str) -> DeliveryReceipt:
    status: DeliveryStatus = (
        "uncertain" if isinstance(exc, outbound.DeliveryUncertain)
        else "blocked" if isinstance(exc, outbound.DeliveryBlocked)
        else "failed"
    )
    # Gateway wrappers retain the adapter cause; never put response bodies or
    # credentials into the correlation record.
    cause = exc.__cause__ if status == "uncertain" and exc.__cause__ is not None else exc
    return DeliveryReceipt(status, key, error_type=getattr(exc, "error_type", "") or safe_api_error_type(cause), kind=kind, text=text)


async def _previous_branch_receipt(base: str, text: str, group_id: int, source: str) -> DeliveryReceipt | None:
    """Keep a settled fallback sticky when an explicit logical key is reused."""
    try:
        rows = await db.fetch_all(
            """
            SELECT delivery_key, status, message_id, error_type, payload_sha256, channel, target_id, source
            FROM outbound_deliveries WHERE delivery_key IN (?, ?, ?)
              AND status IN ('sent', 'uncertain', 'blocked', 'sending')
            ORDER BY CASE status WHEN 'sent' THEN 0 WHEN 'uncertain' THEN 1
                                  WHEN 'sending' THEN 2 ELSE 3 END, updated_at DESC
            """,
            tuple(_branch_key(base, kind) for kind in ("file", "image", "text")),
        )
    except RuntimeError as exc:
        if "SQLite is not initialized" not in str(exc):
            raise
        return None
    if not rows:
        return None
    key, status, mid, error_type, payload_digest, channel, target_id, row_source = rows[0]
    kind = str(key).rsplit(":", 1)[-1]
    expected_source = source
    if source == "chat.reply":
        expected_source = {"file": "chat.code_file", "image": "chat.long_reply"}.get(kind, source)
    if (str(channel), int(target_id), str(row_source), str(payload_digest)) != (
        "group", group_id, expected_source, outbound._payload_digest(text),
    ):
        raise ValueError("delivery_key already belongs to a different outbound payload")
    return DeliveryReceipt(
        "uncertain" if status == "sending" else status,
        str(key), int(mid or 0), str(error_type), kind, text,
    )


async def _settled_standalone_fallback_key(delivery_key: str | None) -> str | None:
    """Keep a previous standalone text fallback sticky without altering job IDs."""
    if not delivery_key:
        return None
    key = _branch_key(delivery_key, "text")
    try:
        row = await db.fetch_one(
            "SELECT status FROM outbound_deliveries WHERE delivery_key = ?", (key,),
        )
    except RuntimeError as exc:
        if "SQLite is not initialized" not in str(exc):
            raise
        return None
    return key if row is not None and row[0] != "failed" else None


# Keep ordinary chat copyable in QQ. Memo images are reserved for genuinely long prose.
LONG_REPLY_AS_IMAGE_THRESHOLD = 500
_CQ_TOKEN_RE = re.compile(r"\[CQ:[^\]\r\n]{1,200}\]")
_SAFE_FACE_RE = re.compile(r"\[CQ:face,id=(\d{1,4})\]")


def looks_like_code(text: str) -> bool:
    """Keep code as copyable text instead of rendering it as an image."""
    return output_filter.looks_like_code(text)


def build_safe_message(text: str, *, allow_faces: bool = False) -> Message:
    """Preserve CQ-looking input as text, optionally parsing only allowlisted face markers."""
    message = Message()
    position = 0
    for match in _CQ_TOKEN_RE.finditer(text):
        if match.start() > position:
            message.append(MessageSegment.text(text[position : match.start()]))
        token = match.group(0)
        face = _SAFE_FACE_RE.fullmatch(token)
        if allow_faces and face and face.group(1) in output_filter.SAFE_FACE_IDS:
            message.append(MessageSegment.face(int(face.group(1))))
        else:
            message.append(MessageSegment.text(token))
        position = match.end()
    if position < len(text):
        message.append(MessageSegment.text(text[position:]))
    if not message:
        message.append(MessageSegment.text(text))
    return message


def choose_delivery_style(*, at_me: bool, mode: DeliveryMode, roll: float) -> DeliveryStyle:
    """Choose a testable QQ reply shape for ordinary short messages."""
    if not at_me:
        return "direct"
    if mode == "quote":
        return "quote"
    if mode == "direct":
        return "direct"
    if roll < 0.55:
        return "direct"
    if roll < 0.90:
        return "quote"
    return "at"


def _decorate_message(message: Message | MessageSegment, *, style: DeliveryStyle, event, sender_uid: int):
    if style == "quote":
        return MessageSegment.reply(event.message_id) + message
    if style == "at":
        return MessageSegment.at(sender_uid) + MessageSegment.text(" ") + message
    return message


def _sent_message_id(sent) -> int:
    """Extract a signed OneBot message id without trusting response shape."""
    if not isinstance(sent, dict):
        return 0
    try:
        value = int(sent.get("message_id", 0) or 0)
    except (TypeError, ValueError):
        return 0
    return value


async def send_group_text_or_memo(
    bot: Bot,
    group_id: int,
    text: str,
    *,
    source: str = "standalone.group_text",
    delivery_key: str | None = None,
) -> int:
    """Send standalone group text, rendering long prose as a memo image when possible.

    Unlike :func:`send_segments`, this helper does not require a source event, so it
    is safe for scheduled reports and other durable jobs.  A memo rendering failure
    falls back to CQ-safe text; a final transport failure is intentionally allowed to
    propagate so the caller can release an idempotency claim or retry its job.
    """
    fallback_key = await _settled_standalone_fallback_key(delivery_key)
    if fallback_key:
        delivery_key = fallback_key
    if not fallback_key and len(text) > LONG_REPLY_AS_IMAGE_THRESHOLD and not looks_like_code(text):
        from . import render_memo

        png = render_memo.render_memo(text)
        if png:
            try:
                encoded = base64.b64encode(png).decode("ascii")
                sent = await outbound.send_group(
                    bot,
                    group_id,
                    MessageSegment.image(f"base64://{encoded}"),
                    source=source,
                    delivery_key=delivery_key,
                    payload_identity=text,
                )
                message_id = _sent_message_id(sent)
                if message_id:
                    recall.remember_sent(group_id, message_id)
                logger.info(
                    f"群 {group_id} 独立长文本转图片已发 mid={message_id} "
                    f"len={len(text)} png_kb={len(png) // 1024}"
                )
                return message_id
            except (outbound.DeliveryUncertain, outbound.DeliveryBlocked):
                raise
            except Exception as exc:
                logger.warning(f"独立长文本转图片发送失败，退回文字: {exc!r}")
                if delivery_key:
                    delivery_key = _branch_key(delivery_key, "text")

    sent = await outbound.send_group(
        bot,
        group_id,
        build_safe_message(text, allow_faces=not looks_like_code(text)),
        source=source,
        delivery_key=delivery_key,
        payload_identity=text,
    )
    message_id = _sent_message_id(sent)
    if message_id:
        recall.remember_sent(group_id, message_id)
    logger.info(f"群 {group_id} 独立文本已发 mid={message_id} reply_chars={len(text)}")
    return message_id


async def send_private_text_or_memo(
    bot: Bot,
    user_id: int,
    text: str,
    *,
    source: str = "standalone.private_text",
    delivery_key: str | None = None,
) -> int:
    """Send a standalone private preview with the same long-text fallback policy."""
    fallback_key = await _settled_standalone_fallback_key(delivery_key)
    if fallback_key:
        delivery_key = fallback_key
    if not fallback_key and len(text) > LONG_REPLY_AS_IMAGE_THRESHOLD and not looks_like_code(text):
        from . import render_memo

        png = render_memo.render_memo(text)
        if png:
            try:
                encoded = base64.b64encode(png).decode("ascii")
                sent = await outbound.send_private(
                    bot,
                    user_id,
                    MessageSegment.image(f"base64://{encoded}"),
                    source=source,
                    delivery_key=delivery_key,
                    payload_identity=text,
                )
                message_id = _sent_message_id(sent)
                logger.info(
                    f"私聊独立长文本转图片已发 uid={user_id} mid={message_id} "
                    f"len={len(text)} png_kb={len(png) // 1024}"
                )
                return message_id
            except (outbound.DeliveryUncertain, outbound.DeliveryBlocked):
                raise
            except Exception as exc:
                logger.warning(f"私聊长文本转图片发送失败，退回文字: {exc!r}")
                if delivery_key:
                    delivery_key = _branch_key(delivery_key, "text")

    sent = await outbound.send_private(
        bot,
        user_id,
        build_safe_message(text, allow_faces=not looks_like_code(text)),
        source=source,
        delivery_key=delivery_key,
        payload_identity=text,
    )
    message_id = _sent_message_id(sent)
    logger.info(f"私聊独立文本已发 uid={user_id} mid={message_id} reply_chars={len(text)}")
    return message_id


async def send_segments(
    bot: Bot,
    event: GroupMessageEvent,
    reply: str,
    at_me: bool,
    sender_uid: int,
    delivery_mode: DeliveryMode = "auto",
    *,
    delivery_key: str | None = None,
    source: str = "chat.reply",
    allow_faces: bool | None = None,
    before_dispatch: Callable[[], bool] | None = None,
) -> DeliveryReceipt:
    """Send one logical reply and return its explicit transport outcome.

    File/image failures fall back only when the gateway proves no remote send
    occurred. Blocked and ambiguous results stop here, without another payload.
    """
    base_key = (delivery_key or "").strip() or f"chat:{uuid.uuid4().hex}"
    previous = await _previous_branch_receipt(base_key, reply, int(event.group_id), source)
    if previous is not None:
        return previous
    # Long code is uploaded as base64 so separate bot and OneBot hosts both work.
    if looks_like_code(reply) and len(reply) > 800:
        fence = re.search(r"```([a-zA-Z0-9_+-]*)\s*\n([\s\S]*?)```", reply)
        language = (fence.group(1).lower() if fence else "").strip()
        code = fence.group(2) if fence else reply
        suffix_map = {
            "html": ".html", "javascript": ".js", "js": ".js",
            "typescript": ".ts", "ts": ".ts", "python": ".py", "py": ".py",
            "css": ".css", "json": ".json", "bash": ".sh", "shell": ".sh",
        }
        suffix = suffix_map.get(language, ".html" if "<html" in code.lower() else ".txt")
        key = _branch_key(base_key, "file")
        try:
            filename = f"{PROFILE.short_name}_code_{int(time.time())}{suffix}"
            encoded = base64.b64encode(code.encode("utf-8")).decode("ascii")
            sent = await outbound.send_group_api(
                bot, "upload_group_file", int(event.group_id), reply,
                source="chat.code_file" if source == "chat.reply" else source,
                delivery_key=key, before_dispatch=before_dispatch, file=f"base64://{encoded}", name=filename,
            )
            message_id = _sent_message_id(sent)
            logger.info(f"群 {event.group_id} 长代码已作为文件发送 name={filename} len={len(code)}")
            return DeliveryReceipt("sent", key, message_id, kind="file", text=reply)
        except Exception as exc:
            receipt = _failed_receipt(exc, key=key, kind="file", text=reply)
            if receipt.status != "failed":
                return receipt
            logger.warning(f"长代码文件发送失败，退回单条文字 error={receipt.error_type}")

    style = choose_delivery_style(at_me=at_me, mode=delivery_mode, roll=random.random())
    if len(reply) > LONG_REPLY_AS_IMAGE_THRESHOLD and not looks_like_code(reply):
        from . import render_memo

        try:
            png = render_memo.render_memo(reply)
        except Exception as exc:
            png = None
            logger.warning(f"长回复图片渲染失败 error={safe_api_error_type(exc)}")
        if png:
            key = _branch_key(base_key, "image")
            try:
                encoded = base64.b64encode(png).decode("ascii")
                image = MessageSegment.image(f"base64://{encoded}")
                message = _decorate_message(image, style=style, event=event, sender_uid=sender_uid)
                sent = await outbound.send_event(
                    bot, event, message,
                    source="chat.long_reply" if source == "chat.reply" else source,
                    delivery_key=key, payload_identity=reply, before_dispatch=before_dispatch,
                )
                message_id = _sent_message_id(sent)
                logger.info(
                    f"群 {event.group_id} 长回复转图片已发 mid={message_id} "
                    f"len={len(reply)} png_kb={len(png) // 1024}"
                )
                if message_id:
                    recall.remember_sent(event.group_id, message_id)
                return DeliveryReceipt("sent", key, message_id, kind="image", text=reply)
            except Exception as exc:
                receipt = _failed_receipt(exc, key=key, kind="image", text=reply)
                if receipt.status != "failed":
                    return receipt
                logger.warning(f"长回复图片发送失败，退回文字 error={receipt.error_type}")

    key = _branch_key(base_key, "text")
    message = build_safe_message(
        reply, allow_faces=not looks_like_code(reply) if allow_faces is None else allow_faces,
    )
    message = _decorate_message(message, style=style, event=event, sender_uid=sender_uid)
    try:
        sent = await outbound.send_event(
            bot, event, message, source=source, delivery_key=key, payload_identity=reply, before_dispatch=before_dispatch,
        )
        message_id = _sent_message_id(sent)
        logger.info(
            f"群 {event.group_id} 已发 mid={message_id} at_me={at_me} style={style} reply_chars={len(reply)}"
        )
        if message_id:
            recall.remember_sent(event.group_id, message_id)
        return DeliveryReceipt("sent", key, message_id, kind="text", text=reply)
    except Exception as exc:
        receipt = _failed_receipt(exc, key=key, kind="text", text=reply)
        logger.warning(f"回复发送结果 status={receipt.status} error={receipt.error_type}")
        return receipt


async def send_community_card(
    bot: Bot,
    event: GroupMessageEvent,
    card: CommunityCard,
    *,
    sender_uid: int,
    delivery_mode: DeliveryMode = "quote",
) -> None:
    """Render a community DTO through the existing CQ-safe text/image transport."""
    await send_segments(
        bot,
        event,
        render_card_text(card),
        at_me=True,
        sender_uid=sender_uid,
        delivery_mode=delivery_mode,
    )
