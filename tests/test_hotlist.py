"""热榜模块单元测试: 三平台响应解析(纯函数, 不联网)。"""

from __future__ import annotations

from qqbot_app.plugin.hotlist import (
    _bili_titles,
    _has_trigger,
    _truncate,
    _weibo_titles,
    _zhihu_titles,
)


def test_truncate_caps_at_five_and_shortens():
    items = [f"标题{i}" * 30 for i in range(8)]
    out = _truncate(items)
    assert len(out) == 5
    assert all(len(x) <= 40 for x in out)
    assert _truncate(["", "  "]) == []


_WEIBO = {
    "ok": 1,
    "data": {
        "realtime": [
            {"rank": 0, "word": "热搜第一条", "note": "备注"},
            {"rank": 1, "word": "热搜第二条"},
            {"word": ""},  # 空词跳过
        ]
    },
}


def test_weibo_titles():
    out = _weibo_titles(_WEIBO)
    assert out[0] == "热搜第一条"
    assert "热搜第二条" in out
    assert len(out) == 2
    assert _weibo_titles({}) == []


_ZHIHU = {
    "data": [
        {"target": {"title": "知乎问题一"}},
        {"target": {"title": "  知乎问题二  "}},
        {"no_target": True},
    ]
}


def test_zhihu_titles():
    out = _zhihu_titles(_ZHIHU)
    assert out[0] == "知乎问题一"
    assert out[1] == "知乎问题二"
    assert len(out) == 2


_BILI = {"code": 0, "data": {"list": [{"title": "B站视频一"}, {"title": "B站视频二"}]}}


def test_bili_titles():
    out = _bili_titles(_BILI)
    assert out == ["B站视频一", "B站视频二"]
    assert _bili_titles({"code": -404}) == []


def test_trigger_matching():
    assert _has_trigger("热搜")
    assert _has_trigger("热榜")
    assert _has_trigger("查热搜")
    assert _has_trigger("  今日热榜  ")
    assert not _has_trigger("今天有什么热搜新闻")  # 前缀不匹配不吃消息
    assert not _has_trigger("")
    assert not _has_trigger(None)
