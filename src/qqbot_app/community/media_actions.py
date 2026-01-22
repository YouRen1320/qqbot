"""Local meme templates and explicit, rate-limited NapCat voice requests."""

from __future__ import annotations

import io
import textwrap
from pathlib import Path

from .config import get_community_settings
from .extended_repository import ExtendedCommunityRepository

_ALLOWED_MEME_TEMPLATES = frozenset({"caption", "grayscale", "news", "game_result", "sticker", "nine_grid"})
_FORBIDDEN_TARGETED_LABELS = (
    "丑逼",
    "残疾",
    "智障",
    "废物",
    "妓女",
    "婊子",
    "全家死",
    "你妈死",
)


def validate_meme_text(text: str) -> str:
    value = " ".join((text or "").split()).strip()
    if len(value) > 120:
        raise ValueError("表情包字幕最多 120 字")
    folded = value.casefold()
    if any(term in folded for term in _FORBIDDEN_TARGETED_LABELS):
        raise ValueError("字幕包含不适合针对真实群友的侮辱内容")
    return value


def _find_font(size: int):
    from PIL import ImageFont

    candidates = (
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/System/Library/Fonts/PingFang.ttc"),
    )
    for path in candidates:
        if path.is_file():
            try:
                return ImageFont.truetype(str(path), size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _fit_image(image, max_side: int = 1600):
    from PIL import Image

    image = image.convert("RGB")
    width, height = image.size
    if width <= 0 or height <= 0:
        raise ValueError("图片尺寸非法")
    if max(width, height) > max_side:
        scale = max_side / max(width, height)
        image = image.resize(
            (max(1, int(width * scale)), max(1, int(height * scale))), Image.Resampling.LANCZOS
        )
    return image


def _draw_centered(draw, box, text: str, font, *, fill="white", stroke_fill="black", stroke_width=2):
    if not text:
        return
    x0, y0, x1, y1 = box
    width = max(1, x1 - x0)
    # Approximate wrapping; Pillow's anchor keeps each line centered.
    char_width = max(1, int(getattr(font, "size", 20) * 0.9))
    lines = textwrap.wrap(text, width=max(4, width // char_width)) or [text]
    line_height = max(18, int(getattr(font, "size", 20) * 1.25))
    total = len(lines) * line_height
    y = y0 + max(0, (y1 - y0 - total) // 2)
    for line in lines:
        draw.text(
            ((x0 + x1) // 2, y),
            line,
            font=font,
            fill=fill,
            stroke_fill=stroke_fill,
            stroke_width=stroke_width,
            anchor="ma",
        )
        y += line_height


def render_meme(
    image_bytes: bytes,
    *,
    template: str = "caption",
    top_text: str = "",
    bottom_text: str = "",
    sticker: str = "典",
    max_bytes: int = 8 * 1024 * 1024,
) -> list[bytes]:
    """Render one or nine safe local PNGs without uploading the source image."""
    if template not in _ALLOWED_MEME_TEMPLATES:
        raise ValueError("不支持的表情包模板")
    if not image_bytes or len(image_bytes) > max_bytes:
        raise ValueError("图片为空或超过大小限制")
    top = validate_meme_text(top_text)
    bottom = validate_meme_text(bottom_text)
    sticker_text = validate_meme_text(sticker or "典")[:4]

    try:
        from PIL import Image, ImageDraw, ImageEnhance, ImageOps
    except ImportError as exc:  # pragma: no cover - startup validation catches this.
        raise RuntimeError("Pillow is required for meme rendering") from exc

    try:
        with Image.open(io.BytesIO(image_bytes)) as opened:
            opened.load()
            image = _fit_image(opened)
    except Exception as exc:
        raise ValueError("无法读取这张图片") from exc
    if image.width * image.height > 20_000_000:
        raise ValueError("图片像素过大")

    if template == "nine_grid":
        side = min(image.width, image.height)
        left = (image.width - side) // 2
        top_y = (image.height - side) // 2
        square = image.crop((left, top_y, left + side, top_y + side))
        cell = max(1, side // 3)
        outputs: list[bytes] = []
        for row in range(3):
            for col in range(3):
                right = side if col == 2 else (col + 1) * cell
                lower = side if row == 2 else (row + 1) * cell
                piece = square.crop((col * cell, row * cell, right, lower))
                buffer = io.BytesIO()
                piece.save(buffer, format="PNG", optimize=True)
                outputs.append(buffer.getvalue())
        return outputs

    if template == "grayscale":
        image = ImageOps.grayscale(image).convert("RGB")
    elif template == "news":
        image = ImageOps.expand(image, border=(0, 80, 0, 110), fill="white")
    elif template == "game_result":
        image = ImageEnhance.Contrast(image).enhance(1.15)
        image = ImageOps.expand(image, border=(20, 80, 20, 80), fill="#111111")

    draw = ImageDraw.Draw(image)
    font_size = max(20, min(64, image.width // 12))
    font = _find_font(font_size)

    if template == "news":
        draw.rectangle((0, 0, image.width, 80), fill="#d71920")
        _draw_centered(draw, (10, 0, image.width - 10, 80), top or "群聊快讯", font)
        _draw_centered(
            draw,
            (10, image.height - 110, image.width - 10, image.height),
            bottom,
            _find_font(max(18, font_size - 8)),
            fill="black",
            stroke_width=0,
        )
    elif template == "game_result":
        _draw_centered(draw, (20, 0, image.width - 20, 80), top or "本局结算", font)
        _draw_centered(draw, (20, image.height - 80, image.width - 20, image.height), bottom, font)
    else:
        _draw_centered(draw, (10, 0, image.width - 10, max(80, image.height // 4)), top, font)
        _draw_centered(
            draw,
            (10, image.height - max(90, image.height // 4), image.width - 10, image.height),
            bottom,
            font,
        )

    if template == "sticker":
        badge = max(64, image.width // 5)
        x0, y0 = image.width - badge - 12, 12
        draw.ellipse((x0, y0, x0 + badge, y0 + badge), fill="#d71920", outline="white", width=4)
        draw.text(
            (x0 + badge // 2, y0 + badge // 2),
            sticker_text,
            font=_find_font(max(24, badge // 2)),
            fill="white",
            anchor="mm",
        )

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return [buffer.getvalue()]


class MediaActionService:
    def __init__(self, repository: ExtendedCommunityRepository):
        self._repository = repository

    async def consume_meme_quota(self, group_id: int, user_id: int, *, now: float | None = None) -> bool:
        settings = get_community_settings()
        return await self._repository.consume_media_quota(
            group_id,
            user_id,
            "meme",
            cooldown_seconds=settings.meme_rate_limit_seconds,
            now=now,
        )

    async def consume_voice_quota(self, group_id: int, user_id: int, *, now: float | None = None) -> bool:
        settings = get_community_settings()
        return await self._repository.consume_media_quota(
            group_id,
            user_id,
            "voice",
            cooldown_seconds=settings.voice_rate_limit_seconds,
            now=now,
        )

    async def prepare_voice(
        self,
        group_id: int,
        user_id: int,
        text: str,
        character: str = "",
        *,
        now: float | None = None,
    ) -> dict:
        value = " ".join((text or "").split()).strip()
        settings = get_community_settings()
        if not value or len(value) > settings.voice_max_chars:
            raise ValueError(f"语音文本必须为 1～{settings.voice_max_chars} 字")
        if any(term in value.casefold() for term in _FORBIDDEN_TARGETED_LABELS):
            raise ValueError("语音内容不合适")
        if not await self.consume_voice_quota(group_id, user_id, now=now):
            raise ValueError("语音功能冷却中，稍后再试")
        selected = (character or settings.voice_default_character).strip()[:80]
        # Only a provider character identifier is accepted. No user-supplied audio or
        # named real-person cloning is supported by this feature.
        return {"text": value, "character": selected}

    async def render(
        self,
        group_id: int,
        user_id: int,
        image_bytes: bytes,
        **kwargs,
    ) -> list[bytes]:
        if not await self.consume_meme_quota(group_id, user_id):
            raise ValueError("表情包功能冷却中，稍后再试")
        settings = get_community_settings()
        return render_meme(
            image_bytes,
            max_bytes=settings.meme_max_image_mb * 1024 * 1024,
            **kwargs,
        )
