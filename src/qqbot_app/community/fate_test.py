"""Fate test: answer four fun questions, match one roster character deterministically.

Everything is code-driven: each option maps to a theme tag from
:mod:`.partner_themes`, the dominant tag selects the pool, and a stable seed turns
the answer tuple into one character. The reason text only states the dominant
theme plus the roster's own hand-written intro — nothing is invented at runtime.
"""

from __future__ import annotations

import random
from dataclasses import dataclass

from .partner_themes import THEMES

_OPTION_KEYS = "ABCD"
_ANSWER_PATTERN_LEN = 4


@dataclass(frozen=True)
class FateOption:
    text: str
    theme: str


@dataclass(frozen=True)
class FateQuestion:
    question: str
    options: tuple[FateOption, ...]


FATE_QUESTIONS: tuple[FateQuestion, ...] = (
    FateQuestion(
        "周五晚上最想干嘛？",
        (
            FateOption("冲一波新版本活动", "原神"),
            FateOption("打开攒了一整季的番", "动漫"),
            FateOption("开黑上分到半夜", "游戏"),
            FateOption("撸着毛绒玩具发呆", "兽耳"),
        ),
    ),
    FateQuestion(
        "理想型的第一印象？",
        (
            FateOption("一头亮眼银发", "白毛"),
            FateOption("会动的耳朵太可爱", "兽耳"),
            FateOption("眼神凌冽的强者气场", "原神"),
            FateOption("治愈系笑容", "动漫"),
        ),
    ),
    FateQuestion(
        "TA 吸引你的地方更多是？",
        (
            FateOption("宏大世界观，考据党狂喜", "原神"),
            FateOption("剧情刀我千百遍", "动漫"),
            FateOption("操作与配合的爽快感", "游戏"),
            FateOption("白到发光的发色", "白毛"),
        ),
    ),
    FateQuestion(
        "约会地点你选？",
        (
            FateOption("蒙德城看风车", "原神"),
            FateOption("夏祭的烟花大会", "动漫"),
            FateOption("网咖双排一整晚", "游戏"),
            FateOption("有猫店长的咖啡厅", "兽耳"),
        ),
    ),
)


def render_questions() -> str:
    lines = ["【命定测试】4 道题，找到你的本命缘分", ""]
    for index, question in enumerate(FATE_QUESTIONS, start=1):
        lines.append(f"Q{index}. {question.question}")
        for key, option in zip(_OPTION_KEYS, question.options, strict=True):
            lines.append(f"   {key}. {option.text}")
        lines.append("")
    lines.append("把四个答案按顺序一次发齐，例如：命定 ABCD")
    lines.append("同一版本的同组答案缘分相同，换一组答案可能遇到不同角色。")
    return "\n".join(lines)


def parse_answers(raw: str) -> tuple[str, ...]:
    value = (raw or "").strip().upper()
    if len(value) != _ANSWER_PATTERN_LEN or any(ch not in "ABCD" for ch in value):
        raise ValueError(f"答案要按顺序写满 4 个选项字母，例如：命定 {'A' * _ANSWER_PATTERN_LEN}")
    return tuple(value)


def dominant_theme(answers: tuple[str, ...]) -> str:
    """Most-selected theme; ties resolve by first appearance in answer order."""
    counts: dict[str, int] = {}
    order: list[str] = []
    for answer, question in zip(answers, FATE_QUESTIONS, strict=True):
        option = question.options[ord(answer) - ord("A")]
        if option.theme not in counts:
            order.append(option.theme)
        counts[option.theme] = counts.get(option.theme, 0) + 1
    assert all(theme in THEMES for theme in counts)
    return max(order, key=lambda theme: (counts[theme], -order.index(theme)))


def render_result(character, theme: str) -> str:
    """Build the match reason from facts only: dominant theme + roster intro."""
    return (
        f"你的答案指向「{theme}」缘分，最合拍的是 TA：\n\n"
        f"【{character.name_cn} · {character.work}】\n"
        f"「{character.intro}」\n\n"
        f"图鉴：https://bgm.tv/character/{character.character_id}\n"
        f"（结果由答案决定：同一组答案，缘分相同。）"
    )


class FateTestService:
    """Stateless quiz matcher over the curated waifu roster."""

    def __init__(self, roster_loader):
        self._roster_loader = roster_loader
        self._roster = None

    def roster(self):
        if self._roster is None:
            self._roster = self._roster_loader()
        return self._roster

    def questions(self) -> str:
        return render_questions()

    def match(self, raw_answers: str) -> tuple[object, str]:
        """Purely answer-determined: same answers, same fate, for everyone."""
        answers = parse_answers(raw_answers)
        theme = dominant_theme(answers)
        pool = [c for c in self.roster().characters if theme in c.tags]
        if not pool:
            raise ValueError(f"「{theme}」主题下暂无角色，敬请期待名单扩充。")
        seed = f"fate-test:{''.join(answers)}:{self.roster().version}"
        character = random.Random(seed).choice(pool)
        return character, render_result(character, theme)
