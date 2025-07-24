"""Reject member-authored messages that impersonate automatic moderation notices."""

from __future__ import annotations

import re

from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent
from nonebot.log import logger

from . import db, outbound
from .moderation_text import compact_text

AUDIT_TOOL = "fake_moderation_notice_recall"

_NOTICE_PATTERNS = (
    re.compile(r"检测到.*(?:已禁言|已撤回|移出群|拒绝重新加入)"),
    re.compile(r"24小时内.*(?:再犯|第\d+次).*(?:禁言|移出群)"),
    re.compile(r"重复刷屏.*已禁言"),
)


def is_fake_notice(text: str) -> bool:
    """Match only the bot's distinctive enforcement templates, not normal discussion."""
    value = compact_text(text)
    return any(pattern.search(value) for pattern in _NOTICE_PATTERNS)


async def check_and_recall(bot: Bot, event: GroupMessageEvent, text: str) -> bool:
    if int(event.user_id) == int(bot.self_id) or not is_fake_notice(text):
        return False
    success = False
    error = ""
    try:
        await bot.call_api("delete_msg", message_id=int(event.message_id))
        success = True
        await outbound.send_group(
            bot,
            int(event.group_id),
            "检测到成员伪造管理公告，消息已撤回；处罚信息只认小火猴账号发出的通知。",
            source="moderation.fake_notice",
        )
    except Exception as exc:
        error = str(exc)[:200]
        logger.warning(f"伪造管理公告撤回失败 mid={event.message_id}: {exc}")
    await db.admin_log(
        int(event.group_id),
        int(bot.self_id),
        AUDIT_TOOL,
        {"target": int(event.user_id), "message_id": int(event.message_id)},
        success,
        error,
    )
    return True
