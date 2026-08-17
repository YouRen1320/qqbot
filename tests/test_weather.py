"""天气模块单元测试: 城市解析 + WMO 映射 + 格式化(纯函数, 不联网)。"""

from __future__ import annotations

import qqbot_app.plugin.weather as weather
from qqbot_app.plugin.weather import _format_weather, _parse_city, _wmo_text


def test_parse_city_prefix_form(monkeypatch):
    monkeypatch.setattr(weather, "_DEFAULT_CITY", "杭州")
    assert _parse_city("天气 杭州") == "杭州"
    assert _parse_city("天气：上海") == "上海"
    assert _parse_city("天气 北京的") == "北京的"
    assert _parse_city("天气") == "杭州"  # 裸"天气"用默认城市


def test_parse_city_suffix_form():
    assert _parse_city("杭州天气") == "杭州"
    assert _parse_city("上海的天气") == "上海"
    assert _parse_city("北京 的天气") == "北京"


def test_parse_city_miss():
    assert _parse_city("今天天气真不错") is None  # 前缀不匹配
    assert _parse_city("天气真好") is None
    assert _parse_city("天气预报说明天有雨") is None
    assert _parse_city("") is None
    assert _parse_city(None) is None


def test_wmo_text():
    assert _wmo_text(0) == "晴"
    assert _wmo_text(3) == "阴"
    assert _wmo_text(65) == "大雨"
    assert _wmo_text(95) == "雷暴"
    assert _wmo_text(999) == "未知"


def test_format_weather():
    out = _format_weather(
        "杭州",
        {"temperature_2m": 11.7, "weather_code": 3},
        {"temperature_2m_max": [15.2], "temperature_2m_min": [6.8]},
    )
    assert "杭州" in out and "阴" in out and "11.7" in out
    assert "6.8 ~ 15.2" in out
