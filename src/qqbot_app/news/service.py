"""Prepare one immutable edition, then deliver it only inside today's bounded window."""

import asyncio
import base64
import json
import os
import time
from datetime import datetime, timedelta, timezone

from nonebot.adapters.onebot.v11 import MessageSegment
from nonebot.log import logger

from . import editor, image, repository, sources
from .config import get_news_settings

_RENDER_LOCK = asyncio.Lock()

# 早报语音版: AI_NEWS_VOICE=true 时, 图文推送成功后追加一条 TTS 语音(每组每日一条)
_VOICE_ENABLED = os.getenv("AI_NEWS_VOICE", "false").strip().lower() in {"1", "true", "yes"}
_VOICE_MAX_CHARS = 600


def _voice_clip(text: str) -> str:
    """编辑版全文裁成 TTS 可念的口播稿(纯函数, 供测试)。"""
    lines = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "http", "▶", "—")):
            continue
        lines.append(line)
    clip = "。".join(lines)[:_VOICE_MAX_CHARS]
    return clip.rstrip("。,， ") + "。"


async def _send_voice_edition(bot, gid: int, payload: dict, day: str) -> None:
    """图文推送成功后追加早报语音; 失败静默(语音是增强, 不影响图文主流程)。"""
    if not _VOICE_ENABLED:
        return
    voice_key = f"ai-news-voice:{gid}:{day}"
    from ..plugin import db as _db  # 延迟导入避免循环
    from ..plugin import outbound as _outbound

    row = await _db.fetch_one("SELECT status FROM outbound_deliveries WHERE delivery_key=?", (voice_key,))
    if row and row["status"] in {"sent", "sending", "uncertain"}:
        return
    try:
        text = editor.render(payload, preview=True)
        from ..plugin import voice_output

        audio = await voice_output.synthesize(_voice_clip(text))
        segment = MessageSegment.record(f"base64://{base64.b64encode(audio).decode()}")
        await _outbound.send_group(
            bot, gid, segment, source="ai_news.voice", delivery_key=voice_key
        )
        logger.info(f"ai_news 语音版已发 group={gid}")
    except Exception as exc:
        logger.warning(f"ai_news 语音版失败 group={gid}: {type(exc).__name__}: {exc}")


async def _picture(payload: dict, *, preview: bool = False) -> MessageSegment:
    """One renderer at a time keeps preview and scheduled PNG peaks from overlapping."""
    async with _RENDER_LOCK:
        task = asyncio.create_task(asyncio.to_thread(image.render, payload, preview=preview))
        try:
            data = await asyncio.shield(task)
        except asyncio.CancelledError:
            # A cancelled await cannot stop a Pillow thread; retain the lock until it ends.
            await task
            raise
    return MessageSegment.image(data)


async def _audit_delivery(day: str, now: float) -> None:
    """Freeze one per-group result after the deadline without sending or replaying news."""
    from ..plugin import db, runtime_health, safety

    if await repository.get_delivery_audit(day) is not None:
        return
    row = await repository.get(f"daily:{day}")
    paused = await repository.is_paused()
    groups = {}
    for group in sorted(safety.ENABLED_GROUPS):
        gid = int(group)
        previous = await db.fetch_one(
            "SELECT status,error_type FROM outbound_deliveries WHERE delivery_key=?",
            (f"ai-news:{gid}:{day}",),
        )
        if previous:
            groups[group] = dict(previous)
            continue
        reason = await repository.get_delivery_note(day, gid)
        if not reason:
            reason = "paused" if paused else runtime_health.group_send_block_reason(gid)
        if not reason and not safety.is_group_enabled(gid):
            reason = "group_paused"
        if not reason and (not row or row["status"] != "ready"):
            reason = "generation:" + (row["error"] or row["status"] if row else "not_started")
        groups[group] = {"status": "skipped" if reason in {"paused", "group_paused", "group_missing", "group_muted", "quiet_hours"} else "missed",
                         "error_type": reason or "delivery_not_attempted"}
    summary = {"day": day, "created_at": now, "groups": groups}
    if await repository.save_delivery_audit(day, summary):
        counts = {status: sum(value["status"] == status for value in groups.values())
                  for status in ("sent", "uncertain", "blocked", "missed", "skipped")}
        logger.info(f"ai_news deadline day={day} outcomes={counts}")


async def prepare(key: str, kind: str, end: datetime, *, now: float | None = None) -> dict | None:
    timestamp = time.time() if now is None else now
    start = end - timedelta(days=1)
    owner = await repository.claim(key, kind, start, end, timestamp)
    row = await repository.get(key)
    if not owner:
        return row
    # Retries always collect the original window, even when a preview is requested later.
    start = datetime.fromisoformat(row["window_start"])
    end = datetime.fromisoformat(row["window_end"])
    try:
        async with asyncio.timeout(270):
            collection = await sources.collect(start, end)
            history = await repository.history(timestamp)
            payload = await editor.edit(collection, start, end, history, get_news_settings().max_items)
            message = editor.render(payload)
            await repository.save_ready(key, owner, payload, message, timestamp)
        logger.info(f"ai_news ready key={key} items={len(payload['items'])} degraded={bool(payload['failed_sources'])}")
    except Exception as exc:
        error = str(exc) if isinstance(exc, sources.NewsError) else type(exc).__name__
        await repository.fail(key, owner, error, timestamp)
        logger.warning(f"ai_news generation failed key={key} reason={error}")
    return await repository.get(key)


async def tick(bot, now: datetime | None = None) -> None:
    from ..plugin import db, outbound, runtime_health, safety

    settings = get_news_settings()
    if not settings.enabled:
        return
    current = now or datetime.now(timezone.utc)
    delivery, cutoff = settings.slot(current)
    deadline = delivery + timedelta(minutes=settings.grace_minutes)
    # This intentionally does not replay yesterday's missed edition on restart.
    if current < cutoff:
        return
    await repository.ensure_schema()
    if current >= deadline:
        await _audit_delivery(str(delivery.date()), current.timestamp())
        return
    if await repository.is_paused():
        return
    await repository.cleanup(current.timestamp())
    key = f"daily:{delivery.date()}"
    row = await prepare(key, "daily", cutoff, now=current.timestamp())
    current = now or datetime.now(timezone.utc)
    if not row or row["status"] != "ready" or not delivery <= current < deadline:
        return
    # Recheck the switch after slow network/model calls, so pause can stop an in-flight edition.
    if not get_news_settings().enabled or await repository.is_paused():
        return
    picture = None
    for group in sorted(safety.ENABLED_GROUPS):
        gid = int(group)
        reason = runtime_health.group_send_block_reason(gid)
        if not reason and not safety.is_group_enabled(gid):
            reason = "group_paused"
        if not reason and safety.is_quiet_hours():
            reason = "quiet_hours"
        if reason:
            await repository.record_delivery_note(str(delivery.date()), gid, reason)
            continue
        delivery_key = f"ai-news:{gid}:{delivery.date()}"
        previous = await db.fetch_one("SELECT status,attempt_count FROM outbound_deliveries WHERE delivery_key=?", (delivery_key,))
        if previous and previous["status"] != "failed":
            if previous["status"] in {"sent", "sending", "uncertain"}:
                await repository.mark_published(key, current.timestamp())
            continue
        if previous and previous["attempt_count"] >= 3:
            continue
        allowed, reason = safety.can_reply(gid)
        if not allowed:
            await repository.record_delivery_note(str(delivery.date()), gid, "rate_limit:" + reason)
            continue
        try:
            # Render once per tick off the event loop and reuse one image for all groups.
            if picture is None:
                picture = await _picture(json.loads(row["payload"]))
            await outbound.send_group(bot, gid, picture, source="ai_news.daily", delivery_key=delivery_key)
            await repository.mark_published(key, current.timestamp())
            await _send_voice_edition(bot, gid, json.loads(row["payload"]), str(delivery.date()))
        except outbound.DeliveryUncertain:
            await repository.mark_published(key, current.timestamp())
            logger.warning(f"ai_news delivery uncertain group={gid}; automatic resend disabled")
        except Exception as exc:
            await repository.record_delivery_note(str(delivery.date()), gid, type(exc).__name__)
            logger.warning(f"ai_news delivery failed group={gid} reason={type(exc).__name__}")


async def preview(now: datetime | None = None, *, as_image: bool = False) -> str | MessageSegment:
    settings = get_news_settings()
    if not settings.enabled:
        return "AI 要闻未启用（FEATURE_AI_NEWS=false）。"
    await repository.ensure_schema()
    current = now or datetime.now(timezone.utc)
    delivery, _ = settings.slot(current)
    row = await repository.get(f"daily:{delivery.date()}")
    if not row or row["status"] != "ready":
        # One preview edition per day bounds manual collection costs. It never consumes a daily delivery key.
        row = await prepare(f"preview:{delivery.date()}", "preview", current.astimezone(delivery.tzinfo), now=current.timestamp())
    if not row or row["status"] != "ready":
        return f"AI 要闻预览暂不可用：{row['error'] or row['status'] if row else 'unknown'}。未向群发送。"
    payload = json.loads(row["payload"])
    if as_image:
        return await _picture(payload, preview=True)
    return editor.render(payload, preview=True)


async def status() -> str:
    from ..plugin import db

    settings = get_news_settings()
    await repository.ensure_schema()
    paused = await repository.is_paused()
    rows = await db.fetch_all("SELECT edition_key,status,attempts,error FROM ai_news_editions ORDER BY created_at DESC LIMIT 3")
    lines = [f"AI 要闻：{'开启' if settings.enabled else '关闭'} / {'已暂停' if paused else '未暂停'}",
             f"播报：{settings.timezone} {settings.hour:02}:{settings.minute:02}，最多 {settings.max_items} 条",
             "提前10分钟采集；当日迟到最多补发" + str(settings.grace_minutes) + "分钟；预览每日缓存。"]
    for row in rows:
        lines.append(f"{row['edition_key']}：{row['status']}，尝试 {row['attempts']}/3 {row['error']}")
    deliveries = await db.fetch_all("""SELECT target_id,status FROM outbound_deliveries
        WHERE source='ai_news.daily' AND created_at>=? ORDER BY created_at DESC LIMIT 10""", (time.time() - 86400,))
    lines.extend(f"群 {row['target_id']} 投递：{row['status']}" for row in deliveries)
    audit = await repository.latest_delivery_audit()
    if audit:
        lines.append(f"截止核对 {audit['day']}：")
        lines.extend(f"群 {gid}：{value['status']} {value.get('error_type', '')}"
                     for gid, value in audit["groups"].items())
    return "\n".join(lines)
