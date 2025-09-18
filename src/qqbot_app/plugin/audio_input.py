"""Natural QQ voice conversation with Dots-native audio and local transcription fallback."""

from __future__ import annotations

from nonebot.log import logger

from . import audio_media, multimodal
from .ai_client import chat_completion


async def respond(
    audio_url: str,
    prompt_hint: str,
    personality: str,
    *,
    group_id: int = 0,
) -> str | None:
    """Understand a voice message natively, or transcribe it locally before text fallback."""
    instruction = prompt_hint.strip() or "把这段语音当作用户刚刚说的话，听懂后自然回应。"
    native = await multimodal.respond(
        kind="audio",
        url=audio_url,
        prompt=instruction,
        personality=personality,
        group_id=group_id,
    )
    if native:
        return native

    logger.info("Dots 原生音频理解无返回，降级到本地 Whisper 转写")
    transcript = await audio_media.transcribe_url(audio_url)
    if not transcript:
        return None
    messages = [
        {"role": "system", "content": personality},
        {
            "role": "user",
            "content": (
                f"{instruction}\n\n[语音转写]\n{transcript}\n\n语音转写可能有少量错字，请结合上下文理解。"
            ),
        },
    ]
    return await chat_completion(
        messages,
        profile="default",
        group_id=group_id,
        temperature=None,
        max_tokens=None,
        thinking="enabled",
        reasoning_effort="high",
    )
