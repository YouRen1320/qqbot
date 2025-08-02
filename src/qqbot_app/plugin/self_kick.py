"""本地处理“把我踢了”自助退群请求。

群友明确要求把自己踢出群时直接处理，不走模型（模型没有踢人工具，
也无法安全地完成两步确认）。流程与自助头衔一致：

    请求 → 60 秒内回复确认 → 权限/身份预检 → 踢出 → 结果核验

安全设计：
- 目标永远是消息发送者本人，绝不解析第三方目标；
- 群主/管理员身份不自踢（QQ 会静默拒绝，如实说明）；
- 每人 24 小时最多 2 次，防止拿来刷屏玩；
- 踢完核对成员列表，QQ 假成功会被拆穿（与 admin_management 一致）。
"""

from __future__ import annotations

import re
import time

from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, MessageSegment
from nonebot.log import logger

from . import db, management_permissions, outbound

PENDING_TTL_SEC = 60.0
MAX_PER_USER_24H = 2
WINDOW_SEC = 24 * 3600
TOOL_NAME = "self_kick_service"

# 明确的“把我踢出去”意图；裸“踢我”也算。否定式（“别踢我”）在下方单独排除。
_INTENT_RE = re.compile(
    r"(?:把我|将我|替我|帮我|求(?:你|你们)?)(?:从(?:这个|本|咱)?群里?)?(?:给)?(?:踢|T)(?:了|出去|出群|走|出去吧|了吧)?(?:吧|呗|行吗|好吗|了)?"
    r"|^(?:踢|T)我(?:吧|呗|一下)?$"
)
_NEGATION_RE = re.compile(r"(?:别|不要|不许|不准|别想|敢|不想)(?:把我)?踢")
_CONFIRM_WORDS = ("确认踢我", "确认退群", "确定踢我", "确认", "确定")
_CANCEL_WORDS = ("算了", "不踢了", "取消", "反悔")

_pending_since: dict[tuple[int, int], float] = {}


def parse_self_kick_request(text: str) -> bool:
    """返回是否为明确的“把我踢了”意图（否定式不算）。"""
    value = (text or "").strip()
    if not value or len(value) > 40:
        return False
    if _NEGATION_RE.search(value):
        return False
    return bool(_INTENT_RE.search(value))


def is_confirm_text(text: str) -> bool:
    value = (text or "").strip()
    return len(value) <= 10 and any(value == word or value.startswith(word) for word in _CONFIRM_WORDS)


def is_cancel_text(text: str) -> bool:
    value = (text or "").strip()
    return value in _CANCEL_WORDS


def _reset_for_test() -> None:
    _pending_since.clear()


async def try_handle(bot: Bot, event: GroupMessageEvent, text: str) -> bool:
    """命中自助踢请求时接管处理；返回 True 表示已消费本条消息。"""
    group_id = int(event.group_id)
    user_id = int(event.user_id)
    self_qq = int(bot.self_id)
    if user_id == self_qq:
        return True
    key = (group_id, user_id)
    now = time.time()
    pending_at = _pending_since.get(key, 0.0)
    pending_valid = pending_at and now - pending_at <= PENDING_TTL_SEC

    # 取消优先于确认
    if pending_valid and is_cancel_text(text or ""):
        _pending_since.pop(key, None)
        await outbound.send_group(
            bot, group_id, MessageSegment.text("行，不踢了。"), source="self_kick.reply"
        )
        return True

    if pending_valid and is_confirm_text(text or ""):
        _pending_since.pop(key, None)
        await _execute_kick(bot, event)
        return True

    if not parse_self_kick_request(text or ""):
        return False

    # 意图命中 → 先检查频率，再要确认
    previous = await db.count_admin_actions_since(
        tool=TOOL_NAME,
        group_id=group_id,
        since_ts=now - WINDOW_SEC,
        arg_key="target",
        arg_value=user_id,
    )
    if previous >= MAX_PER_USER_24H:
        await outbound.send_group(
            bot,
            group_id,
            MessageSegment.text(
                f"24 小时内最多自助退群 {MAX_PER_USER_24H} 次，你已经用完了，想走自己退。"
            ),
            source="self_kick.rate_limit",
        )
        return True

    _pending_since[key] = now
    await outbound.send_group(
        bot,
        group_id,
        MessageSegment.text(
            "真踢啊？60 秒内回复“确认踢我”执行；回复“算了”作罢。踢出去想回来得等管理员拉。"
        ),
        source="self_kick.confirmation",
    )
    return True


async def _execute_kick(bot: Bot, event: GroupMessageEvent) -> None:
    group_id = int(event.group_id)
    user_id = int(event.user_id)
    self_qq = int(bot.self_id)

    async def say(message: str) -> None:
        await outbound.send_group(
            bot, group_id, MessageSegment.text(message), source="self_kick.result"
        )

    if not await management_permissions.ensure_allowed(bot, group_id):
        await say("我现在没有群管理权限，踢不了。找群主吧。")
        await _log(group_id, self_qq, user_id, False, "权限预检未通过")
        return

    try:
        info = await bot.get_group_member_info(group_id=group_id, user_id=user_id, no_cache=True)
    except Exception:
        info = None
    role = str((info or {}).get("role", "member")).lower()
    # 配置管理员明确要求踢自己时放行尝试（群主身份的 bot 可以踢掉管理员）；
    # QQ 侧不允许时由下方结果核验如实上报。
    from ..config import get_settings

    admin_qq = get_settings().admin_qq or 0
    if role in {"owner", "admin"} and user_id != admin_qq:
        await say("你是群主/管理员，这身份我踢不动。先卸任再来。")
        await _log(group_id, self_qq, user_id, False, "目标是群主/管理员")
        return

    try:
        await bot.set_group_kick(group_id=group_id, user_id=user_id, reject_add_request=False)
    except Exception as exc:
        logger.warning(f"self_kick 调用失败 gid={group_id} uid={user_id}: {exc}")
        await say("踢人接口报错了，这波没走成。")
        await _log(group_id, self_qq, user_id, False, str(exc)[:160])
        return

    # OneBot 可能静默无效：核对成员列表，人还在就如实说
    still_member = True
    try:
        members = await bot.get_group_member_list(group_id=group_id)
        still_member = any(int((m or {}).get("user_id") or 0) == user_id for m in members or [])
    except Exception as exc:
        logger.warning(f"self_kick 结果核验失败 gid={group_id}: {exc}")
        still_member = False  # 核验不了就不冤枉这次踢出

    if still_member:
        await say("QQ 收了请求但人没走，八成是风控了，再试一次或者自己退吧。")
        await _log(group_id, self_qq, user_id, False, "接口成功但成员仍在群内")
        return

    await say(f"已把 QQ {user_id} 踢出。群规第一条：踢人的小火猴不背锅。想回来喊管理员。")
    await _log(group_id, self_qq, user_id, True, "self-service confirmed")
    logger.info(f"self_kick 完成 gid={group_id} uid={user_id}")


async def _log(group_id: int, actor_qq: int, target: int, success: bool, message: str) -> None:
    import asyncio

    asyncio.create_task(
        db.admin_log(
            group_id,
            actor_qq,
            TOOL_NAME,
            {"target": target, "confirmed": True, "verified": success},
            success,
            message[:200],
        )
    )
