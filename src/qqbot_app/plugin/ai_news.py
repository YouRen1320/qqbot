"""Background news ticks and ADMIN_QQ-only private controls; no group commands or chat tools."""

import asyncio

from nonebot import on_command
from nonebot.adapters.onebot.v11 import Message, MessageSegment, PrivateMessageEvent
from nonebot.log import logger
from nonebot.params import CommandArg

from ..config import get_settings
from ..news import repository, service
from ..news.config import get_news_settings
from . import outbound

_task: asyncio.Task | None = None
news_cmd = on_command("ainews", aliases={"AI日报管理"}, priority=5, block=True)


async def admin_action(user_id: int, action: str) -> str | MessageSegment | None:
    """Check authorization before database access, network collection, or switch changes."""
    if not get_settings().admin_qq or user_id != get_settings().admin_qq:
        return None
    if action == "preview":
        return await service.preview(as_image=True)
    if action in {"pause", "resume"}:
        await repository.ensure_schema()
        await repository.set_paused(action == "pause")
        return "AI 要闻自动播报已暂停。" if action == "pause" else "AI 要闻暂停已解除；仍受 FEATURE_AI_NEWS 开关控制。"
    if action in {"", "status"}:
        return await service.status()
    return "用法：/ainews status | preview | pause | resume（仅管理员私聊）"


@news_cmd.handle()
async def handle_news(event: PrivateMessageEvent, arg: Message = CommandArg()):  # noqa: B008
    response = await admin_action(event.user_id, arg.extract_plain_text().strip().lower())
    if response is not None:
        await outbound.matcher_finish(news_cmd, MessageSegment.text(response) if isinstance(response, str) else response, source="ai_news.admin")


def schedule_tick(bot) -> None:
    """News network calls run outside the existing scheduler loop, preserving other timers."""
    global _task
    if not get_news_settings().enabled or (_task is not None and not _task.done()):
        return

    async def run():
        try:
            await service.tick(bot)
        except Exception as exc:
            logger.warning(f"ai_news tick failed reason={type(exc).__name__}")

    _task = asyncio.create_task(run(), name="ai-news-tick")


async def shutdown() -> None:
    global _task
    if _task and not _task.done():
        _task.cancel()
        try:
            await _task
        except asyncio.CancelledError:
            pass
    _task = None
