"""Download and locally transcribe ephemeral QQ voice media for graceful fallback."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import tempfile
from urllib.parse import urlparse

import httpx
from nonebot.adapters.onebot.v11 import GroupMessageEvent
from nonebot.log import logger

from .video_parse import _ffmpeg_bin

_WHISPER_BIN = os.getenv("WHISPER_BIN", "/usr/local/bin/whisper-cli")
_WHISPER_MODEL = os.getenv("WHISPER_MODEL", "/opt/whisper/ggml-tiny-q5_1.bin")
_MAX_AUDIO_BYTES = 8 * 1024 * 1024
_MAX_AUDIO_SECONDS = 120
_TRANSCRIBE_SEMAPHORE = asyncio.Semaphore(1)


def extract_record(event: GroupMessageEvent) -> tuple[str, str] | None:
    """Return a trusted ephemeral QQ record URL and a log-safe fingerprint."""
    for segment in event.message:
        if segment.type != "record":
            continue
        data = segment.data or {}
        url = str(data.get("url") or data.get("file") or "")
        if not url.startswith(("http://", "https://")):
            continue
        host = (urlparse(url).hostname or "").lower()
        if not host.endswith((".qq.com", ".qq.com.cn")):
            continue
        stable = str(data.get("file") or data.get("file_unique") or url)
        return url, hashlib.sha256(stable.encode()).hexdigest()
    return None


async def _download(url: str) -> bytes | None:
    try:
        async with httpx.AsyncClient(
            timeout=30,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://im.qq.com/"},
        ) as client:
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes(64 * 1024):
                    body.extend(chunk)
                    if len(body) > _MAX_AUDIO_BYTES:
                        return None
        return bytes(body) or None
    except Exception as exc:
        logger.warning(f"audio_media: 下载失败 {type(exc).__name__}: {exc}")
        return None


async def _transcribe(data: bytes) -> str | None:
    """Convert common QQ voice formats to WAV and run the local single-threaded model."""
    if not os.path.isfile(_WHISPER_BIN) or not os.path.isfile(_WHISPER_MODEL):
        logger.warning("audio_media: whisper binary/model missing")
        return None
    with tempfile.TemporaryDirectory(prefix="voice-input-") as directory:
        source = os.path.join(directory, "input.audio")
        wav_path = os.path.join(directory, "input.wav")
        output_base = os.path.join(directory, "transcript")
        with open(source, "wb") as file:
            file.write(data)
        convert = await asyncio.create_subprocess_exec(
            _ffmpeg_bin(),
            "-y",
            "-threads",
            "1",
            "-t",
            str(_MAX_AUDIO_SECONDS),
            "-i",
            source,
            "-ar",
            "16000",
            "-ac",
            "1",
            wav_path,
            "-loglevel",
            "error",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(convert.communicate(), timeout=45)
        except asyncio.TimeoutError:
            convert.kill()
            await convert.wait()
            return None
        if convert.returncode != 0:
            logger.warning(f"audio_media: ffmpeg 失败 {stderr.decode()[:160]!r}")
            return None
        process = await asyncio.create_subprocess_exec(
            _WHISPER_BIN,
            "-m",
            _WHISPER_MODEL,
            "-f",
            wav_path,
            "-l",
            "zh",
            "-t",
            "1",
            "-nt",
            "-otxt",
            "-of",
            output_base,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), timeout=150)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            return None
        transcript_path = output_base + ".txt"
        if process.returncode != 0 or not os.path.isfile(transcript_path):
            logger.warning(f"audio_media: whisper 失败 {stderr.decode()[:160]!r}")
            return None
        with open(transcript_path, encoding="utf-8", errors="replace") as file:
            value = file.read().strip()
        return re.sub(r"\s+", " ", value) or None


async def transcribe_url(url: str) -> str | None:
    """Materialize and transcribe one URL without retaining the original media."""
    if _TRANSCRIBE_SEMAPHORE.locked():
        logger.info("audio_media: 本地转写已有任务，跳过并发回退")
        return None
    async with _TRANSCRIBE_SEMAPHORE:
        data = await _download(url)
        return await _transcribe(data) if data else None
