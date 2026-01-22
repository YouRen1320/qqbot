"""Positive-only achievement progress driven by persisted domain events."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from .audit import AuditService
from .config import get_community_settings
from .extended_repository import ExtendedCommunityRepository
from .models import AchievementDefinition, CommunityDomainEvent

DEFAULT_ACHIEVEMENTS: tuple[AchievementDefinition, ...] = (
    AchievementDefinition(
        "group_history_curator", "群史收藏家", "推动 3 条名场面进入群史", "📜", "community", 3, False, True
    ),
    AchievementDefinition("event_regular", "活动铁人", "参加并签到 5 次活动", "🏃", "events", 5, False, True),
    AchievementDefinition(
        "event_host", "活动主持人", "完成 3 次自己创建的活动", "🎤", "events", 3, False, True
    ),
    AchievementDefinition(
        "knowledge_contributor",
        "资料贡献者",
        "向本群资料库贡献 3 条有效资料",
        "📚",
        "knowledge",
        3,
        False,
        True,
    ),
    AchievementDefinition("community_voter", "社区参与者", "完成 5 次有效投票", "🗳", "polls", 5, False, True),
    AchievementDefinition("game_winner", "小游戏高手", "在小游戏中获胜 3 次", "🏆", "games", 3, False, True),
    AchievementDefinition(
        "story_author", "故事接龙作者", "为故事接龙贡献 5 句有效内容", "✍", "games", 5, False, True
    ),
    AchievementDefinition(
        "newcomer_guide", "新人向导", "帮助 3 名新人完成群内引导", "🧭", "community", 3, False, True
    ),
    AchievementDefinition(
        "helpful_answer", "答疑助手", "获得 5 次有效答疑确认", "💡", "community", 5, False, True
    ),
    AchievementDefinition(
        "season_participant", "赛季参与者", "在一个群赛季中产生有效贡献", "🔥", "season", 1, False, True
    ),
)

_EVENT_TO_ACHIEVEMENTS: dict[str, tuple[tuple[str, str], ...]] = {
    "highlight.published": (("group_history_curator", "actor"),),
    "event.attended": (("event_regular", "actor"),),
    "event.completed": (("event_host", "actor"),),
    "knowledge.created": (("knowledge_contributor", "actor"),),
    "poll.voted": (("community_voter", "actor"),),
    "game.won": (("game_winner", "actor"),),
    "game.story_contributed": (("story_author", "actor"),),
    "newcomer.helped": (("newcomer_guide", "actor"),),
    "helpful_answer.confirmed": (("helpful_answer", "actor"),),
    "season.joined": (("season_participant", "actor"),),
}


class AchievementService:
    def __init__(self, repository: ExtendedCommunityRepository, audit: AuditService):
        self._repository = repository
        self._audit = audit

    async def initialize(self) -> None:
        for definition in DEFAULT_ACHIEVEMENTS:
            await self._repository.upsert_achievement_definition(definition)

    async def consume_event(self, event: CommunityDomainEvent) -> None:
        mappings = _EVENT_TO_ACHIEVEMENTS.get(event.event_type, ())
        if not mappings:
            return
        for code, user_source in mappings:
            user_id = (
                event.actor_user_id if user_source == "actor" else int(event.payload.get(user_source, 0) or 0)
            )
            if user_id <= 0:
                continue
            season_id = int(event.payload.get("season_id", 0) or 0)
            settings = get_community_settings()
            local_date = (
                datetime.fromtimestamp(event.created_at, ZoneInfo(settings.timezone)).date().isoformat()
            )
            amount = await self._repository.reserve_achievement_progress(
                event.group_id,
                user_id,
                local_date,
                amount=1,
                daily_cap=settings.achievement_daily_xp_cap,
                now=event.created_at,
            )
            if amount <= 0:
                continue
            _, awarded = await self._repository.add_achievement_progress(
                event.group_id,
                user_id,
                code,
                amount,
                source_event_id=event.event_id,
                season_id=season_id,
                now=event.created_at,
            )
            if awarded is not None:
                await self._audit.record(
                    event.group_id,
                    user_id,
                    "achievement.awarded",
                    object_type="achievement",
                    object_id=code,
                    details={"season_id": season_id},
                    now=event.created_at,
                )

    async def list_user(self, group_id: int, user_id: int) -> list[dict[str, Any]]:
        definitions = {item.code: item for item in await self._repository.list_achievement_definitions()}
        achievements = await self._repository.list_user_achievements(group_id, user_id)
        progress = {
            item.achievement_code: item.progress
            for item in await self._repository.list_user_progress(group_id, user_id)
        }
        equipped = await self._repository.get_equipped_achievement(group_id, user_id)
        result: list[dict[str, Any]] = []
        awarded_codes = {item.achievement_code for item in achievements}
        for code, definition in definitions.items():
            result.append(
                {
                    "code": code,
                    "name": definition.name,
                    "description": definition.description,
                    "icon": definition.icon,
                    "category": definition.category,
                    "progress": progress.get(code, 0),
                    "threshold": definition.threshold,
                    "awarded": code in awarded_codes,
                    "equipped": code == equipped,
                }
            )
        return result

    async def equip(self, group_id: int, user_id: int, code: str) -> str:
        selected = await self._repository.equip_achievement(group_id, user_id, code)
        await self._audit.record(
            group_id,
            user_id,
            "achievement.equipped" if selected else "achievement.unequipped",
            object_type="achievement",
            object_id=selected,
        )
        return selected

    async def export_user_data(self, group_id: int, user_id: int) -> dict[str, Any]:
        return {
            "awards": [
                {
                    "code": item.achievement_code,
                    "season_id": item.season_id,
                    "awarded_at": item.awarded_at,
                }
                for item in await self._repository.list_user_achievements(group_id, user_id)
            ],
            "profile": await self.list_user(group_id, user_id),
        }

    async def clear_user_data(self, group_id: int, user_id: int) -> None:
        await self._repository.clear_user_achievements(group_id, user_id)
        await self._audit.record(
            group_id,
            user_id,
            "achievement.derived_profile_cleared",
            object_type="community_user",
            object_id=str(user_id),
        )
