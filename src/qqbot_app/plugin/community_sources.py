"""Resolve a replied OneBot message into a bounded community highlight snapshot."""

from __future__ import annotations

import re
import time
from typing import Any

from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent

from ..community.models import HighlightSource


def reply_message_id(event: GroupMessageEvent) -> int:
    reply = getattr(event, "reply", None)
    for attribute in ("message_id", "id"):
        value = getattr(reply, attribute, 0) if reply is not None else 0
        if str(value).isdigit() and int(value) > 0:
            return int(value)
    for segment in event.message:
        if segment.type == "reply":
            value = segment.data.get("id", 0)
            if str(value).isdigit() and int(value) > 0:
                return int(value)
    return 0


def _segment_parts(raw: Any) -> tuple[str, str, str, str, str, int]:
    """Return bounded text and first media/file metadata from OneBot payloads."""
    if isinstance(raw, str):
        kinds = [kind for kind in ("image", "video", "record", "file") if f"[CQ:{kind}," in raw]
        url_match = re.search(r"\[CQ:(?:image|video|record|file),[^\]]*url=([^,\]]+)", raw)
        name_match = re.search(r"\[CQ:file,[^\]]*(?:name|file)=([^,\]]+)", raw)
        text = re.sub(r"\[CQ:[^\]]+\]", "", raw).strip()
        kind = kinds[0] if kinds else "none"
        name = name_match.group(1) if name_match else ""
        return text, kind, (url_match.group(1) if url_match else ""), name[:255], "", 0
    text_parts: list[str] = []
    media_kind = "none"
    media_url = ""
    file_name = ""
    mime_type = ""
    file_size = 0
    for segment in raw or []:
        segment_type = (
            str(segment.get("type", "")) if isinstance(segment, dict) else str(getattr(segment, "type", ""))
        )
        data = segment.get("data", {}) if isinstance(segment, dict) else getattr(segment, "data", {})
        data = data or {}
        if segment_type == "text":
            text_parts.append(str(data.get("text", "")))
        elif segment_type in {"image", "video", "record", "file"} and media_kind == "none":
            media_kind = segment_type
            candidate = str(data.get("url") or data.get("file_url") or "")
            if candidate.startswith(("http://", "https://")):
                media_url = candidate
            if segment_type == "file":
                file_name = str(data.get("name") or data.get("file_name") or data.get("file") or "")[:255]
                mime_type = str(data.get("mime_type") or data.get("content_type") or "")[:120]
                try:
                    file_size = max(0, int(data.get("file_size") or data.get("size") or 0))
                except (TypeError, ValueError):
                    file_size = 0
    return "".join(text_parts).strip(), media_kind, media_url, file_name, mime_type, file_size


async def resolve_highlight_source(bot: Bot, event: GroupMessageEvent) -> HighlightSource | None:
    """Fail closed when the reply is missing, withdrawn, cross-group, or malformed."""
    message_id = reply_message_id(event)
    if message_id <= 0:
        return None
    try:
        payload = await bot.get_msg(message_id=message_id)
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    payload_group = int(payload.get("group_id", 0) or 0)
    if payload_group and payload_group != int(event.group_id):
        return None
    sender = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
    user_id = int(payload.get("user_id") or sender.get("user_id") or 0)
    if user_id <= 0:
        return None
    text, media_kind, media_url, file_name, mime_type, file_size = _segment_parts(
        payload.get("message") or payload.get("raw_message")
    )
    nick = str(sender.get("card") or sender.get("nickname") or f"用户{user_id}").strip()
    summary = {"image": "图片", "video": "视频", "record": "语音", "file": "文件"}.get(media_kind, "")
    if media_kind == "file" and file_name:
        summary = f"文件：{file_name}"
    return HighlightSource(
        message_id=int(payload.get("message_id") or message_id),
        user_id=user_id,
        nick=nick[:80],
        text=text[:2000],
        sent_at=float(payload.get("time") or getattr(event, "time", 0) or time.time()),
        media_kind=media_kind,
        media_url=media_url,
        media_summary=summary,
        file_name=file_name,
        mime_type=mime_type,
        file_size=file_size,
    )
