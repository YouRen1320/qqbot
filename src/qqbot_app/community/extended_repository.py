"""Parameterized repository for the post-Release-1 community feature set.

The module deliberately shares :mod:`qqbot_app.plugin.db`'s singleton connection.
Services never open their own SQLite connection, which keeps WAL, transactions and
shutdown semantics consistent with the rest of the bot.
"""

from __future__ import annotations

import json
import math
import re
import uuid
from time import time
from typing import Any, Iterable

from ..plugin import db
from .models import (
    AFFINITY_LEVELS,
    AchievementDefinition,
    AchievementProgress,
    AffinityOverviewRow,
    AffinityStoryRow,
    CommunityDomainEvent,
    DailyHusbandoResult,
    DailyThemeResult,
    DailyWaifuResult,
    GamePlayer,
    GameSession,
    GenshinQuizAnswer,
    GenshinQuizScore,
    GenshinQuizSession,
    GroupPetState,
    GroupSeason,
    KnowledgeItem,
    PartnerCollection,
    PartnerRankRow,
    Poll,
    PollOption,
    PollSummary,
    PollVote,
    TimeCapsule,
    UserAchievement,
    XpAward,
    affinity_level_for,
)

_POLL_TYPES = frozenset({"single", "yes_no", "multiple", "ranked"})
_POLL_ACTIONS = frozenset(
    {"", "select_report_theme", "select_next_game", "select_event_time", "select_pet_story_choice"}
)
_KNOWLEDGE_TYPES = frozenset({"text", "link", "code", "file", "image", "guide"})
_SAFE_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{1,63}$")
_knowledge_fts_available = False


def _json_dict(raw: Any) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _json_list(raw: Any) -> list[Any]:
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    return value if isinstance(value, list) else []


def _poll_from_row(row) -> Poll:
    return Poll(
        id=int(row[0]),
        group_id=int(row[1]),
        creator_user_id=int(row[2]),
        title=str(row[3]),
        description=str(row[4]),
        poll_type=str(row[5]),
        anonymous_display=bool(row[6]),
        status=str(row[7]),
        min_voters=int(row[8]),
        pass_ratio=float(row[9]) if row[9] is not None else None,
        closes_at=float(row[10]),
        result=_json_dict(row[11]),
        action_type=str(row[12]),
        action_payload=_json_dict(row[13]),
        created_at=float(row[14]),
        opened_at=float(row[15]) if row[15] is not None else None,
        closed_at=float(row[16]) if row[16] is not None else None,
    )


_POLL_SELECT = """
SELECT id, group_id, creator_user_id, title, description, poll_type,
       anonymous_display, status, min_voters, pass_ratio, closes_at,
       result_json, action_type, action_payload_json, created_at, opened_at, closed_at
FROM polls
"""


def _poll_option_from_row(row) -> PollOption:
    return PollOption(
        id=int(row[0]),
        poll_id=int(row[1]),
        option_key=str(row[2]),
        label=str(row[3]),
        sort_order=int(row[4]),
    )


def _poll_vote_from_row(row) -> PollVote:
    payload = _json_dict(row[2])
    choices = tuple(str(item) for item in payload.get("choices", []) if str(item))
    ranking = tuple(str(item) for item in payload.get("ranking", []) if str(item))
    return PollVote(
        poll_id=int(row[0]),
        voter_user_id=int(row[1]),
        choices=choices,
        ranking=ranking,
        created_at=float(row[3]),
        updated_at=float(row[4]),
    )


def _definition_from_row(row) -> AchievementDefinition:
    return AchievementDefinition(
        code=str(row[0]),
        name=str(row[1]),
        description=str(row[2]),
        icon=str(row[3]),
        category=str(row[4]),
        threshold=int(row[5]),
        repeatable=bool(row[6]),
        enabled=bool(row[7]),
    )


def _achievement_from_row(row) -> UserAchievement:
    return UserAchievement(
        group_id=int(row[0]),
        user_id=int(row[1]),
        achievement_code=str(row[2]),
        season_id=int(row[3]),
        awarded_at=float(row[4]),
        source_event_id=str(row[5]),
    )


def _season_from_row(row) -> GroupSeason:
    return GroupSeason(
        id=int(row[0]),
        group_id=int(row[1]),
        season_no=int(row[2]),
        name=str(row[3]),
        starts_at=float(row[4]),
        ends_at=float(row[5]),
        status=str(row[6]),
        story_state=_json_dict(row[7]),
    )


def _pet_from_row(group_id: int, row) -> GroupPetState:
    if row is None:
        return GroupPetState(group_id, 1, 0, "normal", 100, 0, "", (), 0.0)
    return GroupPetState(
        group_id=int(row[0]),
        level=int(row[1]),
        xp=int(row[2]),
        mood=str(row[3]),
        energy=int(row[4]),
        intimacy=int(row[5]),
        theme=str(row[6]),
        unlocked=tuple(str(item) for item in _json_list(row[7])),
        updated_at=float(row[8]),
    )


def _knowledge_from_row(row) -> KnowledgeItem:
    return KnowledgeItem(
        id=int(row[0]),
        group_id=int(row[1]),
        creator_user_id=int(row[2]),
        source_message_id=int(row[3]),
        item_type=str(row[4]),
        title=str(row[5]),
        summary=str(row[6]),
        content=str(row[7]),
        source_url=str(row[8]),
        file_ref=str(row[9]),
        file_name=str(row[10]),
        mime_type=str(row[11]),
        file_size=int(row[12]),
        tags=tuple(str(item) for item in _json_list(row[13])),
        status=str(row[14]),
        created_at=float(row[15]),
        updated_at=float(row[16]),
    )


_KNOWLEDGE_SELECT = """
SELECT id, group_id, creator_user_id, source_message_id, item_type, title,
       summary, content, source_url, file_ref, file_name, mime_type, file_size,
       tags_json, status, created_at, updated_at
FROM knowledge_items
"""


def _capsule_from_row(row) -> TimeCapsule:
    return TimeCapsule(
        id=int(row[0]),
        group_id=int(row[1]),
        creator_user_id=int(row[2]),
        target_type=str(row[3]),
        target_user_id=int(row[4]),
        content_text=str(row[5]),
        media_ref=str(row[6]),
        deliver_at=float(row[7]),
        status=str(row[8]),
        job_id=int(row[9]) if row[9] is not None else None,
        created_at=float(row[10]),
        delivered_at=float(row[11]) if row[11] is not None else None,
        cancelled_at=float(row[12]) if row[12] is not None else None,
    )


_CAPSULE_SELECT = """
SELECT id, group_id, creator_user_id, target_type, target_user_id, content_text,
       media_ref, deliver_at, status, job_id, created_at, delivered_at, cancelled_at
FROM time_capsules
"""


def _game_from_row(row) -> GameSession:
    return GameSession(
        id=str(row[0]),
        group_id=int(row[1]),
        game_type=str(row[2]),
        status=str(row[3]),
        host_user_id=int(row[4]),
        state=_json_dict(row[5]),
        round_no=int(row[6]),
        deadline=float(row[7]) if row[7] is not None else None,
        created_at=float(row[8]),
        updated_at=float(row[9]),
        completed_at=float(row[10]) if row[10] is not None else None,
    )


_GAME_SELECT = """
SELECT id, group_id, game_type, status, host_user_id, state_json, round_no,
       deadline, created_at, updated_at, completed_at
FROM game_sessions
"""


def _player_from_row(row) -> GamePlayer:
    return GamePlayer(
        session_id=str(row[0]),
        user_id=int(row[1]),
        nick_snapshot=str(row[2]),
        score=int(row[3]),
        state=_json_dict(row[4]),
        joined_at=float(row[5]),
        updated_at=float(row[6]),
    )


def _waifu_from_row(row) -> DailyWaifuResult:
    return DailyWaifuResult(
        group_id=int(row[0]),
        user_id=int(row[1]),
        local_date=str(row[2]),
        character_id=int(row[3]),
        roster_version=str(row[4]),
        query_count=int(row[5]),
        created_at=float(row[6]),
        updated_at=float(row[7]),
    )


def _husbando_from_row(row) -> DailyHusbandoResult:
    return DailyHusbandoResult(
        group_id=int(row[0]),
        user_id=int(row[1]),
        local_date=str(row[2]),
        character_id=int(row[3]),
        roster_version=str(row[4]),
        query_count=int(row[5]),
        created_at=float(row[6]),
        updated_at=float(row[7]),
    )


def _quiz_session_from_row(row) -> GenshinQuizSession:
    return GenshinQuizSession(
        group_id=int(row[0]),
        host_user_id=int(row[1]),
        status=str(row[2]),
        include_spoiler=bool(row[3]),
        total_questions=int(row[4]),
        round_no=int(row[5]),
        next_action=str(row[6]),
        next_action_at=float(row[7]),
        state=_json_dict(row[8]),
        created_at=float(row[9]),
        updated_at=float(row[10]),
        completed_at=float(row[11]) if row[11] is not None else None,
    )


def _quiz_answer_from_row(row) -> GenshinQuizAnswer:
    return GenshinQuizAnswer(
        group_id=int(row[0]),
        round_no=int(row[1]),
        user_id=int(row[2]),
        picked=str(row[3]),
        correct=bool(row[4]),
        nick_snapshot=str(row[5]),
        created_at=float(row[6]),
    )


def _quiz_score_from_row(row) -> GenshinQuizScore:
    return GenshinQuizScore(
        group_id=int(row[0]),
        user_id=int(row[1]),
        score=int(row[2]),
        correct_count=int(row[3]),
        games_played=int(row[4]),
        last_correct_at=float(row[5]),
        updated_at=float(row[6]),
    )


def _theme_result_from_row(row) -> DailyThemeResult:
    return DailyThemeResult(
        kind=str(row[0]),
        group_id=int(row[1]),
        user_id=int(row[2]),
        local_date=str(row[3]),
        theme=str(row[4]),
        character_id=int(row[5]),
        roster_version=str(row[6]),
        query_count=int(row[7]),
        created_at=float(row[8]),
        updated_at=float(row[9]),
    )


def _partner_collection_from_row(row) -> PartnerCollection:
    return PartnerCollection(
        kind=str(row[0]),
        group_id=int(row[1]),
        user_id=int(row[2]),
        character_id=int(row[3]),
        source=str(row[4]),
        meet_count=int(row[5]),
        first_seen_at=float(row[6]),
        last_seen_at=float(row[7]),
    )


class ExtendedCommunityRepository:
    """Repository methods for polls, achievements, pet, knowledge, capsules and games."""

    # ---- Domain events -------------------------------------------------
    async def add_domain_event(self, event: CommunityDomainEvent) -> bool:
        encoded = json.dumps(event.payload, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > 32768:
            raise ValueError("domain event payload must not exceed 32 KiB")
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """
                INSERT INTO community_domain_events(
                    event_id, event_type, group_id, actor_user_id, object_type,
                    object_id, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO NOTHING
                """,
                (
                    event.event_id[:160],
                    event.event_type[:80],
                    event.group_id,
                    event.actor_user_id,
                    event.object_type[:40],
                    event.object_id[:100],
                    encoded,
                    event.created_at,
                ),
            )
            return cursor.rowcount == 1

    async def recent_domain_events(
        self, group_id: int, *, event_type: str = "", limit: int = 50
    ) -> list[CommunityDomainEvent]:
        params: list[Any] = [group_id]
        where = "group_id = ?"
        if event_type:
            where += " AND event_type = ?"
            params.append(event_type)
        params.append(max(1, min(limit, 200)))
        rows = await db.fetch_all(
            f"""SELECT event_id, event_type, group_id, actor_user_id, object_type,
                       object_id, payload_json, created_at
                FROM community_domain_events WHERE {where}
                ORDER BY created_at DESC LIMIT ?""",
            tuple(params),
        )
        return [
            CommunityDomainEvent(
                event_id=str(row[0]),
                event_type=str(row[1]),
                group_id=int(row[2]),
                actor_user_id=int(row[3]),
                object_type=str(row[4]),
                object_id=str(row[5]),
                payload=_json_dict(row[6]),
                created_at=float(row[7]),
            )
            for row in rows
        ]

    async def domain_event_consumer_processed(self, event_id: str, consumer: str) -> bool:
        row = await db.fetch_one(
            "SELECT success FROM community_domain_event_consumers WHERE event_id = ? AND consumer = ?",
            (event_id, consumer),
        )
        return bool(row and int(row[0]) == 1)

    async def pending_domain_events_for_consumer(
        self, consumer: str, *, limit: int = 500
    ) -> list[CommunityDomainEvent]:
        """Return oldest events missing a successful delivery to one named consumer."""
        value = consumer.strip()[:80]
        if not value:
            return []
        rows = await db.fetch_all(
            """
            SELECT e.event_id, e.event_type, e.group_id, e.actor_user_id,
                   e.object_type, e.object_id, e.payload_json, e.created_at
            FROM community_domain_events e
            LEFT JOIN community_domain_event_consumers c
              ON c.event_id = e.event_id AND c.consumer = ?
            WHERE c.event_id IS NULL OR c.success = 0
            ORDER BY e.created_at, e.event_id
            LIMIT ?
            """,
            (value, max(1, min(limit, 5000))),
        )
        return [
            CommunityDomainEvent(
                event_id=str(row[0]),
                event_type=str(row[1]),
                group_id=int(row[2]),
                actor_user_id=int(row[3]),
                object_type=str(row[4]),
                object_id=str(row[5]),
                payload=_json_dict(row[6]),
                created_at=float(row[7]),
            )
            for row in rows
        ]

    async def mark_domain_event_consumer(
        self,
        event_id: str,
        consumer: str,
        *,
        success: bool,
        error_type: str = "",
        now: float | None = None,
    ) -> None:
        async with db.transaction() as connection:
            await connection.execute(
                """
                INSERT INTO community_domain_event_consumers(
                    event_id, consumer, processed_at, success, error_type
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(event_id, consumer) DO UPDATE SET
                    processed_at = excluded.processed_at,
                    success = excluded.success,
                    error_type = excluded.error_type
                """,
                (
                    event_id,
                    consumer[:80],
                    time() if now is None else now,
                    int(success),
                    error_type[:120],
                ),
            )

    # ---- Group preferences -------------------------------------------
    async def get_group_preferences(self, group_id: int) -> dict[str, Any]:
        row = await db.fetch_one(
            "SELECT report_theme, next_game, updated_at FROM community_group_preferences WHERE group_id = ?",
            (group_id,),
        )
        if row is None:
            return {"report_theme": "", "next_game": "", "updated_at": 0.0}
        return {
            "report_theme": str(row[0]),
            "next_game": str(row[1]),
            "updated_at": float(row[2]),
        }

    async def set_group_preference(
        self, group_id: int, field: str, value: str, *, now: float | None = None
    ) -> dict[str, Any]:
        if field not in {"report_theme", "next_game"}:
            raise ValueError("unsupported group preference")
        clean = " ".join((value or "").split()).strip()[:120]
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                """INSERT INTO community_group_preferences(
                       group_id, report_theme, next_game, updated_at
                   ) VALUES (?, '', '', ?)
                   ON CONFLICT(group_id) DO NOTHING""",
                (group_id, timestamp),
            )
            await connection.execute(
                f"UPDATE community_group_preferences SET {field} = ?, updated_at = ? WHERE group_id = ?",
                (clean, timestamp, group_id),
            )
        return await self.get_group_preferences(group_id)

    # ---- Polls --------------------------------------------------------
    async def create_poll(
        self,
        group_id: int,
        creator_user_id: int,
        *,
        title: str,
        description: str,
        poll_type: str,
        options: Iterable[str],
        closes_at: float,
        anonymous_display: bool = True,
        min_voters: int = 1,
        pass_ratio: float | None = None,
        action_type: str = "",
        action_payload: dict[str, Any] | None = None,
        max_active: int = 5,
        max_options: int = 10,
        now: float | None = None,
    ) -> Poll:
        timestamp = time() if now is None else now
        title = " ".join(title.split()).strip()
        description = description.strip()
        if not title or len(title) > 120:
            raise ValueError("投票标题必须为 1～120 字")
        if len(description) > 1000:
            raise ValueError("投票说明最多 1000 字")
        if poll_type not in _POLL_TYPES:
            raise ValueError("不支持的投票类型")
        if closes_at <= timestamp:
            raise ValueError("投票截止时间必须晚于当前时间")
        if min_voters < 1:
            raise ValueError("最低投票人数必须大于 0")
        if pass_ratio is not None and not 0 < pass_ratio <= 1:
            raise ValueError("通过比例必须在 0～1 之间")
        if action_type not in _POLL_ACTIONS:
            raise ValueError("投票结果动作不在白名单")
        cleaned: list[str] = []
        for label in options:
            value = " ".join(str(label).split()).strip()
            if value and value not in cleaned:
                cleaned.append(value[:80])
        if poll_type == "yes_no":
            cleaned = ["赞成", "反对"]
        if len(cleaned) < 2 or len(cleaned) > max_options:
            raise ValueError(f"投票选项必须为 2～{max_options} 个")
        action_encoded = json.dumps(action_payload or {}, ensure_ascii=False, separators=(",", ":"))
        async with db.transaction(immediate=True) as connection:
            # Cup creation shares the write lock with its uniqueness check. Ordinary
            # user-created poll titles cannot impersonate this internal game marker.
            if (action_payload or {}).get("game") == "popularity_cup":
                cursor = await connection.execute(
                    "SELECT id FROM polls WHERE group_id = ? AND status IN ('draft', 'open')"
                    " AND json_extract(action_payload_json, '$.game') = 'popularity_cup' LIMIT 1", (group_id,),
                )
                exists = await cursor.fetchone()
                await cursor.close()
                if exists:
                    raise ValueError("人气杯已经在进行中，先查看结果。")
            cursor = await connection.execute(
                "SELECT COUNT(*) FROM polls WHERE group_id = ? AND status IN ('draft', 'open')",
                (group_id,),
            )
            active = int((await cursor.fetchone())[0])
            await cursor.close()
            if active >= max_active:
                raise ValueError(f"本群同时最多有 {max_active} 个进行中的投票")
            cursor = await connection.execute(
                """
                INSERT INTO polls(
                    group_id, creator_user_id, title, description, poll_type,
                    anonymous_display, status, min_voters, pass_ratio, closes_at,
                    action_type, action_payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?)
                """,
                (
                    group_id,
                    creator_user_id,
                    title,
                    description[:1000],
                    poll_type,
                    int(anonymous_display),
                    min_voters,
                    pass_ratio,
                    closes_at,
                    action_type,
                    action_encoded[:4000],
                    timestamp,
                ),
            )
            poll_id = int(cursor.lastrowid or 0)
            for index, label in enumerate(cleaned):
                key = chr(ord("A") + index) if index < 26 else str(index + 1)
                await connection.execute(
                    "INSERT INTO poll_options(poll_id, option_key, label, sort_order) VALUES (?, ?, ?, ?)",
                    (poll_id, key, label, index),
                )
        poll = await self.get_poll(group_id, poll_id)
        if poll is None:
            raise RuntimeError("投票创建后无法读取")
        return poll

    async def get_poll(self, group_id: int, poll_id: int) -> Poll | None:
        row = await db.fetch_one(_POLL_SELECT + " WHERE group_id = ? AND id = ?", (group_id, poll_id))
        return _poll_from_row(row) if row else None

    async def list_polls(
        self, group_id: int, *, statuses: tuple[str, ...] = ("open",), limit: int = 20
    ) -> list[Poll]:
        allowed = tuple(status for status in statuses if status in {"draft", "open", "closed", "cancelled"})
        if not allowed:
            return []
        marks = ",".join("?" for _ in allowed)
        rows = await db.fetch_all(
            _POLL_SELECT + f" WHERE group_id = ? AND status IN ({marks}) ORDER BY id DESC LIMIT ?",
            (group_id, *allowed, max(1, min(limit, 100))),
        )
        return [_poll_from_row(row) for row in rows]

    async def cancel_poll_close_job(self, group_id: int, poll_id: int, *, now: float) -> None:
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                "UPDATE community_jobs SET status = 'cancelled', updated_at = ?"
                " WHERE group_id = ? AND dedupe_key = ? AND status IN ('pending', 'failed')",
                (now, group_id, f"poll-close:{group_id}:{poll_id}"),
            )

    async def find_game_poll(self, group_id: int, game: str, *, closed: bool = False) -> Poll | None:
        statuses = "('closed')" if closed else "('draft', 'open')"
        row = await db.fetch_one(
            _POLL_SELECT + " WHERE group_id = ? AND json_extract(action_payload_json, '$.game') = ?"
            + f" AND status IN {statuses} ORDER BY id DESC LIMIT 1", (group_id, game),
        )
        return _poll_from_row(row) if row else None

    async def list_poll_options(self, group_id: int, poll_id: int) -> list[PollOption]:
        rows = await db.fetch_all(
            """
            SELECT o.id, o.poll_id, o.option_key, o.label, o.sort_order
            FROM poll_options o JOIN polls p ON p.id = o.poll_id
            WHERE p.group_id = ? AND p.id = ? ORDER BY o.sort_order, o.id
            """,
            (group_id, poll_id),
        )
        return [_poll_option_from_row(row) for row in rows]

    async def open_poll(self, group_id: int, poll_id: int, *, now: float | None = None) -> Poll:
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                "UPDATE polls SET status = 'open', opened_at = ? WHERE group_id = ? AND id = ? AND status = 'draft'",
                (timestamp, group_id, poll_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("投票不存在或已经开放")
        poll = await self.get_poll(group_id, poll_id)
        assert poll is not None
        return poll

    async def get_poll_vote(self, group_id: int, poll_id: int, user_id: int) -> PollVote | None:
        row = await db.fetch_one(
            """
            SELECT v.poll_id, v.voter_user_id, v.vote_json, v.created_at, v.updated_at
            FROM poll_votes v JOIN polls p ON p.id = v.poll_id
            WHERE p.group_id = ? AND p.id = ? AND v.voter_user_id = ?
            """,
            (group_id, poll_id, user_id),
        )
        return _poll_vote_from_row(row) if row else None

    async def cast_poll_vote(
        self,
        group_id: int,
        poll_id: int,
        user_id: int,
        *,
        choices: Iterable[str] = (),
        ranking: Iterable[str] = (),
        now: float | None = None,
    ) -> PollVote:
        timestamp = time() if now is None else now
        poll = await self.get_poll(group_id, poll_id)
        if poll is None or poll.status != "open":
            raise ValueError("投票不存在或已经结束")
        if timestamp >= poll.closes_at:
            raise ValueError("投票已经到截止时间")
        options = await self.list_poll_options(group_id, poll_id)
        valid = {item.option_key.casefold(): item.option_key for item in options}
        selected = []
        for item in choices:
            key = valid.get(str(item).strip().casefold())
            if key and key not in selected:
                selected.append(key)
        ranked = []
        for item in ranking:
            key = valid.get(str(item).strip().casefold())
            if key and key not in ranked:
                ranked.append(key)
        if poll.poll_type in {"single", "yes_no"}:
            if len(selected) != 1:
                raise ValueError("该投票只能选择一个选项")
            ranked = []
        elif poll.poll_type == "multiple":
            if not selected:
                raise ValueError("至少选择一个选项")
            ranked = []
        elif poll.poll_type == "ranked":
            if len(ranked) < 2 or set(ranked) != set(valid.values()):
                raise ValueError("排序投票必须完整排列全部选项")
            selected = []
        payload = json.dumps({"choices": selected, "ranking": ranked}, separators=(",", ":"))
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                """
                INSERT INTO poll_votes(poll_id, voter_user_id, vote_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(poll_id, voter_user_id) DO UPDATE SET
                    vote_json = excluded.vote_json,
                    updated_at = excluded.updated_at
                """,
                (poll_id, user_id, payload, timestamp, timestamp),
            )
        vote = await self.get_poll_vote(group_id, poll_id, user_id)
        assert vote is not None
        return vote

    async def remove_poll_vote(self, group_id: int, poll_id: int, user_id: int) -> bool:
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """
                DELETE FROM poll_votes
                WHERE poll_id = ? AND voter_user_id = ?
                  AND EXISTS (SELECT 1 FROM polls WHERE id = ? AND group_id = ? AND status = 'open')
                """,
                (poll_id, user_id, poll_id, group_id),
            )
            return cursor.rowcount == 1

    async def poll_summary(self, group_id: int, poll_id: int, *, viewer_user_id: int = 0) -> PollSummary:
        poll = await self.get_poll(group_id, poll_id)
        if poll is None:
            raise ValueError("投票不存在")
        options = await self.list_poll_options(group_id, poll_id)
        counts = {item.option_key: 0 for item in options}
        rows = await db.fetch_all(
            "SELECT vote_json FROM poll_votes WHERE poll_id = ?",
            (poll_id,),
        )
        for row in rows:
            payload = _json_dict(row[0])
            if poll.poll_type == "ranked":
                ranking = [str(item) for item in payload.get("ranking", [])]
                length = len(ranking)
                for index, key in enumerate(ranking):
                    if key in counts:
                        counts[key] += max(0, length - index)
            else:
                for key in payload.get("choices", []):
                    key = str(key)
                    if key in counts:
                        counts[key] += 1
        viewer = await self.get_poll_vote(group_id, poll_id, viewer_user_id) if viewer_user_id else None
        return PollSummary(poll, tuple(options), counts, len(rows), viewer)

    async def clear_user_poll_data(self, group_id: int, user_id: int, *, now: float | None = None) -> None:
        """Remove a member's votes and cancel only their unpublished poll drafts."""
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                """DELETE FROM poll_votes
                   WHERE voter_user_id = ? AND poll_id IN (
                       SELECT id FROM polls WHERE group_id = ?
                   )""",
                (user_id, group_id),
            )
            await connection.execute(
                """UPDATE polls SET status = 'cancelled', closed_at = ?
                   WHERE group_id = ? AND creator_user_id = ? AND status = 'draft'""",
                (timestamp, group_id, user_id),
            )

    async def close_poll(
        self, group_id: int, poll_id: int, *, now: float | None = None, force: bool = False
    ) -> PollSummary:
        timestamp = time() if now is None else now
        summary = await self.poll_summary(group_id, poll_id)
        poll = summary.poll
        if poll.status == "closed":
            return summary
        if poll.status != "open":
            raise ValueError("只有开放中的投票可以结束")
        if not force and timestamp < poll.closes_at:
            raise ValueError("投票还没有到截止时间")
        winner = ""
        tied = False
        if summary.counts:
            highest = max(summary.counts.values())
            leaders = sorted(key for key, value in summary.counts.items() if value == highest)
            if highest > 0 and len(leaders) == 1:
                winner = leaders[0]
            elif highest > 0 and len(leaders) > 1:
                tied = True
        passed = summary.voter_count >= poll.min_voters
        if poll.poll_type == "yes_no":
            yes = summary.counts.get("A", 0)
            ratio = yes / summary.voter_count if summary.voter_count else 0.0
            passed = passed and ratio >= (poll.pass_ratio if poll.pass_ratio is not None else 0.5)
            # A yes/no proposal cannot pass when yes and no are tied.
            tied = summary.counts.get("A", 0) == summary.counts.get("B", 0) and summary.voter_count > 0
            if tied:
                winner = ""
                passed = False
        elif tied or not winner:
            # Selection actions require one unambiguous winner. A normal poll still
            # retains its counts, but no automatic side effect is allowed on a tie.
            passed = False
        result = {
            "counts": summary.counts,
            "voter_count": summary.voter_count,
            "winner": winner,
            "tied": tied,
            "passed": passed,
        }
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """
                UPDATE polls SET status = 'closed', result_json = ?, closed_at = ?
                WHERE group_id = ? AND id = ? AND status = 'open'
                """,
                (json.dumps(result, ensure_ascii=False, separators=(",", ":")), timestamp, group_id, poll_id),
            )
            if cursor.rowcount != 1:
                current = await self.get_poll(group_id, poll_id)
                if current is None or current.status != "closed":
                    raise ValueError("投票状态已变化")
        return await self.poll_summary(group_id, poll_id)

    async def cancel_poll(self, group_id: int, poll_id: int, *, now: float | None = None) -> bool:
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """UPDATE polls SET status = 'cancelled', closed_at = ?
                   WHERE group_id = ? AND id = ? AND status IN ('draft', 'open')""",
                (timestamp, group_id, poll_id),
            )
            return cursor.rowcount == 1

    # ---- Achievement definitions and awards --------------------------
    async def upsert_achievement_definition(self, definition: AchievementDefinition) -> None:
        if not _SAFE_CODE_RE.fullmatch(definition.code):
            raise ValueError("invalid achievement code")
        if definition.threshold < 1:
            raise ValueError("achievement threshold must be positive")
        async with db.transaction() as connection:
            await connection.execute(
                """
                INSERT INTO achievement_definitions(
                    code, name, description, icon, category, threshold, repeatable, enabled
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    name = excluded.name,
                    description = excluded.description,
                    icon = excluded.icon,
                    category = excluded.category,
                    threshold = excluded.threshold,
                    repeatable = excluded.repeatable,
                    enabled = excluded.enabled
                """,
                (
                    definition.code,
                    definition.name[:40],
                    definition.description[:200],
                    definition.icon[:20],
                    definition.category[:40],
                    definition.threshold,
                    int(definition.repeatable),
                    int(definition.enabled),
                ),
            )

    async def list_achievement_definitions(self, *, enabled_only: bool = True) -> list[AchievementDefinition]:
        where = " WHERE enabled = 1" if enabled_only else ""
        rows = await db.fetch_all(
            "SELECT code, name, description, icon, category, threshold, repeatable, enabled "
            f"FROM achievement_definitions{where} ORDER BY category, code"
        )
        return [_definition_from_row(row) for row in rows]

    async def reserve_achievement_progress(
        self,
        group_id: int,
        user_id: int,
        local_date: str,
        *,
        amount: int,
        daily_cap: int,
        now: float | None = None,
    ) -> int:
        """Atomically reserve bounded daily progress and return the permitted amount."""
        if amount <= 0 or user_id <= 0 or daily_cap <= 0:
            return 0
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """SELECT progress_count FROM achievement_daily_progress
                   WHERE group_id = ? AND user_id = ? AND local_date = ?""",
                (group_id, user_id, local_date),
            )
            row = await cursor.fetchone()
            await cursor.close()
            used = int(row[0]) if row else 0
            applied = min(amount, max(0, daily_cap - used))
            if applied <= 0:
                return 0
            await connection.execute(
                """INSERT INTO achievement_daily_progress(
                       group_id, user_id, local_date, progress_count, updated_at
                   ) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(group_id, user_id, local_date) DO UPDATE SET
                       progress_count = achievement_daily_progress.progress_count
                           + excluded.progress_count,
                       updated_at = excluded.updated_at""",
                (group_id, user_id, local_date, applied, timestamp),
            )
            await connection.execute(
                "DELETE FROM achievement_daily_progress WHERE updated_at < ?",
                (timestamp - 370 * 86400,),
            )
            return applied

    async def add_achievement_progress(
        self,
        group_id: int,
        user_id: int,
        code: str,
        amount: int,
        *,
        source_event_id: str,
        season_id: int = 0,
        now: float | None = None,
    ) -> tuple[AchievementProgress, UserAchievement | None]:
        if amount <= 0:
            raise ValueError("achievement progress amount must be positive")
        timestamp = time() if now is None else now
        awarded: UserAchievement | None = None
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """SELECT code, name, description, icon, category, threshold, repeatable, enabled
                   FROM achievement_definitions WHERE code = ?""",
                (code,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None or not bool(row[7]):
                raise ValueError("achievement is unavailable")
            definition = _definition_from_row(row)
            cursor = await connection.execute(
                """
                INSERT INTO achievement_event_progress(
                    event_id, group_id, user_id, achievement_code, amount, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id, user_id, achievement_code) DO NOTHING
                """,
                (source_event_id[:160], group_id, user_id, code, amount, timestamp),
            )
            if cursor.rowcount != 1:
                cursor = await connection.execute(
                    """SELECT progress, updated_at FROM user_achievement_progress
                       WHERE group_id = ? AND user_id = ? AND achievement_code = ?""",
                    (group_id, user_id, code),
                )
                existing_progress = await cursor.fetchone()
                await cursor.close()
                progress_value = int(existing_progress[0]) if existing_progress else 0
                cursor = await connection.execute(
                    """SELECT group_id, user_id, achievement_code, season_id, awarded_at, source_event_id
                       FROM user_achievements
                       WHERE group_id = ? AND user_id = ? AND achievement_code = ? AND season_id = ?""",
                    (group_id, user_id, code, season_id),
                )
                existing_award = await cursor.fetchone()
                await cursor.close()
                return (
                    AchievementProgress(group_id, user_id, code, progress_value, timestamp),
                    _achievement_from_row(existing_award) if existing_award else None,
                )
            await connection.execute(
                """
                INSERT INTO user_achievement_progress(group_id, user_id, achievement_code, progress, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(group_id, user_id, achievement_code) DO UPDATE SET
                    progress = progress + excluded.progress,
                    updated_at = excluded.updated_at
                """,
                (group_id, user_id, code, amount, timestamp),
            )
            cursor = await connection.execute(
                """SELECT progress, updated_at FROM user_achievement_progress
                   WHERE group_id = ? AND user_id = ? AND achievement_code = ?""",
                (group_id, user_id, code),
            )
            progress_row = await cursor.fetchone()
            await cursor.close()
            progress_value = int(progress_row[0])
            if progress_value >= definition.threshold:
                cursor = await connection.execute(
                    """
                    INSERT INTO user_achievements(
                        group_id, user_id, achievement_code, season_id, awarded_at, source_event_id
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(group_id, user_id, achievement_code, season_id) DO NOTHING
                    """,
                    (group_id, user_id, code, season_id, timestamp, source_event_id[:160]),
                )
                if cursor.rowcount == 1:
                    awarded = UserAchievement(
                        group_id, user_id, code, season_id, timestamp, source_event_id[:160]
                    )
        progress = AchievementProgress(group_id, user_id, code, progress_value, timestamp)
        return progress, awarded

    async def list_user_achievements(self, group_id: int, user_id: int) -> list[UserAchievement]:
        rows = await db.fetch_all(
            """
            SELECT group_id, user_id, achievement_code, season_id, awarded_at, source_event_id
            FROM user_achievements WHERE group_id = ? AND user_id = ?
            ORDER BY awarded_at DESC
            """,
            (group_id, user_id),
        )
        return [_achievement_from_row(row) for row in rows]

    async def list_user_progress(self, group_id: int, user_id: int) -> list[AchievementProgress]:
        rows = await db.fetch_all(
            """
            SELECT group_id, user_id, achievement_code, progress, updated_at
            FROM user_achievement_progress WHERE group_id = ? AND user_id = ?
            ORDER BY achievement_code
            """,
            (group_id, user_id),
        )
        return [AchievementProgress(int(r[0]), int(r[1]), str(r[2]), int(r[3]), float(r[4])) for r in rows]

    async def equip_achievement(
        self, group_id: int, user_id: int, code: str, *, now: float | None = None
    ) -> str:
        timestamp = time() if now is None else now
        if code:
            row = await db.fetch_one(
                """SELECT 1 FROM user_achievements
                   WHERE group_id = ? AND user_id = ? AND achievement_code = ? LIMIT 1""",
                (group_id, user_id, code),
            )
            if row is None:
                raise ValueError("你还没有获得这个成就")
        async with db.transaction() as connection:
            await connection.execute(
                """
                INSERT INTO user_achievement_profiles(group_id, user_id, equipped_code, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(group_id, user_id) DO UPDATE SET
                    equipped_code = excluded.equipped_code,
                    updated_at = excluded.updated_at
                """,
                (group_id, user_id, code, timestamp),
            )
        return code

    async def get_equipped_achievement(self, group_id: int, user_id: int) -> str:
        row = await db.fetch_one(
            "SELECT equipped_code FROM user_achievement_profiles WHERE group_id = ? AND user_id = ?",
            (group_id, user_id),
        )
        return str(row[0]) if row else ""

    async def clear_user_achievements(self, group_id: int, user_id: int) -> None:
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                "DELETE FROM achievement_daily_progress WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            )
            await connection.execute(
                "DELETE FROM achievement_event_progress WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            )
            await connection.execute(
                "DELETE FROM user_achievement_progress WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            )
            await connection.execute(
                "DELETE FROM user_achievements WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            )
            await connection.execute(
                "DELETE FROM user_achievement_profiles WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            )

    # ---- Group pet and seasons --------------------------------------
    async def get_pet_state(
        self, group_id: int, *, create: bool = True, now: float | None = None
    ) -> GroupPetState:
        row = await db.fetch_one(
            """SELECT group_id, level, xp, mood, energy, intimacy, theme, unlocked_json, updated_at
               FROM group_pet_state WHERE group_id = ?""",
            (group_id,),
        )
        if row is None and create:
            timestamp = time() if now is None else now
            async with db.transaction() as connection:
                await connection.execute(
                    "INSERT OR IGNORE INTO group_pet_state(group_id, updated_at) VALUES (?, ?)",
                    (group_id, timestamp),
                )
            row = await db.fetch_one(
                """SELECT group_id, level, xp, mood, energy, intimacy, theme, unlocked_json, updated_at
                   FROM group_pet_state WHERE group_id = ?""",
                (group_id,),
            )
        return _pet_from_row(group_id, row)

    @staticmethod
    def level_for_xp(xp: int) -> int:
        return max(1, min(100, 1 + int(math.sqrt(max(0, xp) / 100))))

    @staticmethod
    def unlocks_for_level(level: int) -> tuple[str, ...]:
        thresholds = (
            (2, "report_skin_1"),
            (3, "reaction_pack_1"),
            (5, "mini_game_quote"),
            (8, "season_story"),
            (10, "voice_announcement"),
            (15, "avatar_frame_1"),
        )
        return tuple(code for threshold, code in thresholds if level >= threshold)

    async def award_pet_xp(
        self,
        group_id: int,
        user_id: int,
        *,
        source_type: str,
        source_id: str,
        amount: int,
        local_date: str,
        daily_cap: int,
        now: float | None = None,
    ) -> tuple[XpAward, GroupPetState]:
        if amount <= 0:
            raise ValueError("XP 必须为正数")
        timestamp = time() if now is None else now
        applied_amount = 0
        applied = False
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """SELECT COALESCE(SUM(amount), 0) FROM group_xp_ledger
                   WHERE group_id = ? AND user_id = ? AND local_date = ?""",
                (group_id, user_id, local_date),
            )
            used = int((await cursor.fetchone())[0])
            await cursor.close()
            allowed = max(0, daily_cap - used) if user_id else amount
            applied_amount = min(amount, allowed)
            if applied_amount > 0:
                cursor = await connection.execute(
                    """
                    INSERT INTO group_xp_ledger(
                        group_id, user_id, source_type, source_id, amount, local_date, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(group_id, source_type, source_id, user_id) DO NOTHING
                    """,
                    (
                        group_id,
                        user_id,
                        source_type[:60],
                        source_id[:160],
                        applied_amount,
                        local_date,
                        timestamp,
                    ),
                )
                applied = cursor.rowcount == 1
                if applied:
                    await connection.execute(
                        "INSERT OR IGNORE INTO group_pet_state(group_id, updated_at) VALUES (?, ?)",
                        (group_id, timestamp),
                    )
                    cursor = await connection.execute(
                        "SELECT xp, intimacy FROM group_pet_state WHERE group_id = ?",
                        (group_id,),
                    )
                    row = await cursor.fetchone()
                    await cursor.close()
                    new_xp = int(row[0]) + applied_amount
                    new_level = self.level_for_xp(new_xp)
                    unlocks = self.unlocks_for_level(new_level)
                    await connection.execute(
                        """UPDATE group_pet_state
                           SET xp = ?, level = ?, intimacy = ?, unlocked_json = ?, updated_at = ?
                           WHERE group_id = ?""",
                        (
                            new_xp,
                            new_level,
                            min(1000000, int(row[1]) + applied_amount),
                            json.dumps(unlocks, ensure_ascii=False),
                            timestamp,
                            group_id,
                        ),
                    )
        state = await self.get_pet_state(group_id, now=timestamp)
        return XpAward(
            group_id,
            user_id,
            source_type,
            source_id,
            applied_amount if applied else 0,
            local_date,
            timestamp,
            applied,
        ), state

    async def update_pet_state(
        self,
        group_id: int,
        *,
        mood: str | None = None,
        energy_delta: int = 0,
        intimacy_delta: int = 0,
        theme: str | None = None,
        now: float | None = None,
    ) -> GroupPetState:
        timestamp = time() if now is None else now
        current = await self.get_pet_state(group_id, now=timestamp)
        new_mood = (mood or current.mood)[:30]
        new_energy = max(0, min(100, current.energy + energy_delta))
        new_intimacy = max(0, min(1000000, current.intimacy + intimacy_delta))
        new_theme = current.theme if theme is None else theme[:80]
        async with db.transaction() as connection:
            await connection.execute(
                """UPDATE group_pet_state SET mood = ?, energy = ?, intimacy = ?, theme = ?, updated_at = ?
                   WHERE group_id = ?""",
                (new_mood, new_energy, new_intimacy, new_theme, timestamp, group_id),
            )
        return await self.get_pet_state(group_id)

    async def create_season(
        self, group_id: int, *, name: str, starts_at: float, ends_at: float, now: float | None = None
    ) -> GroupSeason:
        if ends_at <= starts_at:
            raise ValueError("赛季结束时间必须晚于开始时间")
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                "SELECT COALESCE(MAX(season_no), 0) + 1 FROM group_seasons WHERE group_id = ?",
                (group_id,),
            )
            season_no = int((await cursor.fetchone())[0])
            await cursor.close()
            cursor = await connection.execute(
                """INSERT INTO group_seasons(group_id, season_no, name, starts_at, ends_at, status, story_state_json)
                   VALUES (?, ?, ?, ?, ?, 'planned', '{}')""",
                (group_id, season_no, name[:80], starts_at, ends_at),
            )
            season_id = int(cursor.lastrowid or 0)
        season = await self.get_season(group_id, season_id)
        assert season is not None
        return season

    async def get_season(self, group_id: int, season_id: int) -> GroupSeason | None:
        row = await db.fetch_one(
            """SELECT id, group_id, season_no, name, starts_at, ends_at, status, story_state_json
               FROM group_seasons WHERE group_id = ? AND id = ?""",
            (group_id, season_id),
        )
        return _season_from_row(row) if row else None

    async def active_season(self, group_id: int, *, now: float | None = None) -> GroupSeason | None:
        timestamp = time() if now is None else now
        row = await db.fetch_one(
            """SELECT id, group_id, season_no, name, starts_at, ends_at, status, story_state_json
               FROM group_seasons
               WHERE group_id = ? AND status = 'active' AND starts_at <= ? AND ends_at > ?
               ORDER BY season_no DESC LIMIT 1""",
            (group_id, timestamp, timestamp),
        )
        return _season_from_row(row) if row else None

    async def set_season_status(self, group_id: int, season_id: int, status: str) -> bool:
        if status not in {"active", "completed", "cancelled"}:
            raise ValueError("invalid season status")
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                "SELECT status FROM group_seasons WHERE group_id = ? AND id = ?",
                (group_id, season_id),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return False
            current = str(row[0])
            allowed = {
                "planned": {"active", "cancelled"},
                "active": {"completed", "cancelled"},
                "completed": set(),
                "cancelled": set(),
            }
            if status not in allowed.get(current, set()):
                return False
            if status == "active":
                await connection.execute(
                    "UPDATE group_seasons SET status = 'completed' "
                    "WHERE group_id = ? AND status = 'active' AND id <> ?",
                    (group_id, season_id),
                )
            cursor = await connection.execute(
                "UPDATE group_seasons SET status = ? WHERE group_id = ? AND id = ? AND status = ?",
                (status, group_id, season_id, current),
            )
            return cursor.rowcount == 1

    async def update_season_story(
        self, group_id: int, season_id: int, story_state: dict[str, Any]
    ) -> GroupSeason:
        encoded = json.dumps(story_state, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > 32768:
            raise ValueError("story state is too large")
        async with db.transaction() as connection:
            cursor = await connection.execute(
                "UPDATE group_seasons SET story_state_json = ? WHERE group_id = ? AND id = ?",
                (encoded, group_id, season_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("赛季不存在")
        season = await self.get_season(group_id, season_id)
        assert season is not None
        return season

    async def list_seasons(self, group_id: int, *, limit: int = 20) -> list[GroupSeason]:
        rows = await db.fetch_all(
            """SELECT id, group_id, season_no, name, starts_at, ends_at, status, story_state_json
               FROM group_seasons WHERE group_id = ? ORDER BY season_no DESC LIMIT ?""",
            (group_id, max(1, min(limit, 100))),
        )
        return [_season_from_row(row) for row in rows]

    async def export_user_xp(self, group_id: int, user_id: int) -> list[dict[str, Any]]:
        rows = await db.fetch_all(
            """SELECT source_type, source_id, amount, local_date, created_at
               FROM group_xp_ledger WHERE group_id = ? AND user_id = ?
               ORDER BY created_at DESC LIMIT 1000""",
            (group_id, user_id),
        )
        return [
            {
                "source_type": str(r[0]),
                "source_id": str(r[1]),
                "amount": int(r[2]),
                "local_date": str(r[3]),
                "created_at": float(r[4]),
            }
            for r in rows
        ]

    async def clear_user_xp(self, group_id: int, user_id: int) -> None:
        """Remove personal contribution history without rewriting group pet totals."""
        async with db.transaction() as connection:
            await connection.execute(
                "DELETE FROM group_xp_ledger WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            )

    # ---- Knowledge ---------------------------------------------------
    async def ensure_knowledge_fts(self) -> bool:
        global _knowledge_fts_available
        try:
            async with db.transaction(immediate=True) as connection:
                # FTS external-content columns must match the source table. The
                # former ``tags`` column made rebuild fail against ``tags_json``;
                # this index is derived, so it can be replaced without losing items.
                cursor = await connection.execute("PRAGMA table_info(knowledge_items_fts)")
                columns = {row[1] for row in await cursor.fetchall()}
                await cursor.close()
                if columns and "tags_json" not in columns:
                    for trigger in ("knowledge_ai_fts", "knowledge_ad_fts", "knowledge_au_fts"):
                        await connection.execute(f"DROP TRIGGER IF EXISTS {trigger}")
                    await connection.execute("DROP TABLE knowledge_items_fts")
                await connection.execute(
                    """CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_items_fts USING fts5(
                           title, summary, content, tags_json,
                           content='knowledge_items', content_rowid='id', tokenize='trigram'
                       )"""
                )
                await connection.executescript(
                    """
                    CREATE TRIGGER IF NOT EXISTS knowledge_ai_fts AFTER INSERT ON knowledge_items BEGIN
                      INSERT INTO knowledge_items_fts(rowid, title, summary, content, tags_json)
                      VALUES (new.id, new.title, new.summary, new.content, new.tags_json);
                    END;
                    CREATE TRIGGER IF NOT EXISTS knowledge_ad_fts AFTER DELETE ON knowledge_items BEGIN
                      INSERT INTO knowledge_items_fts(knowledge_items_fts, rowid, title, summary, content, tags_json)
                      VALUES('delete', old.id, old.title, old.summary, old.content, old.tags_json);
                    END;
                    CREATE TRIGGER IF NOT EXISTS knowledge_au_fts AFTER UPDATE ON knowledge_items BEGIN
                      INSERT INTO knowledge_items_fts(knowledge_items_fts, rowid, title, summary, content, tags_json)
                      VALUES('delete', old.id, old.title, old.summary, old.content, old.tags_json);
                      INSERT INTO knowledge_items_fts(rowid, title, summary, content, tags_json)
                      VALUES (new.id, new.title, new.summary, new.content, new.tags_json);
                    END;
                    """
                )
                await connection.execute(
                    "INSERT INTO knowledge_items_fts(knowledge_items_fts) VALUES('rebuild')"
                )
            _knowledge_fts_available = True
        except Exception:
            _knowledge_fts_available = False
        return _knowledge_fts_available

    async def create_knowledge_item(
        self,
        group_id: int,
        creator_user_id: int,
        *,
        source_message_id: int,
        item_type: str,
        title: str,
        summary: str = "",
        content: str = "",
        source_url: str = "",
        file_ref: str = "",
        file_name: str = "",
        mime_type: str = "",
        file_size: int = 0,
        tags: Iterable[str] = (),
        max_items: int = 5000,
        max_content_chars: int = 20000,
        now: float | None = None,
    ) -> KnowledgeItem:
        timestamp = time() if now is None else now
        if item_type not in _KNOWLEDGE_TYPES:
            raise ValueError("不支持的资料类型")
        title = " ".join(title.split()).strip()
        if not title or len(title) > 160:
            raise ValueError("资料标题必须为 1～160 字")
        if len(content) > max_content_chars:
            raise ValueError(f"资料正文最多 {max_content_chars} 字")
        if file_size < 0:
            raise ValueError("文件大小非法")
        safe_tags: list[str] = []
        for tag in tags:
            value = " ".join(str(tag).split()).strip().lstrip("#")[:30]
            if value and value not in safe_tags:
                safe_tags.append(value)
            if len(safe_tags) == 12:
                break
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                "SELECT COUNT(*) FROM knowledge_items WHERE group_id = ? AND status = 'active'",
                (group_id,),
            )
            count = int((await cursor.fetchone())[0])
            await cursor.close()
            if count >= max_items:
                raise ValueError(f"本群资料库已达到 {max_items} 条上限")
            try:
                cursor = await connection.execute(
                    """
                    INSERT INTO knowledge_items(
                        group_id, creator_user_id, source_message_id, item_type, title,
                        summary, content, source_url, file_ref, file_name, mime_type,
                        file_size, tags_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        group_id,
                        creator_user_id,
                        source_message_id,
                        item_type,
                        title,
                        summary[:1000],
                        content,
                        source_url[:2000],
                        file_ref[:1000],
                        file_name[:255],
                        mime_type[:120],
                        file_size,
                        json.dumps(safe_tags, ensure_ascii=False),
                        timestamp,
                        timestamp,
                    ),
                )
            except Exception as exc:
                if source_message_id > 0 and "UNIQUE" in str(exc).upper():
                    existing = await self.get_knowledge_by_source(group_id, source_message_id)
                    if existing is not None:
                        return existing
                raise
            item_id = int(cursor.lastrowid or 0)
        item = await self.get_knowledge_item(group_id, item_id)
        assert item is not None
        return item

    async def get_knowledge_item(self, group_id: int, item_id: int) -> KnowledgeItem | None:
        row = await db.fetch_one(
            _KNOWLEDGE_SELECT + " WHERE group_id = ? AND id = ?",
            (group_id, item_id),
        )
        return _knowledge_from_row(row) if row else None

    async def get_knowledge_by_source(self, group_id: int, message_id: int) -> KnowledgeItem | None:
        row = await db.fetch_one(
            _KNOWLEDGE_SELECT + " WHERE group_id = ? AND source_message_id = ? AND status = 'active'",
            (group_id, message_id),
        )
        return _knowledge_from_row(row) if row else None

    async def list_knowledge(self, group_id: int, *, limit: int = 20) -> list[KnowledgeItem]:
        rows = await db.fetch_all(
            _KNOWLEDGE_SELECT + " WHERE group_id = ? AND status = 'active' ORDER BY id DESC LIMIT ?",
            (group_id, max(1, min(limit, 100))),
        )
        return [_knowledge_from_row(row) for row in rows]

    async def search_knowledge(self, group_id: int, query: str, *, limit: int = 10) -> list[KnowledgeItem]:
        value = " ".join(query.split()).strip()[:200]
        if len(value) < 2:
            return []
        if _knowledge_fts_available and len(value) >= 3:
            safe_phrase = '"' + value.replace('"', " ") + '"'
            try:
                rows = await db.fetch_all(
                    """SELECT k.id, k.group_id, k.creator_user_id, k.source_message_id,
                              k.item_type, k.title, k.summary, k.content, k.source_url,
                              k.file_ref, k.file_name, k.mime_type, k.file_size,
                              k.tags_json, k.status, k.created_at, k.updated_at
                       FROM knowledge_items k
                       JOIN knowledge_items_fts f ON f.rowid = k.id
                       WHERE k.group_id = ? AND k.status = 'active'
                         AND knowledge_items_fts MATCH ?
                       ORDER BY rank LIMIT ?""",
                    (group_id, safe_phrase, max(1, min(limit, 50))),
                )
                return [_knowledge_from_row(row) for row in rows]
            except Exception:
                pass
        escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        rows = await db.fetch_all(
            _KNOWLEDGE_SELECT
            + " WHERE group_id = ? AND status = 'active' AND "
            + "(title LIKE ? ESCAPE '\\' OR summary LIKE ? ESCAPE '\\' OR content LIKE ? ESCAPE '\\' "
            + "OR tags_json LIKE ? ESCAPE '\\') ORDER BY id DESC LIMIT ?",
            (group_id, pattern, pattern, pattern, pattern, max(1, min(limit, 50))),
        )
        return [_knowledge_from_row(row) for row in rows]

    async def update_knowledge_tags(
        self, group_id: int, item_id: int, tags: Iterable[str], *, now: float | None = None
    ) -> KnowledgeItem:
        safe: list[str] = []
        for tag in tags:
            value = " ".join(str(tag).split()).strip().lstrip("#")[:30]
            if value and value not in safe:
                safe.append(value)
            if len(safe) == 12:
                break
        async with db.transaction() as connection:
            cursor = await connection.execute(
                "UPDATE knowledge_items SET tags_json = ?, updated_at = ? WHERE group_id = ? AND id = ? AND status = 'active'",
                (json.dumps(safe, ensure_ascii=False), time() if now is None else now, group_id, item_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("资料不存在")
        item = await self.get_knowledge_item(group_id, item_id)
        assert item is not None
        return item

    async def remove_knowledge_item(self, group_id: int, item_id: int, *, now: float | None = None) -> bool:
        async with db.transaction() as connection:
            cursor = await connection.execute(
                "UPDATE knowledge_items SET status = 'removed', updated_at = ? WHERE group_id = ? AND id = ? AND status = 'active'",
                (time() if now is None else now, group_id, item_id),
            )
            return cursor.rowcount == 1

    async def export_user_knowledge(self, group_id: int, user_id: int) -> list[dict[str, Any]]:
        rows = await db.fetch_all(
            """SELECT id, item_type, title, summary, source_url, file_name, tags_json, status, created_at
               FROM knowledge_items WHERE group_id = ? AND creator_user_id = ? ORDER BY id""",
            (group_id, user_id),
        )
        return [
            {
                "id": int(r[0]),
                "item_type": str(r[1]),
                "title": str(r[2]),
                "summary": str(r[3]),
                "source_url": str(r[4]),
                "file_name": str(r[5]),
                "tags": _json_list(r[6]),
                "status": str(r[7]),
                "created_at": float(r[8]),
            }
            for r in rows
        ]

    async def clear_user_knowledge(self, group_id: int, user_id: int) -> None:
        async with db.transaction() as connection:
            await connection.execute(
                "UPDATE knowledge_items SET status = 'removed', content = '', summary = '', source_url = '', file_ref = '', updated_at = ? WHERE group_id = ? AND creator_user_id = ? AND status = 'active'",
                (time(), group_id, user_id),
            )

    # ---- Time capsules -----------------------------------------------
    async def create_capsule(
        self,
        group_id: int,
        creator_user_id: int,
        *,
        target_type: str,
        target_user_id: int,
        content_text: str,
        deliver_at: float,
        media_ref: str = "",
        max_per_user: int = 50,
        now: float | None = None,
    ) -> TimeCapsule:
        timestamp = time() if now is None else now
        if target_type not in {"user", "group"}:
            raise ValueError("提醒目标类型不正确")
        text = content_text.strip()
        if not text or len(text) > 1000:
            raise ValueError("提醒内容必须为 1～1000 字")
        if deliver_at <= timestamp:
            raise ValueError("提醒时间必须晚于当前时间")
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """SELECT COUNT(*) FROM time_capsules
                   WHERE group_id = ? AND creator_user_id = ? AND status = 'scheduled'""",
                (group_id, creator_user_id),
            )
            count = int((await cursor.fetchone())[0])
            await cursor.close()
            if count >= max_per_user:
                raise ValueError(f"每人最多保留 {max_per_user} 个未到期提醒")
            cursor = await connection.execute(
                """INSERT INTO time_capsules(
                       group_id, creator_user_id, target_type, target_user_id,
                       content_text, media_ref, deliver_at, created_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    group_id,
                    creator_user_id,
                    target_type,
                    target_user_id,
                    text,
                    media_ref[:1000],
                    deliver_at,
                    timestamp,
                ),
            )
            capsule_id = int(cursor.lastrowid or 0)
        capsule = await self.get_capsule(group_id, capsule_id)
        assert capsule is not None
        return capsule

    async def set_capsule_job(self, group_id: int, capsule_id: int, job_id: int) -> bool:
        async with db.transaction() as connection:
            cursor = await connection.execute(
                "UPDATE time_capsules SET job_id = ? WHERE group_id = ? AND id = ? AND status = 'scheduled'",
                (job_id, group_id, capsule_id),
            )
            return cursor.rowcount == 1

    async def get_capsule(self, group_id: int, capsule_id: int) -> TimeCapsule | None:
        row = await db.fetch_one(_CAPSULE_SELECT + " WHERE group_id = ? AND id = ?", (group_id, capsule_id))
        return _capsule_from_row(row) if row else None

    async def list_capsules(
        self,
        group_id: int,
        creator_user_id: int,
        *,
        statuses: tuple[str, ...] = ("scheduled",),
        limit: int = 50,
    ) -> list[TimeCapsule]:
        allowed = tuple(
            item for item in statuses if item in {"scheduled", "delivered", "cancelled", "failed"}
        )
        if not allowed:
            return []
        marks = ",".join("?" for _ in allowed)
        rows = await db.fetch_all(
            _CAPSULE_SELECT
            + f" WHERE group_id = ? AND creator_user_id = ? AND status IN ({marks}) ORDER BY deliver_at LIMIT ?",
            (group_id, creator_user_id, *allowed, max(1, min(limit, 200))),
        )
        return [_capsule_from_row(row) for row in rows]

    async def cancel_capsule(
        self,
        group_id: int,
        capsule_id: int,
        requester_user_id: int,
        *,
        admin: bool = False,
        now: float | None = None,
    ) -> TimeCapsule:
        capsule = await self.get_capsule(group_id, capsule_id)
        if capsule is None or capsule.status != "scheduled":
            raise ValueError("提醒不存在或已经执行")
        if not admin and capsule.creator_user_id != requester_user_id:
            raise PermissionError("只能取消自己创建的提醒")
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                "UPDATE time_capsules SET status = 'cancelled', cancelled_at = ? WHERE group_id = ? AND id = ? AND status = 'scheduled'",
                (timestamp, group_id, capsule_id),
            )
            if capsule.job_id:
                await connection.execute(
                    "UPDATE community_jobs SET status = 'cancelled', updated_at = ? WHERE id = ? AND status IN ('pending', 'failed')",
                    (timestamp, capsule.job_id),
                )
        updated = await self.get_capsule(group_id, capsule_id)
        assert updated is not None
        return updated

    async def mark_capsule_delivered(
        self, group_id: int, capsule_id: int, *, now: float | None = None
    ) -> bool:
        timestamp = time() if now is None else now
        async with db.transaction() as connection:
            cursor = await connection.execute(
                "UPDATE time_capsules SET status = 'delivered', delivered_at = ? WHERE group_id = ? AND id = ? AND status = 'scheduled'",
                (timestamp, group_id, capsule_id),
            )
            return cursor.rowcount == 1

    async def clear_capsule_media_ref(self, group_id: int, capsule_id: int) -> bool:
        async with db.transaction() as connection:
            cursor = await connection.execute(
                "UPDATE time_capsules SET media_ref = '' WHERE group_id = ? AND id = ?",
                (group_id, capsule_id),
            )
            return cursor.rowcount == 1

    async def mark_capsule_failed(self, group_id: int, capsule_id: int) -> bool:
        async with db.transaction() as connection:
            cursor = await connection.execute(
                "UPDATE time_capsules SET status = 'failed' WHERE group_id = ? AND id = ? AND status = 'scheduled'",
                (group_id, capsule_id),
            )
            return cursor.rowcount == 1

    async def export_user_capsules(self, group_id: int, user_id: int) -> list[dict[str, Any]]:
        rows = await self.list_capsules(
            group_id, user_id, statuses=("scheduled", "delivered", "cancelled", "failed"), limit=500
        )
        return [
            {
                "id": item.id,
                "target_type": item.target_type,
                "target_user_id": item.target_user_id,
                "content_text": item.content_text,
                "deliver_at": item.deliver_at,
                "status": item.status,
                "created_at": item.created_at,
                "delivered_at": item.delivered_at,
            }
            for item in rows
        ]

    async def clear_user_capsules(self, group_id: int, user_id: int) -> None:
        capsules = await self.list_capsules(group_id, user_id, statuses=("scheduled",), limit=1000)
        for capsule in capsules:
            await self.cancel_capsule(group_id, capsule.id, user_id)

    # ---- Games -------------------------------------------------------
    async def create_game_session(
        self,
        group_id: int,
        host_user_id: int,
        *,
        game_type: str,
        state: dict[str, Any] | None = None,
        deadline: float | None = None,
        max_active: int = 3,
        now: float | None = None,
    ) -> GameSession:
        if game_type not in {"quote_quiz", "story_chain"}:
            raise ValueError("不支持的小游戏")
        timestamp = time() if now is None else now
        encoded = json.dumps(state or {}, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > 65536:
            raise ValueError("游戏状态过大")
        session_id = uuid.uuid4().hex[:16]
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                "SELECT COUNT(*) FROM game_sessions WHERE group_id = ? AND status IN ('lobby', 'running')",
                (group_id,),
            )
            active = int((await cursor.fetchone())[0])
            await cursor.close()
            if active >= max_active:
                raise ValueError(f"本群同时最多进行 {max_active} 局小游戏")
            await connection.execute(
                """INSERT INTO game_sessions(
                       id, group_id, game_type, status, host_user_id, state_json,
                       round_no, deadline, created_at, updated_at
                   ) VALUES (?, ?, ?, 'lobby', ?, ?, 0, ?, ?, ?)""",
                (session_id, group_id, game_type, host_user_id, encoded, deadline, timestamp, timestamp),
            )
        session = await self.get_game_session(group_id, session_id)
        assert session is not None
        return session

    async def get_game_session(self, group_id: int, session_id: str) -> GameSession | None:
        row = await db.fetch_one(_GAME_SELECT + " WHERE group_id = ? AND id = ?", (group_id, session_id))
        return _game_from_row(row) if row else None

    async def current_game(self, group_id: int, *, game_type: str = "") -> GameSession | None:
        params: list[Any] = [group_id]
        where = "group_id = ? AND status IN ('lobby', 'running')"
        if game_type:
            where += " AND game_type = ?"
            params.append(game_type)
        row = await db.fetch_one(
            _GAME_SELECT + f" WHERE {where} ORDER BY updated_at DESC LIMIT 1",
            tuple(params),
        )
        return _game_from_row(row) if row else None

    async def latest_game(
        self,
        group_id: int,
        *,
        game_type: str = "",
        statuses: tuple[str, ...] = ("completed", "cancelled", "running", "lobby"),
    ) -> GameSession | None:
        allowed = tuple(
            status for status in statuses if status in {"lobby", "running", "completed", "cancelled"}
        )
        if not allowed:
            return None
        marks = ",".join("?" for _ in allowed)
        params: list[Any] = [group_id, *allowed]
        where = f"group_id = ? AND status IN ({marks})"
        if game_type:
            where += " AND game_type = ?"
            params.append(game_type)
        row = await db.fetch_one(
            _GAME_SELECT + f" WHERE {where} ORDER BY updated_at DESC LIMIT 1",
            tuple(params),
        )
        return _game_from_row(row) if row else None

    async def list_game_players(self, group_id: int, session_id: str) -> list[GamePlayer]:
        rows = await db.fetch_all(
            """
            SELECT gp.session_id, gp.user_id, gp.nick_snapshot, gp.score,
                   gp.state_json, gp.joined_at, gp.updated_at
            FROM game_players gp JOIN game_sessions gs ON gs.id = gp.session_id
            WHERE gs.group_id = ? AND gs.id = ? ORDER BY gp.score DESC, gp.joined_at
            """,
            (group_id, session_id),
        )
        return [_player_from_row(row) for row in rows]

    async def add_game_player(
        self, group_id: int, session_id: str, user_id: int, nick: str, *, now: float | None = None
    ) -> GamePlayer:
        timestamp = time() if now is None else now
        session = await self.get_game_session(group_id, session_id)
        if session is None or session.status not in {"lobby", "running"}:
            raise ValueError("游戏不存在或已经结束")
        async with db.transaction() as connection:
            await connection.execute(
                """INSERT INTO game_players(session_id, user_id, nick_snapshot, joined_at, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(session_id, user_id) DO UPDATE SET
                       nick_snapshot = excluded.nick_snapshot,
                       updated_at = excluded.updated_at""",
                (session_id, user_id, nick[:40], timestamp, timestamp),
            )
        row = await db.fetch_one(
            """SELECT session_id, user_id, nick_snapshot, score, state_json, joined_at, updated_at
               FROM game_players WHERE session_id = ? AND user_id = ?""",
            (session_id, user_id),
        )
        assert row is not None
        return _player_from_row(row)

    async def update_game_session(
        self,
        group_id: int,
        session_id: str,
        *,
        status: str | None = None,
        state: dict[str, Any] | None = None,
        round_no: int | None = None,
        deadline: float | None | object = ...,  # Ellipsis means leave unchanged.
        now: float | None = None,
    ) -> GameSession:
        timestamp = time() if now is None else now
        session = await self.get_game_session(group_id, session_id)
        if session is None:
            raise ValueError("游戏不存在")
        new_status = status or session.status
        if new_status not in {"lobby", "running", "completed", "cancelled"}:
            raise ValueError("invalid game status")
        new_state = session.state if state is None else state
        encoded = json.dumps(new_state, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > 65536:
            raise ValueError("游戏状态过大")
        new_deadline = session.deadline if deadline is ... else deadline
        completed_at = timestamp if new_status in {"completed", "cancelled"} else session.completed_at
        async with db.transaction() as connection:
            await connection.execute(
                """UPDATE game_sessions SET status = ?, state_json = ?, round_no = ?, deadline = ?,
                          updated_at = ?, completed_at = ?
                   WHERE group_id = ? AND id = ?""",
                (
                    new_status,
                    encoded,
                    session.round_no if round_no is None else round_no,
                    new_deadline,
                    timestamp,
                    completed_at,
                    group_id,
                    session_id,
                ),
            )
        updated = await self.get_game_session(group_id, session_id)
        assert updated is not None
        return updated

    async def record_game_move(
        self,
        group_id: int,
        session_id: str,
        round_no: int,
        user_id: int,
        *,
        move_type: str,
        move_text: str = "",
        move: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> bool:
        session = await self.get_game_session(group_id, session_id)
        if session is None or session.status != "running":
            raise ValueError("游戏未在进行中")
        encoded = json.dumps(move or {}, ensure_ascii=False, separators=(",", ":"))
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """INSERT INTO game_moves(
                       session_id, round_no, user_id, move_type, move_text, move_json, created_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(session_id, round_no, user_id, move_type) DO NOTHING""",
                (
                    session_id,
                    round_no,
                    user_id,
                    move_type[:30],
                    move_text[:1000],
                    encoded[:4000],
                    time() if now is None else now,
                ),
            )
            return cursor.rowcount == 1

    async def list_game_moves(
        self, group_id: int, session_id: str, *, round_no: int | None = None, move_type: str = ""
    ) -> list[dict[str, Any]]:
        params: list[Any] = [group_id, session_id]
        where = "gs.group_id = ? AND gm.session_id = ?"
        if round_no is not None:
            where += " AND gm.round_no = ?"
            params.append(round_no)
        if move_type:
            where += " AND gm.move_type = ?"
            params.append(move_type)
        rows = await db.fetch_all(
            f"""SELECT gm.round_no, gm.user_id, gm.move_type, gm.move_text, gm.move_json, gm.created_at
                FROM game_moves gm JOIN game_sessions gs ON gs.id = gm.session_id
                WHERE {where} ORDER BY gm.created_at""",
            tuple(params),
        )
        return [
            {
                "round_no": int(r[0]),
                "user_id": int(r[1]),
                "move_type": str(r[2]),
                "move_text": str(r[3]),
                "move": _json_dict(r[4]),
                "created_at": float(r[5]),
            }
            for r in rows
        ]

    async def add_game_score(
        self, group_id: int, session_id: str, user_id: int, amount: int, *, now: float | None = None
    ) -> GamePlayer:
        session = await self.get_game_session(group_id, session_id)
        if session is None:
            raise ValueError("游戏不存在")
        async with db.transaction() as connection:
            cursor = await connection.execute(
                "UPDATE game_players SET score = score + ?, updated_at = ? WHERE session_id = ? AND user_id = ?",
                (amount, time() if now is None else now, session_id, user_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("玩家未加入游戏")
        row = await db.fetch_one(
            """SELECT session_id, user_id, nick_snapshot, score, state_json, joined_at, updated_at
               FROM game_players WHERE session_id = ? AND user_id = ?""",
            (session_id, user_id),
        )
        assert row is not None
        return _player_from_row(row)

    async def export_user_games(self, group_id: int, user_id: int) -> list[dict[str, Any]]:
        rows = await db.fetch_all(
            """SELECT gs.id, gs.game_type, gs.status, gp.score, gp.joined_at,
                      gp.updated_at
               FROM game_players gp
               JOIN game_sessions gs ON gs.id = gp.session_id
               WHERE gs.group_id = ? AND gp.user_id = ?
               ORDER BY gp.updated_at DESC LIMIT 500""",
            (group_id, user_id),
        )
        return [
            {
                "session_id": str(row[0]),
                "game_type": str(row[1]),
                "status": str(row[2]),
                "score": int(row[3]),
                "joined_at": float(row[4]),
                "updated_at": float(row[5]),
            }
            for row in rows
        ]

    async def clear_user_games(self, group_id: int, user_id: int) -> None:
        """Remove player/move rows and redact IDs embedded in persisted game state."""
        sessions = await db.fetch_all(
            """SELECT DISTINCT gs.id, gs.state_json
               FROM game_sessions gs
               LEFT JOIN game_players gp ON gp.session_id = gs.id
               LEFT JOIN game_moves gm ON gm.session_id = gs.id
               WHERE gs.group_id = ? AND (gp.user_id = ? OR gm.user_id = ?)""",
            (group_id, user_id, user_id),
        )
        async with db.transaction(immediate=True) as connection:
            for row in sessions:
                session_id = str(row[0])
                state = _json_dict(row[1])
                if isinstance(state.get("correct_users"), list):
                    state["correct_users"] = [
                        item for item in state["correct_users"] if int(item or 0) != user_id
                    ]
                lines = state.get("lines")
                if isinstance(lines, list):
                    redacted: list[Any] = []
                    for item in lines:
                        if isinstance(item, dict) and int(item.get("user_id", 0) or 0) == user_id:
                            copy = dict(item)
                            copy["user_id"] = 0
                            copy["nick"] = "已退出用户"
                            redacted.append(copy)
                        else:
                            redacted.append(item)
                    state["lines"] = redacted
                await connection.execute(
                    "UPDATE game_sessions SET state_json = ? WHERE group_id = ? AND id = ?",
                    (json.dumps(state, ensure_ascii=False, separators=(",", ":")), group_id, session_id),
                )
                await connection.execute(
                    "DELETE FROM game_moves WHERE session_id = ? AND user_id = ?",
                    (session_id, user_id),
                )
                await connection.execute(
                    "DELETE FROM game_players WHERE session_id = ? AND user_id = ?",
                    (session_id, user_id),
                )

    # ---- Daily waifu results ----------------------------------------
    async def get_daily_waifu(
        self, group_id: int, user_id: int, local_date: str
    ) -> DailyWaifuResult | None:
        row = await db.fetch_one(
            """SELECT group_id, user_id, local_date, character_id, roster_version,
                      query_count, created_at, updated_at
               FROM waifu_daily_results WHERE group_id = ? AND user_id = ? AND local_date = ?""",
            (group_id, user_id, local_date),
        )
        return _waifu_from_row(row) if row else None

    async def record_daily_waifu(
        self,
        group_id: int,
        user_id: int,
        local_date: str,
        character_id: int,
        roster_version: str,
        *,
        now: float | None = None,
    ) -> tuple[DailyWaifuResult, bool]:
        """Insert today's result once; later queries only bump the repeat counter."""
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """INSERT INTO waifu_daily_results(
                       group_id, user_id, local_date, character_id, roster_version,
                       query_count, created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                   ON CONFLICT(group_id, user_id, local_date) DO NOTHING""",
                (group_id, user_id, local_date, character_id, roster_version[:40], timestamp, timestamp),
            )
            inserted = cursor.rowcount == 1
            await cursor.close()
            if not inserted:
                cursor = await connection.execute(
                    """UPDATE waifu_daily_results
                       SET query_count = query_count + 1, updated_at = ?
                       WHERE group_id = ? AND user_id = ? AND local_date = ?""",
                    (timestamp, group_id, user_id, local_date),
                )
                await cursor.close()
        row = await db.fetch_one(
            """SELECT group_id, user_id, local_date, character_id, roster_version,
                      query_count, created_at, updated_at
               FROM waifu_daily_results WHERE group_id = ? AND user_id = ? AND local_date = ?""",
            (group_id, user_id, local_date),
        )
        assert row is not None
        return _waifu_from_row(row), inserted

    async def bump_daily_waifu_query(
        self, group_id: int, user_id: int, local_date: str, *, now: float | None = None
    ) -> DailyWaifuResult:
        """Count one repeat query against today's stored result."""
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                """UPDATE waifu_daily_results
                   SET query_count = query_count + 1, updated_at = ?
                   WHERE group_id = ? AND user_id = ? AND local_date = ?""",
                (timestamp, group_id, user_id, local_date),
            )
        row = await db.fetch_one(
            """SELECT group_id, user_id, local_date, character_id, roster_version,
                      query_count, created_at, updated_at
               FROM waifu_daily_results WHERE group_id = ? AND user_id = ? AND local_date = ?""",
            (group_id, user_id, local_date),
        )
        assert row is not None
        return _waifu_from_row(row)

    async def export_user_waifu(self, group_id: int, user_id: int) -> list[dict[str, Any]]:
        rows = await db.fetch_all(
            """SELECT local_date, character_id, roster_version, query_count, created_at
               FROM waifu_daily_results WHERE group_id = ? AND user_id = ?
               ORDER BY local_date DESC LIMIT 400""",
            (group_id, user_id),
        )
        return [
            {
                "local_date": str(row[0]),
                "character_id": int(row[1]),
                "roster_version": str(row[2]),
                "query_count": int(row[3]),
                "created_at": float(row[4]),
            }
            for row in rows
        ]

    async def clear_user_waifu(self, group_id: int, user_id: int) -> None:
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                "DELETE FROM waifu_daily_results WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            )

    async def prune_waifu_history(self, cutoff: float) -> int:
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                "DELETE FROM waifu_daily_results WHERE updated_at < ?", (cutoff,)
            )
            deleted = max(0, int(cursor.rowcount))
            await cursor.close()
        return deleted

    # ---- Daily husbando results --------------------------------------
    async def get_daily_husbando(
        self, group_id: int, user_id: int, local_date: str
    ) -> DailyHusbandoResult | None:
        row = await db.fetch_one(
            """SELECT group_id, user_id, local_date, character_id, roster_version,
                      query_count, created_at, updated_at
               FROM husbando_daily_results WHERE group_id = ? AND user_id = ? AND local_date = ?""",
            (group_id, user_id, local_date),
        )
        return _husbando_from_row(row) if row else None

    async def record_daily_husbando(
        self,
        group_id: int,
        user_id: int,
        local_date: str,
        character_id: int,
        roster_version: str,
        *,
        now: float | None = None,
    ) -> tuple[DailyHusbandoResult, bool]:
        """Insert today's result once; later queries only bump the repeat counter."""
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """INSERT INTO husbando_daily_results(
                       group_id, user_id, local_date, character_id, roster_version,
                       query_count, created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                   ON CONFLICT(group_id, user_id, local_date) DO NOTHING""",
                (group_id, user_id, local_date, character_id, roster_version[:40], timestamp, timestamp),
            )
            inserted = cursor.rowcount == 1
            await cursor.close()
            if not inserted:
                cursor = await connection.execute(
                    """UPDATE husbando_daily_results
                       SET query_count = query_count + 1, updated_at = ?
                       WHERE group_id = ? AND user_id = ? AND local_date = ?""",
                    (timestamp, group_id, user_id, local_date),
                )
                await cursor.close()
        row = await db.fetch_one(
            """SELECT group_id, user_id, local_date, character_id, roster_version,
                      query_count, created_at, updated_at
               FROM husbando_daily_results WHERE group_id = ? AND user_id = ? AND local_date = ?""",
            (group_id, user_id, local_date),
        )
        assert row is not None
        return _husbando_from_row(row), inserted

    async def bump_daily_husbando_query(
        self, group_id: int, user_id: int, local_date: str, *, now: float | None = None
    ) -> DailyHusbandoResult:
        """Count one repeat husbando query against today's stored result."""
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                """UPDATE husbando_daily_results
                   SET query_count = query_count + 1, updated_at = ?
                   WHERE group_id = ? AND user_id = ? AND local_date = ?""",
                (timestamp, group_id, user_id, local_date),
            )
        row = await db.fetch_one(
            """SELECT group_id, user_id, local_date, character_id, roster_version,
                      query_count, created_at, updated_at
               FROM husbando_daily_results WHERE group_id = ? AND user_id = ? AND local_date = ?""",
            (group_id, user_id, local_date),
        )
        assert row is not None
        return _husbando_from_row(row)

    async def export_user_husbando(self, group_id: int, user_id: int) -> list[dict[str, Any]]:
        rows = await db.fetch_all(
            """SELECT local_date, character_id, roster_version, query_count, created_at
               FROM husbando_daily_results WHERE group_id = ? AND user_id = ?
               ORDER BY local_date DESC LIMIT 400""",
            (group_id, user_id),
        )
        return [
            {
                "local_date": str(row[0]),
                "character_id": int(row[1]),
                "roster_version": str(row[2]),
                "query_count": int(row[3]),
                "created_at": float(row[4]),
            }
            for row in rows
        ]

    async def clear_user_husbando(self, group_id: int, user_id: int) -> None:
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                "DELETE FROM husbando_daily_results WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            )

    async def prune_husbando_history(self, cutoff: float) -> int:
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                "DELETE FROM husbando_daily_results WHERE updated_at < ?", (cutoff,)
            )
            deleted = max(0, int(cursor.rowcount))
            await cursor.close()
        return deleted

    # ---- Genshin quiz sessions, answers and scores -------------------
    async def get_quiz_session(self, group_id: int) -> GenshinQuizSession | None:
        row = await db.fetch_one(
            """SELECT group_id, host_user_id, status, include_spoiler, total_questions,
                      round_no, next_action, next_action_at, state_json, created_at,
                      updated_at, completed_at
               FROM genshin_quiz_sessions WHERE group_id = ?""",
            (group_id,),
        )
        return _quiz_session_from_row(row) if row else None

    async def write_quiz_session(
        self,
        group_id: int,
        *,
        host_user_id: int,
        status: str,
        include_spoiler: bool,
        total_questions: int,
        round_no: int,
        next_action: str,
        next_action_at: float,
        state: dict[str, Any],
        now: float,
        completed_at: float | None = None,
        cooldown_seconds: int = 0,
    ) -> GenshinQuizSession:
        encoded = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > 65536:
            raise ValueError("原神问答会话状态过大")
        async with db.transaction(immediate=True) as connection:
            # Check and replace under the same lock: concurrent starters cannot reset a game.
            cursor = await connection.execute(
                "SELECT status, completed_at FROM genshin_quiz_sessions WHERE group_id = ?",
                (group_id,),
            )
            previous = await cursor.fetchone()
            await cursor.close()
            if previous is not None and str(previous[0]) == "running":
                raise ValueError("本群已经有进行中的原神问答，等它结算吧。")
            if previous is not None and previous[1] is not None:
                remaining = cooldown_seconds - (now - float(previous[1]))
                if remaining > 0:
                    minutes = max(1, (int(remaining) + 59) // 60)
                    raise ValueError(f"原神问答冷却中，约 {minutes} 分钟后再来。")
            # Attempts belong to the replaceable current game; cumulative scores stay intact.
            await connection.execute("DELETE FROM genshin_quiz_answers WHERE group_id = ?", (group_id,))
            await connection.execute(
                """INSERT INTO genshin_quiz_sessions(
                       group_id, host_user_id, status, include_spoiler, total_questions,
                       round_no, next_action, next_action_at, state_json,
                       created_at, updated_at, completed_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(group_id) DO UPDATE SET
                       host_user_id = excluded.host_user_id,
                       status = excluded.status,
                       include_spoiler = excluded.include_spoiler,
                       total_questions = excluded.total_questions,
                       round_no = excluded.round_no,
                       next_action = excluded.next_action,
                       next_action_at = excluded.next_action_at,
                       state_json = excluded.state_json,
                       created_at = excluded.created_at,
                       updated_at = excluded.updated_at,
                       completed_at = excluded.completed_at""",
                (
                    group_id, host_user_id, status, int(include_spoiler), total_questions,
                    round_no, next_action, next_action_at, encoded,
                    now, now, completed_at,
                ),
            )
        session = await self.get_quiz_session(group_id)
        assert session is not None
        return session

    async def due_quiz_sessions(self, now: float, *, limit: int = 20) -> list[GenshinQuizSession]:
        rows = await db.fetch_all(
            """SELECT group_id, host_user_id, status, include_spoiler, total_questions,
                      round_no, next_action, next_action_at, state_json, created_at,
                      updated_at, completed_at
               FROM genshin_quiz_sessions
               WHERE status = 'running' AND next_action != '' AND next_action_at <= ?
               ORDER BY next_action_at LIMIT ?""",
            (now, limit),
        )
        return [_quiz_session_from_row(row) for row in rows]

    async def record_quiz_answer(
        self,
        group_id: int,
        round_no: int,
        user_id: int,
        picked: str,
        correct: bool,
        nick: str,
        *,
        now: float,
    ) -> bool:
        """Insert one answer attempt; false means the member already answered."""
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """INSERT INTO genshin_quiz_answers(
                       group_id, round_no, user_id, picked, correct, nick_snapshot, created_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(group_id, round_no, user_id) DO NOTHING""",
                (group_id, round_no, user_id, picked, int(correct), nick[:40], now),
            )
            inserted = cursor.rowcount == 1
            await cursor.close()
        return inserted

    async def list_quiz_answers(
        self, group_id: int, round_no: int, *, limit: int = 200
    ) -> list[GenshinQuizAnswer]:
        rows = await db.fetch_all(
            """SELECT group_id, round_no, user_id, picked, correct, nick_snapshot, created_at
               FROM genshin_quiz_answers WHERE group_id = ? AND round_no = ?
               ORDER BY created_at, user_id LIMIT ?""",
            (group_id, round_no, limit),
        )
        return [_quiz_answer_from_row(row) for row in rows]

    async def adjust_quiz_scores(
        self,
        group_id: int,
        *,
        score_deltas: dict[int, int],
        correct_deltas: dict[int, int],
        games_deltas: dict[int, int],
        last_correct: dict[int, float],
        now: float,
    ) -> None:
        async with db.transaction(immediate=True) as connection:
            for user_id, delta in score_deltas.items():
                await connection.execute(
                    """INSERT INTO genshin_quiz_scores(
                           group_id, user_id, score, correct_count, games_played,
                           last_correct_at, updated_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(group_id, user_id) DO UPDATE SET
                           score = score + excluded.score,
                           correct_count = correct_count + excluded.correct_count,
                           games_played = games_played + excluded.games_played,
                           last_correct_at = MAX(last_correct_at, excluded.last_correct_at),
                           updated_at = excluded.updated_at""",
                    (
                        group_id,
                        user_id,
                        int(delta),
                        int(correct_deltas.get(user_id, 0)),
                        int(games_deltas.get(user_id, 0)),
                        float(last_correct.get(user_id, 0.0)),
                        now,
                    ),
                )

    async def list_quiz_ranking(
        self, group_id: int, *, limit: int = 10
    ) -> list[GenshinQuizScore]:
        rows = await db.fetch_all(
            """SELECT group_id, user_id, score, correct_count, games_played,
                      last_correct_at, updated_at
               FROM genshin_quiz_scores WHERE group_id = ?
               ORDER BY score DESC, last_correct_at ASC, user_id ASC LIMIT ?""",
            (group_id, limit),
        )
        return [_quiz_score_from_row(row) for row in rows]

    async def get_quiz_score(self, group_id: int, user_id: int) -> GenshinQuizScore | None:
        row = await db.fetch_one(
            """SELECT group_id, user_id, score, correct_count, games_played,
                      last_correct_at, updated_at
               FROM genshin_quiz_scores WHERE group_id = ? AND user_id = ?""",
            (group_id, user_id),
        )
        return _quiz_score_from_row(row) if row else None

    async def quiz_rank_position(self, group_id: int, user_id: int) -> int:
        """1-based rank matching list_quiz_ranking ordering; 0 when unranked."""
        row = await db.fetch_one(
            """SELECT
                   (SELECT COUNT(*) FROM genshin_quiz_scores
                    WHERE group_id = ? AND user_id = ?) AS present,
                   (SELECT COUNT(*) + 1 FROM genshin_quiz_scores AS me
                    JOIN genshin_quiz_scores AS other ON other.group_id = me.group_id
                    WHERE me.group_id = ? AND me.user_id = ?
                      AND (other.score > me.score
                           OR (other.score = me.score
                               AND (other.last_correct_at < me.last_correct_at
                                    OR (other.last_correct_at = me.last_correct_at
                                        AND other.user_id < me.user_id))))) AS rank""",
            (group_id, user_id, group_id, user_id),
        )
        if row is None or int(row[0]) == 0:
            return 0
        return int(row[1])

    async def export_user_quiz(self, group_id: int, user_id: int) -> dict[str, Any]:
        answers = await db.fetch_all(
            """SELECT round_no, picked, correct, created_at, nick_snapshot
               FROM genshin_quiz_answers WHERE group_id = ? AND user_id = ?
               ORDER BY created_at DESC LIMIT 400""",
            (group_id, user_id),
        )
        scores = await db.fetch_one(
            """SELECT score, correct_count, games_played, last_correct_at
               FROM genshin_quiz_scores WHERE group_id = ? AND user_id = ?""",
            (group_id, user_id),
        )
        session = await self.get_quiz_session(group_id)
        session_data = None
        if session is not None:
            state = session.state
            uid = str(user_id)
            if session.host_user_id == user_id or uid in (state.get("participants") or {}):
                # Export only this member's snapshot, never other players' data or answers.
                session_data = {
                    "game_id": state.get("game_id"), "status": session.status,
                    "round_no": session.round_no, "is_host": session.host_user_id == user_id,
                    "nick": (state.get("participants") or {}).get(uid),
                    "score": int((state.get("scores") or {}).get(uid, 0)),
                    "correct": int((state.get("correct") or {}).get(uid, 0)),
                    "last_correct_at": float((state.get("last_correct") or {}).get(uid, 0)),
                }
        return {
            "session": session_data,
            "answers": [
                {
                    "round_no": int(row[0]),
                    "picked": str(row[1]),
                    "correct": bool(row[2]),
                    "created_at": float(row[3]),
                    "nick_snapshot": str(row[4]),
                }
                for row in answers
            ],
            "score": None
            if scores is None
            else {
                "score": int(scores[0]),
                "correct_count": int(scores[1]),
                "games_played": int(scores[2]),
                "last_correct_at": float(scores[3]),
            },
        }

    async def clear_user_quiz(self, group_id: int, user_id: int) -> None:
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                "SELECT host_user_id, state_json FROM genshin_quiz_sessions WHERE group_id = ?",
                (group_id,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is not None:
                # Pending tallies must be removed too, or settlement recreates erased scores.
                state = _json_dict(row[1])
                for field in ("scores", "correct", "participants", "last_correct"):
                    tally = dict(state.get(field) or {})
                    tally.pop(str(user_id), None)
                    state[field] = tally
                current = state.get("current")
                if isinstance(current, dict) and current.get("winner") == user_id:
                    current["winner"] = 0
                if "settlement" in state:
                    state["settlement"] = [
                        item for item in state["settlement"] if item.get("user_id") != user_id
                    ]
                host = 0 if int(row[0]) == user_id else int(row[0])
                await connection.execute(
                    "UPDATE genshin_quiz_sessions SET host_user_id = ?, state_json = ? WHERE group_id = ?",
                    (host, json.dumps(state, ensure_ascii=False, separators=(",", ":")), group_id),
                )
            await connection.execute(
                "DELETE FROM genshin_quiz_answers WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            )
            await connection.execute(
                "DELETE FROM genshin_quiz_scores WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            )

    # ---- Genshin quiz state machine (transactional) ------------------
    async def judge_quiz_answer(
        self,
        group_id: int,
        user_id: int,
        nick: str,
        picked: str,
        *,
        score_per_correct: int,
        gap_seconds: int,
        now: float,
    ) -> dict[str, Any]:
        """One-shot attempt recording plus winner judgement inside one transaction.

        Outcome kinds: correct / wrong / duplicate / missed / late / not_live /
        no_round / no_game. State transitions ride the same transaction, so two
        concurrent correct answers can never both become the round winner.
        """
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """SELECT host_user_id, status, total_questions, round_no, next_action,
                          next_action_at, state_json, created_at, updated_at, completed_at,
                          include_spoiler
                   FROM genshin_quiz_sessions WHERE group_id = ?""",
                (group_id,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None or str(row[1]) != "running":
                return {"kind": "no_game"}
            session_state = _json_dict(row[6])
            current = session_state.get("current")
            if not isinstance(current, dict) or not current:
                return {"kind": "no_round"}
            round_no = int(row[3])
            if not current.get("delivered"):
                return {"kind": "not_live"}
            deadline = float(current.get("deadline", 0) or 0)
            if deadline <= 0 or now > deadline:
                return {"kind": "late", "round_no": round_no}
            if current.get("revealed") or int(current.get("winner", 0) or 0):
                # The attempt still counts as this member's one shot for the round.
                await connection.execute(
                    """INSERT INTO genshin_quiz_answers(
                           group_id, round_no, user_id, picked, correct, nick_snapshot, created_at
                       ) VALUES (?, ?, ?, ?, 0, ?, ?)
                       ON CONFLICT(group_id, round_no, user_id) DO NOTHING""",
                    (group_id, round_no, user_id, picked, nick[:40], now),
                )
                return {"kind": "missed", "round_no": round_no}
            cursor = await connection.execute(
                """INSERT INTO genshin_quiz_answers(
                       group_id, round_no, user_id, picked, correct, nick_snapshot, created_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(group_id, round_no, user_id) DO NOTHING""",
                (group_id, round_no, user_id, picked, int(picked == current.get("answer")), nick[:40], now),
            )
            inserted = cursor.rowcount == 1
            await cursor.close()
            if not inserted:
                return {"kind": "duplicate", "round_no": round_no}
            participants = dict(session_state.get("participants") or {})
            participants[str(user_id)] = nick[:40]
            session_state["participants"] = participants
            if picked != str(current.get("answer", "")):
                await connection.execute(
                    "UPDATE genshin_quiz_sessions SET state_json = ?, updated_at = ? WHERE group_id = ?",
                    (json.dumps(session_state, ensure_ascii=False, separators=(",", ":")), now, group_id),
                )
                return {"kind": "wrong", "round_no": round_no}
            correct_tally = dict(session_state.get("correct") or {})
            correct_tally[str(user_id)] = int(correct_tally.get(str(user_id), 0)) + 1
            score_tally = dict(session_state.get("scores") or {})
            score_tally[str(user_id)] = int(score_tally.get(str(user_id), 0)) + int(score_per_correct)
            last_correct = dict(session_state.get("last_correct") or {})
            last_correct[str(user_id)] = now
            session_state["last_correct"] = last_correct
            current["winner"] = user_id
            current["revealed"] = True
            total = int(row[2])
            next_action = "settle" if round_no >= total else "ask"
            session_state["current"] = current
            session_state["scores"] = score_tally
            session_state["correct"] = correct_tally
            await connection.execute(
                """UPDATE genshin_quiz_sessions
                   SET state_json = ?, next_action = ?, next_action_at = ?, updated_at = ?
                   WHERE group_id = ?""",
                (
                    json.dumps(session_state, ensure_ascii=False, separators=(",", ":")),
                    next_action,
                    now + gap_seconds,
                    now,
                    group_id,
                ),
            )
            return {"kind": "correct", "round_no": round_no, "question": dict(current)}

    async def stage_quiz_question(
        self,
        group_id: int,
        question: dict[str, Any] | None,
        *,
        gap_seconds: int,
        max_tries: int,
        now: float,
        game_id: str | None = None,
    ) -> dict[str, Any]:
        """Stage the next question for delivery, or void after too many failures.

        ``question`` may be ``None`` for a retry of the already staged question or
        when the caller only wants the void/backoff decision applied.
        """
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """SELECT host_user_id, status, total_questions, round_no, next_action,
                          next_action_at, state_json, created_at, updated_at, completed_at,
                          include_spoiler
                   FROM genshin_quiz_sessions WHERE group_id = ?""",
                (group_id,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None or str(row[1]) != "running" or str(row[4]) != "ask":
                return {"kind": "stale"}
            state = _json_dict(row[6])
            if float(row[5]) > now or (game_id is not None and state.get("game_id") != game_id):
                return {"kind": "stale"}
            current = state.get("current")
            total = int(row[2])
            round_no = int(row[3])
            if isinstance(current, dict) and current and not current.get("delivered"):
                tries = int(current.get("ask_tries", 1) or 1) + 1
                if tries <= max_tries:
                    current["ask_tries"] = tries
                    state["current"] = current
                    await connection.execute(
                        "UPDATE genshin_quiz_sessions SET state_json = ?, updated_at = ? WHERE group_id = ?",
                        (json.dumps(state, ensure_ascii=False, separators=(",", ":")), now, group_id),
                    )
                    return {"kind": "ask", "round_no": round_no, "question": dict(current)}
                return await self._void_quiz_round_tx(
                    connection, state, row, group_id=group_id, gap_seconds=gap_seconds, now=now
                )
            if isinstance(current, dict) and current:
                if not (current.get("delivered") and current.get("revealed")):
                    return {"kind": "stale"}
                # The round is fully consumed (delivered and revealed): clear it
                # so the next question can be staged.
                state["current"] = None
                current = None
            if round_no >= total or question is None:
                return {"kind": "stale"}
            round_no += 1
            staged = dict(question)
            staged.update(
                {
                    "round_no": round_no,
                    "delivered": False,
                    "ask_tries": 1,
                    "winner": 0,
                    "revealed": False,
                    "deadline": 0.0,
                }
            )
            used = list(state.get("used_ids") or [])
            used.append(str(question.get("id")))
            state["used_ids"] = used
            state["current"] = staged
            await connection.execute(
                """UPDATE genshin_quiz_sessions
                   SET state_json = ?, round_no = ?, updated_at = ? WHERE group_id = ?""",
                (json.dumps(state, ensure_ascii=False, separators=(",", ":")), round_no, now, group_id),
            )
            return {"kind": "ask", "round_no": round_no, "question": staged}

    async def confirm_quiz_delivery(
        self,
        group_id: int,
        round_no: int,
        *,
        outcome: str,
        round_seconds: int,
        gap_seconds: int,
        max_tries: int,
        now: float,
        game_id: str,
    ) -> dict[str, Any] | None:
        """Apply the delivery result of one question send ('sent'|'uncertain'|'failed').

        Returns ``{'kind': 'void', 'round_no': ...}`` when the round burned so the
        caller can announce the skip, else ``None``.
        """
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """SELECT host_user_id, status, total_questions, round_no, next_action,
                          next_action_at, state_json, created_at, updated_at, completed_at,
                          include_spoiler
                   FROM genshin_quiz_sessions WHERE group_id = ?""",
                (group_id,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None or str(row[1]) != "running":
                return
            state = _json_dict(row[6])
            # A delayed receipt from a completed game cannot start a new game's timer.
            if state.get("game_id") != game_id:
                return None
            current = state.get("current")
            if not isinstance(current, dict) or not current:
                return
            if int(current.get("round_no", 0) or 0) != round_no or current.get("delivered"):
                return
            if outcome == "sent":
                current["delivered"] = True
                current["deadline"] = now + round_seconds
                state["current"] = current
                await connection.execute(
                    """UPDATE genshin_quiz_sessions
                       SET state_json = ?, next_action = 'reveal', next_action_at = ?, updated_at = ?
                       WHERE group_id = ?""",
                    (json.dumps(state, ensure_ascii=False, separators=(",", ":")), now + round_seconds, now, group_id),
                )
                return
            if outcome == "uncertain":
                return await self._void_quiz_round_tx(
                    connection, state, row, group_id=group_id, gap_seconds=gap_seconds, now=now
                )
            # Definitive local failure: bounded retries keep the round alive.
            if int(current.get("ask_tries", 1) or 1) >= max_tries:
                return await self._void_quiz_round_tx(
                    connection, state, row, group_id=group_id, gap_seconds=gap_seconds, now=now
                )
            await connection.execute(
                "UPDATE genshin_quiz_sessions SET next_action_at = ?, updated_at = ? WHERE group_id = ?",
                (now + 2, now, group_id),
            )
            return None

    async def _void_quiz_round_tx(
        self, connection, state: dict[str, Any], row, *, group_id: int, gap_seconds: int, now: float
    ) -> dict[str, Any]:
        """Shared void path: the round burns, nobody scores, the game moves on."""
        current = state.get("current")
        round_no = int(row[3])
        total = int(row[2])
        if isinstance(current, dict) and current:
            used = list(state.get("used_ids") or [])
            question_id = str(current.get("id", ""))
            if question_id and question_id not in used:
                used.append(question_id)
            state["used_ids"] = used
            state["voided_rounds"] = list(state.get("voided_rounds") or []) + [round_no]
        state["current"] = None
        next_action = "settle" if round_no >= total else "ask"
        await connection.execute(
            """UPDATE genshin_quiz_sessions
               SET state_json = ?, next_action = ?, next_action_at = ?, updated_at = ?
               WHERE group_id = ?""",
            (
                json.dumps(state, ensure_ascii=False, separators=(",", ":")),
                next_action,
                now + gap_seconds,
                now,
                group_id,
            ),
        )
        return {"kind": "void", "round_no": round_no, "next_action": next_action}

    async def advance_quiz_reveal(
        self, group_id: int, *, gap_seconds: int, now: float, game_id: str | None = None
    ) -> dict[str, Any] | None:
        """Timeout reveal: publish the answer and schedule the next step."""
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """SELECT host_user_id, status, total_questions, round_no, next_action,
                          next_action_at, state_json, created_at, updated_at, completed_at,
                          include_spoiler
                   FROM genshin_quiz_sessions WHERE group_id = ?""",
                (group_id,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None or str(row[1]) != "running" or str(row[4]) != "reveal":
                return None
            state = _json_dict(row[6])
            if float(row[5]) > now or (game_id is not None and state.get("game_id") != game_id):
                return None
            current = state.get("current")
            if not isinstance(current, dict) or not current:
                return None
            round_no = int(row[3])
            total = int(row[2])
            if current.get("revealed"):
                # A winner path already advanced the session; nothing to publish.
                return None
            current["revealed"] = True
            state["current"] = current
            next_action = "settle" if round_no >= total else "ask"
            await connection.execute(
                """UPDATE genshin_quiz_sessions
                   SET state_json = ?, next_action = ?, next_action_at = ?, updated_at = ?
                   WHERE group_id = ?""",
                (
                    json.dumps(state, ensure_ascii=False, separators=(",", ":")),
                    next_action,
                    now + gap_seconds,
                    now,
                    group_id,
                ),
            )
            return {"kind": "reveal", "round_no": round_no, "question": dict(current)}

    async def settle_quiz_session(
        self, group_id: int, *, reason: str, only_when_due: bool, now: float,
        game_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Idempotent settlement: scores land and the session closes atomically."""
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """SELECT host_user_id, status, total_questions, round_no, next_action,
                          next_action_at, state_json, created_at, updated_at, completed_at,
                          include_spoiler
                   FROM genshin_quiz_sessions WHERE group_id = ?""",
                (group_id,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None or str(row[1]) != "running":
                return None
            if only_when_due and (str(row[4]) != "settle" or float(row[5]) > now):
                return None
            state = _json_dict(row[6])
            if game_id is not None and state.get("game_id") != game_id:
                return None
            if state.get("settled"):
                return None
            score_tally = dict(state.get("scores") or {})
            correct_tally = dict(state.get("correct") or {})
            participants = dict(state.get("participants") or {})
            last_correct_tally = dict(state.get("last_correct") or {})
            touched = set(score_tally) | set(correct_tally) | set(participants)
            for raw_user_id in touched:
                user_id = int(raw_user_id)
                correct_here = int(correct_tally.get(raw_user_id, 0))
                last_correct = float(last_correct_tally.get(raw_user_id, 0))
                await connection.execute(
                    """INSERT INTO genshin_quiz_scores(
                           group_id, user_id, score, correct_count, games_played,
                           last_correct_at, updated_at
                       ) VALUES (?, ?, ?, ?, 1, ?, ?)
                       ON CONFLICT(group_id, user_id) DO UPDATE SET
                           score = score + excluded.score,
                           correct_count = correct_count + excluded.correct_count,
                           games_played = games_played + 1,
                           last_correct_at = MAX(last_correct_at, excluded.last_correct_at),
                           updated_at = excluded.updated_at""",
                    (
                        group_id,
                        user_id,
                        int(score_tally.get(raw_user_id, 0)),
                        correct_here,
                        last_correct,
                        now,
                    ),
                )
            standings = sorted(
                (
                    {
                        "user_id": int(raw_user_id),
                        "nick": str(participants.get(raw_user_id, raw_user_id)),
                        "score": int(score_tally.get(raw_user_id, 0)),
                        "correct": int(correct_tally.get(raw_user_id, 0)),
                    }
                    for raw_user_id in touched
                ),
                key=lambda item: (-item["score"], -item["correct"], item["user_id"]),
            )
            state["settled"] = True
            state["settlement"] = standings
            await connection.execute(
                """UPDATE genshin_quiz_sessions
                   SET state_json = ?, status = 'completed', next_action = '',
                       next_action_at = 0, updated_at = ?, completed_at = ?
                   WHERE group_id = ?""",
                (json.dumps(state, ensure_ascii=False, separators=(",", ":")), now, now, group_id),
            )
            return {"kind": "settle", "standings": standings, "reason": reason, "total": int(row[2])}

    # ---- Daily themed partner results --------------------------------
    async def get_daily_theme_result(
        self, kind: str, group_id: int, user_id: int, local_date: str, theme: str
    ) -> DailyThemeResult | None:
        row = await db.fetch_one(
            """SELECT kind, group_id, user_id, local_date, theme, character_id,
                      roster_version, query_count, created_at, updated_at
               FROM daily_theme_results
               WHERE kind = ? AND group_id = ? AND user_id = ? AND local_date = ? AND theme = ?""",
            (kind[:20], group_id, user_id, local_date, theme[:40]),
        )
        return _theme_result_from_row(row) if row else None

    async def record_daily_theme_result(
        self,
        kind: str,
        group_id: int,
        user_id: int,
        local_date: str,
        theme: str,
        character_id: int,
        roster_version: str,
        *,
        now: float,
    ) -> tuple[DailyThemeResult, bool]:
        """Insert today's themed result once; later queries only bump the counter."""
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """INSERT INTO daily_theme_results(
                       kind, group_id, user_id, local_date, theme, character_id,
                       roster_version, query_count, created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                   ON CONFLICT(kind, group_id, user_id, local_date, theme) DO NOTHING""",
                (kind[:20], group_id, user_id, local_date, theme[:40], character_id, roster_version[:40], now, now),
            )
            inserted = cursor.rowcount == 1
            await cursor.close()
            if not inserted:
                cursor = await connection.execute(
                    """UPDATE daily_theme_results
                       SET query_count = query_count + 1, updated_at = ?
                       WHERE kind = ? AND group_id = ? AND user_id = ? AND local_date = ? AND theme = ?""",
                    (now, kind[:20], group_id, user_id, local_date, theme[:40]),
                )
                await cursor.close()
        row = await db.fetch_one(
            """SELECT kind, group_id, user_id, local_date, theme, character_id,
                      roster_version, query_count, created_at, updated_at
               FROM daily_theme_results
               WHERE kind = ? AND group_id = ? AND user_id = ? AND local_date = ? AND theme = ?""",
            (kind[:20], group_id, user_id, local_date, theme[:40]),
        )
        assert row is not None
        return _theme_result_from_row(row), inserted

    async def bump_daily_theme_result(
        self,
        kind: str,
        group_id: int,
        user_id: int,
        local_date: str,
        theme: str,
        *,
        now: float,
    ) -> DailyThemeResult:
        """Count one repeat themed query against today's stored result."""
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                """UPDATE daily_theme_results
                   SET query_count = query_count + 1, updated_at = ?
                   WHERE kind = ? AND group_id = ? AND user_id = ? AND local_date = ? AND theme = ?""",
                (now, kind[:20], group_id, user_id, local_date, theme[:40]),
            )
        row = await db.fetch_one(
            """SELECT kind, group_id, user_id, local_date, theme, character_id,
                      roster_version, query_count, created_at, updated_at
               FROM daily_theme_results
               WHERE kind = ? AND group_id = ? AND user_id = ? AND local_date = ? AND theme = ?""",
            (kind[:20], group_id, user_id, local_date, theme[:40]),
        )
        assert row is not None
        return _theme_result_from_row(row)

    async def export_user_theme_results(self, group_id: int, user_id: int) -> list[dict[str, Any]]:
        rows = await db.fetch_all(
            """SELECT kind, local_date, theme, character_id, query_count, created_at
               FROM daily_theme_results WHERE group_id = ? AND user_id = ?
               ORDER BY local_date DESC LIMIT 400""",
            (group_id, user_id),
        )
        return [
            {
                "kind": str(row[0]),
                "local_date": str(row[1]),
                "theme": str(row[2]),
                "character_id": int(row[3]),
                "query_count": int(row[4]),
                "created_at": float(row[5]),
            }
            for row in rows
        ]

    async def clear_user_theme_results(self, group_id: int, user_id: int) -> None:
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                "DELETE FROM daily_theme_results WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            )

    async def prune_daily_theme_results(self, cutoff: float) -> int:
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                "DELETE FROM daily_theme_results WHERE updated_at < ?", (cutoff,)
            )
            deleted = max(0, int(cursor.rowcount))
            await cursor.close()
        return deleted

    # ---- Partner collection book -------------------------------------
    async def record_partner_meet(
        self,
        kind: str,
        group_id: int,
        user_id: int,
        character_id: int,
        source: str,
        *,
        now: float,
    ) -> None:
        """Keep one row per character; each reunion increments its meet count."""
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                """INSERT INTO partner_collections(
                       kind, group_id, user_id, character_id, source,
                       meet_count, first_seen_at, last_seen_at
                   ) VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                   ON CONFLICT(kind, group_id, user_id, character_id) DO UPDATE SET
                       meet_count = meet_count + 1,
                       last_seen_at = MAX(last_seen_at, excluded.last_seen_at)""",
                (kind[:20], group_id, user_id, character_id, source[:40], now, now),
            )

    async def list_partner_collection(
        self, kind: str, group_id: int, user_id: int
    ) -> list[PartnerCollection]:
        rows = await db.fetch_all(
            """SELECT kind, group_id, user_id, character_id, source,
                      meet_count, first_seen_at, last_seen_at
               FROM partner_collections
               WHERE kind = ? AND group_id = ? AND user_id = ?
               ORDER BY last_seen_at DESC""",
            (kind[:20], group_id, user_id),
        )
        return [_partner_collection_from_row(row) for row in rows]

    async def list_partner_collection_ranking(
        self, kind: str, group_id: int, *, limit: int = 10
    ) -> list[PartnerRankRow]:
        rows = await db.fetch_all(
            """SELECT c.user_id, COUNT(DISTINCT c.character_id) AS distinct_count
               FROM partner_collections c
               LEFT JOIN community_user_privacy p
                   ON p.group_id = c.group_id AND p.user_id = c.user_id
               WHERE c.kind = ? AND c.group_id = ? AND COALESCE(p.allow_public_stats, 1) = 1
               GROUP BY c.user_id ORDER BY distinct_count DESC, c.user_id ASC LIMIT ?""",
            (kind[:20], group_id, max(1, min(limit, 100))),
        )
        return [
            PartnerRankRow(user_id=int(row[0]), distinct=int(row[1]))
            for row in rows
        ]

    async def completed_partner_sets(
        self, kind: str, group_id: int, user_id: int
    ) -> set[str]:
        rows = await db.fetch_all(
            """SELECT set_key FROM partner_set_progress
               WHERE group_id = ? AND user_id = ? AND completed_at IS NOT NULL""",
            (group_id, user_id),
        )
        return {str(row[0]) for row in rows}

    async def mark_partner_set_completed(
        self, group_id: int, user_id: int, set_key: str, *, now: float,
        kind: str, character_ids: tuple[int, ...], minimum: int,
    ) -> bool:
        """Mark a set completed once; false when it was already recorded."""
        if not character_ids or minimum < 1:
            return False
        placeholders = ",".join("?" for _ in character_ids)
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                f"""INSERT INTO partner_set_progress(
                       group_id, user_id, set_key, completed_at, updated_at
                   ) SELECT ?, ?, ?, ?, ?
                   WHERE (SELECT COUNT(*) FROM partner_collections
                          WHERE kind = ? AND group_id = ? AND user_id = ?
                            AND character_id IN ({placeholders})) >= ?
                   ON CONFLICT(group_id, user_id, set_key) DO NOTHING""",
                (group_id, user_id, set_key[:60], now, now,
                 kind, group_id, user_id, *character_ids, minimum),
            )
            inserted = cursor.rowcount == 1
            await cursor.close()
        return inserted

    async def export_user_collections(self, group_id: int, user_id: int) -> list[dict]:
        rows = await db.fetch_all(
            """SELECT kind, character_id, source, meet_count, first_seen_at, last_seen_at
               FROM partner_collections WHERE group_id = ? AND user_id = ?
               ORDER BY last_seen_at DESC LIMIT 400""",
            (group_id, user_id),
        )
        return [
            {
                "kind": str(row[0]),
                "character_id": int(row[1]),
                "source": str(row[2]),
                "meet_count": int(row[3]),
                "first_seen_at": float(row[4]),
                "last_seen_at": float(row[5]),
            }
            for row in rows
        ]

    async def clear_user_collections(self, group_id: int, user_id: int) -> None:
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                "DELETE FROM partner_collections WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            )
            await connection.execute(
                "DELETE FROM partner_set_progress WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            )

    async def export_user_collection_sets(self, group_id: int, user_id: int) -> list[dict]:
        rows = await db.fetch_all(
            """SELECT set_key, completed_at, updated_at FROM partner_set_progress
               WHERE group_id = ? AND user_id = ? ORDER BY set_key""",
            (group_id, user_id),
        )
        return [dict(set_key=str(row[0]), completed_at=row[1], updated_at=row[2]) for row in rows]

    async def claim_birthday_wish(
        self, group_id: int, user_id: int, character_id: int, local_date: str, *, now: float
    ) -> bool:
        """Record one wish per (group, user, character, day); false means already wished."""
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """INSERT INTO birthday_wishes(
                       group_id, user_id, character_id, local_date, created_at
                   ) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(group_id, user_id, character_id, local_date) DO NOTHING""",
                (group_id, user_id, character_id, local_date, now),
            )
            inserted = cursor.rowcount == 1
            await cursor.close()
        return inserted


    async def prune_birthday_wishes(self, cutoff: float) -> int:
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                "DELETE FROM birthday_wishes WHERE created_at < ?", (cutoff,)
            )
            deleted = max(0, int(cursor.rowcount))
            await cursor.close()
        return deleted

    async def clear_user_birthday_wishes(self, group_id: int, user_id: int) -> None:
        async with db.transaction(immediate=True) as connection:
            await connection.execute(
                "DELETE FROM birthday_wishes WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            )

    async def export_user_birthday_wishes(self, group_id: int, user_id: int) -> list[dict]:
        rows = await db.fetch_all(
            """SELECT character_id, local_date, created_at FROM birthday_wishes
               WHERE group_id = ? AND user_id = ? ORDER BY created_at DESC LIMIT 400""",
            (group_id, user_id),
        )
        return [dict(character_id=int(row[0]), local_date=str(row[1]), created_at=float(row[2])) for row in rows]


    # ---- Affinity levels and stories ---------------------------------
    async def apply_affinity_gain(
        self,
        group_id: int,
        user_id: int,
        character_id: int,
        *,
        gain_kind: str,
        points: int,
        local_date: str,
        daily_cap: int,
        gift_daily_limit: int,
        now: float,
        guard=None,
        require_delegate_gift: bool = False,
    ) -> dict:
        """Single transaction for all gain kinds (gift/delegate/reunion).

        Returns outcome dict with kind: granted / partial / gift_already /
        gift_limit / daily_cap / reunion_already. Daily totals live in
        ``affinity_daily_totals`` (one row per user per day), so the gift
        count and cap are user-wide, not per character.
        """
        async with db.transaction(immediate=True) as connection:
            if guard is not None and not guard():
                raise PermissionError("社区画像已清除，请重新操作。")
            # Daily limits need recent days only; long-term points and stories stay intact.
            await connection.execute(
                "DELETE FROM affinity_daily_totals WHERE group_id = ? AND user_id = ?"
                " AND local_date < date(?, '-31 day')", (group_id, user_id, local_date),
            )
            cursor = await connection.execute(
                "SELECT points, level, last_gift_date, last_reunion_date, delegate_date, delegate_done"
                " FROM affinity_levels WHERE group_id = ? AND user_id = ? AND character_id = ?",
                (group_id, user_id, character_id),
            )
            row = await cursor.fetchone()
            await cursor.close()
            points_now = int(row[0]) if row else 0
            level_now = int(row[1]) if row else 1
            last_gift_date = str(row[2]) if row else ""
            last_reunion_date = str(row[3]) if row else ""

            if require_delegate_gift:
                if not row or last_gift_date != local_date or (str(row[4]) == local_date and int(row[5])):
                    return {"kind": "delegate_unavailable", "old_level": level_now, "new_level": level_now}

            if gain_kind == "gift" and last_gift_date == local_date:
                return {"kind": "gift_already", "old_level": level_now, "new_level": level_now}
            if gain_kind == "reunion" and last_reunion_date == local_date:
                return {"kind": "reunion_already", "old_level": level_now, "new_level": level_now}

            cursor = await connection.execute(
                "SELECT gifts_used, points_gained FROM affinity_daily_totals"
                " WHERE group_id = ? AND user_id = ? AND local_date = ?",
                (group_id, user_id, local_date),
            )
            trow = await cursor.fetchone()
            await cursor.close()
            gifts_used = int(trow[0]) if trow else 0
            points_gained = int(trow[1]) if trow else 0

            if gain_kind == "gift" and gifts_used >= gift_daily_limit:
                return {"kind": "gift_limit", "old_level": level_now, "new_level": level_now}
            if points_gained >= daily_cap:
                return {"kind": "daily_cap", "old_level": level_now, "new_level": level_now}

            granted = min(points, daily_cap - points_gained)
            new_points = points_now + granted
            new_level = affinity_level_for(new_points)

            if gain_kind == "gift":
                gifts_used += 1
                last_gift_date = local_date
            if gain_kind == "reunion":
                last_reunion_date = local_date
            points_gained += granted

            await connection.execute(
                """INSERT INTO affinity_levels(
                       group_id, user_id, character_id, points, level,
                       last_gift_date, last_reunion_date, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(group_id, user_id, character_id) DO UPDATE SET
                       points = excluded.points,
                       level = excluded.level,
                       last_gift_date = excluded.last_gift_date,
                       last_reunion_date = excluded.last_reunion_date,
                       updated_at = excluded.updated_at""",
                (group_id, user_id, character_id, new_points, new_level,
                 last_gift_date, last_reunion_date, now),
            )
            await connection.execute(
                """INSERT INTO affinity_daily_totals(
                       group_id, user_id, local_date, gifts_used, points_gained, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(group_id, user_id, local_date) DO UPDATE SET
                       gifts_used = excluded.gifts_used,
                       points_gained = excluded.points_gained,
                       updated_at = excluded.updated_at""",
                (group_id, user_id, local_date, gifts_used, points_gained, now),
            )
            if require_delegate_gift:
                await connection.execute(
                    "UPDATE affinity_levels SET delegate_date = ?, delegate_character_id = ?, delegate_done = 1"
                    " WHERE group_id = ? AND user_id = ? AND character_id = ?",
                    (local_date, character_id, group_id, user_id, character_id),
                )
            path = "bond" if gain_kind == "reunion" else "gift"
            for unlocked_level, _threshold, _name in AFFINITY_LEVELS:
                if level_now < unlocked_level <= new_level:
                    await connection.execute(
                        "INSERT OR IGNORE INTO affinity_story_progress"
                        " (group_id, user_id, character_id, level, path, unlocked_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (group_id, user_id, character_id, unlocked_level, path, now),
                    )
            if guard is not None and not guard():
                raise PermissionError("社区画像已清除，请重新操作。")
            return {
                "kind": "granted" if granted == points else "partial",
                "granted": granted,
                "points": new_points,
                "old_level": level_now,
                "new_level": new_level,
            }

    async def get_affinity_totals(
        self, group_id: int, user_id: int, local_date: str
    ) -> tuple[int, int]:
        row = await db.fetch_one(
            "SELECT gifts_used, points_gained FROM affinity_daily_totals"
            " WHERE group_id = ? AND user_id = ? AND local_date = ?",
            (group_id, user_id, local_date),
        )
        return (int(row[0]), int(row[1])) if row else (0, 0)

    async def delegate_completed_today(
        self, group_id: int, user_id: int, character_id: int, local_date: str
    ) -> bool:
        row = await db.fetch_one(
            """SELECT delegate_date, delegate_character_id, delegate_done
               FROM affinity_levels WHERE group_id = ? AND user_id = ? AND character_id = ?""",
            (group_id, user_id, character_id),
        )
        return bool(
            row
            and str(row[0]) == local_date
            and int(row[1] or 0) == character_id
            and int(row[2] or 0) == 1
        )

    async def complete_affinity_delegate(
        self, group_id: int, user_id: int, character_id: int, local_date: str, *, now: float
    ) -> bool:
        """Mark today's delegate done iff a gift was recorded for that character today."""
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                "SELECT last_gift_date FROM affinity_levels"
                " WHERE group_id = ? AND user_id = ? AND character_id = ?",
                (group_id, user_id, character_id),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None or str(row[0]) != local_date:
                return False
            cursor = await connection.execute(
                """UPDATE affinity_levels
                   SET delegate_date = ?, delegate_character_id = ?, delegate_done = 1, updated_at = ?
                   WHERE group_id = ? AND user_id = ? AND character_id = ?
                     AND NOT (delegate_date = ? AND delegate_done = 1)""",
                (local_date, character_id, now, group_id, user_id, character_id, local_date),
            )
            return cursor.rowcount == 1

    async def list_affinity_overview(
        self, group_id: int, user_id: int, *, limit: int = 30
    ) -> list:
        rows = await db.fetch_all(
            """SELECT character_id, points, level
               FROM affinity_levels WHERE group_id = ? AND user_id = ?
               ORDER BY points DESC, updated_at ASC LIMIT ?""",
            (group_id, user_id, limit),
        )
        return [
            AffinityOverviewRow(character_id=int(row[0]), points=int(row[1]), level=int(row[2]))
            for row in rows
        ]

    async def get_affinity(self, group_id: int, user_id: int, character_id: int):
        row = await db.fetch_one(
            """SELECT points, level FROM affinity_levels
               WHERE group_id = ? AND user_id = ? AND character_id = ?""",
            (group_id, user_id, character_id),
        )
        if row is None:
            return None
        return AffinityOverviewRow(character_id=character_id, points=int(row[0]), level=int(row[1]))

    async def list_affinity_stories(
        self, group_id: int, user_id: int, character_id: int
    ) -> list:
        rows = await db.fetch_all(
            """SELECT level, path, unlocked_at FROM affinity_story_progress
               WHERE group_id = ? AND user_id = ? AND character_id = ?
               ORDER BY level, path""",
            (group_id, user_id, character_id),
        )
        return [
            AffinityStoryRow(
                character_id=character_id,
                level=int(row[0]),
                path=str(row[1]),
                unlocked_at=float(row[2]),
            )
            for row in rows
        ]

    async def record_affinity_story(
        self,
        group_id: int,
        user_id: int,
        character_id: int,
        level: int,
        path: str,
        *,
        now: float,
    ) -> bool:
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """INSERT INTO affinity_story_progress(
                       group_id, user_id, character_id, level, path, unlocked_at
                   ) VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(group_id, user_id, character_id, level, path) DO NOTHING""",
                (group_id, user_id, character_id, level, path[:20], now),
            )
            inserted = cursor.rowcount == 1
            await cursor.close()
        return inserted

    async def clear_user_affinity(self, group_id: int, user_id: int) -> None:
        async with db.transaction(immediate=True) as connection:
            for table in ("affinity_levels", "affinity_daily_totals", "affinity_story_progress"):
                await connection.execute(f"DELETE FROM {table} WHERE group_id = ? AND user_id = ?", (group_id, user_id))

    async def export_user_affinity(self, group_id: int, user_id: int) -> dict:
        result = {}
        # All three snapshots use one transaction; no cross-user/group rows are included.
        async with db.transaction() as connection:
            for table in ("affinity_levels", "affinity_daily_totals", "affinity_story_progress"):
                cursor = await connection.execute(f"SELECT * FROM {table} WHERE group_id = ? AND user_id = ?", (group_id, user_id))
                result[table] = [dict(row) for row in await cursor.fetchall()]
                await cursor.close()
        return result

    # ---- Idempotent outbound delivery claims ------------------------
    async def claim_delivery(
        self,
        group_id: int,
        object_type: str,
        object_id: str,
        *,
        lease_seconds: int = 300,
        now: float | None = None,
    ) -> bool:
        """Claim one outbound notification, recovering abandoned leases safely."""
        timestamp = time() if now is None else now
        kind = object_type.strip()[:60]
        identifier = str(object_id).strip()[:160]
        if not kind or not identifier:
            raise ValueError("delivery claim identity is required")
        lease_until = timestamp + max(30, min(int(lease_seconds), 3600))
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """
                INSERT INTO community_delivery_claims(
                    object_type, group_id, object_id, claimed_at, lease_until
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(object_type, group_id, object_id) DO UPDATE SET
                    claimed_at = excluded.claimed_at,
                    lease_until = excluded.lease_until
                WHERE community_delivery_claims.completed_at IS NULL
                  AND community_delivery_claims.lease_until <= excluded.claimed_at
                """,
                (kind, group_id, identifier, timestamp, lease_until),
            )
            return cursor.rowcount == 1

    async def complete_delivery(
        self,
        group_id: int,
        object_type: str,
        object_id: str,
        *,
        message_id: int = 0,
        now: float | None = None,
    ) -> bool:
        timestamp = time() if now is None else now
        async with db.transaction() as connection:
            cursor = await connection.execute(
                """UPDATE community_delivery_claims
                   SET completed_at = ?, message_id = ?, lease_until = ?
                   WHERE object_type = ? AND group_id = ? AND object_id = ?
                     AND completed_at IS NULL""",
                (
                    timestamp,
                    max(0, int(message_id or 0)),
                    timestamp,
                    object_type[:60],
                    group_id,
                    str(object_id)[:160],
                ),
            )
            return cursor.rowcount == 1

    async def release_delivery(
        self, group_id: int, object_type: str, object_id: str, *, now: float | None = None
    ) -> bool:
        timestamp = time() if now is None else now
        async with db.transaction() as connection:
            cursor = await connection.execute(
                """UPDATE community_delivery_claims SET lease_until = ?
                   WHERE object_type = ? AND group_id = ? AND object_id = ?
                     AND completed_at IS NULL""",
                (timestamp, object_type[:60], group_id, str(object_id)[:160]),
            )
            return cursor.rowcount == 1

    async def delivery_completed(self, group_id: int, object_type: str, object_id: str) -> bool:
        row = await db.fetch_one(
            """SELECT completed_at FROM community_delivery_claims
               WHERE object_type = ? AND group_id = ? AND object_id = ?""",
            (object_type[:60], group_id, str(object_id)[:160]),
        )
        return bool(row and row[0] is not None)

    # ---- Media/voice rate limits ------------------------------------
    async def consume_media_quota(
        self,
        group_id: int,
        user_id: int,
        action_type: str,
        *,
        cooldown_seconds: int,
        now: float | None = None,
    ) -> bool:
        timestamp = time() if now is None else now
        async with db.transaction(immediate=True) as connection:
            cursor = await connection.execute(
                """SELECT MAX(created_at) FROM community_media_usage
                   WHERE group_id = ? AND action_type = ?""",
                (group_id, action_type),
            )
            row = await cursor.fetchone()
            await cursor.close()
            has_previous = bool(row and row[0] is not None)
            last = float(row[0]) if has_previous else 0.0
            if has_previous and cooldown_seconds > 0 and timestamp - last < cooldown_seconds:
                return False
            await connection.execute(
                "INSERT INTO community_media_usage(group_id, action_type, actor_user_id, created_at) VALUES (?, ?, ?, ?)",
                (group_id, action_type[:40], user_id, timestamp),
            )
            await connection.execute(
                "DELETE FROM community_media_usage WHERE created_at < ?",
                (timestamp - 7 * 86400,),
            )
        return True

    async def extended_status_counts(self, group_id: int) -> dict[str, int]:
        queries = {
            "poll_open": "SELECT COUNT(*) FROM polls WHERE group_id = ? AND status = 'open'",
            "achievement_awards": "SELECT COUNT(*) FROM user_achievements WHERE group_id = ?",
            "knowledge_active": "SELECT COUNT(*) FROM knowledge_items WHERE group_id = ? AND status = 'active'",
            "capsule_scheduled": "SELECT COUNT(*) FROM time_capsules WHERE group_id = ? AND status = 'scheduled'",
            "game_active": "SELECT COUNT(*) FROM game_sessions WHERE group_id = ? AND status IN ('lobby', 'running')",
        }
        result: dict[str, int] = {}
        for key, sql in queries.items():
            row = await db.fetch_one(sql, (group_id,))
            result[key] = int(row[0]) if row else 0
        pet = await self.get_pet_state(group_id, create=False)
        result["pet_level"] = pet.level if pet.updated_at else 0
        return result
