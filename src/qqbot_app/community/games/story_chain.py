"""Pure story-chain validation helpers."""

from __future__ import annotations


def validate_story_line(text: str) -> str:
    value = " ".join((text or "").split()).strip()
    if not value:
        raise ValueError("接龙内容不能为空")
    if len(value) > 200:
        raise ValueError("每次接龙最多 200 字")
    return value
