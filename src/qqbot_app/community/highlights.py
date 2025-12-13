"""Privacy-aware domain service for the Release 1 highlight museum."""

from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timedelta
from pathlib import Path
from time import time
from zoneinfo import ZoneInfo

from .audit import AuditService
from .config import get_community_settings
from .domain_events import DomainEventService
from .media_archive import delete_archived_media
from .models import Highlight, HighlightMutation, HighlightSource
from .privacy import PrivacyService
from .repository import CommunityRepository

HIGHLIGHT_CATEGORIES = frozenset(
    {"funny", "gaming", "prediction", "wholesome", "helpful", "achievement", "quote", "other"}
)


def infer_category(text: str) -> str:
    """Use transparent local rules; no model may assign negative personality labels."""
    folded = (text or "").casefold()
    rules = (
        ("gaming", ("游戏", "开黑", "段位", "金币", "副本", "boss", "mvp")),
        ("prediction", ("预言", "预测", "我赌", "肯定会", "等着看")),
        ("helpful", ("教程", "解决", "方法", "步骤", "答案")),
        ("achievement", ("达成", "通关", "毕业", "第一名", "成就")),
        ("wholesome", ("谢谢", "辛苦", "加油", "祝福", "感动")),
        ("funny", ("哈哈", "笑死", "绷不住", "离谱", "乐")),
    )
    return next((category for category, words in rules if any(word in folded for word in words)), "other")


def make_title(source: HighlightSource) -> str:
    text = " ".join(source.text.split())
    if text:
        return text[:36]
    return source.media_summary[:36] or "一段群聊记忆"


class HighlightService:
    """Coordinate repository state with the single community privacy source of truth."""

    def __init__(
        self,
        repository: CommunityRepository,
        privacy: PrivacyService,
        audit: AuditService,
        domain_events: DomainEventService | None = None,
    ):
        self._repository = repository
        self._privacy = privacy
        self._audit = audit
        self._domain_events = domain_events
        self._shown_today: dict[int, tuple[str, deque[int]]] = defaultdict(lambda: ("", deque(maxlen=20)))

    async def nominate(
        self,
        group_id: int,
        nominator_user_id: int,
        source: HighlightSource,
        *,
        category: str = "",
        media_ref: str = "",
        direct_publish: bool = False,
        now: float | None = None,
    ) -> HighlightMutation:
        if source.message_id <= 0 or source.user_id <= 0:
            raise ValueError("highlight source must have stable message and user IDs")
        if not source.text.strip() and source.media_kind == "none":
            raise ValueError("highlight source has no supported content")
        if not await self._privacy.can_create_highlight(group_id, source.user_id):
            raise PermissionError("source user disabled highlights in this group")
        selected_category = category or infer_category(source.text)
        if selected_category not in HIGHLIGHT_CATEGORIES:
            raise ValueError("unsupported highlight category")
        settings = get_community_settings()
        timestamp = time() if now is None else now
        timezone = ZoneInfo(settings.timezone)
        local = datetime.fromtimestamp(timestamp, timezone)
        day_start_at = local.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end_at = day_start_at + timedelta(days=1)
        highlight, created = await self._repository.create_highlight(
            group_id,
            source,
            nominator_user_id,
            category=selected_category,
            title=make_title(source),
            media_ref=media_ref,
            now=now,
            max_per_day=settings.highlight_max_per_day,
            day_start=day_start_at.timestamp(),
            day_end=day_end_at.timestamp(),
        )
        published_now = False
        if direct_publish:
            highlight, published_now = await self._repository.publish_highlight_direct(
                group_id, highlight.id, now=now
            )
            if highlight is None:
                raise RuntimeError("highlight disappeared during direct publish")
        await self._audit.record(
            group_id,
            nominator_user_id,
            "highlight.created" if created else "highlight.duplicate",
            object_type="highlight",
            object_id=str(highlight.id),
            details={"direct": direct_publish, "media_kind": source.media_kind},
            now=now,
        )
        if published_now and self._domain_events is not None:
            await self._domain_events.emit(
                "highlight.published",
                group_id,
                nominator_user_id,
                object_type="highlight",
                object_id=str(highlight.id),
                source_id="direct",
                payload={"source_user_id": source.user_id, "nominator_user_id": nominator_user_id},
                now=now,
            )
        return HighlightMutation(highlight, created=created, published_now=published_now)

    async def vote(
        self,
        group_id: int,
        voter_user_id: int,
        highlight_id: int,
        *,
        enabled: bool,
        now: float | None = None,
    ) -> HighlightMutation | None:
        current = await self._repository.get_highlight(group_id, highlight_id)
        if current is None:
            return None
        if not await self._privacy.can_create_highlight(group_id, current.source_user_id):
            return None
        highlight, published_now = await self._repository.set_highlight_vote(
            group_id,
            highlight_id,
            voter_user_id,
            enabled=enabled,
            min_votes=get_community_settings().highlight_min_votes,
            now=now,
        )
        if highlight is None:
            return None
        await self._audit.record(
            group_id,
            voter_user_id,
            "highlight.vote" if enabled else "highlight.unvote",
            object_type="highlight",
            object_id=str(highlight_id),
            details={"vote_count": highlight.vote_count, "published_now": published_now},
            now=now,
        )
        if published_now and self._domain_events is not None:
            await self._domain_events.emit(
                "highlight.published",
                group_id,
                highlight.nominator_user_id,
                object_type="highlight",
                object_id=str(highlight.id),
                source_id="vote-threshold",
                payload={
                    "source_user_id": highlight.source_user_id,
                    "nominator_user_id": highlight.nominator_user_id,
                },
                now=now,
            )
        return HighlightMutation(highlight, published_now=published_now)

    async def remove(
        self,
        group_id: int,
        actor_user_id: int,
        highlight_id: int,
        *,
        is_admin: bool = False,
        reason: str = "",
        rejected: bool = False,
        now: float | None = None,
    ) -> tuple[bool, str, int]:
        result = await self._repository.remove_highlight(
            group_id,
            highlight_id,
            actor_user_id,
            is_admin=is_admin,
            reason=reason,
            rejected=rejected,
            now=now,
        )
        changed, _, _ = result
        await self._audit.record(
            group_id,
            actor_user_id,
            "highlight.rejected" if rejected else "highlight.removed",
            object_type="highlight",
            object_id=str(highlight_id),
            success=changed,
            details={"admin": is_admin},
            now=now,
        )
        return result

    async def random(self, group_id: int, *, now: float | None = None) -> Highlight | None:
        timestamp = time() if now is None else now
        date = (
            datetime.fromtimestamp(timestamp, ZoneInfo(get_community_settings().timezone)).date().isoformat()
        )
        cached_date, shown = self._shown_today[group_id]
        if cached_date != date:
            shown = deque(maxlen=20)
            self._shown_today[group_id] = (date, shown)
        highlight = await self._repository.random_highlight(group_id, exclude_ids=tuple(shown))
        if highlight is not None:
            shown.append(highlight.id)
        return highlight

    async def clear_user_data(self, group_id: int, user_id: int) -> None:
        removed = await self._repository.remove_user_highlights(
            group_id, user_id, reason="privacy profile cleared"
        )
        deleted_votes = await self._repository.delete_user_highlight_votes(group_id, user_id)
        if removed or deleted_votes:
            from ..config import get_settings

            data_root = Path(get_settings().db_path).parent
            for media_ref, _source_message_id, _highlight_id, _synced in removed:
                delete_archived_media(media_ref, data_root=data_root)
            await self._audit.record(
                group_id,
                user_id,
                "highlight.user_data_cleared",
                object_type="community_user",
                object_id=str(user_id),
                details={"removed_count": len(removed), "deleted_vote_count": deleted_votes},
            )

    async def apply_privacy_update(self, group_id: int, user_id: int, changes: dict[str, bool]) -> None:
        if changes.get("allow_highlights") is False:
            await self.clear_user_data(group_id, user_id)

    async def export_user_data(self, group_id: int, user_id: int):
        return await self._repository.export_user_highlights(group_id, user_id)

    async def export_user_votes(self, group_id: int, user_id: int):
        return await self._repository.export_user_highlight_votes(group_id, user_id)
