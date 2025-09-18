"""显式 TTS 语音回复：“用语音说X” / “发个语音：X” / 裸“发个语音”重播上一条回复。

provider 两条通道：edge（免费微软音色，需 `tts` extra）和 openai
（任意 OpenAI 兼容 /audio/speech 端点，如 SiliconFlow CosyVoice2，
可用复刻音色当人设声音）。音频以 base64 record 段发送，不依赖容器
共享路径；任何失败回退发文字，用户的话不会凭空消失。
"""

from __future__ import annotations

import base64
import re
import time

import httpx
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, MessageSegment
from nonebot.log import logger

from ..config import get_settings
from . import outbound, state

LAST_REPLY_FRESH_SEC = 300.0

_SAY_RE = re.compile(r"^用语音说[：:]?\s*(\S.*)$")
_VOICE_RE = re.compile(r"^(?:发个语音|来个语音|语音)[：:]\s*(\S.*)$")
_BARE_RE = re.compile(r"^(?:发个语音|来个语音|来段语音)$")

_last_request_at: dict[tuple[int, int], float] = {}

_SETTINGS = get_settings()


def _reset_for_test() -> None:
    _last_request_at.clear()


def parse_request(text: str) -> tuple[str, str] | None:
    """Return ("say", content), ("bare", ""), or None."""
    value = (text or "").strip()
    say_match = _SAY_RE.match(value)
    if say_match:
        return "say", say_match.group(1).strip()
    voice_match = _VOICE_RE.match(value)
    if voice_match:
        return "say", voice_match.group(1).strip()
    if _BARE_RE.match(value):
        return "bare", ""
    return None


async def _synth_edge(text: str) -> bytes:
    try:
        import edge_tts
    except ImportError as exc:
        raise RuntimeError("edge 通道需要安装 tts extra（uv sync --extra tts）") from exc

    voice = _SETTINGS.tts_voice or "zh-CN-XiaoxiaoNeural"
    communicate = edge_tts.Communicate(text, voice)
    buffer = bytearray()
    async for chunk in communicate.stream():
        if chunk.get("type") == "audio":
            buffer.extend(chunk.get("data") or b"")
    if not buffer:
        raise RuntimeError("edge-tts 返回了空音频")
    return bytes(buffer)


async def _synth_openai(text: str) -> bytes:
    model = _SETTINGS.tts_model or "FunAudioLLM/CosyVoice2-0.5B"
    voice = _SETTINGS.tts_voice or f"{model}:alex"
    async with httpx.AsyncClient(timeout=_SETTINGS.tts_timeout_seconds) as client:
        resp = await client.post(
            f"{_SETTINGS.tts_base_url}/audio/speech",
            headers={"Authorization": f"Bearer {_SETTINGS.tts_api_key}"},
            json={"model": model, "voice": voice, "input": text, "response_format": "mp3"},
        )
    if resp.status_code != 200:
        raise RuntimeError(f"TTS 接口返回 {resp.status_code}: {resp.text[:120]}")
    if "json" in resp.headers.get("content-type", ""):
        raise RuntimeError(f"TTS 接口返回了错误体: {resp.text[:120]}")
    if not resp.content:
        raise RuntimeError("TTS 接口返回空音频")
    return resp.content


async def _synthesis(text: str) -> bytes:
    if _SETTINGS.tts_provider == "openai":
        return await _synth_openai(text)
    return await _synth_edge(text)


async def synthesize(text: str) -> bytes:
    """公开 TTS 合成入口: 供早报语音等跨模块复用(文本→mp3字节)。"""
    return await _synthesis(text)


def _fresh_last_reply(group_id: int, now: float | None = None) -> str:
    """Replayable only when fresh AND within the length cap; a mid-sentence
    truncated voice clip sounds worse than asking for explicit text."""
    replies = state.recent_bot_replies.get(group_id) or []
    replied_at = state.group_last_reply_at.get(group_id, 0.0)
    current = time.time() if now is None else now
    if not replies or current - replied_at > LAST_REPLY_FRESH_SEC:
        return ""
    reply = str(replies[-1])
    if len(reply) > _SETTINGS.tts_max_chars:
        return ""
    return reply


async def try_handle(bot: Bot, event: GroupMessageEvent, text: str, at_me: bool) -> bool:
    """命中显式语音请求时接管；返回 True 表示已消费本条消息。"""
    if not at_me:
        return False
    request = parse_request(text or "")
    if request is None:
        return False
    group_id = int(event.group_id)
    user_id = int(event.user_id)
    key = (group_id, user_id)

    async def say(message: str) -> None:
        await outbound.send_group(
            bot, group_id, MessageSegment.text(message), source="voice_output.reply"
        )

    now = time.time()
    last = _last_request_at.get(key, 0.0)
    cooldown = _SETTINGS.tts_rate_limit_seconds
    if cooldown > 0 and now - last < cooldown:
        await say(f"语音冷却中，{int(cooldown - (now - last))} 秒后再来。")
        return True

    mode, content = request
    if mode == "bare":
        content = _fresh_last_reply(group_id)
        if not content:
            await say('我最近没说话，没得重播。@我说"用语音说 + 内容"来一条。')
            return True
    content = re.sub(r"\s+", " ", content).strip()
    if not content or len(content) > _SETTINGS.tts_max_chars:
        await say(f'语音内容要 1～{_SETTINGS.tts_max_chars} 字，@我说"用语音说 + 内容"。')
        return True

    _last_request_at[key] = now
    try:
        audio = await _synthesis(content)
    except Exception as exc:
        logger.warning(f"tts 合成失败 gid={group_id} provider={_SETTINGS.tts_provider}: {exc}")
        await say(f"语音没生成出来，先把文字给你：{content}")
        return True

    encoded = base64.b64encode(audio).decode("ascii")
    try:
        await outbound.send_group(
            bot,
            group_id,
            MessageSegment.record(file=f"base64://{encoded}"),
            source="voice_output.record",
        )
    except outbound.DeliveryUncertain as exc:
        logger.warning(f"tts 语音发送结果不确定 gid={group_id}: {exc}")
        return True
    except Exception as exc:
        logger.warning(f"tts 语音发送失败 gid={group_id}: {exc}")
        await say(f"语音发不出去，先把文字给你：{content}")
        return True
    logger.info(f"tts 语音已发 gid={group_id} chars={len(content)} provider={_SETTINGS.tts_provider}")
    return True
