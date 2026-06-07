"""早报语音版: 口播稿裁剪的纯函数测试。"""

from __future__ import annotations

from qqbot_app.news.service import _voice_clip


def test_voice_clip_strips_links_and_headers():
    text = (
        "# AI 要闻 11-08\n"
        "OpenAI 发布新模型。\n"
        "▶ https://example.com/x\n"
        "—\n"
        "Google 开源了新的Agent框架。"
    )
    clip = _voice_clip(text)
    assert "OpenAI 发布新模型" in clip
    assert "Google 开源" in clip
    assert "http" not in clip
    assert clip.endswith("。")


def test_voice_clip_length_cap():
    text = "很长的一条新闻。" * 200
    clip = _voice_clip(text)
    assert len(clip) <= 601
    assert clip.endswith("。")


def test_voice_clip_empty():
    assert _voice_clip("") == "。"
    assert _voice_clip("# 标题\nhttp://x") == "。"
