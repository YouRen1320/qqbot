"""Image understanding through the shared native multimodal request layer."""

from nonebot.log import logger

from . import multimodal


async def describe(image_url: str, prompt_hint: str, personality: str, group_id: int = 0) -> str | None:
    """Describe an image through the configured ordered provider chain."""
    return await describe_many([image_url], prompt_hint, personality, group_id=group_id)


async def describe_many(
    image_urls: list[str],
    prompt_hint: str,
    personality: str,
    group_id: int = 0,
) -> str | None:
    """Understand every image attached to one user turn in its original order."""
    urls = [url for url in image_urls if url.startswith(("http://", "https://"))]
    if not urls:
        logger.info("没有可访问的 http 图片 URL，跳过看图")
        return None
    return await multimodal.respond(
        kind="image",
        url=urls,
        prompt=prompt_hint or "这图什么玩意，点评一下。",
        personality=personality,
        group_id=group_id,
    )
