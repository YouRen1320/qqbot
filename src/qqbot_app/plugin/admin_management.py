"""Deterministic admin-only mute, recall, and confirmed-kick commands."""

from __future__ import annotations

import asyncio
import re
import secrets
import time
from dataclasses import dataclass

from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message, MessageSegment
from nonebot.log import logger

from ..config import get_settings
from ..profile_loader import PROFILE
from . import db, management_permissions, outbound, title_request
from .safety import is_group_enabled

_SETTINGS = get_settings()
_ADMIN_QQ = _SETTINGS.admin_qq or 0
_ACTIONS = _SETTINGS.group_tool_actions
_CONFIRM_TTL_SEC = 60.0
_MIN_MUTE_SEC = 10
_MAX_MUTE_SEC = 3600


@dataclass(frozen=True)
class PendingKick:
    target_qq: int
    code: str
    expires_at: float


_PENDING_KICKS: dict[tuple[int, int], PendingKick] = {}


def _message(event: GroupMessageEvent) -> Message:
    return getattr(event, "original_message", None) or event.message


def _at_targets(event: GroupMessageEvent, self_qq: int) -> list[int]:
    targets: list[int] = []
    for segment in _message(event):
        if segment.type != "at":
            continue
        raw = str(segment.data.get("qq", ""))
        if raw.isdigit():
            qq = int(raw)
            if qq != self_qq and qq not in targets:
                targets.append(qq)
    return targets


def _reply_message_id(event: GroupMessageEvent) -> int | None:
    reply = getattr(event, "reply", None)
    raw = getattr(reply, "message_id", None) if reply is not None else None
    if raw is None:
        for segment in _message(event):
            if segment.type == "reply":
                raw = segment.data.get("id")
                break
    try:
        value = int(raw)
        return value if value > 0 else None
    except (TypeError, ValueError):
        return None


def _is_called(event: GroupMessageEvent, text: str) -> bool:
    if event.is_tome():
        return True
    folded = text.casefold()
    return any(name.casefold() in folded for name in PROFILE.call_names)


def _parse_mute_duration(text: str) -> tuple[int | None, str | None]:
    match = re.search(r"(?<!\d)(\d{1,4})\s*(秒|分钟|分|小时|时)(?!\w)", text)
    if not match:
        return 60, None
    amount = int(match.group(1))
    unit = match.group(2)
    if unit == "秒":
        duration = amount
    elif unit in {"分钟", "分"}:
        duration = amount * 60
    else:
        duration = amount * 3600
    if not _MIN_MUTE_SEC <= duration <= _MAX_MUTE_SEC:
        return None, "禁言时长只能是 10 秒到 60 分钟。"
    return duration, None


async def _send(bot: Bot, event: GroupMessageEvent, text: str) -> None:
    await outbound.send_event(
        bot,
        event,
        MessageSegment.reply(event.message_id) + text,
        source="admin_management.reply",
    )


async def _target_is_protected(
    bot: Bot, group_id: int, target_qq: int, *, caller_qq: int = 0
) -> tuple[bool, str]:
    if target_qq == int(bot.self_id):
        return True, "你让我对自己动手？这活不接。"
    if target_qq == _ADMIN_QQ and target_qq != caller_qq:
        return True, "配置管理员是保护对象，动不了。"
    # 配置管理员对自己动手（自踢/自降级）放行尝试：
    # 机器人是群主时 QQ 允许踢掉/降级管理员；不允许时由结果核验如实上报。
    if target_qq == caller_qq and target_qq == _ADMIN_QQ:
        return False, ""
    try:
        info = await bot.get_group_member_info(
            group_id=group_id,
            user_id=target_qq,
            no_cache=True,
        )
    except Exception:
        return True, "目标身份没核验出来，先不动，免得一脚踢到铁板。"
    if str((info or {}).get("role", "member")) in {"owner", "admin"}:
        return True, "对方是群主或管理员，权限上动不了。"
    return False, ""


def _audit(
    group_id: int,
    actor_qq: int,
    tool: str,
    args: dict,
    success: bool,
    message: str = "",
) -> None:
    asyncio.create_task(db.admin_log(group_id, actor_qq, tool, args, success, message[:200]))


async def _handle_confirm_kick(bot: Bot, event: GroupMessageEvent, text: str) -> bool:
    match = re.search(r"确认踢出\s*([0-9]{4})", text)
    if not match:
        return False
    key = (event.group_id, event.user_id)
    pending = _PENDING_KICKS.pop(key, None)
    if pending is None or time.time() > pending.expires_at:
        await _send(bot, event, "确认码过期或不存在，重新发一次“踢出 @某人”。")
        return True
    if not secrets.compare_digest(pending.code, match.group(1)):
        await _send(bot, event, "确认码不对，别拿键盘搓密码了。")
        return True
    if not await management_permissions.ensure_allowed(bot, event.group_id):
        await _send(bot, event, "权限预检没过，踢不了。先确认小火猴还是群管理员。")
        return True
    protected, reason = await _target_is_protected(
        bot, event.group_id, pending.target_qq, caller_qq=event.user_id
    )
    if protected:
        await _send(bot, event, reason)
        return True
    try:
        await bot.set_group_kick(
            group_id=event.group_id,
            user_id=pending.target_qq,
            reject_add_request=False,
        )
        # OneBot 的 set_group_kick 可能静默无效（如目标是管理员），
        # ok 只代表调用没抛异常。踢完核对成员列表，没真离开就按失败上报
        # （chat-audit P1-10：ok=1 但人还在群里）。
        still_member = False
        try:
            members = await bot.get_group_member_list(group_id=event.group_id)
            still_member = any(int((m or {}).get("user_id") or 0) == pending.target_qq for m in members or [])
        except Exception as verify_exc:
            logger.warning(
                f"kick_user 结果核验失败 group={event.group_id} target={pending.target_qq}: {verify_exc}"
            )
        if still_member:
            _audit(
                event.group_id,
                event.user_id,
                "kick_user",
                {"target": pending.target_qq, "confirmed": True, "verified": False},
                False,
                "接口返回成功但成员仍在群内（QQ 侧静默拒绝）",
            )
            await _send(bot, event, "QQ 收了请求但人没走，多半是对方有管理身份，踢不动。")
            return True
        _audit(
            event.group_id,
            event.user_id,
            "kick_user",
            {"target": pending.target_qq, "confirmed": True, "verified": True},
            True,
        )
        logger.info(
            f"admin command kick_user group={event.group_id} actor={event.user_id} "
            f"target={pending.target_qq} verified_left"
        )
        await _send(bot, event, f"QQ {pending.target_qq} 已踢出。")
    except Exception as exc:
        _audit(
            event.group_id,
            event.user_id,
            "kick_user",
            {"target": pending.target_qq, "confirmed": True},
            False,
            str(exc),
        )
        await _send(bot, event, "踢人失败，QQ 权限或目标状态不允许。")
    return True


async def try_handle(bot: Bot, event: GroupMessageEvent, text: str) -> bool:
    """Consume an explicit configured-admin management command, otherwise return False."""
    if not is_group_enabled(event.group_id):
        return False
    if not _SETTINGS.features.group_tools:
        return False

    stripped = text.strip()
    called = _is_called(event, stripped)
    wants_admin = any(word in stripped for word in ("管理员", "管理权限", "admin"))
    # Consume unauthorized promotion requests locally so the LLM cannot turn a
    # permission denial into a vague transport-failure fallback.
    if wants_admin and called and event.user_id != _ADMIN_QQ:
        await _send(bot, event, "设置管理员只允许配置管理员调用，你没有这个权限。")
        return True
    if event.user_id != _ADMIN_QQ:
        return False

    if "kick" in _ACTIONS and await _handle_confirm_kick(bot, event, stripped):
        return True
    if not called:
        return False
    wants_mute = any(word in stripped for word in ("禁言", "闭麦"))
    wants_kick = any(word in stripped for word in ("踢出", "踢人", "踢了"))
    wants_recall = any(word in stripped for word in ("撤回", "删除这条", "删掉这条"))
    wants_title = any(word in stripped for word in ("头衔", "称号"))
    wants_admin = any(word in stripped for word in ("管理员", "管理权限", "admin"))
    if not (wants_mute or wants_kick or wants_recall or wants_title or wants_admin):
        return False

    if not await management_permissions.ensure_allowed(bot, event.group_id):
        await _send(bot, event, "权限预检没过，管理动作已锁死。先确认小火猴是群管理员。")
        return True

    if wants_recall:
        if "recall" not in _ACTIONS:
            await _send(bot, event, "撤回功能当前没开。")
            return True
        message_id = _reply_message_id(event)
        if message_id is None:
            await _send(bot, event, "先回复那条消息，再 @我说“撤回”。别让我隔空猜。")
            return True
        try:
            message_info = await bot.get_msg(message_id=message_id)
            if int((message_info or {}).get("group_id", 0) or 0) != event.group_id:
                await _send(bot, event, "被回复的消息不属于这个群，拒绝跨群操作。")
                return True
            await bot.delete_msg(message_id=message_id)
            _audit(
                event.group_id,
                event.user_id,
                "recall_member_message",
                {"message_id": message_id},
                True,
            )
            await _send(bot, event, "撤了。")
        except Exception as exc:
            _audit(
                event.group_id,
                event.user_id,
                "recall_member_message",
                {"message_id": message_id},
                False,
                str(exc),
            )
            await _send(bot, event, "撤不动，可能超时或 QQ 不允许。")
        return True

    # 管理员身份调整：配置管理员说"给我管理员"→ 设自己；
    # 说"取消/撤销我的管理员(头衔)"→ 即使带"头衔"字样也走降级，不能被头衔分支截胡。
    cancel_keywords = ("取消", "撤销", "去掉", "解除", "下掉", "下了", "别当", "不当")
    admin_cancel_intent = wants_admin and any(kw in stripped for kw in cancel_keywords)
    if wants_admin and (not wants_title or admin_cancel_intent):
        if "admin" not in _ACTIONS:
            await _send(bot, event, "管理员设置功能当前没开。")
            return True
        # 判断是设管理员还是取消管理员
        enable = not admin_cancel_intent
        # 先从 @ 里找目标
        targets = _at_targets(event, int(bot.self_id))
        if len(targets) == 1:
            target = targets[0]
        elif len(targets) > 1:
            await _send(bot, event, "一次只准 @ 一个人。")
            return True
        else:
            # 没 @ 人 → 从文字里提取 QQ 号（如给100000007管理员）
            text_targets = set()
            for match in re.finditer(r"(?<!\d)[1-9]\d{4,11}(?!\d)", stripped):
                text_targets.add(int(match.group(0)))
            # 排除机器人自己和 ADMIN_QQ 自己（防误判）
            text_targets.discard(int(bot.self_id))
            if len(text_targets) == 1:
                target = text_targets.pop()
            elif len(text_targets) > 1:
                await _send(bot, event, "文字里找到多个 QQ 号，不确定目标。")
                return True
            else:
                # 完全没目标 → 默认是设自己
                target = event.user_id
        try:
            await bot.set_group_admin(group_id=event.group_id, user_id=target, enable=enable)
            _audit(
                event.group_id,
                event.user_id,
                "set_group_admin",
                {"target": target, "enable": enable},
                True,
            )
            action = "已设为管理员" if enable else "已取消管理员"
            await _send(bot, event, f"QQ {target} {action}。")
        except Exception as exc:
            _audit(
                event.group_id,
                event.user_id,
                "set_group_admin",
                {"target": target, "enable": enable},
                False,
                str(exc),
            )
            await _send(bot, event, "设置管理员失败，QQ 接口不允许。")
        return True

    # 把我说"踢我/禁言我" -> 目标就是自己
    if re.search(r"把我|禁言我|踢我|闭麦我|解禁我", stripped) and not wants_admin:
        target = event.user_id
    else:
        targets = _at_targets(event, int(bot.self_id))
        if len(targets) != 1:
            # 没有明确目标 -> 放给 LLM agent 处理（它更懂自然语言）
            return False
        target = targets[0]

    if wants_title:
        if "title" not in _ACTIONS:
            await _send(bot, event, "头衔功能当前没开。")
            return True
        if target == int(bot.self_id):
            await _send(bot, event, "群主自己挂不了专属头衔，QQ 这套祖传规矩就这样。")
            return True
        _, title = title_request.parse_admin_title_request(stripped)
        error = title_request.validate_title(title)
        if error:
            await _send(bot, event, error)
            return True
        try:
            await bot.set_group_special_title(
                group_id=event.group_id,
                user_id=target,
                special_title=title,
                duration=-1,
            )
            _audit(
                event.group_id,
                event.user_id,
                "set_special_title",
                {"target": target, "title": title, "source": "configured_admin"},
                True,
            )
            await _send(bot, event, f"QQ {target} 的头衔已改成：{title}")
        except Exception as exc:
            _audit(
                event.group_id,
                event.user_id,
                "set_special_title",
                {"target": target, "title": title, "source": "configured_admin"},
                False,
                str(exc),
            )
            await _send(bot, event, "头衔没设上，QQ 接口又开始摆烂了。")
        return True

    protected, reason = await _target_is_protected(bot, event.group_id, target, caller_qq=event.user_id)
    if protected:
        await _send(bot, event, reason)
        return True

    if wants_mute:
        if "mute" not in _ACTIONS:
            await _send(bot, event, "禁言功能当前没开。")
            return True
        # 解除禁言：检测"解除/解禁/取消禁言/开麦"关键词
        if any(kw in stripped for kw in ("解除", "解禁", "取消禁言", "开麦")):
            duration = 0
        else:
            duration, duration_error = _parse_mute_duration(stripped)
            if duration_error:
                await _send(bot, event, duration_error)
                return True
        assert duration is not None
        try:
            await bot.set_group_ban(group_id=event.group_id, user_id=target, duration=duration)
            _audit(
                event.group_id,
                event.user_id,
                "mute_user",
                {"target": target, "duration": duration},
                True,
            )
            await _send(bot, event, f"QQ {target} 已闭麦 {duration} 秒。")
        except Exception as exc:
            _audit(
                event.group_id,
                event.user_id,
                "mute_user",
                {"target": target, "duration": duration},
                False,
                str(exc),
            )
            await _send(bot, event, "禁言失败，QQ 权限或目标状态不允许。")
        return True

    if "kick" not in _ACTIONS:
        await _send(bot, event, "踢人功能当前没开。")
        return True
    code = f"{secrets.randbelow(9000) + 1000:04d}"
    _PENDING_KICKS[(event.group_id, event.user_id)] = PendingKick(
        target_qq=target,
        code=code,
        expires_at=time.time() + _CONFIRM_TTL_SEC,
    )
    await _send(
        bot,
        event,
        f"准备踢出 QQ {target}。60 秒内发送“确认踢出 {code}”才会执行。",
    )
    return True
