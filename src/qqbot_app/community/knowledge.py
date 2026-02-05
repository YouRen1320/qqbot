"""Group-scoped knowledge library for reviewed links, snippets and file metadata."""

from __future__ import annotations

import re
import time
from typing import Any, Iterable

from .audit import AuditService
from .config import get_community_settings
from .domain_events import DomainEventService
from .extended_repository import ExtendedCommunityRepository
from .models import KnowledgeItem

_SECRET_HINT_RE = re.compile(
    r"(?i)(?:api[_-]?key|access[_-]?token|authorization|password|passwd|cookie)\s*[:=]\s*\S+"
)
_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)


def contains_probable_secret(text: str) -> bool:
    return bool(_SECRET_HINT_RE.search(text or ""))


def infer_item_type(text: str, *, file_name: str = "", mime_type: str = "") -> str:
    value = (text or "").strip()
    if file_name or mime_type:
        if mime_type.startswith("image/"):
            return "image"
        return "file"
    if "```" in value or value.startswith(("def ", "class ", "import ", "const ", "function ")):
        return "code"
    if _URL_RE.search(value):
        return "link"
    if len(value) > 500:
        return "guide"
    return "text"


def default_title(text: str, *, file_name: str = "", source_url: str = "") -> str:
    if file_name:
        return file_name[:160]
    first = " ".join((text or "").split()).strip()
    if first:
        return first[:80]
    if source_url:
        return source_url[:80]
    return "群资料"


class KnowledgeService:
    def __init__(
        self,
        repository: ExtendedCommunityRepository,
        audit: AuditService,
        events: DomainEventService,
    ):
        self._repository = repository
        self._audit = audit
        self._events = events

    async def initialize(self) -> bool:
        return await self._repository.ensure_knowledge_fts()

    async def create(
        self,
        group_id: int,
        creator_user_id: int,
        *,
        source_message_id: int,
        text: str = "",
        title: str = "",
        summary: str = "",
        source_url: str = "",
        file_ref: str = "",
        file_name: str = "",
        mime_type: str = "",
        file_size: int = 0,
        tags: Iterable[str] = (),
        reviewed: bool = False,
        now: float | None = None,
    ) -> KnowledgeItem:
        if not reviewed:
            raise PermissionError("资料必须先经过内容审核")
        combined = "\n".join(part for part in (title, summary, text, source_url, file_name) if part)
        if contains_probable_secret(combined):
            raise ValueError("资料疑似包含密钥、Cookie 或密码，不能收录")
        if source_url and not source_url.lower().startswith(("http://", "https://")):
            raise ValueError("只允许 http/https 链接")
        item_type = infer_item_type(text, file_name=file_name, mime_type=mime_type)
        settings = get_community_settings()
        timestamp = time.time() if now is None else now
        item = await self._repository.create_knowledge_item(
            group_id,
            creator_user_id,
            source_message_id=source_message_id,
            item_type=item_type,
            title=title or default_title(text, file_name=file_name, source_url=source_url),
            summary=summary,
            content=text,
            source_url=source_url,
            file_ref=file_ref,
            file_name=file_name,
            mime_type=mime_type,
            file_size=file_size,
            tags=tags,
            max_items=settings.knowledge_max_items_per_group,
            max_content_chars=settings.knowledge_max_content_chars,
            now=timestamp,
        )
        await self._audit.record(
            group_id,
            creator_user_id,
            "knowledge.created",
            object_type="knowledge",
            object_id=str(item.id),
            details={"item_type": item.item_type, "tag_count": len(item.tags)},
            now=timestamp,
        )
        await self._events.emit(
            "knowledge.created",
            group_id,
            creator_user_id,
            object_type="knowledge",
            object_id=str(item.id),
            source_id=str(source_message_id or item.id),
            payload={"item_type": item.item_type},
            now=timestamp,
        )
        return item

    async def get(self, group_id: int, item_id: int) -> KnowledgeItem | None:
        item = await self._repository.get_knowledge_item(group_id, item_id)
        if item is None or item.status != "active":
            return None
        return item

    async def list(self, group_id: int, *, limit: int = 20) -> list[KnowledgeItem]:
        return await self._repository.list_knowledge(group_id, limit=limit)

    async def search(self, group_id: int, query: str, *, limit: int = 10) -> list[KnowledgeItem]:
        return await self._repository.search_knowledge(group_id, query, limit=limit)

    async def set_tags(
        self,
        group_id: int,
        actor_user_id: int,
        item_id: int,
        tags: Iterable[str],
        *,
        is_admin: bool = False,
    ) -> KnowledgeItem:
        item = await self.get(group_id, item_id)
        if item is None:
            raise ValueError("资料不存在")
        if not is_admin and item.creator_user_id != actor_user_id:
            raise PermissionError("只能修改自己收录的资料标签")
        updated = await self._repository.update_knowledge_tags(group_id, item_id, tags)
        await self._audit.record(
            group_id,
            actor_user_id,
            "knowledge.tags_updated",
            object_type="knowledge",
            object_id=str(item_id),
            details={"tag_count": len(updated.tags)},
        )
        return updated

    async def remove(
        self,
        group_id: int,
        actor_user_id: int,
        item_id: int,
        *,
        is_admin: bool = False,
    ) -> bool:
        item = await self.get(group_id, item_id)
        if item is None:
            return False
        if not is_admin and item.creator_user_id != actor_user_id:
            raise PermissionError("只能删除自己收录的资料")
        changed = await self._repository.remove_knowledge_item(group_id, item_id)
        await self._audit.record(
            group_id,
            actor_user_id,
            "knowledge.removed",
            object_type="knowledge",
            object_id=str(item_id),
            success=changed,
        )
        return changed

    async def export_user_data(self, group_id: int, user_id: int) -> list[dict[str, Any]]:
        return await self._repository.export_user_knowledge(group_id, user_id)

    async def clear_user_data(self, group_id: int, user_id: int) -> None:
        await self._repository.clear_user_knowledge(group_id, user_id)
