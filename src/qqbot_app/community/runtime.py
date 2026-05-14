"""Initialized community services, loaded only when the master switch is on."""

from __future__ import annotations

import asyncio
import base64
import time
from pathlib import Path

from nonebot.log import logger

from ..config import get_settings
from .achievements import AchievementService
from .affinity import AffinityService
from .audit import AuditService
from .birthdays import BirthdayService
from .capsules import CapsuleService
from .collection import CollectionService
from .config import get_community_settings
from .domain_events import DomainEventService
from .encounters import EncounterService
from .events import EventService
from .extended_repository import ExtendedCommunityRepository
from .fate_test import FateTestService
from .games import GameService
from .genshin_accounts import GenshinAccountService
from .genshin_client import EnkaClient
from .genshin_quiz import GenshinQuizService
from .genshin_repository import GenshinRepository
from .highlights import HighlightService
from .husbando import HusbandoService, load_husbando_roster
from .jobs import register_handler
from .knowledge import KnowledgeService
from .media_actions import MediaActionService
from .migrations import run_migrations
from .models import JobResult
from .pet import GroupPetService
from .polls import PollService
from .popularity_cup import PopularityCupService
from .privacy import PrivacyService
from .reports import ReportService
from .repository import CommunityRepository
from .scheduler import CommunityScheduler
from .waifu import WaifuService, load_roster

_repository = CommunityRepository()
_extended_repository = ExtendedCommunityRepository()
_audit = AuditService(_repository)
_privacy = PrivacyService(_repository, _audit)
_domain_events = DomainEventService(_extended_repository)
_highlights = HighlightService(_repository, _privacy, _audit, _domain_events)
_events = EventService(_repository, _audit, _domain_events)
_reports = ReportService(
    _repository,
    _privacy,
    _audit,
    event_facts=_events.report_facts,
    group_preferences=_extended_repository.get_group_preferences,
)
_achievements = AchievementService(_extended_repository, _audit)
_pet = GroupPetService(_extended_repository, _repository, _audit, _domain_events)
_polls = PollService(_extended_repository, _repository, _audit, _domain_events)
_knowledge = KnowledgeService(_extended_repository, _audit, _domain_events)
_capsules = CapsuleService(_extended_repository, _repository, _audit, _domain_events)
_games = GameService(_extended_repository, _repository, _privacy, _audit, _domain_events)
_waifu = WaifuService(_extended_repository)
_popularity_cup = PopularityCupService(_polls, load_roster)
_affinity = AffinityService(_extended_repository, load_roster, load_husbando_roster)
_birthdays = BirthdayService(_extended_repository, load_roster, load_husbando_roster)
_encounters = EncounterService(load_roster)
_collection = CollectionService(
    _extended_repository, {"waifu": load_roster, "husbando": load_husbando_roster}
)
_husbando = HusbandoService(_extended_repository)
_fate_test = FateTestService(load_roster)
_genshin_quiz = GenshinQuizService(_extended_repository, _audit)
_genshin_repository = GenshinRepository()
_genshin_account = GenshinAccountService(_genshin_repository, EnkaClient(_genshin_repository), _privacy)
_media_actions = MediaActionService(_extended_repository)
_scheduler = CommunityScheduler(_repository)
_ready = False
_startup_error = ""


async def initialize() -> tuple[int, ...]:
    """Migrate once after the shared application database is connected."""
    global _ready, _startup_error
    try:
        applied = await run_migrations()
        settings = get_community_settings()
        await _achievements.initialize()
        if settings.features.knowledge_base:
            await _knowledge.initialize()
        _domain_events.register_consumer("achievements", _consume_achievement_event)
        _domain_events.register_consumer("group_pet", _consume_pet_event)
        _polls.register_action_handler("select_report_theme", _apply_report_theme)
        _polls.register_action_handler("select_next_game", _apply_next_game)
        _polls.register_action_handler("select_event_time", _apply_event_time)
        _polls.register_action_handler("select_pet_story_choice", _pet.apply_story_poll)
        replayed = await _domain_events.replay_pending(consumer_names=("achievements", "group_pet"))
        if any(replayed.values()):
            logger.info(f"community replayed domain events counts={replayed}")
        _privacy.register_clear_hook(_highlights.clear_user_data)
        _privacy.register_update_hook(_highlights.apply_privacy_update)
        _privacy.register_export_hook("highlights", _highlights.export_user_data)
        _privacy.register_export_hook("votes", _highlights.export_user_votes)
        _privacy.register_clear_hook(_reports.clear_user_data)
        _privacy.register_update_hook(_reports.apply_privacy_update)
        _privacy.register_export_hook("report_buffer", _reports.export_user_data)
        _privacy.register_export_hook("event_participation", _events.export_user_data)
        _privacy.register_clear_hook(_achievements.clear_user_data)
        _privacy.register_export_hook("achievements", _achievements.export_user_data)
        _privacy.register_clear_hook(_knowledge.clear_user_data)
        _privacy.register_export_hook("knowledge", _knowledge.export_user_data)
        _privacy.register_clear_hook(_capsules.clear_user_data)
        _privacy.register_export_hook("capsules", _capsules.export_user_data)
        _privacy.register_clear_hook(_polls.clear_user_data)
        _privacy.register_export_hook("polls", _polls.export_user_data)
        _privacy.register_clear_hook(_pet.clear_user_data)
        _privacy.register_export_hook("pet_contributions", _pet.export_user_data)
        _privacy.register_clear_hook(_games.clear_user_data)
        _privacy.register_export_hook("games", _games.export_user_data)
        _privacy.register_clear_hook(_affinity.clear_user_data)
        _privacy.register_export_hook("affinity", _affinity.export_user_data)
        _privacy.register_clear_hook(_birthdays.clear_user_data)
        _privacy.register_export_hook("birthdays", _birthdays.export_user_data)
        _privacy.register_clear_hook(_waifu.clear_user_data)
        _privacy.register_export_hook("waifu", _waifu.export_user_data)
        _privacy.register_clear_hook(_collection.clear_user_data)
        _privacy.register_export_hook("collection", _collection.export_user_data)
        _privacy.register_export_hook("collection_sets", _extended_repository.export_user_collection_sets)
        _privacy.register_clear_hook(_husbando.clear_user_data)
        _privacy.register_export_hook("husbando", _husbando.export_user_data)
        _privacy.register_clear_hook(_extended_repository.clear_user_theme_results)
        _privacy.register_export_hook("partner_themes", _extended_repository.export_user_theme_results)
        _privacy.register_clear_hook(_genshin_quiz.clear_user_data)
        _privacy.register_export_hook("genshin_quiz", _genshin_quiz.export_user_data)
        _privacy.register_clear_hook(_genshin_account.clear_user_data)
        _privacy.register_update_hook(_genshin_account.apply_privacy_update)
        _privacy.register_export_hook("genshin_account", _genshin_account.export_user_data)
        register_handler("highlight.essence.remove", _remove_highlight_essence, replace=True)
        register_handler("report.generate", _generate_report, replace=True)
        register_handler("event.reminder", _event_reminder, replace=True)
        register_handler("event.registration.close", _event_registration_close, replace=True)
        register_handler("event.start", _event_start, replace=True)
        register_handler("event.attendance.close", _event_attendance_close, replace=True)
        register_handler("event.recurrence.create", _event_recurrence_create, replace=True)
        register_handler("poll.close", _poll_close, replace=True)
        register_handler("pet.season.start", _pet_season_start, replace=True)
        register_handler("pet.season.end", _pet_season_end, replace=True)
        register_handler("capsule.deliver", _capsule_deliver, replace=True)
        register_handler("game.reveal", _game_reveal, replace=True)
        register_handler("game.timeout", _game_timeout, replace=True)
    except Exception as exc:
        _ready = False
        _startup_error = type(exc).__name__
        raise
    _ready = True
    _startup_error = ""
    logger.info(f"community initialized migrations={list(applied)}")
    return applied


async def shutdown() -> None:
    global _ready
    await stop_quiz_pacer()
    await _scheduler.stop()
    _ready = False


# ---- Genshin quiz pacer ---------------------------------------------
# The sessions table is the only source of truth: a 1s loop advances due
# sessions through ask/reveal/settle, so restarts resume without resending.
_quiz_pacer_task: asyncio.Task | None = None
_quiz_pacer_stop: asyncio.Event | None = None


async def start_quiz_pacer(bot) -> bool:
    global _quiz_pacer_task, _quiz_pacer_stop
    features = get_community_settings().features
    if not (features.enabled and (features.genshin_quiz or features.quote_quiz)):
        return False
    if _quiz_pacer_task is not None and not _quiz_pacer_task.done():
        return False
    _quiz_pacer_stop = asyncio.Event()
    _quiz_pacer_task = asyncio.create_task(_quiz_pacer_loop(bot), name="genshin-quiz-pacer")
    logger.info("genshin quiz pacer started")
    return True


async def stop_quiz_pacer() -> None:
    global _quiz_pacer_task, _quiz_pacer_stop
    task = _quiz_pacer_task
    if task is None:
        return
    if _quiz_pacer_stop is not None:
        _quiz_pacer_stop.set()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    _quiz_pacer_task = None
    _quiz_pacer_stop = None
    logger.info("genshin quiz pacer stopped")


async def run_quiz_tick(bot, *, now: float | None = None) -> int:
    """Advance every due quiz session once; returns handled session count."""
    features = get_community_settings().features
    if not (features.enabled and (features.genshin_quiz or features.quote_quiz)):
        return 0
    from ..plugin import outbound
    from ..plugin.delivery import build_safe_message

    timestamp = time.time() if now is None else now
    group_ids = await _genshin_quiz.collect_due(now=timestamp)
    handled = 0
    for group_id in group_ids:
        session = await _extended_repository.get_quiz_session(group_id)
        if session is None:
            continue
        if not (features.quote_quiz if session.state.get("game") == "quote" else features.genshin_quiz):
            continue
        action = await _genshin_quiz.tick(group_id, now=time.time())
        if action is None:
            continue
        try:
            await outbound.send_group(
                bot,
                group_id,
                build_safe_message(str(action["text"])),
                source="community.genshin_quiz",
                delivery_key=str(action["delivery_key"]),
            )
            outcome = "sent"
        except outbound.DeliveryUncertain:
            # The question may already be on the wire; the round burns instead
            # of risking a resend, and the game continues with the next one.
            outcome = "uncertain"
        except outbound.DeliveryBlocked:
            outcome = "failed"
        except Exception as exc:
            logger.warning(f"genshin quiz send failed group={group_id} error={type(exc).__name__}")
            outcome = "failed"
        notice = await _genshin_quiz.report_delivery(group_id, action, outcome, now=time.time())
        if notice is not None and notice.get("kind") == "skip":
            try:
                await outbound.send_group(
                    bot,
                    group_id,
                    build_safe_message(str(notice["text"])),
                    source="community.genshin_quiz.skip",
                    delivery_key=str(notice["delivery_key"]),
                )
            except (outbound.DeliveryUncertain, outbound.DeliveryBlocked):
                pass
            except Exception as exc:
                logger.warning(f"genshin quiz skip notice failed group={group_id} error={type(exc).__name__}")
        handled += 1
    return handled


async def _quiz_pacer_loop(bot) -> None:
    stop_event = _quiz_pacer_stop
    assert stop_event is not None
    while not stop_event.is_set():
        try:
            await run_quiz_tick(bot)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"genshin quiz tick failed error={type(exc).__name__}")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=1.0)
        except TimeoutError:
            pass


def is_ready() -> bool:
    return _ready


def startup_error() -> str:
    return _startup_error


def get_repository() -> CommunityRepository:
    return _repository


def get_audit_service() -> AuditService:
    return _audit


def get_privacy_service() -> PrivacyService:
    return _privacy


def get_scheduler() -> CommunityScheduler:
    return _scheduler


def get_highlight_service() -> HighlightService:
    return _highlights


def get_report_service() -> ReportService:
    return _reports


def get_event_service() -> EventService:
    return _events


def get_extended_repository() -> ExtendedCommunityRepository:
    return _extended_repository


def get_domain_event_service() -> DomainEventService:
    return _domain_events


def get_poll_service() -> PollService:
    return _polls


def get_achievement_service() -> AchievementService:
    return _achievements


def get_pet_service() -> GroupPetService:
    return _pet


def get_knowledge_service() -> KnowledgeService:
    return _knowledge


def get_capsule_service() -> CapsuleService:
    return _capsules


def get_game_service() -> GameService:
    return _games


def get_birthdays_service() -> BirthdayService:
    return _birthdays


def get_waifu_service() -> WaifuService:
    return _waifu


def get_popularity_cup_service() -> PopularityCupService:
    return _popularity_cup


def get_affinity_service() -> AffinityService:
    return _affinity


def get_encounter_service() -> EncounterService:
    return _encounters


def get_collection_service() -> CollectionService:
    return _collection


def get_husbando_service() -> HusbandoService:
    return _husbando


def get_fate_test_service() -> FateTestService:
    return _fate_test


def get_genshin_account_service() -> GenshinAccountService:
    return _genshin_account


def get_genshin_quiz_service() -> GenshinQuizService:
    return _genshin_quiz


def get_media_action_service() -> MediaActionService:
    return _media_actions


async def _apply_report_theme(summary) -> None:
    winner = str(summary.poll.result.get("winner", ""))
    labels = {item.option_key: item.label for item in summary.options}
    if winner not in labels:
        return
    await _extended_repository.set_group_preference(summary.poll.group_id, "report_theme", labels[winner])
    await _audit.record(
        summary.poll.group_id,
        0,
        "poll.action.report_theme",
        object_type="poll",
        object_id=str(summary.poll.id),
        details={"winner": winner},
    )


async def _apply_next_game(summary) -> None:
    winner = str(summary.poll.result.get("winner", ""))
    labels = {item.option_key: item.label for item in summary.options}
    if winner not in labels:
        return
    await _extended_repository.set_group_preference(summary.poll.group_id, "next_game", labels[winner])
    await _audit.record(
        summary.poll.group_id,
        0,
        "poll.action.next_game",
        object_type="poll",
        object_id=str(summary.poll.id),
        details={"winner": winner},
    )


async def _apply_event_time(summary) -> None:
    winner = str(summary.poll.result.get("winner", ""))
    payload = summary.poll.action_payload
    event_id = int(payload.get("event_id", 0) or 0)
    option_times = payload.get("option_times") or {}
    try:
        start_at = float(option_times[winner])
    except (KeyError, TypeError, ValueError):
        return
    if event_id <= 0:
        return
    try:
        await _events.edit(
            summary.poll.group_id,
            0,
            event_id,
            {"start_at": start_at},
        )
    except Exception as exc:
        logger.warning(
            f"community poll event-time action failed poll={summary.poll.id} error={type(exc).__name__}"
        )
        return
    await _audit.record(
        summary.poll.group_id,
        0,
        "poll.action.event_time",
        object_type="event",
        object_id=str(event_id),
        details={"poll_id": summary.poll.id, "winner": winner},
    )


async def _consume_achievement_event(event) -> None:
    from .config import get_community_settings

    if get_community_settings().features.achievements:
        await _achievements.consume_event(event)


async def _consume_pet_event(event) -> None:
    from .config import get_community_settings

    if get_community_settings().features.group_pet:
        await _pet.consume_event(event)


async def _remove_highlight_essence(job, bot) -> JobResult:
    try:
        highlight_id = int(job.payload.get("highlight_id", 0) or 0)
        message_id = int(job.payload.get("message_id", 0) or 0)
    except (TypeError, ValueError):
        return JobResult(False, retryable=False, error_type="invalid_payload")
    if highlight_id <= 0 or message_id <= 0:
        return JobResult(False, retryable=False, error_type="invalid_payload")
    try:
        await bot.call_api("delete_essence_msg", message_id=message_id)
    except Exception as exc:
        return JobResult(False, retryable=True, error_type=type(exc).__name__)
    await _repository.set_highlight_essence_synced(job.group_id, highlight_id, False)
    await _audit.record(
        job.group_id,
        0,
        "highlight.essence_removed",
        object_type="highlight",
        object_id=str(highlight_id),
    )
    return JobResult(True)


async def _generate_report(job, bot) -> JobResult:
    from time import time

    from ..config import get_settings
    from ..plugin import outbound
    from ..plugin.ai_client import chat_completion
    from ..plugin.delivery import (
        send_group_text_or_memo,
        send_private_text_or_memo,
    )
    from .config import get_community_settings

    if not get_community_settings().features.group_reports:
        return JobResult(False, retryable=False, error_type="feature_disabled")

    report_type = str(job.payload.get("report_type", ""))
    try:
        period_start = float(job.payload["period_start"])
        period_end = float(job.payload["period_end"])
    except (KeyError, TypeError, ValueError):
        return JobResult(False, retryable=False, error_type="invalid_payload")
    if report_type not in {"daily", "weekly"} or period_end <= period_start:
        return JobResult(False, retryable=False, error_type="invalid_payload")

    async def llm(messages, group_id):
        return await chat_completion(
            messages,
            temperature=0.4,
            max_tokens=700,
            profile="default",
            group_id=group_id,
            thinking="disabled",
        )

    report = await _reports.generate(
        job.group_id,
        report_type,
        period_start,
        period_end,
        llm=llm,
    )
    settings = get_settings()
    try:
        if settings.community.report_auto_publish:
            claimed = await _repository.claim_report_publication(job.group_id, report.id, 0, now=time())
            if not claimed:
                return JobResult(True)
            try:
                message_id = await send_group_text_or_memo(
                    bot,
                    job.group_id,
                    report.content_text,
                    source="community.report.publish",
                    delivery_key=f"report:{job.group_id}:{report.id}",
                )
            except (outbound.DeliveryBlocked, outbound.DeliveryUncertain):
                raise
            except Exception:
                await _repository.release_report_publication_claim(job.group_id, report.id)
                raise
            changed = await _repository.publish_report(job.group_id, report.id, message_id, now=time())
            if not changed:
                return JobResult(False, retryable=False, error_type="report_state_changed")
            await _audit.record(
                job.group_id,
                0,
                "report.published",
                object_type="group_report",
                object_id=str(report.id),
            )
            await _domain_events.emit(
                "report.published",
                job.group_id,
                0,
                object_type="group_report",
                object_id=str(report.id),
                source_id="auto-publish",
                payload={"report_type": report.report_type},
            )
        elif settings.admin_qq:
            await send_private_text_or_memo(
                bot,
                settings.admin_qq,
                f"群 {job.group_id} 的群报预览（不会自动发布）\n\n{report.content_text}",
                source="community.report.preview",
                delivery_key=f"report-preview:{job.group_id}:{report.id}:{settings.admin_qq}",
            )
            await _repository.mark_report_previewed(job.group_id, report.id, now=time())
    except (outbound.DeliveryBlocked, outbound.DeliveryUncertain) as exc:
        return JobResult(False, retryable=False, error_type=type(exc).__name__)
    except Exception as exc:
        return JobResult(False, retryable=True, error_type=type(exc).__name__)
    return JobResult(True)


async def _event_reminder(job, bot) -> JobResult:
    from .config import get_community_settings

    if not get_community_settings().features.event_center:
        return JobResult(False, retryable=False, error_type="feature_disabled")
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from nonebot.adapters.onebot.v11 import Message, MessageSegment

    try:
        event_id = int(job.payload.get("event_id", 0) or 0)
    except (TypeError, ValueError):
        return JobResult(False, retryable=False, error_type="invalid_payload")
    if event_id <= 0:
        return JobResult(False, retryable=False, error_type="invalid_payload")
    event = await _repository.get_event(job.group_id, event_id)
    if event is None or event.status in {"cancelled", "completed", "draft"}:
        return JobResult(False, retryable=False, error_type="event_not_active")
    try:
        scheduled_start = float(job.payload.get("scheduled_start", 0) or 0)
        minutes = int(job.payload.get("minutes_before", 0) or 0)
    except (TypeError, ValueError):
        return JobResult(False, retryable=False, error_type="invalid_payload")
    if scheduled_start <= 0 or minutes < 0:
        return JobResult(False, retryable=False, error_type="invalid_payload")
    if abs(event.start_at - scheduled_start) > 0.5:
        return JobResult(False, retryable=False, error_type="stale_schedule")
    participants = await _repository.list_event_participants(job.group_id, event_id, statuses=("registered",))
    local = datetime.fromtimestamp(event.start_at, ZoneInfo(event.timezone)).strftime("%m月%d日 %H:%M")
    message = Message()
    message.append(
        MessageSegment.text(
            f"【活动提醒 #{event.id}】{event.title}\n时间：{local}\n已报名：{len(participants)} 人"
        )
    )
    mention_mode = str(job.payload.get("mention_mode", "none"))
    if mention_mode == "participants" and 0 < len(participants) <= 30:
        allowed_ids: list[int] = []
        for participant in participants:
            if await _privacy.can_proactively_interact(job.group_id, participant.user_id):
                allowed_ids.append(participant.user_id)
        if allowed_ids:
            message.append(MessageSegment.text("\n"))
            for user_id in allowed_ids:
                message.append(MessageSegment.at(user_id))
                message.append(MessageSegment.text(" "))
    if minutes > 0:
        message.append(MessageSegment.text(f"\n距离开始还有约 {minutes} 分钟。"))
    claim_id = f"{event_id}:{scheduled_start:.3f}:{minutes}"
    from ..plugin import outbound

    delivery_key = f"event-reminder:{job.group_id}:{claim_id}"
    try:
        await outbound.send_group(
            bot,
            job.group_id,
            message,
            source="community.event.reminder",
            delivery_key=delivery_key,
        )
    except (outbound.DeliveryBlocked, outbound.DeliveryUncertain) as exc:
        return JobResult(False, retryable=False, error_type=type(exc).__name__)
    except Exception as exc:
        return JobResult(False, retryable=True, error_type=type(exc).__name__)
    await _audit.record(
        job.group_id,
        0,
        "event.reminder_sent",
        object_type="event",
        object_id=str(event_id),
        details={"minutes_before": minutes, "participant_count": len(participants)},
    )
    return JobResult(True)


async def _event_registration_close(job, bot) -> JobResult:
    from .config import get_community_settings

    if not get_community_settings().features.event_center:
        return JobResult(False, retryable=False, error_type="feature_disabled")
    del bot
    try:
        event_id = int(job.payload.get("event_id", 0) or 0)
    except (TypeError, ValueError):
        return JobResult(False, retryable=False, error_type="invalid_payload")
    if event_id <= 0:
        return JobResult(False, retryable=False, error_type="invalid_payload")
    event = await _repository.get_event(job.group_id, event_id)
    if event is None or event.status in {"cancelled", "completed", "draft"}:
        return JobResult(False, retryable=False, error_type="event_not_active")
    try:
        scheduled_deadline = float(job.payload.get("scheduled_deadline", 0) or 0)
    except (TypeError, ValueError):
        return JobResult(False, retryable=False, error_type="invalid_payload")
    if scheduled_deadline <= 0:
        return JobResult(False, retryable=False, error_type="invalid_payload")
    if event.registration_deadline is None or abs(event.registration_deadline - scheduled_deadline) > 0.5:
        return JobResult(False, retryable=False, error_type="stale_schedule")
    if event.status == "closed":
        return JobResult(True)
    changed = await _repository.close_event_registration(job.group_id, event_id)
    if changed is None:
        return JobResult(False, retryable=False, error_type="event_not_open")
    await _audit.record(
        job.group_id,
        0,
        "event.registration_closed",
        object_type="event",
        object_id=str(event_id),
    )
    return JobResult(True)


async def _event_start(job, bot) -> JobResult:
    from .config import get_community_settings

    if not get_community_settings().features.event_center:
        return JobResult(False, retryable=False, error_type="feature_disabled")
    from datetime import datetime
    from zoneinfo import ZoneInfo

    try:
        event_id = int(job.payload.get("event_id", 0) or 0)
    except (TypeError, ValueError):
        return JobResult(False, retryable=False, error_type="invalid_payload")
    if event_id <= 0:
        return JobResult(False, retryable=False, error_type="invalid_payload")
    current = await _repository.get_event(job.group_id, event_id)
    if current is None or current.status in {"cancelled", "completed", "draft"}:
        return JobResult(False, retryable=False, error_type="event_not_active")
    try:
        scheduled_start = float(job.payload.get("scheduled_start", 0) or 0)
    except (TypeError, ValueError):
        return JobResult(False, retryable=False, error_type="invalid_payload")
    if scheduled_start <= 0:
        return JobResult(False, retryable=False, error_type="invalid_payload")
    if abs(current.start_at - scheduled_start) > 0.5:
        return JobResult(False, retryable=False, error_type="stale_schedule")
    try:
        event = await _events.start(job.group_id, event_id, actor_user_id=0)
    except ValueError:
        return JobResult(False, retryable=False, error_type="event_not_startable")
    local = datetime.fromtimestamp(event.start_at, ZoneInfo(event.timezone)).strftime("%H:%M")
    return await _send_claimed_group_text(
        bot,
        job.group_id,
        object_type="event.start",
        object_id=f"{event.id}:{scheduled_start:.3f}",
        text=(f"【活动开始 #{event.id}】{event.title}\n原定时间：{local}\n已报名成员可以发送“签到”。"),
    )


async def _event_attendance_close(job, bot) -> JobResult:
    from .config import get_community_settings

    if not get_community_settings().features.event_center:
        return JobResult(False, retryable=False, error_type="feature_disabled")
    del bot
    try:
        event_id = int(job.payload.get("event_id", 0) or 0)
    except (TypeError, ValueError):
        return JobResult(False, retryable=False, error_type="invalid_payload")
    if event_id <= 0:
        return JobResult(False, retryable=False, error_type="invalid_payload")
    event = await _repository.get_event(job.group_id, event_id)
    if event is None or event.status in {"cancelled", "completed", "draft"}:
        return JobResult(False, retryable=False, error_type="event_not_active")
    try:
        scheduled_start = float(job.payload.get("scheduled_start", 0) or 0)
    except (TypeError, ValueError):
        return JobResult(False, retryable=False, error_type="invalid_payload")
    if scheduled_start <= 0:
        return JobResult(False, retryable=False, error_type="invalid_payload")
    if abs(event.start_at - scheduled_start) > 0.5:
        return JobResult(False, retryable=False, error_type="stale_schedule")
    await _events.close_attendance(job.group_id, event_id)
    return JobResult(True)


async def _event_recurrence_create(job, bot) -> JobResult:
    from .config import get_community_settings

    if not get_community_settings().features.event_center:
        return JobResult(False, retryable=False, error_type="feature_disabled")
    del bot
    try:
        event_id = int(job.payload.get("event_id", 0) or 0)
    except (TypeError, ValueError):
        return JobResult(False, retryable=False, error_type="invalid_payload")
    if event_id <= 0:
        return JobResult(False, retryable=False, error_type="invalid_payload")
    event = await _repository.get_event(job.group_id, event_id)
    if event is None or event.status == "cancelled":
        return JobResult(False, retryable=False, error_type="event_not_active")
    try:
        scheduled_start = float(job.payload.get("scheduled_start", 0) or 0)
    except (TypeError, ValueError):
        return JobResult(False, retryable=False, error_type="invalid_payload")
    if scheduled_start <= 0:
        return JobResult(False, retryable=False, error_type="invalid_payload")
    if abs(event.start_at - scheduled_start) > 0.5:
        return JobResult(False, retryable=False, error_type="stale_schedule")
    current_start = scheduled_start or event.start_at
    try:
        await _events.create_next_occurrence(
            job.group_id,
            event_id,
            current_start=current_start,
        )
    except ValueError:
        return JobResult(False, retryable=False, error_type="invalid_recurrence")
    except Exception as exc:
        return JobResult(False, retryable=True, error_type=type(exc).__name__)
    return JobResult(True)


async def _send_claimed_group_text(
    bot,
    group_id: int,
    *,
    object_type: str,
    object_id: str,
    text: str,
) -> JobResult:
    """Send one durable notification at most once per completed claim."""
    from ..plugin import outbound
    from ..plugin.delivery import build_safe_message

    try:
        await outbound.send_group(
            bot,
            group_id,
            build_safe_message(text),
            source=f"community.{object_type}",
            delivery_key=f"community:{group_id}:{object_type}:{object_id}",
        )
    except (outbound.DeliveryBlocked, outbound.DeliveryUncertain) as exc:
        return JobResult(False, retryable=False, error_type=type(exc).__name__)
    except Exception as exc:
        return JobResult(False, retryable=True, error_type=type(exc).__name__)
    return JobResult(True)


async def _poll_close(job, bot) -> JobResult:
    features = get_community_settings().features
    if not features.enabled or not (features.polls or features.popularity_cup):
        return JobResult(False, retryable=False, error_type="feature_disabled")
    try:
        poll_id = int(job.payload.get("poll_id", 0) or 0)
    except (TypeError, ValueError):
        return JobResult(False, retryable=False, error_type="invalid_payload")
    if poll_id <= 0:
        return JobResult(False, retryable=False, error_type="invalid_payload")
    poll = await _extended_repository.get_poll(job.group_id, poll_id)
    is_cup = poll is not None and poll.action_payload.get("game") == "popularity_cup"
    if not (features.popularity_cup if is_cup else features.polls):
        return JobResult(False, retryable=False, error_type="feature_disabled")
    try:
        summary = await _polls.close(job.group_id, 0, poll_id, force=True)
    except ValueError as exc:
        # A cancelled or already-closed poll is a terminal no-op.
        poll = await _extended_repository.get_poll(job.group_id, poll_id)
        if poll is not None and poll.status in {"closed", "cancelled"}:
            return JobResult(True)
        return JobResult(False, retryable=False, error_type=type(exc).__name__)
    labels = {item.option_key: item.label for item in summary.options}
    counts = "\n".join(f"{key}. {labels.get(key, key)}：{value}" for key, value in summary.counts.items())
    winner = str(summary.poll.result.get("winner", ""))
    winner_text = labels.get(winner, "无") if winner else "无"
    text = (
        f"【投票结束 #{poll_id}】{summary.poll.title}\n"
        f"参与：{summary.voter_count} 人\n{counts}\n结果：{winner_text}"
    )
    if is_cup:
        maximum = max(summary.counts.values(), default=0)
        champions = [labels[key] for key, count in sorted(summary.counts.items()) if maximum > 0 and count == maximum][:1]
        text = (f"【人气杯 · 冠军】\n"
                f"{'、'.join(champions) if champions else '没有人投票，冠军空缺。'}\n"
                f"参与：{summary.voter_count} 人\n{counts}")
    return await _send_claimed_group_text(
        bot,
        job.group_id,
        object_type="poll.result",
        object_id=str(poll_id),
        text=text,
    )


async def _pet_season_start(job, bot) -> JobResult:
    if not get_community_settings().features.group_pet:
        return JobResult(False, retryable=False, error_type="feature_disabled")
    try:
        season_id = int(job.payload.get("season_id", 0) or 0)
    except (TypeError, ValueError):
        return JobResult(False, retryable=False, error_type="invalid_payload")
    try:
        season = await _pet.start_season(job.group_id, season_id)
    except ValueError:
        return JobResult(False, retryable=False, error_type="season_not_found")
    return await _send_claimed_group_text(
        bot,
        job.group_id,
        object_type="pet.season.start",
        object_id=str(season_id),
        text=f"【小火猴赛季开始】{season.name}\n一起参加活动、整理群史和贡献资料吧。",
    )


async def _pet_season_end(job, bot) -> JobResult:
    if not get_community_settings().features.group_pet:
        return JobResult(False, retryable=False, error_type="feature_disabled")
    try:
        season_id = int(job.payload.get("season_id", 0) or 0)
    except (TypeError, ValueError):
        return JobResult(False, retryable=False, error_type="invalid_payload")
    try:
        season = await _pet.end_season(job.group_id, season_id)
        state = await _extended_repository.get_pet_state(job.group_id)
    except ValueError:
        return JobResult(False, retryable=False, error_type="season_not_found")
    return await _send_claimed_group_text(
        bot,
        job.group_id,
        object_type="pet.season.end",
        object_id=str(season_id),
        text=f"【小火猴赛季结算】{season.name}\n当前等级：Lv.{state.level}\n累计经验：{state.xp}",
    )


async def _capsule_deliver(job, bot) -> JobResult:
    if not get_community_settings().features.time_capsules:
        return JobResult(False, retryable=False, error_type="feature_disabled")
    from nonebot.adapters.onebot.v11 import Message, MessageSegment

    try:
        capsule_id = int(job.payload.get("capsule_id", 0) or 0)
    except (TypeError, ValueError):
        return JobResult(False, retryable=False, error_type="invalid_payload")
    capsule = await _extended_repository.get_capsule(job.group_id, capsule_id)
    if capsule is None:
        return JobResult(False, retryable=False, error_type="capsule_not_found")
    if capsule.status == "delivered":
        return JobResult(True)
    if capsule.status != "scheduled":
        return JobResult(False, retryable=False, error_type="capsule_not_scheduled")
    from ..plugin import outbound

    message = Message()
    if capsule.target_type == "user":
        if not await _privacy.can_proactively_interact(job.group_id, capsule.target_user_id):
            await _extended_repository.mark_capsule_failed(job.group_id, capsule_id)
            return JobResult(False, retryable=False, error_type="privacy_opt_out")
        message.append(MessageSegment.at(capsule.target_user_id))
        message.append(MessageSegment.text(" "))
    message.append(MessageSegment.text(f"【时间胶囊 #{capsule.id}】{capsule.content_text}"))
    if capsule.media_ref:
        root = (Path(get_settings().db_path).parent / "community" / "capsules").resolve()
        media_path = Path(capsule.media_ref).resolve()
        if root in media_path.parents and media_path.is_file():
            data = media_path.read_bytes()
            if len(data) <= get_community_settings().time_capsule_media_max_mb * 1024 * 1024:
                message.append(MessageSegment.image("base64://" + base64.b64encode(data).decode("ascii")))
    try:
        await outbound.send_group(
            bot,
            job.group_id,
            message,
            source="community.capsule.deliver",
            delivery_key=f"capsule:{job.group_id}:{capsule_id}",
        )
    except (outbound.DeliveryBlocked, outbound.DeliveryUncertain) as exc:
        return JobResult(False, retryable=False, error_type=type(exc).__name__)
    except Exception as exc:
        return JobResult(False, retryable=True, error_type=type(exc).__name__)
    await _capsules.mark_delivered(job.group_id, capsule_id)
    await _audit.record(
        job.group_id,
        capsule.creator_user_id,
        "capsule.delivered",
        object_type="capsule",
        object_id=str(capsule_id),
    )
    return JobResult(True)


async def _game_reveal(job, bot) -> JobResult:
    if not get_community_settings().features.mini_games:
        return JobResult(False, retryable=False, error_type="feature_disabled")
    session_id = str(job.payload.get("session_id", ""))
    if not session_id:
        return JobResult(False, retryable=False, error_type="invalid_payload")
    try:
        state = await _games.reveal_quote(job.group_id, session_id)
    except ValueError:
        session = await _extended_repository.get_game_session(job.group_id, session_id)
        if session is not None and session.status in {"completed", "cancelled"}:
            return JobResult(True)
        return JobResult(False, retryable=False, error_type="game_not_revealable")
    question = dict(state.get("question") or {})
    correct = str(question.get("correct_key", ""))
    option = next(
        (item for item in question.get("options", []) if str(item.get("key")) == correct),
        {},
    )
    correct_users = list(state.get("correct_users", []))
    text = f"【猜谁说的·揭晓】答案：{correct}. {option.get('nick', '群友')}\n答对人数：{len(correct_users)}"
    return await _send_claimed_group_text(
        bot,
        job.group_id,
        object_type="game.reveal",
        object_id=session_id,
        text=text,
    )


async def _game_timeout(job, bot) -> JobResult:
    if not get_community_settings().features.mini_games:
        return JobResult(False, retryable=False, error_type="feature_disabled")
    session_id = str(job.payload.get("session_id", ""))
    if not session_id:
        return JobResult(False, retryable=False, error_type="invalid_payload")
    session = await _extended_repository.get_game_session(job.group_id, session_id)
    if session is None or session.status in {"completed", "cancelled"}:
        return JobResult(True)
    if session.game_type != "story_chain":
        return JobResult(False, retryable=False, error_type="unsupported_game")
    try:
        completed = await _games.finish_story(job.group_id, 0)
    except ValueError:
        return JobResult(False, retryable=False, error_type="game_not_active")
    lines = list(completed.state.get("lines", []))
    story = "\n".join(str(item.get("text", "")) for item in lines)
    text = f"【故事接龙结束】{completed.state.get('title', '群聊故事')}\n{story[:3000]}"
    return await _send_claimed_group_text(
        bot,
        job.group_id,
        object_type="game.timeout",
        object_id=session_id,
        text=text,
    )
