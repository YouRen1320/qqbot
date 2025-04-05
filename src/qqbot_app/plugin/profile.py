"""
群友画像 lite —— 内存中的熟悉度与昵称记忆
- 不落盘，容器重启即清；持久化的熟悉度（跨重启）由 db.relationship_hint 提供，这里是无库时的兜底
- record 累计交互次数用于熟悉度判定；known_nicks 供水群榜等展示用途
"""

from collections import defaultdict

# (group_id, user_id) → 该人累计发言条数（用于熟悉度）
_interact_count: dict[tuple[int, int], int] = defaultdict(int)

# (group_id, user_id) → 最近一次见到的群名片/昵称
_nick: dict[tuple[int, int], str] = {}

# 熟悉度门槛
FAMILIAR_THRESHOLD = 5  # >= 这个数 → 熟人
CLOSE_THRESHOLD = 20  # >= 这个数 → 老熟人


def record(group_id: int, user_id: int, nick: str) -> None:
    """记一次该人的发言（计数 + 最新昵称）"""
    _interact_count[(group_id, user_id)] += 1
    if nick:
        # 防止昵称带换行 / 长尾把榜单排版打乱
        clean_nick = nick.replace("\n", " ").replace("\r", " ").strip()[:16]
        if clean_nick:
            _nick[(group_id, user_id)] = clean_nick


def known_nicks(group_id: int) -> dict[int, str]:
    """Snapshot of remembered nicknames for one group (used by persisted stats)."""
    return {uid: nick for (gid, uid), nick in _nick.items() if gid == group_id and nick}


def _escape(text: str) -> str:
    """
    转义后塞到 prompt 注脚里，避免引号/换行/方括号让 LLM 误以为是新指令边界。
    """
    return (
        text.replace("\\", "\\\\")
        .replace("\n", " ")
        .replace("\r", " ")
        .replace('"', "'")
        .replace("[", "(")
        .replace("]", ")")
    )


def get_familiarity(group_id: int, user_id: int) -> str:
    """返回 'new' / 'familiar' / 'close' —— 用于关系称呼"""
    n = _interact_count.get((group_id, user_id), 0)
    if n >= CLOSE_THRESHOLD:
        return "close"
    if n >= FAMILIAR_THRESHOLD:
        return "familiar"
    return "new"


def build_relationship_hint(group_id: int, user_id: int, nick: str) -> str:
    """Describe familiarity without replaying the user's recent messages into the prompt."""
    safe_nick = _escape(nick)
    familiarity = get_familiarity(group_id, user_id)
    if familiarity == "close":
        return f"当前说话的人是 {safe_nick}，是群里老熟人，可以更随意一些。"
    if familiarity == "familiar":
        return f"当前说话的人是 {safe_nick}，之前聊过几次，可以稍微随意一些。"
    return f"当前说话的人是 {safe_nick}，还不熟，保持自然友好。"
