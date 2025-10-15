"""成员长期记忆：只记说话人本人的稳定信息，按（群, 用户）隔离。

两条采集路径：
- 显式指令（"记住：xxx" / "忘掉我"）——确定性代码处理，不走模型；
- 回复后异步提取——从本人这一轮对话里提取稳定事实，失败静默跳过。

隐私边界与 relationship_hint 一致：记忆只在本人所在的这个群注入，
绝不跨群引用；删除永远只作用于 (本群, 本人) 范围。
"""

from __future__ import annotations

import asyncio
import json
import re
import time

from nonebot import on_command
from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupMessageEvent,
    Message,
    MessageSegment,
    PrivateMessageEvent,
)
from nonebot.log import logger
from nonebot.params import CommandArg

from ..config import get_settings
from . import ai_client, db, outbound, state

CONTENT_MIN = 4
EXTRACT_CONTENT_MAX = 60
COMMAND_CONTENT_MAX = 120
EXTRACT_MIN_USER_TEXT = 8
EXTRACT_COOLDOWN_SEC = 600.0
EXTRACT_NEW_MAX = 2
EXTRACT_INPUT_MAX = 600
RECALL_LIMIT = 10
PENDING_TTL_SEC = 60.0

GROUP_RECALL_LIMIT = 8
GROUP_LIST_LIMIT = 15
GROUP_EXTRACT_COOLDOWN_SEC = 1800.0
_DEDUP_SCAN_LIMIT = 1000  # 去重扫描上限要盖过条数上限（admin 行不受自动裁剪约束）

_SETTINGS = get_settings()
_ADMIN_QQ = _SETTINGS.admin_qq or 0
_GROUP_FEATURE = _SETTINGS.features.group_memory

# 与 community.knowledge.contains_probable_secret 同源的密钥形态；不入库。
_SECRET_HINT_RE = re.compile(
    r"(?i)(?:api[_-]?key|access[_-]?token|authorization|password|passwd|cookie)\s*[:=]\s*\S+"
)

_STORE_RE = re.compile(r"^记住[：:]\s*(\S.*)$")
_FORGET_ALL_RE = re.compile(r"^忘掉我$")
_FORGET_KEYWORD_RE = re.compile(r"^忘掉[：:]\s*(\S+.*)$")
_FORGET_NTH_RE = re.compile(r"^忘掉第([0-9]{1,3})条$")
_LIST_RE = re.compile(r"^(?:我的记忆|你记得我什么|你记住我什么了)$")

_GROUP_STORE_RE = re.compile(r"^群记[：:]\s*(\S.*)$")
_GROUP_FORGET_RE = re.compile(r"^群忘掉[：:]\s*(\S+.*)$")
_GROUP_FORGET_ALL_RE = re.compile(r"^群忘掉全部$")
_GROUP_LIST_RE = re.compile(r"^群(?:的)?记忆$")
_GROUP_SELF_FORGET_RE = re.compile(r"^忘掉群里提到我的$")

_CONFIRM_WORDS = ("确认清除", "确认删除", "确认", "确定")
_CANCEL_WORDS = ("算了", "不删了", "取消", "反悔")

_pending_forget: dict[tuple[int, int], float] = {}
_last_extract_at: dict[tuple[int, int], float] = {}
_pending_group_purge: dict[int, float] = {}
_pending_group_self_forget: dict[tuple[int, int], tuple[float, list[int]]] = {}
_last_group_extract_at: dict[int, float] = {}


def _audit(group_id: int, actor_qq: int, tool: str, args: dict, success: bool, message: str = "") -> None:
    asyncio.create_task(
        db.admin_log(group_id, actor_qq, tool, args, success, message[:200])
    )


def contains_probable_secret(text: str) -> bool:
    return bool(_SECRET_HINT_RE.search(text or ""))


def _normalize(text: str) -> str:
    return re.sub(r"[\W_]+", "", (text or "").casefold())


def sanitize_content(raw: str, max_len: int) -> str | None:
    """Clean one memory line; None means it must not be stored."""
    value = re.sub(r"[\r\n]+", " ", raw or "").strip()
    if len(value) < CONTENT_MIN or len(value) > max_len:
        return None
    if contains_probable_secret(value):
        return None
    return value


def _reset_for_test() -> None:
    _pending_forget.clear()
    _last_extract_at.clear()
    _pending_group_purge.clear()
    _pending_group_self_forget.clear()
    _last_group_extract_at.clear()


async def try_handle(bot: Bot, event: GroupMessageEvent, text: str, at_me: bool) -> bool:
    """命中记忆指令时接管处理；返回 True 表示已消费本条消息。"""
    group_id = int(event.group_id)
    user_id = int(event.user_id)
    key = (group_id, user_id)
    value = (text or "").strip()
    now = time.time()
    pending_at = _pending_forget.get(key, 0.0)
    pending_valid = pending_at and now - pending_at <= PENDING_TTL_SEC

    async def say(message: str) -> None:
        await outbound.send_group(
            bot, group_id, MessageSegment.text(message), source="member_memory.reply"
        )

    # 确认/取消是自然回复，不要求 @。
    if pending_valid:
        if value in _CANCEL_WORDS:
            _pending_forget.pop(key, None)
            await say("行，不动它了。")
            return True
        if len(value) <= 10 and any(
            value == word or value.startswith(word) for word in _CONFIRM_WORDS
        ):
            _pending_forget.pop(key, None)
            removed = await db.delete_member_memories(group_id, user_id)
            await say(f"清完了，关于你的 {removed} 条记忆一条不剩。")
            return True
        _pending_forget.pop(key, None)

    # 群级共同记忆的确认/取消同样是自然回复。
    if _GROUP_FEATURE:
        purge_at = _pending_group_purge.get(group_id, 0.0)
        if purge_at and now - purge_at <= PENDING_TTL_SEC and user_id == _ADMIN_QQ:
            if value in _CANCEL_WORDS:
                _pending_group_purge.pop(group_id, None)
                await say("行，群记忆不动了。")
                return True
            if len(value) <= 10 and any(
                value == word or value.startswith(word) for word in _CONFIRM_WORDS
            ):
                _pending_group_purge.pop(group_id, None)
                removed = await db.delete_group_memories(group_id)
                _audit(group_id, user_id, "group_memory_delete", {"scope": "all"}, True, f"removed={removed}")
                await say(f"清完了，这个群的 {removed} 条共同记忆一条不剩。")
                return True
            _pending_group_purge.pop(group_id, None)

        self_pending = _pending_group_self_forget.get(key)
        if self_pending and now - self_pending[0] <= PENDING_TTL_SEC:
            if value in _CANCEL_WORDS:
                _pending_group_self_forget.pop(key, None)
                await say("行，不动它们了。")
                return True
            if len(value) <= 10 and any(
                value == word or value.startswith(word) for word in _CONFIRM_WORDS
            ):
                _pending_group_self_forget.pop(key, None)
                removed = 0
                for memory_id in self_pending[1]:
                    removed += await db.delete_group_memories(group_id, memory_id=memory_id)
                _audit(group_id, user_id, "group_memory_self_delete", {"removed": removed}, True)
                await say(f"已删掉提到你的 {removed} 条群记忆。")
                return True
            _pending_group_self_forget.pop(key, None)

    if not at_me or not value:
        return False

    if _GROUP_FEATURE and await _try_handle_group(bot, event, value):
        return True

    if _LIST_RE.match(value):
        memories = await db.fetch_member_memories(group_id, user_id)
        if not memories:
            await say('我对你还没什么记忆，@我说"记住：xxx"来一条。')
            return True
        lines = "\n".join(f"{i}. {m['content']}" for i, m in enumerate(memories, start=1))
        await say(f"我记得这些：\n{lines}\n说“忘掉：关键词”删单条，“忘掉我”全清。")
        return True

    store_match = _STORE_RE.match(value)
    if store_match:
        content = sanitize_content(store_match.group(1), COMMAND_CONTENT_MAX)
        if content is None:
            raw_len = len(store_match.group(1))
            if raw_len < CONTENT_MIN:
                await say("就这？具体点我才记得住。")
            elif contains_probable_secret(store_match.group(1)):
                await say("这像密钥、Cookie 或密码，不能记。")
            else:
                await say(f"太长了，超过 {COMMAND_CONTENT_MAX} 字记不住，挑重点说。")
            return True
        existing = await db.fetch_member_memories(group_id, user_id, limit=_DEDUP_SCAN_LIMIT)
        if any(_normalize(m["content"]) == _normalize(content) for m in existing):
            await say("这条我已经记着了，不用重复。")
            return True
        await db.store_member_memory(group_id, user_id, content, "command")
        await say(f"记下了：{content}")
        return True

    if _FORGET_ALL_RE.match(value):
        count = await db.count_member_memories(group_id, user_id)
        if count == 0:
            await say("我对你本来就没有记忆。")
            return True
        _pending_forget[key] = now
        await say(f"我在这个群记了你 {count} 条。60 秒内回“确认清除”全删，回“算了”作罢。")
        return True

    forget_keyword = _FORGET_KEYWORD_RE.match(value)
    if forget_keyword:
        keyword = forget_keyword.group(1).strip()[:60]
        removed = await db.delete_member_memories(group_id, user_id, keyword=keyword)
        if removed:
            await say(f'删了 {removed} 条带“{keyword}”的记忆。')
        else:
            await say(f'没找到带“{keyword}”的记忆。')
        return True

    forget_nth = _FORGET_NTH_RE.match(value)
    if forget_nth:
        nth = int(forget_nth.group(1))
        memories = await db.fetch_member_memories(group_id, user_id)
        if not 1 <= nth <= len(memories):
            await say(f"没有第 {nth} 条，回“我的记忆”看编号。")
            return True
        target = memories[nth - 1]
        await db.delete_member_memories(group_id, user_id, memory_id=target["id"])
        await say(f'删掉了第 {nth} 条：{target["content"]}')
        return True

    return False


async def _try_handle_group(bot: Bot, event: GroupMessageEvent, value: str) -> bool:
    """群级共同记忆指令；普通成员只能查和删提到自己的。"""
    group_id = int(event.group_id)
    user_id = int(event.user_id)
    admin_call = bool(_ADMIN_QQ) and user_id == _ADMIN_QQ

    async def say(message: str) -> None:
        await outbound.send_group(
            bot, group_id, MessageSegment.text(message), source="group_memory.reply"
        )

    store_match = _GROUP_STORE_RE.match(value)
    if store_match:
        if not admin_call:
            await say("群级记忆写入只支持管理员操作，你说的话我不能替全群记下来。")
            return True
        content = sanitize_content(store_match.group(1), COMMAND_CONTENT_MAX)
        if content is None:
            raw = store_match.group(1)
            if len(raw) < CONTENT_MIN:
                await say("就这？具体点我才记得住。")
            elif contains_probable_secret(raw):
                await say("这像密钥、Cookie 或密码，不能记。")
            else:
                await say(f"太长了，超过 {COMMAND_CONTENT_MAX} 字记不住，挑重点说。")
            return True
        existing = await db.fetch_group_memories(group_id, limit=_DEDUP_SCAN_LIMIT)
        if any(_normalize(m["content"]) == _normalize(content) for m in existing):
            await say("这条我已经记着了，不用重复。")
            return True
        row_id = await db.store_group_memory(group_id, content, "admin")
        _audit(group_id, user_id, "group_memory_write", {"id": row_id, "content": content[:80]}, True)
        await say(f"记下了（全群可见）：{content}")
        return True

    forget_match = _GROUP_FORGET_RE.match(value)
    if forget_match:
        if not admin_call:
            await say("群级记忆管理只支持管理员操作。")
            return True
        keyword = forget_match.group(1).strip()[:60]
        removed = await db.delete_group_memories(group_id, keyword=keyword)
        _audit(group_id, user_id, "group_memory_delete", {"keyword": keyword, "removed": removed}, True)
        if removed:
            await say(f'删了 {removed} 条带“{keyword}”的群记忆。')
        else:
            await say(f'没找到带“{keyword}”的群记忆。')
        return True

    if _GROUP_FORGET_ALL_RE.match(value):
        if not admin_call:
            await say("群级记忆管理只支持管理员操作。")
            return True
        count = await db.count_group_memories(group_id)
        if count == 0:
            await say("这个群还没有共同记忆。")
            return True
        _pending_group_purge[group_id] = time.time()
        await say(f"这个群有 {count} 条共同记忆。60 秒内回“确认清除”全删，回“算了”作罢。")
        return True

    if _GROUP_LIST_RE.match(value):
        memories = await db.fetch_group_memories(group_id)
        if not memories:
            await say("这个群还没有共同记忆，聊着聊着就会攒出来。")
            return True
        lines = "\n".join(f"{i}. {m['content']}" for i, m in enumerate(memories[:GROUP_LIST_LIMIT], start=1))
        more = f"\n（只显示最新 {GROUP_LIST_LIMIT} 条）" if len(memories) > GROUP_LIST_LIMIT else ""
        await say(f"群共同记忆：\n{lines}{more}")
        return True

    if _GROUP_SELF_FORGET_RE.match(value):
        sender = getattr(event, "sender", None)
        nick = ""
        if sender is not None:
            nick = str(getattr(sender, "card", "") or getattr(sender, "nickname", "") or "").strip()
        if len(nick) < 2:
            await say("你的群名片是空的，我没法定位提到你的记忆，先设置下名片。")
            return True
        matches = [m for m in await db.fetch_group_memories(group_id) if nick in m["content"]]
        if not matches:
            await say("没有找到提到你的群记忆。")
            return True
        lines = "\n".join(f"{i}. {m['content']}" for i, m in enumerate(matches, start=1))
        _pending_group_self_forget[(group_id, user_id)] = (time.time(), [m["id"] for m in matches])
        await say(
            f"这些群记忆提到了你：\n{lines}\n60 秒内回“确认清除”删掉它们，回“算了”作罢。"
        )
        return True

    return False


async def recall_block(group_id: int, user_id: int) -> str:
    """Bullet lines of this person's memories; header is added by prompt_builder."""
    memories = await db.fetch_member_memories(group_id, user_id, limit=RECALL_LIMIT)
    return "\n".join(f"- {m['content']}" for m in memories)


def _parse_extraction_json(raw: str) -> dict | None:
    value = (raw or "").strip()
    if value.startswith("```"):
        value = re.sub(r"^```(?:json)?\s*|\s*```$", "", value, flags=re.IGNORECASE)
    try:
        payload = json.loads(value)
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _extraction_messages(nick: str, user_text: str, reply: str, existing: list[dict]) -> list[dict]:
    system = (
        "你在为群聊机器人维护关于某位群友的长期记忆。只提取与说话人本人相关的稳定信息："
        "偏好、身份事实、近况里程碑、口头梗。不要提取一次性闲聊、临时情绪、"
        "关于其他人的信息或任何群内第三方隐私。\n"
        "规则：每次最多新增 2 条，没有值得记的就输出空数组；每条 4-60 字、一句话，主语可省略"
        "（默认指这位群友）；已有记忆已覆盖的内容不要重复新增，需要更准确时改写对应 id；"
        "只输出 JSON，不要 markdown 代码块，不要解释。\n"
        '输出格式：{"new": ["..."], "updated": [{"id": 12, "content": "..."}]}'
    )
    user = json.dumps(
        {
            "nick": nick,
            "said": user_text[:EXTRACT_INPUT_MAX],
            "bot_replied": reply[:400],
            "existing": [{"id": m["id"], "content": m["content"]} for m in existing],
            "stored": len(existing),
            "cap": db.MEMBER_MEMORY_CAP,
        },
        ensure_ascii=False,
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


async def _apply_extraction(
    group_id: int, user_id: int, payload: dict, existing: list[dict]
) -> tuple[int, int]:
    """Apply validated model output; returns (added, updated) counts."""
    known = {m["id"] for m in existing}
    known_contents = {m["content"] for m in existing}
    seen = {_normalize(m["content"]) for m in existing}

    updated = 0
    updated_items = payload.get("updated")
    if isinstance(updated_items, list):
        for item in updated_items[:EXTRACT_NEW_MAX * 3]:
            if not isinstance(item, dict):
                continue
            memory_id = item.get("id")
            content = sanitize_content(str(item.get("content") or ""), EXTRACT_CONTENT_MAX)
            if not isinstance(memory_id, int) or memory_id not in known:
                continue
            if content is None:
                continue
            normalized = _normalize(content)
            if normalized in seen and content not in known_contents:
                continue
            if await db.replace_member_memory(group_id, user_id, memory_id, content):
                known_contents.add(content)
                updated += 1

    added = 0
    new_items = payload.get("new")
    if isinstance(new_items, list):
        for item in new_items[:EXTRACT_NEW_MAX]:
            content = sanitize_content(str(item or ""), EXTRACT_CONTENT_MAX)
            if content is None or _normalize(content) in seen:
                continue
            if await db.store_member_memory(group_id, user_id, content, "extracted") is not None:
                seen.add(_normalize(content))
                added += 1
    return added, updated


async def extract_if_worthwhile(
    group_id: int, user_id: int, nick: str, user_text: str, reply: str
) -> None:
    """Best-effort post-reply extraction; never raises into the chat path."""
    value = (user_text or "").strip()
    if len(value) < EXTRACT_MIN_USER_TEXT:
        return
    key = (group_id, user_id)
    now = time.time()
    if now - _last_extract_at.get(key, 0.0) < EXTRACT_COOLDOWN_SEC:
        return
    _last_extract_at[key] = now

    existing = await db.fetch_member_memories(group_id, user_id)
    raw = await ai_client.chat_completion(
        _extraction_messages(nick, value, reply, existing),
        temperature=0.2,
        max_tokens=400,
        profile="memory",
        group_id=group_id,
        thinking="disabled",
    )
    if not raw:
        return
    payload = _parse_extraction_json(raw)
    if payload is None:
        return
    added, updated = await _apply_extraction(group_id, user_id, payload, existing)
    if added or updated:
        logger.info(f"memory_extract gid={group_id} uid={user_id} added={added} updated={updated}")


async def recall_group_block(group_id: int) -> str:
    """Bullet lines of this group's shared memories; header is added by prompt_builder."""
    memories = await db.fetch_group_memories(group_id, limit=GROUP_RECALL_LIMIT)
    return "\n".join(f"- {m['content']}" for m in memories)


def _ambient_lines(group_id: int, current_user_text: str) -> list[str]:
    """Recent ambient chatter for extraction context; the current exchange is passed separately."""
    items = list(state.group_recent.get(group_id, []))[-8:]
    lines: list[str] = []
    for item in items:
        content = str(item.get("content") or "").strip()
        if not content or content == current_user_text:
            continue
        nick = str(item.get("nick") or "群友").replace("\n", " ").strip() or "群友"
        lines.append(f"{nick}: {content[:100]}")
    return lines[-6:]


def _group_extraction_messages(
    user_text: str, reply: str, existing: list[dict], ambient: list[str]
) -> list[dict]:
    system = (
        "你在为群聊机器人维护一个群的共同记忆。只提取群级稳定信息：群内活动及其结果、"
        "里程碑、内部梗、群内约定。\n"
        "不要提取：个人隐私细节（个人偏好和近况属于另一个通道，不进群记忆）、一次性闲聊、临时情绪。\n"
        "规则：每次最多新增 2 条，没有值得记的就输出空数组；每条 4-60 字、一句话；"
        "已有记忆已覆盖的内容不要重复新增，需要更准确时改写对应 id（只有 writable 为 true 的条目可改写）；"
        "只输出 JSON，不要 markdown 代码块，不要解释。\n"
        '输出格式：{"new": ["..."], "updated": [{"id": 12, "content": "..."}]}'
    )
    user = json.dumps(
        {
            "said": user_text[:EXTRACT_INPUT_MAX],
            "bot_replied": reply[:400],
            "ambient_chat": "\n".join(ambient)[:800],
            "existing": [
                {"id": m["id"], "content": m["content"], "writable": m["source"] == "extracted"}
                for m in existing
            ],
            "stored": len(existing),
            "cap": db.GROUP_EXTRACTED_CAP,
        },
        ensure_ascii=False,
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


async def _apply_group_extraction(
    group_id: int, payload: dict, existing: list[dict]
) -> tuple[int, int]:
    """Apply validated group extraction; admin-authored rows are never rewritten."""
    known = {m["id"] for m in existing if m["source"] == "extracted"}
    known_contents = {m["content"] for m in existing}
    seen = {_normalize(m["content"]) for m in existing}

    updated = 0
    updated_items = payload.get("updated")
    if isinstance(updated_items, list):
        for item in updated_items[:EXTRACT_NEW_MAX * 3]:
            if not isinstance(item, dict):
                continue
            memory_id = item.get("id")
            content = sanitize_content(str(item.get("content") or ""), EXTRACT_CONTENT_MAX)
            if not isinstance(memory_id, int) or memory_id not in known:
                continue
            if content is None:
                continue
            normalized = _normalize(content)
            if normalized in seen and content not in known_contents:
                continue
            if await db.replace_group_memory(group_id, memory_id, content):
                known_contents.add(content)
                updated += 1

    added = 0
    new_items = payload.get("new")
    if isinstance(new_items, list):
        for item in new_items[:EXTRACT_NEW_MAX]:
            content = sanitize_content(str(item or ""), EXTRACT_CONTENT_MAX)
            if content is None or _normalize(content) in seen:
                continue
            if await db.store_group_memory(group_id, content, "extracted") is not None:
                seen.add(_normalize(content))
                added += 1
    return added, updated


async def extract_group_if_worthwhile(group_id: int, user_text: str, reply: str) -> None:
    """Best-effort group-level extraction; per-group cooldown, never raises."""
    if not _GROUP_FEATURE:
        return
    value = (user_text or "").strip()
    if len(value) < EXTRACT_MIN_USER_TEXT:
        return
    now = time.time()
    if now - _last_group_extract_at.get(group_id, 0.0) < GROUP_EXTRACT_COOLDOWN_SEC:
        return
    _last_group_extract_at[group_id] = now

    existing = await db.fetch_group_memories(group_id)
    ambient = _ambient_lines(group_id, value)
    raw = await ai_client.chat_completion(
        _group_extraction_messages(value, reply, existing, ambient),
        temperature=0.2,
        max_tokens=400,
        profile="memory",
        group_id=group_id,
        thinking="disabled",
    )
    if not raw:
        return
    payload = _parse_extraction_json(raw)
    if payload is None:
        return
    added, updated = await _apply_group_extraction(group_id, payload, existing)
    if added or updated:
        logger.info(f"group_memory_extract gid={group_id} added={added} updated={updated}")


memory_stats_cmd = on_command("memory_stats", aliases={"记忆统计"}, priority=5, block=True)


def _fmt_ts(ts: float) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "-"


async def _memory_stats_overview() -> str:
    stats = await db.memory_stats()
    if not stats:
        return "还没有任何记忆数据。"
    lines = [f"记忆统计（{len(stats)} 个群有数据）:"]
    for s in stats:
        line = f"  群 {s['group_id']}: 个人 {s['member_people']}人/{s['member_rows']}条"
        latest = s["member_latest"]
        if _GROUP_FEATURE:
            line += f" | 群级 {s['group_rows']}条(admin {s['group_admin_rows']})"
            latest = max(latest, s["group_latest"])
        line += f" | 最近 {_fmt_ts(latest)}"
        lines.append(line)
    lines.append("发 /memory_stats 群号 抽查该群最近的记忆。")
    return "\n".join(lines)


async def _memory_stats_sample(group_id: int) -> str:
    member_rows = await db.recent_member_memories(group_id, limit=10)
    lines = [f"群 {group_id} 最近个人记忆:"]
    if member_rows:
        lines.extend(
            f"  [{r['nick']}] {r['content']} ({_fmt_ts(r['updated_ts'])})" for r in member_rows
        )
    else:
        lines.append("  (无)")
    if _GROUP_FEATURE:
        group_rows = await db.fetch_group_memories(group_id, limit=10)
        admin_total = sum(1 for r in group_rows if r["source"] == "admin")
        lines.append(f"群共同记忆（最近 10 条中 admin {admin_total} 条）:")
        if group_rows:
            lines.extend(
                f"  {r['content']} ({r['source']}, {_fmt_ts(r['updated_ts'])})" for r in group_rows
            )
        else:
            lines.append("  (无)")
    return "\n".join(lines)


@memory_stats_cmd.handle()
async def _(event: PrivateMessageEvent, arg: Message = CommandArg()):
    """管理员私聊观测记忆灰度：/memory_stats 概览，/memory_stats 群号 抽查。"""
    if not _ADMIN_QQ or int(event.user_id) != _ADMIN_QQ:
        return
    raw = arg.extract_plain_text().strip()
    if raw.isdigit():
        await outbound.matcher_finish(
            memory_stats_cmd,
            await _memory_stats_sample(int(raw)),
            source="member_memory.stats",
        )
        return
    await outbound.matcher_finish(
        memory_stats_cmd, await _memory_stats_overview(), source="member_memory.stats"
    )
