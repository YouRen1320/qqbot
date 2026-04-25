"""Genshin quiz group game: curated bank plus a DB-driven group race.

The question bank ships with the repository; every fact carries a source URL that
``scripts/genshin_quiz_bank_lint.py --live`` verifies. Gameplay state lives in
``genshin_quiz_sessions`` (a state machine driven by ``next_action``/``next_action_at``)
so restarts resume without resending anything. Models never decide scores.
"""

from __future__ import annotations

import json
import random
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .config import get_community_settings
from .extended_repository import ExtendedCommunityRepository
from .models import CardSection, CommunityCard

_BANK_FILE = Path(__file__).with_name("genshin_quiz_bank.json")
_QUOTE_BANK_FILE = Path(__file__).with_name("quote_bank.json")
_EMOJI_BANK_FILE = Path(__file__).with_name("emoji_bank.json")
_CATEGORY_LABELS = {"character": "角色", "map": "地图", "world": "世界观", "item": "物品", "quest": "剧情", "台词": "台词", "emoji": "表情"}
_OPTION_KEYS = "ABCD"
_MAX_ASK_TRIES = 3


@dataclass(frozen=True)
class QuizQuestion:
    id: str
    category: str
    difficulty: int
    spoiler: bool
    question: str
    options: tuple[str, str, str, str]
    answer: str
    explanation: str
    version_note: str
    source_url: str = ""


@dataclass(frozen=True)
class QuizBank:
    version: str
    questions: tuple[QuizQuestion, ...]

    def question_by_id(self, question_id: str) -> QuizQuestion | None:
        for item in self.questions:
            if item.id == question_id:
                return item
        return None


def load_bank(path: Path | None = None) -> QuizBank:
    """Parse and strictly validate the bank; ambiguous questions must not ship."""
    source = path or _BANK_FILE
    payload = json.loads(source.read_text(encoding="utf-8"))
    version = str(payload.get("bank_version", "")).strip()
    if not version or len(version) > 40:
        raise ValueError("bank_version 缺失或过长")
    raw_questions = payload.get("questions")
    if not isinstance(raw_questions, list) or len(raw_questions) < 40:
        raise ValueError("题库至少需要 40 道题")
    questions: list[QuizQuestion] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(raw_questions):
        if not isinstance(item, dict):
            raise ValueError(f"题库第 {index + 1} 项不是对象")
        question_id = str(item.get("id", "")).strip()
        options_raw = item.get("options")
        answer = str(item.get("answer", "")).strip().upper()
        if question_id in seen_ids:
            raise ValueError(f"题目 ID 重复：{question_id}")
        seen_ids.add(question_id)
        if not question_id:
            raise ValueError(f"题库第 {index + 1} 项缺少 id")
        if item.get("category") not in _CATEGORY_LABELS:
            raise ValueError(f"题目 {question_id} 的分类非法")
        if item.get("difficulty") not in (1, 2, 3):
            raise ValueError(f"题目 {question_id} 的难度必须是 1-3")
        if not isinstance(item.get("spoiler"), bool):
            raise ValueError(f"题目 {question_id} 缺少剧透标记")
        if not isinstance(options_raw, list) or len(options_raw) != 4:
            raise ValueError(f"题目 {question_id} 必须有四个选项")
        options = tuple(str(option).strip() for option in options_raw)
        if len(set(options)) != 4 or any(not option for option in options):
            raise ValueError(f"题目 {question_id} 的选项重复或为空")
        if answer not in _OPTION_KEYS:
            raise ValueError(f"题目 {question_id} 的答案必须是 A-D")
        for field in ("question", "explanation", "source_url", "version_note"):
            if not str(item.get(field, "")).strip():
                raise ValueError(f"题目 {question_id} 缺少 {field}")
        questions.append(
            QuizQuestion(
                id=question_id,
                category=str(item["category"]),
                difficulty=int(item["difficulty"]),
                spoiler=bool(item["spoiler"]),
                question=str(item["question"]).strip(),
                options=options,  # type: ignore[arg-type]
                answer=answer,
                explanation=str(item["explanation"]).strip(),
                version_note=str(item["version_note"]).strip(),
            )
        )
    return QuizBank(version=version, questions=tuple(questions))


def load_emoji_bank(path: Path | None = None) -> QuizBank:
    """Parse the emoji riddle bank; answer links point to Bangumi character pages."""
    source = path or _EMOJI_BANK_FILE
    payload = json.loads(source.read_text(encoding="utf-8"))
    version = str(payload.get("bank_version", "")).strip()
    if not version or len(version) > 40:
        raise ValueError("bank_version 缺失或过长")
    raw_questions = payload.get("questions")
    if not isinstance(raw_questions, list) or len(raw_questions) < 30:
        raise ValueError("表情题库至少需要 30 道题")
    questions: list[QuizQuestion] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(raw_questions):
        if not isinstance(item, dict):
            raise ValueError(f"题库第 {index + 1} 项不是对象")
        question_id = str(item.get("id", "")).strip()
        options_raw = item.get("options")
        answer = str(item.get("answer", "")).strip().upper()
        if question_id in seen_ids:
            raise ValueError(f"题目 ID 重复：{question_id}")
        seen_ids.add(question_id)
        if item.get("category") != "emoji":
            raise ValueError(f"题目 {question_id} 的分类必须是 emoji")
        if item.get("difficulty") not in (1, 2, 3):
            raise ValueError(f"题目 {question_id} 的难度必须是 1-3")
        if not isinstance(options_raw, list) or len(options_raw) != 4:
            raise ValueError(f"题目 {question_id} 必须有四个选项")
        options = tuple(str(option).strip() for option in options_raw)
        if len(set(options)) != 4 or any(not option for option in options):
            raise ValueError(f"题目 {question_id} 的选项重复或为空")
        if answer not in "ABCD":
            raise ValueError(f"题目 {question_id} 的答案必须是 A-D")
        for field in ("question", "explanation", "source_url", "version_note"):
            if not str(item.get(field, "")).strip():
                raise ValueError(f"题目 {question_id} 缺少 {field}")
        questions.append(
            QuizQuestion(
                id=question_id,
                category="emoji",
                difficulty=int(item["difficulty"]),
                spoiler=False,
                question=str(item["question"]).strip(),
                options=options,
                answer=answer,
                explanation=str(item["explanation"]).strip(),
                version_note=str(item["version_note"]).strip(),
                source_url=str(item["source_url"]).strip(),
            )
        )
    return QuizBank(version=version, questions=tuple(questions))


def load_quote_bank(path: Path | None = None) -> QuizBank:
    """Parse and strictly validate the bank; ambiguous questions must not ship."""
    source = path or _QUOTE_BANK_FILE
    payload = json.loads(source.read_text(encoding="utf-8"))
    version = str(payload.get("bank_version", "")).strip()
    if not version or len(version) > 40:
        raise ValueError("bank_version 缺失或过长")
    raw_questions = payload.get("questions")
    if not isinstance(raw_questions, list) or len(raw_questions) < 30:
        raise ValueError("台词库至少需要 30 道题")
    questions: list[QuizQuestion] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(raw_questions):
        if not isinstance(item, dict):
            raise ValueError(f"题库第 {index + 1} 项不是对象")
        question_id = str(item.get("id", "")).strip()
        options_raw = item.get("options")
        answer = str(item.get("answer", "")).strip().upper()
        if question_id in seen_ids:
            raise ValueError(f"题目 ID 重复：{question_id}")
        seen_ids.add(question_id)
        if not question_id:
            raise ValueError(f"题库第 {index + 1} 项缺少 id")
        if item.get("category") not in _CATEGORY_LABELS:
            raise ValueError(f"题目 {question_id} 的分类非法")
        if item.get("difficulty") not in (1, 2, 3):
            raise ValueError(f"题目 {question_id} 的难度必须是 1-3")
        if not isinstance(item.get("spoiler"), bool):
            raise ValueError(f"题目 {question_id} 缺少剧透标记")
        if not isinstance(options_raw, list) or len(options_raw) != 4:
            raise ValueError(f"题目 {question_id} 必须有四个选项")
        options = tuple(str(option).strip() for option in options_raw)
        if len(set(options)) != 4 or any(not option for option in options):
            raise ValueError(f"题目 {question_id} 的选项重复或为空")
        if answer not in _OPTION_KEYS:
            raise ValueError(f"题目 {question_id} 的答案必须是 A-D")
        for field in ("question", "explanation", "source_url", "version_note"):
            if not str(item.get(field, "")).strip():
                raise ValueError(f"题目 {question_id} 缺少 {field}")
        questions.append(
            QuizQuestion(
                id=question_id,
                category=str(item["category"]),
                difficulty=int(item["difficulty"]),
                spoiler=bool(item["spoiler"]),
                question=str(item["question"]).strip(),
                options=options,  # type: ignore[arg-type]
                answer=answer,
                explanation=str(item["explanation"]).strip(),
                version_note=str(item["version_note"]).strip(),
            )
        )
    return QuizBank(version=version, questions=tuple(questions))


def question_payload(question: QuizQuestion) -> dict:
    """Persistable snapshot: the asked question is game truth, independent of the bank."""
    return {
        "id": question.id,
        "category": question.category,
        "difficulty": question.difficulty,
        "spoiler": question.spoiler,
        "question": question.question,
        "options": list(question.options),
        "answer": question.answer,
        "explanation": question.explanation,
    }


def render_question_text(payload: dict, *, round_no: int, total: int, round_seconds: int, header: str | None = None) -> str:
    if header == "quote":
        options = "   ".join(
            f"{key}. {text}" for key, text in zip(_OPTION_KEYS, payload.get("options", []), strict=True)
        )
        return (
            f"【台词猜角色】第 {round_no}/{total} 题\n"
            f"{payload.get('question', '')}\n"
            f"{options}\n"
            f"回复「答A/答B/答C/答D」抢答，每人每题一次机会，{round_seconds} 秒。"
        )
    stars = "★" * int(payload.get("difficulty", 1))
    spoiler_mark = "【剧透】" if payload.get("spoiler") else ""
    category = _CATEGORY_LABELS.get(str(payload.get("category")), "综合")
    options = "   ".join(
        f"{key}. {text}" for key, text in zip(_OPTION_KEYS, payload.get("options", []), strict=True)
    )
    return (
        f"【原神问答 · 抢答】第 {round_no}/{total} 题（{category} · {stars}）{spoiler_mark}\n"
        f"{payload.get('question', '')}\n"
        f"{options}\n"
        f"回复「答A/答B/答C/答D」抢答，每人每题一次机会，{round_seconds} 秒。"
    )


def render_emoji_question_text(payload: dict, *, round_no: int, total: int, round_seconds: int) -> str:
    options = "   ".join(
        f"{key}. {text}" for key, text in zip(_OPTION_KEYS, payload.get("options", []), strict=True)
    )
    return (
        f"【表情猜角色】第 {round_no}/{total} 题\n"
        f"{payload.get('question', '')}\n"
        f"{options}\n"
        f"回复「答A/答B/答C/答D」抢答，每人每题一次机会，{round_seconds} 秒。"
    )


def render_timeout_reveal_text(payload: dict) -> str:
    return (
        f"时间到！正确答案是 {payload.get('answer', '?')}。{payload.get('explanation', '')}"
    )


def render_winner_text(payload: dict, nick: str, score: int) -> str:
    return (
        f"答对了！{nick} +{score} 分。正确答案是 {payload.get('answer', '?')}。"
        f"{payload.get('explanation', '')}"
    )


def render_skip_text(round_no: int) -> str:
    return f"第 {round_no} 题投递失败，本题作废不计分，马上继续下一题。"


def render_settlement_text(action: dict, *, game: str = "genshin") -> str:
    standings = action.get("standings") or []
    total = int(action.get("total", 0) or 0)
    label = {"quote": "台词猜角色", "emoji": "表情猜角色"}.get(game, "原神问答")
    lines = [f"【{label} · 结算】本局共 {total} 题，参与 {len(standings)} 人"]
    medals = ("🥇", "🥈", "🥉")
    if not standings:
        lines.append("没有人参与作答，缘分未到。")
    for index, row in enumerate(standings[:10]):
        medal = medals[index] if index < len(medals) else f"{index + 1}."
        lines.append(f"{medal} {row['nick']} {row['score']} 分（答对 {row['correct']} 题）")
    lines.append("得分已计入本群累计榜，「原神排行」看总榜，「原神成绩」查个人战绩。")
    return "\n".join(lines)


class GenshinQuizService:
    """Deterministic group race over the curated bank; models play no role."""

    def __init__(self, repository: ExtendedCommunityRepository, audit, *, bank: QuizBank | None = None, game: str = "genshin"):
        self._repository = repository
        self._audit = audit
        self._bank = bank
        self._game = game
        self._quote_bank = None
        self._emoji_bank = None

    def bank(self, game: str = "genshin") -> QuizBank:
        if game == "quote":
            if self._quote_bank is None:
                self._quote_bank = load_quote_bank()
            return self._quote_bank
        if game == "emoji":
            if self._emoji_bank is None:
                self._emoji_bank = load_emoji_bank()
            return self._emoji_bank
        if self._bank is None:
            self._bank = load_bank()
        return self._bank

    # ---- member commands --------------------------------------------
    async def start(
        self, group_id: int, host_user_id: int, nick: str, *, include_spoiler: bool, now: float | None = None, game: str | None = None
    ) -> str:
        selected_game = self._game if game is None else game
        if selected_game not in {"genshin", "quote", "emoji"}:
            raise ValueError("未知抢答玩法。")
        settings = get_community_settings()
        timestamp = time.time() if now is None else now
        existing = await self._repository.get_quiz_session(group_id)
        if existing is not None and existing.status == "running":
            raise ValueError("本群已经有进行中的抢答，等它结算吧。")
        if (
            existing is not None
            and existing.completed_at is not None
            and timestamp - existing.completed_at < settings.genshin_quiz_cooldown_seconds
        ):
            remaining = int(settings.genshin_quiz_cooldown_seconds - (timestamp - existing.completed_at))
            minutes = max(1, (remaining + 59) // 60)
            raise ValueError(f"抢答冷却中，约 {minutes} 分钟后再来。")
        total = settings.genshin_quiz_questions_per_game
        if len(self.bank(selected_game).questions) < total:
            raise ValueError("题库题量不足，请联系管理员检查题库文件。")
        await self._repository.write_quiz_session(
            group_id,
            host_user_id=host_user_id,
            status="running",
            include_spoiler=include_spoiler,
            total_questions=total,
            round_no=0,
            next_action="ask",
            next_action_at=timestamp + 1,
            # One durable identity per game separates receipts and retries across games.
            state={"game": selected_game, "game_id": uuid.uuid4().hex, "used_ids": [], "current": None,
                   "scores": {}, "correct": {}, "participants": {}, "last_correct": {}},
            cooldown_seconds=settings.genshin_quiz_cooldown_seconds,
            now=timestamp,
        )
        await self._audit.record(
            group_id,
            host_user_id,
            "quiz.started",
            object_type="genshin_quiz",
            object_id=str(group_id),
            details={"include_spoiler": include_spoiler, "total": total, "game": selected_game},
            now=timestamp,
        )
        if selected_game == "quote":
            return (f"【台词猜角色】{nick} 发起，共 {total} 题，每题 {settings.genshin_quiz_round_seconds} 秒，"
                    f"答对 +{settings.genshin_quiz_score_per_correct} 分。第一题马上来～")
        if selected_game == "emoji":
            return (f"【表情猜角色】{nick} 发起，共 {total} 题，每题 {settings.genshin_quiz_round_seconds} 秒，"
                    f"答对 +{settings.genshin_quiz_score_per_correct} 分。第一题马上来～")
        return f"【原神问答 · 群抢答】{nick} 发起，共 {total} 题，每题 {settings.genshin_quiz_round_seconds} 秒，答对 +{settings.genshin_quiz_score_per_correct} 分。第一题马上来～"

    async def answer(
        self, group_id: int, user_id: int, nick: str, picked: str, *, now: float | None = None
    ) -> tuple[str, str]:
        settings = get_community_settings()
        timestamp = time.time() if now is None else now
        outcome = await self._repository.judge_quiz_answer(
            group_id,
            user_id,
            nick,
            picked,
            score_per_correct=settings.genshin_quiz_score_per_correct,
            gap_seconds=settings.genshin_quiz_reveal_gap_seconds,
            now=timestamp,
        )
        kind = outcome["kind"]
        if kind == "correct":
            return "correct", render_winner_text(
                outcome["question"], nick, settings.genshin_quiz_score_per_correct
            )
        if kind == "wrong":
            return "wrong", "没答对，这题你已用过机会，其他人还有机会！"
        if kind == "duplicate":
            return "duplicate", "这题你已经答过了。"
        if kind == "missed":
            return "missed", "手慢了，这题已经有主人啦。"
        if kind == "late":
            return "late", "这题已经结束，等下一题吧。"
        if kind == "not_live":
            return "not_live", "题目还没正式开始，稍等。"
        if kind == "no_round":
            return "no_round", "当前没有进行中的题目。"
        return "no_game", "当前没有进行中的原神问答，发送「原神抢答」开局。"

    async def finish_game(self, group_id: int, actor_user_id: int, *, is_admin: bool, now: float | None = None) -> str:
        timestamp = time.time() if now is None else now
        session = await self._repository.get_quiz_session(group_id)
        if session is None or session.status != "running":
            raise ValueError("当前没有进行中的原神问答。")
        if actor_user_id != session.host_user_id and not is_admin:
            raise PermissionError("只有发起者或管理员能提前结束原神问答。")
        action = await self._repository.settle_quiz_session(
            group_id, reason="early", only_when_due=False, now=timestamp,
            game_id=str(session.state["game_id"]),
        )
        if action is None:
            raise ValueError("当前没有进行中的原神问答。")
        await self._audit.record(
            group_id,
            actor_user_id,
            "quiz.settled",
            object_type="genshin_quiz",
            object_id=str(group_id),
            details={"reason": "early"},
            now=timestamp,
        )
        return render_settlement_text(action, game=str(session.state.get("game", "genshin")))

    async def ranking(self, group_id: int, *, limit: int = 10) -> CommunityCard:
        rows = await self._repository.list_quiz_ranking(group_id, limit=limit)
        lines = tuple(
            f"{index + 1}. {row.user_id} — {row.score} 分 / 答对 {row.correct_count} / {row.games_played} 局"
            for index, row in enumerate(rows)
        )
        return CommunityCard(
            title="原神问答 · 本群累计榜",
            sections=(CardSection("排名", lines or ("还没有人上榜，先来一局！",)),),
            footer="按累计得分排名，同分先答对者靠前。",
        )

    async def user_score(self, group_id: int, user_id: int) -> CommunityCard:
        score = await self._repository.get_quiz_score(group_id, user_id)
        rank = await self._repository.quiz_rank_position(group_id, user_id)
        if score is None:
            return CommunityCard(
                title="原神问答 · 我的成绩",
                sections=(CardSection("战绩", ("还没有参与过原神问答，发送「原神抢答」开局！",)),),
                footer="成绩按群独立记录。",
            )
        return CommunityCard(
            title="原神问答 · 我的成绩",
            sections=(
                CardSection(
                    "战绩",
                    (
                        f"累计得分：{score.score}",
                        f"累计答对：{score.correct_count} 题",
                        f"参与局数：{score.games_played}",
                        f"本群排名：第 {rank} 名" if rank else "本群排名：未上榜",
                    ),
                ),
            ),
            footer="按累计得分排名，同分先答对者靠前。",
        )

    # ---- pacer driving (called by the runtime tick loop) -------------
    async def collect_due(self, *, now: float, limit: int = 20) -> list[int]:
        sessions = await self._repository.due_quiz_sessions(now, limit=limit)
        return [session.group_id for session in sessions]

    def pick_question(self, group_id: int, state: dict, *, include_spoiler: bool, game: str = "genshin") -> QuizQuestion | None:
        """Deterministic pick so crash-recovery re-stages the same question."""
        bank = self.bank(game)
        used = {str(item) for item in state.get("used_ids") or []}
        eligible = [
            item
            for item in bank.questions
            if item.id not in used and (include_spoiler or not item.spoiler)
        ]
        if not eligible:
            eligible = [item for item in bank.questions if include_spoiler or not item.spoiler]
        if not eligible:
            return None
        seed = f"genshin-quiz:{game}:{group_id}:{state['game_id']}:{len(state.get('used_ids') or [])}:{bank.version}"
        return random.Random(seed).choice(eligible)

    async def tick(self, group_id: int, *, now: float) -> dict | None:
        """Advance one due session step and return the message to deliver."""
        settings = get_community_settings()
        session = await self._repository.get_quiz_session(group_id)
        if session is None or session.status != "running":
            return None
        game_id = str(session.state["game_id"])
        if session.next_action == "ask":
            staged_question = None
            current = session.state.get("current")
            round_consumed = isinstance(current, dict) and bool(current) and current.get("delivered") and current.get("revealed")
            if current is None or round_consumed:
                picked = self.pick_question(
                    group_id,
                    session.state,
                    include_spoiler=session.include_spoiler,
                    game=str(session.state.get("game", "genshin")),
                )
                if picked is None:
                    return None
                staged_question = question_payload(picked)
            staged = await self._repository.stage_quiz_question(
                group_id,
                staged_question,
                gap_seconds=settings.genshin_quiz_reveal_gap_seconds,
                max_tries=_MAX_ASK_TRIES,
                now=now,
                game_id=game_id,
            )
            if staged["kind"] == "ask":
                session_game = str(session.state.get("game", "genshin"))
                header = session_game if session_game in {"quote", "emoji"} else None
                return {
                    "kind": "ask",
                    "game_id": game_id,
                    "round_no": staged["round_no"],
                    "text": (
                        render_emoji_question_text(
                            staged["question"],
                            round_no=staged["round_no"],
                            total=session.total_questions,
                            round_seconds=settings.genshin_quiz_round_seconds,
                        )
                        if header == "emoji"
                        else render_question_text(
                            staged["question"],
                            round_no=staged["round_no"],
                            total=session.total_questions,
                            round_seconds=settings.genshin_quiz_round_seconds,
                            header=header,
                        )
                    ),
                    "delivery_key": f"genshin-quiz:ask:{group_id}:{game_id}:{staged['round_no']}",
                }
            if staged["kind"] == "void":
                return {
                    "kind": "skip",
                    "game_id": game_id,
                    "round_no": staged["round_no"],
                    "text": render_skip_text(staged["round_no"]),
                    "delivery_key": f"genshin-quiz:void:{group_id}:{game_id}:{staged['round_no']}",
                }
            return None
        if session.next_action == "reveal":
            revealed = await self._repository.advance_quiz_reveal(
                group_id, gap_seconds=settings.genshin_quiz_reveal_gap_seconds, now=now,
                game_id=game_id,
            )
            if revealed is None:
                return None
            return {
                "kind": "reveal",
                "game_id": game_id,
                "round_no": revealed["round_no"],
                "text": render_timeout_reveal_text(revealed["question"]),
                "delivery_key": f"genshin-quiz:reveal:{group_id}:{game_id}:{revealed['round_no']}",
            }
        if session.next_action == "settle":
            settled = await self._repository.settle_quiz_session(
                group_id, reason="normal", only_when_due=True, now=now, game_id=game_id,
            )
            if settled is None:
                return None
            await self._audit.record(
                group_id,
                0,
                "quiz.settled",
                object_type="genshin_quiz",
                object_id=str(group_id),
                details={"reason": "normal"},
                now=now,
            )
            return {
                "kind": "settle",
                "game_id": game_id,
                "text": render_settlement_text(settled, game=str(session.state.get("game", "genshin"))),
                "delivery_key": f"genshin-quiz:settle:{group_id}:{game_id}",
            }
        return None

    async def report_delivery(self, group_id: int, action: dict, outcome: str, *, now: float) -> dict | None:
        """Apply the send result of a pacer action; returns a follow-up notice if any."""
        if action.get("kind") != "ask":
            return None
        settings = get_community_settings()
        result = await self._repository.confirm_quiz_delivery(
            group_id,
            int(action["round_no"]),
            outcome=outcome,
            round_seconds=settings.genshin_quiz_round_seconds,
            gap_seconds=settings.genshin_quiz_reveal_gap_seconds,
            max_tries=_MAX_ASK_TRIES,
            now=now,
            game_id=str(action["game_id"]),
        )
        if result is not None and result.get("kind") == "void":
            return {
                "kind": "skip",
                "game_id": str(action["game_id"]),
                "round_no": result["round_no"],
                "text": render_skip_text(result["round_no"]),
                "delivery_key": f"genshin-quiz:void:{group_id}:{action['game_id']}:{result['round_no']}",
            }
        return result

    # ---- privacy ------------------------------------------------------
    async def export_user_data(self, group_id: int, user_id: int) -> dict:
        return await self._repository.export_user_quiz(group_id, user_id)

    async def clear_user_data(self, group_id: int, user_id: int) -> None:
        await self._repository.clear_user_quiz(group_id, user_id)
