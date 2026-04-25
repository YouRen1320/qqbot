"""原神问答：题库校验、抢答判定、状态机、并发、隔离与投递失败测试。"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from qqbot_app.community.audit import AuditService
from qqbot_app.community.commands import parse_community_command
from qqbot_app.community.extended_repository import ExtendedCommunityRepository
from qqbot_app.community.genshin_quiz import GenshinQuizService, load_bank
from qqbot_app.community.migrations import run_migrations
from qqbot_app.community.repository import CommunityRepository
from qqbot_app.plugin import db
from qqbot_app.plugin.community_extended_plugin import _feature_enabled

T0 = 1_792_000_000.0


@asynccontextmanager
async def quiz_database(tmp_path: Path):
    original_db = db._db
    original_path = db.DB_PATH
    original_persist = db._PERSIST_HISTORY
    original_lock = db._write_lock
    if original_db is not None:
        await db.close()
    db.DB_PATH = str(tmp_path / "genshin-quiz.db")
    db._PERSIST_HISTORY = False
    # pytest-asyncio gives each test a fresh loop; rebuild the module-level write
    # lock inside this loop so concurrent transactions do not hit a stale binding.
    db._write_lock = asyncio.Lock()
    try:
        await db.init()
        await run_migrations(now=T0)
        yield
    finally:
        await db.close()
        db._db = original_db
        db.DB_PATH = original_path
        db._PERSIST_HISTORY = original_persist
        db._write_lock = original_lock


def make_service() -> GenshinQuizService:
    core = CommunityRepository()
    return GenshinQuizService(
        ExtendedCommunityRepository(), AuditService(core), bank=load_bank()
    )


async def current_answer(group_id: int) -> str:
    session = await ExtendedCommunityRepository().get_quiz_session(group_id)
    assert session is not None and session.state.get("current")
    return str(session.state["current"]["answer"])


def bank_with(tmp_path: Path, **overrides) -> Path:
    base = json.loads((Path(__file__).parents[1] / "src/qqbot_app/community/genshin_quiz_bank.json").read_text())  # noqa: E501
    base.update(overrides)
    path = tmp_path / "bank.json"
    path.write_text(json.dumps(base, ensure_ascii=False), encoding="utf-8")
    return path


def test_builtin_bank_is_structurally_sound():
    bank = load_bank()
    assert bank.version
    assert len(bank.questions) >= 40
    ids = [q.id for q in bank.questions]
    assert len(ids) == len(set(ids))
    categories = {q.category for q in bank.questions}
    assert categories == {"character", "map", "world", "item", "quest"}
    spoilers = sum(1 for q in bank.questions if q.spoiler)
    assert 0 < spoilers < len(bank.questions)


def test_bank_validation_rejects_bad_data(tmp_path):
    good = json.loads(
        (Path(__file__).parents[1] / "src/qqbot_app/community/genshin_quiz_bank.json").read_text()
    )

    def broken(mutate):
        payload = json.loads(json.dumps(good))
        mutate(payload)
        path = tmp_path / "broken.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        with pytest.raises(ValueError):
            load_bank(path)

    broken(lambda p: p["questions"].__setitem__(0, {**p["questions"][0], "id": p["questions"][1]["id"]}))
    broken(lambda p: p["questions"][0].__setitem__("answer", "E"))
    broken(lambda p: p["questions"][0].__setitem__("options", ["A", "A", "B", "C"]))
    broken(lambda p: p["questions"][0].__setitem__("spoiler", "yes"))
    broken(lambda p: p["questions"][0].__setitem__("source_url", ""))
    broken(lambda p: p.__setitem__("questions", p["questions"][:10]))


def test_parse_genshin_quiz_triggers():
    for text, action in (
        ("原神抢答", "start"),
        ("原神问答", "start"),
        ("/原神抢答", "start"),
        ("原神抢答 剧透", "start"),
        ("原神问答 结束", "finish"),
        ("原神排行", "ranking"),
        ("原神成绩", "score"),
    ):
        command = parse_community_command(text)
        assert command is not None and command.namespace == "genshin_quiz", text
        assert command.action == action, text
    answer = parse_community_command("答A")
    assert answer is not None and answer.action == "answer" and answer.args == {"choice": "A"}
    spaced = parse_community_command("答 B")
    assert spaced is not None and spaced.args == {"choice": "B"}
    for noise in ("答对了", "答案是A", "回答 B", "原神问答们", "答题", "今日老婆"):
        command = parse_community_command(noise)
        assert not (command and command.namespace == "genshin_quiz"), noise


def test_genshin_quiz_feature_gate(monkeypatch):
    from dataclasses import replace

    from qqbot_app.plugin import community_extended_plugin as module

    base = module._SETTINGS
    monkeypatch.setattr(
        module,
        "_SETTINGS",
        replace(base, features=replace(base.features, enabled=True, genshin_quiz=True)),
    )
    assert _feature_enabled("genshin_quiz")
    monkeypatch.setattr(
        module,
        "_SETTINGS",
        replace(base, features=replace(base.features, enabled=True, genshin_quiz=False)),
    )
    assert not _feature_enabled("genshin_quiz")


@pytest.mark.asyncio
async def test_full_game_flow_with_correct_and_wrong_answers(tmp_path):
    async with quiz_database(tmp_path):
        service = make_service()
        intro = await service.start(10001, 20001, "阿岳", include_spoiler=False, now=T0)
        assert "群抢答" in intro

        ask1 = await service.tick(10001, now=T0 + 2)
        assert ask1 is not None and ask1["kind"] == "ask"
        assert "第 1/10 题" in ask1["text"]
        await service.report_delivery(10001, ask1, "sent", now=T0 + 2)

        answer = await current_answer(10001)
        # 答错：失去本题资格，他人可继续
        wrong_kind, wrong_text = await service.answer(10001, 20002, "小美", "A" if answer != "A" else "B", now=T0 + 5)
        assert wrong_kind == "wrong"
        # 同一人重复作答
        dup_kind, _ = await service.answer(10001, 20002, "小美", answer, now=T0 + 6)
        assert dup_kind == "duplicate"
        # 第二人答对
        ok_kind, ok_text = await service.answer(10001, 20003, "路人", answer, now=T0 + 8)
        assert ok_kind == "correct" and "+2 分" in ok_text
        # 胜者产生后，第三人再来 → missed
        missed_kind, _ = await service.answer(10001, 20004, "路人乙", answer, now=T0 + 9)
        assert missed_kind == "missed"

        session = await ExtendedCommunityRepository().get_quiz_session(10001)
        assert session.state["scores"] == {"20003": 2}
        assert session.state["current"]["revealed"]
        # 下一题由状态机在间隔后给出
        assert session.next_action == "ask"
        nxt = await service.tick(10001, now=T0 + 8 + 5)
        assert nxt is not None and nxt["kind"] == "ask" and "第 2/10 题" in nxt["text"]

        # 提前结束（发起者本人）
        settlement = await service.finish_game(10001, 20001, is_admin=False, now=T0 + 20)
        assert "结算" in settlement
        scores = await ExtendedCommunityRepository().list_quiz_ranking(10001)
        # 答对者 +2；答错者也计入参与（0 分）
        assert scores[0].user_id == 20003 and scores[0].score == 2 and scores[0].games_played == 1
        assert len(scores) == 2 and scores[1].user_id == 20002 and scores[1].score == 0
        # 结算后再答题
        late_kind, _ = await service.answer(10001, 20005, "新人", answer, now=T0 + 21)
        assert late_kind == "no_game"


@pytest.mark.asyncio
async def test_timeout_reveal_and_full_game_drains_without_repeats(tmp_path):
    async with quiz_database(tmp_path):
        service = make_service()
        repo = ExtendedCommunityRepository()
        await service.start(10001, 20001, "阿岳", include_spoiler=False, now=T0)
        asked_ids: list[str] = []
        now = T0
        for _ in range(40):
            action = await service.tick(10001, now=now)
            if action is None:
                now += 1
                continue
            if action["kind"] == "ask":
                asked_ids.append(str((await repo.get_quiz_session(10001)).state["current"]["id"]))
                await service.report_delivery(10001, action, "sent", now=now)
                now += 26  # 超过 25 秒题时
            elif action["kind"] == "reveal":
                now += 6  # 越过 5 秒间隔
            elif action["kind"] == "settle":
                break
        else:
            pytest.fail("game did not settle")
        assert len(asked_ids) == 10
        assert len(set(asked_ids)) == 10
        session = await repo.get_quiz_session(10001)
        assert session.status == "completed" and session.state["settled"]


@pytest.mark.asyncio
async def test_concurrent_correct_answers_have_single_winner(tmp_path):
    async with quiz_database(tmp_path):
        service = make_service()
        await service.start(10001, 20001, "阿岳", include_spoiler=False, now=T0)
        ask = await service.tick(10001, now=T0 + 2)
        assert ask is not None
        await service.report_delivery(10001, ask, "sent", now=T0 + 2)
        answer = await current_answer(10001)

        results = await asyncio.gather(
            *[
                service.answer(10001, user_id, f"玩家{user_id}", answer, now=T0 + 5)
                for user_id in (30001, 30002, 30003, 30004)
            ]
        )
        kinds = [kind for kind, _ in results]
        assert kinds.count("correct") == 1
        assert kinds.count("missed") == 3
        session = await ExtendedCommunityRepository().get_quiz_session(10001)
        assert session.state["scores"] == {str(30001 + kinds.index("correct")): 2}


@pytest.mark.asyncio
async def test_groups_are_isolated(tmp_path):
    async with quiz_database(tmp_path):
        service = make_service()
        await service.start(10001, 20001, "阿岳", include_spoiler=False, now=T0)
        await service.start(10002, 20001, "阿岳", include_spoiler=False, now=T0)
        ask_a = await service.tick(10001, now=T0 + 2)
        ask_b = await service.tick(10002, now=T0 + 2)
        assert ask_a is not None and ask_b is not None
        await service.report_delivery(10001, ask_a, "sent", now=T0 + 2)
        await service.report_delivery(10002, ask_b, "sent", now=T0 + 2)
        answer_a, answer_b = await current_answer(10001), await current_answer(10002)
        kind_a, _ = await service.answer(10001, 30001, "甲", answer_a, now=T0 + 5)
        assert kind_a == "correct"
        # B 群不受影响：同一位用户在 B 群答同一题号依然有效
        kind_b, _ = await service.answer(10002, 30001, "甲", answer_b, now=T0 + 5)
        assert kind_b == "correct"
        await ExtendedCommunityRepository().settle_quiz_session(10001, reason="normal", only_when_due=False, now=T0 + 30)
        await ExtendedCommunityRepository().settle_quiz_session(10002, reason="normal", only_when_due=False, now=T0 + 30)
        rank_a = await ExtendedCommunityRepository().list_quiz_ranking(10001)
        rank_b = await ExtendedCommunityRepository().list_quiz_ranking(10002)
        assert [row.score for row in rank_a] == [2]
        assert [row.score for row in rank_b] == [2]


@pytest.mark.asyncio
async def test_start_cooldown_and_running_guard(tmp_path):
    async with quiz_database(tmp_path):
        service = make_service()
        await service.start(10001, 20001, "阿岳", include_spoiler=False, now=T0)
        with pytest.raises(ValueError, match="进行中"):
            await service.start(10001, 20002, "小美", include_spoiler=False, now=T0 + 5)
        await service.finish_game(10001, 20001, is_admin=False, now=T0 + 10)
        with pytest.raises(ValueError, match="冷却中"):
            await service.start(10001, 20002, "小美", include_spoiler=False, now=T0 + 60)
        intro = await service.start(10001, 20002, "小美", include_spoiler=False, now=T0 + 611)
        assert "群抢答" in intro


@pytest.mark.asyncio
async def test_finish_requires_host_or_admin(tmp_path):
    async with quiz_database(tmp_path):
        service = make_service()
        await service.start(10001, 20001, "阿岳", include_spoiler=False, now=T0)
        with pytest.raises(PermissionError):
            await service.finish_game(10001, 29999, is_admin=False, now=T0 + 3)
        text = await service.finish_game(10001, 29999, is_admin=True, now=T0 + 4)
        assert "结算" in text


@pytest.mark.asyncio
async def test_settlement_is_idempotent_across_restarts(tmp_path):
    async with quiz_database(tmp_path):
        service = make_service()
        repo = ExtendedCommunityRepository()
        await service.start(10001, 20001, "阿岳", include_spoiler=False, now=T0)
        ask = await service.tick(10001, now=T0 + 2)
        assert ask is not None
        await service.report_delivery(10001, ask, "sent", now=T0 + 2)
        answer = await current_answer(10001)
        await service.answer(10001, 30001, "甲", answer, now=T0 + 5)
        # 直接触发结算路径（等价于自然打完），再重复触发应无增量
        first = await repo.settle_quiz_session(10001, reason="normal", only_when_due=False, now=T0 + 30)
        second = await repo.settle_quiz_session(10001, reason="normal", only_when_due=False, now=T0 + 31)
        assert first is not None and second is None
        rows = await repo.list_quiz_ranking(10001)
        assert len(rows) == 1 and rows[0].score == 2 and rows[0].games_played == 1
        # 重启 = 新服务实例：状态机从数据库继续，不再重复发奖或发题
        restarted = make_service()
        assert await restarted.tick(10001, now=T0 + 40) is None


@pytest.mark.asyncio
async def test_uncertain_question_delivery_voids_round_without_timer(tmp_path):
    async with quiz_database(tmp_path):
        service = make_service()
        repo = ExtendedCommunityRepository()
        await service.start(10001, 20001, "阿岳", include_spoiler=False, now=T0)
        ask = await service.tick(10001, now=T0 + 2)
        assert ask is not None and ask["kind"] == "ask"
        notice = await service.report_delivery(10001, ask, "uncertain", now=T0 + 3)
        assert notice is not None and notice["kind"] == "skip" and "作废" in notice["text"]
        session = await repo.get_quiz_session(10001)
        assert session.state["current"] is None
        assert session.next_action == "ask" and session.state["voided_rounds"] == [1]
        # 作废题的分数与计时都不存在；下一题照常
        nxt = await service.tick(10001, now=T0 + 3 + 5)
        assert nxt is not None and nxt["kind"] == "ask" and nxt["round_no"] == 2
        # 已 stage 未送达的题目不可作答
        kind, _ = await service.answer(10001, 30001, "甲", "A", now=T0 + 10)
        assert kind == "not_live"


@pytest.mark.asyncio
async def test_failed_delivery_retries_then_voids_after_bound(tmp_path):
    async with quiz_database(tmp_path):
        service = make_service()
        repo = ExtendedCommunityRepository()
        await service.start(10001, 20001, "阿岳", include_spoiler=False, now=T0)
        now = T0
        skips = 0
        asks = 0
        for _ in range(12):
            action = await service.tick(10001, now=now)
            if action is None:
                now += 1
                continue
            if action["kind"] == "ask":
                asks += 1
                notice = await service.report_delivery(10001, action, "failed", now=now)
                if notice is not None:
                    skips += 1
                    break
                now += 2
            else:  # pragma: no cover - defensive
                break
        assert asks == 3 and skips == 1  # 三次失败后有界作废
        session = await repo.get_quiz_session(10001)
        assert session.state["current"] is None


@pytest.mark.asyncio
async def test_spoiler_questions_excluded_by_default(tmp_path):
    async with quiz_database(tmp_path):
        service = make_service()
        repo = ExtendedCommunityRepository()
        for group_id, spoiler in ((10001, False), (10002, True)):
            await service.start(group_id, 20001, "阿岳", include_spoiler=spoiler, now=T0)
            action = await service.tick(group_id, now=T0 + 2)
            assert action is not None
            await service.report_delivery(group_id, action, "sent", now=T0 + 2)
            session = await repo.get_quiz_session(group_id)
            assert session.state["current"] is not None
        spoilers = {q.id for q in load_bank().questions if q.spoiler}
        normal = (await repo.get_quiz_session(10001)).state["current"]["id"]
        assert normal not in spoilers


@pytest.mark.asyncio
async def test_privacy_export_and_clear(tmp_path):
    async with quiz_database(tmp_path):
        service = make_service()
        repo = ExtendedCommunityRepository()
        await service.start(10001, 20001, "阿岳", include_spoiler=False, now=T0)
        ask = await service.tick(10001, now=T0 + 2)
        assert ask is not None
        await service.report_delivery(10001, ask, "sent", now=T0 + 2)
        answer = await current_answer(10001)
        await service.answer(10001, 30001, "甲", answer, now=T0 + 5)
        await repo.settle_quiz_session(10001, reason="normal", only_when_due=False, now=T0 + 30)
        exported = await service.export_user_data(10001, 30001)
        assert exported["score"]["score"] == 2 and len(exported["answers"]) == 1
        await service.clear_user_data(10001, 30001)
        cleared = await service.export_user_data(10001, 30001)
        assert cleared["answers"] == [] and cleared["score"] is None


@pytest.mark.asyncio
async def test_second_game_has_fresh_delivery_keys_and_answer_attempts(tmp_path):
    async with quiz_database(tmp_path):
        service = make_service()
        repo = ExtendedCommunityRepository()
        keys = []
        for started in (T0, T0 + 700):
            await service.start(10001, 20001, "阿岳", include_spoiler=False, now=started)
            ask = await service.tick(10001, now=started + 2)
            assert ask is not None
            keys.append(ask["delivery_key"])
            await service.report_delivery(10001, ask, "sent", now=started + 2)
            kind, _ = await service.answer(10001, 30001, "甲", await current_answer(10001), now=started + 5)
            assert kind == "correct"
            await service.finish_game(10001, 20001, is_admin=False, now=started + 10)
        assert keys[0] != keys[1]
        score = await repo.get_quiz_score(10001, 30001)
        assert score.score == 4 and score.games_played == 2


@pytest.mark.asyncio
async def test_concurrent_starts_preserve_one_host(tmp_path):
    async with quiz_database(tmp_path):
        service = make_service()
        hosts = (20001, 20002, 20003, 20004)
        results = await asyncio.gather(*(
            service.start(10001, host, str(host), include_spoiler=False, now=T0)
            for host in hosts
        ), return_exceptions=True)
        assert sum(isinstance(value, str) for value in results) == 1
        assert sum(isinstance(value, ValueError) for value in results) == 3
        winner = next(host for host, result in zip(hosts, results, strict=True) if isinstance(result, str))
        assert (await ExtendedCommunityRepository().get_quiz_session(10001)).host_user_id == winner


@pytest.mark.asyncio
@pytest.mark.parametrize("completed", (False, True))
async def test_privacy_clear_removes_session_snapshots_and_does_not_restore_scores(tmp_path, completed):
    async with quiz_database(tmp_path):
        service = make_service()
        repo = ExtendedCommunityRepository()
        await service.start(10001, 20001, "阿岳", include_spoiler=False, now=T0)
        ask = await service.tick(10001, now=T0 + 2)
        await service.report_delivery(10001, ask, "sent", now=T0 + 2)
        await service.answer(10001, 30001, "待删除昵称", await current_answer(10001), now=T0 + 5)
        if completed:
            await service.finish_game(10001, 20001, is_admin=False, now=T0 + 10)
        await service.clear_user_data(10001, 30001)
        session = await repo.get_quiz_session(10001)
        snapshot = json.dumps(session.state, ensure_ascii=False)
        assert "待删除昵称" not in snapshot
        for field in ("scores", "correct", "participants", "last_correct"):
            assert "30001" not in session.state[field]
        assert session.state["current"]["winner"] != 30001
        assert all(row["user_id"] != 30001 for row in session.state.get("settlement", []))
        if not completed:
            await service.finish_game(10001, 20001, is_admin=False, now=T0 + 15)
        assert await repo.get_quiz_score(10001, 30001) is None
        assert (await service.export_user_data(10001, 30001))["answers"] == []


@pytest.mark.asyncio
async def test_quiz_pacer_respects_feature_switches(monkeypatch):
    from dataclasses import replace

    from qqbot_app.community import runtime

    base = runtime.get_community_settings()

    async def forbidden_collect(**kwargs):
        raise AssertionError("Disabled quiz must not inspect or advance sessions")

    monkeypatch.setattr(runtime._genshin_quiz, "collect_due", forbidden_collect)
    for enabled, quiz in ((True, False), (False, True)):
        settings = replace(base, features=replace(base.features, enabled=enabled, genshin_quiz=quiz))
        monkeypatch.setattr(runtime, "get_community_settings", lambda settings=settings: settings)
        assert await runtime.run_quiz_tick(object(), now=T0) == 0
        assert await runtime.start_quiz_pacer(object()) is False


@pytest.mark.asyncio
async def test_equal_scores_rank_by_actual_correct_answer_time(tmp_path):
    async with quiz_database(tmp_path):
        service = make_service()
        repo = ExtendedCommunityRepository()
        await service.start(10001, 20001, "阿岳", include_spoiler=False, now=T0)
        for user_id, asked, answered in ((30002, T0 + 2, T0 + 5), (30001, T0 + 11, T0 + 13)):
            ask = await service.tick(10001, now=asked)
            await service.report_delivery(10001, ask, "sent", now=asked)
            await service.answer(10001, user_id, str(user_id), await current_answer(10001), now=answered)
        await service.finish_game(10001, 20001, is_admin=False, now=T0 + 20)
        assert [row.user_id for row in await repo.list_quiz_ranking(10001)] == [30002, 30001]


@pytest.mark.asyncio
async def test_old_delivery_receipt_cannot_start_new_game_timer(tmp_path):
    async with quiz_database(tmp_path):
        service = make_service()
        repo = ExtendedCommunityRepository()
        await service.start(10001, 20001, "阿岳", include_spoiler=False, now=T0)
        old = await service.tick(10001, now=T0 + 2)
        await service.finish_game(10001, 20001, is_admin=False, now=T0 + 3)
        await service.start(10001, 20001, "阿岳", include_spoiler=False, now=T0 + 700)
        await service.tick(10001, now=T0 + 702)
        await service.report_delivery(10001, old, "sent", now=T0 + 703)
        current = (await repo.get_quiz_session(10001)).state["current"]
        assert current["delivered"] is False and current["deadline"] == 0


@pytest.mark.asyncio
async def test_session_privacy_export_and_host_clear_are_group_scoped(tmp_path):
    async with quiz_database(tmp_path):
        service = make_service()
        repo = ExtendedCommunityRepository()
        for group in (10001, 10002):
            await service.start(group, 30001, "发起者", include_spoiler=False, now=T0)
            ask = await service.tick(group, now=T0 + 2)
            await service.report_delivery(group, ask, "sent", now=T0 + 2)
            answer = await current_answer(group)
            await service.answer(group, 30002, "其他人", "A" if answer != "A" else "B", now=T0 + 3)
            await service.answer(group, 30001, "自己的昵称", answer, now=T0 + 4)
        exported = await service.export_user_data(10001, 30001)
        assert exported["session"]["nick"] == "自己的昵称"
        assert exported["session"]["is_host"] is True
        assert "其他人" not in json.dumps(exported, ensure_ascii=False)
        await service.clear_user_data(10001, 30001)
        cleared = await repo.get_quiz_session(10001)
        assert cleared.host_user_id == 0
        assert "30001" not in cleared.state["participants"]
        assert (await service.export_user_data(10001, 30001))["session"] is None
        intact = await repo.get_quiz_session(10002)
        assert intact.host_user_id == 30001 and intact.state["scores"]["30001"] == 2
