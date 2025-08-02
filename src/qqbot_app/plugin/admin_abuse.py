"""
管理员乱踢保护（双阈值 + 内存快路径）。

- 快档: 同一管理员 60 秒内踢 ≥3 人 → 立即处置（2026-08-16 爆破复盘：
  旧阈值 10 分钟 11 人在脚本式连踢下前 10 人注定被踢）。
- 慢档: 10 分钟内踢 >10 人 → 同样处置。
- 处置 = 撤销管理员；仅当 GROUP_TOOL_ACTIONS 启用 kick 时，才把作案人踢出群。
  随后登记受害者回群窗口，并通知群与配置管理员。
- 计数/去重走内存（单事件 O(1)，洪峰不排队）；观察记录异步落库；
  操作者角色只在动手前查一次；同一操作者 10 分钟内不重复处置。
"""

import asyncio
import time
from collections import OrderedDict, defaultdict, deque

from nonebot.adapters.onebot.v11 import Bot, GroupDecreaseNoticeEvent
from nonebot.log import logger

from ..config import get_settings
from . import db, outbound, rejoin
from .delivery import build_safe_message

KICK_FAST_WINDOW_SEC = 60
KICK_FAST_LIMIT = 3
KICK_WINDOW_SEC = 600
KICK_LIMIT = 10
MAX_EVENT_AGE_SEC = 120
REACT_COOLDOWN_SEC = 600
OBSERVED_TOOL = "admin_kick_observed"
DEMOTION_TOOL = "admin_kick_auto_demotion"
_KICK_ACTION_ENABLED = "kick" in get_settings().group_tool_actions

_locks: dict[tuple[int, int], asyncio.Lock] = defaultdict(asyncio.Lock)

# 可注入时钟（测试里推进虚拟时间验证慢档阈值）
_clock = time.time
# (gid, operator) -> deque[(ts, target)]，按需裁剪到慢档窗口
_kick_times: dict[tuple[int, int], deque] = defaultdict(deque)
# 事件键 LRU 去重（进程内防重放；跨重启由 2 分钟时效兜底）
_seen_event_keys: OrderedDict[str, None] = OrderedDict()
_SEEN_CAP = 1024
# (gid, operator) -> 上次处置时间
_reacted_at: dict[tuple[int, int], float] = {}


def _event_key(event: GroupDecreaseNoticeEvent) -> str:
    return (
        f"{int(event.group_id)}:{int(event.operator_id)}:"
        f"{int(event.user_id)}:{int(getattr(event, 'time', 0) or 0)}:kick"
    )


def _remember_event_key(key: str) -> None:
    _seen_event_keys[key] = None
    if len(_seen_event_keys) > _SEEN_CAP:
        _seen_event_keys.popitem(last=False)


async def handle_kick(bot: Bot, event: GroupDecreaseNoticeEvent) -> bool:
    """处理一次踢人事件；返回 True 表示本次触发并成功撤销管理员。"""
    if str(getattr(event, "sub_type", "")) != "kick":
        return False

    group_id = int(event.group_id)
    operator_id = int(event.operator_id or 0)
    target_id = int(event.user_id)
    self_qq = int(bot.self_id)
    if operator_id <= 0 or operator_id == self_qq:
        return False

    event_ts = float(getattr(event, "time", 0) or _clock())
    if _clock() - event_ts > MAX_EVENT_AGE_SEC:
        logger.info(f"admin_abuse: 忽略历史踢人事件 gid={group_id} operator={operator_id} target={target_id}")
        return False

    event_key = _event_key(event)
    if event_key in _seen_event_keys:
        _seen_event_keys.move_to_end(event_key)
        return False
    _remember_event_key(event_key)

    lock = _locks[(group_id, operator_id)]
    async with lock:
        now = _clock()
        dq = _kick_times[(group_id, operator_id)]
        dq.append((event_ts, target_id))
        while dq and dq[0][0] < now - KICK_WINDOW_SEC:
            dq.popleft()
        # 观察记录异步落库，不占快路径
        asyncio.create_task(
            db.admin_log(
                group_id,
                self_qq,
                OBSERVED_TOOL,
                {
                    "operator": operator_id,
                    "target": target_id,
                    "event_time": event_ts,
                    "event_key": event_key,
                },
                True,
                "",
            )
        )
        recent_fast = sum(1 for ts, _ in dq if ts >= now - KICK_FAST_WINDOW_SEC)
        triggered = len(dq) > KICK_LIMIT or recent_fast >= KICK_FAST_LIMIT
        if not triggered:
            logger.info(
                f"admin_abuse: gid={group_id} operator={operator_id} "
                f"60s_kicks={recent_fast} 10min_kicks={len(dq)}"
            )
            return False
        if now - _reacted_at.get((group_id, operator_id), 0.0) < REACT_COOLDOWN_SEC:
            return False
        _reacted_at[(group_id, operator_id)] = now
        victims = [t for ts, t in dq]

    # 角色只在动手前查一次：只有 admin 身份可被撤权（群主动不了，另行告警）
    try:
        info = await bot.get_group_member_info(
            group_id=group_id,
            user_id=operator_id,
            no_cache=False,
        )
    except Exception as exc:
        logger.warning(f"admin_abuse: 查操作者角色失败 gid={group_id} operator={operator_id}: {exc}")
        return False
    role = str((info or {}).get("role", "member"))
    if role == "owner":
        logger.warning(f"admin_abuse: 作案人是群主，无法撤权 gid={group_id} operator={operator_id}")
        return False
    if role != "admin":
        return False

    nickname = str((info or {}).get("card") or (info or {}).get("nickname") or operator_id)[:40]
    success = False
    error = ""
    notice_sent = False
    kicked_operator = False
    try:
        await bot.set_group_admin(group_id=group_id, user_id=operator_id, enable=False)
        success = True
        # 踢人能力关闭时只撤权；保护逻辑不能绕过统一动作开关。
        if _KICK_ACTION_ENABLED:
            try:
                await bot.set_group_kick(
                    group_id=group_id,
                    user_id=operator_id,
                    reject_add_request=True,
                )
                kicked_operator = True
            except Exception as exc:
                logger.warning(f"admin_abuse: 踢出作案人失败（撤权已生效）: {exc}")
        reason = (
            f"管理员 {nickname}（QQ {operator_id}）短时间连续踢出 {len(victims)} 名成员，"
            f"已自动撤销管理员权限"
            + (
                "并将其踢出本群"
                if kicked_operator
                else "；踢人动作已关闭" if not _KICK_ACTION_ENABLED else ""
            )
            + "。被误踢的成员重新申请加群会自动通过。"
        )
        try:
            await outbound.send_group(
                bot, group_id, build_safe_message(reason), source="moderation.admin_abuse"
            )
            notice_sent = True
        except Exception as exc:
            logger.warning(f"admin_abuse: 撤权说明发送失败: {exc}")
        logger.warning(
            f"admin_abuse: 已处置 gid={group_id} operator={operator_id} "
            f"kicks={len(victims)} kicked_operator={kicked_operator}"
        )
    except Exception as exc:
        error = str(exc)[:200]
        logger.warning(f"admin_abuse: 撤权失败 gid={group_id} operator={operator_id}: {exc}")

    await db.admin_log(
        group_id,
        self_qq,
        DEMOTION_TOOL,
        {
            "operator": operator_id,
            "kick_count": len(victims),
            "window_sec": KICK_WINDOW_SEC,
            "fast_trigger": len(victims) <= KICK_LIMIT,
            "kick_enabled": _KICK_ACTION_ENABLED,
            "kicked_operator": kicked_operator,
            "notice_sent": notice_sent,
        },
        success,
        error,
    )

    if success and victims:
        # 受害者回群窗口：48 小时内重新申请自动通过
        await rejoin.register_victims(group_id, victims)
        _notify_admin(bot, group_id, operator_id, nickname, victims, kicked_operator)
    return success


def _notify_admin(
    bot: Bot, group_id: int, operator_id: int, nickname: str, victims: list[int], kicked: bool
) -> None:
    """把事件与受害者名单私信给配置管理员（异步，失败静默）。"""
    from ..config import get_settings

    admin_qq = get_settings().admin_qq
    if not admin_qq:
        return

    shown = ", ".join(str(v) for v in victims[:60]) + ("…" if len(victims) > 60 else "")
    text = (
        f"群 {group_id} 发生爆破：管理员 {nickname}（{operator_id}）连续踢出 {len(victims)} 人，"
        f"已撤权{'并踢出' if kicked else '（未踢出）'}。\n"
        f"被踢名单（{len(victims)} 人，48h 内重新申请自动通过；你好友里的可直接邀请）：\n{shown}"
    )

    async def _send() -> None:
        try:
            await outbound.send_private(
                bot, admin_qq, build_safe_message(text), source="moderation.admin_abuse_alert"
            )
        except Exception as exc:
            logger.info(f"admin_abuse: 管理员私信通知失败（可能非好友）: {exc}")

    asyncio.create_task(_send())


def _reset_for_test() -> None:
    _locks.clear()
    _kick_times.clear()
    _seen_event_keys.clear()
    _reacted_at.clear()
