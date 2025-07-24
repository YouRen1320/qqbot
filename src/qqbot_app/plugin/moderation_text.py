"""Shared normalization for deterministic text moderation rules."""

from __future__ import annotations

import re
import unicodedata

_KEEP_ALNUM_CJK = re.compile(r"[^0-9a-z\u3400-\u4dbf\u4e00-\u9fff]+")
_REPEAT_CHAR = re.compile(r"(.)\1{2,}")

_COMMON_SUBSTITUTIONS = str.maketrans(
    {
        "妳": "你",
        "尼": "你",
        "祢": "你",
        "媽": "妈",
        "馬": "妈",
        "麻": "妈",
        "嗎": "妈",
        "幹": "干",
        "艹": "草",
        "屮": "草",
        "斃": "毙",
        "獨": "独",
        "黨": "党",
        "國": "国",
        "總": "总",
        "統": "统",
        "選": "选",
        "舉": "举",
        "議": "议",
        "會": "会",
        "戰": "战",
        "爭": "争",
        "灣": "湾",
        "臺": "台",
    }
)


def normalize_text(text: str) -> str:
    """Normalize width/case/common variants while retaining readable separators."""
    value = unicodedata.normalize("NFKC", text or "").casefold()
    value = value.translate(_COMMON_SUBSTITUTIONS)
    return _REPEAT_CHAR.sub(r"\1\1", value)


def compact_text(text: str) -> str:
    """Remove punctuation and spacing so split-character evasions become matchable."""
    return _KEEP_ALNUM_CJK.sub("", normalize_text(text))
