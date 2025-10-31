"""Daily retention, optional Profile messages, and self-maintenance patrol scheduling."""

import asyncio
from datetime import datetime, timedelta
from pathlib import Path

import nonebot
from nonebot.adapters.onebot.v11 import Bot
from nonebot.log import logger

from ..config import get_settings
from ..profile_loader import PROFILE
from . import ai_news, db, outbound, recall, scheduled_messages
from .delivery import build_safe_message
from .safety import ENABLED_GROUPS, can_reply

FEATURES = get_settings().features
SCHEDULED_MESSAGE_HOUR = get_settings().scheduled_message_hour
DAILY_TOPIC_HOUR = get_settings().daily_topic_hour
HOTLIST_SLOT = get_settings().hotlist_push_hour * 60 + get_settings().hotlist_push_minute

# Profile messages use one configurable daily slot.
_MESSAGE_MINUTE = 0

# 已触发过的 (group_id, date_str, slot_name)；每天清一次
_fired: set[tuple[int, str, str]] = set()
_last_clean_date: str = ""
_last_trim_date: str = ""
_last_backup_date: str = ""

# SQLite 备份保留天数
_BACKUP_KEEP_DAYS = 7


# 容忍迟到：到点后这么多分钟内仍可补发；过了就当今天错过
# The loop runs every 60 seconds, so a tolerance avoids missing the slot after jitter or restart.
_LATE_TOLERANCE_MIN = 5


async def _send_to_group(bot: Bot, group_id: int, text: str, *, delivery_key: str) -> bool:
    try:
        sent = await outbound.send_group(
            bot,
            group_id,
            build_safe_message(text),
            source="scheduler.proactive",
            delivery_key=delivery_key,
        )
        # 拿到 message_id 给撤回保护用
        mid = sent.get("message_id") if isinstance(sent, dict) else None
        if mid:
            recall.remember_sent(group_id, mid)
        return True
    except Exception as e:
        logger.warning(f"定时梗发送失败 group={group_id}: {e}")
        return False


async def _tick_scheduled_messages(bot: Bot, now: datetime, today: str) -> None:
    cur = now.hour * 60 + now.minute
    sched = SCHEDULED_MESSAGE_HOUR * 60 + _MESSAGE_MINUTE
    if not (0 <= cur - sched <= _LATE_TOLERANCE_MIN):
        return
    text = scheduled_messages.text_for_today(PROFILE.scheduled_messages)
    if not text:
        return
    for gid_str in ENABLED_GROUPS:
        try:
            gid = int(gid_str)
        except ValueError:
            continue
        key = (gid, today, "scheduled_message")
        if key in _fired:
            continue
        ok, reason = can_reply(gid)
        if not ok:
            logger.info(f"Profile 定时消息 群 {gid} 被风控跳过: {reason}")
            _fired.add(key)
            continue
        await _send_to_group(bot, gid, text, delivery_key=f"scheduled-message:{gid}:{today}")
        _fired.add(key)
        logger.info(f"Profile 定时消息 已发到群 {gid}: {text}")


async def _tick_hotlist(bot: Bot, now: datetime, today: str) -> None:
    """每日热榜推送：HOTLIST_PUSH_HOUR:MINUTE 推一次微博/知乎/B站合并摘要。"""
    from . import hotlist

    cur = now.hour * 60 + now.minute
    if not (0 <= cur - HOTLIST_SLOT <= _LATE_TOLERANCE_MIN):
        return
    text = await hotlist.daily_digest_for_push()
    if not text:
        logger.warning("热榜推送跳过: 所有数据源均不可用")
        return
    for gid_str in ENABLED_GROUPS:
        try:
            gid = int(gid_str)
        except ValueError:
            continue
        key = (gid, today, "hotlist")
        if key in _fired:
            continue
        ok, reason = can_reply(gid)
        if not ok:
            logger.info(f"热榜推送 群 {gid} 被风控跳过: {reason}")
            _fired.add(key)
            continue
        await _send_to_group(bot, gid, text, delivery_key=f"hotlist:{gid}:{today}")
        _fired.add(key)
        logger.info(f"热榜推送 已发到群 {gid}")


async def _tick_daily_topic(bot: Bot, now: datetime, today: str) -> None:
    """每日主动话题：每群每天最多一条，fired-key 防重发，风控群跳过。"""
    from . import daily_topic

    cur = now.hour * 60 + now.minute
    sched = DAILY_TOPIC_HOUR * 60
    if not (0 <= cur - sched <= _LATE_TOLERANCE_MIN):
        return
    for gid_str in ENABLED_GROUPS:
        try:
            gid = int(gid_str)
        except ValueError:
            continue
        key = (gid, today, "daily_topic")
        if key in _fired:
            continue
        ok, reason = can_reply(gid)
        if not ok:
            logger.info(f"每日话题 群 {gid} 被风控跳过: {reason}")
            _fired.add(key)
            continue
        text = await daily_topic.topic_for(gid, today)
        if await _send_to_group(bot, gid, text, delivery_key=f"daily-topic:{gid}:{today}"):
            logger.info(f"每日话题 已发到群 {gid}")
        _fired.add(key)


async def _tick_trim(today: str) -> None:
    """Run retention once per process day, including immediately after a late startup."""
    global _last_trim_date
    if _last_trim_date == today:
        return
    for gid_str in ENABLED_GROUPS:
        try:
            gid = int(gid_str)
        except ValueError:
            continue
        await db.trim(gid)
    await db.trim_usage_log()
    await db.trim_admin_log()
    await db.trim_outbound_deliveries()
    _last_trim_date = today
    logger.info("SQLite trim 已执行（history + usage_log + admin_log + outbound_deliveries）")


async def _tick_backup(today: str) -> None:
    """每日备份 SQLite 文件，保留最近 N 天。"""
    global _last_backup_date
    if _last_backup_date == today:
        return
    _last_backup_date = today
    try:
        src = Path(get_settings().db_path)
        if not src.is_file():
            return
        bak = src.with_suffix(f".{today}.db.bak")
        if not bak.exists():
            await db.backup_to(bak)
            logger.info(f"SQLite 备份完成: {bak}")
        # 清理过期备份
        cutoff = datetime.now() - timedelta(days=_BACKUP_KEEP_DAYS)
        for old in src.parent.glob("*.db.bak"):
            try:
                # 文件名格式: qqbot.YYYY-MM-DD.db.bak
                parts = old.stem.split(".")
                if len(parts) >= 2:
                    date_str = parts[-2]
                    file_date = datetime.strptime(date_str, "%Y-%m-%d")
                    if file_date < cutoff:
                        old.unlink()
                        logger.info(f"清理过期 SQLite 备份: {old.name}")
            except (ValueError, OSError):
                pass
    except Exception as e:
        logger.warning(f"SQLite 备份失败: {e}")


_last_patrol_hour: int = -1
_multi_bot_warned: bool = False


async def _tick_patrol(bot: Bot, now: datetime) -> None:
    """每整点执行 AI 维护巡逻，由 maintain_commands.patrol_tick 决定是否通知管理员。"""
    global _last_patrol_hour
    if not FEATURES.self_maintain:
        return
    from . import maintain_commands

    cur_hour = now.hour
    if cur_hour == _last_patrol_hour:
        return
    # 启动后第一轮不立刻巡逻(等 logs 攒一会儿); 至少跑过 5 分钟
    import time as _time

    if _time.time() - _start_ts < 300:
        return
    _last_patrol_hour = cur_hour
    try:
        await maintain_commands.patrol_tick(bot)
    except Exception as e:
        logger.warning(f"巡逻 tick 异常: {e}")


_start_ts = 0.0


async def _loop() -> None:
    global _last_clean_date, _start_ts, _multi_bot_warned
    import time as _time

    _start_ts = _time.time()
    if FEATURES.scheduler and not PROFILE.scheduled_messages:
        # 2026-08-15 审计 P2-17：开关开着但没有任何定时内容，到点空转。
        logger.warning(
            "FEATURE_SCHEDULER 已开启但 Profile 没有配置任何定时消息；"
            "在 profile.toml 的 [scheduled_messages] 加内容，或关掉开关"
            "（每日话题是独立的 FEATURE_DAILY_TOPIC）"
        )
    await asyncio.sleep(5)  # 让 NoneBot 完全就绪
    while True:
        try:
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            if today != _last_clean_date:
                _fired.clear()
                _last_clean_date = today

            bots = list(nonebot.get_bots().values())
            if not bots:
                await asyncio.sleep(60)
                continue
            if len(bots) > 1 and not _multi_bot_warned:
                logger.warning(
                    f"检测到 {len(bots)} 个 bot 连接，定时任务仅使用第一个（self_id={bots[0].self_id}）。"
                    "多 bot 场景需为每个实例独立部署，否则只有首个 bot 会收到定时消息。"
                )
                _multi_bot_warned = True
            bot = bots[0]
            if not isinstance(bot, Bot):
                await asyncio.sleep(60)
                continue

            if FEATURES.scheduler:
                await _tick_scheduled_messages(bot, now, today)
            if FEATURES.daily_topic:
                await _tick_daily_topic(bot, now, today)
            if FEATURES.hotlists:
                await _tick_hotlist(bot, now, today)
            ai_news.schedule_tick(bot)
            await _tick_trim(today)
            await _tick_backup(today)
            await _tick_patrol(bot, now)
        except Exception as e:
            logger.warning(f"定时 loop 异常: {e}")
        await asyncio.sleep(60)


def install() -> None:
    """挂到 driver.on_bot_connect，bot 连上才启动 loop"""
    driver = nonebot.get_driver()
    started = {"v": False}

    @driver.on_bot_connect
    async def _start(bot):
        if started["v"]:
            return
        started["v"] = True
        asyncio.create_task(_loop())
        logger.info("定时 loop 已启动")
