"""
群聊主对话插件 —— 编排所有子能力
- 上下文：只有真正对小火猴说的话进入独立对话线程（state.dialogue_history）
- 在场感：群最近 2-3 条原文（含昵称）作为环境上下文（state.group_recent）
- 个人画像：每人最近 3 条（用于保持称呼和上下文一致）
- 触发：被 @ / 关键词 / 概率插话 / 复读机跟风
- 输出：贴表情 or 文本回复（@ 时带引用，偶尔反向 @ 提问者）
- 模型路由：闲聊 flash / 复杂问题 pro / 看图 omni
- 风控：白名单 + 作息 + 时段权重 × 心情倍率 + 每日上限 + 频率窗口 + 自我冷却
- 持久化：SQLite 落盘最近 100 条/群
- 撤回保护：仅在 group tools 的 recall 动作启用时生效
- 输入黑名单：政治/色情/严重辱骂 → 直接闭嘴
"""

import asyncio
import hashlib
import random
import time
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from nonebot import on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, MessageSegment
from nonebot.log import logger

from ..config import get_settings
from ..help_menu import MenuPage, render_help_menu, resolve_menu_page
from ..news.config import get_news_settings
from ..profile_loader import PROFILE

# Private admin commands are safe to register; every handler checks ADMIN_QQ.
from . import (
    admin,  # noqa: F401
    chat_grounding,
    chat_reply,
    conversation,
    db,
    mood,
    outbound,
    output_filter,
    profile,
    recall,
    scheduler,
    startup,
    state,
)
from .ai_client import chat_completion, chat_with_tools, should_skip_volunteer
from .chat_policy import (
    ChatDecision,
    ChatMode,
    classify_chat,
    policy_for_decision,
)
from .media_context import extract_audio_url as _extract_audio_url
from .media_context import extract_image_url as _extract_image_url
from .media_context import extract_image_urls as _extract_image_urls
from .media_context import extract_media_markers as _extract_media_markers
from .media_context import extract_reply_audio_urls as _extract_reply_audio_urls
from .media_context import extract_share_url as _extract_share_url
from .media_context import extract_video_url as _extract_qq_video_url
from .media_context import resolve_context_image_urls as _resolve_context_image_urls
from .media_context import wants_image_review as _wants_image_review
from .media_context import wants_recent_audio as _wants_recent_audio
from .personality import AGENT_TOOLS_HINT, PERSONALITY
from .prompt_builder import build_chat_messages
from .reactions import (
    REACT_INSTEAD_OF_REPLY_PROB,
    READ_RECEIPT_POOL,
    is_lone_char_interjection,
    pick_emoji,
    try_react,
)
from .safety import (
    can_reply,
    hour_weight,
    is_group_enabled,
    is_quiet_hours,
    record_speaker,
)

SETTINGS = get_settings()
FEATURES = SETTINGS.features
ADMIN_QQ = SETTINGS.admin_qq or 0
MODERATION_OBSERVE = SETTINGS.moderation_mode == "observe"

# Optional modules stay unloaded until their feature is explicitly enabled.
if FEATURES.text_moderation:
    from . import ad_guard, official_notice_guard, politics_guard, spam_guard, tox_guard
    from .blacklist import is_blacklisted
if FEATURES.image_moderation:
    from . import image_moderation
if FEATURES.voice_moderation:
    from . import voice_moderation
if FEATURES.group_tools:
    from . import admin_management, agent_tools, self_kick
if FEATURES.title_requests:
    from . import title_request
if FEATURES.image_generation:
    from . import image_gen
if FEATURES.vision:
    from . import vision
if FEATURES.video:
    from . import file_server, video_moderation, video_parse
if FEATURES.audio_input:
    from . import audio_input
if FEATURES.daily_topic:
    from . import daily_topic  # noqa: F401
if FEATURES.gun_codes:
    from . import gun_codes
if FEATURES.music:
    from . import music
if FEATURES.hotlists:
    from . import hotlist
if FEATURES.bilibili:
    from . import bilibili
if FEATURES.weather:
    from . import weather
if FEATURES.self_maintain:
    from . import maintain_commands  # noqa: F401
if FEATURES.group_events:
    from . import group_events  # noqa: F401
if FEATURES.loomy_remote:
    from . import loomy_remote  # noqa: F401
if FEATURES.memory:
    from . import member_memory
if FEATURES.tts:
    from . import voice_output
if FEATURES.mj_reaction:
    from . import topic_reactions
if SETTINGS.community.features.enabled:
    # Menu rendering is now on demand, so explicitly preserve the community
    # adapter import that the previous startup-time help builder performed.
    from . import community_extended_plugin, community_plugin  # noqa: F401


def _fire_read_receipt(bot: Bot, message_id: int) -> None:
    """Optionally add a non-standard QQ reaction without blocking the reply."""
    if not FEATURES.message_reactions:
        return
    eid = random.choice(READ_RECEIPT_POOL)
    asyncio.create_task(try_react(bot, message_id, eid))


# 关键词 → 主动接话概率
TRIGGER_KEYWORDS = PROFILE.trigger_keywords
# 上表里这些单字是高频感叹用法 + 易陷入复合词（经典/积累/卷子/绷带），
# 走 is_lone_char_interjection 收紧匹配；其他多字关键词保持 substring
_TRIGGER_SINGLE_LONE_CHARS = frozenset(("典", "累", "卷", "绷"))
_PASSIVE_CLOSINGS = frozenset(("好", "好的", "好吧", "行", "嗯", "嗯嗯", "哦", "哦哦", "知道了", "收到"))


def _trigger_kw_hit(text_lower: str, kw: str) -> bool:
    """单字感叹词走"剥 trivia 后纯重复"判定；其余维持 substring 命中"""
    if kw not in text_lower:
        return False
    if len(kw) == 1 and kw in _TRIGGER_SINGLE_LONE_CHARS:
        return is_lone_char_interjection(text_lower, kw)
    return True


BASE_INTERJECT_PROB = 0.01
PLAIN_AT_PATTERNS = PROFILE.plain_at_patterns
# Calling the configured character by name is an explicit conversation request,
# unlike ordinary passive-chat keywords which intentionally remain probabilistic.
DIRECT_CALL_NAMES = PROFILE.call_names
# 复读机：阈值 2 → 第二条同样的话起有资格触发
# 概率 0.7 → 两次同样的话叠加 91% 会跟一次
REPEAT_THRESHOLD = 2
REPEAT_FOLLOW_PROB = 0.25

def _build_help_menu(page: MenuPage = "home") -> str:
    """Read the same active feature helpers used by gameplay, including future entries."""
    community_lines = community_plugin.help_lines() if SETTINGS.community.features.enabled else ()
    return render_help_menu(
        page, settings=SETTINGS, profile=PROFILE,
        community_lines=community_lines, news=get_news_settings(),
    )


# 主动看图: 群里发图但没 @ 时，仅以低概率随手点评一句
# 8% 概率 + 群级 10min 冷却 + can_reply 风控同意, 三层防刷
PASSIVE_VISION_PROB = 0.02
PASSIVE_VISION_COOLDOWN_SEC = 600
_passive_vision_ts: dict[int, float] = {}

chat_matcher = on_message(priority=10, block=False)

# Housekeeping always runs so configured retention is actually enforced.
startup.install()
scheduler.install()
if FEATURES.video:
    file_server.install()
    video_parse.log_readiness()


def _is_direct_call_text(text: str) -> bool:
    text_lower = (text or "").casefold()
    return any(name in text_lower for name in DIRECT_CALL_NAMES)


def _should_speak(text: str, at_me: bool) -> bool:
    """决定是否要开口（不含复读机路径）"""
    if at_me:
        return True
    text_lower = text.casefold()
    if _is_direct_call_text(text):
        return True
    # 深夜静默窗口：被动插话全部关闭，只留 @ 与直呼（chat-audit P2-21）
    if is_quiet_hours():
        return False
    if not FEATURES.passive_chat:
        return False
    # 时段权重 × 心情倍率
    weight = hour_weight() * mood.mood_multiplier()
    # Multiple keyword hits use the strongest configured signal without compounding probabilities.
    best_prob = 0.0
    for kw, prob in TRIGGER_KEYWORDS.items():
        if prob > best_prob and _trigger_kw_hit(text_lower, kw):
            best_prob = prob
    if best_prob > 0:
        return random.random() < min(best_prob * weight, 0.95)
    return random.random() < BASE_INTERJECT_PROB * weight


def _detect_repeat(gid: int, text: str) -> bool:
    if len(text) > 8 or not text:
        return False
    if state.last_echoed.get(gid) == text:
        return False
    count = sum(1 for t in state.recent_texts[gid] if t == text)
    return count >= REPEAT_THRESHOLD


async def _maybe_passive_vision(
    bot: Bot, event: GroupMessageEvent, gid: int, uid: int, nick: str, image_url: str
) -> None:
    """
    主动看图: 群里发了张图但没 @ 你, 按概率随手点评一句。
    三层防刷: 概率筛 → 群级冷却 → can_reply 风控
    成功点评后开启短对话线程，让对方接话时能自然续上
    """
    if conversation.volunteer_suppressed(gid, uid):
        return
    # 深夜静默窗口内不主动看图点评
    if is_quiet_hours():
        return
    if random.random() >= PASSIVE_VISION_PROB:
        return
    last = _passive_vision_ts.get(gid, 0.0)
    if time.time() - last < PASSIVE_VISION_COOLDOWN_SEC:
        return
    if SETTINGS.community.features.enabled:
        action = await community_plugin.claim_passive_social_action(
            gid,
            uid,
            reactions_enabled=False,
            proactive_text_enabled=True,
        )
        if action.value != "text":
            return
    ok, reason = can_reply(gid)
    if not ok:
        logger.info(f"群 {gid} 主动看图触发但被风控: {reason}")
        return
    prompt_hint = (
        f"群里 [{nick}] 发了张图, 没 @ 你; 你只是溜达过来看见, "
        f"随口点评一句(≤30 字, 单段), 别开头喊昵称, 别像被问的, 像群友自言自语吐槽。"
    )
    chat_reply.reply_context.set(
        chat_reply.ReplyContext(
            int(gid),
            int(uid),
            int(event.message_id),
            conversation.current_thread_id(gid, uid),
            "ambient",
            nick=nick,
            mode="vision",
        )
    )
    _record_user_dialogue(gid, uid, "[图片消息]", source_message_id=int(event.message_id))
    comment = await vision.describe(image_url, prompt_hint, PERSONALITY, group_id=gid)
    if not comment:
        return
    cleaned = output_filter.clean(comment, max_len=60)
    if not cleaned:
        return
    _passive_vision_ts[gid] = time.time()
    logger.info(f"群 {gid} 主动看图触发 sender_uid={uid} comment_head={cleaned[:40]!r}")
    await _send_segments(bot, event, cleaned, at_me=False, sender_uid=uid)


def _build_participants_block(group_id: int, current_uid: int, current_nick: str, self_qq: int) -> str:
    """
    给 agent 路径用: 从 group_recent 提取最近发言者 → QQ 映射, 让 GPT 知道引用谁的 QQ。
    标注配置管理员和当前请求者，供工具权限判断与目标消歧使用。
    """
    seen: dict[int, str] = {}
    for m in list(state.group_recent.get(group_id, [])):
        u = m.get("uid") or 0
        n = m.get("nick") or ""
        if u and u != self_qq and u not in seen:
            seen[u] = n
    if current_uid and current_uid != self_qq and current_uid not in seen:
        seen[current_uid] = current_nick

    if not seen:
        return ""

    admin_qq = ADMIN_QQ
    lines = []
    for u, n in seen.items():
        tags = []
        if admin_qq and u == admin_qq:
            tags.append("★配置管理员;修改管理员本人状态仅接受其本人请求")
        if u == current_uid:
            tags.append("当前 @ 你的人")
        tags.append("普通群友，不是机器人；即使昵称与小火猴相似也一样")
        tag_str = f" [{'; '.join(tags)}]" if tags else ""
        lines.append(f"- {n} (QQ {u}){tag_str}")
    return "\n\n[群里最近的发言者 — 调用管理工具时引用 QQ 号]:\n" + "\n".join(lines)


def _runtime_facts_block(group_id: int) -> str:
    """Inject authoritative runtime facts that a provider must not guess."""
    now = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
    lines = [f"当前北京时间：{now}。"]
    # 能力清单由代码生成，禁止模型凭记忆回答"我有没有某某功能"（chat-audit P1-13）。
    capabilities = [
        "群聊问答与吐槽",
        "查时间",
        "群统计（水群榜/我的发言/今日群水量）",
        "群聊总结（说“总结今天/昨天聊了什么”）",
    ]
    if FEATURES.vision:
        capabilities.append("看群里的图片（@我并附图）")
    if FEATURES.video:
        capabilities.append("解析抖音/B站等视频链接并总结（把链接发进群即可）")
    if FEATURES.audio_input:
        capabilities.append("听懂语音消息")
    if FEATURES.title_requests:
        capabilities.append("自助头衔（说“给我头衔 xxx”）")
    if FEATURES.group_tools:
        capabilities.append(
            "群管理动作（禁言/全体禁言/踢人/撤回/头衔/群名片/群公告/改群名/设精华，按权限执行）"
        )
        if "kick" in SETTINGS.group_tool_actions:
            capabilities.append("自助退群（说“把我踢了”，两步确认后真踢）")
        from . import agent_tools as _agent_tools

        tool_names = {item["function"]["name"] for item in _agent_tools.get_tools_schema()}
        if "web_search" in tool_names:
            capabilities.append("联网搜索实时信息（新闻/活动/赛果，直接问即可）")
        if "upload_group_file" in tool_names:
            capabilities.append("上传群文件（管理员给直链即可传，≤50MB）")
        if "group_poke" in tool_names:
            capabilities.append("戳一戳群友（@对方说戳他）")
        if "send_group_forward_msg" in tool_names:
            capabilities.append("合并转发消息（多段内容折叠成一条）")
        if "get_group_member_overview" in tool_names:
            capabilities.append("查群成员概况/群荣誉（龙王等）")
        if "notify_admin_private" in tool_names:
            capabilities.append("给群主转达私信（重要事项）")
    if SETTINGS.community.features.enabled:
        capabilities.append("社区玩法（群报/名场面/投票/活动/宠物/资料库/提醒，发“菜单”看全量）")
    if SETTINGS.community.features.mini_games:
        capabilities.append("小游戏（发“猜谁说的”玩语录竞猜，“游戏 故事接龙”玩故事接龙）")
    lines.append("你确定具备的能力：" + "；".join(capabilities) + "。")
    lines.append(
        "你没有的能力：发语音/唱歌、转让群主、发红包、上传群相册（QQ 协议不支持）。"
        "被问到就直说没有，不要编造。"
    )
    lines.append("群成员问“你能干什么”时，引导对方发送“菜单”。")
    if FEATURES.group_tools:
        from . import management_permissions

        role = management_permissions.role_for(group_id)
        role_zh = {"owner": "群主", "admin": "管理员", "member": "普通成员"}.get(role, "权限未知")
        actions = "、".join(sorted(SETTINGS.group_tool_actions)) or "无"
        lines.append(f"你在本群经在线预检的身份：{role_zh}；代码允许的管理动作：{actions}。")
        lines.append(
            "只有工具返回成功后才能声称操作完成；没有提供的工具能力一律如实说未开放。"
            "你不能后台继续工作，禁止承诺‘稍后、待会、我先去处理/查看再回来’，必须在本轮给出真实结果。"
        )
    return "\n\n[运行时权威事实 — 不得否认、猜测或编造]\n" + "\n".join(lines)


def _record_user_dialogue(
    group_id: int,
    user_id: int,
    content: str,
    *,
    source_message_id: int = 0,
) -> None:
    """Record a user turn only after perception says it belongs to this conversation."""
    thread_id = conversation.current_thread_id(group_id, user_id)
    chat_reply.update_context(thread_id=thread_id)
    conversation.append_turn(group_id, user_id, "user", content, expected_thread_id=thread_id)
    db.fire_and_forget(
        db.append_dialogue_turn(
            thread_id,
            group_id,
            user_id,
            "user",
            content,
            time.time(),
            source_message_id,
            addressing=(chat_reply.reply_context.get().addressing if chat_reply.reply_context.get() else ""),
        ),
        name="dialogue_user_turn",
    )


async def _extract_confirmed_memory(context: chat_reply.ReplyContext, reply: str) -> None:
    """Only delivered exchanges may update inferred member or group memories."""
    if FEATURES.memory:
        db.fire_and_forget(
            member_memory.extract_if_worthwhile(
                context.group_id,
                context.user_id,
                context.nick,
                context.user_text,
                reply,
            ),
            name="memory_extract",
        )
    if SETTINGS.features.group_memory:
        db.fire_and_forget(
            member_memory.extract_group_if_worthwhile(context.group_id, context.user_text, reply),
            name="group_memory_extract",
        )


async def _send_segments(
    bot,
    event,
    reply,
    at_me,
    sender_uid,
    delivery_mode="auto",
    *,
    source="chat.reply",
    allow_closed_thread=False,
):
    """Send first, then record the confirmed result through one shared path."""
    return await chat_reply.send_reply(
        bot,
        event,
        reply,
        at_me,
        sender_uid,
        delivery_mode,
        memory_hook=_extract_confirmed_memory,
        source=source,
        allow_closed_thread=allow_closed_thread,
    )


def _references_old_context(text: str) -> bool:
    """Allow explicit memory questions to opt in without searching on ordinary casual chat."""
    return any(phrase in text for phrase in ("上次", "之前", "还记得", "以前聊过"))


def _wants_time(text: str, at_me: bool) -> bool:
    folded = (text or "").strip().casefold()
    return (
        at_me
        and len(folded) <= 24
        and any(keyword in folded for keyword in ("北京时间", "现在几点", "几点了", "当前时间", "现在时间"))
    )


def _wants_group_recap(text: str, at_me: bool) -> bool:
    folded = (text or "").strip().casefold()
    return at_me and any(
        keyword in folded
        for keyword in (
            "总结群聊",
            "群聊总结",
            "总结一下群",
            "总结一下本群",
            "总结本群",
            "群聊回顾",
            "总结今天",
            "总结一下今天",
            "总结昨天",
            "总结一下昨天",
            "错过了什么",
            "没看到的信息",
            "今天聊了什么",
            "昨天聊了什么",
            "群里聊了什么",
        )
    )


def _recap_window(text: str) -> tuple[float, str]:
    """Return (window_seconds, label) for the recap request; default covers today."""
    folded = (text or "").strip().casefold()
    if "昨天" in folded or "上次" in folded:
        return 30 * 3600, "最近 30 小时"
    return max(time.time() - db._shanghai_midnight(), 2 * 3600), "今天"


async def _make_group_recap(
    group_id: int, window_sec: float = 2 * 3600, label: str = "近两小时"
) -> str | None:
    window_sec = max(min(window_sec, 30 * 3600), 2 * 3600)
    rows = await db.group_history_since(group_id, time.time() - window_sec, limit=400)
    # Exclude bot replies and the recap request itself; the recap is about what group members discussed.
    user_rows = [row for row in rows if row["role"] == "user"][:-1]
    if not user_rows:
        return f"{label}没什么可总结的，群里挺安静。"
    transcript = "\n".join(f"[{row['ts_str']}] {row['content']}" for row in user_rows)
    messages = [
        {
            "role": "system",
            "content": (
                f"你是群聊记录整理员。只依据记录，用中文概括{label}的重要话题、结论和待办；"
                "只输出概括正文，不要输出推理步骤或分析过程。"
                "不要推测。不得复述辱骂、色情、政治敏感或个人隐私原文，遇到时只写‘有违规内容已略过’。"
            ),
        },
        {"role": "user", "content": transcript},
    ]
    return await chat_completion(messages, profile="pro", group_id=group_id, max_tokens=1200)


@chat_matcher.handle()
async def _(bot: Bot, event: GroupMessageEvent):
    # NoneBot runs handlers concurrently. Never share another event's reply metadata.
    token = chat_reply.reply_context.set(None)
    try:
        await _handle_group_message(bot, event)
    finally:
        chat_reply.reply_context.reset(token)


async def _handle_group_message(bot: Bot, event: GroupMessageEvent):
    gid = event.group_id
    if not is_group_enabled(gid):
        return

    # 所有消息类型先过重复刷屏检测；命中后不再进入聊天、看图等后续链路。
    if FEATURES.text_moderation:
        if MODERATION_OBSERVE:
            spam_hit, fingerprint = spam_guard.register_message(
                int(event.group_id),
                int(event.user_id),
                event.message,
                float(getattr(event, "time", 0) or time.time()),
            )
            if spam_hit:
                logger.warning(
                    f"moderation_observe kind=repeat_spam group={event.group_id} user={event.user_id}"
                )
                db.fire_and_forget(
                    db.admin_log(
                        int(event.group_id),
                        int(bot.self_id),
                        "moderation_observe",
                        {
                            "target": int(event.user_id),
                            "kind": "repeat_spam",
                            "fingerprint": fingerprint[:16],
                        },
                        True,
                        "",
                    )
                )
                return
        elif await spam_guard.check_and_punish(bot, event):
            return

    # 图片先过双模型审核；可疑图不会再进入看图点评或聊天上下文。
    if FEATURES.image_moderation and await image_moderation.check_and_enforce(bot, event):
        return
    if FEATURES.video and await video_moderation.check_and_enforce(bot, event):
        return
    if FEATURES.voice_moderation:
        if await voice_moderation.check_and_enforce(bot, event):
            return

    text = event.get_plaintext().strip()
    nick = event.sender.card or event.sender.nickname or str(event.user_id)
    uid = event.user_id
    image_url = _extract_image_url(event)
    audio_url = _extract_audio_url(event) if FEATURES.audio_input else None
    qq_video_url = _extract_qq_video_url(event) if FEATURES.video else None
    # 上下文图片联锁: 记下本群最近一张图(无论是否 @), 供后续"评价/改 刚才那张图"跨消息引用
    if image_url:
        state.last_image[gid] = (image_url, time.time())
    if audio_url:
        state.last_audio[gid] = (audio_url, time.time())
    if qq_video_url:
        state.last_video[gid] = (qq_video_url, time.time())
    # 纯媒体消息统一收口记录（chat-audit P2-19）：图/视频/语音进历史与群上下文，
    # 动画表情已在 extract_media_markers 里排除。无论是否 @ 都记录，这样
    # "总结今天"和水群统计不再对媒体内容失明。
    if not text:
        media_markers = _extract_media_markers(event)
        if media_markers:
            media_placeholder = " ".join(dict.fromkeys(media_markers))
            state.group_recent[gid].append(
                {"nick": nick, "content": media_placeholder, "uid": uid, "ts": time.time()}
            )
            profile.record(gid, uid, nick)
            _media_now = time.time()
            db.fire_and_forget(
                db.append(gid, uid, "user", f"[{nick}]: {media_placeholder}", _media_now),
                name="history_media_placeholder",
            )
            db.fire_and_forget(
                db.observe_user(gid, uid, nick, _media_now),
                name="social_identity",
            )
    # 纯表情/图片但被 @ → 走看图分支；否则不处理
    at_me = event.is_tome() or any(p in text for p in PLAIN_AT_PATTERNS)

    # 管理公告只认机器人账号。成员复制处罚模板会被撤回，且不进入聊天上下文。
    if FEATURES.text_moderation and not MODERATION_OBSERVE and text:
        if await official_notice_guard.check_and_recall(bot, event, text):
            return
    # Configured-admin management commands are deterministic and handled before
    # conversational routing, so destructive parameters never come from model text.
    if FEATURES.group_tools and text and await admin_management.try_handle(bot, event, text):
        return
    # 视频分享卡片检测：QQ 以 JSON 卡片发送视频链接时 get_plaintext() 为空，
    # 但 _extract_share_url 能从 JSON 段提取出视频站 URL。
    # 必须在下面的早退判断之前检测，否则纯卡片分享会直接 return，
    # 永远到不了视频解析分支。
    _has_video_share = False
    if FEATURES.video and not text:
        _has_video_share = bool(_extract_share_url(event))

    audio_continuation = bool(audio_url and conversation.is_thread_active(int(gid), int(uid)))
    video_continuation = bool(qq_video_url and conversation.is_thread_active(int(gid), int(uid)))
    if (
        not text
        and not (at_me and image_url)
        and not (audio_url and (at_me or audio_continuation))
        and not (qq_video_url and (at_me or video_continuation))
        and not _has_video_share
    ):
        # 没文字且不是"@ + 图"; 但如果只是发了张图(没 @), 按概率主动点评
        # 极低概率主动点评，避免对普通图片过度插话。
        if FEATURES.vision and FEATURES.passive_chat and image_url and not at_me:
            await _maybe_passive_vision(bot, event, gid, uid, nick, image_url)
        return

    # 0) 撤回保护：只有 recall 动作显式启用时，才撤掉 bot 最近一条。
    if (
        FEATURES.group_tools
        and "recall" in SETTINGS.group_tool_actions
        and text
        and recall.is_recall_request(text)
    ):
        if await recall.try_recall(bot, gid):
            # 撤回完不再走后续，避免连环响应
            return

    # 1) 广告：高精度本地识别，命中后撤回并进入统一文字处罚阶梯。
    if FEATURES.text_moderation and text:
        ad_hit, ad_reason = ad_guard.check_ad(text)
        if ad_hit:
            logger.warning(f"群 {gid} 广告命中 {ad_reason!r} uid={uid}")
            if MODERATION_OBSERVE:
                db.fire_and_forget(
                    db.admin_log(
                        gid,
                        int(bot.self_id),
                        "moderation_observe",
                        {"target": uid, "kind": "advertisement", "rule": ad_reason[:80]},
                        True,
                        "",
                    )
                )
                return
            from . import punishment

            await punishment.punish_violation(
                bot=bot,
                group_id=gid,
                user_id=uid,
                nick=nick,
                self_qq=int(bot.self_id),
                message_id=event.message_id,
                hit_word=ad_reason,
                violation_kind="广告违规",
            )
            return

    # 1.1) 严重辱骂/家属诅咒/现实威胁：首次即撤回并进入正式处罚阶梯。
    if FEATURES.text_moderation and text:
        severe_hit, severe_rule = tox_guard.find_severe_abuse_with_context(
            gid,
            uid,
            text,
            float(getattr(event, "time", 0) or time.time()),
        )
        if severe_hit:
            logger.warning(f"群 {gid} 严重辱骂命中 '{severe_rule}' uid={uid}")
            if MODERATION_OBSERVE:
                db.fire_and_forget(
                    db.admin_log(
                        gid,
                        int(bot.self_id),
                        "moderation_observe",
                        {"target": uid, "kind": "severe_abuse", "rule": severe_rule[:40]},
                        True,
                        "",
                    )
                )
                return
            if await tox_guard.check_severe_and_handle(
                bot,
                event,
                text,
                nick,
                matched_word=severe_rule,
            ):
                return

    # 1.2) 政治讨论：首次撤回警告，再犯 10/30 分钟禁言，第四次踢出。
    if FEATURES.text_moderation and text:
        political_hit, political_rule = politics_guard.is_political_content(text)
        if political_hit:
            logger.warning(f"群 {gid} 政治内容命中 '{political_rule}' uid={uid}")
            if MODERATION_OBSERVE:
                db.fire_and_forget(
                    db.admin_log(
                        gid,
                        int(bot.self_id),
                        "moderation_observe",
                        {"target": uid, "kind": "political", "rule": political_rule[:60]},
                        True,
                        "",
                    )
                )
                return
            if await politics_guard.check_and_handle(bot, event, text, nick):
                return

    # 1.3) 其余输入黑名单：违法、露骨色情和外部高风险词 → 撤回 + 升级处罚。
    # 升级: 24h 内 1 次禁 10min, 2 次禁 30min, 3+ 次踢; 普通管理员不豁免。
    if FEATURES.text_moderation and text:
        hit, word = is_blacklisted(text)
        if hit:
            logger.warning(f"群 {gid} 黑名单命中 '{word}' uid={uid} → 触发处罚")
            if MODERATION_OBSERVE:
                db.fire_and_forget(
                    db.admin_log(
                        gid,
                        int(bot.self_id),
                        "moderation_observe",
                        {"target": uid, "kind": "blocked_text", "rule": word[:40]},
                        True,
                        "",
                    )
                )
                return
            from . import punishment

            await punishment.punish_violation(
                bot=bot,
                group_id=gid,
                user_id=uid,
                nick=nick,
                self_qq=int(bot.self_id),
                message_id=event.message_id,
                hit_word=word,
                violation_kind="违法或敏感文字",
            )
            return

    # 1.4) 普通辱骂：前两次静默撤回，10 分钟内第三次才升级处罚。
    if FEATURES.text_moderation and text:
        if MODERATION_OBSERVE:
            tox_hit, tox_rule = tox_guard.is_targeted_abuse(text)
            if tox_hit:
                db.fire_and_forget(
                    db.admin_log(
                        gid,
                        int(bot.self_id),
                        "moderation_observe",
                        {"target": uid, "kind": "targeted_abuse", "rule": tox_rule[:40]},
                        True,
                        "",
                    )
                )
                return
        elif await tox_guard.check_and_handle(bot, event, text, nick):
            return

    # Resolve who this message is for before writing any conversational state.
    # Every safe message remains in the group transcript, while only direct or
    # active continuation turns enter the model's private dialogue thread.
    perception = await conversation.perceive(
        bot,
        event,
        text,
        at_me=at_me,
        call_names=DIRECT_CALL_NAMES,
    )
    conversation_targeted = perception.conversational
    chat_reply.reply_context.set(
        chat_reply.ReplyContext(
            int(gid),
            int(uid),
            int(event.message_id),
            conversation.current_thread_id(gid, uid) if conversation_targeted else "",
            perception.addressing.value,
            user_text=text,
            nick=nick,
        )
    )
    if text:
        admin_marker = " ★管理员" if (ADMIN_QQ and uid == ADMIN_QQ) else ""
        transcript_content = f"[{nick}{admin_marker}]: {text}"
        state.group_recent[gid].append(
            {
                "nick": nick,
                "content": text,
                "uid": uid,
                "ts": time.time(),
                "thread_id": chat_reply.reply_context.get().thread_id,
            }
        )
        state.recent_texts[gid].append(text)
        profile.record(gid, uid, nick)
        now = time.time()
        db.fire_and_forget(
            db.append(gid, uid, "user", transcript_content, now),
            name="group_transcript",
        )
        db.fire_and_forget(
            db.observe_user(gid, uid, nick, now),
            name="social_identity",
        )
        if perception.conversational:
            _record_user_dialogue(gid, uid, text, source_message_id=int(event.message_id))
    elif audio_url and perception.conversational:
        # 历史占位已由上方媒体统一收口记录；这里只保留对话线程语义。
        _record_user_dialogue(
            gid,
            uid,
            "[语音消息]",
            source_message_id=int(event.message_id),
        )
    elif qq_video_url and perception.conversational:
        # 同上：历史占位已统一记录，仅保留对话线程语义。
        _record_user_dialogue(
            gid,
            uid,
            "[视频消息]",
            source_message_id=int(event.message_id),
        )
    record_speaker(gid, is_self=False)

    # Reports observe only messages that survived every moderation and management
    # boundary above. The tracked task keeps report I/O off the conversational path.
    if SETTINGS.community.features.group_reports and text:
        db.fire_and_forget(community_plugin.capture_report_message(bot, event, text, nick))

    # Current reply ownership and an explicit stop take precedence over persona
    # and probability-based participation. A new direct request can reopen later.
    if perception.addressing is conversation.Addressing.OTHER_PERSON:
        return
    stop_text = conversation.stop_reply(text, call_names=DIRECT_CALL_NAMES)
    if conversation_targeted and stop_text:
        ok, _reason = can_reply(gid)
        closing_thread_id = chat_reply.reply_context.get().thread_id
        # Invalidate in-flight replies before any acknowledgement/database await.
        conversation.close_thread(gid, uid)
        from .knowledge_agent import cancel_thread

        cancel_thread(gid, uid, closing_thread_id)
        chat_reply.update_context(mode="stop", guard_reason="stop_ack")
        await db.close_dialogue_thread(closing_thread_id, gid, uid, time.time())
        if ok:
            await _send_segments(
                bot,
                event,
                stop_text,
                at_me=True,
                sender_uid=uid,
                allow_closed_thread=True,
            )
        return
    # A menu request is deterministic and terminal before knowledge agents or
    # other paid tools. Keep the real text in receipt-aware history, without
    # treating public instructions as new personal-memory facts.
    menu_page = resolve_menu_page(
        text, at_me=conversation_targeted, call_names=(*DIRECT_CALL_NAMES, *PLAIN_AT_PATTERNS),
    )
    if menu_page is not None:
        ok, reason = can_reply(gid)
        if not ok:
            logger.info(f"群 {gid} 功能菜单被风控跳过: {reason}")
            return
        chat_reply.update_context(mode="menu")
        await _send_segments(
            bot, event, _build_help_menu(menu_page), at_me=at_me, sender_uid=uid, source="chat.menu",
        )
        return

    if not conversation_targeted and conversation.volunteer_suppressed(gid, uid):
        return

    from . import knowledge_agent

    if await knowledge_agent.try_handle(
        bot, event, text, targeted=conversation_targeted,
        reply_message_id=perception.reply_message_id, send_reply=_send_segments,
    ):
        return
    news_reference_hint = knowledge_agent.live_news_context.get()

    # Decide fact-sensitive intent before media paths: attaching an unrelated
    # image must not send a request for today's news to a vision-only model.
    thread_id = chat_reply.reply_context.get().thread_id
    news_request = bool(news_reference_hint) or chat_grounding.needs_current_sources(text) or bool(
        conversation_targeted
        and state.dialogue_news_thread.get((gid, uid)) == thread_id
        and chat_grounding.is_news_followup(text)
    )
    if news_request and conversation_targeted:
        state.dialogue_news_thread[(gid, uid)] = thread_id
    elif conversation_targeted:
        state.dialogue_news_thread.pop((gid, uid), None)

    # A safe message containing an MJ topic gets one deterministic GIF response and does not
    # consume model tokens or contaminate the private dialogue thread with media bytes.
    if FEATURES.mj_reaction and text and await topic_reactions.try_handle(bot, event, text):
        return

    # 无 @ 的结束语不主动续话，避免“好的/哦哦”触发长回复。
    if not at_me and text.casefold() in _PASSIVE_CLOSINGS:
        return

    # 自助头衔：明确的“给我某某头衔”无需 @，直接调用 QQ 接口，不依赖模型理解。
    if FEATURES.title_requests and text and await title_request.try_handle(bot, event, text):
        return

    # 自助退群：“把我踢了”两步确认后执行。目标恒为发送者本人，不走模型。
    if (
        FEATURES.group_tools
        and "kick" in SETTINGS.group_tool_actions
        and text
        and await self_kick.try_handle(bot, event, text)
    ):
        return

    # 成员长期记忆：“记住：/我的记忆/忘掉我”确定性处理，只作用于发送者本人。
    if FEATURES.memory and text and await member_memory.try_handle(bot, event, text, at_me):
        return

    # 显式 TTS 语音：“用语音说X”/“发个语音：X”/裸“发个语音”重播上一条。
    if FEATURES.tts and text and await voice_output.try_handle(bot, event, text, at_me):
        return

    # Identity is deterministic: every formulation resolves to “小火猴” without
    # asserting either a human or machine identity. Repeated low-information probes
    # gradually become a reaction or silence instead of endless generated variants.
    if perception.conversational:
        identity_text = conversation.identity_reply(text)
        if identity_text:
            ok, reason = can_reply(gid)
            if not ok:
                logger.info(f"群 {gid} 身份回复被风控跳过: {reason}")
                return
            await _send_segments(bot, event, identity_text, at_me=at_me, sender_uid=uid)
            return
        probe_mode = conversation.probe_response_mode(gid, uid, text)
        if probe_mode == "ignore":
            logger.info(f"群 {gid} 连续探针静默 uid={uid}")
            return
        if probe_mode == "react":
            ok, reason = can_reply(gid)
            if not ok:
                logger.info(f"群 {gid} 连续探针表情被风控跳过: {reason}")
                return
            if await try_react(bot, event.message_id, "179"):
                logger.info(f"群 {gid} 连续探针改用表情 uid={uid}")
                return

    # Deterministic time avoids provider timezone hallucinations.
    if _wants_time(text, at_me):
        now_text = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("现在是北京时间 %Y-%m-%d %H:%M:%S。")
        await _send_segments(bot, event, now_text, at_me=True, sender_uid=uid)
        return

    # Explicit recap only: this is intentionally not invoked for ordinary chat because it is a paid pro call.
    if _wants_group_recap(text, at_me):
        window_sec, label = _recap_window(text)
        recap = output_filter.clean(await _make_group_recap(gid, window_sec, label) or "")
        if not recap:
            recap = "这次总结没生成出来，等会儿再叫我。"
        await _send_segments(bot, event, recap, at_me=True, sender_uid=uid)
        return

    # 2.5) 改枪码分支：命中"改枪码/配装"+枪名 → 直接查表回，不进 AI
    if FEATURES.gun_codes and text:
        gun_reply = gun_codes.try_match(text)
        if gun_reply:
            ok, reason = can_reply(gid)
            if not ok:
                logger.info(f"群 {gid} 改枪码命中但被风控跳过: {reason}")
                return
            logger.info(f"群 {gid} 改枪码命中: {text[:30]!r}")
            await _send_segments(bot, event, gun_reply, at_me=at_me, sender_uid=uid)
            return

    # 2.4) 热榜 —— 微博/知乎/B站合并摘要，不进 AI
    if FEATURES.hotlists and text:
        if await hotlist.try_handle(bot, event, text):
            return

    # 2.41) B站链接解析，不进 AI
    if FEATURES.bilibili and text:
        if await bilibili.try_handle(bot, event, text):
            return

    # 2.42) 天气查询，不进 AI
    if FEATURES.weather and text:
        if await weather.try_handle(bot, event, text):
            return

    # 2.51) 点歌 —— QQ 音乐卡片，不进 AI
    if FEATURES.music and text and not news_request:
        if await music.try_handle(bot, event, text):
            return

    # 2.52) 自然语言生图 —— 支持“生成奶龙头像”等不带“生成一张”的常见说法。
    if FEATURES.image_generation and text and not news_request:
        if await image_gen.try_handle(bot, event, text):
            return

    # 2.52) 水群榜 —— @bot + 关键词，发今日 top-5 发言数
    # 数据来自持久化 history 表（chat-audit P1-14：重启不再清零）；
    # "群统计"作为总入口词，直接给出水群榜（chat-audit P1-9：裸命令不再漏进 LLM）。
    if (
        at_me
        and text
        and any(kw in text for kw in ("水群榜", "活跃榜", "谁话最多", "谁说话最多", "今日榜", "群统计"))
    ):
        ok, reason = can_reply(gid)
        if not ok:
            logger.info(f"群 {gid} 水群榜被风控跳过: {reason}")
            return
        stats = await db.today_speaker_stats(gid, db._shanghai_midnight())
        nick_of = profile.known_nicks(gid)
        top = [(u, nick_of.get(u, str(u)), c) for u, c in stats[:5]][:5]
        if not top:
            ranking_text = "今天群里还没人说话，难得清净。"
        else:
            lines = [f"{i + 1}. {nick} - {cnt} 条" for i, (u, nick, cnt) in enumerate(top)]
            ranking_text = "今日水群榜（按今天 0 点起的实际发言）：\n" + "\n".join(lines)
        logger.info(f"群 {gid} 水群榜命中 top_count={len(top)}")
        await _send_segments(bot, event, ranking_text, at_me=at_me, sender_uid=uid)
        return

    # 2.53) 个人发言统计 —— @bot + 关键词，发自己今日条数 + 排名 + 累计
    if (
        at_me
        and text
        and any(
            kw in text for kw in ("我多少条", "我说了多少", "我发了多少", "我的水群", "我排第几", "我的发言")
        )
    ):
        ok, reason = can_reply(gid)
        if not ok:
            logger.info(f"群 {gid} 个人发言统计被风控跳过: {reason}")
            return
        stats = await db.today_speaker_stats(gid, db._shanghai_midnight())
        today = next((count for user, count in stats if user == uid), 0)
        rank = next((i + 1 for i, (user, _) in enumerate(stats) if user == uid), 0)
        group_total = len(stats)
        total = await db.user_total_count(gid, uid)
        if today == 0:
            stat_text = "你今天还没在群里冒泡，藏好了。"
        else:
            # 排名信息只在群里有至少 2 个发言人时才有意义
            if group_total >= 2:
                stat_text = f"你今天说了 {today} 条，群里第 {rank}/{group_total} 名；库里累计 {total} 条。"
            else:
                stat_text = f"你今天说了 {today} 条；库里累计 {total} 条。"
        logger.info(f"群 {gid} 个人发言统计命中 uid={uid} today={today} rank={rank}/{group_total}")
        await _send_segments(bot, event, stat_text, at_me=at_me, sender_uid=uid)
        return

    # 2.54) 群水量总数 —— @bot + 关键词，发今日群整体总条数 + 发言人数
    if (
        at_me
        and text
        and any(
            kw in text for kw in ("群多少条", "今天群里说了多少", "今天聊了多少", "今天群水量", "今日群水量")
        )
    ):
        ok, reason = can_reply(gid)
        if not ok:
            logger.info(f"群 {gid} 群水量总数被风控跳过: {reason}")
            return
        stats = await db.today_speaker_stats(gid, db._shanghai_midnight())
        total = sum(count for _, count in stats)
        speakers = len(stats)
        if total == 0:
            water_text = "今天群里一片寂静，连个标点符号都没冒。"
        else:
            water_text = f"今天群里冒了 {total} 条，{speakers} 个人在说话。"
        logger.info(f"群 {gid} 群水量命中 total={total} speakers={speakers}")
        await _send_segments(bot, event, water_text, at_me=at_me, sender_uid=uid)
        return

    # 2.55) 语音输入：明确叫机器人、引用语音，或活跃短对话中的连续语音才响应。
    if FEATURES.audio_input and perception.conversational and not news_request:
        use_audio_url = audio_url
        if not use_audio_url:
            replied_audio = await _extract_reply_audio_urls(bot, event)
            if replied_audio:
                use_audio_url = replied_audio[0]
            elif _wants_recent_audio(text):
                last_audio = state.last_audio.get(gid)
                if last_audio and time.time() - last_audio[1] < state.LAST_AUDIO_TTL:
                    use_audio_url = last_audio[0]
        if use_audio_url:
            ok, reason = can_reply(gid)
            if not ok:
                logger.info(f"群 {gid} 语音理解被风控跳过: {reason}")
                return
            _fire_read_receipt(bot, event.message_id)
            reply_raw = await audio_input.respond(
                use_audio_url,
                text,
                PERSONALITY,
                group_id=gid,
            )
            reply = output_filter.clean(reply_raw or "")
            if not reply:
                reply = "这段语音没听清，可能是音频地址过期了。"
            await _send_segments(
                bot,
                event,
                reply,
                at_me=at_me,
                sender_uid=uid,
            )
            return

    # 2.56) QQ 原生视频处理：记录本条视频，@bot+触发词时去看
    if qq_video_url:
        logger.info(f"群 {gid} 记录 QQ 视频段 head={qq_video_url[:60]!r}")

    if (
        FEATURES.video
        and not news_request
        and perception.conversational
        and (qq_video_url or (text and video_parse.wants_qq_video_summary(text)))
    ):
        # 本条没视频段就回看最近 5min 内的
        use_url = qq_video_url
        if not use_url:
            last = state.last_video.get(gid)
            if last and time.time() - last[1] < state.LAST_VIDEO_TTL:
                use_url = last[0]
                logger.info(f"群 {gid} 复用最近 QQ 视频段 ts_age={time.time() - last[1]:.0f}s")
        if use_url:
            ok, reason = can_reply(gid)
            if not ok:
                logger.info(f"群 {gid} QQ 视频解析被风控跳过: {reason}")
                return
            logger.info(f"群 {gid} 开始解析 QQ 视频段")
            state.video_parse_active[gid] = time.time()
            _fire_read_receipt(bot, event.message_id)
            summary = await video_parse.describe_video(
                use_url,
                title="",
                uploader="",
                personality=PERSONALITY,
                group_id=gid,
            )
            summary = output_filter.clean(summary or "") or ""
            if summary:
                state.video_parse_active[gid] = time.time()
                await _send_segments(bot, event, summary, at_me=True, sender_uid=uid)
                return
            logger.info(f"群 {gid} QQ 视频原生理解和抽帧回退均无返回")
            await _send_segments(bot, event, "这视频我看不了，可能下载不到。", at_me=True, sender_uid=uid)
            return

    # 2.6) 视频解析分支：检测到视频站链接 → A(去水印发回)；@bot 或含触发词 → A+B(再AI总结)
    if FEATURES.video and not news_request:
        video_url = video_parse.extract_url(text) if text else None
        if not video_url:
            # QQ 分享卡片中的链接不在 get_plaintext() 里，需从 JSON 段提取
            video_url = _extract_share_url(event)
        if video_url:
            want_summary = video_parse.wants_summary(text, at_me, video_url)
            ok, reason = can_reply(gid)
            if not ok:
                logger.info(f"群 {gid} 视频解析被风控跳过: {reason}")
                return
            logger.info(f"群 {gid} 视频解析命中 url={video_url[:60]} summary={want_summary}")
            state.video_parse_active[gid] = time.time()
            _fire_read_receipt(bot, event.message_id)
            # Preserve the original share copy so Douyin can still return an
            # honest metadata card when its web page/API requires fresh cookies.
            info = await video_parse.fetch_info(video_url, share_text=text)
            # 至少要有标题或封面才算解析成功；video_url 缺失只是丢失 AI 总结能力（如 B 站）
            if not info or (not info.get("title") and not info.get("thumb_url")):
                fallback = "这链接解析不出来，可能是图文帖或者站点换协议了。"
                await _send_segments(bot, event, fallback, at_me=at_me, sender_uid=uid)
                return
            duration = info["duration"]
            title = info["title"]
            uploader = info["uploader"]
            # 外链媒体先审核再回传。视频统一抽帧，图文逐张下载后双模型复核；
            # 任意一项确认违规就终止卡片、视频和摘要发送。
            moderation_grid = None
            if FEATURES.image_moderation:
                for index, media_url in enumerate(info.get("image_urls") or []):
                    raw_candidate = image_moderation.ImageCandidate(
                        url=str(media_url),
                        fingerprint=hashlib.sha256(f"{video_url}:image:{index}".encode()).hexdigest(),
                        media_kind="图片",
                    )
                    candidate = await image_moderation._materialize(raw_candidate)
                    if candidate is None:
                        await image_moderation._alert_unavailable(bot, event, "抖音图文无法下载")
                        continue
                    if await image_moderation.review_candidate(bot, event, candidate):
                        return
                if info.get("video_url"):
                    moderation_grid = await video_parse.grab_grid(
                        info["video_url"],
                        duration,
                        referer=info.get("needs_referer") or "",
                    )
                    if moderation_grid:
                        candidate = image_moderation.candidate_from_bytes(
                            moderation_grid,
                            fingerprint=hashlib.sha256(video_url.encode()).hexdigest(),
                            media_kind="视频",
                        )
                        if candidate and await image_moderation.review_candidate(bot, event, candidate):
                            return
                    else:
                        await image_moderation._alert_unavailable(bot, event, "外链视频无法抽帧")
            # 分享文案只有短链时，需在解析出标题/作者后补做一次政治审核。
            if FEATURES.text_moderation:
                political_hit, political_rule = politics_guard.is_political_content(f"{title} {uploader}")
                if political_hit:
                    logger.warning(f"群 {gid} 视频元信息政治内容命中 '{political_rule}' uid={uid}")
                    if MODERATION_OBSERVE:
                        db.fire_and_forget(
                            db.admin_log(
                                gid,
                                int(bot.self_id),
                                "moderation_observe",
                                {
                                    "target": uid,
                                    "kind": "political_video_metadata",
                                    "rule": political_rule[:60],
                                },
                                True,
                                "",
                            )
                        )
                    else:
                        await politics_guard.handle_match(
                            bot,
                            event,
                            nick,
                            f"video:{political_rule}",
                        )
                    return
            head = f"《{title}》" + (f" - {uploader}" if uploader else "")
            # 长视频：只发标题，不下载也不抽帧
            if duration and duration > video_parse.MAX_DURATION_SECONDS:
                msg = f"{head}\n时长 {duration}s，太长懒得抽帧，自己点链接看：{video_url}"
                await _send_segments(bot, event, msg, at_me=at_me, sender_uid=uid)
                return
            # 发封面图 + 元信息卡片（不发视频段，避免 NapCat 拉抖音 CDN 失败）
            platform = info.get("platform") or "视频"
            cover_url = info.get("thumb_url") or ""
            uploader_line = f"，作者：{uploader}" if uploader else ""
            card_text = f"识别：{platform}{uploader_line}\n📝 简介：{title}"
            try:
                if cover_url:
                    msg = MessageSegment.image(cover_url) + MessageSegment.text(card_text)
                else:
                    msg = MessageSegment.text(card_text)
                sent = await outbound.send_event(bot, event, msg, source="chat.video_card")
                mid = sent.get("message_id") if isinstance(sent, dict) else None
                logger.info(f"群 {gid} 视频卡片已发 mid={mid} platform={platform} title={title[:30]!r}")
                if mid:
                    recall.remember_sent(gid, mid)
            except outbound.DeliveryUncertain as e:
                logger.warning(f"群 {gid} 视频卡片发送结果不确定: {e}")
            except Exception as e:
                logger.warning(f"群 {gid} 视频卡片发送失败: {e}; fallback 纯文本")
                await _send_segments(bot, event, card_text, at_me=at_me, sender_uid=uid)
            # 五分钟内先尝试回传；流式下载器另有 30 MB 硬上限，超限会安全放弃。
            has_url = bool(info.get("video_url"))
            in_range = video_parse.should_relay_video(duration)
            logger.info(
                f"群 {gid} 中转分支判断 has_url={has_url} duration={duration} "
                f"in_range={in_range} duration_limit={video_parse.VIDEO_RELAY_MAX_DURATION_SECONDS} "
                f"size_limit_mb={video_parse._MAX_VIDEO_BYTES // 1024 // 1024}"
            )
            if has_url and in_range:
                relay = await video_parse.prepare_relay_video(
                    info["video_url"], referer=info.get("needs_referer") or ""
                )
                if relay:
                    relay_url, local_path = relay
                    try:
                        await outbound.send_event(
                            bot,
                            event,
                            MessageSegment.video(relay_url),
                            source="chat.video_relay",
                        )
                        logger.info(f"群 {gid} 视频段已发 duration={duration}s token={local_path[-12:]}")
                    except Exception as e:
                        logger.warning(f"群 {gid} 视频段发送失败: {e}")
                    finally:
                        video_parse.cleanup_relay(local_path)
                else:
                    logger.warning(f"群 {gid} 中转下载返回 None，无视频段可发")
            # B：抽帧 + AI 总结（仅 want_summary 且有可用 video_url）
            if want_summary and info.get("video_url"):
                referer = info.get("needs_referer") or ""
                summary = await video_parse.describe_video(
                    info["video_url"],
                    title,
                    uploader,
                    PERSONALITY,
                    group_id=gid,
                    duration=duration,
                    referer=referer,
                    fallback_grid=moderation_grid,
                )
                summary = output_filter.clean(summary or "") or ""
                if summary:
                    # 总结作为独立消息发，不再 reply 引用
                    state.video_parse_active[gid] = time.time()
                    await _send_segments(bot, event, summary, at_me=False, sender_uid=uid)
                else:
                    logger.info(f"群 {gid} 视频总结清洗后为空或解析失败，跳过总结")
            record_speaker(gid, is_self=True)
            return

        # 外链视频解析正在异步进行（或刚结束）时，"总结一下/看一下"类跟进消息
        # 不再落进普通聊天 —— 否则模型会回"我没法看视频"，和稍后到达的解析结果自相矛盾。
        if (
            text
            and not qq_video_url
            and not video_parse.extract_url(text)
            and video_parse.wants_qq_video_summary(text)
        ):
            last_parse = state.video_parse_active.get(gid)
            if last_parse and time.time() - last_parse < state.VIDEO_PARSE_WINDOW_SEC:
                logger.info(
                    f"群 {gid} 视频解析窗口内忽略视频意图闲聊回复 age={time.time() - last_parse:.0f}s"
                )
                return

    # 3) 看图分支（@ + 图）—— 失败时 fallback 到普通文字回复，不静默
    # ★ 例外: 用户附图 + 文字含生成意图 (画/生成/海报/做一张/...) → 跳过 vision,
    #   Let the Agent image tool pass the attachment directly to the configured edit endpoint.
    _GEN_INTENT_KEYWORDS = (
        "画",
        "生图",
        "生成",
        "出图",
        "出一张",
        "出个",
        "做一张",
        "做个",
        "海报",
        "宣传图",
        "立绘",
        "壁纸",
        "根据此图",
        "根据这图",
        "按这图",
        "按此图",
        "参考此图",
        "参考这图",
        "改成",
        "改一下",
        "p一下",
        "P一下",
        "p成",
        "P成",
    )
    has_gen_intent = bool(text) and any(kw in text for kw in _GEN_INTENT_KEYWORDS)

    # 上下文图片联锁：引用图最优先；明确说“我头像/@某人头像”时用对应 QQ 头像；
    # “这个头像/刚才那张图”才复用本群最近图片。没有真实图片时绝不让文字模型硬猜。
    context_image_urls: list[str] = []
    image_context_source = ""
    if (
        conversation_targeted
        and not image_url
        and (FEATURES.vision or FEATURES.image_generation or FEATURES.group_tools)
    ):
        last = state.last_image.get(gid)
        recent_image_url = last[0] if last and time.time() - last[1] < state.LAST_IMAGE_TTL else ""
        context_image_urls, image_context_source = await _resolve_context_image_urls(
            bot,
            event,
            text,
            sender_user_id=int(uid),
            explicit_target_ids=perception.explicit_at_ids,
            recent_image_url=recent_image_url,
        )
        if context_image_urls:
            image_url = context_image_urls[0]
            logger.info(
                f"群 {gid} 上下文图片联锁命中 gen_intent={has_gen_intent} "
                f"src={image_context_source} count={len(context_image_urls)}"
            )

    image_review_requested = _wants_image_review(text)
    if (
        conversation_targeted
        and image_review_requested
        and not image_url
        and not has_gen_intent
        and not news_request
    ):
        ok, reason = can_reply(gid)
        if not ok:
            logger.info(f"群 {gid} 图片请求被风控跳过: {reason}")
            return
        fallback = (
            "图呢？我这边没拿到。重新发图，或者引用那张图再叫我，别让我闭眼硬编。"
            if FEATURES.vision
            else "看图功能现在没开，我不能装作看见了。"
        )
        await _send_segments(bot, event, fallback, at_me=True, sender_uid=uid)
        logger.info(f"群 {gid} 图片请求缺少可访问图片，已明确提示")
        return

    if FEATURES.vision and conversation_targeted and image_url and not has_gen_intent and not news_request:
        ok, reason = can_reply(gid)
        if not ok:
            logger.info(f"群 {gid} 看图被风控跳过: {reason}")
            return
        _fire_read_receipt(bot, event.message_id)
        vision_urls = _extract_image_urls(event) or context_image_urls or [image_url]
        reply_raw = await vision.describe_many(
            vision_urls,
            text,
            PERSONALITY,
            group_id=gid,
        )
        reply = output_filter.clean(reply_raw or "")
        if reply:
            await _send_segments(bot, event, reply, at_me=True, sender_uid=uid)
            return
        fallback = "图我拿到了，但视觉模型这次没看成。你重发一次，别逼我瞎编。"
        await _send_segments(bot, event, fallback, at_me=True, sender_uid=uid)
        logger.info(f"群 {gid} 看图无返回或被过滤，已停止文字模型猜图")
        return
    elif FEATURES.image_generation and conversation_targeted and image_url and has_gen_intent:
        logger.info(f"群 {gid} @ + 图 + 生成意图, 跳过 vision, 让 agent 用 image2 改图")

    # Safety and explicit social boundaries are deterministic and return before
    # volunteer selection, memory lookup, prompt construction, or any model call.
    explicit_target_ids = set(perception.explicit_at_ids)
    # OneBot plaintext omits @ segments. Add a routing-only marker so an action
    # such as "禁言 @某人 十分钟" still has an explicit grounded target.
    routing_text = f"{text} @群友" if explicit_target_ids else text
    decision = classify_chat(
        routing_text,
        at_me=conversation_targeted,
        group_tools_enabled=FEATURES.group_tools,
    )
    news_tools: list[dict] = []
    if news_request:
        # Requests for current facts cannot use the ordinary model's recollection.
        # This route exposes search alone, never management or messaging actions.
        if not conversation_targeted:
            return
        if FEATURES.group_tools:
            news_tools = [
                item for item in agent_tools.get_tools_schema() if item["function"]["name"] == "web_search"
            ]
        if news_tools:
            decision = ChatDecision(ChatMode.TOOL, "news_requires_sources", tool_intent=True)
    # 4) 复读机跟风（深夜静默窗口内不跟风）
    if (
        FEATURES.passive_chat
        and not conversation_targeted
        and text
        and len(text) <= 120
        and _detect_repeat(gid, text)
        and not is_quiet_hours()
    ):
        roll = random.random()
        logger.info(f"群 {gid} 复读检测命中 text={text!r} roll={roll:.2f} 阈值={REPEAT_FOLLOW_PROB}")
        if roll < REPEAT_FOLLOW_PROB:
            if SETTINGS.community.features.enabled and not _is_direct_call_text(text):
                action = await community_plugin.claim_passive_social_action(
                    gid,
                    uid,
                    reactions_enabled=False,
                    proactive_text_enabled=True,
                )
                if action.value != "text":
                    return
            ok, reason = can_reply(gid)
            if ok:
                chat_reply.update_context(thread_id=conversation.current_thread_id(gid, uid), mode="repeat")
                _record_user_dialogue(gid, uid, text, source_message_id=int(event.message_id))
                await asyncio.sleep(random.uniform(0.3, 1.0))
                state.last_echoed[gid] = text
                _fire_read_receipt(bot, event.message_id)
                receipt = await _send_segments(
                    bot,
                    event,
                    text,
                    at_me=False,
                    sender_uid=uid,
                    delivery_mode="direct",
                    source="chat.repeat_follow",
                )
                logger.info(f"群 {gid} 复读跟风 status={receipt.status} mid={receipt.message_id}")
                return
            else:
                logger.info(f"群 {gid} 复读机跟风被风控跳过: {reason}")
                return

    # 5) 决策是否要开口
    if not _should_speak(text, conversation_targeted):
        return

    # 6) 被动社交动作：显式叫名字不属于主动打扰；其余路径统一尊重
    # 社区隐私和群级冷却。反应失败时可以继续退回短文本。
    passive_action = "text"
    emoji_id = None
    direct_call = _is_direct_call_text(text)
    if not conversation_targeted:
        emoji_id = pick_emoji(text) if FEATURES.message_reactions else None
        reaction_candidate = bool(emoji_id and random.random() < REACT_INSTEAD_OF_REPLY_PROB)
        if SETTINGS.community.features.enabled and not direct_call:
            action = await community_plugin.claim_passive_social_action(
                gid,
                uid,
                reactions_enabled=reaction_candidate,
                proactive_text_enabled=True,
                serious=decision.mode is not ChatMode.CASUAL,
            )
            passive_action = action.value
            if passive_action == "silent":
                return
        elif reaction_candidate:
            passive_action = "reaction"

    if passive_action == "reaction" and emoji_id:
        ok, reason = can_reply(gid)
        if not ok:
            logger.info(f"群 {gid} 跳过表情回应: {reason}")
            return
        success = await try_react(bot, event.message_id, emoji_id)
        if success:
            record_speaker(gid, is_self=True)
            logger.info(f"群 {gid} 表情回应 mid={event.message_id} eid={emoji_id}")
            return

    # 6.5) 软审核熔断：本群最近 5 分钟被上游拒了 ≥3 次时，主动插话直接放弃
    #     用户 @ 仍走原路径（fallback 文案兜底）；只省掉"没人叫还硬要说"那种白调用
    if not conversation_targeted and should_skip_volunteer(gid):
        logger.info(f"群 {gid} 软审核熔断中（最近5分钟≥3次拒绝），跳过本次主动插话")
        return

    # 7) 普通文字路径风控；视觉路径在上方处理后已经直接返回。
    ok, reason = can_reply(gid)
    if not ok:
        logger.info(f"群 {gid} 跳过回复: {reason}")
        return

    # A voluntarily selected ambient reply starts a dialogue only now; ignored
    # ambient chatter never contaminates private model history.
    if not perception.conversational:
        _record_user_dialogue(gid, uid, text, source_message_id=int(event.message_id))

    chat_reply.update_context(mode=decision.mode.value)
    if news_request and not news_tools:
        chat_reply.update_context(guard_reason="news_search_unavailable")
        await _send_segments(
            bot,
            event,
            chat_grounding.NEWS_UNVERIFIED_REPLY,
            at_me=True,
            sender_uid=uid,
        )
        return

    # 8) 思考延迟
    await asyncio.sleep(random.uniform(0.5, 1.5))

    # 9) Deterministic decision → immutable request/output policy → deduplicated prompt.
    policy = policy_for_decision(decision)
    # Long-term archives are consulted only when the member asks to recall them.
    policy = replace(policy, include_long_memory=_references_old_context(text))

    recalled: list[dict] = []
    if policy.include_long_memory:
        try:
            recalled = await db.search_relevant(gid, text, limit=3)
        except Exception as exc:
            logger.warning(f"群 {gid} 长记忆检索异常: {type(exc).__name__}")
        if recalled:
            logger.info(f"群 {gid} 长记忆召回 count={len(recalled)} mode={decision.mode.value}")

    relationship_hint = await db.relationship_hint(gid, uid, nick)
    if not relationship_hint:
        relationship_hint = profile.build_relationship_hint(gid, uid, nick)
    member_memory_block = await member_memory.recall_block(gid, uid) if FEATURES.memory else ""
    group_memory_block = await member_memory.recall_group_block(gid) if SETTINGS.features.group_memory else ""
    messages = build_chat_messages(
        personality=PERSONALITY,
        policy=policy,
        gid=gid,
        uid=uid,
        nick=nick,
        current_text=text,
        history=list(state.dialogue_history[(gid, uid)]),
        group_recent=list(state.group_recent[gid]),
        relationship_hint=relationship_hint,
        member_memory_block=member_memory_block,
        group_memory_block=group_memory_block,
        mood_hint=mood.mood_prompt_suffix(),
        runtime_facts=_runtime_facts_block(gid),
        moderation_facts=[],
        long_memory=recalled,
        passive_interjection=not conversation_targeted,
        thread_id=chat_reply.reply_context.get().thread_id,
        scene_after=state.dialogue_scene_after.get((gid, uid), 0),
        reply_target={
            "content": perception.reply_content,
            "nick": perception.reply_nick,
            "user_id": perception.reply_user_id,
        }
        if perception.reply_content
        else None,
    )
    if news_reference_hint:
        # A frozen edition identifies the subject; only this turn's search can
        # establish whether the story is true or has newer developments.
        messages[-1]["content"] += news_reference_hint
    logger.info(
        f"群 {gid} chat_policy mode={decision.mode.value} reason={decision.reason} "
        f"profile={policy.profile} thinking={policy.thinking} history={policy.history_messages} "
        f"long_memory={bool(recalled)} tools={policy.use_tools} addressing={perception.addressing.value}"
    )

    # 10) Agent is now reachable only from an explicit tool intent.
    tool_calls_done: list[dict] = []
    if policy.use_tools:
        # 收集用户附的图(可多张), 作为 reference 喂给 generate_image_in_chat / set_group_avatar
        # Reference images are passed to the configured /v1/images/edits-compatible endpoint.
        # 当前消息附的图优先; 没有则用上下文联锁找回来的图(回复引用 / 最近一张)当 reference
        reference_image_urls = _extract_image_urls(event) or context_image_urls
        if reference_image_urls:
            # 告诉 GPT 用户附了图, 生图工具会自动 include 它们作为参考, GPT 不用解释图内容
            if messages and messages[-1].get("role") == "user":
                messages[-1]["content"] += (
                    f"\n[用户附带了 {len(reference_image_urls)} 张图; "
                    f"生图工具会自动用它们作为 reference, 你直接调 generate_image_in_chat 就行, "
                    f"visual_prompt 写'用户的要求'即可, 不用复述图内容]"
                )
            logger.info(f"群 {gid} agent 路径检测到 {len(reference_image_urls)} 张附图")
        participants_block = _build_participants_block(gid, uid, nick, int(bot.self_id))
        # 当前消息中被 @ 的人（除了机器人自己），让 LLM 知道要评价谁
        at_targets = [
            s.data["qq"]
            for s in event.message
            if s.type == "at"
            and str(s.data.get("qq", "")).isdigit()
            and int(s.data["qq"]) != int(bot.self_id)
        ]
        at_block = ""
        if at_targets:
            # 获取 @ 目标的昵称，让 LLM 知道是谁
            at_lines = []
            for at_qq in at_targets:
                try:
                    member = await bot.get_group_member_info(group_id=gid, user_id=at_qq, no_cache=True)
                    name = (member or {}).get("card", "") or (member or {}).get("nickname", "") or str(at_qq)
                    at_lines.append(f"- {name} (QQ {at_qq})")
                except Exception:
                    at_lines.append(f"- QQ {at_qq}")
            at_block = "\n[本条消息中还 @ 了以下群友]:\n" + "\n".join(at_lines)
        messages[0]["content"] += AGENT_TOOLS_HINT + at_block + participants_block
        if news_request:
            messages[0]["content"] += chat_grounding.NEWS_EVIDENCE_HINT
        handlers = agent_tools.make_handlers(
            bot,
            gid,
            int(bot.self_id),
            last_at_me_uid=uid,
            reference_image_urls=reference_image_urls,
            request_text=text,
            explicit_target_ids=explicit_target_ids,
            source_message_id=int(event.message_id),
        )
        if news_request:
            handlers = {"web_search": handlers["web_search"]}
        # UX: agent 路径起手立刻贴个 emoji 让用户知道"看见了",
        # Slow tools receive an optional reaction so supported clients show immediate feedback.
        _fire_read_receipt(bot, event.message_id)
        reply_raw, tool_calls_done = await chat_with_tools(
            messages,
            news_tools if news_request else agent_tools.get_tools_schema(),
            handlers,
            profile=policy.profile,
            group_id=gid,
            max_tokens=policy.max_tokens,
            temperature=policy.temperature,
            thinking=policy.thinking,
            reasoning_effort=policy.reasoning_effort,
            require_initial_tool_call=decision.tool_intent,
            route_mode=decision.mode.value,
            request_timeout_seconds=policy.request_timeout_seconds,
            max_provider_fallbacks=policy.max_provider_fallbacks,
            max_keys_per_provider=policy.max_keys_per_provider,
            provider_retries=policy.provider_retries,
        )
        if tool_calls_done:
            logger.info(
                f"群 {gid} agent 执行 {len(tool_calls_done)} 个工具: {[t['name'] for t in tool_calls_done]}"
            )
        # Explicit action requests must never fall through to a normal model that could
        # claim an operation succeeded without a handler result.
        if not reply_raw:
            logger.info(f"群 {gid} agent 失败，使用不声明成功的故障 fallback")
            reply_raw = random.choice(
                [
                    "刚卡了下，操作没执行，你再发一次",
                    "这次没执行成功，稍后再试",
                    "工具没接住，这条没有执行",
                ]
            )
    else:
        # === Standard chat path; provider fallback is handled by ai_client. ===
        reply_raw = await chat_completion(
            messages,
            profile=policy.profile,
            group_id=gid,
            max_tokens=policy.max_tokens,
            temperature=policy.temperature,
            thinking=policy.thinking,
            reasoning_effort=policy.reasoning_effort,
            route_mode=decision.mode.value,
            request_timeout_seconds=policy.request_timeout_seconds,
            max_provider_fallbacks=policy.max_provider_fallbacks,
            max_keys_per_provider=policy.max_keys_per_provider,
            provider_retries=policy.provider_retries,
            continue_on_length=decision.mode is not ChatMode.CASUAL,
        )
    if not reply_raw:
        logger.warning(f"群 {gid} AI 无返回（含软审核），at_me={at_me}")
        # 被 @ 时给一句兜底，避免完全哑火。原 5 条全是"假装在夹话题"语气，但 24h
        # 日志 18 次软审核里 ~12 次是无害文本被误伤（"你好"也被拒）。混一半"bot
        # 自身故障"自嘲语气，让误伤场景不显得 bot 在审判用户
        if conversation_targeted:
            fallback = random.choice(
                [
                    "这话题不接，换一个。",
                    "这个不评价。",
                    "刚卡了，你再说一遍。",
                    "网络抖了下，重说。",
                    "刚走神了，你说啥？",
                    "没接住，再来一次。",
                ]
            )
            # 第 491 行的 can_reply 已为本条预订了配额槽（per-minute deque + daily 计数）
            # 之前这里再调一次 can_reply 会导致同一条消息双扣配额（AI 调用一次 + fallback 一次）
            # 走到 fallback 说明 AI 失败/被审核拒，回退路径不应再花钱
            await _send_segments(
                bot,
                event,
                fallback,
                at_me=True,
                sender_uid=uid,
                delivery_mode=policy.delivery_mode,
            )
        return

    # Ordinary banter is bounded; explicit detailed/code/tool output keeps its shape.
    reply = (
        output_filter.clean_casual(reply_raw, max_len=120)
        if decision.mode is ChatMode.CASUAL
        else output_filter.clean(reply_raw, max_len=policy.max_chars)
    )
    if not reply:
        logger.info(f"群 {gid} 输出被过滤（黑名单或清洗后为空）")
        return

    guarded = chat_grounding.guard_grounded_reply(
        reply,
        text,
        news_request=news_request,
        tool_calls=tool_calls_done,
    )
    reply = conversation.guard_action_claim(guarded.text, tool_calls_done, current_text=text)
    chat_reply.update_context(
        guard_reason=guarded.reason or ("unsupported_action" if reply != guarded.text else ""),
    )

    # Repetition means the same speaker's active conversation, not another member
    # coincidentally getting a similar joke elsewhere in the group.
    recent_replies = [
        str(turn["content"]) for turn in state.dialogue_history[(gid, uid)] if turn.get("role") == "assistant"
    ][-2:]
    if (
        decision.mode is ChatMode.CASUAL
        and recent_replies
        and len(reply) >= 16
        and output_filter.is_near_duplicate(reply, recent_replies)
    ):
        chat_reply.update_context(guard_reason="repeated_reply")
        if not conversation_targeted:
            return
        reply = "这句刚才绕重复了。你想让我接哪一点？"

    # Short-term memory is updated by the receipt-aware send helper after delivery.

    # 13) 普通文字路径已读表情；视觉路径在上方处理后已经直接返回。
    _fire_read_receipt(bot, event.message_id)

    # 14) 打字延迟
    await asyncio.sleep(min(len(reply) * 0.04, 1.2))

    # 15) 发送（可能分段）
    await _send_segments(
        bot,
        event,
        reply,
        at_me=conversation_targeted,
        sender_uid=uid,
        delivery_mode=policy.delivery_mode,
    )
