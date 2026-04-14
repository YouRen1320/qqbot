"""Birthday events: query today's celebrants and hand out anniversary cards.

Birthdays come from Bangumi (``MM-DD`` in the roster, verified by the roster lint).
The fact quiz on each card is generated from roster data only — the correct answer
is the character's own ``work`` and the distractors are other works — so nothing
is invented. Wishes are idempotent per (group, user, character, local date).
"""

from __future__ import annotations

import random
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from .config import get_community_settings
from .extended_repository import ExtendedCommunityRepository

_KIND_LABELS = {"waifu": "今日老婆名单", "husbando": "今日老公名单"}


def validate_birthday(raw: object) -> str:
    value = str(raw).strip()
    if not value:
        return ""
    try:
        if not re.fullmatch(r"[0-9]{2}-[0-9]{2}", value):
            raise ValueError
        month, day = map(int, value.split("-"))
        datetime(2000, month, day)  # Use a leap year so February 29 remains valid.
    except ValueError:
        raise ValueError("birthday 需为有效的 MM-DD 日期或留空") from None
    return value


def _md(now: float) -> str:
    settings = get_community_settings()
    return datetime.fromtimestamp(now, ZoneInfo(settings.timezone)).strftime("%m-%d")


class BirthdayService:
    def __init__(self, repository: ExtendedCommunityRepository, *roster_loaders):
        self._repository = repository
        self._roster_loaders = roster_loaders
        self._rosters = None

    def rosters(self) -> list:
        if self._rosters is None:
            self._rosters = [loader() for loader in self._roster_loaders]
        return self._rosters

    def local_date(self, *, now: float) -> str:
        settings = get_community_settings()
        return datetime.fromtimestamp(now, ZoneInfo(settings.timezone)).strftime("%Y-%m-%d")

    def all_characters(self) -> list[tuple[object, str]]:
        pairs: list[tuple[object, str]] = []
        for index, roster in enumerate(self.rosters()):
            kind = ("waifu", "husbando")[index] if index < 2 else f"roster{index}"
            for character in roster.characters:
                pairs.append((character, kind))
        return pairs

    def today_celebrants(self, *, now: float) -> list[tuple[object, str]]:
        today = _md(now)
        return [
            (character, kind)
            for character, kind in self.all_characters()
            if character.birthday == today
        ]

    def upcoming_celebrants(self, *, now: float, limit: int = 3) -> list[tuple[object, str, int]]:
        """Next celebrants within a year, ordered by days until birthday."""
        settings = get_community_settings()
        today = datetime.fromtimestamp(now, ZoneInfo(settings.timezone)).date()
        ranked: list[tuple[int, object, str]] = []
        for character, kind in self.all_characters():
            if not character.birthday:
                continue
            mm, dd = (int(part) for part in character.birthday.split("-"))
            # Calendar dates avoid off-by-one errors at midnight and DST changes.
            # Search through the next leap year without shifting February 29.
            for year in range(today.year, today.year + 9):
                try:
                    birthday = datetime(year, mm, dd).date()
                except ValueError:
                    continue
                if birthday >= today:
                    days_until = (birthday - today).days
                    break
            else:
                continue
            ranked.append((days_until, character, kind))
        ranked.sort(key=lambda item: item[0])
        return [(character, kind, days) for days, character, kind in ranked[:limit]]

    def render_wish(self, character, kind: str, *, now: float) -> str:
        label = _KIND_LABELS.get(kind, "角色名单")
        quiz = self._fact_quiz(character, seed_date=_md(now))
        lines = [
            f"🎂 今天（{_md(now)}）是 {character.name_cn} 的生日！",
            f"来自{label} · {character.work}",
            f"「{character.intro}」",
            f"图鉴：https://bgm.tv/character/{character.character_id}",
            "",
            "生日小问答（答案就在名单里）：",
            quiz,
            "",
            "小火猴祝 TA 生日快乐，也祝今天记得这件事的你，被同样温柔地记住。",
        ]
        return "\n".join(lines)

    async def clear_user_data(self, group_id: int, user_id: int) -> None:
        await self._repository.clear_user_birthday_wishes(group_id, user_id)

    async def export_user_data(self, group_id: int, user_id: int) -> list[dict]:
        return await self._repository.export_user_birthday_wishes(group_id, user_id)

    def _fact_quiz(self, character, *, seed_date: str) -> str:
        """Deterministic 4-choice 'which work' quiz built from roster facts."""
        works = sorted({p[0].work for p in self.all_characters() if p[0].work != character.work})
        if len(works) < 3:
            return f"问：{character.name_cn} 出自哪部作品？答：{character.work}"
        distractors = random.Random(
            f"birthday-quiz:{character.character_id}:{seed_date}"
        ).sample(works, 3)
        options = distractors + [character.work]
        seeded = random.Random(f"birthday-order:{character.character_id}:{seed_date}")
        seeded.shuffle(options)
        key = "ABCD"[options.index(character.work)]
        lines = [f"问：{character.name_cn} 出自哪部作品？"]
        for letter, option in zip("ABCD", options, strict=True):
            lines.append(f"   {letter}. {option}")
        lines.append(f"   答案：{key}")
        return "\n".join(lines)

    def render_empty(self, *, now: float) -> str:
        upcoming = self.upcoming_celebrants(now=now)
        if not upcoming:
            return "名单里暂时没有记录生日的角色。"
        lines = ["今天名单里没有角色过生日。最近的生日："]
        for character, _kind, days in upcoming:
            when = "今天" if days <= 0 else f"{days} 天后"
            lines.append(f"· {character.name_cn}（{character.work}）：{when}")
        return "\n".join(lines)
