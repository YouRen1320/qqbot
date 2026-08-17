"""天气查询 (FEATURE_WEATHER)

「天气 城市」或「城市天气」→ 当前温度 + 今日温度区间(Open-Meteo 免费 API, 无需
key)。中文城市走 Open-Meteo 地理编码。
"""

from __future__ import annotations

import os
import re

import httpx
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, MessageSegment
from nonebot.log import logger

from . import outbound

_TIMEOUT_SECONDS = 12.0
_DEFAULT_CITY = os.getenv("WEATHER_DEFAULT_CITY", "杭州")
_GEO_URL = "https://geocoding-api.open-meteo.com/v1/search"
_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

# WMO weather code → 中文
_WMO = {
    0: "晴", 1: "基本晴", 2: "局部多云", 3: "阴",
    45: "雾", 48: "雾凇",
    51: "毛毛雨", 53: "毛毛雨", 55: "毛毛雨",
    56: "冻毛毛雨", 57: "冻毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨",
    66: "冻雨", 67: "冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒",
    80: "阵雨", 81: "阵雨", 82: "强阵雨",
    85: "阵雪", 86: "阵雪",
    95: "雷暴", 96: "雷暴伴冰雹", 99: "雷暴伴冰雹",
}


def _wmo_text(code: int | None) -> str:
    return _WMO.get(int(code or 0), "未知")


def _parse_city(text: str | None) -> str | None:
    """「天气 城市」/「城市天气」→ 城市名; 未命中返回 None。

    前缀形态必须有分隔符(空格/冒号/逗号), 避免误吃"天气真好"这类闲聊。
    """
    if not text:
        return None
    stripped = text.strip()
    if stripped == "天气":
        return _DEFAULT_CITY
    match = re.match(r"^天气[：: ，,](.{1,12})$", stripped)
    if match:
        city = match.group(1).strip()
        return city or None
    match = re.match(r"^(.{1,12}?)的?天气$", stripped)
    if match:
        return match.group(1).strip() or None
    return None


def _format_weather(city: str, current: dict, daily: dict) -> str:
    temp = current.get("temperature_2m")
    code = current.get("weather_code")
    tmax = (daily.get("temperature_2m_max") or [None])[0]
    tmin = (daily.get("temperature_2m_min") or [None])[0]
    lines = [f"🌤 {city} {_wmo_text(code)} {temp}°C"]
    if tmax is not None and tmin is not None:
        lines.append(f"今日 {tmin} ~ {tmax}°C")
    return "\n".join(lines)


async def _geocode(city: str) -> tuple[float, float, str] | None:
    async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
        resp = await client.get(
            _GEO_URL,
            params={"name": city, "count": 1, "language": "zh"},
            headers={"User-Agent": "Mozilla/5.0"},
        )
        resp.raise_for_status()
        results = resp.json().get("results") or []
    if not results:
        return None
    top = results[0]
    return float(top["latitude"]), float(top["longitude"]), top.get("name", city)


async def _forecast(lat: float, lon: float) -> dict:
    async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
        resp = await client.get(
            _FORECAST_URL,
            params={
                "latitude": lat,
                "longitude": lon,
                "current": "temperature_2m,weather_code",
                "daily": "temperature_2m_max,temperature_2m_min,weather_code",
                "timezone": "auto",
                "forecast_days": 1,
            },
            headers={"User-Agent": "Mozilla/5.0"},
        )
        resp.raise_for_status()
        return resp.json()


async def try_handle(bot: Bot, event: GroupMessageEvent, text: str) -> bool:
    """主路由入口: 「天气 城市」命中则回天气, 返回 True 吃掉消息。"""
    city = _parse_city(text)
    if city is None:
        return False
    gid = event.group_id
    try:
        geo = await _geocode(city)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"天气地理编码失败 {city}: {type(exc).__name__}: {exc}")
        geo = None
    if not geo:
        await outbound.send_event(
            bot,
            event,
            MessageSegment.reply(event.message_id) + f"没找到「{city}」这个城市，换个写法试试？",
            source="weather.geo_miss",
        )
        return True
    lat, lon, resolved = geo
    try:
        data = await _forecast(lat, lon)
        reply = _format_weather(resolved, data.get("current") or {}, data.get("daily") or {})
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"天气查询失败 {city}: {type(exc).__name__}: {exc}")
        reply = "天气服务这会儿不太通畅，等会儿再试？"
    logger.info(f"群 {gid} 天气查询: {resolved}")
    try:
        await outbound.send_event(
            bot,
            event,
            MessageSegment.reply(event.message_id) + reply,
            source="weather.report",
        )
    except Exception:  # noqa: BLE001
        logger.exception(f"群 {gid} 天气回复发送失败")
    return True
