"""Render a complete edition locally as one PNG; no model or browser is needed."""

import io
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

FONT_PATHS = (
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
)


def render(payload: dict, *, preview: bool = False) -> bytes:
    """Measure all text before allocation, preserving every story without clipping."""
    from PIL import Image, ImageDraw, ImageFont

    path = next((p for p in FONT_PATHS if Path(p).is_file()), None)
    if not path:
        raise RuntimeError("ai_news_chinese_font_missing")
    fonts = {size: ImageFont.truetype(path, size) for size in (22, 28, 34, 48)}
    width, margin = 900, 48
    commands = []
    y = 44

    def text(value, size=28, color="#243342", gap=14):
        nonlocal y
        font = fonts[size]
        for paragraph in str(value).split("\n"):
            line = ""
            for char in paragraph:
                if line and font.getlength(line + char) > width - margin * 2:
                    commands.append((y, line, size, color))
                    y += size + 14
                    line = ""
                line += char
            commands.append((y, line, size, color))
            y += size + 14
        y += gap

    end = datetime.fromisoformat(payload["window_end"])
    start = datetime.fromisoformat(payload["window_start"])
    text("AI 每日要闻" + (" · 预览" if preview else ""), 48, "#122c3c", 8)
    text(f"{end:%Y年%m月%d日}  /  国内外 AI 动态", 22, "#526674", 4)
    text(f"{start:%m-%d %H:%M} — {end:%m-%d %H:%M}（{end.tzname()}）", 22, "#526674", 26)
    if payload.get("failed_sources"):
        text("部分来源暂不可用，本期仅收录已核实资料。", 22, "#8a561d")
    if not payload["items"]:
        text("本次检索未筛选出值得单列的新事件。")
    for index, item in enumerate(payload["items"], 1):
        text(f"{index:02d}  {item['title']}", 34, "#006d77", 10)
        text(item["summary"])
        impact = item["impact"].removeprefix("编辑解读：").removeprefix("编辑解读:").strip()
        text("看点（编辑解读）：" + impact, 28, "#526674")
        # Domains provide compact attribution; original URLs remain in the saved edition.
        sources = dict.fromkeys(("官方 · " if source["official"] else "") +
                                (urlsplit(source["url"]).hostname or "未知来源") for source in item["sources"])
        text("来源：" + " / ".join(sources), 22, "#526674", 30)
    text("AI 辅助整理与复核 · 看点为编辑解读", 22, "#526674", 0)
    height = y + 30
    # Bound peak memory on the 320 MiB bot; never silently crop an oversized edition.
    if height > 14000:
        raise ValueError("ai_news_image_too_tall")
    with Image.new("RGB", (width, height), "#f6f4ed") as canvas:
        draw = ImageDraw.Draw(canvas)
        draw.rectangle((0, 0, width, 10), fill="#006d77")
        for top, value, size, color in commands:
            draw.text((margin, top), value, font=fonts[size], fill=color)
        output = io.BytesIO()
        canvas.save(output, format="PNG")
        return output.getvalue()
