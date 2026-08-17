"""B站链接解析 (FEATURE_BILIBILI)

群里发 B 站视频链接(BV号/av号/b23.tv短链)自动回「封面+标题+UP主+数据」单条消息。
数据源: api.bilibili.com/x/web-interface/view —— 需要 buvid3 cookie 绕过风控
(2026-11-09 实测: 无 cookie 返回 -352 非 JSON, 随机 buvid3 即可), 全球可达无需中继。
"""

from __future__ import annotations

import re
import uuid

import httpx
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message, MessageSegment
from nonebot.log import logger

from . import outbound

_TIMEOUT_SECONDS = 10.0
_VIEW_URL = "https://api.bilibili.com/x/web-interface/view"
_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.bilibili.com"}
_BUVID = f"{str(uuid.uuid4()).upper()}infoc"

_BV_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")
_AV_RE = re.compile(r"\bav(\d{6,})", re.I)
_SHORT_RE = re.compile(r"(?:https?://)?b23\.tv/\S+")


def _detect_bili(text: str | None) -> tuple[str, str] | None:
    """识别 B站视频引用: ("bv", BV号) / ("av", 数字) / ("short", 短链); 未识别 None。"""
    if not text:
        return None
    match = _BV_RE.search(text)
    if match:
        return "bv", match.group(1)
    match = _AV_RE.search(text)
    if match:
        return "av", match.group(1)
    match = _SHORT_RE.search(text)
    if match:
        return "short", match.group(0)
    return None


def _humanize(n: int | float | None) -> str:
    n = int(n or 0)
    if n >= 100_000_000:
        return f"{n / 100_000_000:.1f}亿"
    if n >= 10_000:
        return f"{n / 10_000:.1f}万"
    return str(n)


def _normalize_view(payload: dict) -> dict | None:
    """view 响应 → 标准视频对象(纯函数, 供测试)。"""
    vid = payload or {}
    if not vid.get("bvid") and not vid.get("aid"):
        return None
    stat = vid.get("stat") or {}
    return {
        "bvid": vid.get("bvid", ""),
        "title": (vid.get("title") or "").strip(),
        "owner": (vid.get("owner") or {}).get("name", ""),
        "cover": vid.get("pic", ""),
        "view": _humanize(stat.get("view")),
        "danmaku": _humanize(stat.get("danmaku")),
        "like": _humanize(stat.get("like")),
        "duration_text": _fmt_duration(int(vid.get("duration") or 0)),
    }


def _fmt_duration(sec: int) -> str:
    if sec <= 0:
        return ""
    m, s = divmod(sec, 60)
    return f"{m}:{s:02d}"


async def _view_by_bvid(bvid: str) -> dict | None:
    async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
        resp = await client.get(
            _VIEW_URL,
            params={"bvid": bvid},
            headers=_HEADERS,
            cookies={"buvid3": _BUVID, "b_nut": "1731000000"},
        )
        resp.raise_for_status()
        payload = resp.json()
    if payload.get("code") != 0:
        logger.info(f"B站 view 未命中 bvid={bvid}: code={payload.get('code')}")
        return None
    return _normalize_view(payload.get("data") or {})


async def _resolve_short(url: str) -> tuple[str, str] | None:
    """b23.tv 短链跟随重定向, 解析成 bv/av。"""
    try:
        if not url.startswith("http"):
            url = f"https://{url}"
        async with httpx.AsyncClient(
            timeout=_TIMEOUT_SECONDS, follow_redirects=True
        ) as client:
            resp = await client.get(url, headers=_HEADERS, cookies={"buvid3": _BUVID})
        final_url = str(resp.url)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"B站短链解析失败: {type(exc).__name__}")
        return None
    match = _BV_RE.search(final_url)
    if match:
        return "bv", match.group(1)
    match = _AV_RE.search(final_url)
    if match:
        return "av", match.group(1)
    return None


async def _share_message(video: dict) -> Message:
    parts = Message()
    if video.get("cover"):
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
                resp = await client.get(video["cover"], headers=_HEADERS)
            resp.raise_for_status()
            import base64

            if len(resp.content) <= 2_000_000:
                parts += MessageSegment.image(f"base64://{base64.b64encode(resp.content).decode()}")
        except Exception as exc:  # noqa: BLE001 - 封面失败不影响主消息
            logger.warning(f"B站封面下载失败: {type(exc).__name__}")
    link = f"https://www.bilibili.com/video/{video['bvid']}" if video.get("bvid") else ""
    lines = [f"📺 {video['title']}"]
    if video.get("owner"):
        lines.append(f"👤 {video['owner']}")
    if video.get("duration_text"):
        lines.append(f"⏱ {video['duration_text']}")
    stats = f"▶ {_humanize(video.get('view'))} · 弹幕 {video.get('danmaku')} · 赞 {video.get('like')}"
    lines.append(stats)
    if link:
        lines.append(f"🔗 {link}")
    parts += MessageSegment.text("\n".join(lines))
    return parts


async def try_handle(bot: Bot, event: GroupMessageEvent, text: str) -> bool:
    """主路由入口: 消息里含 B站视频引用则回信息卡, 返回 True 吃掉消息。"""
    detected = _detect_bili(text)
    if detected is None:
        return False
    gid = event.group_id
    kind, value = detected
    if kind == "short":
        resolved = await _resolve_short(value)
        if not resolved:
            await outbound.send_event(
                bot,
                event,
                MessageSegment.reply(event.message_id) + "这个B站短链我没解析出来，发完整链接试试。",
                source="bilibili.short_unresolved",
            )
            return True
        kind, value = resolved

    try:
        if kind == "av":
            async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
                resp = await client.get(
                    _VIEW_URL,
                    params={"aid": value},
                    headers=_HEADERS,
                    cookies={"buvid3": _BUVID, "b_nut": "1731000000"},
                )
                resp.raise_for_status()
                payload = resp.json()
            video = _normalize_view((payload.get("data") or {}) if payload.get("code") == 0 else {})
        else:
            video = await _view_by_bvid(value)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"群 {gid} B站解析失败: {type(exc).__name__}: {exc}")
        video = None

    if not video:
        await outbound.send_event(
            bot,
            event,
            MessageSegment.reply(event.message_id) + "这个B站视频没找到，可能已删除或仅自见。",
            source="bilibili.not_found",
        )
        return True

    logger.info(f"群 {gid} B站链接解析: {video['title'][:30]}")
    share = await _share_message(video)
    try:
        await outbound.send_event(
            bot,
            event,
            MessageSegment.reply(event.message_id) + share,
            source="bilibili.card",
        )
    except Exception:  # noqa: BLE001
        logger.exception(f"群 {gid} B站信息卡发送失败")
    return True
