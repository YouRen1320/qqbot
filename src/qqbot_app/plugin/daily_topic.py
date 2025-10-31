"""每日主动话题：到点给启用群发一条人设一致的 opener，让 bot 每天在场。

模型生成优先（人设 + 最近话题避重 + 可选群共同记忆作上下文），
模型失败或产出被过滤时退回按（群, 日期）种子轮换的固定话题表。
每群每天最多发一次由 scheduler 的 fired-key 机制保证，这里只负责出文案。
"""

from __future__ import annotations

import hashlib
import random
from collections import defaultdict

from nonebot.log import logger

from ..config import get_settings
from . import ai_client, db, output_filter
from .personality import PERSONALITY

RECENT_TOPICS_KEEP = 7
TOPIC_MAX_LEN = 80

# 零成本兜底话题；按（群, 日期）种子轮换，避开最近用过的话题。
FALLBACK_TOPICS: tuple[str, ...] = (
    "今日话题：最近有什么让你上头的事？说来听听。",
    "饭点灵魂拷问：今天吃了什么好吃的？",
    "无聊了，谁来分享一件今天的离谱事？",
    "如果明天放假一天，你们都会干嘛？",
    "最近有什么歌在单曲循环？推我一首。",
    "群里的夜猫子，睡前聊五毛钱的？",
    "今天有没有被什么东西整笑？发出来乐乐。",
    "说一个你最近才知道的冷知识，我来评评理。",
    "周末打算怎么过？给我抄抄作业。",
    "最近在追什么剧或玩什么游戏？种草避雷都行。",
    "一句话总结今天，我看看谁过得最离谱。",
    "快问快答：最近买过最值的东西是什么？",
    "发一个你最近馋的东西，深夜放毒不负责。",
    "如果给这个群换句标语，你们会写啥？",
)

_recent_topics: dict[int, list[str]] = defaultdict(list)


def _reset_for_test() -> None:
    _recent_topics.clear()


def _seed(group_id: int, today: str) -> int:
    digest = hashlib.md5(f"{group_id}:{today}".encode()).digest()
    return int.from_bytes(digest[:4], "big")


def fallback_topic(group_id: int, today: str, recent: list[str]) -> str:
    order = list(FALLBACK_TOPICS)
    random.Random(_seed(group_id, today)).shuffle(order)
    for topic in order:
        if topic not in recent:
            return topic
    return order[0]


def _build_messages(today: str, recent: list[str], group_memory_lines: str) -> list[dict]:
    system = (
        f"{PERSONALITY}\n\n"
        "现在你要给这个群抛今天的开场话题：一条消息，不超过 40 字，口语化、轻松、"
        "符合你的说话风格，结尾用问题或接话邀请。不要提自己是AI或模型，"
        "不要复述群记忆原文，不要@任何人。只输出这条消息本身。"
    )
    parts = [f"今天是 {today}。"]
    if recent:
        joined = "；".join(recent[-RECENT_TOPICS_KEEP:])
        parts.append(f"这些话题最近用过，换新的：{joined}")
    if group_memory_lines:
        parts.append(f"可参考的本群共同记忆：\n{group_memory_lines}")
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n".join(parts)},
    ]


async def topic_for(group_id: int, today: str) -> str:
    """Pick today's opener: model first, seeded fallback on any failure."""
    recent = list(_recent_topics[group_id])
    memory_lines = ""
    try:
        if get_settings().features.group_memory:
            rows = await db.fetch_group_memories(group_id, limit=6)
            memory_lines = "\n".join(f"- {row['content']}" for row in rows)
    except Exception as exc:
        logger.warning(f"daily_topic 群记忆读取失败 gid={group_id}: {exc}")

    text: str | None = None
    try:
        raw = await ai_client.chat_completion(
            _build_messages(today, recent, memory_lines),
            temperature=0.9,
            max_tokens=120,
            profile="default",
            group_id=group_id,
            thinking="disabled",
        )
        if raw:
            # 不让 clean 截断：半句话的话题宁可整条弃用换兜底。
            cleaned = output_filter.clean(raw)
            if cleaned and len(cleaned) <= TOPIC_MAX_LEN:
                text = cleaned
    except Exception as exc:
        logger.warning(f"daily_topic 模型生成失败 gid={group_id}: {exc}")

    topic = text if text and len(text) >= 6 else fallback_topic(group_id, today, recent)
    _recent_topics[group_id].append(topic)
    del _recent_topics[group_id][:-RECENT_TOPICS_KEEP]
    return topic
