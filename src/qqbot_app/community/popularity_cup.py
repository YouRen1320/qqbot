"""Popularity cup: vote for the group's favorite roster character.

A thin wrapper over the existing poll system — the cup creates a poll whose
options are 8 deterministic roster characters for the day, and all voting,
duplicate prevention and tallying ride on the battle-tested poll path. The
lineup is deterministic per (group, local date) so every member sees the same
candidates.
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from .config import get_community_settings
from .models import CardSection, CommunityCard
from .polls import PollService

_CUP_TITLE_PREFIX = "人气杯"
_CUP_CANDIDATES = 8
_CUP_DURATION_MINUTES = 1440


@dataclass(frozen=True)
class CupLineup:
    candidates: tuple[str, ...]
    seed_date: str


class PopularityCupService:
    """Deterministic lineup + poll-system voting for the character cup."""

    def __init__(self, polls: PollService, roster_loader, audit=None):
        self._polls = polls
        self._roster_loader = roster_loader
        self._audit = audit
        self._roster = None

    def roster(self):
        if self._roster is None:
            self._roster = self._roster_loader()
        return self._roster

    def local_date(self, now: float) -> str:
        settings = get_community_settings()
        return datetime.fromtimestamp(now, ZoneInfo(settings.timezone)).date().isoformat()

    def cup_title(self, group_id: int, *, now: float) -> str:
        return f"{_CUP_TITLE_PREFIX} · {self.local_date(now)}"

    def lineup(self, group_id: int, *, now: float) -> CupLineup:
        """Deterministic 8-candidate lineup, stable for the whole group-day."""
        roster = self.roster()
        names = list(dict.fromkeys(c.name_cn for c in roster.characters))
        if len(names) < _CUP_CANDIDATES:
            raise ValueError("名单至少需要 8 位不同名字的角色。")
        seed = f"popularity-cup:{group_id}:{self.local_date(now)}:{roster.version}"
        return CupLineup(candidates=tuple(sorted(random.Random(seed).sample(names, _CUP_CANDIDATES))), seed_date=self.local_date(now))

    def menu(self) -> str:
        return ("【人气杯】全群投票选出人气角色，8 位候选、24 小时一轮。\n"
                "人气杯 开始｜人气杯 投 角色名｜人气杯 结果｜人气杯 结束\n"
                "每人一票，可改票；发起者或管理员可提前结束，同票按候选字母顺序决出冠军。")

    async def start(self, group_id: int, host_user_id: int, *, now: float | None = None) -> str:
        timestamp = time.time() if now is None else now
        await self.running_cup(group_id, now=timestamp)  # Settle an expired game before reserving a new one.
        existing = await self._polls.find_game_poll(group_id, "popularity_cup")
        if existing is not None:
            if existing.status != "draft" or existing.creator_user_id != host_user_id:
                raise ValueError("人气杯已经在进行中，先「人气杯 结果」看看战况。")
            poll = existing  # Recover a crash between creating the draft and opening it.
        else:
            lineup = self.lineup(group_id, now=timestamp)
            poll = await self._polls.create(
                group_id, host_user_id, title=self.cup_title(group_id, now=timestamp),
                options=list(lineup.candidates), poll_type="single",
                description="人气杯：为本群最喜欢的角色投一票（每人一票，可改票）。",
                duration_minutes=_CUP_DURATION_MINUTES, anonymous_display=True,
                action_payload={"game": "popularity_cup"}, now=timestamp,
            )
        await self._polls.open(group_id, host_user_id, poll.id, now=timestamp)
        options = await self._polls.options(group_id, poll.id)
        listing = "\n".join(f"  {o.option_key}. {o.label}" for o in options)
        settings = get_community_settings()
        deadline = datetime.fromtimestamp(poll.closes_at, ZoneInfo(settings.timezone)).strftime("%m-%d %H:%M")
        return (f"【人气杯 · 开赛】候选 {len(options)} 位（{settings.timezone} {deadline} 截止）：\n"
                f"{listing}\n投票：人气杯 投 角色名 ｜ 结果：人气杯 结果")

    async def running_cup(self, group_id: int, *, now: float | None = None) -> tuple | None:
        """(poll, options) for the currently open cup, if any."""
        poll = await self._polls.find_game_poll(group_id, "popularity_cup")
        if poll is None or poll.status != "open":
            return None
        timestamp = time.time() if now is None else now
        if timestamp >= poll.closes_at:
            await self._polls.close(group_id, 0, poll.id, force=True, now=timestamp)
            await self._polls.cancel_scheduled_close(group_id, poll.id, now=timestamp)
            return None
        options = await self._polls.options(group_id, poll.id)
        return poll, options

    async def vote(self, group_id: int, user_id: int, name_input: str, *, now: float | None = None) -> str:
        cup = await self.running_cup(group_id, now=now)
        if cup is None:
            raise ValueError("当前没有进行中的人气杯，发送「人气杯 开始」开一场。")
        poll, poll_options = cup
        value = (name_input or "").strip()
        value = {"雷姆": "蕾姆"}.get(value, value)
        options = {option.label: option.option_key for option in poll_options}
        matches = [key for label, key in options.items() if value and label.startswith(value)]
        if len(matches) != 1:
            names = "、".join(options)
            raise ValueError(f"请写清候选角色名（当前候选：{names}）。")
        await self._polls.vote(group_id, user_id, poll.id, choices=[matches[0]], now=now)
        return f"已为 {value} 投出一票！（可改票，重新投即可）"

    async def results(self, group_id: int, *, now: float | None = None) -> CommunityCard:
        cup = await self.running_cup(group_id, now=now)
        closed_cup = None if cup else await self._polls.find_game_poll(
            group_id, "popularity_cup", closed=True
        )
        if closed_cup is not None:
            cup = (closed_cup, await self._polls.options(group_id, closed_cup.id))
        if cup is None:
            raise ValueError("还没有人气杯记录，发送「人气杯 开始」开一场。")
        poll = cup[0]
        summary = await self._polls.summary(group_id, poll.id)
        ordered = sorted(summary.options, key=lambda o: (-summary.counts.get(o.option_key, 0), o.option_key))
        lines = tuple(
            f"{key}. {label} — {summary.counts.get(key, 0)} 票"
            for key, label in ((o.option_key, o.label) for o in ordered)
        )
        leader = ordered[0] if ordered and summary.counts.get(ordered[0].option_key, 0) > 0 else None
        label = "冠军" if summary.poll.status == "closed" else "领先"
        footer = f"{label}：{leader.label}" if leader else "暂无人投票。"
        return CommunityCard(
            title=f"人气杯 · {summary.poll.title.split('·')[-1].strip()}",
            sections=(CardSection("票数", lines),),
            footer=footer,
        )

    async def finish_cup(self, group_id: int, actor_user_id: int, *, is_admin: bool, now: float | None = None) -> str:
        timestamp = time.time() if now is None else now
        cup = await self.running_cup(group_id, now=now)
        if cup is None:
            raise ValueError("当前没有进行中的人气杯。")
        poll, _options = cup
        if poll is not None and poll.creator_user_id != actor_user_id and not is_admin:
            raise PermissionError("只有发起者或管理员能提前结束人气杯。")
        summary = await self._polls.close(group_id, actor_user_id, poll.id, force=True, now=timestamp)
        await self._polls.cancel_scheduled_close(group_id, poll.id, now=timestamp)
        ordered = sorted(summary.options, key=lambda o: (-summary.counts.get(o.option_key, 0), o.option_key))
        champion = ordered[0] if ordered and summary.counts.get(ordered[0].option_key, 0) > 0 else None
        if champion is None:
            return "人气杯结束：没有人投票，冠军空缺。"
        return (
            f"【人气杯 · 冠军】🏆 {champion.label}\n"
            f"共 {summary.voter_count} 人投票，{summary.counts.get(champion.option_key, 0)} 票。"
            f"感谢每一位参与者！"
        )
