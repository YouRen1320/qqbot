"""Strict, model-free activity command parsing."""

from __future__ import annotations

import re
import shlex

from .models import CommunityCommand

_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TIME_RE = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")


def _tokens(value: str) -> list[str] | None:
    try:
        return shlex.split(value, posix=True)
    except ValueError:
        return None


def _parse_create(value: str) -> CommunityCommand | None:
    tokens = _tokens(value)
    if not tokens or len(tokens) < 4 or tokens[0] != "活动":
        return None
    action = tokens[1]
    if action not in {"创建", "创建要塞"}:
        return None
    preset = "fortress" if action == "创建要塞" else ""
    index = 2
    if preset and index < len(tokens) and _DATE_RE.fullmatch(tokens[index]):
        title = "要塞"
    else:
        if index >= len(tokens):
            return CommunityCommand("event", "invalid", {"reason": "缺少活动名称"})
        title = tokens[index]
        index += 1
    if index + 1 >= len(tokens):
        return CommunityCommand("event", "invalid", {"reason": "缺少活动日期或时间"})
    date_text, time_text = tokens[index], tokens[index + 1]
    index += 2
    if not _DATE_RE.fullmatch(date_text) or not _TIME_RE.fullmatch(time_text):
        return CommunityCommand("event", "invalid", {"reason": "时间格式应为 YYYY-MM-DD HH:MM"})
    args: dict[str, object] = {
        "title": title,
        "date": date_text,
        "time": time_text,
    }
    if preset:
        args["preset"] = preset
    description_parts: list[str] = []
    while index < len(tokens):
        token = tokens[index]
        if token == "截止":
            if index + 1 >= len(tokens):
                return CommunityCommand("event", "invalid", {"reason": "缺少截止时间"})
            if _DATE_RE.fullmatch(tokens[index + 1]):
                if index + 2 >= len(tokens) or not _TIME_RE.fullmatch(tokens[index + 2]):
                    return CommunityCommand("event", "invalid", {"reason": "截止时间格式不正确"})
                args["deadline_date"] = tokens[index + 1]
                args["deadline_time"] = tokens[index + 2]
                index += 3
            elif _TIME_RE.fullmatch(tokens[index + 1]):
                args["deadline_time"] = tokens[index + 1]
                index += 2
            else:
                return CommunityCommand("event", "invalid", {"reason": "截止时间格式不正确"})
            continue
        if token.startswith("截止") and _TIME_RE.fullmatch(token[2:]):
            args["deadline_time"] = token[2:]
            index += 1
            continue
        if token == "结束":
            if index + 1 >= len(tokens):
                return CommunityCommand("event", "invalid", {"reason": "缺少结束时间"})
            if _DATE_RE.fullmatch(tokens[index + 1]):
                if index + 2 >= len(tokens) or not _TIME_RE.fullmatch(tokens[index + 2]):
                    return CommunityCommand("event", "invalid", {"reason": "结束时间格式不正确"})
                args["end_date"] = tokens[index + 1]
                args["end_time"] = tokens[index + 2]
                index += 3
            elif _TIME_RE.fullmatch(tokens[index + 1]):
                args["end_time"] = tokens[index + 1]
                index += 2
            else:
                return CommunityCommand("event", "invalid", {"reason": "结束时间格式不正确"})
            continue
        if token.startswith("结束") and _TIME_RE.fullmatch(token[2:]):
            args["end_time"] = token[2:]
            index += 1
            continue
        if token == "容量":
            if index + 1 >= len(tokens) or not tokens[index + 1].isdigit():
                return CommunityCommand("event", "invalid", {"reason": "活动容量应为数字"})
            args["capacity"] = int(tokens[index + 1])
            index += 2
            continue
        match = re.fullmatch(r"容量(\d{1,5})", token)
        if match:
            args["capacity"] = int(match.group(1))
            index += 1
            continue
        if token == "周期":
            if index + 1 >= len(tokens):
                return CommunityCommand("event", "invalid", {"reason": "缺少周期规则"})
            args["recurrence_rule"] = tokens[index + 1]
            index += 2
            continue
        if token.startswith("周期") and len(token) > 2:
            args["recurrence_rule"] = token[2:]
            index += 1
            continue
        if token == "描述":
            description_parts.extend(tokens[index + 1 :])
            break
        if token.startswith("描述") and len(token) > 2:
            description_parts.append(token[2:])
            description_parts.extend(tokens[index + 1 :])
            break
        description_parts.append(token)
        index += 1
    if description_parts:
        args["description"] = " ".join(description_parts)
    return CommunityCommand("event", "create", args)


def _parse_edit(value: str) -> CommunityCommand | None:
    match = re.fullmatch(r"活动 编辑 (\d{1,12}) (标题|描述) (.{1,1000})", value)
    if match:
        field = "title" if match.group(2) == "标题" else "description"
        return CommunityCommand(
            "event", "edit", {"event_id": int(match.group(1)), field: match.group(3).strip()}
        )
    match = re.fullmatch(
        r"活动 编辑 (\d{1,12}) (时间|截止|结束) (\d{4}-\d{2}-\d{2}) ((?:[01]\d|2[0-3]):[0-5]\d)",
        value,
    )
    if match:
        field = {"时间": "start", "截止": "deadline", "结束": "end"}[match.group(2)]
        return CommunityCommand(
            "event",
            "edit",
            {
                "event_id": int(match.group(1)),
                f"{field}_date": match.group(3),
                f"{field}_time": match.group(4),
            },
        )
    match = re.fullmatch(r"活动 编辑 (\d{1,12}) 容量 (\d{1,5})", value)
    if match:
        return CommunityCommand(
            "event", "edit", {"event_id": int(match.group(1)), "capacity": int(match.group(2))}
        )
    return None


def _parse_teams(value: str) -> CommunityCommand | None:
    match = re.fullmatch(r"活动 队伍 (\d{1,12}) (.+)", value)
    if not match:
        return None
    teams: list[dict[str, object]] = []
    for token in match.group(2).split():
        item = re.fullmatch(r"(.{1,16}?)(\d{1,4})?", token)
        if item is None:
            return CommunityCommand("event", "invalid", {"reason": "队伍格式不正确"})
        label = item.group(1).strip()
        if not label:
            return CommunityCommand("event", "invalid", {"reason": "队伍名称不能为空"})
        teams.append(
            {
                "display_name": label,
                "capacity": int(item.group(2)) if item.group(2) else None,
            }
        )
    return CommunityCommand("event", "set_teams", {"event_id": int(match.group(1)), "teams": teams})


def _parse_quick(value: str) -> CommunityCommand | None:
    match = re.fullmatch(r"报名(?:\s*(火|水|雷|随机|指挥))?(要塞)?", value)
    if match:
        return CommunityCommand(
            "event",
            "register",
            {
                "event_id": 0,
                "preference": (match.group(1) or "").strip(),
                "event_hint": "要塞" if match.group(2) else "",
            },
        )
    match = re.fullmatch(r"取消报名(?:\s+(\d{1,12}))?", value)
    if match:
        return CommunityCommand("event", "cancel_registration", {"event_id": int(match.group(1) or 0)})
    match = re.fullmatch(r"我请假(?:\s+(\d{1,12}))?(?:\s+(.{1,120}))?", value)
    if match:
        return CommunityCommand(
            "event",
            "leave",
            {"event_id": int(match.group(1) or 0), "note": (match.group(2) or "").strip()},
        )
    match = re.fullmatch(r"(?:签到|到了)(?:\s+(\d{1,12}))?", value)
    if match:
        return CommunityCommand("event", "checkin", {"event_id": int(match.group(1) or 0)})
    return None


def parse_event_command(value: str) -> CommunityCommand | None:
    """Parse only explicit event actions and a very small set of exact shortcuts."""
    quick = _parse_quick(value)
    if quick is not None:
        return quick
    created = _parse_create(value)
    if created is not None:
        return created
    edited = _parse_edit(value)
    if edited is not None:
        return edited
    teams = _parse_teams(value)
    if teams is not None:
        return teams
    if value in {"活动", "活动 列表"}:
        return CommunityCommand("event", "list")
    if value == "活动 当前":
        return CommunityCommand("event", "current")
    if value == "活动 创建":
        return CommunityCommand("event", "create_help")
    match = re.fullmatch(r"活动 (\d{1,12})", value)
    if match:
        return CommunityCommand("event", "detail", {"event_id": int(match.group(1))})
    match = re.fullmatch(
        r"活动 (确认|开放|关闭报名|取消|完成|阵容|自动分组|确认分组) (\d{1,12})(?: (.{1,200}))?", value
    )
    if match:
        action = {
            "确认": "open",
            "开放": "open",
            "关闭报名": "close",
            "取消": "cancel",
            "完成": "complete",
            "阵容": "lineup",
            "自动分组": "auto_balance",
            "确认分组": "confirm_teams",
        }[match.group(1)]
        return CommunityCommand(
            "event",
            action,
            {"event_id": int(match.group(2)), "note": (match.group(3) or "").strip()},
        )
    match = re.fullmatch(r"活动 报名 (\d{1,12})(?: (.{1,40}))?", value)
    if match:
        return CommunityCommand(
            "event",
            "register",
            {"event_id": int(match.group(1)), "preference": (match.group(2) or "").strip()},
        )
    match = re.fullmatch(r"活动 代报名 (\d{1,12}) ([1-9]\d{4,11})(?: (.{1,40}))?", value)
    if match:
        return CommunityCommand(
            "event",
            "register_other",
            {
                "event_id": int(match.group(1)),
                "target_user_id": int(match.group(2)),
                "preference": (match.group(3) or "").strip(),
            },
        )
    match = re.fullmatch(r"活动 代报名 (\d{1,12})(?: (.{1,40}))?", value)
    if match:
        return CommunityCommand(
            "event",
            "register_other",
            {
                "event_id": int(match.group(1)),
                "preference": (match.group(2) or "").strip(),
            },
        )
    match = re.fullmatch(r"活动 (取消报名|请假|签到) (\d{1,12})(?: (.{1,120}))?", value)
    if match:
        action = {"取消报名": "cancel_registration", "请假": "leave", "签到": "checkin"}[match.group(1)]
        return CommunityCommand(
            "event",
            action,
            {"event_id": int(match.group(2)), "note": (match.group(3) or "").strip()},
        )
    match = re.fullmatch(r"活动 分组 (\d{1,12}) ([1-9]\d{4,11}) (.{1,20})", value)
    if match:
        return CommunityCommand(
            "event",
            "assign_team",
            {
                "event_id": int(match.group(1)),
                "target_user_id": int(match.group(2)),
                "team": match.group(3).strip(),
            },
        )
    match = re.fullmatch(r"活动 分组 (\d{1,12}) (.{1,20})", value)
    if match:
        return CommunityCommand(
            "event",
            "assign_team",
            {"event_id": int(match.group(1)), "team": match.group(2).strip()},
        )
    match = re.fullmatch(r"活动 补签 (\d{1,12}) ([1-9]\d{4,11})", value)
    if match:
        return CommunityCommand(
            "event",
            "admin_checkin",
            {"event_id": int(match.group(1)), "target_user_id": int(match.group(2))},
        )
    match = re.fullmatch(r"活动 补签 (\d{1,12})", value)
    if match:
        return CommunityCommand("event", "admin_checkin", {"event_id": int(match.group(1))})
    match = re.fullmatch(r"活动 结果 (\d{1,12}) (.{1,1000})", value)
    if match:
        return CommunityCommand(
            "event",
            "result",
            {"event_id": int(match.group(1)), "result_text": match.group(2).strip()},
        )
    match = re.fullmatch(r"活动 MVP (\d{1,12}) ([1-9]\d{4,11})", value, re.IGNORECASE)
    if match:
        return CommunityCommand(
            "event",
            "mvp",
            {"event_id": int(match.group(1)), "target_user_id": int(match.group(2))},
        )
    match = re.fullmatch(r"活动 MVP (\d{1,12})", value, re.IGNORECASE)
    if match:
        return CommunityCommand("event", "mvp", {"event_id": int(match.group(1))})
    match = re.fullmatch(r"活动 周期 (\d{1,12}) (weekly:[A-Za-z]{2}:\d{2}:\d{2}|关闭)", value)
    if match:
        return CommunityCommand(
            "event",
            "recurrence",
            {
                "event_id": int(match.group(1)),
                "recurrence_rule": "" if match.group(2) == "关闭" else match.group(2),
            },
        )
    return None
