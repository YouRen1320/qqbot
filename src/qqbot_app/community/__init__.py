"""Lazy public boundary for the optional community runtime."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .achievements import AchievementService
    from .affinity import AffinityService
    from .audit import AuditService
    from .birthdays import BirthdayService
    from .capsules import CapsuleService
    from .collection import CollectionService
    from .domain_events import DomainEventService
    from .encounters import EncounterService
    from .events import EventService
    from .extended_repository import ExtendedCommunityRepository
    from .fate_test import FateTestService
    from .games import GameService
    from .genshin_accounts import GenshinAccountService
    from .genshin_quiz import GenshinQuizService
    from .highlights import HighlightService
    from .husbando import HusbandoService
    from .knowledge import KnowledgeService
    from .media_actions import MediaActionService
    from .pet import GroupPetService
    from .polls import PollService
    from .popularity_cup import PopularityCupService
    from .privacy import PrivacyService
    from .reports import ReportService
    from .repository import CommunityRepository
    from .scheduler import CommunityScheduler
    from .waifu import WaifuService


# The package is imported by the delivery layer even when the feature is disabled.
# Keeping runtime imports lazy prevents optional community code from loading the plugin
# package recursively during normal bot startup.


async def initialize() -> tuple[int, ...]:
    from .runtime import initialize as initialize_runtime

    return await initialize_runtime()


async def shutdown() -> None:
    from .runtime import shutdown as shutdown_runtime

    await shutdown_runtime()


def is_ready() -> bool:
    from .runtime import is_ready as runtime_is_ready

    return runtime_is_ready()


def startup_error() -> str:
    from .runtime import startup_error as runtime_startup_error

    return runtime_startup_error()


def get_repository() -> CommunityRepository:
    from .runtime import get_repository as runtime_repository

    return runtime_repository()


def get_audit_service() -> AuditService:
    from .runtime import get_audit_service as runtime_audit_service

    return runtime_audit_service()


def get_privacy_service() -> PrivacyService:
    from .runtime import get_privacy_service as runtime_privacy_service

    return runtime_privacy_service()


def get_scheduler() -> CommunityScheduler:
    from .runtime import get_scheduler as runtime_scheduler

    return runtime_scheduler()


def get_highlight_service() -> HighlightService:
    from .runtime import get_highlight_service as runtime_highlight_service

    return runtime_highlight_service()


def get_report_service() -> ReportService:
    from .runtime import get_report_service as runtime_report_service

    return runtime_report_service()


def get_event_service() -> EventService:
    from .runtime import get_event_service as runtime_event_service

    return runtime_event_service()


def get_extended_repository() -> ExtendedCommunityRepository:
    from .runtime import get_extended_repository as runtime_extended_repository

    return runtime_extended_repository()


def get_domain_event_service() -> DomainEventService:
    from .runtime import get_domain_event_service as runtime_domain_event_service

    return runtime_domain_event_service()


def get_poll_service() -> PollService:
    from .runtime import get_poll_service as runtime_poll_service

    return runtime_poll_service()


def get_achievement_service() -> AchievementService:
    from .runtime import get_achievement_service as runtime_achievement_service

    return runtime_achievement_service()


def get_pet_service() -> GroupPetService:
    from .runtime import get_pet_service as runtime_pet_service

    return runtime_pet_service()


def get_knowledge_service() -> KnowledgeService:
    from .runtime import get_knowledge_service as runtime_knowledge_service

    return runtime_knowledge_service()


def get_capsule_service() -> CapsuleService:
    from .runtime import get_capsule_service as runtime_capsule_service

    return runtime_capsule_service()


def get_game_service() -> GameService:
    from .runtime import get_game_service as runtime_game_service

    return runtime_game_service()


def get_waifu_service() -> WaifuService:
    from .runtime import get_waifu_service as runtime_waifu_service

    return runtime_waifu_service()


def get_encounter_service() -> EncounterService:
    from .runtime import get_encounter_service as runtime_encounter_service

    return runtime_encounter_service()


def get_husbando_service() -> HusbandoService:
    from .runtime import get_husbando_service as runtime_husbando_service

    return runtime_husbando_service()


def get_collection_service() -> CollectionService:
    from .runtime import get_collection_service as runtime_collection_service

    return runtime_collection_service()


def get_fate_test_service() -> FateTestService:
    from .runtime import get_fate_test_service as runtime_fate_test_service

    return runtime_fate_test_service()


def get_popularity_cup_service() -> PopularityCupService:
    from .runtime import get_popularity_cup_service as runtime_popularity_cup_service

    return runtime_popularity_cup_service()


def get_affinity_service() -> AffinityService:
    from .runtime import get_affinity_service as runtime_affinity_service

    return runtime_affinity_service()


def get_genshin_quiz_service() -> GenshinQuizService:
    from .runtime import get_genshin_quiz_service as runtime_genshin_quiz_service

    return runtime_genshin_quiz_service()


def get_genshin_account_service() -> GenshinAccountService:
    from .runtime import get_genshin_account_service as runtime_service

    return runtime_service()


def get_birthdays_service() -> BirthdayService:
    from .runtime import get_birthdays_service as runtime_birthdays_service

    return runtime_birthdays_service()


async def start_quiz_pacer(bot) -> bool:
    from .runtime import start_quiz_pacer as runtime_start_quiz_pacer

    return await runtime_start_quiz_pacer(bot)


def get_media_action_service() -> MediaActionService:
    from .runtime import get_media_action_service as runtime_media_action_service

    return runtime_media_action_service()
