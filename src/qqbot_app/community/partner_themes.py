"""Shared theme vocabulary for partner (waifu/husbando) themed draws.

Themes are a closed, hand-curated set: draw pools filter the roster by these tags.
Tags themselves are hand-written in the roster JSON (they describe style/origin and
cannot be verified against Bangumi), so the loader rejects anything outside this
vocabulary to keep trigger words and pools well-defined.
"""

from __future__ import annotations

THEMES: tuple[str, ...] = ("原神", "动漫", "游戏", "白毛", "兽耳", "傲娇")
_THEME_SET = frozenset(THEMES)


def validate_themes(tags: object) -> tuple[str, ...]:
    """Validate one roster entry's tags; empty lists are allowed."""
    if not isinstance(tags, list):
        raise ValueError("tags 必须是列表")
    seen: list[str] = []
    for raw in tags:
        tag = str(raw).strip()
        if tag not in _THEME_SET:
            raise ValueError(f"未知主题标签：{tag}（可用：{'、'.join(THEMES)}）")
        if tag in seen:
            raise ValueError(f"主题标签重复：{tag}")
        seen.append(tag)
    return tuple(seen)
