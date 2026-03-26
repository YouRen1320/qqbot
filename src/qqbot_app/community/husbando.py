"""Deterministic daily “今日老公” draw over a curated, verifiable roster.

Results are facts stored in ``husbando_daily_results``; the roster JSON only supplies
display data (Bangumi character ID, names, work, one hand-written intro line).
No model is involved, so introductions cannot be fabricated at runtime.
"""

from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .birthdays import validate_birthday
from .config import get_community_settings
from .extended_repository import ExtendedCommunityRepository
from .models import CardSection, CommunityCard, DailyHusbandoResult, DailyThemeResult
from .partner_themes import validate_themes

_ROSTER_FILE = Path(__file__).with_name("husbando_roster.json")
_MAX_INTRO_CHARS = 80


@dataclass(frozen=True)
class HusbandoCharacter:
    character_id: int
    name: str
    name_cn: str
    work: str
    intro: str
    tags: tuple[str, ...] = ()
    birthday: str = ""


@dataclass(frozen=True)
class HusbandoRoster:
    version: str
    characters: tuple[HusbandoCharacter, ...]


@dataclass(frozen=True)
class HusbandoDraw:
    result: DailyHusbandoResult | DailyThemeResult
    character: HusbandoCharacter | None
    first_today: bool
    local_date: str
    theme: str = ""


def load_husbando_roster(path: Path | None = None) -> HusbandoRoster:
    """Parse and structurally validate the curated roster; malformed data is fatal."""
    source = path or _ROSTER_FILE
    payload = json.loads(source.read_text(encoding="utf-8"))
    version = str(payload.get("roster_version", "")).strip()
    if not version or len(version) > 40:
        raise ValueError("roster_version 缺失或过长")
    raw_characters = payload.get("characters")
    if not isinstance(raw_characters, list) or not raw_characters:
        raise ValueError("名单 characters 不能为空")
    characters: list[HusbandoCharacter] = []
    seen_ids: set[int] = set()
    for index, item in enumerate(raw_characters):
        if not isinstance(item, dict):
            raise ValueError(f"名单第 {index + 1} 项不是对象")
        character_id = int(item.get("character_id", 0) or 0)
        name = str(item.get("name", "")).strip()
        name_cn = str(item.get("name_cn", "")).strip()
        work = str(item.get("work", "")).strip()
        intro = " ".join(str(item.get("intro", "")).split())
        if character_id <= 0 or character_id in seen_ids:
            raise ValueError(f"名单第 {index + 1} 项 character_id 非法或重复")
        seen_ids.add(character_id)
        if not name or len(name) > 60:
            raise ValueError(f"角色 {character_id} 的 name 缺失或过长")
        if not name_cn or len(name_cn) > 60:
            raise ValueError(f"角色 {character_id} 的 name_cn 缺失或过长")
        if not work or len(work) > 80:
            raise ValueError(f"角色 {character_id} 的 work 缺失或过长")
        if not intro or len(intro) > _MAX_INTRO_CHARS:
            raise ValueError(f"角色 {character_id} 的 intro 需为 1~{_MAX_INTRO_CHARS} 字")
        characters.append(
            HusbandoCharacter(
                character_id=character_id,
                name=name,
                name_cn=name_cn,
                work=work,
                intro=intro,
                tags=validate_themes(item.get("tags", [])),
                birthday=validate_birthday(item.get("birthday", "")),
            )
        )
    return HusbandoRoster(version=version, characters=tuple(characters))


def first_draw_card(character: HusbandoCharacter, *, theme: str = "") -> CommunityCard:
    return CommunityCard(
        title=f"今日老公 · {theme}" if theme else "今日老公",
        subtitle=f"{character.name_cn} · {character.work}",
        sections=(
            CardSection("缘分", (f"「{character.intro}」",)),
            CardSection("图鉴", (f"https://bgm.tv/character/{character.character_id}",)),
        ),
        footer="换缘分要等北京时间 0 点哦；今天再查还是他。角色信息来自 Bangumi。",
    )


def repeat_draw_line(character: HusbandoCharacter | None) -> str:
    if character is None:
        return "今天签的他暂时不在图鉴里了，明天会换新缘分～"
    return f"今天签的还是他哦：{character.name_cn}（{character.work}）。缘分一天一换，明天再来～"


class HusbandoService:
    """One deterministic pick per (group, user, local date), persisted on first draw."""

    def __init__(self, repository: ExtendedCommunityRepository, *, roster: HusbandoRoster | None = None):
        self._repository = repository
        self._roster = roster

    def roster(self) -> HusbandoRoster:
        if self._roster is None:
            self._roster = load_husbando_roster()
        return self._roster

    def local_date(self, now: float | None = None) -> str:
        settings = get_community_settings()
        timestamp = time.time() if now is None else now
        return datetime.fromtimestamp(timestamp, ZoneInfo(settings.timezone)).date().isoformat()

    def character(self, character_id: int) -> HusbandoCharacter | None:
        for item in self.roster().characters:
            if item.character_id == character_id:
                return item
        return None

    def themed_pool(self, theme: str) -> tuple[HusbandoCharacter, ...]:
        roster = self.roster()
        return tuple(item for item in roster.characters if theme in item.tags)

    async def draw(
        self,
        group_id: int,
        user_id: int,
        *,
        theme: str = "",
        now: float | None = None,
        rng: random.Random | None = None,
    ) -> HusbandoDraw:
        timestamp = time.time() if now is None else now
        local_date = self.local_date(timestamp)
        if theme:
            return await self._draw_themed(
                group_id, user_id, theme, timestamp=timestamp, rng=rng
            )
        current = await self._repository.get_daily_husbando(group_id, user_id, local_date)
        if current is not None:
            bumped = await self._repository.bump_daily_husbando_query(
                group_id, user_id, local_date, now=timestamp
            )
            return HusbandoDraw(
                result=bumped,
                character=self.character(bumped.character_id),
                first_today=False,
                local_date=local_date,
            )
        roster = self.roster()
        if not roster.characters:
            raise ValueError("今日老公名单为空，请联系管理员")
        picker = rng or random.Random(f"husbando:{group_id}:{user_id}:{local_date}")
        pick = picker.choice(roster.characters)
        result, inserted = await self._repository.record_daily_husbando(
            group_id, user_id, local_date, pick.character_id, roster.version, now=timestamp
        )
        return HusbandoDraw(
            result=result, character=self.character(result.character_id), first_today=inserted, local_date=local_date
        )

    async def _draw_themed(
        self,
        group_id: int,
        user_id: int,
        theme: str,
        *,
        timestamp: float,
        rng: random.Random | None,
    ) -> HusbandoDraw:
        """Themed draws persist to their own (kind, group, user, date, theme) slot."""
        validate_themes([theme])
        existing = await self._repository.get_daily_theme_result(
            "husbando", group_id, user_id, self.local_date(timestamp), theme
        )
        if existing is not None:
            bumped = await self._repository.bump_daily_theme_result(
                "husbando", group_id, user_id, self.local_date(timestamp), theme, now=timestamp
            )
            return HusbandoDraw(
                result=bumped,
                character=self.character(bumped.character_id),
                first_today=False,
                local_date=self.local_date(timestamp),
                theme=theme,
            )
        pool = self.themed_pool(theme)
        if not pool:
            raise ValueError(f"「{theme}」主题下暂无角色，敬请期待名单扩充。")
        picker = rng or random.Random(
            f"husbando-theme:{group_id}:{user_id}:{self.local_date(timestamp)}:{theme}"
        )
        pick = picker.choice(pool)
        result, inserted = await self._repository.record_daily_theme_result(
            "husbando", group_id, user_id, self.local_date(timestamp), theme,
            pick.character_id, self.roster().version, now=timestamp,
        )
        return HusbandoDraw(
            result=result,
            character=self.character(result.character_id),
            first_today=inserted,
            local_date=self.local_date(timestamp),
            theme=theme,
        )

    async def export_user_data(self, group_id: int, user_id: int) -> list[dict]:
        return await self._repository.export_user_husbando(group_id, user_id)

    async def clear_user_data(self, group_id: int, user_id: int) -> None:
        await self._repository.clear_user_husbando(group_id, user_id)
