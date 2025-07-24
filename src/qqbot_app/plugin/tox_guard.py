"""
普通辱骂守卫。

单次口头冲突只静默撤回，不直接禁言；同一成员 10 分钟内第三次发送带明确
指向性的辱骂内容，才交给统一文字处罚阶梯。普通管理员和成员使用相同规则。
"""

import time
from collections import defaultdict, deque

from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent
from nonebot.log import logger

from . import db, punishment
from .moderation_text import compact_text

WINDOW_SEC = 10 * 60
THRESHOLD = 3
RECALL_TOOL = "targeted_abuse_recall"

_INSULTS = (
    "婊子",
    "傻逼",
    "煞笔",
    "傻b",
    "弱智",
    "脑残",
    "智障",
    "废物",
    "狗东西",
    "贱人",
    "蠢货",
    "白痴",
    "低能",
    "低能儿",
    "蠢逼",
    "傻狗",
    "傻勾",
    "杂碎",
    "穷逼",
    "母狗",
    "野狗",
    "滚你",
    "去死",
)
_TARGET_MARKERS = (
    "你",
    "他",
    "她",
    "它",
    "这个",
    "那个",
    "这人",
    "那人",
    "对方",
    "群主",
    "管理员",
    "管理",
    "小火猴",
    "@",
    "[CQ:at",
)
_recent: dict[tuple[int, int], deque[float]] = defaultdict(lambda: deque(maxlen=THRESHOLD))

# 家属死亡诅咒、严重人身威胁和身份歧视不走“三次才禁言”的宽松路径。
# 规则使用 compact_text，所以“你 妈 死 了”“n m s l”等拆写同样命中。
_SEVERE_ABUSE = (
    "你妈死",
    "你妈没",
    "你爹死",
    "你爸死",
    "死妈",
    "死爹",
    "没妈",
    "没爹",
    "全家死",
    "全家暴毙",
    "全家升天",
    "户口本剩一页",
    "户口本就剩",
    "操你妈",
    "操你们妈",
    "草你妈",
    "草你们妈",
    "曹尼玛",
    "日你妈",
    "干你妈",
    "你妈逼",
    "妈卖批",
    "司马东西",
    "司马玩意",
    "nmsl",
    "rnmlgb",
    "cnm",
    "mmp",
    "弄死你",
    "杀了你",
    "砍死你",
    "捅死你",
    "人肉你",
    "开盒你",
    "曝光你地址",
    "找到你家",
    "一刀把你妈",
    "劈成两半",
    "你妈出去卖",
    "你妈去卖",
    "老妈子是我的",
    "专属肉便器",
    "开个户",
    "给你开户",
    "给你开个户",
    "开你户",
    "发给你亲朋好友",
    "发亲朋好友",
    "黑鬼",
    "尼哥",
    "支那猪",
    "地域狗",
)

# 识别把一个违规词拆成多条短消息发送的规避方式。仅拼接同一成员 15 秒内
# 最多 8 条、每条不超过 6 个归一化字符的碎片，避免把正常长对话误拼成一句。
_FRAGMENT_WINDOW_SEC = 15.0
_FRAGMENT_MAX_MESSAGES = 8
_FRAGMENT_MAX_LEN = 6
_recent_fragments: dict[tuple[int, int], deque[tuple[float, str]]] = defaultdict(
    lambda: deque(maxlen=_FRAGMENT_MAX_MESSAGES)
)


def find_severe_abuse(text: str) -> tuple[bool, str]:
    """Return the first normalized severe-abuse rule matched by user text."""
    compact = compact_text(text)
    hit = next((word for word in _SEVERE_ABUSE if word in compact), "")
    return bool(hit), hit


def find_severe_abuse_with_context(
    group_id: int,
    user_id: int,
    text: str,
    now: float | None = None,
) -> tuple[bool, str]:
    """Detect a single-message violation or a short split-message evasion."""
    matched, word = find_severe_abuse(text)
    compact = compact_text(text)
    ts = float(now or time.time())
    key = (int(group_id), int(user_id))
    fragments = _recent_fragments[key]
    cutoff = ts - _FRAGMENT_WINDOW_SEC
    while fragments and fragments[0][0] < cutoff:
        fragments.popleft()

    if compact and len(compact) <= _FRAGMENT_MAX_LEN:
        fragments.append((ts, compact))
    else:
        fragments.clear()

    if matched:
        fragments.clear()
        return True, word
    if len(fragments) < 2:
        return False, ""

    joined = "".join(value for _, value in fragments)
    matched, word = find_severe_abuse(joined)
    if matched:
        fragments.clear()
        return True, f"split:{word}"
    return False, ""


def is_targeted_abuse(text: str, *, explicit_target: bool = False) -> tuple[bool, str]:
    """识别有指向对象，或单独成句、明显用于骂人的普通辱骂。"""
    lowered = compact_text(text)
    hit = next((compact_text(word) for word in _INSULTS if compact_text(word) in lowered), "")
    if not hit and (
        lowered == "滚" or any(pattern in lowered for pattern in ("你滚", "滚吧", "滚开", "滚蛋", "滚远"))
    ):
        hit = "滚"
    if not hit:
        return False, ""
    standalone = lowered == hit
    targeted = (
        explicit_target
        or standalone
        or any(marker.casefold() in lowered for marker in _TARGET_MARKERS)
        or f"这{hit}" in lowered
        or f"那{hit}" in lowered
    )
    return targeted, hit if targeted else ""


async def check_severe_and_handle(
    bot: Bot,
    event: GroupMessageEvent,
    text: str,
    nick: str,
    matched_word: str = "",
) -> bool:
    """严重辱骂首次命中就撤回，并进入统一 24 小时处罚阶梯。"""
    matched, word = (True, matched_word) if matched_word else find_severe_abuse(text)
    if not matched:
        return False
    if int(event.user_id) == int(bot.self_id):
        return True
    await punishment.punish_violation(
        bot=bot,
        group_id=int(event.group_id),
        user_id=int(event.user_id),
        nick=nick,
        self_qq=int(bot.self_id),
        message_id=int(event.message_id),
        hit_word=word,
        violation_kind="严重侮辱或威胁",
    )
    return True


def register(group_id: int, user_id: int, now: float | None = None) -> int:
    """登记一次针对性辱骂，返回当前 10 分钟窗口次数。"""
    ts = float(now or time.time())
    history = _recent[(group_id, user_id)]
    cutoff = ts - WINDOW_SEC
    while history and history[0] < cutoff:
        history.popleft()
    history.append(ts)
    return len(history)


async def check_and_handle(
    bot: Bot,
    event: GroupMessageEvent,
    text: str,
    nick: str,
) -> bool:
    """命中时静默撤回；达到阈值后执行统一升级处罚。"""
    # 回复某条消息或显式 @ 成员，本身就构成明确指向；无需依赖纯文本里保留 CQ 码。
    explicit_target = any(
        getattr(seg, "type", "") in {"at", "reply"} for seg in getattr(event, "message", ())
    )
    matched, word = is_targeted_abuse(text, explicit_target=explicit_target)
    if not matched:
        return False
    if int(event.user_id) == int(bot.self_id):
        return True

    group_id = int(event.group_id)
    user_id = int(event.user_id)
    count = register(
        group_id,
        user_id,
        float(getattr(event, "time", 0) or time.time()),
    )
    if count >= THRESHOLD:
        _recent[(group_id, user_id)].clear()
        await punishment.punish_violation(
            bot=bot,
            group_id=group_id,
            user_id=user_id,
            nick=nick,
            self_qq=int(bot.self_id),
            message_id=int(event.message_id),
            hit_word=word,
            violation_kind="持续针对性辱骂",
        )
        return True

    success = False
    error = ""
    try:
        await bot.call_api("delete_msg", message_id=int(event.message_id))
        success = True
    except Exception as exc:
        error = str(exc)[:200]
        logger.warning(f"tox_guard: 静默撤回失败 mid={event.message_id}: {exc}")
    await db.admin_log(
        group_id,
        int(bot.self_id),
        RECALL_TOOL,
        {
            "target": user_id,
            "message_id": int(event.message_id),
            "window_count": count,
            "threshold": THRESHOLD,
        },
        success,
        error,
    )
    return True


def _reset_for_test() -> None:
    _recent.clear()
    _recent_fragments.clear()
