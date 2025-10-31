"""Deterministic, rate-limited reactions to configured group topics."""

from __future__ import annotations

import base64
import re
import time
from functools import lru_cache
from pathlib import Path

from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, MessageSegment
from nonebot.log import logger

from ..config import get_settings
from . import outbound
from .safety import can_reply

_SETTINGS = get_settings()
_MIDJOURNEY_RE = re.compile(r"mid[\s_-]*journey", re.IGNORECASE)
_ASSET_PATH = Path("data/mj.gif")
_last_sent_at: dict[int, float] = {}


def matches_mj_topic(text: str) -> bool:
    """Match every message containing ``mj`` or a Midjourney spelling."""
    value = (text or "").strip()
    return bool(value and ("mj" in value.casefold() or _MIDJOURNEY_RE.search(value)))


@lru_cache(maxsize=1)
def _image_segment() -> MessageSegment:
    """Load the operator-provided GIF once and use base64 so OneBot needs no shared file path."""
    encoded = base64.b64encode(_ASSET_PATH.read_bytes()).decode("ascii")
    return MessageSegment.image(f"base64://{encoded}")


async def try_handle(bot: Bot, event: GroupMessageEvent, text: str, *, now: float | None = None) -> bool:
    """Send the MJ GIF when matched; return True even when cooldown suppresses it."""
    if not matches_mj_topic(text) or not _ASSET_PATH.is_file() or int(event.user_id) == int(bot.self_id):
        return False
    gid = int(event.group_id)
    current = time.time() if now is None else now
    cooldown = _SETTINGS.mj_reaction_cooldown_seconds
    if cooldown > 0 and current - _last_sent_at.get(gid, 0.0) < cooldown:
        logger.info(f"群 {gid} MJ GIF 命中但处于冷却 cooldown={cooldown}s")
        return True
    ok, reason = can_reply(gid)
    if not ok:
        logger.info(f"群 {gid} MJ GIF 命中但被风控跳过: {reason}")
        return True
    _last_sent_at[gid] = current
    try:
        await outbound.send_group(
            bot,
            gid,
            _image_segment(),
            source="topic_reactions.mj",
            delivery_key=f"mj-reaction:{gid}:{int(event.message_id)}",
        )
    except Exception:
        if _last_sent_at.get(gid) == current:
            _last_sent_at.pop(gid, None)
        raise
    logger.info(f"群 {gid} MJ GIF 已发送 uid={int(event.user_id)}")
    return True
