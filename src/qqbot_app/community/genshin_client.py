"""Bounded Enka showcase access; no cookies, model calls or user-supplied URLs."""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from .config import get_community_settings

if TYPE_CHECKING:
    from .genshin_repository import GenshinRepository

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_SHOWCASE_CHARACTERS = 32
_UID = re.compile(r"[1-9][0-9]{8,9}")
_STAT_KEYS = ("2000", "2001", "2002", "28", "20", "22", "23", "30", "40", "41", "42", "43", "44", "45", "46")


class GenshinError(ValueError):
    """Only this curated message may be sent to the group."""


class EnkaError(GenshinError):
    def __init__(self, message: str, *, retry_seconds: int = 60):
        super().__init__(message)
        self.retry_seconds = retry_seconds


@dataclass(frozen=True)
class ShowcaseSnapshot:
    uid: str
    profile: dict[str, Any]
    fetched_at: float = 0
    expires_at: float = 0


def validate_uid(value: str) -> str:
    if not isinstance(value, str) or not _UID.fullmatch(value):
        raise GenshinError("UID 应为 9 或 10 位数字，请使用游戏内的 UID。")
    return value


def clean_text(value: Any, maximum: int = 48) -> str:
    if not isinstance(value, (str, int)):
        return ""
    text = "".join(ch for ch in str(value) if not unicodedata.category(ch).startswith("C"))
    return " ".join(text.split())[:maximum]


def _number(value: Any, maximum: float = 1e9, *, default: float | None = 0) -> float | None:
    if isinstance(value, bool):
        return default
    try:
        result = float(value)
        return result if math.isfinite(result) and 0 <= result <= maximum else default
    except (TypeError, ValueError, OverflowError):
        return default


@lru_cache(maxsize=1)
def load_catalog() -> dict:
    """Ship a reviewed Chinese-name snapshot so requests need no extra downloads."""
    return json.loads(Path(__file__).with_name("genshin_catalog.json").read_text(encoding="utf-8"))


def _name(name_hash: Any, fallback: str) -> str:
    return clean_text(load_catalog()["names"].get(str(name_hash), fallback), 48)


def _item_stat(raw: Any, *, sub: bool = False) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    key = "appendPropId" if sub else "mainPropId"
    # Current live responses use statValue; older documented examples use propValue.
    return {"name": clean_text(raw.get(key), 48), "value": _number(raw.get("statValue", raw.get("propValue")))}


def _character(raw: dict) -> dict:
    avatar_id = int(_number(raw.get("avatarId", raw.get("avatarID")), 999999999))
    depot = int(_number(raw.get("skillDepotId"), 999999999))
    catalog = load_catalog()["characters"]
    meta = catalog.get(f"{avatar_id}-{depot}", catalog.get(str(avatar_id), {}))
    props = raw.get("propMap") if isinstance(raw.get("propMap"), dict) else {}
    level = props.get("4001", {})
    fight = raw.get("fightPropMap") if isinstance(raw.get("fightPropMap"), dict) else {}
    skill_map = raw.get("skillLevelMap") if isinstance(raw.get("skillLevelMap"), dict) else {}
    extras = raw.get("proudSkillExtraLevelMap") if isinstance(raw.get("proudSkillExtraLevelMap"), dict) else {}
    proud = meta.get("proud_map", {})
    talents = [
        min(15, int(_number(skill_map.get(str(skill)), 15)) +
            int(_number(extras.get(str(proud.get(str(skill)))), 6)))
        for skill in meta.get("skill_order", [])[:3]
    ]
    constellation = raw.get("talentIdList")
    constellation = min(6, len(constellation)) if isinstance(constellation, list) else 0
    equipment = raw.get("equipList")
    equipment = equipment[:6] if isinstance(equipment, list) else []
    weapon: dict = {}
    artifacts: list[dict] = []
    for item in equipment:
        if not isinstance(item, dict) or not isinstance(item.get("flat"), dict):
            continue
        flat = item["flat"]
        item_id = int(_number(item.get("itemId")))
        if isinstance(item.get("weapon"), dict):
            details = item["weapon"]
            affixes = details.get("affixMap") if isinstance(details.get("affixMap"), dict) else {}
            weapon = {
                "name": _name(flat.get("nameTextMapHash"), f"武器 #{item_id}"),
                "level": int(_number(details.get("level"), 200)),
                "refinement": min(5, 1 + int(_number(next(iter(affixes.values()), 0), 4))),
            }
        elif isinstance(item.get("reliquary"), dict) and len(artifacts) < 5:
            subs = flat.get("reliquarySubstats")
            subs = subs[:4] if isinstance(subs, list) else []
            artifacts.append({
                "slot": clean_text(flat.get("equipType"), 30),
                "set": _name(flat.get("setNameTextMapHash"), "未知套装"),
                "level": max(0, int(_number(item["reliquary"].get("level"), 50)) - 1),
                "main": _item_stat(flat.get("reliquaryMainstat")),
                "subs": [_item_stat(sub, sub=True) for sub in subs],
            })
    return {
        "id": avatar_id, "name": _name(meta.get("name_hash"), f"角色 #{avatar_id}"),
        "element": clean_text(meta.get("element"), 12),
        "level": int(_number(level.get("val"), 200)) if isinstance(level, dict) else 0,
        "constellation": constellation, "talents": talents,
        "stats": {key: value for key in _STAT_KEYS if key in fight
                  and (value := _number(fight[key], default=None)) is not None},
        "weapon": weapon, "artifacts": artifacts,
    }


def parse_showcase(payload: Any, uid: str, *, now: float) -> ShowcaseSnapshot:
    if not isinstance(payload, dict) or not isinstance(payload.get("playerInfo"), dict):
        raise EnkaError("原神资料暂时无法解析，请稍后再试。")
    if payload.get("uid") is not None and str(payload["uid"]) != uid:
        raise EnkaError("接口返回的 UID 不一致，本次查询已取消。")
    info = payload["playerInfo"]
    ttl = int(_number(payload.get("ttl", 60), 86400))
    avatars = payload.get("avatarInfoList")
    avatars = avatars[:MAX_SHOWCASE_CHARACTERS] if isinstance(avatars, list) else []
    characters = [_character(raw) for raw in avatars if isinstance(raw, dict)]
    characters = [character for character in characters if character["id"] > 0]
    shown = info.get("showAvatarInfoList")
    shown = shown[:MAX_SHOWCASE_CHARACTERS] if isinstance(shown, list) else []
    public_roster = []
    for raw in shown:
        if not isinstance(raw, dict):
            continue
        character_id = int(_number(raw.get("avatarId")))
        meta = load_catalog()["characters"].get(str(character_id), {})
        public_roster.append({
            "id": character_id, "name": _name(meta.get("name_hash"), f"角色 #{character_id}"),
            "level": int(_number(raw.get("level"), 200)),
        })
    # Only structured public facts enter SQLite or a card. Signatures, owner
    # objects and the raw provider response never enter logs, exports or models.
    profile = {
        "nickname": clean_text(info.get("nickname"), 32) or "旅行者",
        "level": int(_number(info.get("level"), 100)),
        "world_level": int(_number(info.get("worldLevel"), 20)),
        "achievements": int(_number(info.get("finishAchievementNum"), 100000)),
        "abyss_floor": int(_number(info.get("towerFloorIndex"), 100)),
        "abyss_chamber": int(_number(info.get("towerLevelIndex"), 100)),
        "characters": characters, "showcase": public_roster,
    }
    return ShowcaseSnapshot(uid, profile, now, now + max(30, ttl))


class EnkaClient:
    def __init__(
        self, repository: GenshinRepository, *, transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self._repository = repository
        self._transport = transport
        self._clock = clock
        self._cache: OrderedDict[str, ShowcaseSnapshot] = OrderedDict()
        self._epoch = 0
        self._slots = asyncio.Semaphore(4)

    def evict(self, uid: str) -> None:
        self._epoch += 1
        self._cache.pop(uid, None)

    async def fetch(self, uid: str, group_id: int, user_id: int) -> ShowcaseSnapshot:
        validate_uid(uid)
        now = self._clock()
        cached = self._cache.get(uid)
        if cached and cached.expires_at > now:
            self._cache.move_to_end(uid)
            return cached
        settings = get_community_settings()
        request_id, wait = await self._repository.reserve_request(
            uid, group_id, user_id, clock=self._clock, cooldown=settings.genshin_api_cooldown_seconds,
            group_daily_limit=settings.genshin_api_max_per_group_day,
            user_daily_limit=settings.genshin_api_max_per_user_day,
        )
        if not request_id:
            if wait >= 86400:
                raise EnkaError("原神接口查询额度已用完，请明天再试；已有缓存仍可查看。", retry_seconds=wait)
            raise EnkaError(f"接口缓存或查询冷却尚未结束，请约 {wait} 秒后再试。", retry_seconds=wait)
        epoch = self._epoch
        try:
            async with asyncio.timeout(settings.genshin_api_timeout_seconds):
                async with self._slots:
                    snapshot = await self._request(uid, timeout=settings.genshin_api_timeout_seconds)
        except (httpx.HTTPError, TimeoutError):
            error = EnkaError("原神资料接口连接超时或不可用，请稍后再试。")
            await self._repository.finish_request(uid, request_id, next_request_at=self._clock() + 60, now=self._clock())
            raise error from None
        except EnkaError as error:
            await self._repository.finish_request(
                uid, request_id, next_request_at=self._clock() + error.retry_seconds, now=self._clock(),
            )
            raise
        await self._repository.finish_request(uid, request_id, next_request_at=snapshot.expires_at, now=self._clock())
        if epoch == self._epoch:
            self._cache[uid] = snapshot
            self._cache.move_to_end(uid)
            while len(self._cache) > 128:
                self._cache.popitem(last=False)
        return snapshot

    async def _request(self, uid: str, *, timeout: int) -> ShowcaseSnapshot:
        # The canonical endpoint has no trailing slash. Legacy documented paths
        # currently redirect; redirects remain disabled to keep the origin fixed.
        async with httpx.AsyncClient(
            timeout=timeout, follow_redirects=False, transport=self._transport,
            headers={"User-Agent": "Xiaohuohou-Genshin/1.0 (+https://github.com/YouRen1320/qqbot)",
                     "Accept": "application/json"},
        ) as client:
            async with client.stream("GET", f"https://enka.network/api/uid/{uid}") as response:
                messages = {
                    400: "UID 格式有误，请检查游戏内的 UID。",
                    404: "没有找到这个原神账号，请检查 UID 和服务器。",
                    424: "原神正在维护或更新，资料暂时不可用。",
                    429: "原神资料接口正在限流，请稍后再试。",
                }
                if response.status_code != 200:
                    retry = 60
                    if response.status_code == 429:
                        retry = max(60, int(_number(response.headers.get("Retry-After"), 86400)))
                    raise EnkaError(messages.get(response.status_code, "原神资料接口暂时不可用，请稍后再试。"), retry_seconds=retry)
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise EnkaError("原神资料超过大小上限，本次查询已取消。")
                try:
                    payload = json.loads(body)
                except (ValueError, UnicodeDecodeError):
                    raise EnkaError("原神资料接口返回异常，请稍后再试。") from None
        return parse_showcase(payload, uid, now=self._clock())
