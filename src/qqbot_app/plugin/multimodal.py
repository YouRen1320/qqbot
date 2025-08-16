"""Build and send provider-native image, video, and audio chat messages."""

from __future__ import annotations

from typing import Literal

from .ai_client import chat_completion

MediaKind = Literal["image", "video", "audio"]

_IMAGE_GROUNDING = (
    "\n\n[视觉事实约束]\n只依据实际可见内容回答；看不清就直说看不清。"
    "不得把聊天历史中的旧描述当作当前图片事实，也不得编造图片里不存在的物体、文字或人物特征。"
)


def build_messages(
    *,
    kind: MediaKind,
    urls: list[str],
    prompt: str,
    personality: str,
) -> list[dict]:
    """Map one media attachment to the Dots OpenAI-compatible content contract."""
    media_type = f"{kind}_url"
    media_blocks: list[dict] = []
    for url in urls:
        media_value: dict = {"url": url}
        if kind == "image":
            media_value["detail"] = "medium"
        media_blocks.append({"type": media_type, media_type: media_value})
    system_content = personality + (_IMAGE_GROUNDING if kind == "image" else "")
    return [
        {"role": "system", "content": system_content},
        {
            "role": "user",
            "content": [
                *media_blocks,
                {"type": "text", "text": prompt},
            ],
        },
    ]


async def respond(
    *,
    kind: MediaKind,
    url: str | list[str],
    prompt: str,
    personality: str,
    group_id: int = 0,
) -> str | None:
    """Use native media input with thinking enabled and capability-aware fallback."""
    urls = [url] if isinstance(url, str) else list(url)
    if not urls or any(not item.startswith(("http://", "https://", "data:image/")) for item in urls):
        return None
    return await chat_completion(
        build_messages(kind=kind, urls=urls, prompt=prompt, personality=personality),
        profile="omni",
        group_id=group_id,
        temperature=None,
        max_tokens=None,
        thinking="enabled",
        reasoning_effort="high",
        capability=kind,
    )
