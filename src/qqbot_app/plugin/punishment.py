"""
违规升级处罚 —— 用户消息命中政治敏感词时触发
- 1 次: 禁言 10 分钟 + 撤回该消息 + 群里发警告
- 2 次: 禁言 30 分钟 + 撤回 + 警告
- 3+ 次: 踢出群 + 拒绝再加群申请 + 撤回 + 警告

设计:
- 计数滚动窗口 24h, 跨天衰减(不秋后算账)
- 普通管理员与成员一视同仁；仅群主和 bot 自己因权限边界豁免
- 计数 + 操作日志落 SQLite, 重启不丢
- 外部动作失败时记录 warning，不让审核异常中断消息处理
"""

import asyncio
import time
from collections import defaultdict

from nonebot.adapters.onebot.v11 import Bot
from nonebot.log import logger

from ..config import get_settings
from . import db, outbound

ADMIN_QQ = get_settings().admin_qq or 0

# 计数滚动窗口 (秒)
WINDOW_SEC = 24 * 3600

# 每次违规对应的动作
MUTE_1ST_SEC = 600  # 10 min
MUTE_2ND_SEC = 1800  # 30 min
# 3+ 次直接 kick
_punish_locks: dict[tuple[int, int], asyncio.Lock] = defaultdict(asyncio.Lock)


async def _is_exempt(bot: Bot, group_id: int, user_id: int, self_qq: int) -> bool:
    """群主、bot 和配置管理员豁免自动禁言；违规消息仍尽力撤回。"""
    if user_id == self_qq or (ADMIN_QQ and user_id == ADMIN_QQ):
        return True
    try:
        info = await bot.get_group_member_info(group_id=group_id, user_id=user_id, no_cache=False)
        role = (info or {}).get("role", "member")
        return role == "owner"
    except Exception as e:
        logger.warning(f"punishment: 查群员角色失败 gid={group_id} uid={user_id}: {e}")
        # Role lookup failures are ambiguous; skip destructive actions rather than risk punishing an owner.
        return True


async def _punish_violation_locked(
    bot: Bot,
    group_id: int,
    user_id: int,
    nick: str,
    self_qq: int,
    message_id: int,
    hit_word: str,
    violation_kind: str = "文字违规",
) -> None:
    """
    用户消息命中黑名单 → 执行升级处罚
    传入 message_id 用于撤回; hit_word 用于日志和警告文案
    """
    # 1) 所有人的违规消息都先尽力撤回；豁免仅影响禁言/踢人。
    try:
        await bot.call_api("delete_msg", message_id=message_id)
        logger.info(f"punishment: 撤回违规消息 mid={message_id}")
    except Exception as e:
        logger.warning(f"punishment: 撤回 mid={message_id} 失败: {e}")

    if await _is_exempt(bot, group_id, user_id, self_qq):
        logger.info(f"punishment: gid={group_id} uid={user_id} 豁免自动处罚, 命中 {hit_word!r}")
        await db.admin_log(
            group_id,
            self_qq,
            "punish_violation_exempt_recall",
            {
                "target": user_id,
                "nick": nick[:40],
                "hit": hit_word[:40],
                "kind": violation_kind[:40],
                "action": "recall_only",
            },
            True,
            "",
        )
        return

    # 2) 从 SQLite 读取 24 小时窗口，容器重启后仍能正确升级。
    previous = await db.count_admin_actions_since(
        tool="punish_violation",
        group_id=group_id,
        since_ts=time.time() - WINDOW_SEC,
        arg_key="target",
        arg_value=user_id,
    )
    n = previous + 1
    logger.warning(f"punishment: gid={group_id} uid={user_id} ({nick}) 第 {n} 次违规, 命中 {hit_word!r}")

    # 3) 按次数升级动作
    if n == 1:
        action = "禁言 10 分钟"
        try:
            await bot.set_group_ban(group_id=group_id, user_id=user_id, duration=MUTE_1ST_SEC)
        except Exception as e:
            logger.warning(f"punishment: 禁言 1st 失败: {e}")
            action = "禁言失败"
        warn = f"检测到{violation_kind}，已{action}。24 小时内再犯将加重处罚，累计 3 次移出群。"
    elif n == 2:
        action = "禁言 30 分钟"
        try:
            await bot.set_group_ban(group_id=group_id, user_id=user_id, duration=MUTE_2ND_SEC)
        except Exception as e:
            logger.warning(f"punishment: 禁言 2nd 失败: {e}")
            action = "禁言失败"
        warn = f"检测到第 2 次{violation_kind}，已{action}。再次违规将移出群并拒绝重新加入。"
    else:
        action = "踢出群 + 加群申请拉黑"
        try:
            await bot.set_group_kick(group_id=group_id, user_id=user_id, reject_add_request=True)
        except Exception as e:
            logger.warning(f"punishment: 踢人失败: {e}")
            action = "踢人失败"
        warn = f"检测到第 {n} 次{violation_kind}，已{action}。"

    # 4) 群里发警告 (让其他人也看到, 起威慑作用)
    try:
        await outbound.send_group(bot, group_id, warn, source="moderation.punishment")
    except Exception as e:
        logger.warning(f"punishment: 警告消息发送失败: {e}")

    # 5) 同步落库，避免短时间连续事件在日志写入前读取到旧计数。
    await db.admin_log(
        group_id,
        self_qq,
        "punish_violation",
        {
            "target": user_id,
            "nick": nick[:40],
            "hit": hit_word[:40],
            "kind": violation_kind[:40],
            "offense_count": n,
            "action": action,
        },
        not action.endswith("失败"),
        "" if not action.endswith("失败") else action,
    )


async def punish_violation(
    bot: Bot,
    group_id: int,
    user_id: int,
    nick: str,
    self_qq: int,
    message_id: int,
    hit_word: str,
    violation_kind: str = "文字违规",
) -> None:
    """按成员串行执行处罚，防止短时间并发消息读取到相同的历史次数。"""
    async with _punish_locks[(group_id, user_id)]:
        await _punish_violation_locked(
            bot=bot,
            group_id=group_id,
            user_id=user_id,
            nick=nick,
            self_qq=self_qq,
            message_id=message_id,
            hit_word=hit_word,
            violation_kind=violation_kind,
        )


def _reset_for_test() -> None:
    """保留测试入口；文字违规计数现已完全由测试替身数据库控制。"""
    _punish_locks.clear()
