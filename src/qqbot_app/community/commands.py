"""Deterministic community command parsing; no model decides state changes."""

from __future__ import annotations

import re

from ..help_menu import resolve_menu_page
from .event_commands import parse_event_command
from .extended_commands import EXTENDED_PREFIXES, parse_extended_command
from .models import CommunityCommand

_EXACT_PRIVACY_COMMANDS: dict[str, tuple[str, dict[str, bool]]] = {
    "隐私": ("status", {}),
    "隐私状态": ("status", {}),
    "群报退出": ("update", {"include_in_reports": False, "allow_public_quotes": False}),
    "群报加入": ("update", {"include_in_reports": True, "allow_public_quotes": True}),
    "名场面退出": ("update", {"allow_highlights": False}),
    "名场面加入": ("update", {"allow_highlights": True}),
    "统计退出": ("update", {"allow_public_stats": False}),
    "统计加入": ("update", {"allow_public_stats": True}),
    "角色卡关闭": ("update", {"allow_profile_card": False}),
    "角色卡开启": ("update", {"allow_profile_card": True}),
    "主动互动关闭": ("update", {"allow_proactive_interaction": False}),
    "主动互动开启": ("update", {"allow_proactive_interaction": True}),
    "清除社区画像": ("clear_profile", {}),
    "导出我的社区数据": ("export", {}),
}

_NATURAL_PRIVACY: tuple[tuple[re.Pattern[str], dict[str, bool]], ...] = (
    (
        re.compile(r"^(?:小火猴[，, ]*)?(?:以后)?不要在群报(?:里)?引用我[。！! ]*$"),
        {"allow_public_quotes": False},
    ),
    (
        re.compile(r"^(?:小火猴[，, ]*)?(?:以后)?别收录我的消息[。！! ]*$"),
        {"allow_highlights": False},
    ),
    (
        re.compile(r"^(?:小火猴[，, ]*)?不要主动(?:叫|找|互动)我[。！! ]*$"),
        {"allow_proactive_interaction": False},
    ),
    (
        re.compile(r"^(?:小火猴[，, ]*)?不要公开我的(?:角色卡|成就卡)[。！! ]*$"),
        {"allow_profile_card": False},
    ),
    (
        re.compile(r"^(?:小火猴[，, ]*)?恢复群报[。！! ]*$"),
        {"include_in_reports": True, "allow_public_quotes": True},
    ),
)

_KNOWN_PREFIXES = (
    "隐私",
    "群报退出",
    "群报加入",
    "名场面退出",
    "名场面加入",
    "名场面",
    "群报",
    "统计退出",
    "统计加入",
    "角色卡关闭",
    "角色卡开启",
    "主动互动",
    "清除社区画像",
    "导出我的社区数据",
    "社区状态",
    "社区任务",
    "社区审计",
    "活动",
    "报名",
    "取消报名",
    "我请假",
    "签到",
    *EXTENDED_PREFIXES,
)

_CATEGORY_ALIASES = {
    "爆笑现场": "funny",
    "游戏高光": "gaming",
    "神级预言": "prediction",
    "温暖时刻": "wholesome",
    "实用答疑": "helpful",
    "群内成就": "achievement",
    "经典语录": "quote",
    "其他": "other",
}

# 无斜杠纠错只对"几乎不可能出现在普通聊天里"的命令族开启
_NO_SLASH_HINT_PREFIXES = (
    "群报",
    "名场面",
    "社区状态",
    "社区任务",
    "社区审计",
    "隐私",
    "统计加入",
    "统计退出",
    "角色卡",
    "主动互动",
    "清除社区画像",
    "导出我的社区数据",
)


def _parse_highlight(value: str) -> CommunityCommand | None:
    if value == "收录名场面":
        return CommunityCommand("highlight", "nominate", requires_reply_target=True)
    match = re.fullmatch(r"名场面 (收录|直接收录)(?: (.{1,20}))?", value)
    if match:
        category_text = (match.group(2) or "").strip()
        category = _CATEGORY_ALIASES.get(category_text, "") if category_text else ""
        if category_text and not category:
            return CommunityCommand("highlight", "invalid", {"reason": "不存在这个分类"})
        return CommunityCommand(
            "highlight",
            "publish_direct" if match.group(1) == "直接收录" else "nominate",
            {"category": category} if category else {},
            requires_reply_target=True,
        )
    if value in {"名场面", "名场面 最近"}:
        return CommunityCommand("highlight", "recent")
    if value == "名场面 随机":
        return CommunityCommand("highlight", "random")
    if value == "名场面 我的":
        return CommunityCommand("highlight", "mine")
    match = re.fullmatch(r"名场面 (投票|撤票|删除) (\d{1,12})", value)
    if match:
        actions = {"投票": "vote", "撤票": "unvote", "删除": "remove"}
        return CommunityCommand("highlight", actions[match.group(1)], {"highlight_id": int(match.group(2))})
    match = re.fullmatch(r"名场面 (拒绝|移除) (\d{1,12})(?: (.{1,120}))?", value)
    if match:
        return CommunityCommand(
            "highlight",
            "reject" if match.group(1) == "拒绝" else "admin_remove",
            {"highlight_id": int(match.group(2)), "reason": (match.group(3) or "").strip()},
        )
    match = re.fullmatch(r"名场面 (\d{1,12})", value)
    if match:
        return CommunityCommand("highlight", "detail", {"highlight_id": int(match.group(1))})
    match = re.fullmatch(r"名场面 搜索 (.{1,80})", value)
    if match:
        return CommunityCommand("highlight", "search", {"query": match.group(1).strip()})
    match = re.fullmatch(r"名场面 分类 (.{1,20})", value)
    if match:
        category = _CATEGORY_ALIASES.get(match.group(1).strip())
        if category:
            return CommunityCommand("highlight", "category", {"category": category})
        return CommunityCommand("highlight", "invalid", {"reason": "不存在这个分类"})
    return None


def _parse_report(value: str) -> CommunityCommand | None:
    actions = {
        "群报 今天": "view_today",
        "群报 本周": "view_week",
        "群报 生成今天": "generate_today",
        "群报 生成本周": "generate_week",
        "群报 预览": "preview",
        "群报 发布": "publish",
        "群报 驳回": "reject",
        "群报 重新生成": "regenerate",
    }
    action = actions.get(value)
    return CommunityCommand("report", action) if action else None


def _strip_command_prefix(text: str) -> str:
    value = (text or "").strip()
    if value.startswith(("/", "／")):
        value = value[1:].strip()
    return re.sub(r"\s+", " ", value)


def parse_community_command(text: str) -> CommunityCommand | None:
    value = _strip_command_prefix(text)
    if not value or len(value) > 1200:
        return None
    # The chat adapter owns menus, including /隐私菜单, which would otherwise
    # collide with the explicit malformed-privacy-command fallback below.
    if resolve_menu_page(text) is not None:
        return None
    exact = _EXACT_PRIVACY_COMMANDS.get(value)
    if exact:
        action, args = exact
        return CommunityCommand("privacy", action, dict(args))
    for pattern, changes in _NATURAL_PRIVACY:
        if pattern.fullmatch(value):
            return CommunityCommand("privacy", "update", dict(changes), confidence=0.98)

    highlight = _parse_highlight(value)
    if highlight is not None:
        return highlight

    report = _parse_report(value)
    if report is not None:
        return report

    event = parse_event_command(value)
    if event is not None:
        return event

    extended = parse_extended_command(value)
    if extended is not None:
        return extended

    if value == "社区状态":
        return CommunityCommand("community", "status")
    if value in {"社区任务", "社区任务 失败"}:
        return CommunityCommand("community", "jobs_failed")
    match = re.fullmatch(r"社区任务 (重试|取消) (\d{1,12})", value)
    if match:
        action = "job_retry" if match.group(1) == "重试" else "job_cancel"
        return CommunityCommand("community", action, {"job_id": int(match.group(2))})
    match = re.fullmatch(r"社区审计(?: 最近)?(\d{1,3})?", value)
    if match:
        limit = min(max(int(match.group(1) or 20), 1), 100)
        return CommunityCommand("community", "audit_recent", {"limit": limit})

    explicit = text.strip().startswith(("/", "／"))
    # 无斜杠但命中低碰撞命令前缀且带参数：按无效命令处理，给出纠错提示。
    # （chat-audit P1-7："群报 昨天"曾静默落进 AI 闲聊，得到毫不相干的回复。）
    # 活动/报名/签到/宠物等词太常出现在正常聊天里，只对明确的命令族生效。
    if not explicit and len(value) <= 40:
        for prefix in _NO_SLASH_HINT_PREFIXES:
            if value.startswith(prefix) and len(value) > len(prefix) and value[len(prefix)].isspace():
                explicit = True
                break
    if explicit and any(value.startswith(prefix) for prefix in _KNOWN_PREFIXES):
        return CommunityCommand("community", "invalid", {"command": value[:80]})
    return None
