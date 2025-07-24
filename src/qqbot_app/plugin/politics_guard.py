"""Political-discussion guard with recall-first, graduated enforcement."""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict

from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent
from nonebot.log import logger

from . import db, outbound, punishment
from .blacklist import is_political_content

WINDOW_SEC = 24 * 3600
ACTION_TOOL = "political_violation"
_locks: dict[tuple[int, int], asyncio.Lock] = defaultdict(asyncio.Lock)


async def _handle_locked(
    bot: Bot,
    event: GroupMessageEvent,
    nick: str,
    rule: str,
) -> None:
    group_id = int(event.group_id)
    user_id = int(event.user_id)
    self_qq = int(bot.self_id)

    recall_success = False
    recall_error = ""
    try:
        await bot.call_api("delete_msg", message_id=int(event.message_id))
        recall_success = True
    except Exception as exc:
        recall_error = str(exc)[:200]
        logger.warning(f"politics_guard: 撤回失败 mid={event.message_id}: {exc}")

    exempt = await punishment._is_exempt(bot, group_id, user_id, self_qq)
    previous = await db.count_admin_actions_since(
        tool=ACTION_TOOL,
        group_id=group_id,
        since_ts=time.time() - WINDOW_SEC,
        arg_key="target",
        arg_value=user_id,
    )
    offense = previous + 1
    action_success = recall_success
    error = recall_error

    if exempt:
        action = "recall_exempt"
        warning = "本群不讨论政治，相关消息已撤回。"
    elif offense == 1:
        action = "recall_only"
        warning = "本群不讨论政治，相关消息已撤回；再次发布将禁言 10 分钟。"
    elif offense == 2:
        action = "mute_600"
        warning = "再次发布政治内容，消息已撤回并禁言 10 分钟。"
        try:
            await bot.set_group_ban(group_id=group_id, user_id=user_id, duration=600)
            action_success = True
        except Exception as exc:
            error = str(exc)[:200]
            action_success = False
    elif offense == 3:
        action = "mute_1800"
        warning = "第 3 次发布政治内容，消息已撤回并禁言 30 分钟。"
        try:
            await bot.set_group_ban(group_id=group_id, user_id=user_id, duration=1800)
            action_success = True
        except Exception as exc:
            error = str(exc)[:200]
            action_success = False
    else:
        action = "kick"
        warning = f"24 小时内第 {offense} 次发布政治内容，已移出群并拒绝再次加入。"
        try:
            await bot.set_group_kick(
                group_id=group_id,
                user_id=user_id,
                reject_add_request=True,
            )
            action_success = True
        except Exception as exc:
            error = str(exc)[:200]
            action_success = False

    try:
        await outbound.send_group(bot, group_id, warning, source="moderation.politics")
    except Exception as exc:
        logger.warning(f"politics_guard: 提示发送失败 gid={group_id}: {exc}")

    await db.admin_log(
        group_id,
        self_qq,
        ACTION_TOOL,
        {
            "target": user_id,
            "nick": nick[:40],
            "message_id": int(event.message_id),
            "rule": rule[:60],
            "offense_count": offense,
            "action": action,
            "recall_success": recall_success,
        },
        action_success,
        error,
    )


async def handle_match(
    bot: Bot,
    event: GroupMessageEvent,
    nick: str,
    rule: str,
) -> None:
    """Apply the political-content ladder to an already classified message."""
    key = (int(event.group_id), int(event.user_id))
    async with _locks[key]:
        await _handle_locked(bot, event, nick, rule)


async def check_and_handle(
    bot: Bot,
    event: GroupMessageEvent,
    text: str,
    nick: str,
) -> bool:
    """Return True when text is political and has been handled."""
    matched, rule = is_political_content(text)
    if not matched:
        return False
    if int(event.user_id) == int(bot.self_id):
        return True
    await handle_match(bot, event, nick, rule)
    return True


def _reset_for_test() -> None:
    _locks.clear()
