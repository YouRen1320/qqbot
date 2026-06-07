"""Independent news switch and explicit wall-clock scheduling configuration."""

import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from importlib.util import find_spec
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..config import _env_bool, _env_int


@dataclass(frozen=True)
class NewsSettings:
    enabled: bool = False
    timezone: str = "Asia/Shanghai"
    hour: int = 9
    minute: int = 0
    max_items: int = 8
    grace_minutes: int = 60
    review_profile: str = "pro"

    def errors(self) -> list[str]:
        errors = []
        if self.review_profile not in {"pro", "secondary", "tertiary", "fallback"}:
            errors.append("AI_NEWS_REVIEW_PROFILE must be pro, secondary, tertiary, or fallback")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            errors.append("AI_NEWS_TIMEZONE must be an IANA timezone")
        for name, value, low, high in (
            ("AI_NEWS_HOUR", self.hour, 0, 23),
            ("AI_NEWS_MINUTE", self.minute, 0, 59),
            ("AI_NEWS_MAX_ITEMS", self.max_items, 1, 8),
            ("AI_NEWS_GRACE_MINUTES", self.grace_minutes, 5, 120),
        ):
            if not low <= value <= high:
                errors.append(f"{name} must be between {low} and {high}")
        if self.enabled:
            if find_spec("PIL") is None:
                errors.append("FEATURE_AI_NEWS=true requires the media/Pillow extra for PNG delivery")
            if self.review_profile != "pro":
                prefix = "AI_" + self.review_profile.upper()
                if not all(os.getenv(prefix + suffix, "").strip() for suffix in ("_API_KEY", "_BASE_URL", "_MODEL")):
                    errors.append("AI_NEWS_REVIEW_PROFILE requires a fully configured provider")
            if not os.getenv("SEARCH_API_KEY", "").strip():
                errors.append("FEATURE_AI_NEWS=true requires SEARCH_API_KEY")
            if not os.getenv("ADMIN_QQ", "").strip():
                errors.append("FEATURE_AI_NEWS=true requires ADMIN_QQ for private previews")
        return errors

    def slot(self, now: datetime) -> tuple[datetime, datetime]:
        """A fixed cutoff ten minutes before delivery gives consecutive 24-hour windows."""
        local = now.astimezone(ZoneInfo(self.timezone))
        delivery = local.replace(hour=self.hour, minute=self.minute, second=0, microsecond=0)
        return delivery, delivery - timedelta(minutes=10)


def get_news_settings() -> NewsSettings:
    return NewsSettings(
        enabled=_env_bool("FEATURE_AI_NEWS"),
        timezone=os.getenv("AI_NEWS_TIMEZONE", "Asia/Shanghai").strip(),
        hour=_env_int("AI_NEWS_HOUR", 9),
        minute=_env_int("AI_NEWS_MINUTE", 0),
        max_items=_env_int("AI_NEWS_MAX_ITEMS", 8),
        grace_minutes=_env_int("AI_NEWS_GRACE_MINUTES", 60),
        review_profile=os.getenv("AI_NEWS_REVIEW_PROFILE", "pro").strip().lower(),
    )
