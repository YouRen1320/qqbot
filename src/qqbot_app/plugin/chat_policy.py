"""Pure, deterministic routing policies for ordinary group chat."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from .router import pick_model


class ChatMode(StrEnum):
    CASUAL = "casual"
    DETAILED = "detailed"
    TOOL = "tool"


ThinkingMode = Literal["disabled", "enabled"]
DeliveryMode = Literal["auto", "direct", "quote"]
StyleProfile = Literal["grok_casual", "serious", "tool"]


@dataclass(frozen=True)
class ChatDecision:
    mode: ChatMode
    reason: str
    detail_requested: bool = False
    tool_intent: bool = False


@dataclass(frozen=True)
class ReplyPolicy:
    profile: Literal["default", "pro", "agent"]
    thinking: ThinkingMode
    reasoning_effort: str | None
    temperature: float | None
    max_tokens: int | None
    max_chars: int | None
    history_messages: int | None
    group_context_messages: int | None
    include_group_context: bool
    include_long_memory: bool
    use_tools: bool
    delivery_mode: DeliveryMode
    force_single_paragraph: bool
    style_profile: StyleProfile
    request_timeout_seconds: float | None
    max_provider_fallbacks: int | None
    max_keys_per_provider: int | None
    provider_retries: int | None


CASUAL_POLICY = ReplyPolicy(
    profile="default",
    thinking="disabled",
    reasoning_effort=None,
    temperature=None,
    max_tokens=180,
    max_chars=120,
    history_messages=6,
    group_context_messages=6,
    include_group_context=True,
    include_long_memory=False,
    use_tools=False,
    delivery_mode="auto",
    force_single_paragraph=True,
    style_profile="grok_casual",
    request_timeout_seconds=18.0,
    max_provider_fallbacks=1,
    max_keys_per_provider=1,
    provider_retries=0,
)

DETAILED_POLICY = ReplyPolicy(
    profile="pro",
    thinking="enabled",
    reasoning_effort="high",
    temperature=None,
    max_tokens=1200,
    max_chars=None,
    history_messages=12,
    group_context_messages=12,
    include_group_context=True,
    include_long_memory=True,
    use_tools=False,
    delivery_mode="quote",
    force_single_paragraph=False,
    style_profile="serious",
    request_timeout_seconds=45.0,
    max_provider_fallbacks=1,
    max_keys_per_provider=1,
    provider_retries=0,
)

TOOL_POLICY = ReplyPolicy(
    profile="agent",
    thinking="enabled",
    reasoning_effort="high",
    temperature=None,
    max_tokens=1000,
    max_chars=None,
    history_messages=12,
    group_context_messages=12,
    include_group_context=True,
    include_long_memory=True,
    use_tools=True,
    delivery_mode="quote",
    force_single_paragraph=False,
    style_profile="tool",
    request_timeout_seconds=60.0,
    max_provider_fallbacks=1,
    max_keys_per_provider=1,
    provider_retries=0,
)

# These budgets remain available to existing offline callers of the policy helper.
# Production chat always uses the unified policy; operational rollback uses the
# previous image rather than restoring a parallel context/delivery strategy.
LEGACY_CASUAL_POLICY = ReplyPolicy(
    profile="default",
    thinking="enabled",
    reasoning_effort="high",
    temperature=None,
    max_tokens=None,
    max_chars=None,
    history_messages=None,
    group_context_messages=None,
    include_group_context=True,
    include_long_memory=True,
    use_tools=False,
    delivery_mode="auto",
    force_single_paragraph=True,
    style_profile="grok_casual",
    request_timeout_seconds=None,
    max_provider_fallbacks=None,
    max_keys_per_provider=None,
    provider_retries=None,
)

LEGACY_DETAILED_POLICY = ReplyPolicy(
    profile="pro",
    thinking="enabled",
    reasoning_effort="high",
    temperature=None,
    max_tokens=None,
    max_chars=None,
    history_messages=None,
    group_context_messages=None,
    include_group_context=True,
    include_long_memory=True,
    use_tools=False,
    delivery_mode="quote",
    force_single_paragraph=False,
    style_profile="serious",
    request_timeout_seconds=None,
    max_provider_fallbacks=None,
    max_keys_per_provider=None,
    provider_retries=None,
)

LEGACY_TOOL_POLICY = ReplyPolicy(
    profile="agent",
    thinking="enabled",
    reasoning_effort="high",
    temperature=None,
    max_tokens=None,
    max_chars=None,
    history_messages=None,
    group_context_messages=None,
    include_group_context=True,
    include_long_memory=True,
    use_tools=True,
    delivery_mode="quote",
    force_single_paragraph=False,
    style_profile="tool",
    request_timeout_seconds=None,
    max_provider_fallbacks=None,
    max_keys_per_provider=None,
    provider_retries=None,
)

DETAIL_REQUEST_PATTERNS = (
    "详细",
    "展开",
    "讲清楚",
    "多讲",
    "细说",
    "深入",
    "源码",
    "代码",
    "增加细节",
    "补充细节",
    "丰富细节",
    "更多细节",
    "扩写",
    "续写",
    "完善提示词",
    "修改提示词",
    "优化提示词",
)

_TOOL_DISCUSSION_MARKERS = ("觉得", "机制", "合理", "怎么看", "为什么", "是什么", "好不好")
_TARGETED_TOOL_RE = re.compile(
    r"(?:(?:解除禁言|禁言|闭麦|踢出|踢了|设置管理员|取消管理员)"
    r".{0,24}(?:\[CQ:at,qq=\d+\]|@\S+|QQ\s*\d+|qq\s*\d+|\d{5,12}|"
    r"我|自己|本人|他|她|这个人|那个人)|"
    r"(?:把|给)?(?:我|自己|本人).{0,8}(?:禁言|闭麦))"
)
_DIRECT_TOOL_PATTERNS = (
    "撤回这条",
    "撤回这句",
    "删掉这条",
    "给我头衔",
    "改头衔",
    "改群名片",
    "换群头像",
    "发公告",
    "搜索一下",
    "搜一下",
    "查一下",
    "画一张",
    "生图",
    "生成图片",
    "根据此图",
    "根据这图",
    "按此图",
    "按这图",
    "参考此图",
    "参考这图",
    "改一下",
    "p一下",
    "P一下",
    "p成",
    "P成",
    "全员禁言",
    "全体禁言",
    "闭群",
    "改群名",
    "群名改成",
    "群名改为",
    "设置群名",
    "设为精华",
    "设精华",
    "设精",
    "上传群文件",
    "传到群文件",
    "发到群文件",
    "戳一戳",
    "戳他",
    "戳她",
    "群成员概况",
    "群里有多少人",
    "谁在群里",
    "群荣誉",
    "谁是龙王",
    "合并转发",
    "转达管理员",
    "私信管理员",
    "私信转达",
)


def _contains(text: str, patterns: tuple[str, ...]) -> bool:
    normalized = "".join(text.strip().split())
    return any(pattern in normalized for pattern in patterns)


def has_explicit_detail_request(text: str) -> bool:
    return _contains(text.lower(), DETAIL_REQUEST_PATTERNS)


def has_tool_intent(text: str) -> bool:
    """Require an action phrase and target/generation intent, not a bare tool-related noun."""
    normalized = " ".join(text.strip().split())
    if any(marker in normalized for marker in _TOOL_DISCUSSION_MARKERS):
        return False
    return bool(_TARGETED_TOOL_RE.search(normalized)) or any(
        pattern in normalized for pattern in _DIRECT_TOOL_PATTERNS
    )


def classify_chat(
    text: str,
    *,
    at_me: bool,
    group_tools_enabled: bool,
) -> ChatDecision:
    """Classify model and tool needs without application-level safety overrides."""
    if at_me and group_tools_enabled and has_tool_intent(text):
        return ChatDecision(mode=ChatMode.TOOL, reason="explicit_tool_intent", tool_intent=True)

    detail_requested = has_explicit_detail_request(text)
    if detail_requested or pick_model(text, at_me) == "pro":
        reason = "explicit_detail" if detail_requested else "complex_request"
        return ChatDecision(
            mode=ChatMode.DETAILED,
            reason=reason,
            detail_requested=detail_requested,
        )
    return ChatDecision(mode=ChatMode.CASUAL, reason="ordinary_chat")


def policy_for_decision(decision: ChatDecision, *, optimized: bool = True) -> ReplyPolicy:
    """Map model-backed decisions to immutable request and output policies."""
    if not optimized:
        if decision.mode is ChatMode.CASUAL:
            return LEGACY_CASUAL_POLICY
        if decision.mode is ChatMode.DETAILED:
            return LEGACY_DETAILED_POLICY
        if decision.mode is ChatMode.TOOL:
            return LEGACY_TOOL_POLICY
        raise ValueError(f"unsupported decision mode: {decision.mode}")
    if decision.mode is ChatMode.CASUAL:
        return CASUAL_POLICY
    if decision.mode is ChatMode.DETAILED:
        return DETAILED_POLICY
    if decision.mode is ChatMode.TOOL:
        return TOOL_POLICY
    raise ValueError(f"unsupported decision mode: {decision.mode}")
