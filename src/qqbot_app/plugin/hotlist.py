"""今日热榜 —— 微博/知乎/B站 (FEATURE_HOTLISTS)

群里发「热搜」实时看三平台热榜合并摘要；每日早上定时推送（走 scheduler）。
所有源无官方 SLA：单源失败自动跳过该板块，全挂返回 None。
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime

import httpx
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message, MessageSegment
from nonebot.log import logger

from ..config import get_settings
from . import outbound

_SETTINGS = get_settings()
_TIMEOUT_SECONDS = 10.0

_WEIBO_URL = "https://weibo.com/ajax/side/hotSearch"
_WEIBO_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://weibo.com", "Cookie": "SUB="}
_ZHIHU_URL = "https://api.zhihu.com/topstory/hot-lists/total?limit=5"
_ZHIHU_HEADERS = {"User-Agent": "osee2un9Zh3FVal0UbyOs4p9eILQ="}
_BILI_URL = "https://api.bilibili.com/x/web-interface/popular?ps=5&pn=1"

_RELAY_WEIBO_URL = os.getenv("WEIBO_RELAY_URL", "").strip()

_TRIGGER_WORDS = ("查热搜", "热搜榜", "今日热榜", "热搜", "热榜")
_TOP_N = 5
_MAX_SECTION_CHARS = 400


def _truncate(items: list[str]) -> list[str]:
    out = []
    for it in items[:_TOP_N]:
        it = (it or "").strip()
        if len(it) > 40:
            it = it[:38] + "…"
        if it:
            out.append(it)
    return out


def _weibo_titles(payload: dict) -> list[str]:
    realtime = ((payload.get("data") or {}).get("realtime")) or []
    return _truncate([s.get("word", "") for s in realtime if s.get("word")])


def _zhihu_titles(payload: dict) -> list[str]:
    data = payload.get("data") or []
    return _truncate([((s.get("target") or {}).get("title") or "").strip() for s in data])


def _bili_titles(payload: dict) -> list[str]:
    data = (payload.get("data") or {}).get("list") or []
    return _truncate([s.get("title", "") for s in data])


async def _fetch_weibo() -> list[str]:
    async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
        try:
            resp = await client.get(_WEIBO_URL, headers=_WEIBO_HEADERS)
            resp.raise_for_status()
            payload = resp.json()
        except Exception:  # noqa: BLE001 - 主站直连被风控时切中继
            if not _RELAY_WEIBO_URL:
                raise
            resp = await client.get(_RELAY_WEIBO_URL)
            resp.raise_for_status()
            payload = resp.json()
    return _weibo_titles(payload)


async def _fetch_zhihu() -> list[str]:
    async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
        resp = await client.get(_ZHIHU_URL, headers=_ZHIHU_HEADERS)
        resp.raise_for_status()
        return _zhihu_titles(resp.json())


async def _fetch_bili() -> list[str]:
    async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
        resp = await client.get(_BILI_URL, headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        return _bili_titles(resp.json())


def _section(icon: str, name: str, titles: list[str]) -> str:
    lines = [f"{icon} {name}"]
    for i, t in enumerate(titles, 1):
        lines.append(f"{i}. {t}")
    text = "\n".join(lines)
    return text[:_MAX_SECTION_CHARS]


async def digest_text(now: datetime | None = None) -> str | None:
    """抓三平台热榜合并成一条摘要; 全部失败返回 None。"""
    results = await asyncio.gather(
        _fetch_weibo(), _fetch_zhihu(), _fetch_bili(), return_exceptions=True
    )
    sections = []
    for icon, name, res, src in (
        ("🔥", "微博热搜", results[0], "weibo"),
        ("📖", "知乎热榜", results[1], "zhihu"),
        ("📺", "B站热门", results[2], "bilibili"),
    ):
        if isinstance(res, BaseException):
            logger.warning(f"热榜 {src} 获取失败: {type(res).__name__}: {res}")
            continue
        titles = [t for t in res if t]
        if titles:
            sections.append(_section(icon, name, titles))
    if not sections:
        return None
    stamp = (now or datetime.now()).strftime("%m-%d %H:%M")
    header = f"📊 今日热榜（{stamp}）"
    return header + "\n\n" + "\n\n".join(sections)


_TRIGGER_WORDS = ("查热搜", "热搜榜", "今日热榜", "热搜", "热榜")


def _has_trigger(text: str | None) -> bool:
    if not text:
        return False
    stripped = text.strip()
    return stripped in _TRIGGER_WORDS or stripped.startswith(("查热搜", "热搜榜", "今日热榜"))


async def try_handle(bot: Bot, event: GroupMessageEvent, text: str) -> bool:
    """主路由入口: 命中热搜触发词则回实时摘要, 返回 True 吃掉消息。"""
    if not _has_trigger(text):
        return False
    gid = event.group_id
    digest = await digest_text()
    if not digest:
        await outbound.send_event(
            bot,
            event,
            MessageSegment.reply(event.message_id) + "热榜服务这会儿都不太通畅，等会儿再试？",
            source="hotlist.error",
        )
        return True
    logger.info(f"群 {gid} 热榜摘要已发送 ({len(digest)} chars)")
    try:
        await outbound.send_event(
            bot,
            event,
            MessageSegment.reply(event.message_id) + Message(MessageSegment.text(digest)),
            source="hotlist.digest",
        )
    except Exception:  # noqa: BLE001
        logger.exception(f"群 {gid} 热榜发送失败")
    return True


async def daily_digest_for_push() -> str | None:
    """供 scheduler 定时推送调用; 与实时查询同一数据源。"""
    return await digest_text()
