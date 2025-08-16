"""Extract current and replied-to media from OneBot messages."""

from __future__ import annotations

import html
import re

from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent
from nonebot.log import logger

_RECENT_IMAGE_PHRASES = (
    "这张图",
    "那张图",
    "这张照片",
    "那张照片",
    "刚才那张",
    "刚才的图",
    "刚发的图",
    "刚才那图",
    "刚刚那张",
    "上面那张",
    "上面的图",
    "上面这张",
    "看这张",
    "看看这张",
    "评价这张",
    "评价一下图",
    "评价图",
    "这张是",
    "那张是",
    "识别一下",
    "图片里",
    "图片有什么",
    "图片是什么",
    "图片是谁",
    "图里有什么",
    "图里是谁",
    "我发的图片",
    "我发的图",
    "这个图片",
    "这个图",
    "那个图",
    "这个头像",
    "那个头像",
    "这头像",
    "那头像",
    "刚才的头像",
    "刚发的头像",
    "上面的头像",
    "刚发图片",
    "刚才图片",
)

_IMAGE_REVIEW_NOUN_RE = re.compile(r"(?:图片|照片|头像|图(?!书))")
_IMAGE_REVIEW_VERBS = (
    "看",
    "评价",
    "点评",
    "锐评",
    "识别",
    "分析",
    "说说",
    "怎么样",
    "好看",
    "像什么",
    "是什么",
    "是谁",
)
_SELF_AVATAR_RE = re.compile(r"(?:我|我的|本人)(?:的)?(?:qq)?头像", re.IGNORECASE)
_OTHER_AVATAR_RE = re.compile(r"(?:他|她|对方|这个人|那个人)(?:的)?(?:qq)?头像", re.IGNORECASE)
_CQ_IMAGE_RE = re.compile(r"\[CQ:image,([^\]]*)\]", re.IGNORECASE)
_CQ_FIELD_RE = re.compile(r"(?:^|,)(url|file)=([^,\]]+)", re.IGNORECASE)

_RECENT_AUDIO_PHRASES = (
    "这段语音",
    "那段语音",
    "刚才的语音",
    "刚发的语音",
    "上一条语音",
    "上条语音",
    "听一下",
    "听听",
    "转写一下",
    "语音里",
)


def extract_image_urls(event: GroupMessageEvent) -> list[str]:
    """Return all HTTP image references in the current message."""
    urls: list[str] = []
    for segment in event.message:
        if segment.type != "image":
            continue
        url = segment.data.get("url") or segment.data.get("file")
        if url and url.startswith(("http://", "https://")):
            urls.append(url)
    return urls


def extract_image_url(event: GroupMessageEvent) -> str | None:
    """Return the first current-message image URL, if present."""
    urls = extract_image_urls(event)
    return urls[0] if urls else None


def extract_media_markers(event: GroupMessageEvent) -> list[str]:
    """媒体占位标记（[图片]/[视频]/[语音]），用于把纯媒体消息记进聊天历史。

    动画表情（QQ 表情包）被排除：它们数量巨大且无信息量，
    记入历史会污染上下文和水群统计（chat-audit P2-19）。
    """
    markers: list[str] = []
    for segment in event.message:
        if segment.type == "image":
            summary = str(segment.data.get("summary") or "")
            if "动画表情" in summary:
                continue
            markers.append("[图片]")
        elif segment.type == "video":
            markers.append("[视频]")
        elif segment.type == "record":
            markers.append("[语音]")
    return markers


def extract_video_url(event: GroupMessageEvent) -> str | None:
    """Return the first native OneBot video URL, if present."""
    for segment in event.message:
        if segment.type != "video":
            continue
        url = segment.data.get("url") or segment.data.get("file")
        if url and url.startswith(("http://", "https://")):
            return url
    return None


def extract_audio_url(event: GroupMessageEvent) -> str | None:
    """Return the first HTTP OneBot voice-record URL in the current message."""
    for segment in event.message:
        if segment.type != "record":
            continue
        url = segment.data.get("url") or segment.data.get("file")
        if url and str(url).startswith(("http://", "https://")):
            return str(url)
    return None


def extract_share_url(event: GroupMessageEvent) -> str | None:
    """从 QQ JSON 分享卡片中提取视频站链接。

    QQ 客户端分享抖音/B站等链接时，消息段类型是 ``json`` 而非 ``text``，
    ``get_plaintext()`` 不会返回卡片内的 URL。此函数解析 JSON 卡片的
    ``jumpUrl`` / ``qqdocurl`` 字段，返回第一个匹配视频站正则的 URL。
    """
    import json as _json
    import re as _re

    _VIDEO_URL_RE = _re.compile(
        r"https?://(?:v\.douyin\.com|"
        r"(?:www\.)?douyin\.com/video|"
        r"www\.iesdouyin\.com/share|"
        r"v\.kuaishou\.com|"
        r"(?:www\.)?kuaishou\.com/short-video|"
        r"xhslink\.com|"
        r"(?:www\.)?xiaohongshu\.com|"
        r"b23\.tv|"
        r"(?:www|m)\.bilibili\.com/video|"
        r"h5\.pipix\.com|"
        r"(?:www\.)?pipix\.com)/\S+"
    )

    for segment in event.message:
        if segment.type != "json":
            continue
        raw = segment.data.get("raw") or ""
        if not raw:
            continue
        for match in _VIDEO_URL_RE.finditer(raw):
            url = match.group(0)
            url = url.rstrip("'\"")
            if url:
                return url
        try:
            payload = _json.loads(raw)
        except (TypeError, ValueError):
            continue
        meta = payload.get("meta") or {}
        for category in meta.values():
            if not isinstance(category, dict):
                continue
            for field in ("jumpUrl", "qqdocurl", "url"):
                val = category.get(field, "")
                if isinstance(val, str) and val.startswith(("http://", "https://")):
                    return val
    return None


def wants_recent_image(text: str) -> bool:
    """Only reuse a recent image when the user's wording makes that intent explicit."""
    return bool(text) and any(phrase in text for phrase in _RECENT_IMAGE_PHRASES)


def wants_image_review(text: str) -> bool:
    """Recognize an explicit request to inspect an image rather than discuss images generally."""
    value = "".join((text or "").strip().split())
    if not value or not _IMAGE_REVIEW_NOUN_RE.search(value):
        return False
    if wants_recent_image(value) or _SELF_AVATAR_RE.search(value) or _OTHER_AVATAR_RE.search(value):
        return True
    return any(verb in value for verb in _IMAGE_REVIEW_VERBS)


def avatar_target_user_id(
    text: str,
    *,
    sender_user_id: int,
    explicit_target_ids: set[int] | frozenset[int] = frozenset(),
) -> int:
    """Resolve explicit self/mentioned-member avatar requests without guessing a target."""
    value = "".join((text or "").strip().split())
    if not wants_image_review(value) or "头像" not in value:
        return 0
    if _SELF_AVATAR_RE.search(value):
        return int(sender_user_id)
    targets = sorted(int(user_id) for user_id in explicit_target_ids if int(user_id) > 0)
    if len(targets) == 1 and (_OTHER_AVATAR_RE.search(value) or "头像" in value):
        return targets[0]
    return 0


def qq_avatar_url(user_id: int) -> str:
    """Return QQ's public HTTPS avatar endpoint for an explicitly requested member."""
    return f"https://q1.qlogo.cn/g?b=qq&nk={int(user_id)}&s=640"


async def resolve_context_image_urls(
    bot: Bot,
    event: GroupMessageEvent,
    text: str,
    *,
    sender_user_id: int,
    explicit_target_ids: set[int] | frozenset[int] = frozenset(),
    recent_image_url: str = "",
) -> tuple[list[str], str]:
    """Resolve quoted, explicit avatar, then explicitly referenced recent images."""
    quoted = await extract_reply_image_urls(bot, event)
    if quoted:
        return quoted, "reply"
    avatar_user_id = avatar_target_user_id(
        text,
        sender_user_id=sender_user_id,
        explicit_target_ids=explicit_target_ids,
    )
    if avatar_user_id:
        return [qq_avatar_url(avatar_user_id)], "avatar"
    if wants_recent_image(text) and recent_image_url.startswith(("http://", "https://")):
        return [recent_image_url], "recent"
    return [], ""


def wants_recent_audio(text: str) -> bool:
    """Only reuse a recent voice message when the wording explicitly refers to it."""
    return bool(text) and any(phrase in text for phrase in _RECENT_AUDIO_PHRASES)


async def extract_reply_image_urls(bot: Bot, event: GroupMessageEvent) -> list[str]:
    """Resolve image URLs from the message referenced by a OneBot reply segment."""
    urls: list[str] = []

    def collect(segments) -> None:
        if isinstance(segments, str):
            for match in _CQ_IMAGE_RE.finditer(segments):
                for field in _CQ_FIELD_RE.finditer(match.group(1)):
                    value = html.unescape(field.group(2))
                    if value.startswith(("http://", "https://")):
                        urls.append(value)
                        break
            return
        if isinstance(segments, dict):
            segments = [segments]
        try:
            iterator = iter(segments or ())
        except TypeError:
            return
        for segment in iterator:
            segment_type = (
                getattr(segment, "type", None) if not isinstance(segment, dict) else segment.get("type")
            )
            data = getattr(segment, "data", None) if not isinstance(segment, dict) else segment.get("data")
            if segment_type == "image" and data:
                url = data.get("url") or data.get("file")
                if url and str(url).startswith(("http://", "https://")):
                    urls.append(str(url))

    reply = getattr(event, "reply", None)
    if reply is not None and getattr(reply, "message", None) is not None:
        collect(reply.message)
        if urls:
            return urls

    reply_id = None
    for segment in event.message:
        if segment.type == "reply":
            reply_id = segment.data.get("id")
            break
    if not reply_id:
        return urls

    try:
        message = await bot.get_msg(message_id=int(reply_id))
    except Exception as exc:
        logger.warning(f"群 {event.group_id} 取被回复消息失败 id={reply_id}: {exc}")
        return urls

    raw = (message or {}).get("message") or (message or {}).get("raw_message")
    # NoneBot's Message is an iterable sequence but not necessarily a built-in list.
    collect(raw)
    return urls


async def extract_reply_audio_urls(bot: Bot, event: GroupMessageEvent) -> list[str]:
    """Resolve voice-record URLs from the message referenced by a OneBot reply segment."""
    urls: list[str] = []

    def collect(segments) -> None:
        for segment in segments or []:
            segment_type = (
                getattr(segment, "type", None) if not isinstance(segment, dict) else segment.get("type")
            )
            data = getattr(segment, "data", None) if not isinstance(segment, dict) else segment.get("data")
            if segment_type == "record" and data:
                url = data.get("url") or data.get("file")
                if url and str(url).startswith(("http://", "https://")):
                    urls.append(str(url))

    reply = getattr(event, "reply", None)
    if reply is not None and getattr(reply, "message", None) is not None:
        collect(reply.message)
        if urls:
            return urls

    reply_id = None
    for segment in event.message:
        if segment.type == "reply":
            reply_id = segment.data.get("id")
            break
    if not reply_id:
        return urls
    try:
        message = await bot.get_msg(message_id=int(reply_id))
    except Exception as exc:
        logger.warning(f"群 {event.group_id} 取被回复语音失败 id={reply_id}: {exc}")
        return urls
    raw = (message or {}).get("message")
    if isinstance(raw, list):
        collect(raw)
    elif isinstance(raw, str):
        for match in re.finditer(r"\[CQ:record,([^\]]*)\]", raw):
            url_match = re.search(r"(?:url|file)=([^,\]]+)", match.group(1))
            if url_match and url_match.group(1).startswith(("http://", "https://")):
                urls.append(url_match.group(1))
    return urls
