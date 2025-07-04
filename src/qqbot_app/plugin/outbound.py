"""Single audited gateway for outbound QQ messages.

Reactive replies still go straight to OneBot for low latency.  Proactive callers
provide a deterministic ``delivery_key`` so retries share one durable claim.
Ambiguous adapter failures are recorded as ``uncertain`` and are never retried
automatically, because OneBot may have delivered the message before timing out.
"""

from __future__ import annotations

import hashlib
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Literal

from nonebot.adapters import MessageTemplate
from nonebot.adapters.onebot.v11 import Bot
from nonebot.adapters.onebot.v11.exception import ApiNotAvailable
from nonebot.exception import FinishedException
from nonebot.log import logger
from nonebot.matcher import Matcher, current_bot, current_event, current_matcher

from . import db
from .runtime_health import group_send_block_reason, safe_api_error_type
from .safety import is_group_enabled

Channel = Literal["group", "private"]
Transport = Callable[[], Awaitable[Any]]
DispatchGuard = Callable[[], bool]


class DeliveryBlocked(RuntimeError):
    """A group is disabled, confirmed missing, or currently muted."""

    def __init__(self, message: str, *, delivery_key: str = "", error_type: str = ""):
        super().__init__(message)
        self.delivery_key = delivery_key
        self.error_type = error_type


class DeliveryUncertain(RuntimeError):
    """The adapter result is ambiguous and must not be retried automatically."""

    def __init__(self, message: str, *, delivery_key: str = "", error_type: str = ""):
        super().__init__(message)
        self.delivery_key = delivery_key
        self.error_type = error_type


@dataclass(frozen=True)
class _Claim:
    available: bool
    should_send: bool
    status: str = ""
    message_id: int = 0
    error_type: str = ""


def _message_id(result: Any) -> int:
    if not isinstance(result, dict):
        return 0
    try:
        value = int(result.get("message_id", 0) or 0)
    except (TypeError, ValueError):
        return 0
    return value


def _payload_digest(message: Any) -> str:
    """Fingerprint a payload without retaining its text or media bytes."""
    return hashlib.sha256(str(message).encode("utf-8", errors="replace")).hexdigest()


def _normalize_key(delivery_key: str | None) -> str:
    key = (delivery_key or "").strip()
    return key if key else f"reactive:{uuid.uuid4().hex}"


async def _claim(
    *,
    delivery_key: str,
    channel: Channel,
    target_id: int,
    source: str,
    payload_sha256: str,
) -> _Claim:
    now = time.time()
    try:
        async with db.transaction(immediate=True) as connection:
            inserted_cursor = await connection.execute(
                """
                INSERT INTO outbound_deliveries(
                    delivery_key, channel, target_id, source, payload_sha256,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'sending', ?, ?)
                ON CONFLICT(delivery_key) DO NOTHING
                """,
                (delivery_key, channel, target_id, source, payload_sha256, now, now),
            )
            inserted = inserted_cursor.rowcount == 1
            await inserted_cursor.close()
            cursor = await connection.execute(
                """
                SELECT channel, target_id, source, payload_sha256, status, message_id, error_type
                FROM outbound_deliveries WHERE delivery_key = ?
                """,
                (delivery_key,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                raise RuntimeError("outbound delivery claim disappeared")
            identity = (str(row[0]), int(row[1]), str(row[2]), str(row[3]))
            expected = (channel, target_id, source, payload_sha256)
            if identity != expected:
                raise ValueError("delivery_key already belongs to a different outbound payload")
            status = str(row[4])
            message_id = int(row[5] or 0)
            if status == "failed":
                await connection.execute(
                    """
                    UPDATE outbound_deliveries
                    SET status = 'sending', attempt_count = attempt_count + 1,
                        error_type = '', updated_at = ?
                    WHERE delivery_key = ? AND status = 'failed'
                    """,
                    (now, delivery_key),
                )
                return _Claim(True, True)
            return _Claim(True, inserted, status, message_id, str(row[6]))
    except RuntimeError as exc:
        if "SQLite is not initialized" not in str(exc):
            raise
        # Isolated unit tests may exercise delivery helpers without application
        # startup. Production startup always initializes SQLite before handlers.
        logger.debug("outbound ledger unavailable before SQLite initialization")
        return _Claim(False, True)


async def _mark(delivery_key: str, status: str, *, message_id: int = 0, error_type: str = "") -> None:
    try:
        async with db.transaction() as connection:
            await connection.execute(
                """
                UPDATE outbound_deliveries
                SET status = ?, message_id = ?, error_type = ?, updated_at = ?
                WHERE delivery_key = ?
                """,
                (status, int(message_id or 0), error_type[:120], time.time(), delivery_key),
            )
    except RuntimeError as exc:
        if "SQLite is not initialized" not in str(exc):
            raise


async def _record_blocked(
    *, delivery_key: str, target_id: int, source: str, payload_sha256: str, reason: str,
) -> _Claim:
    """Persist a preflight rejection without making a transport claim.

    Existing ambiguous or successful rows must keep their original outcome;
    a later mute or departure cannot prove that a previous message was unsent.
    """
    now = time.time()
    try:
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                """
                INSERT INTO outbound_deliveries(
                    delivery_key, channel, target_id, source, payload_sha256,
                    status, attempt_count, error_type, created_at, updated_at
                ) VALUES (?, 'group', ?, ?, ?, 'blocked', 0, ?, ?, ?)
                ON CONFLICT(delivery_key) DO NOTHING
                """,
                (delivery_key, target_id, source, payload_sha256, reason, now, now),
            )
            cursor = await connection.execute(
                """
                SELECT channel, target_id, source, payload_sha256, status, message_id, error_type
                FROM outbound_deliveries WHERE delivery_key = ?
                """,
                (delivery_key,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                raise RuntimeError("outbound blocked row disappeared")
            if (str(row[0]), int(row[1]), str(row[2]), str(row[3])) != (
                "group", target_id, source, payload_sha256,
            ):
                raise ValueError("delivery_key already belongs to a different outbound payload")
            status = str(row[4])
            if status == "failed":
                await connection.execute(
                    """
                    UPDATE outbound_deliveries SET status = 'blocked', error_type = ?, updated_at = ?
                    WHERE delivery_key = ? AND status = 'failed'
                    """,
                    (reason, now, delivery_key),
                )
                status = "blocked"
            return _Claim(True, False, status, int(row[5] or 0), reason if status == "blocked" else str(row[6]))
    except RuntimeError as exc:
        if "SQLite is not initialized" not in str(exc):
            raise
        return _Claim(False, False, "blocked", error_type=reason)


async def _deliver(
    transport: Transport,
    *,
    channel: Channel,
    target_id: int,
    source: str,
    message: Any,
    delivery_key: str | None,
    payload_identity: Any | None = None,
    before_dispatch: DispatchGuard | None = None,
) -> Any:
    if target_id <= 0:
        raise ValueError("outbound target_id must be positive")
    source = source.strip()
    if not source:
        raise ValueError("outbound source is required")
    key = _normalize_key(delivery_key)
    digest = _payload_digest(message if payload_identity is None else payload_identity)
    block_reason = ""
    if channel == "group":
        block_reason = "group_not_enabled" if not is_group_enabled(target_id) else group_send_block_reason(target_id)
    if block_reason:
        claim = await _record_blocked(
            delivery_key=key, target_id=target_id, source=source,
            payload_sha256=digest, reason=block_reason,
        )
    else:
        claim = await _claim(
            delivery_key=key, channel=channel, target_id=target_id,
            source=source, payload_sha256=digest,
        )
    if not claim.should_send:
        if claim.status == "sent":
            logger.info(f"outbound duplicate suppressed key={key} mid={claim.message_id}")
            return {"message_id": claim.message_id, "_delivery_suppressed": True}
        if claim.status == "blocked":
            raise DeliveryBlocked(
                f"group {target_id} delivery blocked: {block_reason or 'previously_blocked'}",
                delivery_key=key, error_type=claim.error_type or block_reason or "previously_blocked",
            )
        raise DeliveryUncertain(
            f"delivery {key} is {claim.status}; automatic resend suppressed",
            delivery_key=key, error_type=claim.error_type or claim.status,
        )
    # A stop/new-thread can arrive while the durable claim waits for SQLite.
    # Evaluate its synchronous guard immediately before dispatch, with no await
    # between a true decision and starting the adapter operation.
    if before_dispatch is not None and not before_dispatch():
        if claim.available:
            try:
                await _mark(key, "blocked", error_type="superseded_thread")
            except Exception as exc:
                logger.warning(f"outbound cancelled claim write failed key={key} error={safe_api_error_type(exc)}")
        raise DeliveryBlocked(
            f"delivery {key} was superseded before dispatch",
            delivery_key=key, error_type="superseded_thread",
        )
    try:
        result = await transport()
    except Exception as exc:
        # ApiNotAvailable is rejected locally before a remote send can occur.
        # Every other adapter result is treated conservatively as ambiguous.
        status = "failed" if isinstance(exc, ApiNotAvailable) else "uncertain"
        error_type = safe_api_error_type(exc)
        if claim.available:
            try:
                await _mark(key, status, error_type=error_type)
            except Exception as ledger_exc:
                # Losing the outcome write cannot make an ambiguous adapter call
                # safe to retry or replace with a fallback payload.
                logger.warning(f"outbound outcome write failed key={key} error={safe_api_error_type(ledger_exc)}")
        logger.warning(
            f"outbound {status} channel={channel} target={target_id} "
            f"source={source} key={key} error={error_type}"
        )
        if status == "uncertain":
            raise DeliveryUncertain(
                f"delivery {key} may already have been sent", delivery_key=key, error_type=error_type,
            ) from exc
        raise
    message_id = _message_id(result)
    if claim.available:
        try:
            await _mark(key, "sent", message_id=message_id)
        except Exception as exc:
            raise DeliveryUncertain(
                f"delivery {key} succeeded but its receipt could not be persisted",
                delivery_key=key, error_type="receipt_write_failed",
            ) from exc
    logger.info(
        f"outbound sent channel={channel} target={target_id} source={source} key={key} mid={message_id}"
    )
    return result


async def send_group(
    bot: Bot,
    group_id: int,
    message: Any,
    *,
    source: str,
    delivery_key: str | None = None,
    payload_identity: Any | None = None,
) -> Any:
    """Send one allowlisted group message through the audited gateway."""
    target = int(group_id)
    return await _deliver(
        lambda: bot.send_group_msg(group_id=target, message=message),
        channel="group",
        target_id=target,
        source=source,
        message=message,
        delivery_key=delivery_key,
        payload_identity=payload_identity,
    )


async def send_private(
    bot: Bot,
    user_id: int,
    message: Any,
    *,
    source: str,
    delivery_key: str | None = None,
    payload_identity: Any | None = None,
) -> Any:
    """Send one private message through the audited gateway."""
    target = int(user_id)
    return await _deliver(
        lambda: bot.send_private_msg(user_id=target, message=message),
        channel="private",
        target_id=target,
        source=source,
        message=message,
        delivery_key=delivery_key,
        payload_identity=payload_identity,
    )


async def send_event(
    bot: Bot,
    event: Any,
    message: Any,
    *,
    source: str,
    delivery_key: str | None = None,
    payload_identity: Any | None = None,
    before_dispatch: DispatchGuard | None = None,
) -> Any:
    """Preserve NoneBot event reply semantics while enforcing the same gateway."""
    group_id = int(getattr(event, "group_id", 0) or 0)
    if group_id > 0:
        return await _deliver(
            lambda: bot.send(event, message),
            channel="group",
            target_id=group_id,
            source=source,
            message=message,
            delivery_key=delivery_key,
            payload_identity=payload_identity,
            before_dispatch=before_dispatch,
        )
    user_id = int(getattr(event, "user_id", 0) or 0)
    return await _deliver(
        lambda: bot.send(event, message),
        channel="private",
        target_id=user_id,
        source=source,
        message=message,
        delivery_key=delivery_key,
        payload_identity=payload_identity,
        before_dispatch=before_dispatch,
    )


async def send_group_api(
    bot: Bot,
    api: str,
    group_id: int,
    payload: Any,
    *,
    source: str,
    delivery_key: str | None = None,
    before_dispatch: DispatchGuard | None = None,
    **params: Any,
) -> Any:
    """Route message-producing OneBot extension APIs through the same ledger."""
    target = int(group_id)
    return await _deliver(
        lambda: bot.call_api(api, group_id=target, **params),
        channel="group",
        target_id=target,
        source=source,
        message=payload,
        delivery_key=delivery_key,
        before_dispatch=before_dispatch,
    )


async def matcher_send(matcher: type[Matcher], message: Any, *, source: str) -> Any:
    """Gateway-backed equivalent of ``Matcher.send`` using NoneBot context vars."""
    del matcher
    rendered = message.format(**current_matcher.get().state) if isinstance(message, MessageTemplate) else message
    return await send_event(current_bot.get(), current_event.get(), rendered, source=source)


async def matcher_finish(matcher: type[Matcher], message: Any, *, source: str) -> None:
    """Send through the gateway and end the current matcher handler."""
    await matcher_send(matcher, message, source=source)
    raise FinishedException
