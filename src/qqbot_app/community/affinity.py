"""Affinity (好感度): grow a bond with roster characters via gifts and meetings.

All progression is code-defined: fixed level thresholds, capped daily gains, and
story segments that are fictional "you and TA" scenes built from roster facts
(name, work, theme tags) — never invented character lore. Gains are idempotent
per day and capped per user, mirroring the group-pet daily XP cap pattern.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from weakref import WeakValueDictionary

from .config import get_community_settings
from .extended_repository import ExtendedCommunityRepository
from .models import AFFINITY_LEVELS as LEVELS
from .models import affinity_level_for as level_for_points

# 等级结构是玩法骨架，固定在代码里（阈值不走配置，避免半途改动造成等级回退）。

_GIFT_ITEMS = ("手工发饰", "甜甜花酿鸡", "限定手办", "拍立得合照")

# 虚构小剧场：5 等级 × 2 来源路径（gift=用心经营 / bond=自然相遇）。
# 插槽只填名单事实（名字、作品）；文段是"你与 TA"的虚构演出，卡面会明确标注。
STORY_TEMPLATES: dict[tuple[int, str], str] = {
    (2, "gift"): "收到礼物的那个下午，{name}把它摆在了一进门就看得见的地方——虽然嘴上说『随便放放』。",
    (2, "bond"): "第二次在老地方遇见{name}，TA 先开口打了招呼。熟识，大概就是从『记得你』开始的。",
    (3, "gift"): "礼物不算贵重，但{name}收下了，还说下次见面要还你一份『不能输的心意』。",
    (3, "bond"): "那天的活动结束得很晚，{name}陪你走完了最后一段路。亲近，是话变多了的证据。",
    (4, "gift"): "你随口提过的偏好被{name}记了整整一个月。这份用心，TA 用礼物原样奉还。",
    (4, "bond"): "最手忙脚乱的那次活动里，是{name}默不作声替你补上了所有疏漏。挚友，就是这样。",
    (5, "gift"): "生日的零点，{name}把最后一件礼物推到你面前：『往后的每一次，也都要在场哦。』",
    (5, "bond"): "活动散场，人群散去，{name}说：『下一次，还找你。』——命定，是双向的选择。",
}


@dataclass(frozen=True)
class GainOutcome:
    points: int
    old_level: int
    new_level: int
    unlocked_story: str | None


def level_for(points: int) -> int:
    return level_for_points(points)


def level_name(level: int) -> str:
    for entry_level, _threshold, name in LEVELS:
        if entry_level == level:
            return name
    return "初识"


def render_story(level: int, path: str, character) -> str:
    template = STORY_TEMPLATES.get((level, path))
    if template is None:
        return ""
    text = template.format(name=character.name_cn)
    return f"【虚构小剧场 · {level_name(level)}】\n{text}\n（虚构演出，与角色官方设定无关）"


def render_gift(character, item: str, outcome: GainOutcome) -> str:
    lines = [
        f"你把「{item}」送给了 {character.name_cn}，好感 +{outcome.points}。",
        f"当前等级：Lv.{outcome.new_level} {level_name(outcome.new_level)}"
        f"（{_next_hint(outcome.new_level)}）",
    ]
    if outcome.unlocked_story:
        lines.append("")
        lines.append(outcome.unlocked_story)
    return "\n".join(lines)


def _next_hint(level: int, points: int = 0) -> str:
    for entry_level, threshold, _ in LEVELS:
        if entry_level == level + 1:
            return f"距离下一等级还需 {max(0, threshold - points)} 点"
    return "已是最高等级"


class _PendingScope:
    valid = True


class AffinityService:
    def __init__(self, repository: ExtendedCommunityRepository, roster_loader, *other_loaders):
        self._repository = repository
        self._roster_loaders = (roster_loader, *other_loaders)
        self._pending_scopes = WeakValueDictionary()
        self._roster = None

    def roster(self):
        if self._roster is None:
            from .waifu import WaifuRoster

            characters = {c.character_id: c for loader in self._roster_loaders for c in loader().characters}
            self._roster = WaifuRoster(version="affinity", characters=tuple(characters.values()))
        return self._roster

    def resolve_character(self, name_input: str):
        """Prefix match on name_cn; ambiguous matches list the candidates."""
        value = (name_input or "").strip()
        value = {"雷姆": "蕾姆"}.get(value, value)
        if not value:
            raise ValueError("请告诉小火猴角色名字，例如：好感度 雷姆")
        matches = [c for c in self.roster().characters if c.name_cn.startswith(value)]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise ValueError(f"名单里没有叫「{value}」的角色。")
        names = "、".join(c.name_cn for c in matches[:6])
        raise ValueError(f"匹配到多位角色，请写全名：{names}")

    # ---- gift ----------------------------------------------------------
    async def send_gift(self, group_id: int, user_id: int, name_input: str, *, now: float):
        guard = self._scope_guard(group_id, user_id)
        settings = get_community_settings()
        character = self.resolve_character(name_input)
        local_date = self._local_date(now)
        outcome = await self._repository.apply_affinity_gain(
            group_id,
            user_id,
            character.character_id,
            gain_kind="gift",
            points=settings.affinity_gift_points,
            local_date=local_date,
            daily_cap=settings.affinity_daily_cap,
            gift_daily_limit=settings.affinity_gift_daily_limit,
            now=now, guard=guard,
        )
        item = random.Random(f"gift:{group_id}:{user_id}:{character.character_id}:{local_date}").choice(
            _GIFT_ITEMS
        )
        story = ""
        if outcome["kind"] in {"granted", "partial"} and outcome["new_level"] > outcome["old_level"]:
            story = render_story(outcome["new_level"], "gift", character)
        return character, item, outcome, story

    # ---- reunion (called from draw touchpoints) -------------------------
    async def record_reunion(self, group_id: int, user_id: int, character_id: int, *, now: float, guard=None) -> dict:
        if guard is None:
            guard = self._scope_guard(group_id, user_id)
        if not guard():
            return {"kind": "cancelled"}
        settings = get_community_settings()
        try:
            return await self._repository.apply_affinity_gain(
                group_id,
                user_id,
                character_id,
                gain_kind="reunion",
                points=settings.affinity_reunion_points,
                local_date=self._local_date(now),
                daily_cap=settings.affinity_daily_cap,
                gift_daily_limit=settings.affinity_gift_daily_limit,
                now=now, guard=guard,
            )
        except PermissionError:
            return {"kind": "cancelled"}

    # ---- delegate -------------------------------------------------------
    async def today_delegate(self, group_id: int, user_id: int, *, now: float):
        local_date = self._local_date(now)
        roster = self.roster()
        seed = f"affinity-delegate:{group_id}:{user_id}:{local_date}"
        character = random.Random(seed).choice(roster.characters)
        done = await self._repository.delegate_completed_today(
            group_id, user_id, character.character_id, local_date
        )
        return character, done

    async def complete_delegate(self, group_id: int, user_id: int, character_id: int, *, now: float):
        """Mark today's delegate done when the gift requirement is met, then grant bonus."""
        guard = self._scope_guard(group_id, user_id)
        settings = get_community_settings()
        character, _done = await self.today_delegate(group_id, user_id, now=now)
        if character.character_id != character_id:
            return None
        outcome = await self._repository.apply_affinity_gain(
            group_id, user_id, character_id, gain_kind="delegate",
            points=settings.affinity_delegate_points, local_date=self._local_date(now),
            daily_cap=settings.affinity_daily_cap, gift_daily_limit=settings.affinity_gift_daily_limit,
            now=now, guard=guard, require_delegate_gift=True,
        )
        return None if outcome["kind"] == "delegate_unavailable" else outcome

    def _scope_guard(self, group_id: int, user_id: int):
        # Weak references bound memory to live operations, while each callback keeps
        # its token alive. Clearing one member cannot cancel another group's game.
        key = (group_id, user_id)
        scope = self._pending_scopes.get(key)
        if scope is None:
            scope = _PendingScope()
            self._pending_scopes[key] = scope
        return lambda: scope.valid

    async def clear_user_data(self, group_id: int, user_id: int) -> None:
        # Invalidate pending transactions before waiting for the shared SQLite write lock.
        scope = self._pending_scopes.pop((group_id, user_id), None)
        if scope is not None:
            scope.valid = False
        await self._repository.clear_user_affinity(group_id, user_id)

    async def export_user_data(self, group_id: int, user_id: int) -> dict:
        return await self._repository.export_user_affinity(group_id, user_id)

    # ---- views ----------------------------------------------------------
    async def overview(self, group_id: int, user_id: int) -> str:
        rows = await self._repository.list_affinity_overview(group_id, user_id)
        if not rows:
            return "还没有经营任何缘分：先「今日老婆」抽一位，再「送礼 角色名」开始吧。"
        by_id = {c.character_id: c for c in self.roster().characters}
        lines = ["【好感度 · 总览】"]
        for row in rows[:12]:
            character = by_id.get(row.character_id)
            name = character.name_cn if character else f"#{row.character_id}"
            lines.append(f"· {name}：Lv.{row.level} {level_name(row.level)}（{row.points} 点）")
        if len(rows) > 12:
            lines.append(f"…以及另外 {len(rows) - 12} 位")
        lines.append("送礼：送礼 角色名 · 委托：角色委托")
        return "\n".join(lines)

    async def detail(self, group_id: int, user_id: int, name_input: str) -> str:
        character = self.resolve_character(name_input)
        row = await self._repository.get_affinity(group_id, user_id, character.character_id)
        points = row.points if row else 0
        level = row.level if row else 1
        unlocked = await self._repository.list_affinity_stories(group_id, user_id, character.character_id)
        lines = [
            f"【好感度 · {character.name_cn}】",
            f"Lv.{level} {level_name(level)}（{points} 点，{_next_hint(level, points)}）",
        ]
        if unlocked:
            lines.append("已解锁剧情：")
            for story in unlocked:
                lines.append(render_story(story.level, story.path, character))
        else:
            lines.append("还没有解锁剧情：送礼或相遇积累好感即可解锁。")
        lines.append("提示：送礼 雷姆（每日一次）／角色委托（每日一个）")
        return "\n".join(lines)

    def _local_date(self, now: float) -> str:
        settings = get_community_settings()
        from datetime import datetime
        from zoneinfo import ZoneInfo

        return datetime.fromtimestamp(now, ZoneInfo(settings.timezone)).date().isoformat()
