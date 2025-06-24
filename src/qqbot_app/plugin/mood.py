"""Daily mood changes willingness to speak, never policy length or safety boundaries."""

import hashlib
from datetime import date


def _mood_for(d: date) -> str:
    h = hashlib.md5(d.isoformat().encode()).digest()
    r = h[0] / 255.0
    if r < 0.25:
        return "low"
    if r < 0.75:
        return "normal"
    return "high"


def today_mood() -> str:
    return _mood_for(date.today())


def mood_multiplier() -> float:
    return {"low": 0.6, "normal": 1.0, "high": 1.4}[today_mood()]


def mood_prompt_suffix() -> str:
    # The request policy remains authoritative for length, seriousness, and social boundaries.
    return {
        "low": "\n\n[今日状态：有点懒，普通闲聊更短。认真求助仍正常回答。]",
        "normal": "",
        "high": "\n\n[今日状态：更愿意接话，但仍遵守本轮长度和社交边界。]",
    }[today_mood()]
