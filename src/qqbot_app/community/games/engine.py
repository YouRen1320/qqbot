"""Persistent mini-game engine for quote quiz and story chain."""

from __future__ import annotations

import random
import time
from typing import Any

from ..audit import AuditService
from ..config import get_community_settings
from ..domain_events import DomainEventService
from ..extended_repository import ExtendedCommunityRepository
from ..models import GamePlayer, GameSession
from ..privacy import PrivacyService
from ..repository import CommunityRepository
from .quote_quiz import build_question
from .story_chain import validate_story_line


class GameError(ValueError):
    pass


class GameService:
    def __init__(
        self,
        repository: ExtendedCommunityRepository,
        core_repository: CommunityRepository,
        privacy: PrivacyService,
        audit: AuditService,
        events: DomainEventService,
    ):
        self._repository = repository
        self._core = core_repository
        self._privacy = privacy
        self._audit = audit
        self._events = events

    async def create_quote_quiz(
        self,
        group_id: int,
        host_user_id: int,
        host_nick: str,
        *,
        timeout_seconds: int | None = None,
        now: float | None = None,
        rng: random.Random | None = None,
    ) -> GameSession:
        settings = get_community_settings()
        timestamp = time.time() if now is None else now
        timeout = timeout_seconds or settings.mini_game_default_timeout_seconds
        highlights = await self._core.list_highlights(group_id, limit=100, published_only=True)
        eligible = []
        for highlight in highlights:
            if await self._privacy.can_quote_publicly(group_id, highlight.source_user_id):
                eligible.append(highlight)
        question = build_question(eligible, rng=rng or random.Random(f"{group_id}:{timestamp:.6f}"))
        session = await self._repository.create_game_session(
            group_id,
            host_user_id,
            game_type="quote_quiz",
            state={"question": question, "revealed": False},
            deadline=timestamp + timeout,
            max_active=settings.mini_game_max_active_per_group,
            now=timestamp,
        )
        await self._repository.add_game_player(group_id, session.id, host_user_id, host_nick, now=timestamp)
        session = await self._repository.update_game_session(
            group_id,
            session.id,
            status="running",
            round_no=1,
            deadline=timestamp + timeout,
            now=timestamp,
        )
        await self._core.schedule_job(
            group_id,
            "game.reveal",
            f"game-reveal:{group_id}:{session.id}:1",
            {"session_id": session.id, "round_no": 1},
            timestamp + timeout,
            replace_existing=True,
            now=timestamp,
        )
        await self._audit.record(
            group_id,
            host_user_id,
            "game.created",
            object_type="game",
            object_id=session.id,
            details={"game_type": "quote_quiz"},
            now=timestamp,
        )
        return session

    async def answer_quote(
        self,
        group_id: int,
        user_id: int,
        nick: str,
        answer: str,
        *,
        now: float | None = None,
    ) -> tuple[bool, GamePlayer]:
        timestamp = time.time() if now is None else now
        session = await self._repository.current_game(group_id, game_type="quote_quiz")
        if session is None or session.status != "running":
            raise GameError("当前没有进行中的猜语录")
        if session.deadline is not None and timestamp >= session.deadline:
            raise GameError("这一题已经截止")
        key = answer.strip().upper()
        question = dict(session.state.get("question") or {})
        valid_keys = {str(item.get("key")) for item in question.get("options", [])}
        if key not in valid_keys:
            raise GameError("请回复 A、B、C 或 D")
        await self._repository.add_game_player(group_id, session.id, user_id, nick, now=timestamp)
        inserted = await self._repository.record_game_move(
            group_id,
            session.id,
            session.round_no,
            user_id,
            move_type="answer",
            move_text=key,
            now=timestamp,
        )
        if not inserted:
            raise GameError("这一题你已经答过了")
        correct = key == question.get("correct_key")
        player = await self._repository.add_game_score(
            group_id, session.id, user_id, 1 if correct else 0, now=timestamp
        )
        return correct, player

    async def reveal_quote(
        self, group_id: int, session_id: str, *, now: float | None = None
    ) -> dict[str, Any]:
        timestamp = time.time() if now is None else now
        session = await self._repository.get_game_session(group_id, session_id)
        if session is None:
            raise GameError("游戏不存在")
        if session.status == "completed":
            return dict(session.state)
        if session.game_type != "quote_quiz" or session.status != "running":
            raise GameError("游戏状态不正确")
        state = dict(session.state)
        state["revealed"] = True
        moves = await self._repository.list_game_moves(
            group_id, session.id, round_no=session.round_no, move_type="answer"
        )
        question = dict(state.get("question") or {})
        correct_users = [
            int(move["user_id"])
            for move in moves
            if move["move_text"].upper() == str(question.get("correct_key", ""))
        ]
        state["correct_users"] = correct_users
        await self._repository.update_game_session(
            group_id,
            session.id,
            status="completed",
            state=state,
            deadline=None,
            now=timestamp,
        )
        players = await self._repository.list_game_players(group_id, session.id)
        top_score = max((player.score for player in players), default=0)
        winners = [player.user_id for player in players if top_score > 0 and player.score == top_score]
        for user_id in winners:
            await self._events.emit(
                "game.won",
                group_id,
                user_id,
                object_type="game",
                object_id=session.id,
                source_id=f"winner:{user_id}",
                payload={"game_type": "quote_quiz"},
                now=timestamp,
            )
        await self._events.emit(
            "game.completed",
            group_id,
            session.host_user_id,
            object_type="game",
            object_id=session.id,
            source_id="complete",
            payload={"game_type": "quote_quiz", "player_count": len(players)},
            now=timestamp,
        )
        await self._audit.record(
            group_id,
            0,
            "game.completed",
            object_type="game",
            object_id=session.id,
            details={"player_count": len(players), "winner_count": len(winners)},
            now=timestamp,
        )
        return state

    async def create_story_chain(
        self,
        group_id: int,
        host_user_id: int,
        host_nick: str,
        *,
        title: str = "群聊故事接龙",
        timeout_seconds: int | None = None,
        max_lines: int = 30,
        now: float | None = None,
    ) -> GameSession:
        settings = get_community_settings()
        timestamp = time.time() if now is None else now
        timeout = timeout_seconds or settings.mini_game_default_timeout_seconds * 4
        session = await self._repository.create_game_session(
            group_id,
            host_user_id,
            game_type="story_chain",
            state={
                "title": title[:80],
                "lines": [],
                "max_lines": max(3, min(max_lines, 100)),
                "last_user_id": 0,
            },
            deadline=timestamp + timeout,
            max_active=settings.mini_game_max_active_per_group,
            now=timestamp,
        )
        await self._repository.add_game_player(group_id, session.id, host_user_id, host_nick, now=timestamp)
        session = await self._repository.update_game_session(
            group_id,
            session.id,
            status="running",
            round_no=1,
            deadline=timestamp + timeout,
            now=timestamp,
        )
        await self._core.schedule_job(
            group_id,
            "game.timeout",
            f"game-timeout:{group_id}:{session.id}",
            {"session_id": session.id},
            timestamp + timeout,
            replace_existing=True,
            now=timestamp,
        )
        return session

    async def add_story_line(
        self,
        group_id: int,
        user_id: int,
        nick: str,
        text: str,
        *,
        now: float | None = None,
    ) -> GameSession:
        timestamp = time.time() if now is None else now
        session = await self._repository.current_game(group_id, game_type="story_chain")
        if session is None or session.status != "running":
            raise GameError("当前没有进行中的故事接龙")
        line = validate_story_line(text)
        state = dict(session.state)
        if int(state.get("last_user_id", 0) or 0) == user_id:
            raise GameError("不能连续两次接龙，等别人接一句")
        lines = list(state.get("lines", []))
        if len(lines) >= int(state.get("max_lines", 30)):
            raise GameError("故事已经达到行数上限")
        inserted = await self._repository.record_game_move(
            group_id,
            session.id,
            session.round_no,
            user_id,
            move_type="story_line",
            move_text=line,
            now=timestamp,
        )
        if not inserted:
            raise GameError("这一轮你已经接过了")
        await self._repository.add_game_player(group_id, session.id, user_id, nick, now=timestamp)
        lines.append({"user_id": user_id, "nick": nick[:40], "text": line})
        state["lines"] = lines
        state["last_user_id"] = user_id
        timeout = get_community_settings().mini_game_default_timeout_seconds * 4
        session = await self._repository.update_game_session(
            group_id,
            session.id,
            state=state,
            round_no=session.round_no + 1,
            deadline=timestamp + timeout,
            now=timestamp,
        )
        await self._core.schedule_job(
            group_id,
            "game.timeout",
            f"game-timeout:{group_id}:{session.id}",
            {"session_id": session.id},
            timestamp + timeout,
            replace_existing=True,
            now=timestamp,
        )
        await self._events.emit(
            "game.story_contributed",
            group_id,
            user_id,
            object_type="game",
            object_id=session.id,
            source_id=f"line:{len(lines)}:{user_id}",
            payload={"game_type": "story_chain"},
            now=timestamp,
        )
        if len(lines) >= int(state.get("max_lines", 30)):
            return await self.finish_story(group_id, session.host_user_id, now=timestamp)
        return session

    async def finish_story(
        self, group_id: int, actor_user_id: int, *, now: float | None = None, cancel: bool = False
    ) -> GameSession:
        timestamp = time.time() if now is None else now
        session = await self._repository.current_game(group_id, game_type="story_chain")
        if session is None:
            raise GameError("当前没有故事接龙")
        if actor_user_id != session.host_user_id and actor_user_id != 0:
            raise PermissionError("只有主持人或管理员能结束故事")
        status = "cancelled" if cancel else "completed"
        session = await self._repository.update_game_session(
            group_id, session.id, status=status, deadline=None, now=timestamp
        )
        await self._core.cancel_jobs_by_prefix(
            group_id, f"game-timeout:{group_id}:{session.id}", now=timestamp
        )
        if status == "completed":
            await self._events.emit(
                "game.completed",
                group_id,
                session.host_user_id,
                object_type="game",
                object_id=session.id,
                source_id="complete",
                payload={"game_type": "story_chain", "line_count": len(session.state.get("lines", []))},
                now=timestamp,
            )
        return session

    async def finish_current(
        self, group_id: int, actor_user_id: int, *, now: float | None = None
    ) -> GameSession:
        session = await self._repository.current_game(group_id)
        if session is None:
            raise GameError("当前没有小游戏")
        if actor_user_id not in {0, session.host_user_id}:
            raise PermissionError("只有主持人或管理员能结束小游戏")
        if session.game_type == "story_chain":
            return await self.finish_story(group_id, actor_user_id, now=now)
        if session.game_type == "quote_quiz":
            await self.reveal_quote(group_id, session.id, now=now)
            completed = await self._repository.get_game_session(group_id, session.id)
            assert completed is not None
            await self._core.cancel_jobs_by_prefix(group_id, f"game-reveal:{group_id}:{session.id}", now=now)
            return completed
        raise GameError("不支持的小游戏")

    async def cancel_current(
        self, group_id: int, actor_user_id: int, *, now: float | None = None
    ) -> GameSession:
        timestamp = time.time() if now is None else now
        session = await self._repository.current_game(group_id)
        if session is None:
            raise GameError("当前没有小游戏")
        if actor_user_id not in {0, session.host_user_id}:
            raise PermissionError("只有主持人或管理员能取消小游戏")
        cancelled = await self._repository.update_game_session(
            group_id, session.id, status="cancelled", deadline=None, now=timestamp
        )
        await self._core.cancel_jobs_by_prefix(
            group_id, f"game-reveal:{group_id}:{session.id}", now=timestamp
        )
        await self._core.cancel_jobs_by_prefix(
            group_id, f"game-timeout:{group_id}:{session.id}", now=timestamp
        )
        await self._audit.record(
            group_id,
            actor_user_id,
            "game.cancelled",
            object_type="game",
            object_id=session.id,
            now=timestamp,
        )
        return cancelled

    async def latest_story(self, group_id: int) -> GameSession | None:
        return await self._repository.latest_game(group_id, game_type="story_chain", statuses=("completed",))

    async def save_story_summary(
        self, group_id: int, session_id: str, summary: str, *, now: float | None = None
    ) -> GameSession:
        session = await self._repository.get_game_session(group_id, session_id)
        if session is None or session.game_type != "story_chain" or session.status != "completed":
            raise GameError("没有可整理的已完成故事")
        state = dict(session.state)
        state["summary"] = " ".join((summary or "").split()).strip()[:2000]
        return await self._repository.update_game_session(group_id, session_id, state=state, now=now)

    async def status(self, group_id: int) -> tuple[GameSession | None, list[GamePlayer]]:
        session = await self._repository.current_game(group_id)
        if session is None:
            return None, []
        return session, await self._repository.list_game_players(group_id, session.id)

    async def export_user_data(self, group_id: int, user_id: int) -> list[dict[str, Any]]:
        return await self._repository.export_user_games(group_id, user_id)

    async def clear_user_data(self, group_id: int, user_id: int) -> None:
        await self._repository.clear_user_games(group_id, user_id)
