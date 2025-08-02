"""本地处理“给我头衔/称号”请求，避免 GPT 工具调用失败时用户拿不到头衔。"""

import re
import time

from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, MessageSegment
from nonebot.log import logger

from . import db, outbound
from .blacklist import is_output_blacklisted

MAX_TITLE_LEN = 6
MAX_PER_USER_24H = 3
WINDOW_SEC = 24 * 3600
TOOL_NAME = "set_special_title"

_INTENT_WORDS = ("头衔", "称号")
_SELF_WORDS = ("给我", "我要", "我想要", "帮我", "换个", "改个", "来个", "弄个")
_ROLE_CONFUSING = ("群主", "管理", "管理员", "超管", "官方", "客服")
_ABUSIVE_LABEL_WORDS = (
    "傻逼",
    "煞笔",
    "傻b",
    "sb",
    "弔",
    "屌",
    "弱智",
    "智障",
    "脑残",
    "低能",
    "废物",
    "垃圾",
    "去死",
    "肉便器",
    "母狗",
    "奴隶",
    "杯子",
    # chat-audit 2026-08-15/16 实际放行过的低俗头衔，全部补进黑名单
    "肏",
    "操你",
    "草你",
    "日你",
    "干你",
    "CNM",
    "nmsl",
    "打飞机",
    "打胶",
    "手淫",
    "意淫",
    "自慰",
    "强奸",
    "轮奸",
    "猥亵",
    "嫖",
    "卖淫",
    "约炮",
    "援交",
    "口交",
    "肛",
    "鸡巴",
    "几把",
    " JJ",
    "阴茎",
    "阴蒂",
    "大保健",
    " pussy",
    "dick",
    "fuck",
    "sb货",
)
_LEADING_NOISE_RE = re.compile(r"^(?:为|叫|是|要|成|成为|设置成|改成|换成|嘛|呗|呢|啊|呀|：|:|,|，|\s)+")
_SELF_PREFIX_RE = re.compile(
    r"^(?:请|麻烦)?(?:给我|我要|我想要|帮我|替我|为我)"
    r"(?:来|弄|设|设置|改|换)?(?:一个|个|一枚)?"
)

_PENDING_TTL_SEC = 60.0
_pending_self_titles: dict[tuple[int, int], float] = {}


def parse_self_title_request(text: str) -> tuple[bool, str]:
    """返回 (是否是给自己要头衔的意图, 头衔文本；无标题时 title 为空)。"""
    value = (text or "").strip()
    if not value or not any(word in value for word in _INTENT_WORDS):
        return False, ""
    if "你称号" in value or "你的称号" in value or "你头衔" in value or "你的头衔" in value:
        return False, ""
    if not any(word in value for word in _SELF_WORDS):
        return False, ""

    positions = [(value.rfind(word), word) for word in _INTENT_WORDS if value.rfind(word) >= 0]
    idx, word = max(positions, key=lambda item: item[0])
    title = value[idx + len(word) :].strip()
    title = _LEADING_NOISE_RE.sub("", title).strip()
    if not title:
        # 兼容“给我一个帅哥头衔”“我要小火猴老公的称号”这类前置标题说法。
        before = value[:idx].strip()
        before = _SELF_PREFIX_RE.sub("", before).strip()
        before = before.removesuffix("的").strip()
        if before and before not in _SELF_WORDS:
            title = before
    # 没说具体标题，或者只是“给我/换个”等动词残留。
    if not title or title in _INTENT_WORDS or title in {"给我", "换个", "改个"}:
        return True, ""
    return True, title


def parse_admin_title_request(text: str) -> tuple[bool, str]:
    """Extract the title following the last explicit title/称号 keyword."""
    value = (text or "").strip()
    positions = [(value.rfind(word), word) for word in _INTENT_WORDS if value.rfind(word) >= 0]
    if not positions:
        return False, ""
    idx, word = max(positions, key=lambda item: item[0])
    title = value[idx + len(word) :].strip()
    title = _LEADING_NOISE_RE.sub("", title).strip()
    return True, title


def validate_title(title: str) -> str:
    """返回错误说明；空字符串表示可用。"""
    if not title:
        return f"想要哪个头衔？最多 {MAX_TITLE_LEN} 个字。"
    if len(title) > MAX_TITLE_LEN:
        return f"头衔最多 {MAX_TITLE_LEN} 个字，你这个有 {len(title)} 个字。"
    if any(word in title for word in _ROLE_CONFUSING):
        return "这个头衔容易和群身份混淆，换一个。"
    if contains_abusive_label(title):
        return "这个头衔不合适，换一个。"
    hit, _ = is_output_blacklisted(title)
    if hit:
        return "这个头衔不合适，换一个。"
    return ""


def contains_abusive_label(value: str) -> bool:
    """Reject insults that should never be assigned as a public title or member card."""
    folded = value.casefold()
    return any(word in folded for word in _ABUSIVE_LABEL_WORDS)


async def try_handle(bot: Bot, event: GroupMessageEvent, text: str) -> bool:
    """命中自助头衔请求时直接处理并回复，返回 True 表示已接管。"""
    key = (int(event.group_id), int(event.user_id))
    now = time.time()
    pending_at = _pending_self_titles.get(key, 0.0)
    if pending_at and now - pending_at <= _PENDING_TTL_SEC:
        matched, title = True, (text or "").strip()
        _pending_self_titles.pop(key, None)
    else:
        _pending_self_titles.pop(key, None)
        matched, title = parse_self_title_request(text)
    if not matched:
        return False

    group_id = int(event.group_id)
    user_id = int(event.user_id)
    self_qq = int(bot.self_id)
    if user_id == self_qq:
        return True

    error = validate_title(title)
    if not title:
        _pending_self_titles[key] = now
    if not error:
        previous = await db.count_admin_actions_since(
            tool=TOOL_NAME,
            group_id=group_id,
            since_ts=time.time() - WINDOW_SEC,
            arg_key="target",
            arg_value=user_id,
        )
        if previous >= MAX_PER_USER_24H:
            error = f"你 24 小时内已经改过 {MAX_PER_USER_24H} 次头衔了，明天再来。"

    if error:
        await outbound.send_group(bot, group_id, error, source="title_request.validation")
        return True

    success = False
    msg = ""
    try:
        await bot.set_group_special_title(
            group_id=group_id,
            user_id=user_id,
            special_title=title,
            duration=-1,
        )
        success = True
        await outbound.send_group(
            bot,
            group_id,
            MessageSegment.text(f"已给你设头衔：{title}"),
            source="title_request.success",
        )
        logger.info(f"title_request: gid={group_id} uid={user_id} title={title!r}")
    except Exception as exc:
        msg = str(exc)[:200]
        logger.warning(f"title_request: 设头衔失败 gid={group_id} uid={user_id}: {exc}")
        await outbound.send_group(
            bot, group_id, "头衔设不上，可能是 QQ 权限不允许。", source="title_request.failure"
        )

    await db.admin_log(
        group_id,
        self_qq,
        TOOL_NAME,
        {"target": user_id, "title": title, "source": "direct_self_request"},
        success,
        msg,
    )
    return True


def _reset_for_test() -> None:
    _pending_self_titles.clear()
