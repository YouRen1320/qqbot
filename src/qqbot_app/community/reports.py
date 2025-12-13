"""Privacy-safe, bounded daily and weekly group report generation."""

from __future__ import annotations

import json
import re
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime, timedelta
from datetime import time as datetime_time
from typing import Any
from zoneinfo import ZoneInfo

from .audit import AuditService
from .config import get_community_settings
from .models import GroupReport, ReportMessage
from .privacy import PrivacyService
from .repository import CommunityRepository

LLMGenerator = Callable[[list[dict[str, str]], int], Awaitable[str | None]]
EventFactsProvider = Callable[[int, float, float], Awaitable[dict[str, list[dict[str, Any]]]]]
GroupPreferencesProvider = Callable[[int], Awaitable[dict[str, Any]]]
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_+#.-]{1,24}|[\u4e00-\u9fff]{2,10}")
_NUMBER_RE = re.compile(r"\d")
_DANGEROUS_MARKDOWN = re.compile(r"(?:```|<script|\[.+?\]\(.+?\))", re.IGNORECASE)
_STOP_WORDS = {
    "这个",
    "那个",
    "然后",
    "就是",
    "不是",
    "可以",
    "什么",
    "怎么",
    "我们",
    "你们",
    "他们",
    "今天",
    "昨天",
    "明天",
    "哈哈",
    "哈哈哈",
    "感觉",
    "真的",
    "还是",
    "已经",
}


def _day_bounds(value: datetime) -> tuple[float, float]:
    start = datetime.combine(value.date(), datetime_time.min, value.tzinfo)
    return start.timestamp(), (start + timedelta(days=1)).timestamp() - 0.001


def period_for_today(now: float, timezone: str) -> tuple[float, float]:
    return _day_bounds(datetime.fromtimestamp(now, ZoneInfo(timezone)))


def period_for_week(now: float, timezone: str) -> tuple[float, float]:
    local = datetime.fromtimestamp(now, ZoneInfo(timezone))
    monday = local.date() - timedelta(days=local.weekday())
    start = datetime.combine(monday, datetime_time.min, local.tzinfo)
    return start.timestamp(), (start + timedelta(days=7)).timestamp() - 0.001


def _period_label(report_type: str, start: float, timezone: str) -> str:
    local = datetime.fromtimestamp(start, ZoneInfo(timezone))
    if report_type == "daily":
        return local.strftime("%Y-%m-%d")
    end = local + timedelta(days=6)
    return f"{local:%Y-%m-%d} 至 {end:%Y-%m-%d}"


def _topic_candidates(samples: Iterable[dict[str, Any]], limit: int = 8) -> list[str]:
    coverage: dict[str, set[int]] = defaultdict(set)
    frequency: dict[str, int] = defaultdict(int)
    for sample in samples:
        normalized = " ".join(str(sample.get("content", "")).casefold().split())
        for token in set(_WORD_RE.findall(normalized)):
            if token in _STOP_WORDS or token.isdigit():
                continue
            coverage[token].add(int(sample.get("user_id", 0)))
            frequency[token] += normalized.count(token)
    ranked = sorted(
        coverage,
        key=lambda token: (-len(coverage[token]), -frequency[token], -len(token), token),
    )
    return ranked[: max(0, limit)]


def _template_report(facts: dict[str, Any]) -> str:
    title = "群日报" if facts["report_type"] == "daily" else "群周报"
    theme = " ".join(str(facts.get("theme", "")).split()).strip()[:40]
    if theme:
        title = f"{theme}·{title}"
    lines = [
        f"{title}｜{facts['period']}",
        "",
        "群聊概览",
        f"本期共 {facts['message_count']} 条有效消息，{facts['participant_count']} 位成员参与。",
    ]
    if facts.get("peak_window"):
        lines.append(f"高峰时段：{facts['peak_window']}")
    topics = facts.get("topics") or []
    if topics:
        lines.extend(("", "本期话题", "、".join(topics[:5])))
    highlights = facts.get("highlights") or []
    if highlights:
        lines.extend(("", "名场面"))
        lines.extend(f"#{item['id']} {item['nick']}：{item['text']}" for item in highlights[:3])
    quotes = facts.get("quotes") or []
    if quotes:
        lines.extend(("", "公开引用"))
        lines.extend(f"{item['nick']}：{item['text']}" for item in quotes)
    events = facts.get("events") or []
    if events:
        lines.extend(("", "活动进展"))
        for item in events[:5]:
            summary = f"{item['title']}：报名 {item['registered_count']} 人"
            if item.get("attendance_count"):
                summary += f"，到场 {item['attendance_count']} 人"
            if item.get("result"):
                summary += f"；{item['result']}"
            lines.append(summary[:160])
    todos = facts.get("todos") or []
    if todos:
        lines.extend(("", "下一步提醒"))
        lines.extend(str(item)[:160] for item in todos[:5])
    lines.extend(("", "隐私说明", "仅统计已选择参与群报的成员；公开引用还需成员单独允许。"))
    return "\n".join(lines)


def _parse_model_json(raw: str) -> dict[str, Any] | None:
    value = raw.strip()
    if value.startswith("```"):
        value = re.sub(r"^```(?:json)?\s*|\s*```$", "", value, flags=re.IGNORECASE)
    try:
        payload = json.loads(value)
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def validate_model_report(payload: dict[str, Any], facts: dict[str, Any]) -> bool:
    """Reject altered facts, rewritten quotes, unsafe formatting, and free-text numbers."""
    required = {"headline", "overview", "message_count", "participant_count", "peak_window", "quotes"}
    if not required <= payload.keys():
        return False
    if payload["message_count"] != facts["message_count"]:
        return False
    if payload["participant_count"] != facts["participant_count"]:
        return False
    if payload["peak_window"] != (facts.get("peak_window") or ""):
        return False
    allowed_quotes = {(item["nick"], item["text"]) for item in facts.get("quotes", [])}
    model_quotes = payload.get("quotes")
    if not isinstance(model_quotes, list):
        return False
    for quote in model_quotes:
        if not isinstance(quote, dict) or (quote.get("nick"), quote.get("text")) not in allowed_quotes:
            return False
    for key in ("headline", "overview"):
        text = payload.get(key)
        if not isinstance(text, str) or len(text) > (80 if key == "headline" else 300):
            return False
        if _NUMBER_RE.search(text) or _DANGEROUS_MARKDOWN.search(text):
            return False
    return True


def _render_model_report(payload: dict[str, Any], facts: dict[str, Any]) -> str:
    base = _template_report(facts).splitlines()
    base.insert(1, str(payload["headline"]).strip())
    base.insert(2, str(payload["overview"]).strip())
    return "\n".join(base)[:12000]


class ReportService:
    """Build reports from local facts; the model can polish but never establish facts."""

    def __init__(
        self,
        repository: CommunityRepository,
        privacy: PrivacyService,
        audit: AuditService,
        *,
        event_facts: EventFactsProvider | None = None,
        group_preferences: GroupPreferencesProvider | None = None,
    ):
        self._repository = repository
        self._privacy = privacy
        self._audit = audit
        self._event_facts = event_facts
        self._group_preferences = group_preferences

    async def capture(self, message: ReportMessage) -> bool:
        settings = get_community_settings()
        if not settings.features.group_reports:
            return False
        preferences = await self._privacy.get(message.group_id, message.user_id)
        if not preferences.include_in_reports:
            return False
        zone = ZoneInfo(settings.report_timezone)
        local = datetime.fromtimestamp(message.created_at, zone)
        day_start, day_end = _day_bounds(local)
        safe_message = ReportMessage(
            group_id=message.group_id,
            message_id=message.message_id,
            user_id=message.user_id,
            nick_snapshot=message.nick_snapshot,
            content=message.content,
            message_kind=message.message_kind,
            reply_to_message_id=message.reply_to_message_id,
            eligible_for_quote=message.eligible_for_quote and preferences.allow_public_quotes,
            created_at=message.created_at,
        )
        return await self._repository.ingest_report_message(
            safe_message,
            local_date=local.date().isoformat(),
            local_hour=local.hour,
            day_start=day_start,
            day_end=day_end,
            max_samples=settings.report_max_messages_per_day,
        )

    async def generate(
        self,
        group_id: int,
        report_type: str,
        period_start: float,
        period_end: float,
        *,
        llm: LLMGenerator | None = None,
        now: float | None = None,
    ) -> GroupReport:
        if report_type not in {"daily", "weekly"}:
            raise ValueError("report_type must be daily or weekly")
        settings = get_community_settings()
        if not settings.features.group_reports:
            raise ValueError("group reports are disabled")
        timestamp = time.time() if now is None else now
        existing = await self._repository.report_for_period(group_id, report_type, period_start, period_end)
        if existing is not None and existing.status == "published":
            return existing
        report_zone = ZoneInfo(settings.report_timezone)
        start_local_date = datetime.fromtimestamp(period_start, report_zone).date().isoformat()
        end_local_date = datetime.fromtimestamp(period_end, report_zone).date().isoformat()
        facts = await self._repository.report_period_facts(
            group_id,
            period_start,
            period_end,
            start_local_date=start_local_date,
            end_local_date=end_local_date,
        )
        samples = await self._repository.report_samples(group_id, period_start, period_end)
        quotes = []
        if settings.report_include_quotes:
            quotes = await self._repository.report_quotes(
                group_id,
                period_start,
                period_end,
                limit=settings.report_max_public_quotes,
            )
        highlights = await self._repository.report_highlights(group_id, period_start, period_end, limit=3)
        peak_hour = facts.get("peak_hour")
        event_facts = {"period": [], "upcoming": []}
        if self._event_facts is not None:
            event_facts = await self._event_facts(group_id, period_start, period_end)
        todo_lines = []
        zone = ZoneInfo(settings.report_timezone)
        for item in event_facts.get("upcoming", [])[:5]:
            start = datetime.fromtimestamp(float(item["start_at"]), zone).strftime("%m月%d日 %H:%M")
            todo_lines.append(f"{start} · {item['title']}（已报名 {int(item['registered_count'])} 人）")
        preferences: dict[str, Any] = {}
        if self._group_preferences is not None:
            preferences = await self._group_preferences(group_id)
        full_facts = {
            **facts,
            "report_type": report_type,
            "theme": str(preferences.get("report_theme", "")),
            "period": _period_label(report_type, period_start, settings.report_timezone),
            "peak_window": (
                f"{int(peak_hour):02d}:00-{(int(peak_hour) + 1) % 24:02d}:00" if peak_hour is not None else ""
            ),
            "topics": _topic_candidates(samples),
            "highlights": highlights,
            "quotes": quotes,
            "events": event_facts.get("period", []),
            "todos": todo_lines,
        }
        content = _template_report(full_facts)
        ai_calls = 0
        ai_model = ""
        if llm is not None:
            local_date = (
                datetime.fromtimestamp(timestamp, ZoneInfo(settings.report_timezone)).date().isoformat()
            )
            for _attempt in range(2):
                allowed = await self._repository.reserve_report_ai_call(
                    group_id,
                    local_date,
                    settings.report_max_ai_calls_per_group_day,
                    now=timestamp,
                )
                if not allowed:
                    break
                ai_calls += 1
                try:
                    raw = await llm(self._model_messages(full_facts), group_id)
                except Exception:
                    # A report is a scheduled convenience feature. Provider outages
                    # must not prevent the deterministic, privacy-checked fallback
                    # from being saved and previewed/published.
                    raw = None
                payload = _parse_model_json(raw or "")
                if payload is not None and validate_model_report(payload, full_facts):
                    content = _render_model_report(payload, full_facts)
                    ai_model = "configured-primary"
                    break
        report = await self._repository.save_report(
            group_id,
            report_type,
            period_start,
            period_end,
            full_facts,
            content,
            ai_model=ai_model,
            ai_calls=ai_calls,
            now=timestamp,
        )
        await self._audit.record(
            group_id,
            0,
            "report.generated",
            object_type="group_report",
            object_id=str(report.id),
            details={"count": full_facts["message_count"], "ai_calls": ai_calls},
            now=timestamp,
        )
        return report

    @staticmethod
    def _model_messages(facts: dict[str, Any]) -> list[dict[str, str]]:
        schema = {
            "headline": "不含数字的短标题",
            "overview": "不含数字、不提未给出人物的概述",
            "message_count": facts["message_count"],
            "participant_count": facts["participant_count"],
            "peak_window": facts.get("peak_window") or "",
            "quotes": facts.get("quotes") or [],
        }
        return [
            {
                "role": "system",
                "content": (
                    "你只润色已给事实。不得猜关系、心理、现实身份或活动结果；不得羞辱不活跃成员；"
                    "数字字段必须原样，正文不写数字；quote 必须逐字复制候选；只输出 JSON。"
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {"facts": facts, "output_schema": schema},
                    ensure_ascii=False,
                    separators=(",", ":"),
                )[:16000],
            },
        ]

    async def apply_privacy_update(self, group_id: int, user_id: int, changes: dict[str, bool]) -> None:
        if changes.get("include_in_reports") is False:
            await self._repository.clear_user_report_data(group_id, user_id)
        elif changes.get("allow_public_quotes") is False:
            # Removing current samples is fail-safe and prevents a stale snapshot
            # from becoming quotable if preferences are toggled again later.
            await self._repository.clear_user_report_data(group_id, user_id)

    async def clear_user_data(self, group_id: int, user_id: int) -> None:
        await self._repository.clear_user_report_data(group_id, user_id)

    async def export_user_data(self, group_id: int, user_id: int) -> list[dict[str, Any]]:
        return await self._repository.export_user_report_data(group_id, user_id)

    async def schedule_periodic_jobs(self, group_ids: Iterable[int], *, now: float) -> int:
        settings = get_community_settings()
        if not settings.features.group_reports:
            return 0
        zone = ZoneInfo(settings.report_timezone)
        local_now = datetime.fromtimestamp(now, zone)
        scheduled = 0
        daily_run = datetime.combine(local_now.date(), datetime_time(settings.report_daily_hour), zone)
        daily_start, daily_end = _day_bounds(daily_run)
        daily_at = max(now, daily_run.timestamp())
        for group_id in group_ids:
            await self._repository.schedule_job(
                int(group_id),
                "report.generate",
                f"report:daily:{int(group_id)}:{local_now.date().isoformat()}",
                {
                    "report_type": "daily",
                    "period_start": daily_start,
                    "period_end": daily_end,
                },
                daily_at,
                replace_existing=True,
                now=now,
            )
            scheduled += 1
        days_ahead = (settings.report_weekly_weekday - local_now.weekday()) % 7
        weekly_date = local_now.date() + timedelta(days=days_ahead)
        weekly_run = datetime.combine(weekly_date, datetime_time(settings.report_weekly_hour), zone)
        if weekly_run.timestamp() < now:
            weekly_run += timedelta(days=7)
        weekly_start, weekly_end = period_for_week(weekly_run.timestamp(), settings.report_timezone)
        iso_year, iso_week, _ = weekly_run.date().isocalendar()
        for group_id in group_ids:
            await self._repository.schedule_job(
                int(group_id),
                "report.generate",
                f"report:weekly:{int(group_id)}:{iso_year}-W{iso_week:02d}",
                {
                    "report_type": "weekly",
                    "period_start": weekly_start,
                    "period_end": weekly_end,
                },
                weekly_run.timestamp(),
                replace_existing=True,
                now=now,
            )
            scheduled += 1
        return scheduled

    async def cleanup(self, *, now: float) -> int:
        keep_days = get_community_settings().report_message_retention_days
        return await self._repository.prune_report_buffer(now - keep_days * 86400)
