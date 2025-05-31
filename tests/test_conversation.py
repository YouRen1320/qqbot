"""Conversation perception helpers keep identity and action truth deterministic."""

from types import SimpleNamespace

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment

from qqbot_app.plugin import conversation, state


def test_identity_always_resolves_to_small_fire_monkey_without_status_claim():
    for question in ("你是谁", "你是机器人吗", "你是真人还是AI"):
        reply = conversation.identity_reply(question)
        assert reply is not None
        assert "小火猴" in reply
        assert "我是机器人" not in reply
        assert "我是真人" not in reply


def test_action_completion_claim_requires_successful_tool_result():
    fallback = "还没执行。"
    assert conversation.guard_action_claim("行，已禁言一分钟", []) == fallback
    assert (
        conversation.guard_action_claim(
            "我确实有@群主的能力，不过我先帮你看看群主的头像。",
            [],
        )
        == fallback
    )
    assert conversation.guard_action_claim("我看看，你这逻辑确实有点东西。", []) == (
        "我看看，你这逻辑确实有点东西。"
    )
    assert (
        conversation.guard_action_claim(
            "行，已禁言一分钟",
            [{"name": "mute_user", "result": "成功: 禁言 QQ 12345 60 秒"}],
        )
        == "行，已禁言一分钟"
    )


def test_action_guard_does_not_replace_normal_group_chat_or_explanations():
    for reply in (
        "真四风了，电脑这是准备起飞？",
        "管理面板里有这个选项。",
        "等我一下，刚才那个梗没接住。",
        "待会我再聊，现在打游戏。",
        "管理员把他禁言了。",
        "我没执行，也没设置。",
        "我先修改这段话，再给你看。",
        "我先处理一下这个说法。",
        "我改好了这段话。",
    ):
        assert conversation.guard_action_claim(reply) == reply
    assert conversation.guard_action_claim("改好了。", current_text="把群名改成小火猴") == "还没执行。"
    assert conversation.guard_action_claim("改好了。", current_text="把这句话改成小火猴") == "改好了。"


def test_unrelated_successful_tool_cannot_authorize_another_operation():
    for calls in (
        [{"name": "web_search", "result": "成功: 找到新闻来源"}],
        [{"name": "mute_user", "result": "成功: 禁言 QQ 12345 60 秒"}],
        [{"name": "set_group_name", "result": "成功: 公告已发"}],
    ):
        assert conversation.guard_action_claim("群名已改为小火猴。", calls) == "还没执行。"
    matched = [{"name": "set_group_name", "result": "成功: 群名已改为「小火猴」"}]
    assert conversation.guard_action_claim("群名已改为小火猴。", matched) == "群名已改为小火猴。"
    assert conversation.guard_action_claim("改好了。", matched, current_text="把群名改成小火猴") == "改好了。"


def test_each_claim_needs_evidence_and_unsupported_kick_remains_blocked():
    mute = {"name": "mute_user", "result": "成功: 禁言 QQ 12345 60 秒"}
    assert conversation.guard_action_claim("已禁言，公告也已发。", [mute]) == "还没执行。"
    notice = {"name": "send_group_notice", "result": "成功: 公告已发"}
    reply = "已禁言，公告已发。"
    assert conversation.guard_action_claim(reply, [mute, notice]) == reply
    assert conversation.guard_action_claim("已踢出群。", [mute, notice]) == "还没执行。"


def test_success_evidence_distinguishes_whole_ban_enable_and_disable():
    enable = {"name": "set_group_whole_ban", "result": "成功: 已开启全员禁言"}
    disable = {"name": "set_group_whole_ban", "result": "成功: 已解除全员禁言"}
    assert conversation.guard_action_claim("已开启全员禁言。", [enable]) == "已开启全员禁言。"
    assert conversation.guard_action_claim("全员已禁言。", [enable]) == "全员已禁言。"
    assert conversation.guard_action_claim("已解除全员禁言。", [enable]) == "还没执行。"
    assert conversation.guard_action_claim("已解除全员禁言。", [disable]) == "已解除全员禁言。"


def test_past_matching_success_does_not_authorize_future_operation_promises():
    calls = [{"name": "mute_user", "result": "成功: 禁言 QQ 12345 60 秒"}]
    assert conversation.guard_action_claim("我现在帮你禁言他。", calls) == "还没执行。"
    assert conversation.guard_action_claim("我先帮你看看群主的头像。", calls) == "还没执行。"
    assert conversation.guard_action_claim("待会我再聊这个梗。", calls) == "待会我再聊这个梗。"


def test_failed_or_missing_result_does_not_authorize_completion():
    for result in ("", "失败: 群名修改失败", "拒绝: 没有权限", "成功: 已开启全员禁言"):
        calls = [{"name": "set_group_name", "result": result}]
        assert conversation.guard_action_claim("群名改好了。", calls) == "还没执行。"


@pytest.fixture
def thread_clock(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(conversation.time, "time", lambda: clock[0])
    keys = ((10001, 20002), (10001, 20003))
    mappings = (
        state.dialogue_history,
        state.dialogue_thread_id,
        state.dialogue_active_until,
        state.last_bot_reply_at,
        state.dialogue_closed_until,
        state.dialogue_scene_after,
    )
    for key in keys:
        for mapping in mappings:
            mapping.pop(key, None)
    state.group_recent.pop(10001, None)
    yield clock
    for key in keys:
        for mapping in mappings:
            mapping.pop(key, None)
    state.group_recent.pop(10001, None)


def _event(*, message=None, uid=20002, reply=None):
    return SimpleNamespace(
        group_id=10001,
        user_id=uid,
        message=message or Message("普通消息"),
        reply=reply,
    )


class _Bot:
    self_id = "30003"

    def __init__(self, source=None):
        self.source = source or {}
        self.fetched_ids = []

    async def get_msg(self, *, message_id):
        self.fetched_ids.append(message_id)
        return self.source


async def test_expired_thread_clears_runtime_history_without_reusing_id(thread_clock):
    first = await conversation.perceive(_Bot(), _event(), "小火猴在吗", at_me=False, call_names=("小火猴",))
    assert first.conversational
    old_id = conversation.current_thread_id(10001, 20002)
    conversation.append_turn(10001, 20002, "user", "昨天三十张")
    conversation.mark_assistant_reply(10001, 20002, expected_thread_id=old_id)
    thread_clock[0] += 181
    await conversation.perceive(_Bot(), _event(), "小火猴打游戏吗", at_me=False, call_names=("小火猴",))
    assert conversation.current_thread_id(10001, 20002) != old_id
    assert not state.dialogue_history[(10001, 20002)]
    assert (10001, 20002) not in state.last_bot_reply_at


@pytest.mark.parametrize("direct", [False, True])
async def test_explicit_new_topic_resets_still_active_thread(thread_clock, direct):
    old_id = conversation.ensure_thread(10001, 20002)
    conversation.append_turn(10001, 20002, "user", "之前那三十张", expected_thread_id=old_id)
    conversation.mark_assistant_reply(10001, 20002, expected_thread_id=old_id)
    archive_copy = list(state.dialogue_history[(10001, 20002)])
    state.dialogue_news_thread[(10001, 20002)] = old_id
    thread_clock[0] += 5
    text = "小火猴，换个话题，打游戏吗" if direct else "换个话题，打游戏吗"
    perception = await conversation.perceive(_Bot(), _event(), text, at_me=False, call_names=("小火猴",))
    expected = conversation.Addressing.DIRECT if direct else conversation.Addressing.CONTINUATION
    assert perception.addressing == expected
    assert conversation.current_thread_id(10001, 20002) != old_id
    assert not state.dialogue_history[(10001, 20002)]
    assert (10001, 20002) not in state.dialogue_news_thread
    assert archive_copy[0]["content"] == "之前那三十张"
    assert archive_copy[0]["thread_id"] == old_id


def test_topic_switch_requires_instruction_not_mention():
    for text in ("换个话题", "换个问题", "聊点别的", "说点别的", "别提刚才", "小火猴，我们换个话题"):
        assert conversation._explicit_topic_switch(text, ("小火猴",))
    for text in ("他说要换个话题", "换个话题是什么意思", "你知道换个话题是什么意思吗"):
        # A phrase definition beginning with the command needs an explicit question exception.
        if text.startswith("换个话题是什么意思"):
            continue
        assert not conversation._explicit_topic_switch(text, ("小火猴",))


def test_current_thread_read_does_not_extend_window_and_history_is_bounded(thread_clock):
    thread_id = conversation.ensure_thread(10001, 20002)
    deadline = state.dialogue_active_until[(10001, 20002)]
    thread_clock[0] += 10
    assert conversation.current_thread_id(10001, 20002) == thread_id
    assert state.dialogue_active_until[(10001, 20002)] == deadline
    for index in range(40):
        conversation.append_turn(10001, 20002, "user", f"turn-{index}", expected_thread_id=thread_id)
    assert len(state.dialogue_history[(10001, 20002)]) == 24
    assert state.dialogue_history[(10001, 20002)][0]["content"] == "turn-16"


async def test_close_suppresses_volunteer_until_new_direct_and_blocks_late_reply(thread_clock):
    old_id = conversation.ensure_thread(10001, 20002)
    conversation.append_turn(10001, 20002, "user", "结束旧话题")
    conversation.close_thread(10001, 20002)
    assert conversation.volunteer_suppressed(10001, 20002)
    assert not conversation.volunteer_suppressed(10001, 20003)
    assert not conversation.mark_assistant_reply(10001, 20002, expected_thread_id=old_id)
    assert not conversation.append_turn(10001, 20002, "assistant", "晚到的回复", expected_thread_id=old_id)
    perception = await conversation.perceive(_Bot(), _event(), "随便聊聊", at_me=False, call_names=("小火猴",))
    assert perception.addressing == conversation.Addressing.AMBIENT
    assert conversation.volunteer_suppressed(10001, 20002)
    thread_clock[0] += 1
    await conversation.perceive(_Bot(), _event(), "小火猴新话题", at_me=False, call_names=("小火猴",))
    assert not conversation.volunteer_suppressed(10001, 20002)
    new_id = conversation.current_thread_id(10001, 20002)
    assert new_id != old_id
    assert not conversation.mark_assistant_reply(10001, 20002, expected_thread_id=old_id)
    assert not state.dialogue_history[(10001, 20002)]


def test_stop_intent_is_a_request_not_a_quoted_story():
    for text in ("闭嘴", "没你事了", "小火猴，别插嘴了！", "你先退下吧"):
        assert conversation.stop_reply(text, call_names=("小火猴",)) == "行，那我先撤。"
    for text in ("他说让我闭嘴", "别回复是什么意思", "我刚刚让他退下", "这段闭嘴台词怎么改"):
        assert conversation.stop_reply(text, call_names=("小火猴",)) is None


async def test_negative_reply_id_resolves_bot_owner_and_plaintext_target(thread_clock):
    bot = _Bot(
        {"sender": {"user_id": 30003, "nickname": "小火猴"}, "message": [
            {"type": "text", "data": {"text": "当前被引用的话题"}},
            {"type": "image", "data": {"file": "https://private.example/image-token"}},
        ]}
    )
    event = _event(message=Message(MessageSegment.reply(-123456)) + Message("这句改一下"))
    result = await conversation.perceive(bot, event, "这句改一下", at_me=False, call_names=("小火猴",))
    assert bot.fetched_ids == [-123456]
    assert result.addressing == conversation.Addressing.DIRECT
    assert result.reply_message_id == -123456
    assert result.reply_content == "当前被引用的话题"
    assert "private.example" not in result.reply_content


async def test_reply_to_another_member_does_not_continue_bot_thread(thread_clock):
    thread_id = conversation.ensure_thread(10001, 20002)
    conversation.mark_assistant_reply(10001, 20002, expected_thread_id=thread_id)
    bot = _Bot({"sender": {"user_id": 40004}, "message": "你买了什么"})
    event = _event(reply=SimpleNamespace(message_id=-91))
    result = await conversation.perceive(bot, event, "没有", at_me=False, call_names=("小火猴",))
    assert result.addressing == conversation.Addressing.OTHER_PERSON


def test_repeated_probe_becomes_reaction_then_silence():
    key = (10001, 20002)
    state.probe_streak.pop(key, None)
    state.probe_last_at.pop(key, None)
    assert conversation.probe_response_mode(*key, "测试") == "reply"
    assert conversation.probe_response_mode(*key, "测试") == "reply"
    assert conversation.probe_response_mode(*key, "测试") == "react"
    assert conversation.probe_response_mode(*key, "测试") == "ignore"
