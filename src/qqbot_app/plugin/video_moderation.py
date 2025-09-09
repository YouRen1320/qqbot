"""Moderate native QQ videos by downloading once and reviewing sampled frames."""

from __future__ import annotations

import hashlib
import os

from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent
from nonebot.log import logger

from . import image_moderation, video_parse


def extract_video_candidate(event: GroupMessageEvent) -> tuple[str, str] | None:
    for segment in event.message:
        if segment.type != "video":
            continue
        data = segment.data or {}
        url = str(data.get("url") or data.get("file") or "")
        if not url.startswith(("http://", "https://")):
            continue
        stable = str(data.get("file") or data.get("file_unique") or url)
        return url, hashlib.sha256(stable.encode()).hexdigest()
    return None


async def check_and_enforce(bot: Bot, event: GroupMessageEvent) -> bool:
    """Return True only when a sampled native video was recalled by policy."""
    extracted = extract_video_candidate(event)
    if extracted is None or int(event.user_id) == int(bot.self_id):
        return False
    url, fingerprint = extracted
    path = await video_parse._download_to_tmp(url)
    if not path:
        await image_moderation._alert_unavailable(bot, event, "视频无法下载")
        return False
    try:
        grid = await video_parse.grab_grid(path, 0)
        if not grid:
            await image_moderation._alert_unavailable(bot, event, "视频无法抽帧")
            return False
        candidate = image_moderation.candidate_from_bytes(
            grid,
            fingerprint=fingerprint,
            media_kind="视频",
        )
        if candidate is None:
            await image_moderation._alert_unavailable(bot, event, "视频帧格式异常")
            return False
        return await image_moderation.review_candidate(bot, event, candidate)
    except Exception as exc:
        logger.warning(f"video_moderation: 处理失败 {type(exc).__name__}: {exc}")
        await image_moderation._alert_unavailable(bot, event, "视频审核异常")
        return False
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
