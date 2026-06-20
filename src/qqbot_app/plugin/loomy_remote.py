"""Admin-only QQ command for the private Loomy bridge."""

from __future__ import annotations

import asyncio
import os

import httpx
from nonebot import on_command
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message
from nonebot.log import logger
from nonebot.params import CommandArg

from ..config import get_settings
from . import outbound
from .delivery import send_segments
from .safety import is_group_enabled

_SETTINGS = get_settings()
_ADMIN_QQ = _SETTINGS.admin_qq or 0
_BASE_URL = os.getenv("LOOMY_API_BASE_URL", "").strip().rstrip("/")
_API_KEY = os.getenv("LOOMY_API_KEY", "").strip()
_TIMEOUT = float(os.getenv("LOOMY_TIMEOUT_SECONDS", "180"))
_LOCK = asyncio.Lock()

loomy_cmd = on_command("loomy", priority=5, block=True)


def _response_text(payload: dict) -> str:
    try:
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError("missing OpenAI-compatible response content") from exc
    if not isinstance(content, str) or not content.strip():
        raise ValueError("empty Loomy response")
    return content.strip()


async def call_loomy(prompt: str) -> str:
    """Call the bridge without exposing its URL, key, or response internals to QQ."""
    headers = {"Authorization": f"Bearer {_API_KEY}"}
    payload = {
        "model": "loomy",
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
    }
    timeout = httpx.Timeout(_TIMEOUT, connect=5.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(f"{_BASE_URL}/chat/completions", headers=headers, json=payload)
        response.raise_for_status()
        return _response_text(response.json())


@loomy_cmd.handle()
async def _(bot: Bot, event: GroupMessageEvent, arg: Message = CommandArg()):
    if not is_group_enabled(event.group_id):
        return
    if event.user_id != _ADMIN_QQ:
        await outbound.matcher_finish(
            loomy_cmd, "Loomy 远程入口仅限配置管理员使用。", source="loomy.validation"
        )
        return

    prompt = arg.extract_plain_text().strip()
    if not prompt:
        await outbound.matcher_finish(
            loomy_cmd, "用法：/loomy 你想问的内容", source="loomy.validation"
        )
        return
    if len(prompt) > 8_000:
        await outbound.matcher_finish(
            loomy_cmd, "这条太长了，缩短到 8000 字以内再试。", source="loomy.validation"
        )
        return
    if _LOCK.locked():
        await outbound.matcher_finish(
            loomy_cmd, "Loomy 正在处理上一条任务，等它忙完再试。", source="loomy.busy"
        )
        return

    logger.info(f"Loomy QQ bridge request group={event.group_id} actor={event.user_id} chars={len(prompt)}")
    async with _LOCK:
        try:
            reply = await call_loomy(prompt)
        except httpx.TimeoutException:
            logger.warning("Loomy QQ bridge timed out")
            reply = "Loomy 这次等太久了，可能电脑忙着或已经休眠。"
        except httpx.HTTPStatusError as exc:
            logger.warning(f"Loomy QQ bridge HTTP failure status={exc.response.status_code}")
            if exc.response.status_code == 429:
                reply = "Loomy 正在处理上一条任务，等它忙完再试。"
            elif exc.response.status_code == 503:
                reply = "Loomy 现在没在线，确认 Mac 已开机并打开 Loomy。"
            else:
                reply = "Loomy 网关这次没有正常返回。"
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning(f"Loomy QQ bridge failure type={type(exc).__name__}")
            reply = "Loomy 网关暂时连不上。"

    await send_segments(bot, event, reply, at_me=True, sender_uid=event.user_id)
