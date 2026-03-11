"""Pure quote-quiz question construction."""

from __future__ import annotations

import random
from typing import Iterable

from ..models import Highlight


def build_question(highlights: Iterable[Highlight], *, rng: random.Random) -> dict:
    """Choose one quote and four distinct authors from privacy-eligible highlights."""
    unique_by_user: dict[int, Highlight] = {}
    for item in highlights:
        if item.source_user_id > 0 and item.source_text_snapshot.strip():
            unique_by_user.setdefault(item.source_user_id, item)
    candidates = list(unique_by_user.values())
    if len(candidates) < 4:
        raise ValueError("至少需要 4 位不同群友的已发布名场面才能开始")
    selected = rng.sample(candidates, 4)
    correct = rng.choice(selected)
    rng.shuffle(selected)
    options = [
        {
            "key": chr(ord("A") + index),
            "user_id": item.source_user_id,
            "nick": item.source_nick_snapshot[:40],
        }
        for index, item in enumerate(selected)
    ]
    correct_key = next(item["key"] for item in options if item["user_id"] == correct.source_user_id)
    return {
        "highlight_id": correct.id,
        "quote": correct.source_text_snapshot[:200],
        "correct_key": correct_key,
        "correct_user_id": correct.source_user_id,
        "options": options,
    }
