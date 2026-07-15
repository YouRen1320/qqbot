"""点歌 —— 音乐分享 (FEATURE_MUSIC)

群里发「点歌 <关键词>」或直接发 QQ 音乐/网易云歌曲链接, bot 回
「封面图 + 歌名/歌手/专辑 + 播放链接」的分享消息。音频与播放都由 QQ 客户端
侧完成, bot 只做一次搜索/解析请求 —— 零音频流量, 版权上等价于分享一个链接。

历史注记: v1 曾用 OneBot music 卡片(type=qq), 但卡片需要 NapCat 的音乐签名
服务(musicSignUrl), 2026-11 实测公共签名服务全部失效, 签名失败卡片被 QQ
丢弃(只发得出引用)。故降级为封面+链接形态; 若未来配置了可用签名服务,
见 _qq_share 内注释恢复卡片形态。

数据源(搜索按顺序容灾, 一个挂了自动换下一个):
1. QQ音乐 musicu.fcg (music.search.SearchCgiService) —— 主源, 有请求频率风控(code 2001)
2. QQ音乐 client_search_cp (soso 老接口) —— 同平台不同通道, 实测在 musicu 被限流时可用
3. 酷狗 mobilecdn v3 search —— 完全独立平台, 兜底
链接解析: QQ音乐 fcg_play_single_song.fcg (mid→歌曲信息) / 网易云 Meting 公共实例。
封面: y.gtimg.cn(QQ) / singerimg.kugou.com(酷狗) / Meting pic(网易)。
以上均无官方 SLA: 失败一律优雅降级为文本提示。
"""

from __future__ import annotations

import base64
import os
import re
import time
from datetime import date

import httpx
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message, MessageSegment
from nonebot.log import logger

from ..config import get_settings
from ..profile_loader import PROFILE
from . import db, outbound

_SETTINGS = get_settings()
_DAILY_PER_GROUP = _SETTINGS.music_daily_per_group
_SEARCH_TIMEOUT_SECONDS = 8.0
_LINK_TIMEOUT_SECONDS = 10.0
_COOLDOWN_SECONDS = 5.0

_API_URL = "https://u.y.qq.com/cgi-bin/musicu.fcg"
_SONG_INFO_URL = "https://c.y.qq.com/v8/fcg-bin/fcg_play_single_song.fcg"
_SOSO_URL = "https://c.y.qq.com/soso/fcgi-bin/client_search_cp"
_KUGOU_SEARCH_URL = "http://mobilecdn.kugou.com/api/v3/search/song"
_KUGOU_INFO_URL = "http://mobilecdn.kugou.com/api/v3/song/info"
_METING_URL = "https://api.injahow.cn/meting/"
_API_HEADERS = {"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"}
_QQ_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://y.qq.com/"}

_TRIGGER_WORDS = ("点歌", "来首歌", "放首歌")
_VOICE_TRIGGER_WORDS = ("语音点歌", "点歌语音")
_RECOMMEND_TRIGGER_WORDS = ("今日推荐", "每日推荐")
_STATS_TRIGGER_WORDS = ("点歌榜", "点歌排行")
_USAGE_HINT = (
    "点歌这样用：发送「点歌 歌名」或「点歌 歌手 - 歌名」，"
    "我来发分享链接和语音版（「语音点歌 歌名」只发语音）；"
    "「今日推荐」看网易云每日私人推荐。"
)

# Optional operator-supplied endpoints. Leave blank to use link sharing only.
_NETEASE_RELAY_URL = os.getenv("NETEASE_RELAY_URL", "").strip()
_NETEASE_RELAY_AUDIO_URL = os.getenv("NETEASE_RELAY_AUDIO_URL", "").strip()
_NETEASE_RELAY_DAILY_URL = os.getenv("NETEASE_RELAY_DAILY_URL", "").strip()
_AUDIO_MAX_BYTES = 12 * 1024 * 1024  # 12MB, 防超大文件打爆内存

# 链接识别: QQ 音乐(songDetail 页面里的 songmid) 与 网易云(song?id= 或 /song/)
_LINK_QQ_MID = re.compile(r"y\.qq\.com/(?:n/(?:ryqq|yqq)|portal)/song[Dd]etail/([A-Za-z0-9]+)")
_LINK_QQ_LEGACY = re.compile(r"y\.qq\.com/portal/song/([A-Za-z0-9]+)\.html")
_LINK_NETEASE_ID = re.compile(r"(?:music|y)\.163\.com/(?:m/)?song\?[^ ]*?id=(\d+)")
_LINK_NETEASE_PATH = re.compile(r"music\.163\.com/(?:m/)?song/(\d+)")
_LINK_SHORT = re.compile(r"(?:https?://)?(?:c6\.y\.qq\.com|163cn\.tv)/\S+")

# 每群每日计数 + 冷却，均为内存态（重启清零，对点歌场景可接受）
_daily_used: dict[int, tuple[date, int]] = {}
_last_sent_at: dict[int, float] = {}


def _parse_trigger(text: str | None) -> tuple[str | None, str]:
    """返回 (搜索词, 模式); 模式 ∈ {"search","voice","recommend"}; 搜索词为空串表示"要用法提示", None 表示未命中。"""
    if not text:
        return None, "search"
    stripped = text.strip()
    for word in _STATS_TRIGGER_WORDS:  # 点歌榜/点歌排行必须在"点歌"之前匹配
        if stripped == word or stripped.startswith(word):
            return "", "stats"
    for word in _RECOMMEND_TRIGGER_WORDS:
        if stripped == word or stripped.startswith(word):
            return "", "recommend"
    for word in _VOICE_TRIGGER_WORDS:  # 长词在前, 避免被"点歌"截胡
        if stripped == word:
            return "", "voice"
        if stripped.startswith(word):
            return stripped[len(word):].strip(" ：:，,。·-—"), "voice"
    for word in _TRIGGER_WORDS:
        if stripped == word:
            return "", "search"
        if stripped.startswith(word):
            return stripped[len(word):].strip(" ：:，,。·-—"), "search"
    return None, "search"


def _parse_query(text: str | None) -> str | None:
    """兼容入口: 命中触发词返回去掉触发词后的搜索词; 空触发词返回空串; 未命中返回 None。"""
    query, _voice = _parse_trigger(text)
    return query


def _detect_song_link(text: str | None) -> tuple[str, str] | None:
    """消息里识别音乐链接: ("qq", mid) / ("netease", id) / ("short", url); 未识别返回 None。"""
    if not text:
        return None
    for pattern in (_LINK_QQ_MID, _LINK_QQ_LEGACY):
        match = pattern.search(text)
        if match:
            return "qq", match.group(1)
    for pattern in (_LINK_NETEASE_ID, _LINK_NETEASE_PATH):
        match = pattern.search(text)
        if match:
            return "netease", match.group(1)
    match = _LINK_SHORT.search(text)
    if match:
        return "short", match.group(0)
    return None


def _first_song(payload: dict) -> dict | None:
    """从搜索响应提取第一首可分享的歌: {id, mid, name, singer, album}。"""
    if not isinstance(payload, dict):
        return None
    body = (
        payload.get("req", {})
        .get("data", {})
        .get("body", {})
        .get("song", {})
        .get("list", [])
    )
    for song in body:
        song_id = song.get("id")
        if not song_id:
            continue
        return _normalize_song(song)
    return None


async def _search_qq_musicu(query: str) -> dict | None:
    """QQ音乐主源(musicu.fcg); 被限流时返回空或抛异常, 由 _search_multi 换下一源。"""
    payload = {
        "req": {
            "method": "DoSearchForQQMusicDesktop",
            "module": "music.search.SearchCgiService",
            "param": {
                "search_type": 0,
                "query": query,
                "page_num": 1,
                "num_per_page": 5,
            },
        }
    }
    async with httpx.AsyncClient(timeout=_SEARCH_TIMEOUT_SECONDS) as client:
        resp = await client.post(_API_URL, json=payload, headers=_API_HEADERS)
        resp.raise_for_status()
        return _first_song(resp.json())


def _soso_song(item: dict) -> dict | None:
    """client_search_cp 的单条结果 → 标准歌曲对象。"""
    if not item.get("songid"):
        return None
    singers = "、".join(s.get("name", "") for s in item.get("singer", []) if s.get("name"))
    mid = item.get("songmid", "")
    album_mid = item.get("albummid", "")
    return {
        "id": item["songid"],
        "mid": mid,
        "name": item.get("songname", ""),
        "singer": singers or item.get("singername", ""),
        "album": item.get("albumname", ""),
        "album_mid": album_mid,
        "link": f"https://y.qq.com/n/ryqq/songDetail/{mid}",
        "cover_url": (
            f"https://y.gtimg.cn/music/photo_new/T002R500x500M000{album_mid}.jpg"
            if album_mid
            else ""
        ),
    }


def _kugou_song(item: dict, cover_url: str = "") -> dict | None:
    """酷狗 v3 search 的单条结果(+详情封面) → 标准歌曲对象。"""
    song_hash = item.get("hash", "")
    if not song_hash:
        return None
    return {
        "id": song_hash,
        "mid": "",
        "name": item.get("songname", ""),
        "singer": item.get("singername", ""),
        "album": item.get("album_name", ""),
        "album_mid": "",
        "link": f"https://www.kugou.com/mixsong/{song_hash}.html",
        "cover_url": cover_url,
    }


async def _search_qq_soso(query: str) -> dict | None:
    """QQ音乐备用源(client_search_cp 老接口), 与主源不同通道。"""
    async with httpx.AsyncClient(timeout=_SEARCH_TIMEOUT_SECONDS) as client:
        resp = await client.get(
            _SOSO_URL,
            params={"w": query, "format": "json", "p": 1, "n": 5},
            headers=_QQ_HEADERS,
        )
        resp.raise_for_status()
        songs = (resp.json().get("data") or {}).get("song") or {}
        for item in songs.get("list", []):
            song = _soso_song(item)
            if song:
                return song
    return None


async def _search_kugou(query: str) -> dict | None:
    """酷狗兜底源(v3 search + song/info 拿封面), 完全独立平台。"""
    async with httpx.AsyncClient(timeout=_SEARCH_TIMEOUT_SECONDS) as client:
        resp = await client.get(
            _KUGOU_SEARCH_URL,
            params={"format": "json", "keyword": query, "page": 1, "pagesize": 5},
            headers={"User-Agent": _API_HEADERS["User-Agent"]},
        )
        resp.raise_for_status()
        info_list = (resp.json().get("data") or {}).get("info") or []
        if not info_list:
            return None
        item = info_list[0]
        song_hash = item.get("hash", "")
        if not song_hash:
            return None
        cover_url = ""
        try:
            detail = await client.get(
                _KUGOU_INFO_URL,
                params={"hash": song_hash},
                headers={"User-Agent": _API_HEADERS["User-Agent"]},
            )
            detail.raise_for_status()
            cover_url = (detail.json().get("data") or {}).get("imgurl") or ""
        except Exception as exc:  # noqa: BLE001 - 封面失败不阻塞分享
            logger.warning(f"酷狗详情/封面失败: {type(exc).__name__}")
        return _kugou_song(item, cover_url)
    return None


async def _search_multi(query: str) -> dict | None:
    """按源顺序容灾搜索: musicu → soso → 酷狗, 全空返回 None。"""
    for name, fn in (
        ("qq_musicu", _search_qq_musicu),
        ("qq_soso", _search_qq_soso),
        ("kugou", _search_kugou),
    ):
        try:
            song = await fn(query)
        except Exception as exc:  # noqa: BLE001 - 单源异常换下一源
            logger.warning(f"音源 {name} 搜索异常: {type(exc).__name__}: {exc}")
            continue
        if song:
            song["source"] = name
            logger.info(f"音源 {name} 命中: {song.get('name')}")
            return song
    return None


def _normalize_song(song: dict, default_mid: str = "") -> dict:
    singers = "、".join(
        s.get("name", "") for s in song.get("singer", []) if s.get("name")
    )
    album = song.get("album") or {}
    album_mid = album.get("mid", "")
    mid = song.get("mid", default_mid)
    return {
        "id": song["id"],
        "mid": mid,
        "name": song.get("name", ""),
        "singer": singers,
        "album": album.get("name", ""),
        "album_mid": album_mid,
        "link": f"https://y.qq.com/n/ryqq/songDetail/{mid}",
        "cover_url": (
            f"https://y.gtimg.cn/music/photo_new/T002R500x500M000{album_mid}.jpg"
            if album_mid
            else ""
        ),
    }


async def _song_by_mid(mid: str) -> dict | None:
    """QQ 音乐 mid → 歌曲信息(含数字 id), 供 type=qq 卡片(链接解析用)。"""
    async with httpx.AsyncClient(timeout=_SEARCH_TIMEOUT_SECONDS) as client:
        resp = await client.get(
            _SONG_INFO_URL,
            params={"songmid": mid, "format": "json"},
            headers={"User-Agent": _API_HEADERS["User-Agent"]},
        )
        resp.raise_for_status()
        data = resp.json().get("data") or []
    for song in data:
        if song.get("id"):
            return _normalize_song(song, default_mid=mid)
    return None


async def _resolve_short_link(url: str) -> tuple[str, str] | None:
    """跟随短链重定向(c6.y.qq.com / 163cn.tv), 解析成 ("qq", mid)/("netease", id)。"""
    try:
        if not url.startswith("http"):
            url = f"https://{url}"
        async with httpx.AsyncClient(
            timeout=_LINK_TIMEOUT_SECONDS, follow_redirects=True
        ) as client:
            resp = await client.get(
                url, headers={"User-Agent": _API_HEADERS["User-Agent"]}
            )
        final_url = str(resp.url)
    except Exception as exc:  # noqa: BLE001 - 短链解析失败按未识别处理
        logger.warning(f"音乐短链解析失败: {url[:60]!r} {type(exc).__name__}")
        return None
    match = _LINK_QQ_MID.search(final_url) or _LINK_QQ_LEGACY.search(final_url)
    if match:
        return "qq", match.group(1)
    match = _LINK_NETEASE_ID.search(final_url) or _LINK_NETEASE_PATH.search(final_url)
    if match:
        return "netease", match.group(1)
    return None


async def _netease_song(nid: str) -> dict | None:
    """网易云 id → Meting 解析, 返回 custom 卡片所需字段(含代理音频 URL)。"""
    async with httpx.AsyncClient(timeout=_LINK_TIMEOUT_SECONDS) as client:
        resp = await client.get(
            _METING_URL,
            params={"server": "netease", "type": "song", "id": nid},
            headers={"User-Agent": _API_HEADERS["User-Agent"]},
        )
        resp.raise_for_status()
        items = resp.json()
    if not isinstance(items, list) or not items:
        return None
    item = items[0]
    if not item.get("url"):
        return None
    return {
        "id": nid,
        "name": item.get("name") or "网易云歌曲",
        "singer": item.get("artist") or "",
        "album": "",
        "link": f"https://music.163.com/song?id={nid}",
        "cover_url": item.get("pic") or "",
    }


async def _image_b64(url: str) -> str | None:
    """下载封面图转 base64; 失败返回 None(分享不带图也不影响可用性)。"""
    try:
        async with httpx.AsyncClient(timeout=_SEARCH_TIMEOUT_SECONDS) as client:
            resp = await client.get(url, headers={"User-Agent": _API_HEADERS["User-Agent"]})
        resp.raise_for_status()
        if len(resp.content) > 2_000_000:  # 2MB 上限, 防异常大图
            return None
        return base64.b64encode(resp.content).decode()
    except Exception as exc:  # noqa: BLE001 - 封面失败不阻塞分享
        logger.warning(f"音乐封面下载失败: {url[:60]!r} {type(exc).__name__}")
        return None


def _share_text(song: dict) -> str:
    lines = [f"🎵 {song['name']}"]
    if song.get("singer"):
        lines[0] += f" - {song['singer']}"
    if song.get("album"):
        lines.append(f"专辑：{song['album']}")
    lines.append(f"▶ 点开听：{song['link']}")
    return "\n".join(lines)


async def _share_message(song: dict) -> Message:
    """封面图 + 播放链接的分享消息(仅语音不可用时作为兜底)。

    说明: 官方音乐卡片(type=qq/custom)需要 NapCat 的音乐签名服务
    (musicSignUrl), 2026-11 实测公共签名服务均已失效, 签名失败卡片会被
    QQ 丢弃(只剩引用)。因此主形态为语音+文字单条; 若未来配置了可用签名
    服务, 可在此处恢复 MessageSegment.music("qq", id) 卡片形态。
    """
    parts = Message()
    if song.get("cover_url"):
        b64 = await _image_b64(song["cover_url"])
        if b64:
            parts += MessageSegment.image(f"base64://{b64}")
    parts += MessageSegment.text(_share_text(song))
    return parts


def _normalize_netease_item(item: dict) -> dict:
    artists = "、".join(a.get("name", "") for a in item.get("artists", []) if a.get("name"))
    return {
        "id": item["id"],
        "name": item.get("name", ""),
        "singer": artists,
    }


def _pick_netease(songs: list[dict], name: str, singer: str) -> dict | None:
    """从网易云候选里挑最匹配的: 歌名精确匹配权重最高, 歌手命中次之; 全不沾边返回 None。"""

    def norm(s: str) -> str:
        return re.sub(r"[\s()（）\[\]【】·\-—]", "", s or "").lower()

    target_name = norm(name)
    target_singer = norm(singer.split("、")[0]) if singer else ""
    best, best_score = None, 0
    for item in songs:
        item_name = norm(item.get("name", ""))
        # 歌名不沾边直接跳过 —— 只靠歌手匹配会发错歌
        if not target_name or (target_name not in item_name and item_name not in target_name):
            continue
        score = 0
        if item_name == target_name:
            score += 3
        else:
            score += 1
        if target_singer and target_singer in norm(item.get("singer", "")):
            score += 2
        if score > best_score:
            best, best_score = item, score
    return best


async def _search_netease_relay(query: str) -> list[dict]:
    """通过可选中继搜索歌曲。"""
    if not _NETEASE_RELAY_URL:
        return []
    async with httpx.AsyncClient(timeout=_LINK_TIMEOUT_SECONDS) as client:
        resp = await client.get(
            _NETEASE_RELAY_URL,
            params={"s": query, "type": 1, "limit": 10},
            headers={"User-Agent": _API_HEADERS["User-Agent"]},
        )
        resp.raise_for_status()
        songs = (resp.json().get("result") or {}).get("songs") or []
    return [_normalize_netease_item(s) for s in songs if s.get("id")]


async def _audio_via_relay(nid: int) -> str | None:
    """首选: 自建中继返回的原始音频流。"""
    if not _NETEASE_RELAY_AUDIO_URL:
        return None
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, read=90.0)) as client:
            async with client.stream(
                "GET", _NETEASE_RELAY_AUDIO_URL, params={"id": str(nid)}
            ) as resp:
                ctype = resp.headers.get("content-type", "")
                if "audio" not in ctype and "octet-stream" not in ctype:
                    logger.info(f"中继无音频 id={nid}: {ctype}")
                    return None
                buf = bytearray()
                async for chunk in resp.aiter_bytes(64 * 1024):
                    buf.extend(chunk)
                    if len(buf) > _AUDIO_MAX_BYTES:
                        logger.info(f"中继音频超限 id={nid}, 放弃")
                        return None
        if len(buf) < 100_000:
            return None
        return base64.b64encode(bytes(buf)).decode()
    except Exception as exc:  # noqa: BLE001 - 语音是增强功能, 失败静默降级
        logger.warning(f"中继音频拉取失败 id={nid}: {type(exc).__name__}: {exc}")
        return None


async def _audio_via_meting(nid: int) -> str | None:
    """兜底: 公共 Meting 实例代理(免费歌可用, VIP 歌返回错误页)。"""
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, read=90.0), follow_redirects=True
        ) as client:
            async with client.stream(
                "GET",
                _METING_URL,
                params={"server": "netease", "type": "url", "id": str(nid)},
                headers={"User-Agent": _API_HEADERS["User-Agent"]},
            ) as resp:
                ctype = resp.headers.get("content-type", "")
                if "audio" not in ctype:
                    logger.info(f"网易云 {nid} 无可用音频(VIP/版权), content-type={ctype}")
                    return None
                buf = bytearray()
                async for chunk in resp.aiter_bytes(64 * 1024):
                    buf.extend(chunk)
                    if len(buf) > _AUDIO_MAX_BYTES:
                        logger.info(f"网易云 {nid} 音频超过 {_AUDIO_MAX_BYTES} 上限, 放弃语音")
                        return None
        if len(buf) < 100_000:  # <100KB 多为报错页/占位
            return None
        return base64.b64encode(bytes(buf)).decode()
    except Exception as exc:  # noqa: BLE001 - 语音是增强功能, 失败静默降级
        logger.warning(f"网易云 {nid} 音频拉取失败: {type(exc).__name__}: {exc}")
        return None


async def _netease_audio_b64(nid: int) -> str | None:
    """拉网易云音频: 自建中继(带账号cookie)优先, 公共 Meting 兜底。"""
    return await _audio_via_relay(nid) or await _audio_via_meting(nid)


async def _voice_for(song: dict) -> MessageSegment | None:
    """为已点歌曲生成网易云语音段: 中继搜索 → 匹配 → 拉音频; 任何一步失败返回 None。"""
    singer_first = (song.get("singer") or "").split("、")[0]
    query = " ".join(x for x in (song.get("name", ""), singer_first) if x).strip()
    if not query:
        return None
    try:
        candidates = await _search_netease_relay(query)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"网易云中继搜索失败: {type(exc).__name__}: {exc}")
        return None
    match = _pick_netease(candidates, song.get("name", ""), song.get("singer", ""))
    if not match:
        logger.info(f"网易云无匹配语音版: {song.get('name')}")
        return None
    b64 = await _netease_audio_b64(match["id"])
    if not b64:
        return None
    return MessageSegment.record(f"base64://{b64}")


def _recommend_songs(payload: dict) -> list[dict]:
    """网易云每日推荐响应 → 前3首标准歌曲对象(纯函数, 供测试)。"""
    daily = ((payload.get("data") or {}).get("dailySongs")) or []
    out: list[dict] = []
    for s in daily:
        nid = s.get("id")
        if not nid:
            continue
        out.append({
            "id": nid,
            "name": s.get("name", ""),
            "singer": "、".join(a.get("name", "") for a in s.get("artists", []) if a.get("name")),
            "album": (s.get("album") or {}).get("name", ""),
            "link": f"https://music.163.com/song?id={nid}",
            "cover_url": ((s.get("album") or {}).get("picUrl")) or "",
        })
        if len(out) == 3:
            break
    return out


async def _handle_recommend(bot: Bot, event: GroupMessageEvent, gid: int) -> None:
    """「今日推荐」: 获取每日推荐，单条消息发三首。"""
    if not _NETEASE_RELAY_DAILY_URL:
        await _reply(bot, event, "未配置每日推荐服务。", source="music.recommend_disabled")
        return
    try:
        async with httpx.AsyncClient(timeout=_LINK_TIMEOUT_SECONDS) as client:
            resp = await client.post(_NETEASE_RELAY_DAILY_URL)
            resp.raise_for_status()
            picked = _recommend_songs(resp.json())
    except Exception as exc:  # noqa: BLE001 - 降级为提示
        logger.warning(f"群 {gid} 每日推荐获取失败: {type(exc).__name__}: {exc}")
        await _reply(
            bot,
            event,
            "每日推荐这会儿不可用，等会儿再试？",
            source="music.recommend_error",
        )
        return
    if not picked:
        await _reply(
            bot,
            event,
            "今天的推荐列表暂时是空的，明天再来看？",
            source="music.recommend_empty",
        )
        return
    parts = Message()
    if picked[0].get("cover_url"):
        b64 = await _image_b64(picked[0]["cover_url"])
        if b64:
            parts += MessageSegment.image(f"base64://{b64}")
    lines = ["🎧 今日网易云推荐"]
    for i, s in enumerate(picked, 1):
        lines.append(f"{i}. {s['name']} - {s['singer']}")
        lines.append(f"   ▶ {s['link']}")
    parts += MessageSegment.text("\n".join(lines))
    logger.info(f"群 {gid} 每日推荐已发送 ({len(picked)} 首)")
    await _reply(bot, event, parts, source="music.recommend")


def _bump_daily(gid: int) -> None:
    today = date.today()
    used_date, used = _daily_used.get(gid, (today, 0))
    _daily_used[gid] = (today, used + 1 if used_date == today else 1)


def _daily_remaining(gid: int) -> int:
    used_date, used = _daily_used.get(gid, (date.today(), 0))
    if used_date != date.today():
        return _DAILY_PER_GROUP
    return max(0, _DAILY_PER_GROUP - used)


def _limit_denial(gid: int) -> str | None:
    """冷却/每日限额检查, 被拒返回提示文本, 通过返回 None。"""
    now = time.monotonic()
    if now - _last_sent_at.get(gid, 0.0) < _COOLDOWN_SECONDS:
        logger.info(f"群 {gid} 点歌冷却中, 跳过")
        return "点歌太快啦，休息几秒再来。"
    if _daily_remaining(gid) <= 0:
        logger.info(f"群 {gid} 点歌达到每日上限 {_DAILY_PER_GROUP}")
        return f"今天的点歌额度用完啦（每群每天 {_DAILY_PER_GROUP} 首），明天再来。"
    return None


def _mark_sent(gid: int) -> None:
    _last_sent_at[gid] = time.monotonic()
    _bump_daily(gid)


async def _reply(bot: Bot, event: GroupMessageEvent, segment, source: str) -> None:
    try:
        message = MessageSegment.reply(event.message_id) + segment
        await outbound.send_event(
            bot,
            event,
            message,
            source=source,
        )
    except Exception:  # noqa: BLE001 - 发送失败不影响主流程
        logger.exception(f"群 {event.group_id} 点歌回复发送失败 source={source}")


async def _handle_search(
    bot: Bot, event: GroupMessageEvent, gid: int, query: str
) -> None:
    try:
        song = await _search_multi(query)
    except Exception as exc:  # noqa: BLE001 - 接口异常统一降级为文本提示
        logger.warning(f"群 {gid} 点歌搜索失败: {type(exc).__name__}: {exc}")
        await _reply(
            bot,
            event,
            "点歌服务这会儿不太通畅，等会儿再试一次？",
            source="music.search_error",
        )
        return
    if not song:
        await _reply(
            bot,
            event,
            f"没找到「{query}」，换个关键词试试？",
            source="music.not_found",
        )
        return
    title = song["name"]
    suffix = f" - {song['singer']}" if song["singer"] else ""
    logger.info(f"群 {gid} 点歌命中[{song.get('source')}]: {title}{suffix}")
    _mark_sent(gid)
    await db.add_music_request(
        gid, event.user_id, song["name"], song.get("singer", ""), song.get("source", "")
    )

    voice = await _voice_for(song)
    if voice is not None:
        # 语音必须裸发: 带引用回复/文字的组合消息手机QQ渲染成
        # 「该消息类型暂不支持查看」(voice+reply 组合不受支持)
        try:
            await outbound.send_event(bot, event, voice, source="music.voice")
        except Exception:  # noqa: BLE001
            logger.exception(f"群 {gid} 语音发送失败")
    share = await _share_message(song)
    await _reply(bot, event, share, source="music.card")


async def _handle_stats(bot: Bot, event: GroupMessageEvent, gid: int) -> None:
    """「点歌榜」: 本群近 7 天点歌统计, 单条消息。"""
    try:
        top_songs, top_users = await db.music_leaderboard(gid)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"群 {gid} 点歌榜查询失败: {type(exc).__name__}: {exc}")
        await _reply(bot, event, "点歌榜这会儿查不了，等会儿再试？", source="music.stats_error")
        return
    if not top_songs:
        await _reply(bot, event, "本周还没人点歌，来一首？", source="music.stats_empty")
        return
    nicks = PROFILE.known_nicks(gid)
    lines = ["📊 本周点歌榜（近 7 天）"]
    for i, s in enumerate(top_songs, 1):
        name = f"{s['song_name']} - {s['singer']}" if s["singer"] else s["song_name"]
        lines.append(f"{i}. {name} ×{s['c']}")
    kings = []
    for u in top_users:
        uid = u["user_id"]
        kings.append(f"{nicks.get(uid, str(uid))} ×{u['c']}")
    lines.append("🎤 点歌王：" + "、".join(kings))
    logger.info(f"群 {gid} 点歌榜已发送")
    await _reply(bot, event, MessageSegment.text("\n".join(lines)), source="music.stats")


async def _handle_link(
    bot: Bot, event: GroupMessageEvent, gid: int, link: tuple[str, str]
) -> None:
    kind, value = link
    if kind == "short":
        resolved = await _resolve_short_link(value)
        if not resolved:
            await _reply(
                bot,
                event,
                "这个音乐短链我没解析出来，发完整链接或直接「点歌 歌名」试试。",
                source="music.short_unresolved",
            )
            return
        kind, value = resolved

    if kind == "qq":
        song = await _song_by_mid(value)
        if not song:
            await _reply(
                bot,
                event,
                "这个 QQ 音乐链接对应的歌没找到，可能已下架。",
                source="music.qq_link_missing",
            )
            return
        logger.info(f"群 {gid} 链接分享(QQ音乐): {song['name']}")
        _mark_sent(gid)
        share = await _share_message(song)
        await _reply(bot, event, share, source="music.link_card")
        return

    song = await _netease_song(value)
    if not song:
        await _reply(
            bot,
            event,
            "这首网易云的歌拿不到播放地址（可能是 VIP 或版权限制），可以直接点链接去听。",
            source="music.netease_missing",
        )
        return
    logger.info(f"群 {gid} 链接分享(网易云): {song['name']}")
    _mark_sent(gid)
    share = await _share_message(song)
    await _reply(bot, event, share, source="music.link_card")


async def try_handle(bot: Bot, event: GroupMessageEvent, text: str) -> bool:
    """主路由入口: 命中「点歌」/链接/今日推荐则处理, 返回 True 吃掉消息; 否则 False 交回聊天流程。"""
    query, mode = _parse_trigger(text)
    link = _detect_song_link(text) if query is None else None
    if query is None and link is None:
        return False

    gid = event.group_id

    if query == "":
        await _reply(bot, event, _USAGE_HINT, source="music.usage_hint")
        return True

    denial = _limit_denial(gid)
    if denial:
        await _reply(bot, event, denial, source="music.limit")
        return True

    if mode == "recommend":
        await _handle_recommend(bot, event, gid)
        return True
    if mode == "stats":
        await _handle_stats(bot, event, gid)
        return True
    if link is None:
        await _handle_search(bot, event, gid, query or "")
    else:
        await _handle_link(bot, event, gid, link)
    return True
