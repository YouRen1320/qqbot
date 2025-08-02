"""
群成员变动 + 邀请/好友请求处理 —— 防被恶意拉群
- group_increase: 新人入群 → 5 秒窗口合并欢迎，避免批量入群时刷屏
- group_decrease: 有人退群 → 仅日志；bot 自己被踢 → 告警
- FriendRequest: 默认拒绝（除非来自 ADMIN_QQ）
- GroupRequest: 邀请进群默认拒绝（除非邀请人=ADMIN_QQ 或群在白名单）
"""

import asyncio
import os
import random

from nonebot import on_notice, on_request
from nonebot.adapters.onebot.v11 import (
    Bot,
    FriendRequestEvent,
    GroupDecreaseNoticeEvent,
    GroupIncreaseNoticeEvent,
    GroupRequestEvent,
)
from nonebot.log import logger

from ..profile_loader import PROFILE
from . import admin_abuse, db, outbound
from .delivery import build_safe_message
from .safety import can_reply, is_group_enabled

ADMIN_QQ = os.getenv("ADMIN_QQ", "").strip()

WELCOME_PROB = 1.0  # 每次入群都欢迎; 之前 0.4 太低体感差
WELCOME_BATCH_SEC = 5.0
_welcome_pending: dict[int, set[int]] = {}
_welcome_tasks: dict[int, asyncio.Task] = {}

increase_matcher = on_notice(priority=15, block=False)
decrease_matcher = on_notice(priority=15, block=False)
friend_req_matcher = on_request(priority=5, block=True)
group_req_matcher = on_request(priority=5, block=True)


def _emit_community_member_event(event_type: str, group_id: int, user_id: int, *, source_id: str) -> None:
    """Emit optional community lifecycle facts without coupling notices to the runtime."""
    try:
        from ..community import get_domain_event_service, is_ready
        from ..community.config import is_enabled

        if not is_enabled() or not is_ready():
            return
        db.fire_and_forget(
            get_domain_event_service().emit(
                event_type,
                int(group_id),
                int(user_id),
                object_type="community_user",
                object_id=str(user_id),
                source_id=source_id,
                payload={},
            ),
            name=f"community-{event_type}",
        )
    except Exception as exc:
        logger.debug(f"community member event skipped type={event_type}: {type(exc).__name__}")


@increase_matcher.handle()
async def _on_increase(bot: Bot, event: GroupIncreaseNoticeEvent):
    gid = event.group_id
    if not is_group_enabled(gid):
        return
    if event.user_id == event.self_id:
        logger.info(f"bot 自己加入群 {gid}")
        return
    _emit_community_member_event(
        "member.joined",
        gid,
        int(event.user_id),
        source_id=f"notice:{event.user_id}:{getattr(event, 'time', 0)}",
    )
    if random.random() > WELCOME_PROB:
        return
    pending = _welcome_pending.setdefault(gid, set())
    pending.add(int(event.user_id))
    task = _welcome_tasks.get(gid)
    if task is None or task.done():
        _welcome_tasks[gid] = asyncio.create_task(_flush_welcome(bot, gid))


async def _flush_welcome(bot: Bot, gid: int) -> None:
    """合并短时间内的入群事件，只发送一条欢迎消息。"""
    await asyncio.sleep(WELCOME_BATCH_SEC)
    users = _welcome_pending.pop(gid, set())
    _welcome_tasks.pop(gid, None)
    if not users or not is_group_enabled(gid):
        return
    ok, reason = can_reply(gid)
    if not ok:
        logger.info(f"入群欢迎被风控跳过 group={gid}: {reason}")
        return
    text = (
        random.choice(PROFILE.welcome_messages)
        if len(users) == 1
        else f"欢迎刚加入的 {len(users)} 位新成员，进群先看群公告，大家随意聊。"
    )
    try:
        await outbound.send_group(bot, gid, build_safe_message(text), source="group.welcome")
        logger.info(f"入群欢迎 group={gid} users={sorted(users)}")
    except Exception as e:
        logger.warning(f"入群欢迎发送失败: {e}")


@decrease_matcher.handle()
async def _on_decrease(bot: Bot, event: GroupDecreaseNoticeEvent):
    gid = event.group_id
    if event.user_id == event.self_id:
        logger.warning(f"⚠️ bot 自己离开了群 {gid}（被踢或主动退）")
        return
    if not is_group_enabled(gid):
        return
    _emit_community_member_event(
        "member.left",
        gid,
        int(event.user_id),
        source_id=f"notice:{event.user_id}:{getattr(event, 'time', 0)}:{event.sub_type}",
    )
    if event.sub_type == "kick":
        await admin_abuse.handle_kick(bot, event)
    logger.info(f"群 {gid} 有人退群 user={event.user_id} (不吐槽，仅记录)")


@friend_req_matcher.handle()
async def _on_friend_req(bot: Bot, event: FriendRequestEvent):
    """陌生好友请求一律拒绝；ADMIN_QQ 通过"""
    uid = str(event.user_id)
    if ADMIN_QQ and uid == ADMIN_QQ:
        try:
            await event.approve(bot)
            logger.info(f"好友请求自动同意 admin={uid}")
        except Exception as e:
            logger.warning(f"同意好友请求失败: {e}")
        return
    try:
        await event.reject(bot)
        logger.info(f"好友请求自动拒绝 user={uid}")
    except Exception as e:
        logger.warning(f"拒绝好友请求失败: {e}")


@group_req_matcher.handle()
async def _on_group_req(bot: Bot, event: GroupRequestEvent):
    """
    群请求两类：
    - sub_type=invite: 别人邀请 bot 进群 → 默认拒绝，邀请人=ADMIN_QQ 才同意
    - sub_type=add: 爆破受害者回群窗口内自动通过；其余留给群主审
    """
    if event.sub_type == "invite":
        inviter = str(event.user_id)
        if ADMIN_QQ and inviter == ADMIN_QQ:
            try:
                await event.approve(bot)
                logger.info(f"群邀请自动同意 admin 邀请 gid={event.group_id}")
            except Exception as e:
                logger.warning(f"同意群邀请失败: {e}")
            return
        try:
            await event.reject(bot, reason="bot 谢绝陌生邀请")
            logger.info(f"群邀请拒绝 inviter={inviter} gid={event.group_id}")
        except Exception as e:
            logger.warning(f"拒绝群邀请失败: {e}")
        return
    if event.sub_type == "add":
        from . import rejoin

        if await rejoin.handle_group_add_request(bot, event):
            return
        logger.info(f"群加入申请未处理 gid={event.group_id} user={event.user_id}")
