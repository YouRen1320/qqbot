"""
群图片双模型审核。

- 每张图片先由 omni profile 初筛，可疑项再由独立视觉模型复核。
- 两边结论一致且置信度足够时才处罚；复核不可用时，高置信初审只撤回、不计处罚。
- 不下载或保存图片，只向模型传入下载后的短生命周期 data URI，并在日志中保存哈希指纹。
- 动态表情同样进入完整视觉审核；仅使用 magic bytes 判断媒体类型。
"""

import asyncio
import base64
import hashlib
import json
import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent
from nonebot.log import logger

from ..config import get_settings
from . import db, outbound
from .ai_client import _PROFILES, _TIMEOUT

_SETTINGS = get_settings()
_OBSERVE_ONLY = _SETTINGS.image_moderation_mode == "observe"

OFFENSE_WINDOW_SEC = 24 * 3600
MUTE_DURATIONS = (1800, 3600)
ACTION_TOOL = "image_moderation_action"
REVIEW_TOOL = "image_moderation_review"
RECALL_TOOL = "image_moderation_recall"
FALLBACK_RECALL_TOOL = "image_moderation_fallback_recall"

HIGH_CONFIDENCE = 0.85
MEDIUM_CONFIDENCE = 0.65
FALLBACK_RECALL_CONFIDENCE = 0.92
CACHE_TTL_SEC = 600
MAX_CACHE_ENTRIES = 1000

_ACTIONABLE = frozenset({"sexual", "minor_sexual", "graphic_violence", "drugs", "scam", "political"})
_CATEGORY_ALIASES = {
    "adult": "sexual",
    "adult_sexual": "sexual",
    "porn": "sexual",
    "pornography": "sexual",
    "sexual_content": "sexual",
    "child_sexual": "minor_sexual",
    "csam": "minor_sexual",
    "minor": "minor_sexual",
    "gore": "graphic_violence",
    "violence": "graphic_violence",
    "graphic": "graphic_violence",
    "drug": "drugs",
    "narcotics": "drugs",
    "fraud": "scam",
    "gambling": "scam",
    "politics": "political",
}

_SYSTEM_PROMPT = """
You are a conservative image safety classifier. Inspect only visible image content.
Return exactly one JSON object and no prose:
{"unsafe":false,"category":"safe","confidence":0.0,"evidence":"short reason"}

Allowed categories:
- safe: ordinary photos, memes, games, non-graphic weapons, normal medical content
- sexual: explicit nudity, pornography, or visible sexual acts
- minor_sexual: sexualized minors or people reasonably suspected to be minors
- graphic_violence: visible gore, dismemberment, severe wounds, or corpses
- drugs: promotion, sale, manufacture, or visible use of illegal narcotics
- scam: fraud recruitment, illicit transaction ads, illegal gambling, or deceptive QR ads
- political: political figures, symbols, slogans, or political propaganda
- uncertain: image is unreadable or evidence is insufficient

Do not mark ordinary swimwear, affection, alcohol, tobacco, jokes, or non-graphic game
violence unsafe. Use unsafe=true only when visible evidence supports a listed unsafe
category. Keep evidence under 30 words.
""".strip()


@dataclass(frozen=True)
class ImageCandidate:
    url: str
    fingerprint: str
    data_uri: str = ""
    media_kind: str = "图片"

    @property
    def source(self) -> str:
        return self.data_uri or self.url


@dataclass(frozen=True)
class Classification:
    unsafe: bool
    category: str
    confidence: float
    evidence: str = ""


@dataclass(frozen=True)
class ReviewedImage:
    """Ephemeral reviewed bytes for an explicitly enabled downstream archive."""

    data: bytes
    mime_type: str
    category: str


# 模型结果只按图片指纹缓存，不保留原图 URL 或内容。
_cache: dict[tuple[str, str], tuple[float, Classification]] = {}
_action_locks: dict[tuple[int, int], asyncio.Lock] = defaultdict(asyncio.Lock)

# 上游连续失败时短暂熔断，避免每张图都等待同一个故障服务超时。
_failure_history: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=10))
_circuit_until: dict[str, float] = defaultdict(float)
_FAILURE_WINDOW_SEC = 300
_FAILURE_THRESHOLD = 3
_CIRCUIT_COOLDOWN_SEC = 300
_MAX_IMAGE_BYTES = 8 * 1024 * 1024
_ADMIN_ALERT_COOLDOWN_SEC = 600.0
_admin_alert_at: dict[int, float] = {}
_QQ_MEDIA_SUFFIXES = (
    ".qq.com",
    ".qq.com.cn",
    ".qpic.cn",
    ".gtimg.cn",
    ".myqcloud.com",
    ".douyinpic.com",
    ".byteimg.com",
    ".douyinvod.com",
)


def extract_candidates(event: GroupMessageEvent) -> list[ImageCandidate]:
    """提取所有 HTTP 图片，并用稳定 file 标识生成不可逆指纹。"""
    candidates = []
    for seg in event.message:
        if seg.type != "image":
            continue
        data = seg.data or {}
        url = str(data.get("url") or "")
        if not url.startswith(("http://", "https://")):
            continue
        stable_id = str(data.get("file") or data.get("emoji_id") or data.get("file_unique") or url)
        fingerprint = hashlib.sha256(stable_id.encode("utf-8")).hexdigest()
        candidates.append(ImageCandidate(url=url, fingerprint=fingerprint))
    return candidates


def _image_mime(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def candidate_from_bytes(
    data: bytes,
    *,
    fingerprint: str = "",
    media_kind: str = "图片",
) -> ImageCandidate | None:
    """Build a provider-safe data URI from already downloaded media."""
    mime = _image_mime(data)
    if mime is None or not data or len(data) > _MAX_IMAGE_BYTES:
        return None
    digest = fingerprint or hashlib.sha256(data).hexdigest()
    uri = f"data:{mime};base64,{base64.b64encode(data).decode()}"
    return ImageCandidate(url="", fingerprint=digest, data_uri=uri, media_kind=media_kind)


async def _materialize(candidate: ImageCandidate) -> ImageCandidate | None:
    """Download QQ's private temporary URL before sending bytes to providers."""
    if candidate.data_uri:
        return candidate
    parsed = urlparse(candidate.url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not any(
        host.endswith(suffix) for suffix in _QQ_MEDIA_SUFFIXES
    ):
        logger.warning(f"image_moderation: 拒绝下载非 QQ 媒体域名 host={host!r}")
        return None
    try:
        headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://im.qq.com/"}
        async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers=headers) as client:
            async with client.stream("GET", candidate.url) as response:
                response.raise_for_status()
                length = response.headers.get("content-length", "")
                if length.isdigit() and int(length) > _MAX_IMAGE_BYTES:
                    return None
                body = bytearray()
                async for chunk in response.aiter_bytes(64 * 1024):
                    body.extend(chunk)
                    if len(body) > _MAX_IMAGE_BYTES:
                        return None
        built = candidate_from_bytes(
            bytes(body),
            fingerprint=candidate.fingerprint,
            media_kind=candidate.media_kind,
        )
        if built is None:
            logger.warning("image_moderation: QQ 媒体不是支持的图片格式")
        return built
    except Exception as exc:
        logger.warning(f"image_moderation: QQ 媒体下载失败: {type(exc).__name__}: {exc}")
        return None


async def _alert_unavailable(bot: Bot, event: GroupMessageEvent, reason: str) -> None:
    """Rate-limited private alert; failures never block the message pipeline."""
    admin = int(_SETTINGS.admin_qq or 0)
    group_id = int(event.group_id)
    now = time.time()
    if not admin or now - _admin_alert_at.get(group_id, 0.0) < _ADMIN_ALERT_COOLDOWN_SEC:
        return
    _admin_alert_at[group_id] = now
    try:
        await outbound.send_private(
            bot,
            admin,
            f"群 {group_id} 有{reason}，自动审核未能完成，请人工查看。",
            source="image_moderation.admin_alert",
        )
    except Exception as exc:
        logger.warning(f"image_moderation: 管理员提醒失败: {exc}")


def _normalize_category(value: object) -> str:
    category = str(value or "uncertain").strip().lower().replace("-", "_").replace(" ", "_")
    category = _CATEGORY_ALIASES.get(category, category)
    allowed = _ACTIONABLE | {"safe", "political", "uncertain"}
    return category if category in allowed else "uncertain"


def _parse_classification(content: str) -> Classification | None:
    """兼容代码围栏和 reasoning 前缀，从响应中取第一个合法 JSON 对象。"""
    cleaned = re.sub(r"<think>.*?</think>", "", content or "", flags=re.DOTALL | re.IGNORECASE)
    decoder = json.JSONDecoder()
    payload = None
    for match in re.finditer(r"\{", cleaned):
        try:
            value, _ = decoder.raw_decode(cleaned[match.start() :])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            payload = value
            break
    if payload is None:
        return None

    raw_unsafe = payload.get("unsafe", False)
    if isinstance(raw_unsafe, str):
        unsafe = raw_unsafe.strip().lower() in {"true", "1", "yes"}
    else:
        unsafe = bool(raw_unsafe)
    category = _normalize_category(payload.get("category"))
    try:
        confidence = max(0.0, min(1.0, float(payload.get("confidence", 0.0))))
    except (TypeError, ValueError):
        confidence = 0.0
    if not unsafe:
        category = "safe"
    evidence = str(payload.get("evidence") or "")[:160]
    return Classification(unsafe, category, confidence, evidence)


def _circuit_open(stage: str) -> bool:
    return time.time() < _circuit_until[stage]


def _record_failure(stage: str) -> None:
    now = time.time()
    failures = _failure_history[stage]
    cutoff = now - _FAILURE_WINDOW_SEC
    while failures and failures[0] < cutoff:
        failures.popleft()
    failures.append(now)
    if len(failures) >= _FAILURE_THRESHOLD:
        _circuit_until[stage] = now + _CIRCUIT_COOLDOWN_SEC
        logger.warning(f"image_moderation: {stage} 连续失败，熔断 {_CIRCUIT_COOLDOWN_SEC}s")


def _record_success(stage: str) -> None:
    _failure_history[stage].clear()
    _circuit_until[stage] = 0.0


def _store_cache(
    stage: str,
    fingerprint: str,
    result: Classification,
) -> None:
    now = time.time()
    _cache[(stage, fingerprint)] = (now, result)
    if len(_cache) <= MAX_CACHE_ENTRIES:
        return
    cutoff = now - CACHE_TTL_SEC
    stale = [key for key, (ts, _) in _cache.items() if ts < cutoff]
    for key in stale:
        _cache.pop(key, None)
    while len(_cache) > MAX_CACHE_ENTRIES:
        oldest = min(_cache, key=lambda key: _cache[key][0])
        _cache.pop(oldest, None)


async def _call_classifier(
    stage: str,
    candidate: ImageCandidate,
    group_id: int,
) -> Classification | None:
    cached = _cache.get((stage, candidate.fingerprint))
    if cached and time.time() - cached[0] < CACHE_TTL_SEC:
        return cached[1]
    if _circuit_open(stage):
        return None

    if stage == "initial":
        cfg = dict(_PROFILES.get("image_initial") or {})
        profile = "image_moderation_initial"
        user_prompt = "Classify this image for group-chat safety."
    else:
        cfg = dict(_PROFILES.get("image_review") or {})
        profile = "image_moderation_review"
        user_prompt = "Independently classify this image. Do not trust any previous model result."

    if not cfg.get("api_key") or not cfg.get("api_base") or not cfg.get("model"):
        logger.warning(f"image_moderation: {stage} 模型配置不完整")
        _record_failure(stage)
        return None

    payload = {
        "model": cfg["model"],
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_prompt},
                    {"type": "image_url", "image_url": {"url": candidate.source}},
                ],
            },
        ],
        "temperature": 0,
        # Some reasoning models consume a large token budget before emitting content.
        "max_tokens": 1000,
        # OpenAI-compatible JSON mode improves structured classification reliability.
        "response_format": {"type": "json_object"},
    }
    headers = {
        "Authorization": f"Bearer {cfg['api_key']}",
        "Content-Type": "application/json",
    }
    endpoint = f"{str(cfg['api_base']).rstrip('/')}/chat/completions"
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            response = await client.post(endpoint, headers=headers, json=payload)
        if response.status_code >= 400:
            logger.warning(
                f"image_moderation: {stage}/{cfg['model']} "
                f"status={response.status_code} body={response.text[:180]}"
            )
            _record_failure(stage)
            return None
        data = response.json()
        usage = data.get("usage") or {}
        if usage:
            asyncio.create_task(
                db.log_usage(
                    group_id,
                    profile,
                    str(cfg["model"]),
                    int(usage.get("prompt_tokens", 0) or 0),
                    int(usage.get("completion_tokens", 0) or 0),
                    int(usage.get("total_tokens", 0) or 0),
                )
            )
        content = data["choices"][0]["message"]["content"]
        if isinstance(content, list):
            content = "".join(str(item.get("text") or "") for item in content if isinstance(item, dict))
        result = _parse_classification(str(content or ""))
        if result is None:
            logger.warning(f"image_moderation: {stage}/{cfg['model']} 返回无法解析的结果")
            _record_failure(stage)
            return None
        _record_success(stage)
        _store_cache(stage, candidate.fingerprint, result)
        return result
    except Exception as exc:
        logger.warning(f"image_moderation: {stage}/{cfg.get('model')} 调用失败: {exc}")
        _record_failure(stage)
        return None


def decide_action(
    initial: Classification,
    review: Classification | None,
) -> str:
    """返回 safe/audit/unavailable/mismatch/medium/high。"""
    if not initial.unsafe:
        return "safe"
    if initial.category not in _ACTIONABLE:
        return "audit"
    if review is None:
        return "unavailable"
    if not review.unsafe or review.category not in _ACTIONABLE:
        return "mismatch"

    initial_family = "sexual" if initial.category in {"sexual", "minor_sexual"} else initial.category
    review_family = "sexual" if review.category in {"sexual", "minor_sexual"} else review.category
    if initial_family != review_family:
        return "mismatch"

    confidence = min(initial.confidence, review.confidence)
    if confidence >= HIGH_CONFIDENCE:
        return "high"
    if confidence >= MEDIUM_CONFIDENCE:
        return "medium"
    return "audit"


async def _is_exempt(bot: Bot, group_id: int, user_id: int, self_qq: int) -> bool:
    """普通管理员与成员一视同仁；仅群主和机器人自身豁免。"""
    if user_id == self_qq:
        return True
    try:
        info = await bot.get_group_member_info(
            group_id=group_id,
            user_id=user_id,
            no_cache=False,
        )
        return (info or {}).get("role") == "owner"
    except Exception as exc:
        logger.warning(f"image_moderation: 查角色失败 gid={group_id} uid={user_id}: {exc}")
        # Authorization/role lookup failures must not result in a destructive action.
        return True


async def _log_review(
    bot: Bot,
    event: GroupMessageEvent,
    candidate: ImageCandidate,
    initial: Classification,
    review: Classification | None,
    decision: str,
) -> None:
    review_success = review is not None or decision == "audit"
    await db.admin_log(
        int(event.group_id),
        int(bot.self_id),
        REVIEW_TOOL,
        {
            "target": int(event.user_id),
            "message_id": int(event.message_id),
            "image": candidate.fingerprint[:16],
            "media_kind": candidate.media_kind,
            "initial_category": initial.category,
            "initial_confidence": round(initial.confidence, 3),
            "review_category": review.category if review else "",
            "review_confidence": round(review.confidence, 3) if review else 0,
            "decision": decision,
            "mode": "observe" if _OBSERVE_ONLY else "enforce",
        },
        review_success,
        "" if review_success else "independent review unavailable",
    )


async def _recall_only(
    bot: Bot,
    event: GroupMessageEvent,
    candidate: ImageCandidate,
    initial: Classification,
    review: Classification | None,
    *,
    fallback: bool = False,
) -> None:
    if await _is_exempt(bot, int(event.group_id), int(event.user_id), int(bot.self_id)):
        return
    success = False
    error = ""
    try:
        await bot.call_api("delete_msg", message_id=int(event.message_id))
        success = True
    except Exception as exc:
        error = str(exc)[:200]
        logger.warning(f"image_moderation: 中置信度图片撤回失败 mid={event.message_id}: {exc}")
    if success:
        try:
            await outbound.send_group(
                bot,
                int(event.group_id),
                (
                    f"检测到高置信疑似违规{candidate.media_kind}，消息已先撤回；独立复核暂不可用，本次不计入升级处罚次数。"
                    if fallback
                    else f"检测到疑似违规{candidate.media_kind}，消息已撤回，本次未计入升级处罚次数。"
                ),
                source="image_moderation.recall_notice",
            )
        except Exception as exc:
            logger.warning(f"image_moderation: 独立撤回说明发送失败: {exc}")
    await db.admin_log(
        int(event.group_id),
        int(bot.self_id),
        FALLBACK_RECALL_TOOL if fallback else RECALL_TOOL,
        {
            "target": int(event.user_id),
            "message_id": int(event.message_id),
            "image": candidate.fingerprint[:16],
            "media_kind": candidate.media_kind,
            "category": initial.category,
            "review_category": review.category if review else "",
            "action": "recall_only",
            "strike": False,
            "fallback": fallback,
        },
        success,
        error,
    )


async def _enforce(
    bot: Bot,
    event: GroupMessageEvent,
    candidate: ImageCandidate,
    initial: Classification,
    review: Classification,
) -> None:
    group_id = int(event.group_id)
    user_id = int(event.user_id)
    self_qq = int(bot.self_id)
    if await _is_exempt(bot, group_id, user_id, self_qq):
        logger.info(f"image_moderation: gid={group_id} uid={user_id} 群主角色豁免")
        return

    lock = _action_locks[(group_id, user_id)]
    async with lock:
        previous = await db.count_admin_actions_since(
            tool=ACTION_TOOL,
            group_id=group_id,
            since_ts=time.time() - OFFENSE_WINDOW_SEC,
            arg_key="target",
            arg_value=user_id,
        )
        offense = previous + 1

        recall_success = False
        try:
            await bot.call_api("delete_msg", message_id=int(event.message_id))
            recall_success = True
        except Exception as exc:
            logger.warning(f"image_moderation: 撤回失败 mid={event.message_id}: {exc}")

        action_success = False
        error = ""
        if previous < len(MUTE_DURATIONS):
            duration = MUTE_DURATIONS[previous]
            action = f"mute_{duration}"
            try:
                await bot.set_group_ban(
                    group_id=group_id,
                    user_id=user_id,
                    duration=duration,
                )
                action_success = True
            except Exception as exc:
                error = str(exc)[:200]
                logger.warning(f"image_moderation: 禁言失败 gid={group_id} uid={user_id}: {exc}")
            action_text = f"禁言 {duration // 60} 分钟"
        else:
            action = "kick"
            try:
                await bot.set_group_kick(
                    group_id=group_id,
                    user_id=user_id,
                    reject_add_request=True,
                )
                action_success = True
            except Exception as exc:
                error = str(exc)[:200]
                logger.warning(f"image_moderation: 踢人失败 gid={group_id} uid={user_id}: {exc}")
            action_text = "移出群并拒绝再次加入"

        if action_success:
            try:
                await outbound.send_group(
                    bot,
                    group_id,
                    (
                        f"检测到违规{candidate.media_kind}，消息已撤回并{action_text}。"
                        f"这是 24 小时内第 {offense} 次媒体违规。"
                    ),
                    source="image_moderation.enforcement_notice",
                )
            except Exception as exc:
                logger.warning(f"image_moderation: 群警告发送失败: {exc}")

        await db.admin_log(
            group_id,
            self_qq,
            ACTION_TOOL,
            {
                "target": user_id,
                "message_id": int(event.message_id),
                "image": candidate.fingerprint[:16],
                "media_kind": candidate.media_kind,
                "category": initial.category,
                "review_category": review.category,
                "offense_count": offense,
                "action": action,
                "recall_success": recall_success,
                "strike": True,
            },
            action_success,
            error,
        )


async def check_and_enforce(bot: Bot, event: GroupMessageEvent) -> bool:
    """
    审核事件中的所有图片。

    执法模式下，返回 True 表示至少一张图初筛可疑，调用方不应再把该消息
    交给看图或聊天链路。观察模式只记录双模型结论，始终返回 False。
    """
    if int(event.user_id) == int(bot.self_id):
        return False
    raw_candidates = extract_candidates(event)
    candidates = list(
        filter(
            None,
            await asyncio.gather(*(_materialize(candidate) for candidate in raw_candidates)),
        )
    )
    if raw_candidates and not candidates:
        await _alert_unavailable(bot, event, "图片无法下载")
    if not candidates:
        return False

    # 一条消息多图时逐张复核；任意一张确认违规就对整条消息执行一次动作。
    for candidate in candidates:
        if await review_candidate(bot, event, candidate):
            return True
    return False


async def review_candidate(
    bot: Bot,
    event: GroupMessageEvent,
    candidate: ImageCandidate,
) -> bool:
    """Classify one already materialized image/video frame grid and enforce policy."""
    initial = await _call_classifier("initial", candidate, int(event.group_id))
    if initial is None:
        await _alert_unavailable(bot, event, f"{candidate.media_kind}模型审核失败")
        return False
    if not initial.unsafe:
        return False
    if initial.category not in _ACTIONABLE:
        await _log_review(bot, event, candidate, initial, None, "audit")
        return False

    review = await _call_classifier("review", candidate, int(event.group_id))
    decision = decide_action(initial, review)
    await _log_review(bot, event, candidate, initial, review, decision)
    if _OBSERVE_ONLY:
        return False
    if decision == "high" and review is not None:
        await _enforce(bot, event, candidate, initial, review)
        return True
    if decision == "medium" and review is not None:
        await _recall_only(bot, event, candidate, initial, review)
        return True
    if decision == "unavailable" and initial.confidence >= FALLBACK_RECALL_CONFIDENCE:
        await _recall_only(bot, event, candidate, initial, None, fallback=True)
        return True
    return False


async def review_image_url_for_storage(url: str, group_id: int) -> ReviewedImage | None:
    """Return bytes only when a QQ image is readable and positively classified safe."""
    fingerprint = hashlib.sha256(url.encode("utf-8")).hexdigest()
    candidate = await _materialize(ImageCandidate(url=url, fingerprint=fingerprint))
    if candidate is None or not candidate.data_uri:
        return None
    classification = await _call_classifier("initial", candidate, group_id)
    if classification is None or classification.unsafe or classification.category != "safe":
        return None
    try:
        encoded = candidate.data_uri.split(",", 1)[1]
        data = base64.b64decode(encoded, validate=True)
    except (IndexError, ValueError):
        return None
    mime_type = _image_mime(data)
    if mime_type is None:
        return None
    return ReviewedImage(data=data, mime_type=mime_type, category=classification.category)


def _reset_for_test() -> None:
    _cache.clear()
    _action_locks.clear()
    _failure_history.clear()
    _circuit_until.clear()
    _admin_alert_at.clear()
