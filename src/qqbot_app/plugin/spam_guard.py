"""
重复消息刷屏保护。

- 同一成员在同一群 30 秒内发送 5 条相同消息时触发。
- 24 小时内依次禁言 1 分钟、10 分钟、30 分钟、1 天，之后维持 1 天。
- 管理员不豁免；仅跳过机器人自己，因为 QQ 不允许账号禁言自己。
- 只记录消息指纹，不把文本或图片内容写入审计日志。
"""

import asyncio
import hashlib
import json
import re
import time
from collections import defaultdict, deque
from typing import Iterable

from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent
from nonebot.log import logger

from . import db, outbound

REPEAT_WINDOW_SEC = 30
REPEAT_THRESHOLD = 5
OFFENSE_WINDOW_SEC = 24 * 3600
MUTE_DURATIONS = (60, 600, 1800, 86400)
AUDIT_TOOL = "repeat_spam_mute"

# (group_id, user_id, message_fingerprint) -> original event timestamps
_recent: dict[tuple[int, int, str], deque[float]] = defaultdict(lambda: deque(maxlen=REPEAT_THRESHOLD))
_punish_locks: dict[tuple[int, int], asyncio.Lock] = defaultdict(asyncio.Lock)
_register_count = 0

_WHITESPACE_RE = re.compile(r"\s+")
_VOLATILE_SEGMENT_KEYS = frozenset(
    {
        "url",
        "path",
        "file_size",
        "file_unique",
        "cache",
        "proxy",
        "timeout",
    }
)


def _stable_segment(seg) -> dict:
    """把 OneBot 消息段压成稳定结构，避免图片临时 URL 变化绕过检测。"""
    seg_type = str(getattr(seg, "type", "") or "")
    raw_data = getattr(seg, "data", {}) or {}

    if seg_type == "text":
        text = _WHITESPACE_RE.sub(" ", str(raw_data.get("text", ""))).strip().casefold()
        return {"type": "text", "text": text}

    data = {}
    for key, value in sorted(raw_data.items()):
        if key in _VOLATILE_SEGMENT_KEYS:
            continue
        if value is None or value == "":
            continue
        data[str(key)] = str(value)
    return {"type": seg_type, "data": data}


def message_fingerprint(message: Iterable) -> str:
    """返回不含原始内容的 SHA-256 指纹；空消息返回空字符串。"""
    stable = [_stable_segment(seg) for seg in message]
    stable = [item for item in stable if item.get("type") and (item.get("text") or item.get("data"))]
    if not stable:
        return ""
    raw = json.dumps(stable, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _cleanup(now: float) -> None:
    """周期性清掉过期指纹，避免长期运行时字典只增不减。"""
    cutoff = now - REPEAT_WINDOW_SEC
    stale = []
    for key, timestamps in _recent.items():
        while timestamps and timestamps[0] < cutoff:
            timestamps.popleft()
        if not timestamps:
            stale.append(key)
    for key in stale:
        _recent.pop(key, None)


def register_message(
    group_id: int,
    user_id: int,
    message: Iterable,
    event_ts: float | None = None,
) -> tuple[bool, str]:
    """登记一条消息，返回 (是否达到处罚阈值, 指纹)。"""
    global _register_count
    fingerprint = message_fingerprint(message)
    if not fingerprint:
        return False, ""

    now = float(event_ts or time.time())
    key = (group_id, user_id, fingerprint)
    timestamps = _recent[key]
    cutoff = now - REPEAT_WINDOW_SEC
    while timestamps and timestamps[0] < cutoff:
        timestamps.popleft()
    timestamps.append(now)

    triggered = len(timestamps) >= REPEAT_THRESHOLD
    if triggered:
        # 本轮五条已经消费；避免同一批消息在第 6 条立刻重复处罚。
        timestamps.clear()

    _register_count += 1
    if _register_count % 200 == 0:
        _cleanup(now)
    return triggered, fingerprint


async def check_and_punish(bot: Bot, event: GroupMessageEvent) -> bool:
    """
    检查当前群消息并在命中时禁言。

    返回 True 表示本条已触发刷屏处罚，调用方应停止后续聊天处理。
    """
    user_id = int(event.user_id)
    self_qq = int(bot.self_id)
    if user_id == self_qq:
        return False

    triggered, fingerprint = register_message(
        int(event.group_id),
        user_id,
        event.message,
        float(getattr(event, "time", 0) or time.time()),
    )
    if not triggered:
        return False

    group_id = int(event.group_id)
    lock = _punish_locks[(group_id, user_id)]
    async with lock:
        previous = await db.count_admin_actions_since(
            tool=AUDIT_TOOL,
            group_id=group_id,
            since_ts=time.time() - OFFENSE_WINDOW_SEC,
            arg_key="target",
            arg_value=user_id,
        )
        offense_count = previous + 1
        duration = MUTE_DURATIONS[min(previous, len(MUTE_DURATIONS) - 1)]

        success = False
        error = ""
        try:
            await bot.set_group_ban(
                group_id=group_id,
                user_id=user_id,
                duration=duration,
            )
            success = True
            logger.warning(
                f"repeat_spam: gid={group_id} uid={user_id} offense={offense_count} duration={duration}s"
            )
        except Exception as exc:
            error = str(exc)[:200]
            logger.warning(f"repeat_spam: 禁言失败 gid={group_id} uid={user_id}: {exc}")

        if success:
            try:
                await outbound.send_group(
                    bot,
                    group_id,
                    (
                        f"检测到重复刷屏，已禁言 {duration // 60} 分钟。"
                        f"这是 24 小时内第 {offense_count} 次刷屏处罚。"
                    ),
                    source="moderation.spam",
                )
            except Exception as exc:
                logger.warning(f"repeat_spam: 独立处罚说明发送失败: {exc}")

        await db.admin_log(
            group_id,
            self_qq,
            AUDIT_TOOL,
            {
                "target": user_id,
                "message_id": int(event.message_id),
                "fingerprint": fingerprint[:16],
                "repeat_count": REPEAT_THRESHOLD,
                "offense_count": offense_count,
                "duration": duration,
            },
            success,
            error,
        )
    return True


def _reset_for_test() -> None:
    """测试辅助：清空进程内的重复消息窗口。"""
    global _register_count
    _recent.clear()
    _punish_locks.clear()
    _register_count = 0
