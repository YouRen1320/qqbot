"""Deterministic chat routing contracts."""

from qqbot_app.plugin.chat_policy import (
    CASUAL_POLICY,
    DETAILED_POLICY,
    LEGACY_CASUAL_POLICY,
    LEGACY_DETAILED_POLICY,
    LEGACY_TOOL_POLICY,
    TOOL_POLICY,
    ChatMode,
    classify_chat,
    policy_for_decision,
)


def _classify(text: str, *, at_me: bool = True, tools: bool = True):
    return classify_chat(
        text,
        at_me=at_me,
        group_tools_enabled=tools,
    )


def test_short_at_is_casual():
    assert _classify("在吗").mode is ChatMode.CASUAL
    assert _classify("打王者吗").mode is ChatMode.CASUAL


def test_explicit_detail_is_detailed():
    decision = _classify("详细说")
    assert decision.mode is ChatMode.DETAILED
    assert decision.detail_requested
    assert policy_for_decision(decision) is DETAILED_POLICY


def test_prompt_expansion_language_is_detailed():
    for text in (
        "修改提示词，要求增加细节整个菜市场的各种场景",
        "把这段扩写一下",
        "补充细节",
        "丰富细节",
        "给我更多细节",
        "完善提示词",
        "优化提示词",
        "从这里续写",
    ):
        decision = _classify(text)
        assert decision.mode is ChatMode.DETAILED, text
        assert decision.detail_requested, text


def test_complex_code_question_is_detailed():
    decision = _classify("这段 Python 为什么报错，详细说")
    assert decision.mode is ChatMode.DETAILED


def test_plain_admin_word_is_not_tool_intent():
    assert _classify("管理员在吗").mode is ChatMode.CASUAL
    assert _classify("你觉得禁言这个机制合理吗").mode is not ChatMode.TOOL


def test_explicit_mute_request_is_tool():
    decision = _classify("禁言 QQ 123 十分钟")
    assert decision.mode is ChatMode.TOOL
    assert decision.tool_intent
    assert policy_for_decision(decision) is TOOL_POLICY


def test_onebot_at_marker_counts_as_grounded_tool_target():
    decision = _classify("禁言 [CQ:at,qq=123456] 十分钟")
    assert decision.mode is ChatMode.TOOL


def test_explicit_self_mute_request_is_tool_intent():
    assert _classify("禁言我一分钟").mode is ChatMode.TOOL
    assert _classify("把我闭麦一分钟").mode is ChatMode.TOOL


def test_generation_request_is_tool_but_related_nouns_are_not():
    assert _classify("画一张江南头像").mode is ChatMode.TOOL
    assert _classify("画师是谁").mode is not ChatMode.TOOL
    assert _classify("这个头像怎么样").mode is not ChatMode.TOOL


def test_new_group_capabilities_route_to_tools():
    for text in (
        "开启全员禁言",
        "把群名改成群雄逐鹿",
        "把这条设为精华",
        "上传到群文件",
        "戳他一下",
        "群里有多少人",
        "谁是龙王",
        "用合并转发发出去",
        "私信转达给管理员",
    ):
        assert _classify(text).mode is ChatMode.TOOL, text


def test_tools_must_be_enabled_and_message_must_address_bot():
    assert _classify("禁言 QQ 123 十分钟", tools=False).mode is not ChatMode.TOOL
    assert _classify("禁言 QQ 123 十分钟", at_me=False).mode is not ChatMode.TOOL


def test_crisis_adjacent_phrases_route_normally():
    # 自杀危机检测已按群主要求整体移除；相关表述走普通聊天路由
    assert _classify("游戏里跳楼怎么操作").mode is ChatMode.CASUAL
    assert _classify("新闻里有人跳楼").mode is ChatMode.CASUAL
    assert _classify("跳楼机好玩吗").mode is ChatMode.CASUAL


def test_reply_policy_contracts_are_explicit():
    assert CASUAL_POLICY.thinking == "disabled"
    assert CASUAL_POLICY.reasoning_effort is None
    assert CASUAL_POLICY.temperature is None
    assert CASUAL_POLICY.max_tokens == 180
    assert CASUAL_POLICY.max_chars == 120
    assert CASUAL_POLICY.history_messages == 6
    assert CASUAL_POLICY.group_context_messages == 6
    assert not CASUAL_POLICY.include_long_memory
    assert not CASUAL_POLICY.use_tools
    assert CASUAL_POLICY.delivery_mode == "auto"
    assert CASUAL_POLICY.style_profile == "grok_casual"
    assert CASUAL_POLICY.request_timeout_seconds == 18
    assert CASUAL_POLICY.max_provider_fallbacks == 1
    assert CASUAL_POLICY.max_keys_per_provider == 1
    assert CASUAL_POLICY.provider_retries == 0

    assert DETAILED_POLICY.thinking == "enabled"
    assert DETAILED_POLICY.reasoning_effort == "high"
    assert DETAILED_POLICY.temperature is None
    assert DETAILED_POLICY.max_tokens == 1200
    assert DETAILED_POLICY.max_chars is None
    assert DETAILED_POLICY.history_messages == 12
    assert DETAILED_POLICY.group_context_messages == 12
    assert DETAILED_POLICY.include_long_memory
    assert DETAILED_POLICY.delivery_mode == "quote"
    assert DETAILED_POLICY.request_timeout_seconds == 45

    assert TOOL_POLICY.thinking == "enabled"
    assert TOOL_POLICY.reasoning_effort == "high"
    assert TOOL_POLICY.temperature is None
    assert TOOL_POLICY.max_tokens == 1000
    assert TOOL_POLICY.history_messages == 12
    assert TOOL_POLICY.group_context_messages == 12
    assert TOOL_POLICY.include_long_memory
    assert TOOL_POLICY.use_tools
    assert TOOL_POLICY.delivery_mode == "quote"
    assert TOOL_POLICY.style_profile == "tool"


def test_legacy_switch_restores_previous_request_policies():
    assert policy_for_decision(_classify("在吗"), optimized=False) is LEGACY_CASUAL_POLICY
    assert policy_for_decision(_classify("详细说"), optimized=False) is LEGACY_DETAILED_POLICY
    assert policy_for_decision(_classify("禁言 QQ 123 十分钟"), optimized=False) is LEGACY_TOOL_POLICY
    assert LEGACY_CASUAL_POLICY.thinking == "enabled"
    assert LEGACY_CASUAL_POLICY.history_messages is None
    assert LEGACY_CASUAL_POLICY.group_context_messages is None
    assert LEGACY_CASUAL_POLICY.max_provider_fallbacks is None
    assert LEGACY_CASUAL_POLICY.max_keys_per_provider is None
