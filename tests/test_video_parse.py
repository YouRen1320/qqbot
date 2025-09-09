"""Douyin public share-page parsing should not require account cookies."""

import json

from qqbot_app.plugin import video_parse


def test_parse_douyin_public_router_data():
    item = {
        "desc": "测试短视频",
        "author": {"nickname": "测试作者"},
        "video": {
            "duration": 42800,
            "play_addr": {"url_list": ["https://aweme.snssdk.com/aweme/v1/playwm/?video_id=abc&ratio=720p"]},
            "cover": {"url_list": ["https://example.test/cover.webp"]},
        },
    }
    payload = {
        "loaderData": {
            "video_layout": None,
            "video_(id)/page": {"videoInfoRes": {"item_list": [item]}},
        },
        "errors": None,
    }
    page = (
        "<html><script>window._ROUTER_DATA = " + json.dumps(payload, ensure_ascii=False) + "</script></html>"
    )

    result = video_parse._parse_douyin_router_data(page)

    assert result is not None
    assert result["title"] == "测试短视频"
    assert result["uploader"] == "测试作者"
    assert result["duration"] == 42
    assert "/aweme/v1/play/" in result["video_url"]
    assert result["thumb_url"] == "https://example.test/cover.webp"


def test_parse_douyin_router_data_fails_closed_on_unexpected_page():
    assert video_parse._parse_douyin_router_data("<html>no data</html>") is None


def test_douyin_links_auto_summarize_but_other_sites_require_intent():
    assert video_parse.wants_summary(
        "https://www.douyin.com/video/7660061608801996068",
        False,
        "https://www.douyin.com/video/7660061608801996068",
    )
    assert not video_parse.wants_summary(
        "https://www.bilibili.com/video/BV1xx",
        False,
        "https://www.bilibili.com/video/BV1xx",
    )


def test_douyin_share_copy_fallback_extracts_author_and_title():
    text = "1.02 复制打开抖音，看看【以瑶的作品】天真烂漫是吾师 https://v.douyin.com/9Jd9v7D08s0/ :6pm U@Y.zt"

    result = video_parse._extract_share_text_fallback(
        text,
        "https://v.douyin.com/9Jd9v7D08s0/",
    )

    assert result is not None
    assert result["uploader"] == "以瑶的作品"
    assert result["title"].startswith("天真烂漫是吾师")
    assert "U@Y.zt" not in result["title"]
    assert result["platform"] == "抖音"


def test_douyin_urls_are_recognized_for_local_media_download():
    assert video_parse._is_douyin("https://v.douyin.com/9Jd9v7D08s0/")
    assert not video_parse._is_douyin("https://www.bilibili.com/video/BV1xx")


def test_video_relay_uses_five_minute_duration_gate_before_size_check():
    assert video_parse.should_relay_video(195)
    assert video_parse.should_relay_video(300)
    assert not video_parse.should_relay_video(0)
    assert not video_parse.should_relay_video(301)


async def test_native_video_is_preferred_over_frame_fallback(monkeypatch):
    async def native(**kwargs):
        assert kwargs["kind"] == "video"
        return "原生视频总结"

    async def should_not_grab(*_args, **_kwargs):
        raise AssertionError("frame fallback should not run")

    monkeypatch.setattr(video_parse.multimodal, "respond", native)
    monkeypatch.setattr(video_parse, "grab_grid", should_not_grab)

    result = await video_parse.describe_video(
        "https://media.test/video.mp4",
        "标题",
        "作者",
        "persona",
    )

    assert result == "原生视频总结"


async def test_video_falls_back_to_four_frame_image(monkeypatch):
    kinds = []

    async def respond(**kwargs):
        kinds.append(kwargs["kind"])
        return None if kwargs["kind"] == "video" else "四帧总结"

    monkeypatch.setattr(video_parse.multimodal, "respond", respond)

    result = await video_parse.describe_video(
        "https://media.test/video.mp4",
        "标题",
        "作者",
        "persona",
        fallback_grid=b"jpeg-grid",
    )

    assert result == "四帧总结"
    assert kinds == ["video", "image"]


def test_readiness_report_flags_each_prerequisite(monkeypatch):
    monkeypatch.setenv("AI_MODEL_OMNI", "")
    monkeypatch.setenv("DOUYIN_API", "")
    monkeypatch.setenv("FILE_RELAY_BASE_URL", "http://127.0.0.1:8080/file/")
    monkeypatch.setattr(video_parse, "_ffmpeg_bin", lambda: "definitely-missing-ffmpeg")

    report = video_parse.readiness_report()
    failures = [message for ok, message in report if not ok]
    oks = [message for ok, message in report if ok]

    assert "yt-dlp 可用" in oks  # dev 环境带 media extra
    assert any("ffmpeg 不可用" in m for m in failures)
    assert any("AI_MODEL_OMNI 未配置" in m for m in failures)
    assert any("DOUYIN_API 未配置" in m for m in failures)
    assert any("本机回环" in m for m in failures)


def test_readiness_report_passes_when_configured(monkeypatch):
    monkeypatch.setenv("AI_MODEL_OMNI", "glm-4.6v")
    monkeypatch.setenv("DOUYIN_API", "https://douyin.example.com/api")
    monkeypatch.setenv("FILE_RELAY_BASE_URL", "https://files.example.com/file/")
    monkeypatch.setattr(video_parse, "_ffmpeg_bin", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(video_parse.shutil, "which", lambda name: name)

    report = video_parse.readiness_report()
    assert all(ok for ok, _ in report)
    assert any("glm-4.6v" in message for _, message in report)
