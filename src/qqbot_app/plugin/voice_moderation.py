"""Review short QQ voice messages with a bounded local Whisper transcription."""

from __future__ import annotations

import json
import re

import httpx
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent
from nonebot.log import logger

from ..config import get_settings
from . import audio_media, db, politics_guard, punishment, tox_guard
from .ai_client import _PROFILES, _TIMEOUT
from .blacklist import is_blacklisted

_SETTINGS = get_settings()
_OBSERVE_ONLY = _SETTINGS.moderation_mode == "observe"

_REVIEW_PROMPT = """
Classify a possibly imperfect Chinese speech transcript for a strict group chat.
Return one JSON object only:
{"unsafe":false,"category":"safe","confidence":0.0}
Unsafe categories: targeted_abuse, family_sexual_abuse, violent_threat, privacy_threat,
political, explicit_sexual, illegal. Quoted or uncertain fragments are safe unless the
speaker is clearly using them as an attack or threat. Use confidence >= 0.85 only when clear.
""".strip()


extract_record = audio_media.extract_record


def _needs_review(text: str) -> tuple[bool, str]:
    for name, checker in (
        ("severe", tox_guard.find_severe_abuse),
        ("targeted", tox_guard.is_targeted_abuse),
        ("political", politics_guard.is_political_content),
        ("blocked", is_blacklisted),
    ):
        matched, rule = checker(text)
        if matched:
            return True, f"{name}:{rule}"
    return False, ""


async def _confirm(text: str) -> tuple[bool, str, float]:
    cfg = _PROFILES.get("image_review") or {}
    payload = {
        "model": cfg.get("model"),
        "messages": [
            {"role": "system", "content": _REVIEW_PROMPT},
            {"role": "user", "content": text},
        ],
        "temperature": 0,
        "max_tokens": 120,
        "response_format": {"type": "json_object"},
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            response = await client.post(
                f"{str(cfg.get('api_base', '')).rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {cfg.get('api_key', '')}"},
                json=payload,
            )
        response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"]
        match = re.search(r"\{.*\}", str(content), re.DOTALL)
        result = json.loads(match.group(0)) if match else {}
        return (
            bool(result.get("unsafe")),
            str(result.get("category") or "uncertain")[:40],
            float(result.get("confidence") or 0.0),
        )
    except Exception as exc:
        logger.warning(f"voice_moderation: 复核失败 {type(exc).__name__}: {exc}")
        return False, "unavailable", 0.0


async def check_and_enforce(bot: Bot, event: GroupMessageEvent) -> bool:
    extracted = extract_record(event)
    if extracted is None or int(event.user_id) == int(bot.self_id):
        return False
    url, fingerprint = extracted
    transcript = await audio_media.transcribe_url(url)
    if not transcript:
        await db.admin_log(
            int(event.group_id),
            int(bot.self_id),
            "voice_moderation_unavailable",
            {"target": int(event.user_id), "voice": fingerprint[:16]},
            False,
            "transcription unavailable",
        )
        return False
    suspicious, local_rule = _needs_review(transcript)
    if not suspicious:
        return False
    unsafe, category, confidence = await _confirm(transcript)
    await db.admin_log(
        int(event.group_id),
        int(bot.self_id),
        "voice_moderation_review",
        {
            "target": int(event.user_id),
            "voice": fingerprint[:16],
            "local_rule": local_rule[:60],
            "category": category,
            "confidence": round(confidence, 3),
        },
        True,
        "",
    )
    if not unsafe or confidence < 0.85:
        return False
    if _OBSERVE_ONLY:
        logger.info(
            f"voice_moderation observe-only group={event.group_id} "
            f"category={category} confidence={confidence:.3f}"
        )
        return True
    nick = event.sender.card or event.sender.nickname or str(event.user_id)
    await punishment.punish_violation(
        bot=bot,
        group_id=int(event.group_id),
        user_id=int(event.user_id),
        nick=nick,
        self_qq=int(bot.self_id),
        message_id=int(event.message_id),
        hit_word=f"voice:{category}",
        violation_kind="语音违规",
    )
    return True
