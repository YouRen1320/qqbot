"""Fetch curated roster images from Bangumi through the proxied API endpoint.

The URL is a fixed template over a verified integer character ID, so there is no
user-controlled SSRF surface. Images are cached once per character under
``data/community/waifu/``; a stale cached image can be removed by hand to refresh.
Any failure returns ``None`` so the caller can fall back to the text card.
"""

from __future__ import annotations

from pathlib import Path

import httpx
from nonebot.log import logger

from ..config import get_settings

_BANGUMI_IMAGE_URL = "https://api.bgm.tv/v0/characters/{character_id}/image?type=large"
_USER_AGENT = (
    "youren-ai-group-assistant/1.0 (https://github.com/YouRen1320/qqbot)"
)
_IMAGE_SIGNATURES = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")
_FETCH_TIMEOUT_SECONDS = 10.0


def _cache_path(character_id: int) -> Path:
    root = Path(get_settings().db_path).parent / "community" / "waifu"
    return root / f"{character_id}.jpg"


def _read_cache(cache: Path, character_id: int) -> bytes | None:
    try:
        if cache.is_file():
            return cache.read_bytes()
    except OSError as exc:
        logger.warning(f"waifu cache read failed character={character_id} error={type(exc).__name__}")
    return None


def has_cached_image(character_id: int) -> bool:
    """Whether the character image is already cached, so no download quota is spent."""
    character_id = int(character_id)
    return character_id > 0 and _cache_path(character_id).is_file()


async def load_character_image(character_id: int, *, max_mb: int) -> bytes | None:
    """Return validated image bytes for one roster character, or ``None`` on any failure."""
    character_id = int(character_id)
    if character_id <= 0:
        return None
    cache = _cache_path(character_id)
    cached = _read_cache(cache, character_id)
    if cached is not None:
        return cached

    url = _BANGUMI_IMAGE_URL.format(character_id=character_id)
    try:
        async with httpx.AsyncClient(
            headers={"User-Agent": _USER_AGENT},
            follow_redirects=True,
            timeout=_FETCH_TIMEOUT_SECONDS,
        ) as client:
            response = await client.get(url)
            response.raise_for_status()
            data = response.content
    except Exception as exc:
        logger.info(f"waifu image fetch failed character={character_id} error={type(exc).__name__}")
        return None
    if not data or len(data) > max_mb * 1024 * 1024 or not data.startswith(_IMAGE_SIGNATURES):
        logger.info(f"waifu image rejected character={character_id} size={len(data)}")
        return None
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        staging = cache.with_suffix(".part")
        staging.write_bytes(data)
        staging.replace(cache)
    except OSError as exc:
        logger.warning(f"waifu cache write failed character={character_id} error={type(exc).__name__}")
    return data
