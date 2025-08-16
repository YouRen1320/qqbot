"""Tests for OneBot media extraction kept outside the main chat handler."""

from types import SimpleNamespace

from qqbot_app.plugin import media_context


def _event(*segments):
    return SimpleNamespace(message=list(segments), reply=None, group_id=10001)


def _segment(segment_type, **data):
    return SimpleNamespace(type=segment_type, data=data)


def test_extracts_only_http_images_and_native_video():
    event = _event(
        _segment("image", url="file:///private/image.png"),
        _segment("image", url="https://example.test/image.png"),
        _segment("video", file="https://example.test/video.mp4"),
    )
    assert media_context.extract_image_urls(event) == ["https://example.test/image.png"]
    assert media_context.extract_video_url(event) == "https://example.test/video.mp4"


def test_extracts_http_audio_and_recognizes_explicit_recent_audio_wording():
    event = _event(_segment("record", url="https://grouptalk.c2c.qq.com/voice.amr"))
    assert media_context.extract_audio_url(event) == "https://grouptalk.c2c.qq.com/voice.amr"
    assert media_context.wants_recent_audio("小火猴听听刚才的语音")
    assert not media_context.wants_recent_audio("今天语音技术发展怎么样")


def test_recent_image_requires_explicit_wording():
    assert media_context.wants_recent_image("看看刚才那张")
    assert media_context.wants_recent_image("图片有什么")
    assert media_context.wants_recent_image("看一下我发的图片")
    assert media_context.wants_recent_image("图片是什么角色")
    assert media_context.wants_recent_image("锐评一下这个头像")
    assert not media_context.wants_recent_image("这图书馆几点关门")


def test_image_review_and_avatar_targets_are_explicit():
    assert media_context.wants_image_review("小火猴，锐评一下这个头像")
    assert media_context.wants_image_review("看看我头像")
    assert not media_context.wants_image_review("头像怎么设置")
    assert not media_context.wants_image_review("这图书馆几点关门")
    assert (
        media_context.avatar_target_user_id(
            "锐评一下我头像",
            sender_user_id=123,
        )
        == 123
    )
    assert (
        media_context.avatar_target_user_id(
            "锐评一下他的头像",
            sender_user_id=123,
            explicit_target_ids=frozenset({456}),
        )
        == 456
    )
    assert media_context.qq_avatar_url(456).startswith("https://q1.qlogo.cn/")


async def test_resolves_images_from_quoted_message():
    class Bot:
        async def get_msg(self, **_kwargs):
            return {
                "message": [
                    {"type": "text", "data": {"text": "before"}},
                    {"type": "image", "data": {"url": "https://example.test/quoted.png"}},
                ]
            }

    event = _event(_segment("reply", id="42"))
    assert await media_context.extract_reply_image_urls(Bot(), event) == ["https://example.test/quoted.png"]


async def test_resolves_images_from_nonebot_style_iterable_and_cq_fallback():
    class MessageLike:
        def __iter__(self):
            return iter([_segment("image", url="https://example.test/message-like.png")])

    class IterableBot:
        async def get_msg(self, **_kwargs):
            return {"message": MessageLike()}

    event = _event(_segment("reply", id="42"))
    assert await media_context.extract_reply_image_urls(IterableBot(), event) == [
        "https://example.test/message-like.png"
    ]

    class CqBot:
        async def get_msg(self, **_kwargs):
            return {"raw_message": "[CQ:image,file=https://example.test/cq.png]"}

    assert await media_context.extract_reply_image_urls(CqBot(), event) == [
        "https://example.test/cq.png"
    ]


async def test_context_image_resolution_prefers_reply_then_avatar_then_recent():
    class ReplyBot:
        async def get_msg(self, **_kwargs):
            return {
                "message": [
                    {"type": "image", "data": {"url": "https://example.test/quoted.png"}}
                ]
            }

    reply_event = _event(_segment("reply", id="42"))
    urls, source = await media_context.resolve_context_image_urls(
        ReplyBot(),
        reply_event,
        "锐评一下我头像",
        sender_user_id=123,
        recent_image_url="https://example.test/recent.png",
    )
    assert (urls, source) == (["https://example.test/quoted.png"], "reply")

    urls, source = await media_context.resolve_context_image_urls(
        ReplyBot(),
        _event(),
        "锐评一下我头像",
        sender_user_id=123,
        recent_image_url="https://example.test/recent.png",
    )
    assert (urls, source) == ([media_context.qq_avatar_url(123)], "avatar")

    urls, source = await media_context.resolve_context_image_urls(
        ReplyBot(),
        _event(),
        "锐评一下这个头像",
        sender_user_id=123,
        recent_image_url="https://example.test/recent.png",
    )
    assert (urls, source) == (["https://example.test/recent.png"], "recent")


async def test_resolves_audio_from_quoted_message():
    class Bot:
        async def get_msg(self, **_kwargs):
            return {
                "message": [
                    {
                        "type": "record",
                        "data": {"url": "https://grouptalk.c2c.qq.com/quoted.amr"},
                    }
                ]
            }

    event = _event(_segment("reply", id="43"))
    assert await media_context.extract_reply_audio_urls(Bot(), event) == [
        "https://grouptalk.c2c.qq.com/quoted.amr"
    ]
