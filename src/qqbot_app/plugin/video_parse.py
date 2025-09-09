"""
视频解析 —— 抖音/快手/小红书/B站/皮皮虾 等去水印 + AI 看内容
- A：yt-dlp 拿无水印 video URL + metadata（标题/作者/时长）
- B：ffmpeg 抽 4 帧合成 2×2 grid → omni 多模态 → 一句总结
- 触发：检测到视频链接走 A；@bot 或含 "解析/讲讲/讲一下" 走 A+B
- 长视频上限 5 分钟（超过只发标题，不下载也不抽帧）
"""

import asyncio
import base64
import json
import os
import re
import shutil
import tempfile
import uuid
from typing import Optional

import httpx
from nonebot.log import logger

from . import file_server, multimodal


def _ffmpeg_bin() -> str:
    """优先用 imageio-ffmpeg 自带二进制，回退到系统 ffmpeg。"""
    try:
        import imageio_ffmpeg  # type: ignore

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def readiness_report() -> list[tuple[bool, str]]:
    """逐项检查视频功能运行前提；启动时打日志，灰度前一眼看清缺什么。"""
    report: list[tuple[bool, str]] = []
    try:
        import yt_dlp  # type: ignore  # noqa: F401

        report.append((True, "yt-dlp 可用"))
    except ImportError:
        report.append((False, "缺少 yt-dlp（需要 media extra 或 all-features 镜像）"))

    try:
        ffmpeg_path = _ffmpeg_bin()
        ffmpeg_ok = shutil.which(ffmpeg_path) is not None
    except Exception:
        ffmpeg_path, ffmpeg_ok = "ffmpeg", False
    if ffmpeg_ok:
        report.append((True, f"ffmpeg 可用: {ffmpeg_path}"))
    else:
        report.append((False, "ffmpeg 不可用（帧抽取降级会失效，只剩元信息）"))

    if os.getenv("AI_MODEL_OMNI", "").strip():
        report.append((True, f"omni 多模态模型已显式配置: {os.getenv('AI_MODEL_OMNI').strip()}"))
    else:
        report.append((False, "AI_MODEL_OMNI 未配置，帧总结复用主模型（需其具备多模态能力）"))

    if os.getenv("DOUYIN_API", "").strip():
        report.append((True, "DOUYIN_API 已配置"))
    else:
        report.append((False, "DOUYIN_API 未配置，抖音链接靠 yt-dlp 直解（成功率不稳）；B 站不受影响"))

    relay = os.getenv("FILE_RELAY_BASE_URL", "http://127.0.0.1:8080/file/").strip()
    if "127.0.0.1" in relay or "localhost" in relay:
        report.append((False, f"FILE_RELAY_BASE_URL 指向本机回环（{relay}），仅同主机 NapCat 可达"))
    else:
        report.append((True, f"FILE_RELAY_BASE_URL: {relay}"))
    return report


def log_readiness() -> None:
    for ok, message in readiness_report():
        logger.log("INFO" if ok else "WARNING", f"视频功能就绪检查 {'✅' if ok else '⚠️'} {message}")


# 链接识别正则（短链 + 长链都覆盖）
_VIDEO_URL_PATTERNS = [
    re.compile(r"https?://v\.douyin\.com/\S+"),
    re.compile(r"https?://(?:www\.)?douyin\.com/video/\S+"),
    re.compile(r"https?://www\.iesdouyin\.com/share/\S+"),
    re.compile(r"https?://v\.kuaishou\.com/\S+"),
    re.compile(r"https?://(?:www\.)?kuaishou\.com/short-video/\S+"),
    re.compile(r"https?://xhslink\.com/\S+"),
    re.compile(r"https?://(?:www\.)?xiaohongshu\.com/\S+"),
    re.compile(r"https?://b23\.tv/\S+"),
    re.compile(r"https?://(?:www|m)\.bilibili\.com/video/\S+"),
    re.compile(r"https?://h5\.pipix\.com/\S+"),
    re.compile(r"https?://(?:www\.)?pipix\.com/\S+"),
]

# 短链域名（需要 follow 301/302 拿到 canonical URL，再交给 yt-dlp）
_SHORT_LINK_DOMAINS = (
    "b23.tv",
    "v.douyin.com",
    "v.kuaishou.com",
    "xhslink.com",
    "h5.pipix.com",
)

# 通用浏览器 UA（部分站点 HEAD 不带 UA 直接 412）
_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

# cookies 文件路径：抖音/快手等站点风控要 cookies 才解得动
# 用户从浏览器导出 cookies.txt（Netscape 格式）丢到 data/cookies.txt 即可
# Relative paths work in both a local checkout and the container WORKDIR.
_COOKIES_FILE = os.environ.get("YT_DLP_COOKIES", "./data/cookies.txt")
if os.path.isfile(_COOKIES_FILE):
    logger.info(f"yt-dlp cookies 已加载: {_COOKIES_FILE}")
else:
    logger.info(f"yt-dlp cookies 未配置（{_COOKIES_FILE} 不存在），抖音/快手等可能失败")

# 触发"AI 看内容"（B 模式）的关键词
_TRIGGER_WORDS = ("解析", "讲讲", "讲一下", "什么内容", "啥内容", "看一下", "看下", "总结一下", "总结下")

# 长视频上限（秒）—— 超过只发标题
MAX_DURATION_SECONDS = 300

# Group relay accepts videos up to the same five-minute processing ceiling.
# The independent 30 MB streaming cap in prepare_relay_video remains the final
# size guard, so a long but compact clip can be sent without risking disk/RAM.
VIDEO_RELAY_MAX_DURATION_SECONDS = MAX_DURATION_SECONDS


def should_relay_video(duration: int) -> bool:
    """Whether duration is eligible; actual downloaded bytes are checked separately."""
    return 0 < int(duration or 0) <= VIDEO_RELAY_MAX_DURATION_SECONDS


# NapCat 拉本地中转视频的 base URL（docker0 网桥）
_RELAY_BASE_URL = os.environ.get("FILE_RELAY_BASE_URL", "http://127.0.0.1:8080/file/")

# 可选代理：美国服务器访问抖音/B站等国内站点可能被风控，配置 HTTP 代理绕过
# 例如 export VIDEO_PROXY=http://127.0.0.1:7890
_VIDEO_PROXY = os.environ.get("VIDEO_PROXY", "").strip()

# 视频下载临时目录（Docker tmpfs 空间有限时可改挂载点）
_TMP_DIR = os.environ.get("VIDEO_TMP_DIR", "/tmp")


def _proxy_kwargs() -> dict:
    """返回 httpx 代理参数（仅当配置了 VIDEO_PROXY 时）。"""
    if _VIDEO_PROXY:
        return {"proxy": _VIDEO_PROXY}
    return {}


def extract_url(text: str) -> Optional[str]:
    """从消息文本里抓第一个视频站点 URL。
    QQ 客户端有时把短链中间换行（如 `v.douyin.com/R1Hxg4Ax\\nPBE/`），需拼回来。"""
    for pat in _VIDEO_URL_PATTERNS:
        m = pat.search(text)
        if m:
            url = m.group(0)
            # 短链且不以 / 收尾 → 尝试把紧随的字母数字续段拼回来
            if any(d in url for d in _SHORT_LINK_DOMAINS) and not url.endswith("/"):
                tail = text[m.end() :]
                cont = re.match(r"\s+([A-Za-z0-9_-]+/?)", tail)
                if cont:
                    url = url + cont.group(1)
                    logger.info(f"URL 换行修复: {url[-40:]!r}")
            return url
    return None


def wants_summary(text: str, at_me: bool, url: str = "") -> bool:
    """是否走 A+B 模式（外站链接场景：@bot 或含触发词）"""
    # Douyin links are the primary configured workflow and summarize automatically;
    # other supported sites retain the explicit @/keyword gate to control cost.
    if at_me or (url and _is_douyin(url)):
        return True
    return any(w in text for w in _TRIGGER_WORDS)


def wants_qq_video_summary(text: str) -> bool:
    """QQ 原生视频场景：仅在 @bot + 含显式触发词时才看（避免一切 @bot 都误触发）"""
    return any(w in text for w in _TRIGGER_WORDS)


_DOUYIN_HOSTS = ("douyin.com", "iesdouyin.com", "tiktok.com")
_DOUYIN_ID_RE = re.compile(r"/(?:video|note)/(\d{10,})")
_DOUYIN_MODAL_ID_RE = re.compile(r"[?&]modal_id=(\d{10,})")
_DOUYIN_SHARE_PAGE_MAX_BYTES = 2 * 1024 * 1024
_DOUYIN_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"
)
# Optional Evil0ctal-compatible sidecar; operator supplies its endpoint and cookie configuration.
# 通过 docker compose 服务名解析,无需暴露端口到宿主机
_DOUYIN_API = os.environ.get("DOUYIN_API", "").strip()

# B 站公共 web API（免 cookies，能拿元信息 + 封面；视频流要 WBI 签名暂不取）
_BILIBILI_HOSTS = ("bilibili.com", "b23.tv")
_BILIBILI_VIEW_API = "https://api.bilibili.com/x/web-interface/view"
_BVID_RE = re.compile(r"/video/(BV[0-9A-Za-z]+)")

# 单视频下载上限 30MB，超出说明视频太长，跳过
_MAX_VIDEO_BYTES = 30 * 1024 * 1024
_RELAY_SEMAPHORE = asyncio.Semaphore(2)
_FRAME_SEMAPHORE = asyncio.Semaphore(1)


def _is_douyin(url: str) -> bool:
    """是否抖音/TikTok 域名（短链 v.douyin.com 也算）"""
    u = url.lower()
    return any(h in u for h in _DOUYIN_HOSTS)


def _parse_douyin_router_data(page: str) -> Optional[dict]:
    """Parse public metadata embedded in Douyin's first-party mobile share page."""
    match = re.search(r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", page, re.DOTALL)
    if not match:
        return None
    try:
        payload = json.loads(match.group(1))
    except (TypeError, json.JSONDecodeError):
        return None

    loader_data = payload.get("loaderData") or {}
    item = None
    for candidate in loader_data.values():
        if not isinstance(candidate, dict):
            continue
        items = (candidate.get("videoInfoRes") or {}).get("item_list") or []
        if items and isinstance(items[0], dict):
            item = items[0]
            break
    if item is None:
        return None

    video = item.get("video") or {}
    author = item.get("author") or {}
    images = item.get("images") or []
    image_urls = []
    for image in images:
        urls = (image or {}).get("url_list") or []
        if urls:
            image_urls.append(str(urls[0]))
    play_urls = (video.get("play_addr") or {}).get("url_list") or []
    video_url = str(play_urls[0]) if play_urls else ""
    # The public share page commonly returns playwm; /play/ serves the same asset
    # without the overlay when the CDN permits it. Failure still falls back cleanly.
    video_url = video_url.replace("/aweme/v1/playwm/", "/aweme/v1/play/")
    cover_urls = (video.get("cover") or {}).get("url_list") or []
    cover_url = str(cover_urls[0]) if cover_urls else ""
    if not cover_url and images:
        cover_url = str(((images[0] or {}).get("url_list") or [""])[0])

    try:
        raw_duration = int(video.get("duration") or 0)
    except (TypeError, ValueError):
        raw_duration = 0
    duration = raw_duration // 1000 if raw_duration > 1000 else raw_duration
    if not video_url and not cover_url:
        return None
    return {
        "title": item.get("desc") or "(无标题)",
        "uploader": author.get("nickname") or "",
        "duration": duration,
        "video_url": video_url,
        "thumb_url": cover_url,
        "image_urls": image_urls,
        "platform": "抖音图文" if not video_url and images else "抖音",
        "needs_referer": "https://www.douyin.com/",
    }


async def _fetch_via_douyin_share_page(url: str) -> Optional[dict]:
    """Use Douyin's public mobile share page without user cookies or a public proxy."""
    resolved = await _resolve_short_url(url)
    match = _DOUYIN_ID_RE.search(resolved) or _DOUYIN_MODAL_ID_RE.search(resolved)
    if not match:
        logger.info(f"douyin share page 无法提取作品 ID: {resolved[:100]}")
        return None
    share_kind = "note" if "/note/" in resolved else "video"
    share_url = f"https://www.iesdouyin.com/share/{share_kind}/{match.group(1)}/"
    try:
        async with httpx.AsyncClient(
            timeout=20,
            follow_redirects=True,
            headers={"User-Agent": _DOUYIN_MOBILE_UA, "Referer": "https://www.douyin.com/"},
            **_proxy_kwargs(),
        ) as client:
            resp = await client.get(share_url)
            resp.raise_for_status()
        if len(resp.content) > _DOUYIN_SHARE_PAGE_MAX_BYTES:
            logger.warning(f"douyin share page 响应过大: {len(resp.content)} bytes")
            return None
        result = _parse_douyin_router_data(resp.text)
        if result:
            logger.info(
                f"douyin share page 解析成功 duration={result['duration']}s "
                f"has_video={bool(result['video_url'])}"
            )
        return result
    except Exception as exc:
        logger.warning(f"douyin share page 解析失败: {type(exc).__name__}: {exc}")
        return None


def _is_bilibili(url: str) -> bool:
    u = url.lower()
    return any(h in u for h in _BILIBILI_HOSTS)


async def _fetch_via_bilibili_api(url: str) -> Optional[dict]:
    """B 站公共 web API 拿元信息（免 cookies）。
    yt-dlp 在新版风控下常 412；走官方 view API 能稳定拿到 title/owner/duration/cover。
    注意：不返回 video_url（视频流要 WBI 签名，暂不实现），仅提供元信息卡片。"""
    # 短链先解析成 canonical bilibili.com/video/BVxxx
    resolved = await _resolve_short_url(url) if "b23.tv" in url else url
    m = _BVID_RE.search(resolved)
    if not m:
        logger.warning(f"B 站 URL 抽不出 BVID: {resolved[:80]}")
        return None
    bvid = m.group(1)
    try:
        async with httpx.AsyncClient(
            timeout=15, headers={"User-Agent": _BROWSER_UA}, **_proxy_kwargs()
        ) as client:
            resp = await client.get(_BILIBILI_VIEW_API, params={"bvid": bvid})
            if resp.status_code != 200:
                logger.warning(f"bilibili view API HTTP {resp.status_code}")
                return None
            payload = resp.json()
            if payload.get("code") != 0:
                logger.warning(f"bilibili view code={payload.get('code')} msg={payload.get('message')!r}")
                return None
            d = payload.get("data") or {}
            # hdslb.com 默认走 http，QQ/NapCat 抓 http 偶发会失败 —— 改成 https 更稳
            pic = d.get("pic") or ""
            if pic.startswith("http://"):
                pic = "https://" + pic[7:]
            return {
                "title": d.get("title") or "(无标题)",
                "uploader": (d.get("owner") or {}).get("name") or "",
                "duration": int(d.get("duration") or 0),
                "video_url": "",  # 视频流要 WBI 签名，暂不取；AI 总结路径会自动跳过
                "thumb_url": pic,
                "platform": "B站",
                "needs_referer": "",
            }
    except Exception as e:
        logger.warning(f"bilibili view API 异常 type={type(e).__name__} msg={e!r}")
        return None


async def prepare_relay_video(remote_url: str, referer: str = "") -> Optional[tuple[str, str]]:
    """下载视频到 /tmp/qqbot-relay-{token}.mp4，返回 (NapCat 可拉的 URL, 文件路径)。
    调用方应在 bot.send 之后 cleanup_relay(path)。失败返回 None。"""
    if _RELAY_SEMAPHORE.locked():
        logger.info("视频中转并发已满，跳过本次回传")
        return None
    async with _RELAY_SEMAPHORE:
        return await _prepare_relay_video_locked(remote_url, referer)


async def _prepare_relay_video_locked(remote_url: str, referer: str = "") -> Optional[tuple[str, str]]:
    token = uuid.uuid4().hex
    path = file_server.relay_path(token)
    # Range 头是必需的：抖音 CDN 对无 Range 的请求会回 200 然后挂住 body
    headers = {
        "User-Agent": _BROWSER_UA,
        "Range": "bytes=0-",
        "Accept": "video/mp4,video/*;q=0.9,*/*;q=0.5",
    }
    if referer:
        headers["Referer"] = referer
    logger.info(f"中转下载开始 url={remote_url[:100]}... referer={referer or '(none)'}")
    try:
        async with httpx.AsyncClient(
            timeout=30, headers=headers, follow_redirects=True, **_proxy_kwargs()
        ) as client:
            async with client.stream("GET", remote_url) as resp:
                # Range 请求成功返回 206 Partial Content；某些 CDN 也回 200
                if resp.status_code not in (200, 206):
                    logger.warning(f"中转下载 HTTP {resp.status_code} url={remote_url[:80]}")
                    return None
                total = 0
                with open(path, "wb") as f:
                    async for chunk in resp.aiter_bytes(chunk_size=64 * 1024):
                        total += len(chunk)
                        if total > _MAX_VIDEO_BYTES:
                            logger.warning(f"视频超过 {_MAX_VIDEO_BYTES // 1024 // 1024}MB，放弃中转")
                            cleanup_relay(path)
                            return None
                        f.write(chunk)
                if total == 0:
                    cleanup_relay(path)
                    return None
                logger.info(f"中转视频已下载: token={token[:8]}... size={total // 1024}KB")
                return f"{_RELAY_BASE_URL}{token}", path
    except Exception as e:
        logger.warning(f"中转下载异常 type={type(e).__name__} msg={e!r} url={remote_url[:100]}")
        cleanup_relay(path)
        return None


def cleanup_relay(path: str) -> None:
    """删 /tmp 中转文件。失败静默。"""
    try:
        if path and os.path.isfile(path):
            os.unlink(path)
    except OSError:
        pass


async def _download_to_tmp(url: str, referer: str = "") -> Optional[str]:
    """流式下载视频到 /tmp，返回本地 mp4 路径。失败 None。
    抖音 CDN 防盗链严，NapCat 和 ffmpeg 都拿不到直链；服务端下载后存本地，
    再把路径喂给两者就 OK。容器重启 /tmp 自动清，但运行期间也要清，否则
    长链接里超大文件或网络异常断流会在 /tmp 留下半文件。"""
    headers = {"User-Agent": _BROWSER_UA}
    if referer:
        headers["Referer"] = referer
    fd, path = tempfile.mkstemp(suffix=".mp4", dir=_TMP_DIR)
    os.close(fd)
    success = False
    try:
        async with httpx.AsyncClient(
            timeout=30, headers=headers, follow_redirects=True, **_proxy_kwargs()
        ) as client:
            async with client.stream("GET", url) as resp:
                if resp.status_code not in (200, 206):
                    logger.warning(f"下载视频 HTTP {resp.status_code} url={url[:80]}")
                    return None
                total = 0
                with open(path, "wb") as f:
                    async for chunk in resp.aiter_bytes(chunk_size=64 * 1024):
                        total += len(chunk)
                        if total > _MAX_VIDEO_BYTES:
                            logger.warning(f"视频超过 {_MAX_VIDEO_BYTES // 1024 // 1024}MB，放弃")
                            return None
                        f.write(chunk)
                if total == 0:
                    return None
                logger.info(f"视频已下载: {path} size={total // 1024}KB")
                success = True
                return path
    except Exception as e:
        logger.warning(f"下载视频异常 type={type(e).__name__} msg={e!r} url={url[:80]}")
        return None
    finally:
        # 任何非成功路径都要清掉残留：超大放弃、HTTP 错、断流异常都会留半文件
        if not success:
            try:
                os.unlink(path)
            except OSError:
                pass


async def _fetch_via_douyin_api(url: str) -> Optional[dict]:
    """调自建 Evil0ctal sidecar (/api/hybrid/video_data) 拿视频元信息。失败 None。
    兼容 sidecar 返回的抖音原生字段(data.video.play_addr...)；
    Evil0ctal 内置 a_bogus 签名 + 我们提供的 cookies,自带无水印 URL(play_addr.url_list 直接可用)。
    返回字段保持原函数 schema(title/uploader/duration/video_url/thumb_url/platform/needs_referer)
    不变,下游 fetch_info 等无需改动。"""
    if not _DOUYIN_API:
        return None
    payload = None
    last_err = ""
    for attempt in (1, 2):
        try:
            async with httpx.AsyncClient(
                timeout=20, headers={"User-Agent": _BROWSER_UA}, **_proxy_kwargs()
            ) as client:
                resp = await client.get(_DOUYIN_API, params={"url": url})
                if resp.status_code >= 500:
                    last_err = f"HTTP {resp.status_code}"
                    if attempt == 1:
                        await asyncio.sleep(1.0)
                        continue
                    logger.warning(f"douyin api {last_err}（重试也失败）: {resp.text[:160]!r}")
                    return None
                if resp.status_code != 200:
                    logger.warning(f"douyin api HTTP {resp.status_code}: {resp.text[:160]!r}")
                    return None
                payload = resp.json()
                break
        except (httpx.TimeoutException, httpx.NetworkError) as e:
            last_err = f"{type(e).__name__}"
            if attempt == 1:
                await asyncio.sleep(1.0)
                continue
            logger.warning(f"douyin api 网络异常（重试也失败）: {last_err}")
            return None
    if payload is None:
        return None
    try:
        if payload.get("code") != 200:
            logger.warning(f"douyin api code={payload.get('code')} msg={payload.get('message')!r}")
            return None
        d = payload.get("data") or {}
        # Evil0ctal 原生字段:
        #   data.video.play_addr.url_list   → 无水印视频 URL (playback CDN, v11-weba.douyinvod.com)
        #   data.video.download_addr.url_list → 下载 CDN 兜底
        #   data.video.cover.url_list       → 封面
        #   data.video.duration             → 毫秒
        #   data.images                     → 图文帖,每项有 url_list
        #   data.music.duration             → BGM 时长(秒),video.duration 缺失时兜底
        video = d.get("video") or {}
        images = d.get("images") or []
        music = d.get("music") or {}
        author = d.get("author") or {}

        play_urls = (video.get("play_addr") or {}).get("url_list") or []
        download_urls = (video.get("download_addr") or {}).get("url_list") or []
        remote_url = (play_urls[0] if play_urls else "") or (download_urls[0] if download_urls else "")

        # 图文帖:images 是 [{url_list:[...]}, ...],取每张图的第一个 url
        image_list = []
        for img in images:
            urls = (img or {}).get("url_list") or []
            if urls:
                image_list.append(urls[0])
        is_image_post = (not remote_url) and bool(image_list)

        if not remote_url and not is_image_post:
            logger.warning("douyin api 既无视频 URL 也无图片列表")
            return None

        if is_image_post:
            thumb_url = image_list[0]
        else:
            cover_list = (video.get("cover") or {}).get("url_list") or []
            thumb_url = cover_list[0] if cover_list else ""

        # 图文帖时长一律给 0,避开下游用 BGM 长度判定短视频中转的误判
        if is_image_post:
            duration_sec = 0
        else:
            dur_video_ms = video.get("duration") or 0
            if dur_video_ms:
                duration_sec = int(dur_video_ms / 1000) if dur_video_ms > 1000 else int(dur_video_ms)
            else:
                duration_sec = int(music.get("duration") or 0)
        platform_label = "抖音图文" if is_image_post else "抖音"
        logger.info(
            f"douyin api 解析成功 type={platform_label} duration={duration_sec}s "
            f"video_url_len={len(remote_url)} image_count={len(image_list)}"
        )
        return {
            "title": d.get("desc") or "(无标题)",
            "uploader": author.get("nickname") or "",
            "duration": duration_sec,
            "video_url": remote_url,  # 图文帖时为空 → 后续跳过中转/AI 总结
            "thumb_url": thumb_url,
            "image_urls": image_list,
            "platform": platform_label,
            "needs_referer": "https://www.douyin.com/",
        }
    except Exception as e:
        logger.warning(f"douyin api 解析异常 type={type(e).__name__} msg={e!r}")
        return None


async def _resolve_short_url(url: str) -> str:
    """对 b23.tv / v.douyin / xhslink 等短链 follow 301/302，拿到 canonical 长链。
    失败原样返回。"""
    if not any(d in url for d in _SHORT_LINK_DOMAINS):
        return url
    headers = {"User-Agent": _BROWSER_UA}
    try:
        async with httpx.AsyncClient(
            follow_redirects=True, timeout=10, headers=headers, **_proxy_kwargs()
        ) as client:
            # 用 GET 而不是 HEAD：部分站点 HEAD 直接 412（如 bilibili）
            resp = await client.get(url)
            final = str(resp.url)
            if final != url:
                logger.info(f"短链解析: {url[:50]} → {final[:80]}")
            return final
    except Exception as e:
        logger.warning(f"短链解析失败 url={url[:60]}: {e}")
        return url


# yt-dlp extractor_key → 中文站点名（用于"识别：xxx"那一行）
_EXTRACTOR_LABELS = {
    "BiliBili": "B站",
    "Bilibili": "B站",
    "BilibiliBangumi": "B站",
    "Kuaishou": "快手",
    "KuaiShou": "快手",
    "Xiaohongshu": "小红书",
    "TikTok": "TikTok",
    "Douyin": "抖音",
    "Youtube": "YouTube",
    "YouTube": "YouTube",
    "Pipix": "皮皮虾",
}


def _label_from_extractor(extractor: str) -> str:
    if not extractor:
        return "视频"
    return _EXTRACTOR_LABELS.get(extractor, extractor)


async def fetch_info(url: str, share_text: str = "") -> Optional[dict]:
    """视频元信息解析，返回 {title, uploader, duration, video_url, thumb_url, platform}；失败 None。
    抖音优先读取官方移动分享页，失败后再走可选 sidecar 和 yt-dlp；
    其他站点直接走 yt-dlp。
    share_text: 原始分享文本（含 URL 的完整消息），所有解析方式失败时从中提取标题。"""
    # 抖音短链 + 长链都走 API（API 自己会 follow 短链）
    if _is_douyin(url):
        share_result = await _fetch_via_douyin_share_page(url)
        if share_result:
            return share_result
        api_result = await _fetch_via_douyin_api(url)
        if api_result:
            return api_result
        logger.info("Douyin sidecar 未配置或失败，尝试回退 yt-dlp")

    # B 站走官方 view API（yt-dlp 在新版风控下 412）
    if _is_bilibili(url):
        api_result = await _fetch_via_bilibili_api(url)
        if api_result:
            return api_result
        logger.info("bilibili view API 失败，尝试回退 yt-dlp")

    resolved = await _resolve_short_url(url)
    # B 站短链跳转后带 redirect 的 buvid，yt-dlp 拿这个 buvid 请求会被反爬 412，去掉 query 让它重起 session
    if "bilibili.com/video/" in resolved and "?" in resolved:
        resolved = resolved.split("?")[0]
        logger.info(f"B 站 URL 去 query: {resolved}")

    def _run() -> Optional[dict]:
        try:
            import yt_dlp  # type: ignore
        except ImportError:
            logger.warning("yt-dlp 未安装，跳过视频解析")
            return None
        opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "socket_timeout": 15,
            "http_headers": {"User-Agent": _BROWSER_UA},
            # 部分国内站点要 referer/UA，yt-dlp 自带 extractor 默认带
        }
        if os.path.isfile(_COOKIES_FILE):
            opts["cookiefile"] = _COOKIES_FILE
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(resolved, download=False)
                if not info:
                    return None
                # 兼容 playlist（取第一条）
                if "entries" in info and info["entries"]:
                    info = info["entries"][0]
                return {
                    "title": info.get("title") or "(无标题)",
                    "uploader": info.get("uploader") or info.get("uploader_id") or "",
                    "duration": int(info.get("duration") or 0),
                    "video_url": info.get("url") or "",
                    "thumb_url": info.get("thumbnail") or "",
                    "platform": _label_from_extractor(
                        info.get("extractor_key") or info.get("extractor") or ""
                    ),
                    # Douyin CDN URLs can crash ffmpeg when opened remotely
                    # under the bot's tight memory limit. A referer makes the
                    # existing grid path download once, then decode locally.
                    "needs_referer": "https://www.douyin.com/" if _is_douyin(url) else "",
                }
        except Exception as e:
            msg = str(e)
            # cookies 类错误单独标记，方便上层给友好提示
            if "cookies" in msg.lower() or "fresh cookies" in msg.lower():
                logger.warning(f"yt-dlp 需要 cookies url={resolved[:80]}: {msg[:120]}")
            else:
                logger.warning(f"yt-dlp 解析失败 url={resolved[:80]}: {msg[:200]}")
            return None

    yt_result = await asyncio.to_thread(_run)
    if yt_result:
        return yt_result

    # 全部解析方式失败时，从分享文本中提取基本信息
    if share_text:
        fallback = _extract_share_text_fallback(share_text, url)
        if fallback:
            logger.info(f"分享文本兜底解析成功 url={url[:60]} title={fallback['title'][:30]!r}")
            return fallback

    logger.warning(f"视频解析全部失败 url={url[:80]}")
    return None


def _extract_share_text_fallback(share_text: str, url: str) -> Optional[dict]:
    """从抖音/快手等分享文本中提取标题和作者。
    典型格式: "X.XX 复制打开抖音，看看【作者】描述 https://v.douyin.com/XXX/"
    """
    text = share_text.strip()
    if not text:
        return None

    # 提取【】中的作者名
    uploader = ""
    bracket_match = re.search(r"【(.+?)】", text)
    if bracket_match:
        uploader = bracket_match.group(1).strip()

    # Only retain the human-readable text before the URL. Content after a
    # Douyin short link is an app-generated copy code, not part of the title.
    text_without_url = re.split(r"https?://", text, maxsplit=1)[0].strip()
    # 去掉前导的 "X.XX 复制打开抖音，看看" 之类的模板文字
    text_without_url = re.sub(
        r"^[\d.]+\s*复制打开[^\s，,]*[，,]?\s*看看[：:]?\s*",
        "",
        text_without_url,
    )
    text_without_url = re.sub(r"^[\d.]+\s*复制打开[^\s，,]*[，,]?\s*", "", text_without_url)
    # 去掉【作者】
    if uploader:
        text_without_url = text_without_url.replace(f"【{uploader}】", "").strip()
    # 去掉尾部的 "关注xxx" 之类
    text_without_url = re.sub(r"\s*关注.*$", "", text_without_url).strip()

    title = text_without_url if text_without_url else "(分享视频)"

    platform = "视频"
    if _is_douyin(url):
        platform = "抖音"
    elif _is_bilibili(url):
        platform = "B站"
    elif "kuaishou" in url.lower():
        platform = "快手"
    elif "xiaohongshu" in url.lower() or "xhslink" in url.lower():
        platform = "小红书"

    return {
        "title": title[:100],
        "uploader": uploader,
        "duration": 0,
        "video_url": "",
        "thumb_url": "",
        "platform": platform,
        "needs_referer": "",
    }


async def grab_grid(video_url: str, duration: int, referer: str = "") -> Optional[bytes]:
    """
    从视频抽 4 帧合 2×2 缩略图，返回 JPEG bytes。失败 None。
    采样间隔自适应：duration/5（让 4 帧均匀散在视频里），最低 1 秒一帧。
    传 referer 时（抖音 CDN 防盗链）先服务端下载到 /tmp，再喂 ffmpeg；否则 ffmpeg 直接拉。
    """
    if _FRAME_SEMAPHORE.locked():
        logger.info("视频抽帧任务已有一条在运行，跳过并发任务")
        return None
    async with _FRAME_SEMAPHORE:
        return await _grab_grid_locked(video_url, duration, referer)


async def _grab_grid_locked(video_url: str, duration: int, referer: str = "") -> Optional[bytes]:
    # 抖音 CDN 必须带 Referer 才能下载，ffmpeg 不方便设 header，干脆先下到本地
    local_path: Optional[str] = None
    cleanup_local = False
    if referer:
        local_path = await _download_to_tmp(video_url, referer=referer)
        if not local_path:
            return None
        cleanup_local = True
        ffmpeg_input = local_path
    else:
        ffmpeg_input = video_url

    fps = max(1.0, duration / 5) if duration > 0 else 1.0
    fps_expr = f"1/{fps:.2f}"  # ffmpeg fps 滤镜支持分数

    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f:
        out_path = f.name
    try:
        cmd = [
            _ffmpeg_bin(),
            "-y",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            "-i",
            ffmpeg_input,
            "-vf",
            f"fps={fps_expr},scale=320:180:force_original_aspect_ratio=decrease,"
            "pad=320:180:-1:-1:color=black,tile=2x2",
            "-frames:v",
            "1",
            "-q:v",
            "5",
            "-loglevel",
            "error",
            out_path,
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=45)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            logger.warning(f"ffmpeg 抽帧超时 url={ffmpeg_input[:60]}")
            return None
        if proc.returncode != 0:
            logger.warning(f"ffmpeg 抽帧失败 rc={proc.returncode} stderr={stderr.decode()[:200]!r}")
            return None
        size = os.path.getsize(out_path)
        if size == 0:
            return None
        with open(out_path, "rb") as fr:
            return fr.read()
    finally:
        try:
            os.unlink(out_path)
        except OSError:
            pass
        if cleanup_local and local_path:
            try:
                os.unlink(local_path)
            except OSError:
                pass


async def describe_grid(
    grid_bytes: bytes,
    title: str,
    uploader: str,
    personality: str,
    group_id: int = 0,
) -> Optional[str]:
    """Summarize sampled video frames through the configured provider chain."""
    b64 = base64.b64encode(grid_bytes).decode()
    data_uri = f"data:image/jpeg;base64,{b64}"
    hint = (
        f"这是一段视频的 4 帧缩略图（2×2 按时间顺序）。"
        f"标题：{title}。作者：{uploader}。"
        f"用一句话（80 字内）总结视频在讲什么，别复读标题、别罗列画面。"
    )
    return await multimodal.respond(
        kind="image",
        url=data_uri,
        prompt=hint,
        personality=personality,
        group_id=group_id,
    )


async def describe_video(
    video_url: str,
    title: str,
    uploader: str,
    personality: str,
    *,
    group_id: int = 0,
    duration: int = 0,
    referer: str = "",
    fallback_grid: bytes | None = None,
) -> Optional[str]:
    """Prefer Dots native video understanding, then preserve the four-frame fallback."""
    hint = (
        f"直接观看并理解这段视频。标题：{title or '未知'}。作者：{uploader or '未知'}。"
        "结合画面、声音和字幕，自然总结内容；如果用户没有额外要求，就给出重点和结论。"
    )
    native = await multimodal.respond(
        kind="video",
        url=video_url,
        prompt=hint,
        personality=personality,
        group_id=group_id,
    )
    if native:
        return native
    logger.info("Dots 原生视频理解无返回，降级到四帧抽取")
    grid = fallback_grid or await grab_grid(video_url, duration, referer=referer)
    if not grid:
        return None
    return await describe_grid(grid, title, uploader, personality, group_id=group_id)
