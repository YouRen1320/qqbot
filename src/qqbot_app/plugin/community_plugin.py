"""Thin NoneBot adapter for deterministic community commands."""

from __future__ import annotations

import base64
import json
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from nonebot import on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent
from nonebot.log import logger
from nonebot.matcher import Matcher

from ..community import (
    get_audit_service,
    get_domain_event_service,
    get_event_service,
    get_extended_repository,
    get_highlight_service,
    get_privacy_service,
    get_report_service,
    get_repository,
    is_ready,
    startup_error,
)
from ..community.commands import parse_community_command
from ..community.config import get_community_settings
from ..community.events import (
    EventError,
    event_status_label,
    parse_local_datetime,
)
from ..community.media_archive import archive_reviewed_image, delete_archived_media
from ..community.migrations import current_version
from ..community.models import (
    CardSection,
    CommunityCard,
    CommunityEvent,
    EventSummary,
    EventTeamDraft,
    GroupReport,
    Highlight,
    HighlightSource,
    PrivacyPreferences,
    ReportMessage,
)
from ..community.reports import period_for_today, period_for_week
from ..community.social_actions import SocialAction, SocialActionContext, choose_social_action
from ..config import get_settings
from ..help_menu import resolve_menu_page
from ..profile_loader import PROFILE
from . import outbound
from .ad_guard import check_ad
from .blacklist import is_blacklisted
from .community_sources import reply_message_id, resolve_highlight_source
from .delivery import build_safe_message, send_community_card, send_group_text_or_memo
from .safety import is_group_enabled

_SETTINGS = get_community_settings()
_APP_SETTINGS = get_settings()

community_matcher = on_message(priority=8, block=False)

_CATEGORY_LABELS = {
    "funny": "爆笑现场",
    "gaming": "游戏高光",
    "prediction": "神级预言",
    "wholesome": "温暖时刻",
    "helpful": "实用答疑",
    "achievement": "群内成就",
    "quote": "经典语录",
    "other": "其他",
}

_REPORT_CONTROL_EXACT = frozenset(
    {
        "菜单",
        "帮助",
        "help",
        "功能菜单",
        "使用说明",
        "水群榜",
        "活跃榜",
        "今日榜",
        "我的发言",
        "今日群水量",
    }
)
_REPORT_CONTROL_HINTS = (
    "改枪码",
    "配装",
    "给我头衔",
    "头衔给我",
    "生成图片",
    "生图",
    "画一张",
)


def _is_configured_admin(event: GroupMessageEvent) -> bool:
    return bool(_APP_SETTINGS.admin_qq and int(event.user_id) == _APP_SETTINGS.admin_qq)


def _is_group_operator(event: GroupMessageEvent) -> bool:
    role = str(getattr(event.sender, "role", "")).lower()
    return _is_configured_admin(event) or role in {"owner", "admin"}


def _privacy_card(preferences: PrivacyPreferences) -> CommunityCard:
    def state(enabled: bool) -> str:
        return "参与" if enabled else "退出"

    def allowed(enabled: bool) -> str:
        return "允许" if enabled else "关闭"

    return CommunityCard(
        title="你的本群社区隐私设置",
        sections=(
            CardSection(
                "",
                (
                    f"群报统计：{state(preferences.include_in_reports)}",
                    f"公开引用：{allowed(preferences.allow_public_quotes)}",
                    f"名场面：{allowed(preferences.allow_highlights)}",
                    f"公开个人榜单：{allowed(preferences.allow_public_stats)}",
                    f"主动互动：{allowed(preferences.allow_proactive_interaction)}",
                    f"个人角色卡：{allowed(preferences.allow_profile_card)}",
                ),
            ),
        ),
        footer="发送“/群报退出”等命令可以修改。安全审核和必要管理日志不受影响。",
    )


async def _send_text(bot: Bot, event: GroupMessageEvent, text: str) -> None:
    await outbound.send_event(bot, event, build_safe_message(text), source="community.command_reply")


def _is_report_control_message(event: GroupMessageEvent, value: str) -> bool:
    """Conservatively keep bot-directed commands and tool requests out of group reports."""
    folded = value.casefold().strip()
    is_tome = getattr(event, "is_tome", None)
    if callable(is_tome) and bool(is_tome()):
        return True
    if resolve_menu_page(value) is not None:
        return True
    if folded in _REPORT_CONTROL_EXACT:
        return True
    if any(hint in folded for hint in _REPORT_CONTROL_HINTS):
        return True
    return any(name and name in folded for name in PROFILE.call_names)


async def _handle_privacy(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    service = get_privacy_service()
    group_id = int(event.group_id)
    user_id = int(event.user_id)
    if action == "status":
        await send_community_card(
            bot,
            event,
            _privacy_card(await service.get(group_id, user_id)),
            sender_uid=user_id,
        )
        return
    if action == "update":
        preferences = await service.update(group_id, user_id, args)
        await send_community_card(
            bot,
            event,
            _privacy_card(preferences),
            sender_uid=user_id,
        )
        return
    if action == "clear_profile":
        await service.clear_derived_profile(group_id, user_id)
        await _send_text(bot, event, "已清除你在本群的社区衍生画像；安全和管理审计不受影响。")
        return
    if action == "export":
        payload = json.dumps(
            await service.export_user_data(group_id, user_id),
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        try:
            await bot.call_api(
                "upload_group_file",
                group_id=group_id,
                file="base64://" + base64.b64encode(payload).decode("ascii"),
                name="community-data-export.json",
            )
            await _send_text(bot, event, "已导出你在本群可访问的社区数据。")
        except Exception as exc:
            logger.warning(f"community export failed error={type(exc).__name__}")
            await _send_text(bot, event, "导出文件发送失败，请稍后再试。")


async def _status_card(group_id: int) -> CommunityCard:
    repository = get_repository()
    counts = await repository.status_counts(group_id)
    extended = await get_extended_repository().extended_status_counts(group_id)
    counts.update(extended)
    features = _SETTINGS.features
    return CommunityCard(
        title="社区状态",
        sections=(
            CardSection(
                "功能",
                (
                    "社区模块：开启",
                    f"隐私中心：{'开启' if features.privacy_center else '关闭'}",
                    f"名场面：{'开启' if features.highlights else '关闭'}",
                    f"群报：{'开启' if features.group_reports else '关闭'}，"
                    f"自动发布{'开启' if _SETTINGS.report_auto_publish else '关闭'}",
                    f"活动中心：{'开启' if features.event_center else '关闭'}",
                    f"群投票：{'开启' if features.polls else '关闭'}",
                    f"成就系统：{'开启' if features.achievements else '关闭'}",
                    f"小火猴养成：{'开启' if features.group_pet else '关闭'}",
                    f"资料库：{'开启' if features.knowledge_base else '关闭'}",
                    f"时间胶囊：{'开启' if features.time_capsules else '关闭'}",
                    f"小游戏：{'开启' if features.mini_games else '关闭'}",
                    f"今日老婆：{'开启' if features.daily_waifu else '关闭'}",
                    f"今日老公：{'开启' if features.daily_husbando else '关闭'}",
                    f"原神问答：{'开启' if features.genshin_quiz else '关闭'}",
                    f"人气杯：{'开启' if features.popularity_cup else '关闭'}",
                    f"角色邂逅：{'开启' if features.encounters else '关闭'}",
                    f"收藏册：{'开启' if features.collection_book else '关闭'}",
                    f"生日活动：{'开启' if features.birthdays else '关闭'}",
                    f"命定测试：{'开启' if features.fate_test else '关闭'}",
                    f"表情包工坊：{'开启' if features.meme_workshop else '关闭'}",
                    f"语音人格：{'开启' if features.voice_persona else '关闭'}",
                ),
            ),
            CardSection(
                "运行",
                (
                    f"待执行任务：{counts.get('pending', 0)}",
                    f"失败任务：{counts.get('failed', 0)}",
                    f"隐私退出用户：{counts.get('privacy_opt_out', 0)}",
                    f"名场面候选：{counts.get('highlight_pending', 0)}",
                    f"名场面已发布：{counts.get('highlight_published', 0)}",
                    f"群报待预览/发布：{counts.get('report_ready', 0)}",
                    f"群报已发布：{counts.get('report_published', 0)}",
                    f"活动草稿：{counts.get('event_draft', 0)}",
                    f"活动报名中：{counts.get('event_open', 0)}",
                    f"活动进行中：{counts.get('event_running', 0)}",
                    f"开放投票：{counts.get('poll_open', 0)}",
                    f"已颁发成就：{counts.get('achievement_awards', 0)}",
                    f"资料条目：{counts.get('knowledge_active', 0)}",
                    f"待送达胶囊：{counts.get('capsule_scheduled', 0)}",
                    f"进行中小游戏：{counts.get('game_active', 0)}",
                    f"数据库版本：{await current_version()}",
                ),
            ),
        ),
    )


def _highlight_card(highlight: Highlight) -> CommunityCard:
    status = "已发布" if highlight.status == "published" else "候选中"
    text = highlight.source_text_snapshot.strip() or f"[{highlight.media_summary or '媒体'}]"
    sent_at = datetime.fromtimestamp(highlight.source_time, ZoneInfo(_SETTINGS.timezone)).strftime(
        "%Y-%m-%d %H:%M"
    )
    return CommunityCard(
        title=f"{PROFILE.community.highlight_title} #{highlight.id} · {_CATEGORY_LABELS.get(highlight.category, '其他')}",
        subtitle=status,
        sections=(
            CardSection(
                "",
                (
                    f"{highlight.source_nick_snapshot}：{text}",
                    f"时间：{sent_at}",
                    f"支持：{highlight.vote_count}",
                ),
            ),
        ),
        footer=(
            f"发送“/名场面 投票 {highlight.id}”支持收录；原作者可发送“/名场面 删除 {highlight.id}”移除。"
        ),
    )


async def _review_highlight_source(source: HighlightSource, group_id: int):
    hit, _ = is_blacklisted(source.text)
    if hit:
        raise ValueError("该消息不符合名场面安全规则")
    if source.media_kind == "none":
        return source, None
    if not _SETTINGS.highlight_media_archive:
        return (
            HighlightSource(
                message_id=source.message_id,
                user_id=source.user_id,
                nick=source.nick,
                text=source.text,
                sent_at=source.sent_at,
                media_kind=source.media_kind,
                media_summary=f"{source.media_summary or '媒体'}未归档，未公开展示",
            ),
            None,
        )
    if source.media_kind != "image" or not source.media_url:
        raise ValueError("媒体归档当前只支持可审核图片")
    from .image_moderation import review_image_url_for_storage

    reviewed = await review_image_url_for_storage(source.media_url, group_id)
    if reviewed is None:
        raise ValueError("图片未通过安全审核或审核暂不可用")
    return (
        HighlightSource(
            message_id=source.message_id,
            user_id=source.user_id,
            nick=source.nick,
            text=source.text,
            sent_at=source.sent_at,
            media_kind=source.media_kind,
            media_url=source.media_url,
            media_summary="已通过安全审核的图片",
        ),
        reviewed,
    )


async def _sync_essence(bot: Bot, highlight: Highlight, *, remove: bool = False) -> None:
    if not _SETTINGS.highlight_sync_essence or highlight.source_message_id <= 0:
        return
    action = "highlight.essence_removed" if remove else "highlight.essence_synced"
    if (
        not remove
        and highlight.media_kind != "none"
        and not highlight.media_summary.startswith("已通过安全审核")
    ):
        await get_audit_service().record(
            highlight.group_id,
            0,
            action,
            object_type="highlight",
            object_id=str(highlight.id),
            success=False,
            details={"error_type": "media_not_reviewed"},
        )
        return
    success = False
    try:
        await bot.call_api(
            "delete_essence_msg" if remove else "set_essence_msg",
            message_id=highlight.source_message_id,
        )
        success = True
        await get_repository().set_highlight_essence_synced(highlight.group_id, highlight.id, not remove)
    except Exception as exc:
        logger.warning(
            f"highlight essence sync failed id={highlight.id} remove={remove} error={type(exc).__name__}"
        )
        if remove:
            await get_repository().schedule_job(
                highlight.group_id,
                "highlight.essence.remove",
                f"highlight:essence:remove:{highlight.id}",
                {
                    "highlight_id": highlight.id,
                    "message_id": highlight.source_message_id,
                },
                datetime.now().timestamp(),
                max_attempts=3,
            )
    await get_audit_service().record(
        highlight.group_id,
        0,
        action,
        object_type="highlight",
        object_id=str(highlight.id),
        success=success,
    )


async def _handle_highlight(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    group_id = int(event.group_id)
    user_id = int(event.user_id)
    if not _SETTINGS.features.highlights:
        await _send_text(bot, event, "本群尚未开启名场面博物馆。")
        return
    service = get_highlight_service()
    repository = get_repository()
    if action in {"nominate", "publish_direct"}:
        if action == "publish_direct" and not _is_group_operator(event):
            await _send_text(bot, event, "直接收录仅群主、群管理员或配置管理员可用。")
            return
        source = await resolve_highlight_source(bot, event)
        if source is None:
            await _send_text(bot, event, "请回复一条仍可读取的本群消息再收录。")
            return
        if source.user_id == int(bot.self_id):
            await _send_text(bot, event, "机器人消息不进入名场面博物馆。")
            return
        try:
            source, reviewed = await _review_highlight_source(source, group_id)
            mutation = await service.nominate(
                group_id,
                user_id,
                source,
                category=str(args.get("category", "")),
                direct_publish=action == "publish_direct",
            )
            if mutation.created and reviewed is not None and _SETTINGS.highlight_media_archive:
                media_ref = archive_reviewed_image(
                    reviewed.data,
                    reviewed.mime_type,
                    group_id=group_id,
                    enabled=True,
                    max_mb=_SETTINGS.highlight_media_max_mb,
                    data_root=Path(_APP_SETTINGS.db_path).parent,
                )
                attached = await repository.set_highlight_media_ref(
                    group_id,
                    mutation.highlight.id,
                    media_ref,
                    source.media_summary,
                )
                if not attached:
                    delete_archived_media(media_ref, data_root=Path(_APP_SETTINGS.db_path).parent)
        except (ValueError, PermissionError) as exc:
            await get_audit_service().record(
                group_id,
                user_id,
                "highlight.create_rejected",
                object_type="highlight",
                success=False,
                details={"error_type": type(exc).__name__},
            )
            await _send_text(bot, event, str(exc))
            return
        await send_community_card(bot, event, _highlight_card(mutation.highlight), sender_uid=user_id)
        if mutation.published_now:
            await _sync_essence(bot, mutation.highlight)
        return
    if action in {"vote", "unvote"}:
        if user_id == int(bot.self_id):
            return
        mutation = await service.vote(
            group_id,
            user_id,
            int(args["highlight_id"]),
            enabled=action == "vote",
        )
        if mutation is None:
            await _send_text(bot, event, "名场面不存在、已移除或原作者已退出。")
            return
        await send_community_card(bot, event, _highlight_card(mutation.highlight), sender_uid=user_id)
        if mutation.published_now:
            await _sync_essence(bot, mutation.highlight)
        return
    if action in {"remove", "admin_remove", "reject"}:
        is_admin = _is_group_operator(event)
        if action in {"admin_remove", "reject"} and not is_admin:
            await _send_text(bot, event, "该操作仅群主、群管理员或配置管理员可用。")
            return
        highlight_id = int(args["highlight_id"])
        current = await repository.get_highlight_internal(group_id, highlight_id)
        try:
            changed, media_ref, _ = await service.remove(
                group_id,
                user_id,
                highlight_id,
                is_admin=is_admin,
                reason=str(args.get("reason", "")),
                rejected=action == "reject",
            )
        except PermissionError:
            await _send_text(bot, event, "只有原消息作者或管理员可以移除。")
            return
        if not changed:
            await _send_text(bot, event, "名场面不存在或已经处理。")
            return
        delete_archived_media(media_ref, data_root=Path(_APP_SETTINGS.db_path).parent)
        if current is not None and current.synced_essence:
            await _sync_essence(bot, current, remove=True)
        await _send_text(bot, event, "已移除公开快照，并保留最小审计记录。")
        return
    if action == "detail":
        items = [await repository.get_highlight(group_id, int(args["highlight_id"]))]
    elif action == "random":
        items = [await service.random(group_id)]
    elif action == "search":
        items = await repository.list_highlights(group_id, query=str(args["query"]))
    elif action == "category":
        items = await repository.list_highlights(group_id, category=str(args["category"]))
    elif action == "mine":
        items = await repository.list_highlights(group_id, user_id=user_id, published_only=False)
    else:
        items = await repository.list_highlights(group_id)
    visible = [item for item in items if item is not None]
    if not visible:
        await _send_text(bot, event, "没有找到可展示的名场面。")
        return
    for highlight in visible[:5]:
        await send_community_card(bot, event, _highlight_card(highlight), sender_uid=user_id)


async def _handle_community(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    group_id = int(event.group_id)
    user_id = int(event.user_id)
    repository = get_repository()
    audit = get_audit_service()
    if action == "invalid":
        command_text = str(args.get("command") or "")
        if command_text.startswith("群报"):
            hint = "群报参数不对。可用：/群报 今天、/群报 本周、/群报 生成今天、/群报 预览、/群报 发布、/群报 驳回、/群报 重新生成。"
        elif command_text.startswith("名场面"):
            hint = "名场面参数不对。可用：/名场面、/名场面 随机、/名场面 我的、/名场面 搜索 词、/名场面 收录（回复一条消息时）。"
        else:
            hint = "社区命令格式不正确。可用：/社区状态、/隐私状态、/社区任务 失败、/社区审计 最近20。"
        await _send_text(bot, event, hint)
        return
    if action in {"jobs_failed", "job_retry", "job_cancel"} and not _is_configured_admin(event):
        await _send_text(bot, event, "该社区任务命令仅配置管理员可用。")
        return
    if action in {"status", "audit_recent"} and not _is_group_operator(event):
        await _send_text(bot, event, "该社区管理命令仅群主、群管理员或配置管理员可用。")
        return
    if action == "status":
        await send_community_card(
            bot, event, await _status_card(group_id), sender_uid=user_id, delivery_mode="quote"
        )
        return
    if action == "jobs_failed":
        jobs = await repository.list_failed_jobs(group_id)
        if not jobs:
            await _send_text(bot, event, "当前没有失败的社区任务。")
            return
        lines = [
            f"#{job.id} {job.job_type} attempts={job.attempt_count}/{job.max_attempts} "
            f"error={job.last_error or 'unknown'}"
            for job in jobs
        ]
        await _send_text(bot, event, "失败任务\n" + "\n".join(lines))
        return
    if action == "job_retry":
        changed = await repository.retry_failed_job(group_id, int(args["job_id"]))
        await audit.record(
            group_id,
            user_id,
            "job.retry",
            object_type="community_job",
            object_id=str(args["job_id"]),
            success=changed,
        )
        await _send_text(bot, event, "已重新排队。" if changed else "任务不存在或当前不能重试。")
        return
    if action == "job_cancel":
        changed = await repository.cancel_job(group_id, int(args["job_id"]))
        await audit.record(
            group_id,
            user_id,
            "job.cancel",
            object_type="community_job",
            object_id=str(args["job_id"]),
            success=changed,
        )
        await _send_text(bot, event, "已取消。" if changed else "任务不存在或当前不能取消。")
        return
    if action == "audit_recent":
        rows = await repository.recent_audit(group_id, int(args.get("limit", 20)))
        if not rows:
            await _send_text(bot, event, "暂无社区审计记录。")
            return
        lines = []
        for row in rows:
            timestamp = datetime.fromtimestamp(row["created_at"]).strftime("%m-%d %H:%M")
            flag = "✓" if row["success"] else "✗"
            lines.append(
                f"{flag} {timestamp} {row['action']} {row['object_type']}#{row['object_id']}".rstrip("#")
            )
        await _send_text(bot, event, "社区审计\n" + "\n".join(lines))


def _report_card(report: GroupReport, *, preview: bool) -> CommunityCard:
    status = "预览（尚未发布）" if preview else "已发布"
    return CommunityCard(
        title=f"{PROFILE.community.report_title} #{report.id} · {status}",
        sections=(CardSection("", tuple(report.content_text.splitlines())),),
        footer="管理员发送“/群报 发布”确认，或发送“/群报 驳回”。" if preview else "",
        accent="warm",
    )


async def _report_llm(messages, group_id: int) -> str | None:
    from .ai_client import chat_completion

    return await chat_completion(
        messages,
        temperature=0.4,
        max_tokens=700,
        profile="default",
        group_id=group_id,
        thinking="disabled",
    )


async def _handle_report(bot: Bot, event: GroupMessageEvent, action: str) -> None:
    group_id = int(event.group_id)
    user_id = int(event.user_id)
    if not _SETTINGS.features.group_reports:
        await _send_text(bot, event, "本群尚未开启群报。")
        return
    service = get_report_service()
    repository = get_repository()
    now = time.time()

    if action in {"view_today", "view_week"}:
        report_type = "daily" if action == "view_today" else "weekly"
        if report_type == "daily":
            period_start, period_end = period_for_today(now, _SETTINGS.report_timezone)
        else:
            period_start, period_end = period_for_week(now, _SETTINGS.report_timezone)
        report = await repository.report_for_period(
            group_id,
            report_type,
            period_start,
            period_end,
            published_only=True,
        )
        if report is None:
            report = await repository.latest_published_report(group_id, report_type=report_type)
        if report is None:
            await _send_text(bot, event, "目前还没有已发布的群报。")
            return
        await send_community_card(bot, event, _report_card(report, preview=False), sender_uid=user_id)
        return

    if not _is_group_operator(event):
        await _send_text(bot, event, "群报生成与发布仅群主、群管理员或配置管理员可用。")
        return

    if action in {"generate_today", "generate_week", "regenerate"}:
        report_type = "daily"
        period_start, period_end = period_for_today(now, _SETTINGS.report_timezone)
        if action == "generate_week":
            report_type = "weekly"
            period_start, period_end = period_for_week(now, _SETTINGS.report_timezone)
        elif action == "regenerate":
            latest = await repository.latest_report(group_id)
            if latest is None or latest.status == "published":
                await _send_text(bot, event, "没有可重新生成的未发布群报。")
                return
            report_type = latest.report_type
            period_start, period_end = latest.period_start, latest.period_end
        report = await service.generate(
            group_id,
            report_type,
            period_start,
            period_end,
            llm=_report_llm,
            now=now,
        )
        await repository.mark_report_previewed(group_id, report.id, now=now)
        refreshed = await repository.report_for_period(group_id, report_type, period_start, period_end)
        await send_community_card(
            bot,
            event,
            _report_card(refreshed or report, preview=True),
            sender_uid=user_id,
        )
        return

    report = await repository.latest_report(group_id)
    if report is None:
        await _send_text(bot, event, "当前没有群报草稿。")
        return
    if action == "preview":
        if report.status != "ready":
            await _send_text(bot, event, "最新群报当前不可预览。")
            return
        await repository.mark_report_previewed(group_id, report.id, now=now)
        refreshed = await repository.latest_report(group_id)
        await send_community_card(
            bot, event, _report_card(refreshed or report, preview=True), sender_uid=user_id
        )
        return
    if action == "reject":
        changed = await repository.reject_report(group_id, report.id)
        await get_audit_service().record(
            group_id,
            user_id,
            "report.rejected",
            object_type="group_report",
            object_id=str(report.id),
            success=changed,
        )
        await _send_text(bot, event, "已驳回该群报。" if changed else "该群报当前不能驳回。")
        return
    if action == "publish":
        ttl = _SETTINGS.report_preview_ttl_minutes * 60
        if report.status != "ready" or report.previewed_at is None or now - report.previewed_at > ttl:
            await _send_text(bot, event, "请先预览；预览已过期时需要重新预览后再发布。")
            return
        claimed = await repository.claim_report_publication(group_id, report.id, user_id, now=now)
        if not claimed:
            await _send_text(bot, event, "该群报已发布或正在发布，没有重复发送。")
            return
        try:
            message_id = await send_group_text_or_memo(
                bot,
                group_id,
                report.content_text,
                source="community.report.manual_publish",
                delivery_key=f"report:{group_id}:{report.id}",
            )
        except (outbound.DeliveryBlocked, outbound.DeliveryUncertain) as exc:
            logger.warning(
                f"群报发送停止 group={group_id} report={report.id}: {type(exc).__name__}"
            )
            await _send_text(bot, event, "群报发送结果不确定，已停止自动重发，请查看发送账本。")
            return
        except Exception as exc:
            await repository.release_report_publication_claim(group_id, report.id)
            logger.warning(f"群报发送失败 group={group_id} report={report.id}: {type(exc).__name__}")
            await _send_text(bot, event, "群报发送失败，发布锁已释放，可以稍后重试。")
            return
        changed = await repository.publish_report(group_id, report.id, message_id, now=now)
        await get_audit_service().record(
            group_id,
            user_id,
            "report.published",
            object_type="group_report",
            object_id=str(report.id),
            success=changed,
        )
        if changed:
            await get_domain_event_service().emit(
                "report.published",
                group_id,
                user_id,
                object_type="group_report",
                object_id=str(report.id),
                source_id="manual-publish",
                payload={"report_type": report.report_type},
            )
        if not changed:
            await _send_text(bot, event, "群报已发出，但记录状态异常，请管理员检查社区审计。")
        return
    await _send_text(bot, event, "群报命令格式不正确。")


def _event_local_time(event: CommunityEvent) -> str:
    return datetime.fromtimestamp(event.start_at, ZoneInfo(event.timezone)).strftime("%Y-%m-%d %H:%M")


def _first_at_target(event: GroupMessageEvent, bot: Bot) -> int:
    for segment in event.message:
        if segment.type != "at":
            continue
        value = str(segment.data.get("qq", ""))
        if value.isdigit() and int(value) != int(bot.self_id):
            return int(value)
    return 0


async def _member_nick(bot: Bot, group_id: int, user_id: int) -> str:
    try:
        info = await bot.get_group_member_info(group_id=group_id, user_id=user_id, no_cache=False)
    except Exception:
        return f"用户{user_id}"
    return str((info or {}).get("card") or (info or {}).get("nickname") or f"用户{user_id}")[:80]


async def _can_manage_event(event: GroupMessageEvent, event_id: int) -> bool:
    if _is_group_operator(event):
        return True
    current = await get_repository().get_event(int(event.group_id), event_id)
    return bool(current and current.creator_user_id == int(event.user_id))


def _event_card(
    summary: EventSummary,
    *,
    draft_assignments: tuple[EventTeamDraft, ...] = (),
    include_lineup: bool = False,
) -> CommunityCard:
    event = summary.event
    draft_by_user = {item.user_id: item.team_key for item in draft_assignments}
    team_counts = {item.team_key: 0 for item in summary.teams}
    team_members: dict[str, list[str]] = {item.team_key: [] for item in summary.teams}
    unassigned: list[str] = []
    for participant in summary.participants:
        if participant.signup_status != "registered":
            continue
        team_key = draft_by_user.get(participant.user_id, participant.team_key)
        if team_key in team_counts:
            team_counts[team_key] += 1
            team_members[team_key].append(participant.nick_snapshot or f"用户{participant.user_id}")
        else:
            unassigned.append(participant.nick_snapshot or f"用户{participant.user_id}")
    overview = [
        f"时间：{_event_local_time(event)}",
        f"状态：{event_status_label(event.status)}",
        f"报名：{summary.registered_count}"
        + (f"/{event.capacity}" if event.capacity is not None else "")
        + (f"，候补 {summary.waitlisted_count}" if summary.waitlisted_count else ""),
    ]
    if event.registration_deadline is not None:
        deadline = datetime.fromtimestamp(event.registration_deadline, ZoneInfo(event.timezone)).strftime(
            "%m-%d %H:%M"
        )
        overview.append(f"截止：{deadline}")
    if event.description:
        overview.append(f"说明：{event.description[:160]}")
    if summary.leave_count:
        overview.append(f"请假：{summary.leave_count}")
    if event.result_text:
        overview.append(f"结果：{event.result_text[:160]}")
    if event.mvp_user_id:
        mvp = next(
            (
                item.nick_snapshot or f"用户{item.user_id}"
                for item in summary.participants
                if item.user_id == event.mvp_user_id
            ),
            f"用户{event.mvp_user_id}",
        )
        overview.append(f"MVP：{mvp}")
    sections: list[CardSection] = [CardSection("活动", tuple(overview))]
    if summary.teams:
        team_lines = []
        for team in summary.teams:
            count = team_counts.get(team.team_key, 0)
            maximum = f"/{team.capacity}" if team.capacity is not None else ""
            suffix = ""
            if include_lineup:
                names = "、".join(team_members.get(team.team_key, [])[:20])
                suffix = f"：{names}" if names else ""
            team_lines.append(f"{team.display_name}：{count}{maximum}{suffix}"[:240])
        if include_lineup and unassigned:
            team_lines.append("未分组：" + "、".join(unassigned[:20]))
        sections.append(CardSection("分组草稿" if draft_assignments else "队伍", tuple(team_lines)))
    footer = {
        "draft": f"管理员发送“/活动 开放 {event.id}”后开始报名。",
        "open": "发送“报名”或“报名 火”；取消可发送“取消报名”。",
        "closed": "报名已经关闭。已报名成员可在活动开始时发送“签到”。",
        "running": "已报名成员可以发送“签到”。",
        "completed": "活动已结束。",
        "cancelled": "活动已取消。",
    }.get(event.status, "")
    if draft_assignments:
        footer = f"这是待确认分组；管理员发送“/活动 确认分组 {event.id}”后生效。"
    return CommunityCard(
        title=f"活动 #{event.id} · {event.title}",
        subtitle=event_status_label(event.status),
        sections=tuple(sections),
        footer=footer,
        accent="warm",
    )


def _event_list_card(events: list[CommunityEvent]) -> CommunityCard:
    if not events:
        return CommunityCard(
            title=PROFILE.community.event_title,
            sections=(CardSection("", ("目前没有活动。",)),),
        )
    lines = tuple(
        f"#{item.id} {item.title}｜{_event_local_time(item)}｜{event_status_label(item.status)}"
        for item in events[:20]
    )
    return CommunityCard(
        title=PROFILE.community.event_title,
        sections=(CardSection("近期活动", lines),),
        footer="发送“/活动 编号”查看详情。",
    )


async def _resolve_event_id(
    group_id: int,
    event_id: int,
    *,
    purpose: str,
    event_hint: str = "",
) -> int:
    if event_id > 0:
        return event_id
    event = await get_event_service().resolve_context_event(group_id, purpose=purpose, event_hint=event_hint)
    return event.id


async def _handle_event(bot: Bot, event: GroupMessageEvent, action: str, args: dict) -> None:
    if not _SETTINGS.features.event_center:
        await _send_text(bot, event, "本群尚未开启活动中心。")
        return
    group_id = int(event.group_id)
    user_id = int(event.user_id)
    service = get_event_service()
    repository = get_repository()
    now = time.time()

    if action == "invalid":
        await _send_text(
            bot,
            event,
            str(args.get("reason") or "活动命令格式不正确。可用：/活动 列表、/活动 创建、报名、签到。"),
        )
        return

    if action == "list":
        items = await repository.list_events(group_id, limit=20)
        await send_community_card(
            bot, event, _event_list_card(items), sender_uid=user_id, delivery_mode="quote"
        )
        return

    if action == "current":
        items = await repository.list_events(
            group_id, statuses=("draft", "open", "closed", "running"), limit=20
        )
        await send_community_card(
            bot,
            event,
            _event_list_card(items),
            sender_uid=user_id,
            delivery_mode="quote",
        )
        return

    if action == "create_help":
        await _send_text(
            bot,
            event,
            '创建格式：/活动 创建 "活动名称" 2026-08-16 20:00 '
            "截止19:30 容量30 描述活动说明\n"
            "要塞预设：/活动 创建要塞 2026-08-16 20:00 截止19:30 容量30",
        )
        return

    if action == "create":
        if not (_is_group_operator(event) or _SETTINGS.event_allow_member_create):
            await _send_text(bot, event, "活动创建仅群主、群管理员或配置管理员可用。")
            return
        try:
            start_at = parse_local_datetime(str(args["date"]), str(args["time"]), _SETTINGS.timezone)
            deadline = None
            if args.get("deadline_time"):
                deadline = parse_local_datetime(
                    str(args.get("deadline_date") or args["date"]),
                    str(args["deadline_time"]),
                    _SETTINGS.timezone,
                )
            end_at = None
            if args.get("end_time"):
                end_at = parse_local_datetime(
                    str(args.get("end_date") or args["date"]),
                    str(args["end_time"]),
                    _SETTINGS.timezone,
                )
            created, _ = await service.create_draft(
                group_id,
                user_id,
                title=str(args["title"]),
                start_at=start_at,
                description=str(args.get("description", "")),
                registration_deadline=deadline,
                end_at=end_at,
                capacity=int(args["capacity"]) if args.get("capacity") is not None else None,
                recurrence_rule=str(args.get("recurrence_rule", "")),
                preset=str(args.get("preset", "")),
                now=now,
            )
        except (KeyError, TypeError, ValueError) as exc:
            await _send_text(bot, event, str(exc))
            return
        await send_community_card(
            bot,
            event,
            _event_card(await service.summary(group_id, created.id)),
            sender_uid=user_id,
        )
        return

    event_id = int(args.get("event_id", 0) or 0)
    if action in {"detail", "lineup"}:
        if event_id <= 0:
            await _send_text(bot, event, "请带活动编号。")
            return
        try:
            summary = await service.summary(group_id, event_id)
        except EventError as exc:
            await _send_text(bot, event, str(exc))
            return
        await send_community_card(
            bot,
            event,
            _event_card(summary, include_lineup=action == "lineup"),
            sender_uid=user_id,
        )
        return

    management_actions = {
        "edit",
        "set_teams",
        "open",
        "close",
        "close_registration",
        "cancel",
        "complete",
        "assign_team",
        "auto_balance",
        "confirm_teams",
        "admin_checkin",
        "result",
        "mvp",
        "recurrence",
    }
    if action == "open" and not _is_group_operator(event):
        await _send_text(bot, event, "开放活动需要群主、群管理员或配置管理员确认。")
        return
    if action in management_actions:
        if event_id <= 0 or not await _can_manage_event(event, event_id):
            await _send_text(bot, event, "该操作仅活动创建者、群主、群管理员或配置管理员可用。")
            return

    try:
        if action == "edit":
            current = await service.require_event(group_id, event_id)
            changes: dict[str, object] = {}
            for key in ("title", "description", "capacity"):
                if key in args:
                    changes[key] = args[key]
            if args.get("start_date") and args.get("start_time"):
                changes["start_at"] = parse_local_datetime(
                    str(args["start_date"]), str(args["start_time"]), current.timezone
                )
            if args.get("deadline_time"):
                changes["registration_deadline"] = parse_local_datetime(
                    str(
                        args.get("deadline_date")
                        or datetime.fromtimestamp(current.start_at, ZoneInfo(current.timezone)).date()
                    ),
                    str(args["deadline_time"]),
                    current.timezone,
                )
            if args.get("end_time"):
                changes["end_at"] = parse_local_datetime(
                    str(
                        args.get("end_date")
                        or datetime.fromtimestamp(current.start_at, ZoneInfo(current.timezone)).date()
                    ),
                    str(args["end_time"]),
                    current.timezone,
                )
            updated = await service.edit(group_id, user_id, event_id, changes, now=now)
            await send_community_card(
                bot,
                event,
                _event_card(await service.summary(group_id, updated.id)),
                sender_uid=user_id,
            )
            return
        if action == "set_teams":
            raw = list(args.get("teams") or [])
            teams = [
                (
                    str(item.get("display_name") or item.get("name") or ""),
                    int(item["capacity"]) if item.get("capacity") is not None else None,
                )
                for item in raw
            ]
            await service.set_teams(group_id, user_id, event_id, teams, now=now)
            await send_community_card(
                bot,
                event,
                _event_card(await service.summary(group_id, event_id)),
                sender_uid=user_id,
            )
            return
        if action == "open":
            updated = await service.open_registration(group_id, user_id, event_id, now=now)
            await send_community_card(
                bot,
                event,
                _event_card(await service.summary(group_id, updated.id)),
                sender_uid=user_id,
            )
            return
        if action in {"close", "close_registration"}:
            updated = await service.close_registration(group_id, user_id, event_id, now=now)
            await send_community_card(
                bot,
                event,
                _event_card(await service.summary(group_id, updated.id)),
                sender_uid=user_id,
            )
            return
        if action == "cancel":
            updated = await service.cancel(
                group_id,
                user_id,
                event_id,
                reason=str(args.get("note", "")),
                now=now,
            )
            await send_community_card(
                bot,
                event,
                _event_card(await service.summary(group_id, updated.id)),
                sender_uid=user_id,
            )
            return
        if action == "complete":
            updated = await service.complete(group_id, user_id, event_id, now=now)
            await send_community_card(
                bot,
                event,
                _event_card(await service.summary(group_id, updated.id), include_lineup=True),
                sender_uid=user_id,
            )
            return
        if action == "auto_balance":
            drafts = await service.auto_balance(group_id, user_id, event_id, now=now)
            await send_community_card(
                bot,
                event,
                _event_card(
                    await service.summary(group_id, event_id),
                    draft_assignments=tuple(drafts),
                    include_lineup=True,
                ),
                sender_uid=user_id,
            )
            return
        if action == "confirm_teams":
            await service.confirm_teams(group_id, user_id, event_id, now=now)
            await send_community_card(
                bot,
                event,
                _event_card(await service.summary(group_id, event_id), include_lineup=True),
                sender_uid=user_id,
            )
            return
        if action == "assign_team":
            target = int(args.get("target_user_id", 0) or 0) or _first_at_target(event, bot)
            if target <= 0:
                await _send_text(bot, event, "请明确 @ 或写出需要分组的 QQ 号。")
                return
            participant = await service.assign_team(
                group_id,
                user_id,
                event_id,
                target,
                str(args.get("team", "")),
                now=now,
            )
            await _send_text(bot, event, f"已把 {participant.nick_snapshot} 分到指定队伍。")
            return
        if action == "admin_checkin":
            target = int(args.get("target_user_id", 0) or 0) or _first_at_target(event, bot)
            if target <= 0:
                await _send_text(bot, event, "请明确 @ 或写出需要补签的 QQ 号。")
                return
            participant = await service.check_in(
                group_id,
                event_id,
                target,
                actor_user_id=user_id,
                now=now,
            )
            await _send_text(bot, event, f"已为 {participant.nick_snapshot} 补签。")
            return
        if action == "result":
            updated = await service.set_result(
                group_id,
                user_id,
                event_id,
                str(args.get("result_text", "")),
                now=now,
            )
            await _send_text(bot, event, f"活动 #{updated.id} 的结果已记录。")
            return
        if action == "mvp":
            target = int(args.get("target_user_id", 0) or 0) or _first_at_target(event, bot)
            if target <= 0:
                await _send_text(bot, event, "请明确 @ 或写出 MVP 的 QQ 号。")
                return
            await service.set_mvp(group_id, user_id, event_id, target, now=now)
            await _send_text(bot, event, "MVP 已记录。")
            return
        if action == "recurrence":
            updated = await service.edit(
                group_id,
                user_id,
                event_id,
                {"recurrence_rule": str(args.get("recurrence_rule", ""))},
                now=now,
            )
            await _send_text(
                bot,
                event,
                "周期活动已关闭。"
                if not updated.recurrence_rule
                else f"周期已设为 {updated.recurrence_rule}。",
            )
            return

        if action in {"register", "register_other"}:
            resolved_id = await _resolve_event_id(
                group_id,
                event_id,
                purpose="signup",
                event_hint=str(args.get("event_hint", "")),
            )
            target = user_id
            actor = user_id
            if action == "register_other":
                if not (
                    _is_group_operator(event)
                    or _SETTINGS.event_allow_member_register_others
                    or await _can_manage_event(event, resolved_id)
                ):
                    await _send_text(bot, event, "普通成员不能替别人报名。")
                    return
                target = int(args.get("target_user_id", 0) or 0) or _first_at_target(event, bot)
                if target <= 0:
                    await _send_text(bot, event, "请明确报名对象。")
                    return
            nick = await _member_nick(bot, group_id, target)
            result = await service.register(
                group_id,
                resolved_id,
                target,
                nick,
                preference=str(args.get("preference", "")),
                registered_by_user_id=actor,
                now=now,
            )
            status = "候补" if result.participant.signup_status == "waitlisted" else "报名成功"
            await _send_text(bot, event, f"{nick}：{status}（活动 #{resolved_id}）。")
            return
        if action in {"cancel_registration", "leave"}:
            resolved_id = await _resolve_event_id(group_id, event_id, purpose="current")
            result = await service.withdraw(
                group_id,
                resolved_id,
                user_id,
                actor_user_id=user_id,
                leave=action == "leave",
                note=str(args.get("note", "")),
                now=now,
            )
            text = "已登记请假。" if action == "leave" else "已取消报名。"
            if result.promoted is not None:
                text += "候补首位已自动转正。"
            await _send_text(bot, event, text)
            return
        if action == "checkin":
            resolved_id = await _resolve_event_id(group_id, event_id, purpose="checkin")
            participant = await service.check_in(
                group_id,
                resolved_id,
                user_id,
                actor_user_id=user_id,
                now=now,
            )
            await _send_text(
                bot,
                event,
                "签到成功。" if participant.attendance_status == "present" else "已签到，记录为迟到。",
            )
            return
    except ValueError as exc:
        await _send_text(bot, event, str(exc))
        return

    await _send_text(bot, event, "活动命令格式不正确。")


async def capture_report_message(bot: Bot, event: GroupMessageEvent, text: str, nick: str) -> bool:
    """Store only ordinary text that has already passed the main moderation pipeline."""
    if not _SETTINGS.features.group_reports or not is_ready():
        return False
    value = " ".join((text or "").split())
    if (
        not value
        or int(event.user_id) == int(bot.self_id)
        or value.startswith(("/", "／"))
        or parse_community_command(value) is not None
        or _is_report_control_message(event, value)
        or is_blacklisted(value)[0]
        or check_ad(value)[0]
    ):
        return False
    return await get_report_service().capture(
        ReportMessage(
            group_id=int(event.group_id),
            message_id=int(event.message_id),
            user_id=int(event.user_id),
            nick_snapshot=nick,
            content=value,
            reply_to_message_id=reply_message_id(event),
            eligible_for_quote=True,
            created_at=float(getattr(event, "time", 0) or time.time()),
        )
    )


@community_matcher.handle()
async def _(bot: Bot, event: GroupMessageEvent, matcher: Matcher):
    if not is_group_enabled(int(event.group_id)):
        return
    command = parse_community_command(event.get_plaintext())
    if command is None:
        return
    # Every recognized community command is terminal, including malformed commands,
    # so state-changing intent can never fall through to conversational AI.
    # This is an instance method; calling it on the matcher class crashes and lets
    # recognized community commands fall through to the conversational handler.
    matcher.stop_propagation()
    if not is_ready():
        logger.warning(f"community command rejected runtime_error={startup_error() or 'not_ready'}")
        await outbound.matcher_finish(
            community_matcher,
            build_safe_message("社区模块尚未就绪，请联系管理员。"),
            source="community.not_ready",
        )
        return
    if command.namespace == "privacy":
        await _handle_privacy(bot, event, command.action, command.args)
    elif command.namespace == "highlight":
        await _handle_highlight(bot, event, command.action, command.args)
    elif command.namespace == "report":
        await _handle_report(bot, event, command.action)
    elif command.namespace == "event":
        await _handle_event(bot, event, command.action, command.args)
    elif command.namespace in {
        "poll",
        "achievement",
        "pet",
        "knowledge",
        "capsule",
        "game",
        "waifu",
        "husbando",
        "genshin_quiz",
        "genshin_account",
        "affinity",
        "encounters",
        "collection",
        "birthdays",
        "fate_test",
        "popularity_cup",
        "meme",
        "voice",
    }:
        from .community_extended_plugin import handle_extended_command

        await handle_extended_command(bot, event, command.namespace, command.action, command.args)
    else:
        await _handle_community(bot, event, command.action, command.args)
    await community_matcher.finish()


async def can_proactively_interact(group_id: int, user_id: int) -> bool:
    """Return the member's group-scoped proactive-interaction preference."""
    if not is_ready() or not _SETTINGS.features.privacy_center:
        return True
    return await get_privacy_service().can_proactively_interact(group_id, user_id)


async def claim_passive_social_action(
    group_id: int,
    user_id: int,
    *,
    reactions_enabled: bool,
    proactive_text_enabled: bool = True,
    serious: bool = False,
    crisis: bool = False,
    conflict: bool = False,
) -> SocialAction:
    """Apply privacy and one group cooldown before a proactive social action."""
    allowed = await can_proactively_interact(group_id, user_id)
    context = SocialActionContext(
        user_allows_proactive=allowed,
        cooldown_active=False,
        serious=serious,
        crisis=crisis,
        conflict=conflict,
        reactions_enabled=reactions_enabled,
        proactive_text_enabled=proactive_text_enabled,
    )
    action = choose_social_action(context)
    if action is SocialAction.SILENT:
        return action
    claimed = await get_extended_repository().consume_media_quota(
        group_id,
        user_id,
        "social_action",
        cooldown_seconds=_SETTINGS.social_action_cooldown_seconds,
    )
    return action if claimed else SocialAction.SILENT


def help_lines() -> tuple[str, ...]:
    """Expose only feature entries that are active in this deployment."""
    lines = ["- 隐私中心：/隐私状态"]
    if _SETTINGS.features.highlights:
        lines.append("- 名场面：回复消息说“收录名场面”")
    if _SETTINGS.features.group_reports:
        lines.append("- 群报：/群报 今天")
    if _SETTINGS.features.event_center:
        lines.append("- 活动：/活动 列表")
    from .community_extended_plugin import extended_help_lines

    lines.extend(extended_help_lines())
    return tuple(lines)
