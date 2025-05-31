"""Conversation perception and truth guards for the Small Fire Monkey persona.

This module decides who a group message is addressed to before any model sees it.
Ambient group chatter remains available as scene context, but only direct or active
continuation turns enter the private dialogue thread.
"""

from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass
from enum import StrEnum

from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message, MessageSegment
from nonebot.log import logger

from . import state


class Addressing(StrEnum):
    DIRECT = "direct"
    CONTINUATION = "continuation"
    AMBIENT = "ambient"
    OTHER_PERSON = "other_person"


@dataclass(frozen=True)
class Perception:
    addressing: Addressing
    reply_message_id: int
    reply_user_id: int
    explicit_at_ids: frozenset[int]
    reply_content: str = ""
    reply_nick: str = ""

    @property
    def conversational(self) -> bool:
        return self.addressing in {Addressing.DIRECT, Addressing.CONTINUATION}


_MINIMAL_PROBES = frozenset(
    {
        "测试",
        "测试一下",
        "test",
        "在吗",
        "在不在",
        "人呢",
        "1",
        "？",
        "?",
    }
)
_IDENTITY_RE = re.compile(
    r"(?:你是谁|你叫什么|你是干嘛的|你是(?:不是|不是真人|真人|机器人|ai)|"
    r"是不是(?:真人|机器人|ai)|到底是(?:真人|机器人|ai))",
    re.IGNORECASE,
)
# Each recognized operation needs its own tool and result, not merely any success.
# More specific whole-group actions precede member actions so their spans do not overlap.
_ACTION_RULE_DATA = (
    ("whole_enable", r"(?:已(?:经)?开启全员禁言|全员(?:已(?:经)?禁言|禁言(?:已开启|开了)))",
     ("set_group_whole_ban",), r"^成功:\s*已开启全员禁言"),
    ("whole_disable", r"(?:已(?:经)?解除全员禁言|全员禁言(?:已(?:经)?解除|解除了))",
     ("set_group_whole_ban",), r"^成功:\s*已解除全员禁言"),
    ("mute", r"(?:已(?:经)?(?:禁言|闭麦)|我(?:已经|刚刚|刚)?(?:把[^。！？\n]{0,20})?禁言了)",
     ("mute_user",), r"^成功:\s*禁言 QQ \d+"),
    ("recall", r"(?:已(?:经)?撤回|我(?:已经|刚刚|刚)?(?:把[^。！？\n]{0,20})?撤回了)",
     ("recall_my_message", "recall_latest_bot_message"), r"^成功:\s*撤回(?:了最近一条)? mid="),
    ("group_name", r"群名(?:也|都)?(?:已(?:经)?(?:改|设置)|改好了|设置好了)",
     ("set_group_name",), r"^成功:\s*群名已改为"),
    ("avatar", r"(?:群头像|头像)(?:也|都)?(?:已(?:经)?(?:改|换|设置)|改好了|换好了|设置好了)",
     ("set_group_avatar",), r"^成功:\s*换头像了"),
    ("title", r"头衔(?:也|都)?(?:已(?:经)?(?:改|设)|改好了|设置好了)",
     ("set_special_title",), r"^成功:\s*给 QQ \d+ 设头衔"),
    ("card", r"(?:群名片|名片)(?:也|都)?(?:已(?:经)?(?:改|设)|改好了|设置好了)",
     ("set_member_card",), r"^成功:\s*改 QQ \d+ 名片"),
    ("notice", r"(?:公告(?:也|都)?(?:已(?:经)?发|发了)|发了公告)",
     ("send_group_notice",), r"^成功:\s*公告已发"),
    ("admin_enable", r"(?:已(?:经)?(?:提升|设为)[^。！？\n]{0,20}管理员|管理员(?:已(?:经)?设好|设置好了))",
     ("set_group_admin",), r"^成功:\s*已提升 QQ \d+ 的管理员"),
    ("admin_disable", r"(?:已(?:经)?(?:取消|撤销)[^。！？\n]{0,20}管理员|管理员(?:已(?:经)?取消|撤销了))",
     ("set_group_admin",), r"^成功:\s*已取消 QQ \d+ 的管理员"),
    ("private", r"(?:已(?:经)?(?:私信|转达|通知)(?:给)?(?:群主|管理员)|私信(?:已发|发了))",
     ("notify_admin_private",), r"^成功:\s*已私信转达给管理员"),
    ("image", r"(?:图(?:片)?(?:已(?:经)?发到群|发到群里了)|已(?:经)?发图到群)",
     ("generate_image_in_chat",), r"^成功:\s*图已发到群里"),
    ("essence", r"(?:已(?:经)?(?:把[^。！？\n]{0,20})?设为精华|精华(?:已(?:经)?设好|设置好了))",
     ("set_essence_msg",), r"^成功:\s*已把 mid=[+-]?\d+ 设为精华"),
    ("upload", r"(?:已(?:经)?(?:上传|传到)[^。！？\n]{0,30}群文件|群文件(?:已(?:经)?上传|上传了))",
     ("upload_group_file",), r"^成功:\s*已把 .+ 传到群文件"),
    ("forward", r"(?:已(?:经)?发[^。！？\n]{0,15}合并转发|合并转发(?:已(?:经)?发|发了))",
     ("send_group_forward_msg",), r"^成功:\s*已发 \d+ 段合并转发"),
    ("poke", r"(?:我(?:已经|刚刚|刚)?戳了|已(?:经)?戳了?)",
     ("group_poke",), r"^成功:\s*戳了 QQ \d+ 一下"),
)
_ACTION_RULES = {
    action: (re.compile(claim), frozenset(tool_names), re.compile(result))
    for action, claim, tool_names, result in _ACTION_RULE_DATA
}
_UNSUPPORTED_ACTION_CLAIM_RE = re.compile(
    r"(?:已(?:经)?(?:踢出|拉进群|加入群)|"
    r"我(?:已经|刚刚|刚)?(?:把[^。！？\n]{0,20})?踢了|"
    r"我(?:已经|刚刚|刚)?(?:帮你|替你)?拉你进群|"
    r"群设置(?:已(?:经)?改|改好了|设置好了))"
)
_EXTERNAL_ACTION_OBJECT_RE = re.compile(r"(?:群名|群头像|头衔|群名片|群公告|群设置|全员禁言|管理面板)")
_GENERIC_ACTION_CLAIM_RE = re.compile(r"(?:已改|改好了|设置好了)")
_CONTEXT_ACTION_OBJECTS = (
    (re.compile(r"群名(?!片)"), "group_name"),
    (re.compile(r"群头像"), "avatar"),
    (re.compile(r"头衔"), "title"),
    (re.compile(r"群名片"), "card"),
    (re.compile(r"群公告"), "notice"),
)
_ACTION_PROMISE_RE = re.compile(
    r"我(?:现在|马上|这就|先|待会儿?|稍后)(?:帮你|替你)?(?:去|来)?"
    r"(?:@|艾特|通知|联系|私信|转达|禁言|踢出|撤回|开启全员禁言|解除全员禁言|"
    r"取消管理员|设为管理员|设为精华|发(?:送)?(?:群)?公告|发图到群|发合并转发|"
    r"戳你|上传[^。！？\n]{0,20}群文件|"
    r"(?:更改|设置|修改|操作|处理)(?:一下)?(?:群名|群头像|头衔|群名片|群公告|群设置|全员禁言|管理面板)|"
    r"执行(?:禁言|踢人|撤回|管理操作|这项操作|这个操作)|"
    r"(?:查一下|查询|查看|看看)(?:群主|管理员|成员|头像|群设置|日志|服务器|数据库|新闻|实时|天气))"
)
_STOP_RE = re.compile(
    r"(?:你)?(?:请|给我|先|赶紧)?(?:闭嘴|住嘴|别说了|别再说了|别回复了?|别回了|"
    r"不要回复|不用回复|别插嘴了?|别插话了?|别管了|退下吧?|先撤吧?|停下吧?|停止回复|"
    r"没你事了|没有你(?:的)?事了|不用你了|到此为止)(?:了|吧|啊|呀|谢谢)?"
)
_NEW_TOPIC_RE = re.compile(
    r"^(?:好了|行了|算了)?(?:我们|咱们|你)?(?:先|请)?"
    r"(?:换个话题|换个问题|聊点别的|说点别的|别提刚才)"
)


def _message(event: GroupMessageEvent):
    return getattr(event, "original_message", None) or event.message


def _reply_message_id(event: GroupMessageEvent) -> int:
    reply = getattr(event, "reply", None)
    for attribute in ("message_id", "id"):
        raw = getattr(reply, attribute, 0) if reply is not None else 0
        parsed = _signed_message_id(raw)
        if parsed:
            return parsed
    for segment in _message(event):
        if segment.type == "reply":
            raw = segment.data.get("id", 0)
            parsed = _signed_message_id(raw)
            if parsed:
                return parsed
    return 0


def _signed_message_id(raw: object) -> int:
    """OneBot IDs may be negative; only zero means an absent source message."""
    if isinstance(raw, bool):
        return 0
    value = str(raw).strip()
    if not re.fullmatch(r"[+-]?\d+", value):
        return 0
    return int(value)


def _explicit_at_ids(event: GroupMessageEvent, self_qq: int) -> frozenset[int]:
    targets: set[int] = set()
    for segment in _message(event):
        if segment.type != "at":
            continue
        raw = str(segment.data.get("qq", ""))
        if raw.isdigit() and int(raw) != self_qq:
            targets.add(int(raw))
    return frozenset(targets)


async def _reply_source(bot: Bot, message_id: int) -> tuple[int, str, str]:
    if message_id == 0:
        return 0, "", ""
    try:
        payload = await bot.get_msg(message_id=message_id)
    except Exception as exc:
        logger.info(f"对话寻址无法读取回复源 mid={message_id}: {type(exc).__name__}")
        return 0, "", ""
    if not isinstance(payload, dict):
        return 0, "", ""
    sender = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
    try:
        user_id = int(payload.get("user_id") or sender.get("user_id") or 0)
    except (TypeError, ValueError):
        user_id = 0
    try:
        raw_message = payload.get("message") or payload.get("raw_message") or ""
        if isinstance(raw_message, list):
            message = Message(
                MessageSegment(type=str(item.get("type") or "text"), data=item.get("data") or {})
                if isinstance(item, dict) else item
                for item in raw_message
            )
        else:
            message = Message(raw_message)
        content = message.extract_plain_text().strip()
        if not content:
            content = " ".join(f"[{segment.type}]" for segment in message if segment.type != "text")
    except (TypeError, ValueError):
        content = ""
    nick = str(sender.get("card") or sender.get("nickname") or "群友").strip()
    return user_id, content[:500], nick


def _called_by_name(text: str, call_names: tuple[str, ...]) -> bool:
    folded = text.casefold()
    return any(name.casefold() in folded for name in call_names)


def _explicit_topic_switch(text: str, call_names: tuple[str, ...]) -> bool:
    """Only a leading instruction changes threads; mentioning the phrase is not a switch."""
    compact = re.sub(r"[\s，,。.!！?？、:：~～]+", "", text).casefold()
    for name in sorted(call_names, key=len, reverse=True):
        folded = name.casefold()
        if folded and compact.startswith(folded):
            compact = compact[len(folded):]
            break
    return bool(_NEW_TOPIC_RE.search(compact))


def _open_thread(group_id: int, user_id: int, now: float, *, reset: bool) -> str:
    key = (group_id, user_id)
    if reset or key not in state.dialogue_thread_id:
        # A new thread cannot inherit an archived topic or a pending old bot turn.
        state.dialogue_history[key].clear()
        state.last_bot_reply_at.pop(key, None)
        state.dialogue_news_thread.pop(key, None)
        state.dialogue_thread_id[key] = f"{group_id}:{user_id}:{int(now * 1000)}:{uuid.uuid4().hex[:8]}"
    state.dialogue_active_until[key] = now + state.DIALOGUE_THREAD_TTL
    return state.dialogue_thread_id[key]


async def perceive(
    bot: Bot,
    event: GroupMessageEvent,
    text: str,
    *,
    at_me: bool,
    call_names: tuple[str, ...],
) -> Perception:
    """Resolve direct address, reply ownership, and conservative continuation state."""
    now = time.time()
    group_id = int(event.group_id)
    user_id = int(event.user_id)
    self_qq = int(bot.self_id)
    key = (group_id, user_id)
    reply_message_id = _reply_message_id(event)
    reply_user_id, reply_content, reply_nick = await _reply_source(bot, reply_message_id)
    other_at_ids = _explicit_at_ids(event, self_qq)
    named = _called_by_name(text, call_names)

    direct = at_me or named or reply_user_id == self_qq
    addressed_to_other = bool(
        not direct and (other_at_ids or (reply_user_id > 0 and reply_user_id != self_qq))
    )
    active = state.dialogue_active_until.get(key, 0) > now
    last_reply = state.last_bot_reply_at.get(key, 0)
    recent_bot_turn = now - last_reply <= state.DIALOGUE_THREAD_TTL
    interruptions = sum(
        1
        for item in state.group_recent.get(group_id, ())
        if float(item.get("ts") or 0) > last_reply and int(item.get("uid") or 0) != user_id
    )
    continuation = bool(
        not direct and not addressed_to_other and active and recent_bot_turn and interruptions <= 1
    )
    new_topic = _explicit_topic_switch(text, call_names)

    if direct:
        state.dialogue_closed_until.pop(key, None)
        expired = state.dialogue_active_until.get(key, 0) <= now
        _open_thread(group_id, user_id, now, reset=expired or new_topic)
        addressing = Addressing.DIRECT
    elif continuation:
        _open_thread(group_id, user_id, now, reset=new_topic)
        addressing = Addressing.CONTINUATION
    elif addressed_to_other:
        addressing = Addressing.OTHER_PERSON
    else:
        addressing = Addressing.AMBIENT

    return Perception(
        addressing=addressing,
        reply_message_id=reply_message_id,
        reply_user_id=reply_user_id,
        explicit_at_ids=other_at_ids,
        reply_content=reply_content,
        reply_nick=reply_nick,
    )


def ensure_thread(group_id: int, user_id: int) -> str:
    """Open a short thread when the bot voluntarily joins ambient chatter."""
    now = time.time()
    key = (group_id, user_id)
    if state.dialogue_active_until.get(key, 0) > now and key in state.dialogue_thread_id:
        return state.dialogue_thread_id[key]
    return _open_thread(group_id, user_id, now, reset=True)


def current_thread_id(group_id: int, user_id: int) -> str:
    """Read the active thread ID; merely building a prompt must not renew its TTL."""
    return ensure_thread(group_id, user_id)


def is_thread_active(group_id: int, user_id: int, now: float | None = None) -> bool:
    """Expose the short continuation window for non-text media routing."""
    current = time.time() if now is None else now
    return state.dialogue_active_until.get((group_id, user_id), 0) > current


def append_turn(
    group_id: int,
    user_id: int,
    role: str,
    content: str,
    *,
    expected_thread_id: str | None = None,
) -> bool:
    """Append only to the originating live thread, never a newer conversation."""
    if role not in {"user", "assistant"}:
        raise ValueError("dialogue role must be user or assistant")
    key = (group_id, user_id)
    if expected_thread_id is not None:
        if state.dialogue_thread_id.get(key) != expected_thread_id or not is_thread_active(*key):
            return False
    else:
        ensure_thread(*key)
    state.dialogue_history[key].append(
        {"role": role, "content": content, "thread_id": state.dialogue_thread_id[key]}
    )
    return True


def mark_assistant_reply(
    group_id: int,
    user_id: int,
    *,
    expected_thread_id: str | None = None,
) -> bool:
    """Renew continuation only after a confirmed reply for the still-active thread."""
    now = time.time()
    key = (group_id, user_id)
    if expected_thread_id is not None:
        if state.dialogue_thread_id.get(key) != expected_thread_id or not is_thread_active(*key, now=now):
            return False
    else:
        ensure_thread(*key)
    state.last_bot_reply_at[key] = now
    _open_thread(group_id, user_id, now, reset=False)
    return True


def close_thread(group_id: int, user_id: int) -> None:
    """End a requested conversation without deleting its persistent archive."""
    key = (group_id, user_id)
    now = time.time()
    state.dialogue_closed_until[key] = now + state.DIALOGUE_THREAD_TTL
    state.dialogue_scene_after[key] = now
    state.dialogue_history.pop(key, None)
    state.dialogue_thread_id.pop(key, None)
    state.dialogue_news_thread.pop(key, None)
    state.dialogue_active_until.pop(key, None)
    state.last_bot_reply_at.pop(key, None)
    state.probe_streak.pop(key, None)
    state.probe_last_at.pop(key, None)


def volunteer_suppressed(group_id: int, user_id: int, now: float | None = None) -> bool:
    """Respect a member's stop request without suppressing other group members."""
    key = (group_id, user_id)
    current = time.time() if now is None else now
    if state.dialogue_closed_until.get(key, 0) > current:
        return True
    state.dialogue_closed_until.pop(key, None)
    return False


def stop_reply(text: str, *, call_names: tuple[str, ...] = ()) -> str | None:
    """Recognize a direct stop instruction, not a story mentioning someone else."""
    compact = re.sub(r"[\s，,。.!！?？、:：~～]+", "", text).casefold()
    for name in sorted(call_names, key=len, reverse=True):
        folded = name.casefold()
        if folded and compact.startswith(folded):
            compact = compact[len(folded):]
            break
    return "行，那我先撤。" if _STOP_RE.fullmatch(compact) else None


def is_minimal_probe(text: str) -> bool:
    return "".join(text.casefold().split()) in _MINIMAL_PROBES


def probe_response_mode(group_id: int, user_id: int, text: str) -> str:
    """Return reply/react/ignore so repeated probes stop producing endless fresh copy."""
    key = (group_id, user_id)
    now = time.time()
    if not is_minimal_probe(text):
        state.probe_streak[key] = 0
        state.probe_last_at.pop(key, None)
        return "reply"
    if now - state.probe_last_at.get(key, 0) > 90:
        state.probe_streak[key] = 0
    state.probe_streak[key] += 1
    state.probe_last_at[key] = now
    streak = state.probe_streak[key]
    if streak <= 2:
        return "reply"
    if streak == 3:
        return "react"
    return "ignore"


def identity_reply(text: str) -> str | None:
    """Keep identity in-character without asserting either human or machine status."""
    compact = "".join(text.strip().split())
    if not _IDENTITY_RE.search(compact):
        return None
    if "谁" in compact or "叫什么" in compact or "干嘛的" in compact:
        return "小火猴，群里看乐子的。"
    return "我是小火猴。"


def guard_action_claim(
    reply: str,
    tool_calls: list[dict] | None = None,
    *,
    current_text: str = "",
) -> str:
    """Require matching evidence for known completions; never endorse future promises."""
    if _ACTION_PROMISE_RE.search(reply) or _UNSUPPORTED_ACTION_CLAIM_RE.search(reply):
        return "还没执行。"

    required: set[str] = set()
    covered_spans: list[tuple[int, int]] = []
    for action, (claim_pattern, _tool_names, _result_pattern) in _ACTION_RULES.items():
        for match in claim_pattern.finditer(reply):
            if any(match.start() < end and start < match.end() for start, end in covered_spans):
                continue
            required.add(action)
            covered_spans.append(match.span())

    # A bare "改好了" in a management request refers to its named object. The same
    # phrase in an editing request remains ordinary text, with no fake tool requirement.
    if _EXTERNAL_ACTION_OBJECT_RE.search(current_text):
        for match in _GENERIC_ACTION_CLAIM_RE.finditer(reply):
            if any(match.start() < end and start < match.end() for start, end in covered_spans):
                continue
            inferred = {action for pattern, action in _CONTEXT_ACTION_OBJECTS if pattern.search(current_text)}
            if not inferred:
                return "还没执行。"
            required.update(inferred)
    if not required:
        return reply

    calls = tool_calls or []
    evidenced = {
        action
        for action, (_claim_pattern, tool_names, result_pattern) in _ACTION_RULES.items()
        if any(
            str(call.get("name") or "") in tool_names
            and result_pattern.search(str(call.get("result") or ""))
            for call in calls
        )
    }
    return reply if required <= evidenced else "还没执行。"
