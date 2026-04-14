"""命定测试：题目渲染、确定性匹配、边界与解析测试。"""

from __future__ import annotations

from dataclasses import replace

import pytest

from qqbot_app.community.commands import parse_community_command
from qqbot_app.community.fate_test import (
    FATE_QUESTIONS,
    FateTestService,
    dominant_theme,
    parse_answers,
    render_questions,
)
from qqbot_app.community.waifu import load_roster
from qqbot_app.config import get_settings
from qqbot_app.plugin.community_extended_plugin import _feature_enabled


def make_service() -> FateTestService:
    return FateTestService(load_roster)


def test_question_card_contains_all_questions_and_hint():
    text = render_questions()
    assert "【命定测试】" in text
    for index in range(1, len(FATE_QUESTIONS) + 1):
        assert f"Q{index}." in text
    assert "命定 ABCD" in text


def test_question_options_map_to_theme_vocabulary():
    from qqbot_app.community.partner_themes import THEMES

    for question in FATE_QUESTIONS:
        assert len(question.options) == 4
        for option in question.options:
            assert option.theme in THEMES
    # 每个主题都至少有一条选项可达，避免答案永远指向不了的缘分
    reachable = {option.theme for q in FATE_QUESTIONS for option in q.options}
    assert reachable == {"原神", "动漫", "游戏", "白毛", "兽耳"}
    assert reachable <= set(THEMES)


def test_parse_answers_rejects_bad_input():
    assert parse_answers("abcd") == ("A", "B", "C", "D")
    for bad in ("ABC", "ABCE", "ABCDA", "", "1234", "命定 ABCD"):
        with pytest.raises(ValueError, match="4 个选项字母"):
            parse_answers(bad)


def test_dominant_theme_tie_breaks_by_answer_order():
    # 动漫 2 票（Q1B、Q2D）对 原神 2 票（Q3A、Q4A）：先出现的动漫胜出
    assert dominant_theme(("B", "D", "A", "A")) == "动漫"
    # 兽耳 2 票（Q1D、Q4D）为最高票
    assert dominant_theme(("D", "D", "D", "D")) == "兽耳"
    assert dominant_theme(("A", "A", "A", "A")) == "原神"


def test_match_is_deterministic_and_answer_only():
    service = make_service()
    character, reason = service.match("ABCD")
    again, _ = service.match("ABCD")
    assert again.character_id == character.character_id
    assert "「" in reason and "图鉴：https://bgm.tv/character/" in reason
    # 结果只由答案决定：不同群、不同用户同答案同缘分
    assert character.character_id == make_service().match("ABCD")[0].character_id
    # 匹配到的角色确实携带主导主题标签（理由与事实一致）
    from qqbot_app.community.fate_test import dominant_theme

    assert dominant_theme(("A", "B", "C", "D")) in character.tags


def test_different_answers_can_change_fate():
    service = make_service()
    pool = {service.match(answers)[0].character_id for answers in ("AAAA", "BBBB", "CCCC", "DDDD", "ABCD", "DCBA")}
    # 答案组合多样时至少命中多个不同角色（不完全塌缩到一个）
    assert len(pool) >= 2


def test_feature_gate_follows_flag(monkeypatch):
    from qqbot_app.plugin import community_extended_plugin as module

    base = module._SETTINGS
    monkeypatch.setattr(
        module,
        "_SETTINGS",
        replace(base, features=replace(base.features, enabled=True, fate_test=True)),
    )
    assert _feature_enabled("fate_test")
    monkeypatch.setattr(
        module,
        "_SETTINGS",
        replace(base, features=replace(base.features, enabled=True, fate_test=False)),
    )
    assert not _feature_enabled("fate_test")


def test_default_config_is_off():
    settings = get_settings()
    assert settings.community.features.fate_test is False


def test_parse_fate_test_triggers():
    questions = parse_community_command("命定测试")
    assert questions is not None and questions.namespace == "fate_test"
    assert questions.action == "questions"
    submit = parse_community_command("命定 ABCD")
    assert submit is not None and submit.namespace == "fate_test"
    assert submit.action == "match" and submit.args == {"answers": "ABCD"}
    lowered = parse_community_command("命定测试 abcd")
    assert lowered is not None and lowered.args == {"answers": "ABCD"}
    for noise in ("命定", "命定 ABC", "命定 ABCDA", "我的命定测试", "命定 12AB"):
        command = parse_community_command(noise)
        assert not (command and command.namespace == "fate_test"), noise
