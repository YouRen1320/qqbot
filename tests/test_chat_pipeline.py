"""Synthetic regressions for the approved conversation and delivery boundaries."""

from __future__ import annotations

import asyncio
import time
from dataclasses import fields, replace
from types import SimpleNamespace

import pytest
from nonebot.adapters.onebot.v11 import Message

from qqbot_app import plugin as chat
from qqbot_app.plugin import chat_grounding, chat_reply, conversation, db, outbound, state


@pytest.fixture
async def chat_database(tmp_path, monkeypatch):
    original_db = db._db
    monkeypatch.setattr(db, "_db", None)
    monkeypatch.setattr(db, "_PERSIST_HISTORY", True)
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "chat.db"))
    monkeypatch.setattr(db, "_write_lock", asyncio.Lock())
    containers = (
        state.dialogue_history,
        state.dialogue_thread_id,
        state.dialogue_active_until,
        state.last_bot_reply_at,
        state.dialogue_closed_until,
        state.dialogue_scene_after,
        state.group_recent,
        state.recent_bot_replies,
        state.recent_texts,
        state.dialogue_news_thread,
    )
    for container in containers:
        container.clear()
    token = chat_reply.reply_context.set(None)
    await db.init()
    try:
        yield
    finally:
        if db._background_tasks:
            await asyncio.gather(*tuple(db._background_tasks), return_exceptions=True)
        await db.close()
        chat_reply.reply_context.reset(token)
        for container in containers:
            container.clear()
        db._db = original_db


class Bot:
    self_id = "999"

    def __init__(self, outcome="sent"):
        self.outcome = outcome
        self.sent = []
        self.reply_payload = {}

    async def get_msg(self, **kwargs):
        return self.reply_payload

    async def send(self, event, message):
        self.sent.append(message)
        if self.outcome == "uncertain":
            raise TimeoutError("synthetic timeout")
        return {"message_id": -300}


def event(text, *, message_id=-200, at_me=False, reply=None):
    message = Message(text)
    return SimpleNamespace(
        group_id=100,
        user_id=11,
        message_id=message_id,
        time=int(time.time()),
        sender=SimpleNamespace(card="测试群友", nickname="测试群友"),
        message=message,
        original_message=message,
        reply=reply,
        get_plaintext=lambda: text,
        is_tome=lambda: at_me,
    )


def bind_context(text="测试问题", *, mode="casual"):
    thread_id = conversation.current_thread_id(100, 11)
    chat_reply.reply_context.set(
        chat_reply.ReplyContext(
            100,
            11,
            -200,
            thread_id,
            "direct",
            user_text=text,
            nick="测试群友",
            mode=mode,
        )
    )
    return thread_id


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["sent", "uncertain", "blocked"])
async def test_only_confirmed_send_enters_memory_and_links_signed_ids(chat_database, monkeypatch, outcome):
    bot = Bot(outcome)
    thread_id = bind_context()
    monkeypatch.setattr(
        outbound, "group_send_block_reason", lambda _gid: "bot_muted" if outcome == "blocked" else ""
    )
    memory_hooks = []

    async def hook(context, reply):
        memory_hooks.append(reply)

    receipt = await chat_reply.send_reply(
        bot,
        event("测试问题"),
        "稳是稳，别把自己整迷路了。",
        True,
        11,
        "direct",
        memory_hook=hook,
    )
    assert receipt.status == outcome
    rows = await db.fetch_all("SELECT * FROM chat_exchanges")
    assert len(rows) == 1
    assert rows[0]["source_message_id"] == -200
    assert rows[0]["thread_id"] == thread_id
    assert rows[0]["status"] == outcome
    assert rows[0]["delivery_key"] == receipt.delivery_key
    turns = await db.fetch_all("SELECT * FROM dialogue_turns WHERE role='assistant'")
    if outcome == "sent":
        assert turns[0]["source_message_id"] == -300
        assert turns[0]["exchange_id"] == rows[0]["exchange_id"]
        assert turns[0]["delivery_status"] == "sent"
        assert len(state.dialogue_history[(100, 11)]) == 1
        assert len(memory_hooks) == 1
    else:
        assert not turns
        assert not state.dialogue_history[(100, 11)]
        assert not memory_hooks
    assert len(bot.sent) == (0 if outcome == "blocked" else 1)


@pytest.mark.asyncio
async def test_stop_suppresses_inflight_reply_without_send(chat_database):
    bot = Bot()
    bind_context()
    conversation.close_thread(100, 11)
    receipt = await chat_reply.send_reply(bot, event("测试问题"), "迟到的旧话题。", True, 11)
    assert receipt.status == "blocked"
    assert receipt.error_type == "superseded_thread"
    assert not bot.sent
    assert not state.dialogue_history[(100, 11)]
    rows = await db.fetch_all("SELECT status, guard_reason FROM chat_exchanges")
    assert tuple(rows[0]) == ("blocked", "superseded_thread")


@pytest.mark.asyncio
async def test_stop_during_transport_keeps_archive_without_reopening(chat_database):
    class StopDuringSend(Bot):
        async def send(self, event, message):
            conversation.close_thread(100, 11)
            return {"message_id": -300}

    bind_context()
    receipt = await chat_reply.send_reply(StopDuringSend(), event("测试问题"), "已经在途的回复。", True, 11)
    assert receipt.status == "sent"
    assert not state.dialogue_history[(100, 11)]
    assert not conversation.is_thread_active(100, 11)
    rows = await db.fetch_all("SELECT delivery_status FROM dialogue_turns")
    assert rows[0][0] == "sent"


@pytest.fixture
def quiet_handler(monkeypatch):
    features = replace(chat.FEATURES, **{field.name: False for field in fields(chat.FEATURES)})
    community = replace(
        chat.SETTINGS.community,
        features=replace(chat.SETTINGS.community.features, enabled=False, group_reports=False),
    )
    monkeypatch.setattr(chat, "FEATURES", features)
    monkeypatch.setattr(chat, "SETTINGS", replace(chat.SETTINGS, features=features, community=community))
    monkeypatch.setattr(chat, "can_reply", lambda _gid: (True, ""))
    monkeypatch.setattr(chat, "is_group_enabled", lambda _gid: True)
    monkeypatch.setattr(chat, "_should_speak", lambda _text, _targeted: True)
    monkeypatch.setattr(outbound, "group_send_block_reason", lambda _gid: "")

    async def no_delay(_seconds):
        return None

    monkeypatch.setattr(chat.asyncio, "sleep", no_delay)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["菜单", "/玩法菜单", "／工具菜单", "/隐私菜单", "小火猴，发个菜单"])
async def test_menu_is_terminal_before_agents_and_records_confirmed_real_text(
    chat_database, quiet_handler, monkeypatch, text,
):
    from qqbot_app.plugin import knowledge_agent

    async def forbidden_call(*_args, **_kwargs):
        pytest.fail("menu must not invoke models, agents, or inferred memory")

    monkeypatch.setattr(chat, "chat_completion", forbidden_call)
    monkeypatch.setattr(knowledge_agent, "try_handle", forbidden_call)
    monkeypatch.setattr(chat, "_extract_confirmed_memory", forbidden_call)
    bot = Bot()
    await chat._(bot, event(text))
    assert len(bot.sent) == 1
    rows = await db.fetch_all("SELECT reply_text, mode, status FROM chat_exchanges")
    assert len(rows) == 1
    assert rows[0]["mode"] == "menu" and rows[0]["status"] == "sent"
    assert "菜单" in rows[0]["reply_text"]
    assert rows[0]["reply_text"] in str(bot.sent[0])
    assert chat_reply.reply_context.get() is None


@pytest.mark.asyncio
async def test_menu_send_uncertainty_is_not_retried_or_saved_as_delivered(
    chat_database, quiet_handler,
):
    bot = Bot("uncertain")
    await chat._(bot, event("菜单", at_me=True))
    assert len(bot.sent) == 1
    rows = await db.fetch_all("SELECT status, reply_text FROM chat_exchanges")
    assert len(rows) == 1 and rows[0]["status"] == "uncertain"
    assert "功能菜单" in rows[0]["reply_text"]
    assert not await db.fetch_all("SELECT id FROM dialogue_turns WHERE role='assistant'")


@pytest.mark.asyncio
async def test_menu_respects_disabled_group_and_reply_limits(chat_database, quiet_handler, monkeypatch):
    bot = Bot()
    monkeypatch.setattr(chat, "is_group_enabled", lambda _gid: False)
    await chat._(bot, event("菜单"))
    assert not bot.sent
    monkeypatch.setattr(chat, "is_group_enabled", lambda _gid: True)
    monkeypatch.setattr(chat, "can_reply", lambda _gid: (False, "per_minute_limit"))
    await chat._(bot, event("/玩法菜单", message_id=-201))
    assert not bot.sent
    assert not await db.fetch_all("SELECT exchange_id FROM chat_exchanges")


@pytest.mark.asyncio
async def test_replying_menu_to_another_member_does_not_interrupt(chat_database, quiet_handler):
    bot = Bot()
    bot.reply_payload = {"sender": {"user_id": 22}, "message": "这家店好吃吗"}
    await chat._(bot, event("菜单", reply=SimpleNamespace(message_id=-91)))
    assert not bot.sent
    assert not await db.fetch_all("SELECT exchange_id FROM chat_exchanges")


@pytest.mark.asyncio
async def test_name_address_is_targeted_and_casual_output_is_bounded(
    chat_database, quiet_handler, monkeypatch
):
    prompts = []

    async def completion(messages, **kwargs):
        prompts.append(messages)
        assert kwargs["max_tokens"] == 180
        assert kwargs["continue_on_length"] is False
        return "先说你卡在哪，我接着。先说你卡在哪，我接着。别拿我当万能补丁。" + "多余解释。" * 30

    monkeypatch.setattr(chat, "chat_completion", completion)
    bot = Bot()
    await chat._(bot, event("小火猴帮我看看这问题"))
    assert "没有人正式问你" not in prompts[0][0]["content"]
    rows = await db.fetch_all("SELECT reply_text, addressing, mode FROM chat_exchanges")
    assert rows[0]["addressing"] == "direct"
    assert rows[0]["mode"] == "casual"
    assert len(rows[0]["reply_text"]) <= 120
    assert rows[0]["reply_text"].count("先说你卡在哪") == 1
    assert chat_reply.reply_context.get() is None


@pytest.mark.asyncio
async def test_stop_ack_then_ambient_silence_then_new_direct_request(
    chat_database, quiet_handler, monkeypatch
):
    model_calls = []

    async def completion(messages, **kwargs):
        model_calls.append(messages)
        return "行，接这一个新问题。"

    monkeypatch.setattr(chat, "chat_completion", completion)
    bot = Bot()
    await chat._(bot, event("小火猴别说了"))
    assert len(bot.sent) == 1
    assert not model_calls
    assert conversation.volunteer_suppressed(100, 11)
    await chat._(bot, event("接着跟群友聊游戏", message_id=-201))
    assert len(bot.sent) == 1
    await chat._(bot, event("小火猴，这局怎么打", message_id=-202))
    assert len(model_calls) == 1
    assert "小火猴别说了" not in model_calls[0][0]["content"]


@pytest.mark.asyncio
async def test_news_without_search_never_calls_plain_model(chat_database, quiet_handler, monkeypatch):
    async def forbidden_completion(*args, **kwargs):
        pytest.fail("current news cannot be invented by ordinary chat")

    monkeypatch.setattr(chat, "chat_completion", forbidden_completion)
    bot = Bot()
    await chat._(bot, event("小火猴，给我几条今天的AI新闻"))
    rows = await db.fetch_all("SELECT reply_text, guard_reason FROM chat_exchanges")
    assert rows[0]["reply_text"] == chat_grounding.NEWS_UNVERIFIED_REPLY
    assert rows[0]["guard_reason"] == "news_search_unavailable"


@pytest.mark.asyncio
async def test_same_text_in_distinct_source_events_is_not_dropped(chat_database, quiet_handler):
    bind_context()
    chat._record_user_dialogue(100, 11, "相同的提问", source_message_id=-200)
    chat._record_user_dialogue(100, 11, "相同的提问", source_message_id=-201)
    await asyncio.gather(*tuple(db._background_tasks))
    rows = await db.fetch_all("SELECT source_message_id FROM dialogue_turns WHERE role='user' ORDER BY id")
    assert [row[0] for row in rows] == [-200, -201]


@pytest.mark.asyncio
async def test_news_request_with_image_and_correction_still_requires_sources(
    chat_database,
    quiet_handler,
    monkeypatch,
):
    features = replace(chat.FEATURES, vision=True)
    monkeypatch.setattr(chat, "FEATURES", features)

    async def forbidden_model(*args, **kwargs):
        pytest.fail("news/correction cannot bypass evidence through vision or plain chat")

    monkeypatch.setattr(chat, "chat_completion", forbidden_model)
    monkeypatch.setattr(chat, "vision", SimpleNamespace(describe_many=forbidden_model), raising=False)
    monkeypatch.setattr(chat, "_extract_image_url", lambda _event: "https://example.test/image.png")
    bot = Bot()
    await chat._(bot, event("小火猴，今天AI圈发生了什么"))
    await chat._(bot, event("给我真实版", message_id=-201))
    rows = await db.fetch_all("SELECT reply_text, guard_reason FROM chat_exchanges ORDER BY created_at")
    assert len(rows) == 2
    assert all(row["reply_text"] == chat_grounding.NEWS_UNVERIFIED_REPLY for row in rows)
    assert all(row["guard_reason"] == "news_search_unavailable" for row in rows)


@pytest.mark.parametrize("text", ["今天AI有哪些大事", "给几条AI新闻", "最近的新模型发布是真的吗"])
def test_current_news_requires_sources(text):
    assert chat_grounding.needs_current_sources(text)


@pytest.mark.parametrize(
    "text", ["每日AI新闻功能怎么做", "把新闻改成图片", "你觉得新闻排版怎么样", "这个游戏真难"]
)
def test_feature_discussion_and_banter_do_not_route_to_news(text):
    assert not chat_grounding.needs_current_sources(text)


def test_failed_search_and_attempts_are_not_news_evidence():
    failed = [{"name": "web_search", "result": "失败: 搜索接口出错"}]
    assert (
        chat_grounding.guard_grounded_reply(
            "这十条绝对真实。", "今天的AI新闻", news_request=True, tool_calls=failed
        ).reason
        == "news_without_sources"
    )
    evidence = [{"name": "web_search", "result": "报道日期待核实，来源 https://example.test/news"}]
    result = chat_grounding.guard_grounded_reply(
        "报道日期待核实。", "今天的AI新闻", news_request=True, tool_calls=evidence
    )
    assert "https://example.test/news" in result.text


def test_real_person_and_self_biography_guard_without_breaking_requested_fiction():
    assert (
        chat_grounding.guard_grounded_reply("认得，他天天开那辆车。", "你认得本地的小林吗").reason
        == "unfounded_familiarity"
    )
    assert (
        chat_grounding.guard_grounded_reply("那地方我去过。", "我要出门旅游了").reason
        == "invented_self_biography"
    )
    assert chat_grounding.guard_grounded_reply("我去过一座虚构的城市。", "写个第一人称虚构故事").reason == ""
    assert chat_grounding.guard_grounded_reply("稳如老狗。", "这样做才稳").text == "稳如老狗。"
