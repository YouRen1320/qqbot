"""
私聊管理命令 —— 只接受 ADMIN_QQ 私聊
- /status: 启动时间、心情、生效群、今日发言数、上限
- /pause <gid>: 临时禁言某群
- /resume <gid>: 恢复某群
- /set daily 200: 改每日上限
- /set perminute 5: 改每分钟上限
- /say <gid> <text>: 让 bot 在指定群说话
- 通过包内相对引用 chat 的其它模块，避免跨插件 import
"""

import os
import time

from nonebot import on_command
from nonebot.adapters.onebot.v11 import Bot, Message, PrivateMessageEvent
from nonebot.params import CommandArg

from ..config import get_settings
from ..profile_loader import PROFILE
from . import ai_client, db, mood, outbound, safety
from .delivery import build_safe_message

ADMIN_QQ = os.getenv("ADMIN_QQ", "").strip()
SETTINGS = get_settings()
_LIMIT_RANGES = {"daily": (1, 100000), "perminute": (1, 1000)}


def _is_admin(event: PrivateMessageEvent) -> bool:
    return ADMIN_QQ != "" and str(event.user_id) == ADMIN_QQ


def _parse_limit_update(parts: list[str]) -> tuple[str, int] | None:
    """Validate runtime limit changes before mutating the shared safety module."""
    if len(parts) != 2 or parts[0] not in _LIMIT_RANGES or not parts[1].isdigit():
        return None
    key, value = parts[0], int(parts[1])
    minimum, maximum = _LIMIT_RANGES[key]
    return (key, value) if minimum <= value <= maximum else None


status_cmd = on_command("status", priority=5, block=True)
pause_cmd = on_command("pause", priority=5, block=True)
resume_cmd = on_command("resume", priority=5, block=True)
set_cmd = on_command("set", priority=5, block=True)
say_cmd = on_command("say", priority=5, block=True)
cost_cmd = on_command("cost", priority=5, block=True)
agent_log_cmd = on_command("agent_log", aliases={"alog", "actions"}, priority=5, block=True)
capabilities_cmd = on_command("capabilities", aliases={"caps", "权限预检"}, priority=5, block=True)


@status_cmd.handle()
async def _(event: PrivateMessageEvent):
    if not _is_admin(event):
        return
    # 延迟引 START_TIME，避免循环
    from .startup import START_TIME

    uptime = int(time.time() - START_TIME)
    h, rem = divmod(uptime, 3600)
    m = rem // 60
    counts = safety.get_daily_counts()
    daily_lines = [f"  {gid}: {n}" for gid, n in counts.items()] or ["  (无)"]
    breaker = ai_client.breaker_status()
    breaker_line = (
        "\n软审核熔断中: " + ", ".join(f"{gid}({n})" for gid, n in sorted(breaker.items())) if breaker else ""
    )
    delivery_counts = await db.outbound_delivery_counts(since_ts=time.time() - 86400)
    delivery_line = ", ".join(
        f"{status}={count}" for status, count in sorted(delivery_counts.items())
    ) or "无"
    ai_metrics = await db.ai_request_metrics(since_ts=time.time() - 86400)
    if ai_metrics["count"]:
        ai_line = (
            f"n={ai_metrics['count']} 成功={ai_metrics['success_rate']:.0%} "
            f"P50={ai_metrics['p50_ms'] / 1000:.1f}s "
            f"P95={ai_metrics['p95_ms'] / 1000:.1f}s "
            f"降级={ai_metrics['fallback_rate']:.0%} "
            f"均耗={ai_metrics['avg_tokens']:.0f}token"
        )
    else:
        ai_line = "暂无样本"
    msg = (
        f"{PROFILE.display_name} 运行中\n"
        f"启动: {h}h{m}m 前\n"
        f"心情: {mood.today_mood()}\n"
        f"已启用群: {sorted(safety.ENABLED_GROUPS) or '(空)'}\n"
        f"暂停中: {sorted(safety.get_paused()) or '(无)'}"
        f"{breaker_line}\n"
        f"每日上限: {safety.DAILY_LIMIT_PER_GROUP}\n"
        f"每分钟上限: {safety.PER_MINUTE_LIMIT}\n"
        f"近24h发送账本: {delivery_line}\n"
        "对话路由: 统一策略（casual/detailed/tool）\n"
        f"近24h AI: {ai_line}\n"
        f"今日已发:\n" + "\n".join(daily_lines)
    )
    await outbound.matcher_finish(status_cmd, msg, source="admin.status")


@capabilities_cmd.handle()
async def _(bot: Bot, event: PrivateMessageEvent):
    if not _is_admin(event):
        return
    from . import management_permissions

    report = await management_permissions.refresh_all(bot)
    action_text = ", ".join(report["actions"]) or "未开启"
    lines = [f"群管理动作: {action_text}"]
    for item in report["groups"]:
        state = "可用" if item["management_allowed"] else "不可用"
        lines.append(f"  群 {item['group_id']}: {item['role']} / {state}")
    await outbound.matcher_finish(capabilities_cmd, "\n".join(lines), source="admin.capabilities")


@pause_cmd.handle()
async def _(event: PrivateMessageEvent, arg: Message = CommandArg()):
    if not _is_admin(event):
        return
    raw = arg.extract_plain_text().strip()
    if not raw.isdigit():
        await outbound.matcher_finish(pause_cmd, "用法: /pause 群号", source="admin.pause")
        return
    gid = int(raw)
    if str(gid) not in safety.ENABLED_GROUPS:
        await outbound.matcher_finish(
            pause_cmd, f"群 {gid} 不在 ENABLED_GROUPS 白名单", source="admin.pause"
        )
        return
    safety.pause_group(gid)
    await outbound.matcher_finish(pause_cmd, f"已暂停群 {gid}", source="admin.pause")


@resume_cmd.handle()
async def _(event: PrivateMessageEvent, arg: Message = CommandArg()):
    if not _is_admin(event):
        return
    raw = arg.extract_plain_text().strip()
    if not raw.isdigit():
        await outbound.matcher_finish(resume_cmd, "用法: /resume 群号", source="admin.resume")
        return
    gid = int(raw)
    if str(gid) not in safety.ENABLED_GROUPS:
        await outbound.matcher_finish(
            resume_cmd, f"群 {gid} 不在 ENABLED_GROUPS 白名单", source="admin.resume"
        )
        return
    safety.resume_group(gid)
    await outbound.matcher_finish(resume_cmd, f"已恢复群 {gid}", source="admin.resume")


@set_cmd.handle()
async def _(event: PrivateMessageEvent, arg: Message = CommandArg()):
    if not _is_admin(event):
        return
    parts = arg.extract_plain_text().split()
    parsed = _parse_limit_update(parts)
    if parsed is None:
        await outbound.matcher_finish(
            set_cmd,
            "用法: /set daily 1-100000 | /set perminute 1-1000",
            source="admin.set_limit",
        )
        return
    key, val = parsed
    if key == "daily":
        safety.DAILY_LIMIT_PER_GROUP = val
        await outbound.matcher_finish(
            set_cmd, f"DAILY_LIMIT_PER_GROUP={val}", source="admin.set_limit"
        )
    elif key == "perminute":
        safety.PER_MINUTE_LIMIT = val
        await outbound.matcher_finish(
            set_cmd, f"PER_MINUTE_LIMIT={val}", source="admin.set_limit"
        )


@say_cmd.handle()
async def _(bot: Bot, event: PrivateMessageEvent, arg: Message = CommandArg()):
    if not _is_admin(event):
        return
    raw = arg.extract_plain_text().strip()
    sp = raw.split(maxsplit=1)
    if len(sp) != 2 or not sp[0].isdigit():
        await outbound.matcher_finish(say_cmd, "用法: /say 群号 内容", source="admin.say")
        return
    gid, text = int(sp[0]), sp[1]
    if str(gid) not in safety.ENABLED_GROUPS:
        await outbound.matcher_finish(
            say_cmd, f"拒绝发送：群 {gid} 不在 ENABLED_GROUPS 白名单", source="admin.say"
        )
        return
    try:
        await outbound.send_group(bot, gid, build_safe_message(text), source="admin.say")
        await outbound.matcher_finish(say_cmd, f"已发到 {gid}", source="admin.say")
    except Exception as e:
        await outbound.matcher_finish(say_cmd, f"发送失败: {e}", source="admin.say")


@agent_log_cmd.handle()
async def _(event: PrivateMessageEvent, arg: Message = CommandArg()):
    """查最近的 agent 工具操作: /agent_log [tool_name] [n=20]
    例: /agent_log         → 最近 20 条所有工具操作
        /agent_log mute_user → 只看禁言记录
        /agent_log mute_user 50 → 最近 50 条禁言记录
    """
    if not _is_admin(event):
        return
    parts = arg.extract_plain_text().split()
    tool_filter: str | None = None
    limit = 20
    for p in parts:
        if p.isdigit():
            limit = max(1, min(int(p), 200))
        else:
            tool_filter = p
    rows = await db.admin_log_recent(limit=limit, tool=tool_filter)
    if not rows:
        await outbound.matcher_finish(
            agent_log_cmd,
            f"暂无{tool_filter or 'agent'}操作记录",
            source="admin.agent_log",
        )
        return
    lines = [f"最近 {len(rows)} 条 agent 操作" + (f" (tool={tool_filter})" if tool_filter else "") + ":"]
    for r in rows:
        flag = "✓" if r["success"] else "✗"
        # 显示时间 + tool + 关键 args + 结果消息(失败时)
        args_brief = []
        try:
            import json as _json

            a = _json.loads(r["args"]) if r["args"] else {}
            for k in ("target", "title", "card", "message_id", "duration"):
                if k in a:
                    args_brief.append(f"{k}={a[k]}")
        except Exception:
            pass
        args_str = " ".join(args_brief) or r["args"][:60]
        line = f"  {flag} {r['ts_str']} {r['tool']} {args_str}"
        if not r["success"] and r["msg"]:
            line += f" → {r['msg'][:60]}"
        lines.append(line)
    await outbound.matcher_finish(agent_log_cmd, "\n".join(lines), source="admin.agent_log")


@cost_cmd.handle()
async def _(event: PrivateMessageEvent):
    if not _is_admin(event):
        return
    rows = await db.usage_today()
    if not rows:
        await outbound.matcher_finish(cost_cmd, "今日暂无 token 用量", source="admin.cost")
        return
    lines = ["今日 token 用量:"]
    total_prompt = total_completion = total_calls = 0
    for r in rows:
        lines.append(
            f"  群{r['group_id']} {r['profile']}/{r['model']}: "
            f"{r['calls']}次 prompt={r['prompt']} comp={r['completion']}"
        )
        total_prompt += r["prompt"]
        total_completion += r["completion"]
        total_calls += r["calls"]
    lines.append(
        f"合计: {total_calls}次 prompt={total_prompt} comp={total_completion} "
        f"total={total_prompt + total_completion}"
    )
    await outbound.matcher_finish(cost_cmd, "\n".join(lines), source="admin.cost")
