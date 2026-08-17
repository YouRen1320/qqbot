"""B站解析模块单元测试: 链接识别 + 数据归一化(纯函数, 不联网)。"""

from __future__ import annotations

from qqbot_app.plugin.bilibili import (
    _detect_bili,
    _humanize,
    _normalize_view,
)


def test_detect_bv_and_av():
    assert _detect_bili("https://www.bilibili.com/video/BV1AQ4x6mEUi") == ("bv", "BV1AQ4x6mEUi")
    assert _detect_bili("看这个 BV1AQ4x6mEUi 不错") == ("bv", "BV1AQ4x6mEUi")
    assert _detect_bili("https://www.bilibili.com/video/av170001") == ("av", "170001")
    assert _detect_bili("av170001 神视频") == ("av", "170001")


def test_detect_short_link():
    assert _detect_bili("https://b23.tv/abcDEF1") == ("short", "https://b23.tv/abcDEF1")
    assert _detect_bili("b23.tv/abcDEF1") == ("short", "b23.tv/abcDEF1")


def test_detect_miss():
    assert _detect_bili("随便聊聊 BV") is None
    assert _detect_bili("https://youtube.com/watch?v=x") is None
    assert _detect_bili("") is None
    assert _detect_bili(None) is None
    # BV号必须10位
    assert _detect_bili("BV1AQ4x6mE") is None


def test_humanize():
    assert _humanize(457617) == "45.8万"
    assert _humanize(9999) == "9999"
    assert _humanize(123_456_789) == "1.2亿"
    assert _humanize(None) == "0"


def test_normalize_view():
    payload = {
        "bvid": "BV1AQ4x6mEUi",
        "title": " 标题 ",
        "owner": {"name": "UP主"},
        "pic": "http://i0.hdslb.com/x.jpg",
        "stat": {"view": 457617, "danmaku": 420, "like": 20389},
        "duration": 154,
    }
    video = _normalize_view(payload)
    assert video["bvid"] == "BV1AQ4x6mEUi"
    assert video["title"] == "标题"
    assert video["owner"] == "UP主"
    assert video["view"] == "45.8万"
    assert video["like"] == "2.0万"
    assert video["duration_text"] == "2:34"


def test_normalize_view_rejects_empty():
    assert _normalize_view({}) is None
    assert _normalize_view({"stat": {}}) is None
