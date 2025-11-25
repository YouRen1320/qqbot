"""Community feature dependency helpers over the application's validated settings."""

from __future__ import annotations

from ..config import CommunitySettings, get_settings


def get_community_settings() -> CommunitySettings:
    return get_settings().community


def is_enabled(feature: str | None = None) -> bool:
    """A child flag is dormant unless the master switch is enabled."""
    features = get_community_settings().features
    if not features.enabled:
        return False
    if feature is None:
        return True
    if not hasattr(features, feature):
        raise ValueError(f"unknown community feature: {feature}")
    return bool(getattr(features, feature))
