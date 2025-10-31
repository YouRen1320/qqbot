from __future__ import annotations

import base64
from types import SimpleNamespace

import pytest

from qqbot_app.plugin import topic_reactions


def test_mj_topic_matching_is_case_insensitive_without_emoji_false_positive():
    for text in (
        "mj",
        "MJ画图",
        "MJv6",
        "mj6.1 提示词",
        "mjmj",
        "tomjerry",
        "聊聊 mj 提示词",
        "Midjourney",
        "mid journey v6",
    ):
        assert topic_reactions.matches_mj_topic(text), text
    for text in ("emoji", "project", "普通聊天"):
        assert not topic_reactions.matches_mj_topic(text), text


@pytest.fixture(autouse=True)
def local_gif(tmp_path, monkeypatch):
    path = tmp_path / "mj.gif"
    path.write_bytes(base64.b64decode("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="))
    monkeypatch.setattr(topic_reactions, "_ASSET_PATH", path)
    topic_reactions._image_segment.cache_clear()
    yield path
    topic_reactions._image_segment.cache_clear()


async def test_missing_gif_allows_normal_chat(local_gif):
    local_gif.unlink()
    assert not await topic_reactions.try_handle(SimpleNamespace(), SimpleNamespace(), "mj")


def test_local_gif_is_sent_as_base64(local_gif):
    payload = local_gif.read_bytes()
    encoded = topic_reactions._image_segment().data["file"].removeprefix("base64://")
    assert base64.b64decode(encoded) == payload


@pytest.mark.asyncio
async def test_mj_reaction_sends_once_then_consumes_messages_during_cooldown(monkeypatch):
    sent = []

    async def fake_send_group(bot, group_id, message, **kwargs):
        sent.append((bot, group_id, message, kwargs))
        return {"message_id": 900}

    monkeypatch.setattr(topic_reactions.outbound, "send_group", fake_send_group)
    monkeypatch.setattr(topic_reactions, "can_reply", lambda _gid: (True, "ok"))
    monkeypatch.setattr(
        topic_reactions,
        "_SETTINGS",
        SimpleNamespace(mj_reaction_cooldown_seconds=30),
    )
    topic_reactions._last_sent_at.clear()
    bot = SimpleNamespace(self_id=100000002)
    first = SimpleNamespace(group_id=100000001, user_id=123, message_id=10)
    second = SimpleNamespace(group_id=100000001, user_id=456, message_id=11)

    assert await topic_reactions.try_handle(bot, first, "MJ画图", now=100.0)
    assert await topic_reactions.try_handle(bot, second, "mj", now=110.0)

    assert len(sent) == 1
    assert sent[0][1] == 100000001
    assert sent[0][3]["source"] == "topic_reactions.mj"
    assert sent[0][3]["delivery_key"] == "mj-reaction:100000001:10"


@pytest.mark.asyncio
async def test_mj_reaction_without_cooldown_sends_once_for_each_message(monkeypatch):
    sent = []

    async def fake_send_group(bot, group_id, message, **kwargs):
        sent.append((group_id, kwargs["delivery_key"]))
        return {"message_id": 900 + len(sent)}

    monkeypatch.setattr(topic_reactions.outbound, "send_group", fake_send_group)
    monkeypatch.setattr(topic_reactions, "can_reply", lambda _gid: (True, "ok"))
    monkeypatch.setattr(
        topic_reactions,
        "_SETTINGS",
        SimpleNamespace(mj_reaction_cooldown_seconds=0),
    )
    topic_reactions._last_sent_at.clear()
    bot = SimpleNamespace(self_id=100000002)
    first = SimpleNamespace(group_id=100000001, user_id=123, message_id=10)
    second = SimpleNamespace(group_id=100000001, user_id=456, message_id=11)

    assert await topic_reactions.try_handle(bot, first, "MJ画图", now=100.0)
    assert await topic_reactions.try_handle(bot, second, "mj", now=100.0)

    assert sent == [
        (100000001, "mj-reaction:100000001:10"),
        (100000001, "mj-reaction:100000001:11"),
    ]


@pytest.mark.asyncio
async def test_mj_reaction_ignores_bot_itself(monkeypatch):
    async def fail_send(*_args, **_kwargs):
        raise AssertionError("self message must not be sent")

    monkeypatch.setattr(topic_reactions.outbound, "send_group", fail_send)
    bot = SimpleNamespace(self_id=100000002)
    event = SimpleNamespace(group_id=100000001, user_id=100000002, message_id=10)
    assert not await topic_reactions.try_handle(bot, event, "mj", now=100.0)
