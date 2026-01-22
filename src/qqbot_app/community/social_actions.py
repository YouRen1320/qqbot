"""Bounded social-action selection shared by optional community media features."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class SocialAction(StrEnum):
    SILENT = "silent"
    REACTION = "reaction"
    POKE = "poke"
    TEXT = "text"
    QUOTE = "quote"
    VOICE = "voice"
    IMAGE = "image"


@dataclass(frozen=True)
class SocialActionContext:
    user_allows_proactive: bool
    cooldown_active: bool
    serious: bool = False
    crisis: bool = False
    conflict: bool = False
    explicit_voice: bool = False
    explicit_image: bool = False
    explicit_quote: bool = False
    reactions_enabled: bool = False
    proactive_text_enabled: bool = True


def choose_social_action(context: SocialActionContext) -> SocialAction:
    """Select only from explicit/low-risk actions; never infer voice or image use."""
    if context.crisis or context.serious or context.conflict:
        return SocialAction.QUOTE if context.explicit_quote else SocialAction.SILENT
    if context.explicit_voice:
        return SocialAction.VOICE
    if context.explicit_image:
        return SocialAction.IMAGE
    if context.explicit_quote:
        return SocialAction.QUOTE
    if not context.user_allows_proactive or context.cooldown_active:
        return SocialAction.SILENT
    if context.reactions_enabled:
        return SocialAction.REACTION
    if context.proactive_text_enabled:
        return SocialAction.TEXT
    return SocialAction.SILENT
