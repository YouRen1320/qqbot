"""Thin NoneBot adapter for Release 2-4 community commands."""

from __future__ import annotations

import asyncio
import base64
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message, MessageSegment
from nonebot.log import logger

from ..community import (
    get_achievement_service,
    get_affinity_service,
    get_birthdays_service,
    get_capsule_service,
    get_collection_service,
    get_domain_event_service,
    get_encounter_service,
    get_event_service,
    get_extended_repository,
    get_fate_test_service,
    get_game_service,
    get_genshin_account_service,
    get_genshin_quiz_service,
    get_husbando_service,
    get_knowledge_service,
    get_media_action_service,
    get_pet_service,
    get_poll_service,
    get_popularity_cup_service,
    get_privacy_service,
    get_waifu_service,
)
from ..community.affinity import level_name
from ..community.capsules import parse_delivery_time
from ..community.config import get_community_settings
from ..community.events import parse_local_datetime
from ..community.genshin_accounts import ACCOUNT_HELP, AccountReply
from ..community.genshin_client import GenshinError
from ..community.husbando import first_draw_card as husbando_first_draw_card
from ..community.husbando import repeat_draw_line as husbando_repeat_draw_line
from ..community.media_archive import archive_capsule_image, delete_archived_media
from ..community.models import (
    CardSection,
    CommunityCard,
    GameSession,
    GroupPetState,
    GroupSeason,
    KnowledgeItem,
    PollSummary,
    TimeCapsule,
)
from ..community.rendering import render_card_text
from ..community.waifu import first_draw_card, repeat_draw_line
from ..config import get_settings
from ..profile_loader import PROFILE
from . import outbound
from .ad_guard import check_ad
from .blacklist import is_blacklisted
from .community_sources import resolve_highlight_source
from .delivery import build_safe_message, send_community_card
from .genshin_cards import genshin_card_text, render_genshin_card
from .media_context import extract_image_urls, extract_reply_image_urls
from .waifu_media import has_cached_image, load_character_image

_SETTINGS = get_community_settings()
_APP_SETTINGS = get_settings()
_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)


def _parse_poll_event_time(label: str) -> float:
    value = " ".join((label or "").split()).strip()
    match = re.fullmatch(r"(\d{4}-\d{1,2}-\d{1,2}) (\d{1,2}:\d{2})", value)
    if not match:
        raise ValueError("活动时间选项应为 YYYY-MM-DD HH:MM")
    return parse_local_datetime(match.group(1), match.group(2), _SETTINGS.timezone)


def _is_configured_admin(event: GroupMessageEvent) -> bool:
    return bool(_APP_SETTINGS.admin_qq and int(event.user_id) == _APP_SETTINGS.admin_qq)


def _is_operator(event: GroupMessageEvent) -> bool:
    return _is_configured_admin(event) or str(getattr(event.sender, "role", "")).lower() in {"owner", "admin"}


async def _send_text(bot: Bot, event: GroupMessageEvent, text: str) -> None:
    await outbound.send_event(
        bot, event, build_safe_message(text), source="community.extended_command_reply"
    )


def _select_voice_character(payload: Any, requested: str) -> str:
    """Resolve a configured character name/id against NapCat's per-group catalog."""
    sections = payload.get("data", payload) if isinstance(payload, dict) else payload
    characters: list[dict] = []
    if isinstance(sections, list):
        for section in sections:
            if not isinstance(section, dict):
                continue
            nested = section.get("characters")
            if isinstance(nested, list):
                characters.extend(item for item in nested if isinstance(item, dict))

    value = (requested or "").strip()
    for character in characters:
        character_id = str(character.get("character_id") or "").strip()
        character_name = str(character.get("character_name") or "").strip()
        if value and value.casefold() in {character_id.casefold(), character_name.casefold()}:
            return character_id
    if characters:
        first_id = str(characters[0].get("character_id") or "").strip()
        if first_id:
            return first_id
    # NapCat's documented example uses ai_char_1; the former literal "default"
    # is not a valid character identifier and caused 30 internal retries.
    return value if value and value.casefold() != "default" else "ai_char_1"


async def _resolve_voice_character(bot: Bot, group_id: int, requested: str) -> str:
    """Fetch the live group catalog so user-facing names map to valid character IDs."""
    try:
        payload = await bot.call_api("get_ai_characters", group_id=group_id)
    except Exception as exc:
        logger.info(f"community voice character lookup failed error={type(exc).__name__}")
        payload = []
    return _select_voice_character(payload, requested)


def _feature_enabled(namespace: str) -> bool:
    mapping = {
        "poll": "polls",
        "achievement": "achievements",
        "pet": "group_pet",
        "knowledge": "knowledge_base",
        "capsule": "time_capsules",
        "game": "mini_games",
        "waifu": "daily_waifu",
        "husbando": "daily_husbando",
        "affinity": "affinity",
        "popularity_cup": "popularity_cup",
        "collection": "collection_book",
        "birthdays": "birthdays",
        "fate_test": "fate_test",
        "encounters": "encounters",
        "genshin_quiz": "genshin_quiz",
        "genshin_account": "genshin_account",
        "meme": "meme_workshop",
        "voice": "voice_persona",
    }
    key = mapping.get(namespace)
    return bool(key and getattr(_SETTINGS.features, key))


def _poll_card(summary: PollSummary) -> CommunityCard:
    status = {"draft": "草稿", "open": "投票中", "closed": "已结束", "cancelled": "已取消"}.get(
        summary.poll.status, summary.poll.status
    )
    option_lines = tuple(
        f"{option.option_key}. {option.label} — {summary.counts.get(option.option_key, 0)}"
        for option in summary.options
    )
    footer = f"状态：{status} · 参与 {summary.voter_count} 人"
    if summary.poll.status == "open":
        footer += f" · 截止 {datetime.fromtimestamp(summary.poll.closes_at, ZoneInfo(_SETTINGS.timezone)).strftime('%m-%d %H:%M')}"
    elif summary.poll.status == "closed":
        winner = str(summary.poll.result.get("winner", ""))
        label = next((item.label for item in summary.options if item.option_key == winner), "无")
        footer += f" · 结果：{label}"
    return CommunityCard(
        title=f"投票 #{summary.poll.id} · {summary.poll.title}",
        subtitle=summary.poll.description,
        sections=(CardSection("选项", option_lines),),
        footer=footer,
    )


def _achievement_card(rows: list[dict[str, Any]]) -> CommunityCard:
    awarded = [row for row in rows if row["awarded"]]
    progress = [row for row in rows if not row["awarded"] and row["progress"] > 0]
    lines = tuple(
        f"{'★' if row['equipped'] else '✓'} {row['icon']} {row['name']}（{row['code']}）" for row in awarded
    ) or ("还没有获得成就。",)
    progress_lines = tuple(f"{row['name']}：{row['progress']}/{row['threshold']}" for row in progress[:8])
    sections = [CardSection("已获得", lines)]
    if progress_lines:
        sections.append(CardSection("进行中", progress_lines))
    return CommunityCard(
        "我的成就", sections=tuple(sections), footer="使用“/成就 佩戴 code”展示一个已获得称号。"
    )


def _pet_card(state: GroupPetState, season: GroupSeason | None) -> CommunityCard:
    season_text = (
        f"{season.name}（{datetime.fromtimestamp(season.ends_at, ZoneInfo(_SETTINGS.timezone)).strftime('%m-%d')}结束）"
        if season
        else "暂无进行中的赛季"
    )
    return CommunityCard(
        title=f"{PROFILE.community.pet_name}共同养成",
        sections=(
            CardSection(
                "状态",
                (
                    f"等级：Lv.{state.level}",
                    f"经验：{state.xp}",
                    f"心情：{state.mood}",
                    f"体力：{state.energy}/100",
                    f"亲密度：{state.intimacy}",
                    f"主题：{state.theme or '默认'}",
                ),
            ),
            CardSection("赛季", (season_text,)),
            CardSection("已解锁", state.unlocked or ("暂无",)),
        ),
        footer=(
            f"经验来自活动、{PROFILE.community.highlight_title}、资料、投票和小游戏，不可充值、交易或兑换。"
        ),
    )


def _knowledge_card(item: KnowledgeItem) -> CommunityCard:
    source = item.source_url or item.file_name or "群聊消息"
    return CommunityCard(
        title=f"资料 #{item.id} · {item.title}",
        sections=(
            CardSection("摘要", (item.summary or item.content[:500] or "无文字摘要",)),
            CardSection(
                "信息",
                (f"类型：{item.item_type}", f"标签：{', '.join(item.tags) or '无'}", f"来源：{source[:200]}"),
            ),
        ),
        footer="资料仅保存审核后的文本、链接或文件元数据，不会执行上传的文件。",
    )


def _capsule_card(items: list[TimeCapsule]) -> CommunityCard:
    lines = tuple(
        f"#{item.id} · {datetime.fromtimestamp(item.deliver_at, ZoneInfo(_SETTINGS.timezone)).strftime('%Y-%m-%d %H:%M')} · {item.content_text[:40]}"
        for item in items
    ) or ("没有待发送的提醒。",)
    return CommunityCard(
        "我的提醒", sections=(CardSection("待发送", lines),), footer="使用“/提醒 取消 ID”取消。"
    )


def _game_status_text(session: GameSession | None, players: list) -> str:
    if session is None:
        return "当前没有进行中的小游戏。"
    if session.game_type == "quote_quiz":
        question = dict(session.state.get("question") or {})
        options = "\n".join(f"{item.get('key')}. {item.get('nick')}" for item in question.get("options", []))
        return f"【猜谁说的】\n“{question.get('quote', '')}”\n{options}\n回复 A/B/C/D"
    lines = list(session.state.get("lines", []))
    return f"【故事接龙】{session.state.get('title', '')}\n已接 {len(lines)} 句，参与 {len(players)} 人。\n发送“接龙 你的句子”。"


async def _handle_poll(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    service = get_poll_service()
    gid, uid = int(event.group_id), int(event.user_id)
    if action == "invalid":
        await _send_text(bot, event, str(args.get("reason") or "投票命令格式不正确"))
        return
    if action == "list":
        polls = await service.list(gid, include_closed=True)
        lines = [f"#{item.id} [{item.status}] {item.title}" for item in polls[:20]]
        await _send_text(bot, event, "【本群投票】\n" + ("\n".join(lines) if lines else "暂无投票"))
        return
    poll_id = int(args.get("poll_id", 0) or 0)
    if action in {"create", "open", "close", "cancel"} and not _is_operator(event):
        await _send_text(bot, event, "创建和管理投票需要群主、群管理员或配置管理员。")
        return
    try:
        if action == "create":
            options = list(args.get("options") or [])
            action_type = str(args.get("action_type", ""))
            action_payload = dict(args.get("action_payload") or {})
            if action_type == "select_event_time":
                event_id = int(action_payload.get("event_id", 0) or 0)
                event = await get_event_service().require_event(gid, event_id)
                if event.status not in {"draft", "open", "closed"}:
                    raise ValueError("该活动当前不能通过投票改时间")
                parsed_times: dict[str, float] = {}
                for index, label in enumerate(options):
                    parsed_times[chr(ord("A") + index)] = _parse_poll_event_time(label)
                action_payload["option_times"] = parsed_times
            poll = await service.create(
                gid,
                uid,
                title=str(args.get("title", "")),
                options=options,
                poll_type=str(args.get("poll_type", "single")),
                duration_minutes=int(args.get("duration_minutes", 0) or 0) or None,
                anonymous_display=bool(args.get("anonymous_display", True)),
                min_voters=int(args.get("min_voters", 1) or 1),
                pass_ratio=args.get("pass_ratio"),
                action_type=action_type,
                action_payload=action_payload,
            )
            summary = await service.summary(gid, poll.id, viewer_user_id=uid)
            await send_community_card(bot, event, _poll_card(summary), sender_uid=uid)
            await _send_text(bot, event, f"投票草稿已创建，确认后发送“/投票 开放 {poll.id}”。")
            return
        if action == "open":
            await service.open(gid, uid, poll_id)
        elif action == "vote":
            await service.vote(gid, uid, poll_id, choices=args.get("choices") or [])
        elif action == "vote_ranked":
            await service.vote(gid, uid, poll_id, ranking=args.get("ranking") or [])
        elif action == "unvote":
            if not await service.remove_vote(gid, uid, poll_id):
                raise ValueError("没有可撤销的投票")
        elif action == "close":
            await service.close(gid, uid, poll_id, force=True)
        elif action == "cancel":
            if not await service.cancel(gid, uid, poll_id):
                raise ValueError("投票不存在或已经结束")
        if action in {"detail", "open", "vote", "vote_ranked", "unvote", "close"}:
            await send_community_card(
                bot,
                event,
                _poll_card(await service.summary(gid, poll_id, viewer_user_id=uid)),
                sender_uid=uid,
            )
        elif action == "cancel":
            await _send_text(bot, event, "投票已取消。")
    except (ValueError, PermissionError) as exc:
        await _send_text(bot, event, str(exc))


async def _handle_achievement(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    service = get_achievement_service()
    privacy = get_privacy_service()
    events = get_domain_event_service()
    gid, uid = int(event.group_id), int(event.user_id)
    try:
        if action == "mine":
            await send_community_card(
                bot, event, _achievement_card(await service.list_user(gid, uid)), sender_uid=uid
            )
        elif action == "view":
            target = int(args.get("user_id", 0) or 0)
            if target <= 0:
                raise ValueError("QQ 号不正确")
            if target != uid:
                if not _SETTINGS.achievement_public_by_default:
                    raise PermissionError("本群未开启公开成就卡")
                if not await privacy.can_show_profile_card(gid, target):
                    raise PermissionError("对方关闭了公开个人角色卡或统计")
            await send_community_card(
                bot,
                event,
                _achievement_card(await service.list_user(gid, target)),
                sender_uid=uid,
            )
        elif action == "equip":
            await service.equip(gid, uid, str(args.get("code", "")))
            await _send_text(bot, event, "成就称号已佩戴。")
        elif action == "unequip":
            await service.equip(gid, uid, "")
            await _send_text(bot, event, "已取消佩戴成就称号。")
        elif action in {"confirm_helpful", "confirm_newcomer"}:
            if not _is_operator(event):
                raise PermissionError("确认群贡献需要管理员权限")
            target = int(args.get("user_id", 0) or 0)
            if target <= 0:
                raise ValueError("QQ 号不正确")
            event_type = "helpful_answer.confirmed" if action == "confirm_helpful" else "newcomer.helped"
            await events.emit(
                event_type,
                gid,
                target,
                object_type="community_user",
                object_id=str(target),
                source_id=f"confirmed:{uid}:{int(datetime.now().timestamp())}",
                payload={"confirmed_by": uid},
            )
            await _send_text(bot, event, "群贡献已确认。")
    except (ValueError, PermissionError) as exc:
        await _send_text(bot, event, str(exc))


async def _handle_pet(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    service = get_pet_service()
    gid, uid = int(event.group_id), int(event.user_id)
    try:
        if action in {"status", "season_status"}:
            state, season = await service.status(gid)
            await send_community_card(bot, event, _pet_card(state, season), sender_uid=uid)
        elif action == "feed":
            state = await service.feed(gid, uid)
            await _send_text(bot, event, f"喂好了，小火猴体力现在是 {state.energy}。")
        elif action == "play":
            state = await service.play(gid, uid)
            await _send_text(bot, event, f"玩了一会儿，亲密度变成 {state.intimacy}。")
        elif action == "season_create":
            if not _is_operator(event):
                raise PermissionError("创建赛季需要管理员权限")
            season = await service.create_season(
                gid,
                uid,
                name=str(args.get("name", "")),
                days=int(args.get("days", 0) or 0) or None,
            )
            await _send_text(bot, event, f"赛季 #{season.season_no} 已创建：{season.name}")
        elif action == "season_list":
            seasons = await service.list_seasons(gid)
            lines = [f"#{item.id} 第{item.season_no}季 [{item.status}] {item.name}" for item in seasons]
            await _send_text(bot, event, "【小火猴赛季】\n" + ("\n".join(lines) if lines else "暂无赛季"))
        elif action in {"season_start", "season_end", "season_cancel"}:
            if not _is_operator(event):
                raise PermissionError("管理赛季需要管理员权限")
            season_id = int(args.get("season_id", 0) or 0)
            if action == "season_start":
                season = await service.start_season(gid, season_id, actor_user_id=uid)
                text = f"赛季已开始：{season.name}"
            elif action == "season_end":
                season = await service.end_season(gid, season_id, actor_user_id=uid)
                text = f"赛季已结束：{season.name}"
            else:
                season = await service.cancel_season(gid, season_id, actor_user_id=uid)
                text = f"赛季已取消：{season.name}"
            await _send_text(bot, event, text)
        elif action == "story_poll":
            if not _is_operator(event):
                raise PermissionError("创建剧情投票需要管理员权限")
            _state, season = await service.status(gid)
            if season is None:
                raise ValueError("当前没有进行中的小火猴赛季")
            poll = await get_poll_service().create(
                gid,
                uid,
                title=str(args.get("title", "")),
                options=list(args.get("options") or []),
                poll_type="single",
                action_type="select_pet_story_choice",
                action_payload={"season_id": season.id},
            )
            await get_poll_service().open(gid, uid, poll.id)
            summary = await get_poll_service().summary(gid, poll.id, viewer_user_id=uid)
            await send_community_card(bot, event, _poll_card(summary), sender_uid=uid)
    except (ValueError, PermissionError) as exc:
        await _send_text(bot, event, str(exc))


async def _handle_knowledge(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    service = get_knowledge_service()
    gid, uid = int(event.group_id), int(event.user_id)
    try:
        if action == "collect":
            source = await resolve_highlight_source(bot, event)
            if source is None:
                raise ValueError("请回复一条文字、链接、代码、图片或文件消息后再收录")
            if source.user_id != uid and not await get_privacy_service().can_quote_publicly(
                gid, source.user_id
            ):
                raise PermissionError("原消息发送者关闭了公开引用")
            combined = source.text
            if is_blacklisted(combined)[0] or check_ad(combined)[0]:
                raise ValueError("这条内容不适合进入资料库")
            url_match = _URL_RE.search(combined)
            item = await service.create(
                gid,
                uid,
                source_message_id=source.message_id,
                text=source.text,
                title=str(args.get("title", "")),
                summary=source.media_summary,
                source_url=(url_match.group(0) if url_match else source.media_url),
                file_name=source.file_name,
                mime_type=(source.mime_type or ("image/unknown" if source.media_kind == "image" else "")),
                file_size=source.file_size,
                tags=list(args.get("tags") or []),
                reviewed=True,
            )
            await send_community_card(bot, event, _knowledge_card(item), sender_uid=uid)
            return
        if action == "list":
            items = await service.list(gid)
            lines = [f"#{item.id} [{item.item_type}] {item.title}" for item in items]
            await _send_text(bot, event, "【资料库】\n" + ("\n".join(lines) if lines else "暂无资料"))
        elif action == "search":
            items = await service.search(gid, str(args.get("query", "")))
            lines = [f"#{item.id} {item.title} — {(item.summary or item.content)[:80]}" for item in items]
            await _send_text(
                bot, event, "【资料搜索】\n" + ("\n".join(lines) if lines else "没有找到相关资料")
            )
        elif action == "detail":
            item = await service.get(gid, int(args.get("item_id", 0)))
            if item is None:
                raise ValueError("资料不存在")
            await send_community_card(bot, event, _knowledge_card(item), sender_uid=uid)
        elif action == "remove":
            changed = await service.remove(
                gid, uid, int(args.get("item_id", 0)), is_admin=_is_operator(event)
            )
            await _send_text(bot, event, "资料已移除。" if changed else "资料不存在。")
        elif action == "tags":
            item = await service.set_tags(
                gid,
                uid,
                int(args.get("item_id", 0)),
                list(args.get("tags") or []),
                is_admin=_is_operator(event),
            )
            await send_community_card(bot, event, _knowledge_card(item), sender_uid=uid)
    except (ValueError, PermissionError) as exc:
        await _send_text(bot, event, str(exc))


async def _handle_capsule(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    service = get_capsule_service()
    gid, uid = int(event.group_id), int(event.user_id)
    try:
        if action == "list":
            await send_community_card(bot, event, _capsule_card(await service.list(gid, uid)), sender_uid=uid)
        elif action == "create":
            target_type = str(args.get("target_type", "user"))
            if target_type == "group" and not _is_operator(event):
                raise PermissionError("只有管理员可以创建全群时间胶囊")
            content = str(args.get("content", ""))
            if is_blacklisted(content)[0] or check_ad(content)[0]:
                raise ValueError("提醒内容不适合发送")
            deliver_at = parse_delivery_time(str(args.get("time_text", "")), timezone=_SETTINGS.timezone)
            urls = extract_image_urls(event) or await extract_reply_image_urls(bot, event)
            media_ref = ""
            media_omitted = bool(urls) and not _SETTINGS.time_capsule_media_archive
            if urls and _SETTINGS.time_capsule_media_archive:
                from .image_moderation import review_image_url_for_storage

                reviewed = await review_image_url_for_storage(urls[0], gid)
                if reviewed is None:
                    raise ValueError("附带图片未通过存储审核，提醒没有创建")
                media_ref = archive_capsule_image(
                    reviewed.data,
                    reviewed.mime_type,
                    group_id=gid,
                    enabled=True,
                    max_mb=_SETTINGS.time_capsule_media_max_mb,
                    data_root=Path(_APP_SETTINGS.db_path).parent,
                )
            try:
                capsule = await service.create(
                    gid,
                    uid,
                    target_type=target_type,
                    target_user_id=0 if target_type == "group" else uid,
                    content_text=content,
                    deliver_at=deliver_at,
                    media_ref=media_ref,
                )
            except Exception:
                if media_ref:
                    delete_archived_media(
                        media_ref,
                        data_root=Path(_APP_SETTINGS.db_path).parent,
                        scopes=("capsules",),
                    )
                raise
            suffix = "（媒体归档未开启，已只保存文字）" if media_omitted else ""
            await _send_text(
                bot,
                event,
                f"提醒 #{capsule.id} 已设置：{datetime.fromtimestamp(deliver_at, ZoneInfo(_SETTINGS.timezone)).strftime('%Y-%m-%d %H:%M')}。{suffix}",
            )
        elif action == "cancel":
            await service.cancel(gid, uid, int(args.get("capsule_id", 0)), is_admin=_is_operator(event))
            await _send_text(bot, event, "提醒已取消。")
    except (ValueError, PermissionError) as exc:
        await _send_text(bot, event, str(exc))


def _story_text(session: GameSession) -> str:
    lines = list(session.state.get("lines", []))
    return "\n".join(
        str(item.get("text", "")).strip()
        for item in lines
        if isinstance(item, dict) and str(item.get("text", "")).strip()
    )[:6000]


def _quote_result_text(session: GameSession) -> str:
    question = dict(session.state.get("question") or {})
    correct_key = str(question.get("correct_key", ""))
    correct_option = next(
        (
            item
            for item in question.get("options", [])
            if isinstance(item, dict) and str(item.get("key", "")) == correct_key
        ),
        {},
    )
    correct_users = list(session.state.get("correct_users", []))
    return (
        f"【猜谁说的·揭晓】答案：{correct_key or '?'}。"
        f"{correct_option.get('nick', '群友')}\n答对人数：{len(correct_users)}"
    )


async def _summarize_story(session: GameSession, *, group_id: int) -> str:
    existing = " ".join(str(session.state.get("summary", "")).split()).strip()
    if existing:
        return existing
    story = _story_text(session)
    if not story:
        raise ValueError("这次故事接龙还没有内容")
    from .ai_client import chat_completion
    from .output_filter import clean

    messages = [
        {
            "role": "system",
            "content": (
                "把下面的群聊虚构故事整理成一篇连贯的短篇梗概。只使用给出的故事内容，"
                "不要当成真实事件，不补充现实身份，不评价参与者。输出纯文本，最多800字。"
            ),
        },
        {
            "role": "user",
            "content": f"标题：{session.state.get('title', '群聊故事')}\n故事：\n{story}",
        },
    ]
    raw = await chat_completion(
        messages,
        profile="default",
        group_id=group_id,
        max_tokens=900,
        temperature=0.7,
        thinking="disabled",
    )
    summary = clean(raw or "")
    if not summary:
        # The feature remains usable when the provider is unavailable.
        summary = story[:1600]
    return summary[:2000]


async def _send_story_cover(
    bot: Bot,
    event: GroupMessageEvent,
    session: GameSession,
    *,
    summary: str,
) -> None:
    if not _APP_SETTINGS.features.image_generation:
        raise ValueError("生图功能没有开启，暂时不能生成故事封面")
    from .image_gen import generate_b64

    title = " ".join(str(session.state.get("title", "群聊故事")).split())[:80]
    safe_summary = " ".join(summary.split())[:500]
    prompt = (
        "为一篇纯虚构的群聊故事制作横版插画封面。"
        f"标题意象：{title}。剧情意象：{safe_summary}。"
        "不绘制真实群友身份，不包含QQ号、聊天截图或可识别现实人物；"
        "画面有电影海报感，主体清晰，不要生成文字。"
    )
    b64, kind = await generate_b64(
        prompt,
        size="1536x1024",
        group_id=int(event.group_id),
        user_id=int(event.user_id),
    )
    if not b64:
        raise ValueError(f"封面生成失败：{kind}")
    await outbound.send_event(
        bot,
        event,
        MessageSegment.image("base64://" + b64),
        source="community.story_cover",
    )


async def _handle_game(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    service = get_game_service()
    gid, uid = int(event.group_id), int(event.user_id)
    nick = str(getattr(event.sender, "card", "") or getattr(event.sender, "nickname", "") or uid)
    try:
        if action == "quote_create":
            session = await service.create_quote_quiz(gid, uid, nick)
            current, players = await service.status(gid)
            await _send_text(bot, event, _game_status_text(current or session, players))
        elif action == "quote_answer":
            await service.answer_quote(gid, uid, nick, str(args.get("answer", "")))
            await _send_text(bot, event, "答案已提交，等揭晓。")
        elif action == "story_create":
            session = await service.create_story_chain(gid, uid, nick, title=str(args.get("title", "")))
            await _send_text(bot, event, _game_status_text(session, []))
        elif action == "story_line":
            text = str(args.get("text", ""))
            if is_blacklisted(text)[0] or check_ad(text)[0]:
                raise ValueError("这句不适合加入故事")
            session = await service.add_story_line(gid, uid, nick, text)
            await _send_text(bot, event, f"已接入第 {len(session.state.get('lines', []))} 句。")
        elif action == "status":
            session, players = await service.status(gid)
            await _send_text(bot, event, _game_status_text(session, players))
        elif action == "cancel":
            actor = 0 if _is_operator(event) else uid
            await service.cancel_current(gid, actor)
            await _send_text(bot, event, "小游戏已取消。")
        elif action == "finish":
            actor = 0 if _is_operator(event) else uid
            completed = await service.finish_current(gid, actor)
            if completed.game_type == "quote_quiz":
                await _send_text(bot, event, _quote_result_text(completed))
            else:
                summary = await _summarize_story(completed, group_id=gid)
                completed = await service.save_story_summary(gid, completed.id, summary)
                await _send_text(
                    bot,
                    event,
                    f"【故事接龙完成】{completed.state.get('title', '群聊故事')}\n{summary}",
                )
        elif action == "story_summary":
            session = await service.latest_story(gid)
            if session is None:
                raise ValueError("还没有已完成的故事接龙")
            summary = await _summarize_story(session, group_id=gid)
            session = await service.save_story_summary(gid, session.id, summary)
            await _send_text(
                bot,
                event,
                f"【故事总结】{session.state.get('title', '群聊故事')}\n{summary}",
            )
        elif action == "story_cover":
            session = await service.latest_story(gid)
            if session is None:
                raise ValueError("还没有已完成的故事接龙")
            summary = await _summarize_story(session, group_id=gid)
            if not session.state.get("summary"):
                session = await service.save_story_summary(gid, session.id, summary)
            await _send_story_cover(bot, event, session, summary=summary)
    except (ValueError, PermissionError) as exc:
        await _send_text(bot, event, str(exc))


async def _record_partner_draw(kind: str, gid: int, uid: int, draw) -> None:
    # Collection writes belong to the enabled user command, using the stored
    # winner even when concurrent draws picked different candidates.
    if not _feature_enabled("collection") or draw.character is None:
        return
    try:
        await get_collection_service().record_meet(
            kind, gid, uid, draw.result.character_id,
            f"theme:{draw.theme}" if draw.theme else "daily", now=time.time(),
        )
    except Exception as exc:
        logger.warning(f"collection record failed type={type(exc).__name__}")


async def _handle_husbando(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    del action
    service = get_husbando_service()
    gid, uid = int(event.group_id), int(event.user_id)
    # Keep a request token alive across the draw/collection awaits. Privacy clear
    # invalidates the old request before it can recreate derived affinity records.
    affinity_guard = get_affinity_service()._scope_guard(gid, uid) if _feature_enabled("affinity") else None
    try:
        draw = await service.draw(gid, uid, theme=str(args.get("theme", "")))
    except ValueError as exc:
        await _send_text(bot, event, str(exc))
        return
    await _record_partner_draw("husbando", gid, uid, draw)
    if not draw.first_today:
        await _send_text(bot, event, husbando_repeat_draw_line(draw.character))
        if draw.character and _feature_enabled("affinity"):
            await get_affinity_service().record_reunion(
                gid, uid, draw.character.character_id, now=time.time(), guard=affinity_guard
            )
        return
    character = draw.character
    if character is None:
        await _send_text(bot, event, husbando_repeat_draw_line(None))
        return
    if _feature_enabled("affinity"):
        await get_affinity_service().record_reunion(
            gid, uid, character.character_id, now=time.time(), guard=affinity_guard
        )
    image_bytes: bytes | None = None
    if has_cached_image(character.character_id):
        image_bytes = await load_character_image(
            character.character_id, max_mb=_SETTINGS.waifu_image_max_mb
        )
    else:
        try:
            may_download = await get_extended_repository().consume_media_quota(
                gid, uid, "husbando_image_download", cooldown_seconds=10
            )
        except Exception:
            # Quota bookkeeping must never turn a fun draw into an error reply.
            may_download = True
        if may_download:
            image_bytes = await load_character_image(
                character.character_id, max_mb=_SETTINGS.waifu_image_max_mb
            )
    message = Message()
    message.append(MessageSegment.reply(event.message_id))
    if image_bytes:
        message.append(
            MessageSegment.image("base64://" + base64.b64encode(image_bytes).decode("ascii"))
        )
    text = render_card_text(husbando_first_draw_card(character, theme=draw.theme))
    if not image_bytes:
        text += "\n（这次图片传输失败，通过图鉴链接查看他的样子）"
    message.append(MessageSegment.text(text))
    await outbound.send_event(bot, event, message, source="community.husbando")


async def _handle_waifu(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    del action
    service = get_waifu_service()
    gid, uid = int(event.group_id), int(event.user_id)
    # Keep a request token alive across the draw/collection awaits. Privacy clear
    # invalidates the old request before it can recreate derived affinity records.
    affinity_guard = get_affinity_service()._scope_guard(gid, uid) if _feature_enabled("affinity") else None
    try:
        draw = await service.draw(gid, uid, theme=str(args.get("theme", "")))
    except ValueError as exc:
        await _send_text(bot, event, str(exc))
        return
    await _record_partner_draw("waifu", gid, uid, draw)
    if not draw.first_today:
        await _send_text(bot, event, repeat_draw_line(draw.character))
        if draw.character and _feature_enabled("affinity"):
            await get_affinity_service().record_reunion(
                gid, uid, draw.character.character_id, now=time.time(), guard=affinity_guard
            )
        return
    character = draw.character
    if character is None:
        await _send_text(bot, event, repeat_draw_line(None))
        return
    if _feature_enabled("affinity"):
        await get_affinity_service().record_reunion(
            gid, uid, character.character_id, now=time.time(), guard=affinity_guard
        )
    image_bytes: bytes | None = None
    if has_cached_image(character.character_id):
        image_bytes = await load_character_image(
            character.character_id, max_mb=_SETTINGS.waifu_image_max_mb
        )
    else:
        try:
            may_download = await get_extended_repository().consume_media_quota(
                gid, uid, "waifu_image_download", cooldown_seconds=10
            )
        except Exception:
            # Quota bookkeeping must never turn a fun draw into an error reply.
            may_download = True
        if may_download:
            image_bytes = await load_character_image(
                character.character_id, max_mb=_SETTINGS.waifu_image_max_mb
            )
    message = Message()
    message.append(MessageSegment.reply(event.message_id))
    if image_bytes:
        message.append(
            MessageSegment.image("base64://" + base64.b64encode(image_bytes).decode("ascii"))
        )
    text = render_card_text(first_draw_card(character, theme=draw.theme))
    if not image_bytes:
        text += "\n（这次图片传输失败，通过图鉴链接查看她的样子）"
    message.append(MessageSegment.text(text))
    await outbound.send_event(bot, event, message, source="community.waifu")


_GENSHIN_RENDER_SLOTS = asyncio.Semaphore(2)


async def _handle_genshin_account(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    service = get_genshin_account_service()
    gid, uid = int(event.group_id), int(event.user_id)
    try:
        if action == "bind":
            reply = await service.bind_account(gid, uid, str(args.get("uid", "")))
        elif action in {"profile", "panel", "refresh"}:
            reply = await service.account_view(
                gid, uid, character_name=str(args.get("character_name", "")), refresh=action == "refresh",
            )
        elif action == "status":
            reply = await service.binding_status(gid, uid)
        elif action == "unbind":
            reply = await service.unbind(gid, uid)
        else:
            reply = AccountReply(ACCOUNT_HELP)
    except GenshinError as exc:
        reply = AccountReply(str(exc))
    except Exception as exc:
        logger.warning(f"genshin account command failed error={type(exc).__name__}")
        reply = AccountReply("原神账号功能暂时处理失败，请稍后再试。")
    if not reply.guard():
        return
    message = Message()
    if getattr(event, "message_id", 0):
        message.append(MessageSegment.reply(event.message_id))
    if reply.binding:
        async with _GENSHIN_RENDER_SLOTS:
            image = await asyncio.to_thread(render_genshin_card, reply.binding, reply.character, stale=reply.stale)
        if image:
            message.append(MessageSegment.image("base64://" + base64.b64encode(image).decode("ascii")))
        else:
            message += build_safe_message(genshin_card_text(reply.binding, reply.character, stale=reply.stale))
    else:
        message += build_safe_message(reply.text)
    mid = int(getattr(event, "message_id", 0) or 0)
    await outbound.send_event(
        bot, event, message, source="community.genshin_account",
        delivery_key=f"community.genshin_account:{gid}:{uid}:{mid}:{action}" if mid > 0 else None,
        before_dispatch=reply.guard,
    )


async def _handle_genshin_quiz(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    service = get_genshin_quiz_service()
    gid, uid = int(event.group_id), int(event.user_id)
    nick = str(getattr(event.sender, "card", "") or getattr(event.sender, "nickname", "") or uid)
    if action in {"answer", "finish"}:
        session = await get_extended_repository().get_quiz_session(gid)
        if session is not None:
            enabled = _SETTINGS.features.quote_quiz if session.state.get("game") == "quote" else _SETTINGS.features.genshin_quiz
            if not enabled:
                await _send_text(bot, event, "这个社区功能还没有在本群开启。")
                return
    try:
        if action == "start":
            game = str(args.get("game", "genshin"))
            # quote 玩法挂独立开关；原神问答维持原开关
            feature_gate = {
                "genshin": _SETTINGS.features.genshin_quiz,
                "quote": _SETTINGS.features.quote_quiz,
                "emoji": _SETTINGS.features.emoji_quiz,
            }.get(game)
            if not feature_gate:
                await _send_text(bot, event, "这个社区功能还没有在本群开启。")
                return
            text = await service.start(
                gid, uid, nick, include_spoiler=bool(args.get("spoiler")), game=game
            )
            await _send_text(bot, event, text)
        elif action == "answer":
            choice = str(args.get("choice", ""))
            _kind, text = await service.answer(gid, uid, nick, choice)
            await _send_text(bot, event, text)
        elif action == "finish":
            text = await service.finish_game(gid, uid, is_admin=_is_operator(event))
            await _send_text(bot, event, text)
        elif action == "ranking":
            await send_community_card(bot, event, await service.ranking(gid), sender_uid=uid)
        elif action == "score":
            await send_community_card(bot, event, await service.user_score(gid, uid), sender_uid=uid)
        else:
            await _send_text(bot, event, "原神问答命令格式不正确。")
    except (ValueError, PermissionError) as exc:
        await _send_text(bot, event, str(exc))


async def _handle_collection(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    service = get_collection_service()
    gid, uid = int(event.group_id), int(event.user_id)
    try:
        if action == "mine":
            await send_community_card(bot, event, await service.my_book("waifu", gid, uid), sender_uid=uid)
        elif action == "ranking":
            await send_community_card(bot, event, await service.ranking("waifu", gid), sender_uid=uid)
        else:
            await _send_text(bot, event, "收藏命令格式不正确。")
    except (ValueError, PermissionError) as exc:
        await _send_text(bot, event, str(exc))


async def _handle_fate_test(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    service = get_fate_test_service()
    gid, uid = int(event.group_id), int(event.user_id)
    try:
        if action == "questions":
            await _send_text(bot, event, service.questions())
            return
        # 提交答案：冷却防刷（结果无状态，限频不改变结果）
        if not await get_extended_repository().consume_media_quota(
            gid, uid, "fate_test", cooldown_seconds=30
        ):
            raise ValueError("手速太快了，稍等半分钟再测。")
        character, reason = service.match(str(args.get("answers", "")))
        image_bytes = None
        if has_cached_image(character.character_id):
            image_bytes = await load_character_image(
                character.character_id, max_mb=_SETTINGS.waifu_image_max_mb
            )
        else:
            try:
                may_download = await get_extended_repository().consume_media_quota(
                    gid, uid, "fate_test_image_download", cooldown_seconds=10
                )
            except Exception:
                may_download = True
            if may_download:
                image_bytes = await load_character_image(
                    character.character_id, max_mb=_SETTINGS.waifu_image_max_mb
                )
        message = Message()
        message.append(MessageSegment.reply(event.message_id))
        if image_bytes:
            message.append(
                MessageSegment.image("base64://" + base64.b64encode(image_bytes).decode("ascii"))
            )
        message.append(MessageSegment.text(reason))
        await outbound.send_event(bot, event, message, source="community.fate_test")
    except (ValueError, PermissionError) as exc:
        await _send_text(bot, event, str(exc))


async def _handle_encounters(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    service = get_encounter_service()
    gid, uid = int(event.group_id), int(event.user_id)
    try:
        if action == "menu":
            await _send_text(bot, event, service.menu())
            return
        from ..community.encounters import resolve_location

        location = resolve_location(str(args.get("location", "")))
        if not await get_extended_repository().consume_media_quota(
            gid, uid, "encounter", cooldown_seconds=60
        ):
            raise ValueError("缘分不能连轴转，1 分钟后再来邂逅吧。")
        character, text = service.encounter(location)
        image_bytes = None
        if has_cached_image(character.character_id):
            image_bytes = await load_character_image(
                character.character_id, max_mb=_SETTINGS.waifu_image_max_mb
            )
        else:
            try:
                may_download = await get_extended_repository().consume_media_quota(
                    gid, uid, "encounter_image_download", cooldown_seconds=10
                )
            except Exception:
                may_download = True
            if may_download:
                image_bytes = await load_character_image(
                    character.character_id, max_mb=_SETTINGS.waifu_image_max_mb
                )
        message = Message()
        message.append(MessageSegment.reply(event.message_id))
        if image_bytes:
            message.append(
                MessageSegment.image("base64://" + base64.b64encode(image_bytes).decode("ascii"))
            )
        message.append(MessageSegment.text(text))
        await outbound.send_event(bot, event, message, source="community.encounters")
    except (ValueError, PermissionError) as exc:
        await _send_text(bot, event, str(exc))


async def _handle_birthdays(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    del action, args
    service = get_birthdays_service()
    gid, uid = int(event.group_id), int(event.user_id)
    now = time.time()
    celebrants = service.today_celebrants(now=now)
    if not celebrants:
        await _send_text(bot, event, service.render_empty(now=now))
        return
    for character, kind in celebrants:
        claimed = await get_extended_repository().claim_birthday_wish(
            gid, uid, character.character_id, service.local_date(now=now), now=now
        )
        if not claimed:
            await _send_text(
                bot, event, f"今天已领取过 {character.name_cn} 的生日卡，不会重复生成。"
            )
            continue
        text = service.render_wish(character, kind, now=now)
        image_bytes = None
        if has_cached_image(character.character_id):
            image_bytes = await load_character_image(
                character.character_id, max_mb=_SETTINGS.waifu_image_max_mb
            )
        else:
            try:
                may_download = await get_extended_repository().consume_media_quota(
                    gid, uid, "birthday_image_download", cooldown_seconds=10
                )
            except Exception:
                may_download = True
            if may_download:
                image_bytes = await load_character_image(
                    character.character_id, max_mb=_SETTINGS.waifu_image_max_mb
                )
        message = Message()
        message.append(MessageSegment.reply(event.message_id))
        if image_bytes:
            message.append(
                MessageSegment.image("base64://" + base64.b64encode(image_bytes).decode("ascii"))
            )
        message.append(MessageSegment.text(text))
        await outbound.send_event(bot, event, message, source="community.birthdays")


async def _handle_popularity_cup(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    service = get_popularity_cup_service()
    gid, uid = int(event.group_id), int(event.user_id)
    try:
        if action == "menu":
            await _send_text(bot, event, service.menu())
            return
        if action == "start":
            await _send_text(bot, event, await service.start(gid, uid))
            return
        if action == "vote":
            await _send_text(bot, event, await service.vote(gid, uid, str(args.get("name", ""))))
            return
        if action == "results":
            await send_community_card(bot, event, await service.results(gid), sender_uid=uid)
            return
        if action == "finish":
            await _send_text(bot, event, await service.finish_cup(gid, uid, is_admin=_is_operator(event)))
            return
        await _send_text(bot, event, "人气杯命令格式不正确。")
    except (ValueError, PermissionError) as exc:
        await _send_text(bot, event, str(exc))


async def _handle_affinity(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    service = get_affinity_service()
    gid, uid = int(event.group_id), int(event.user_id)
    now = time.time()
    try:
        if action == "overview":
            await _send_text(bot, event, await service.overview(gid, uid))
            return
        if action == "delegate":
            character, done = await service.today_delegate(gid, uid, now=now)
            hint = "已完成，今日缘分满格" if done else "把心意送出去就算完成（送礼 角色名）"
            await _send_text(
                bot,
                event,
                f"【角色委托 · 今日】\n把今天的礼物送给 {character.name_cn}（{character.work}）。\n"
                f"状态：{hint}\n完成奖励：好感 +{_SETTINGS.affinity_delegate_points}",
            )
            return
        name = str(args.get("name", ""))
        if action == "detail":
            await _send_text(bot, event, await service.detail(gid, uid, name))
            return
        character, item, outcome, story = await service.send_gift(gid, uid, name, now=now)
        kind = outcome["kind"]
        if kind == "gift_already":
            await _send_text(bot, event, f"今天已经送过啦，明天再给 {character.name_cn} 准备惊喜吧。")
            return
        if kind == "gift_limit":
            await _send_text(bot, event, f"今天的礼物次数用完了（每日 {_SETTINGS.affinity_gift_daily_limit} 份），明天再来。")
            return
        if kind == "daily_cap":
            await _send_text(bot, event, "今日好感已满（每日上限），明天继续经营缘分吧。")
            return
        delegate_bonus = 0
        delegate_character, _done = await service.today_delegate(gid, uid, now=now)
        if delegate_character.character_id == character.character_id:
            bonus = await service.complete_delegate(gid, uid, character.character_id, now=now)
            if bonus is not None and bonus.get("kind") in {"granted", "partial"}:
                delegate_bonus = bonus.get("granted", 0)
        lines = [
            f"你把「{item}」送给了 {character.name_cn}，好感 +{outcome.get('granted', 0)}。"
        ]
        if delegate_bonus:
            lines.append(f"📋 今日委托完成！额外好感 +{delegate_bonus}。")
        row = await service._repository.get_affinity(gid, uid, character.character_id)
        if row is None:
            return
        lines.append(f"当前等级：Lv.{row.level} {level_name(row.level)}（{row.points} 点）")
        if story:
            lines.append("")
            lines.append(story)
        await _send_text(bot, event, "\n".join(lines))
    except (ValueError, PermissionError) as exc:
        await _send_text(bot, event, str(exc))


async def _handle_meme(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    del action
    urls = extract_image_urls(event) or await extract_reply_image_urls(bot, event)
    if not urls:
        await _send_text(bot, event, "请附带图片或回复一张图片。")
        return
    gid, uid = int(event.group_id), int(event.user_id)
    caption_text = " ".join(str(args.get(key, "")) for key in ("top_text", "bottom_text", "sticker")).strip()
    if is_blacklisted(caption_text)[0] or check_ad(caption_text)[0]:
        await _send_text(bot, event, "表情包字幕不适合生成。")
        return
    try:
        from .image_moderation import review_image_url_for_storage

        reviewed = await review_image_url_for_storage(urls[0], gid)
        if reviewed is None:
            raise ValueError("图片未通过安全审核或审核暂不可用")
        data = reviewed.data
        if len(data) > _SETTINGS.meme_max_image_mb * 1024 * 1024:
            raise ValueError("图片超过大小限制")
        images = await get_media_action_service().render(
            gid,
            uid,
            data,
            template=str(args.get("template", "caption")),
            top_text=str(args.get("top_text", "")),
            bottom_text=str(args.get("bottom_text", "")),
            sticker=str(args.get("sticker", "典")),
        )
        message = Message()
        for image in images:
            message.append(MessageSegment.image("base64://" + base64.b64encode(image).decode("ascii")))
        await outbound.send_event(bot, event, message, source="community.meme")
    except (ValueError, RuntimeError) as exc:
        await _send_text(bot, event, str(exc))


async def _handle_voice(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    del action
    gid, uid = int(event.group_id), int(event.user_id)
    text = str(args.get("text", ""))
    if is_blacklisted(text)[0] or check_ad(text)[0]:
        await _send_text(bot, event, "这段内容不适合生成语音。")
        return
    try:
        request = await get_media_action_service().prepare_voice(
            gid, uid, text, str(args.get("character", ""))
        )
        character = await _resolve_voice_character(bot, gid, request["character"])
        await outbound.send_group_api(
            bot,
            "send_group_ai_record",
            gid,
            request["text"],
            source="community.voice",
            character=character,
            text=request["text"],
        )
    except outbound.DeliveryUncertain as exc:
        logger.warning(f"community voice uncertain error={type(exc).__name__}")
    except ValueError as exc:
        await _send_text(bot, event, str(exc))
    except Exception as exc:
        logger.warning(f"community voice failed error={type(exc).__name__}: {str(exc)[:240]}")
        # Voice is optional; returning the reviewed text is more useful than claiming success.
        await _send_text(bot, event, f"语音接口暂时不可用，先把文字发出来：{text}")


async def handle_extended_command(
    bot: Bot,
    event: GroupMessageEvent,
    namespace: str,
    action: str,
    args: dict,
) -> None:
    if not (_feature_enabled(namespace) or (namespace == "genshin_quiz" and _SETTINGS.features.enabled and _SETTINGS.features.quote_quiz)):
        await _send_text(bot, event, "这个社区功能还没有在本群开启。")
        return
    handlers = {
        "poll": _handle_poll,
        "achievement": _handle_achievement,
        "pet": _handle_pet,
        "knowledge": _handle_knowledge,
        "capsule": _handle_capsule,
        "game": _handle_game,
        "waifu": _handle_waifu,
        "husbando": _handle_husbando,
        "genshin_quiz": _handle_genshin_quiz,
        "genshin_account": _handle_genshin_account,
        "collection": _handle_collection,
        "birthdays": _handle_birthdays,
        "fate_test": _handle_fate_test,
        "affinity": _handle_affinity,
        "popularity_cup": _handle_popularity_cup,
        "encounters": _handle_encounters,
        "meme": _handle_meme,
        "voice": _handle_voice,
    }
    handler = handlers.get(namespace)
    if handler is None:
        await _send_text(bot, event, "社区命令格式不正确。")
        return
    await handler(bot, event, action, args)


def extended_help_lines() -> tuple[str, ...]:
    lines: list[str] = []
    features = _SETTINGS.features
    if features.polls:
        lines.append("- 投票：/投票 列表")
    if features.achievements:
        lines.append("- 成就：/我的成就")
    if features.group_pet:
        lines.append("- 小火猴养成：/小火猴 状态")
    if features.knowledge_base:
        lines.append("- 资料库：回复消息说“收进资料库”")
    if features.time_capsules:
        lines.append("- 提醒：/提醒 30分钟后 内容")
    if features.mini_games:
        lines.append("- 小游戏：/游戏 猜谁说的")
    if features.daily_waifu:
        lines.append("- 今日老婆：发送“今日老婆”抽取今日缘分")
        lines.append("- 主题老婆：原神老婆 / 动漫老婆 / 游戏老婆 / 白毛老婆 / 兽耳老婆 / 傲娇老婆")
    if features.daily_husbando:
        lines.append("- 今日老公：发送“今日老公”抽取今日缘分")
        lines.append("- 主题老公：原神老公 / 动漫老公 / 游戏老公 / 白毛老公 / 兽耳老公 / 傲娇老公")
    if features.genshin_quiz:
        lines.append("- 原神问答：「原神抢答」开局抢答，「原神排行」「原神成绩」看战绩")
    if features.affinity:
        lines.append("- 好感度：「好感度」总览，「好感度 角色名」详情，「送礼 角色名」经营缘分，「角色委托」领任务")
    if features.genshin_account:
        lines.append("- 原神账号：「原神绑定 UID」直接绑定，「我的原神」「原神面板 角色名」看图片；「原神帮助」看说明")
    if features.collection_book:
        lines.append("- 收藏册：「我的收藏」看图鉴进度，「收藏榜」看本群排名")
    if features.fate_test:
        lines.append("- 命定测试：发送“命定测试”领题，「命定 ABCD」交答案测本命缘分")
    if features.encounters:
        lines.append("- 角色邂逅：发送“角色邂逅”选地点，「邂逅 图书馆/咖啡厅/冒险者公会」")
    if features.popularity_cup:
        lines.append("- 人气杯：「人气杯 开始」开赛，「人气杯 投 角色名」投票，「人气杯 结果」看战况")
    if features.quote_quiz:
        lines.append("- 台词猜角色：发送「台词猜角色」开局，根据台词猜角色")
    if features.emoji_quiz:
        lines.append("- 表情猜角色：发送「表情猜角色」开局，看 Emoji 猜角色")
    if features.birthdays:
        lines.append("- 生日活动：发送“今日生日”查寿星、领纪念卡")
    if features.meme_workshop:
        lines.append("- 表情包：回复图片说“做成表情包”")
    if features.voice_persona:
        lines.append("- 语音：/念一下 内容")
    return tuple(lines)
