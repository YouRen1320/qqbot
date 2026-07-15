"""点歌模块单元测试: 触发词解析 + 链接识别 + 各音源响应提取(纯函数, 不联网)。"""

from __future__ import annotations

from qqbot_app.plugin.music import (
    _detect_song_link,
    _first_song,
    _kugou_song,
    _parse_query,
    _parse_trigger,
    _pick_netease,
    _recommend_songs,
    _soso_song,
)


def test_recommend_songs_normalizes_and_caps_three():
    payload = {
        "data": {
            "dailySongs": [
                {"id": 1, "name": "A", "artists": [{"name": "甲"}],
                 "album": {"name": "专辑一", "picUrl": "http://pic/1.jpg"}},
                {"id": 2, "name": "B", "artists": [{"name": "乙"}]},
                {"id": 3, "name": "C"},
                {"id": 4, "name": "D"},
            ]
        }
    }
    out = _recommend_songs(payload)
    assert len(out) == 3
    assert out[0]["link"] == "https://music.163.com/song?id=1"
    assert out[0]["cover_url"] == "http://pic/1.jpg"
    assert out[1]["singer"] == "乙"
    assert _recommend_songs({}) == []


def test_parse_query_basic():
    assert _parse_query("点歌 晴天") == "晴天"
    assert _parse_query("点歌晴天") == "晴天"
    assert _parse_query("点歌：晴天") == "晴天"
    assert _parse_query("来首歌 周杰伦 - 晴天") == "周杰伦 - 晴天"


def test_parse_query_bare_trigger_returns_empty_string():
    # 空串 = 命中触发词但没有搜索词 → 用法提示
    assert _parse_query("点歌") == ""
    assert _parse_query("  点歌  ") == ""


def test_parse_query_miss():
    assert _parse_query("今天天气真好") is None
    assert _parse_query("") is None
    assert _parse_query(None) is None
    # 触发词在中间不算点歌
    assert _parse_query("我们一起点歌吧") is None


_FIXTURE = {
    "code": 0,
    "req": {
        "code": 0,
        "data": {
            "body": {
                "song": {
                    "list": [
                        {
                            "id": 97773,
                            "mid": "0039MnYb0qxYhV",
                            "name": "晴天",
                            "singer": [
                                {"name": "周杰伦"},
                            ],
                            "album": {"id": 8220, "mid": "000MkMni19ClKG", "name": "叶惠美"},
                        },
                        {
                            "id": 0,
                            "mid": "xxx",
                            "name": "无id条目应被跳过",
                        },
                    ]
                }
            }
        },
    },
}


def test_first_song_extracts_fields():
    song = _first_song(_FIXTURE)
    assert song is not None
    assert song["id"] == 97773
    assert song["mid"] == "0039MnYb0qxYhV"
    assert song["name"] == "晴天"
    assert song["singer"] == "周杰伦"
    assert song["album"] == "叶惠美"


def test_first_song_handles_malformed_payload():
    assert _first_song({}) is None
    assert _first_song({"req": {}}) is None
    assert _first_song({"req": {"data": {"body": {"song": {"list": []}}}}}) is None
    assert _first_song("not-a-dict") is None  # type: ignore[arg-type]


def test_detect_qq_music_links():
    assert _detect_song_link("https://y.qq.com/n/ryqq/songDetail/0039MnYb0qxYhV") == (
        "qq",
        "0039MnYb0qxYhV",
    )
    assert _detect_song_link(
        "分享周杰伦的歌曲《晴天》 https://y.qq.com/n/yqq/songDetail/0039MnYb0qxYhV 快来听"
    ) == ("qq", "0039MnYb0qxYhV")
    assert _detect_song_link("https://y.qq.com/portal/song/0039MnYb0qxYhV.html") == (
        "qq",
        "0039MnYb0qxYhV",
    )


def test_detect_netease_links():
    assert _detect_song_link("https://music.163.com/song?id=186016") == ("netease", "186016")
    assert _detect_song_link("https://music.163.com/song?id=186016&userid=1") == (
        "netease",
        "186016",
    )
    assert _detect_song_link("https://music.163.com/song/186016/?userid=1") == (
        "netease",
        "186016",
    )
    assert _detect_song_link("https://y.music.163.com/m/song?id=186016") == (
        "netease",
        "186016",
    )


def test_detect_short_links():
    assert _detect_song_link("https://c6.y.qq.com/base/fcgi-bin/u?__=abc123") == (
        "short",
        "https://c6.y.qq.com/base/fcgi-bin/u?__=abc123",
    )
    assert _detect_song_link("http://163cn.tv/xyz789") == ("short", "http://163cn.tv/xyz789")


def test_detect_link_miss():
    assert _detect_song_link("今天听了一首好听的歌") is None
    assert _detect_song_link("https://example.com/song?id=1") is None
    assert _detect_song_link("") is None
    assert _detect_song_link(None) is None
    # 点歌触发词优先于链接识别(try_handle 逻辑), 这里只测链接函数本身
    assert _detect_song_link("https://music.163.com/playlist?id=123") is None


_SOSO_ITEM = {
    "songid": 97773,
    "songmid": "0039MnYb0qxYhV",
    "songname": "晴天",
    "singer": [{"name": "周杰伦"}],
    "albumname": "叶惠美",
    "albummid": "000MkMni19ClKG",
}


def test_soso_song_normalized():
    song = _soso_song(_SOSO_ITEM)
    assert song is not None
    assert song["id"] == 97773
    assert song["mid"] == "0039MnYb0qxYhV"
    assert song["name"] == "晴天"
    assert song["singer"] == "周杰伦"
    assert song["album"] == "叶惠美"
    assert song["link"] == "https://y.qq.com/n/ryqq/songDetail/0039MnYb0qxYhV"
    assert song["cover_url"].endswith("T002R500x500M000000MkMni19ClKG.jpg")


def test_soso_song_missing_id_skipped():
    assert _soso_song({}) is None
    assert _soso_song({"songname": "x"}) is None


_KUGOU_ITEM = {
    "hash": "b3a52a7a958bf0aed0ebfba2e9a818b7",
    "songname": "晴天",
    "singername": "周杰伦",
    "album_name": "叶惠美",
}


def test_kugou_song_normalized():
    song = _kugou_song(_KUGOU_ITEM, cover_url="http://singerimg.kugou.com/x.jpg")
    assert song is not None
    assert song["id"] == "b3a52a7a958bf0aed0ebfba2e9a818b7"
    assert song["name"] == "晴天"
    assert song["singer"] == "周杰伦"
    assert song["link"] == "https://www.kugou.com/mixsong/b3a52a7a958bf0aed0ebfba2e9a818b7.html"
    assert song["cover_url"] == "http://singerimg.kugou.com/x.jpg"
    # 无封面也不阻塞
    fallback = _kugou_song(_KUGOU_ITEM)
    assert fallback is not None and fallback["cover_url"] == ""
    assert _kugou_song({"songname": "x"}) is None


_SONG_FULL = {
    "name": "晴天",
    "singer": "周杰伦",
    "album": "叶惠美",
    "link": "https://y.qq.com/n/ryqq/songDetail/0039MnYb0qxYhV",
    "cover_url": "https://y.gtimg.cn/cover.jpg",
}


async def test_share_message_text_only_has_no_empty_segments(monkeypatch):
    """回归: 分享消息不得含空类型段(NapCat 会报"未知的消息类型"整条拒发)。"""
    from qqbot_app.plugin import music

    async def fake_b64(_url):
        return None

    monkeypatch.setattr(music, "_image_b64", fake_b64)
    msg = await music._share_message(dict(_SONG_FULL))
    assert [seg.type for seg in msg] == ["text"]
    assert "晴天" in str(msg)


async def test_share_message_with_cover(monkeypatch):
    from qqbot_app.plugin import music

    async def fake_b64(_url):
        return "aGk="

    monkeypatch.setattr(music, "_image_b64", fake_b64)
    msg = await music._share_message(dict(_SONG_FULL))
    assert [seg.type for seg in msg] == ["image", "text"]


def test_parse_trigger_voice_words_priority():
    # 语音触发词必须在"点歌"之前匹配, 否则会被截胡成普通点歌
    assert _parse_trigger("点歌语音 晴天") == ("晴天", "voice")
    assert _parse_trigger("语音点歌 晴天") == ("晴天", "voice")
    assert _parse_trigger("语音点歌") == ("", "voice")
    assert _parse_trigger("点歌 晴天") == ("晴天", "search")
    assert _parse_trigger("点歌") == ("", "search")
    assert _parse_query("点歌 语音") == "语音"


def test_parse_trigger_recommend():
    assert _parse_trigger("今日推荐") == ("", "recommend")
    assert _parse_trigger("每日推荐") == ("", "recommend")
    assert _parse_trigger("今日推荐 周杰伦") == ("", "recommend")  # 推荐不接受参数, 有参数也忽略
    assert _parse_trigger("随便聊聊") == (None, "search")


def test_parse_trigger_stats_priority():
    # 点歌榜/点歌排行必须在"点歌"之前匹配, 否则会被截胡成普通点歌
    assert _parse_trigger("点歌榜") == ("", "stats")
    assert _parse_trigger("点歌排行") == ("", "stats")
    assert _parse_trigger("点歌榜 周杰伦") == ("", "stats")  # 榜单不接受参数
    assert _parse_trigger("点歌") == ("", "search")


def test_pick_netease_scoring():
    songs = [
        {"id": 1, "name": "晴天 (原唱 周杰伦)", "singer": "RyaVocal"},
        {"id": 2, "name": "晴天", "singer": "周杰伦"},
        {"id": 3, "name": "晴天", "singer": "梦里啥都有"},
    ]
    best = _pick_netease(songs, "晴天", "周杰伦")
    assert best is not None and best["id"] == 2
    # 原唱不在候选里 → 宁可不发语音也不发错歌
    assert _pick_netease(songs, "七里香", "周杰伦") is None
