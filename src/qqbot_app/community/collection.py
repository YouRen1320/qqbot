"""Collection book: every fated meeting is recorded, theme sets track progress.

Recording is an upsert fired from enabled daily and themed draw commands;
the book itself is read-only for members. Set definitions are theme-based and
computed against the roster, so no per-set data maintenance is needed beyond tags.
"""

from __future__ import annotations

from dataclasses import dataclass

from .extended_repository import ExtendedCommunityRepository
from .models import CardSection, CommunityCard
from .partner_themes import THEMES


@dataclass(frozen=True)
class CollectionSet:
    key: str
    label: str
    theme: str
    kind: str
    mode: str              # 'all' | 'threshold'
    threshold: int


# 全收制用于小池子；门槛制用于大池子（全收不现实）
SET_DEFINITIONS: tuple[CollectionSet, ...] = (
    CollectionSet("white_hair", "🤍 白毛协会", "白毛", "waifu", "all", 0),
    CollectionSet("animal_ears", "🐾 兽耳之约", "兽耳", "waifu", "all", 0),
    CollectionSet("tsundere", "💔 傲娇联盟", "傲娇", "waifu", "all", 0),
    CollectionSet("teyvat", "🗡️ 提瓦特熟人", "原神", "waifu", "all", 0),
    CollectionSet("white_hair_h", "🤍 白毛同好会", "白毛", "husbando", "all", 0),
    CollectionSet("animal_ears_h", "🐾 兽耳同盟", "兽耳", "husbando", "all", 0),
    CollectionSet("game_fan", "🎮 手办墙", "游戏", "waifu", "threshold", 10),
)


class CollectionService:
    def __init__(
        self,
        repository: ExtendedCommunityRepository,
        roster_loaders: dict[str, object],  # kind -> loader
    ):
        self._repository = repository
        self._roster_loaders = roster_loaders
        self._rosters: dict[str, object] = {}

    def roster(self, kind: str):
        if kind not in self._rosters:
            self._rosters[kind] = self._roster_loaders[kind]()
        return self._rosters[kind]

    # ---- recording (called from draw/encounter/quiz touchpoints) ------
    async def record_meet(
        self, kind: str, group_id: int, user_id: int, character_id: int, source: str, *, now: float
    ) -> None:
        await self._repository.record_partner_meet(
            kind, group_id, user_id, character_id, source, now=now
        )
        await self._refresh_set_progress(group_id, user_id, kind, now=now)

    async def _refresh_set_progress(self, group_id: int, user_id: int, kind: str, *, now: float) -> None:
        collected = await self._repository.list_partner_collection(kind, group_id, user_id)
        owned_ids = {row.character_id for row in collected}
        for definition in SET_DEFINITIONS:
            if definition.kind != kind or definition.theme not in THEMES:
                continue
            roster = self.roster(kind)
            target_ids = {c.character_id for c in roster.characters if definition.theme in c.tags}
            if not target_ids:
                continue
            if definition.mode == "all":
                done = target_ids <= owned_ids
            else:
                done = len(target_ids & owned_ids) >= definition.threshold
            if done:
                await self._repository.mark_partner_set_completed(
                    group_id, user_id, definition.key, now=now,
                    kind=kind, character_ids=tuple(sorted(target_ids)),
                    minimum=len(target_ids) if definition.mode == "all" else definition.threshold,
                )

    # ---- member commands ---------------------------------------------
    async def my_book(self, kind: str, group_id: int, user_id: int) -> CommunityCard:
        collected = await self._repository.list_partner_collection(kind, group_id, user_id)
        roster = self.roster(kind)
        total = len(roster.characters)
        owned_ids = {row.character_id for row in collected}
        recent = sorted(collected, key=lambda row: row.last_seen_at, reverse=True)[:5]
        by_id = {c.character_id: c for c in roster.characters}
        recent_lines = tuple(
            f"{by_id[row.character_id].name_cn} ×{row.meet_count}"
            for row in recent
            if row.character_id in by_id
        ) or ("还没有相遇记录，去抽一次今日缘分吧！",)
        theme_lines = []
        for theme in THEMES:
            target = [c for c in roster.characters if theme in c.tags]
            if not target:
                continue
            owned = sum(1 for c in target if c.character_id in owned_ids)
            theme_lines.append(f"{theme}：{owned}/{len(target)}")
        set_lines = []
        for definition in SET_DEFINITIONS:
            if definition.kind != kind:
                continue
            target = [c for c in roster.characters if definition.theme in c.tags]
            owned = sum(1 for c in target if c.character_id in owned_ids)
            goal = len(target) if definition.mode == "all" else definition.threshold
            mark = "🏆" if owned >= goal else ""
            set_lines.append(f"{definition.label}：{owned}/{goal} {mark}")
        return CommunityCard(
            title=f"收藏册 · {('老婆' if kind == 'waifu' else '老公')}图鉴",
            sections=(
                CardSection("收集", (f"已收集 {len(owned_ids)} / {total} 位",)),
                CardSection("主题进度", tuple(theme_lines)),
                CardSection("套装", tuple(set_lines) or ("暂无套装",)),
                CardSection("最近遇见", recent_lines),
            ),
            footer="每次缘分相遇都会自动记录；套装集齐即达成。",
        )

    async def ranking(self, kind: str, group_id: int, *, limit: int = 10) -> CommunityCard:
        rows = await self._repository.list_partner_collection_ranking(kind, group_id, limit=limit)
        lines = tuple(
            f"{index + 1}. 用户 {row.user_id} — {row.distinct} 位"
            for index, row in enumerate(rows)
        ) or ("还没有人开始收集。",)
        return CommunityCard(
            title=f"收藏榜 · {('老婆' if kind == 'waifu' else '老公')}图鉴",
            sections=(CardSection("排名", lines),),
            footer="按本群收集的不同角色数排名。",
        )

    # ---- privacy -------------------------------------------------------
    async def export_user_data(self, group_id: int, user_id: int) -> list[dict]:
        return await self._repository.export_user_collections(group_id, user_id)

    async def clear_user_data(self, group_id: int, user_id: int) -> None:
        await self._repository.clear_user_collections(group_id, user_id)
