"""Deterministic parsing for the complete community feature set."""

from __future__ import annotations

import re

from .models import CommunityCommand
from .partner_themes import THEMES

_POLL_TYPES = {"单选": "single", "多选": "multiple", "排序": "ranked", "赞成反对": "yes_no", "是非": "yes_no"}
_MEME_TEMPLATES = {
    "字幕": "caption",
    "黑白": "grayscale",
    "新闻": "news",
    "结算": "game_result",
    "贴纸": "sticker",
    "九宫格": "nine_grid",
}


def _parse_poll(value: str) -> CommunityCommand | None:
    if value in {"投票", "投票 列表"}:
        return CommunityCommand("poll", "list")
    match = re.fullmatch(r"投票 (群报主题|下局游戏) (.+)", value)
    if match:
        parts = [part.strip() for part in match.group(2).split("|") if part.strip()]
        if len(parts) < 3:
            return CommunityCommand("poll", "invalid", {"reason": "请用“标题 | 选项1 | 选项2”格式"})
        return CommunityCommand(
            "poll",
            "create",
            {
                "title": parts[0],
                "options": parts[1:],
                "poll_type": "single",
                "action_type": (
                    "select_report_theme" if match.group(1) == "群报主题" else "select_next_game"
                ),
                "action_payload": {},
            },
        )
    match = re.fullmatch(r"投票 活动时间 (\d{1,12}) (.+)", value)
    if match:
        parts = [part.strip() for part in match.group(2).split("|") if part.strip()]
        if len(parts) < 3:
            return CommunityCommand("poll", "invalid", {"reason": "请用“标题 | 时间1 | 时间2”格式"})
        return CommunityCommand(
            "poll",
            "create",
            {
                "title": parts[0],
                "options": parts[1:],
                "poll_type": "single",
                "action_type": "select_event_time",
                "action_payload": {"event_id": int(match.group(1))},
            },
        )
    match = re.fullmatch(r"投票 创建(?: (单选|多选|排序|赞成反对|是非))? (.+)", value)
    if match:
        poll_type = _POLL_TYPES.get(match.group(1) or "单选", "single")
        parts = [part.strip() for part in match.group(2).split("|") if part.strip()]
        if len(parts) < (1 if poll_type == "yes_no" else 3):
            return CommunityCommand("poll", "invalid", {"reason": "请用“标题 | 选项1 | 选项2”格式"})
        title = parts[0]
        options: list[str] = []
        duration = 0
        min_voters = 1
        pass_ratio = None
        anonymous = True
        for part in parts[1:]:
            duration_match = re.fullmatch(r"时长\s*(\d{1,5})(?:分钟|分)?", part)
            min_match = re.fullmatch(r"最低\s*(\d{1,5})(?:人)?", part)
            ratio_match = re.fullmatch(r"通过\s*(\d{1,3})%", part)
            if duration_match:
                duration = int(duration_match.group(1))
            elif min_match:
                min_voters = int(min_match.group(1))
            elif ratio_match:
                pass_ratio = int(ratio_match.group(1)) / 100
            elif part == "公开名单":
                anonymous = False
            elif part != "匿名":
                options.append(part)
        return CommunityCommand(
            "poll",
            "create",
            {
                "title": title,
                "options": options,
                "poll_type": poll_type,
                "duration_minutes": duration,
                "min_voters": min_voters,
                "pass_ratio": pass_ratio,
                "anonymous_display": anonymous,
            },
        )
    match = re.fullmatch(r"投票 (开放|结束|取消) (\d{1,12})", value)
    if match:
        return CommunityCommand(
            "poll",
            {"开放": "open", "结束": "close", "取消": "cancel"}[match.group(1)],
            {"poll_id": int(match.group(2))},
        )
    match = re.fullmatch(r"投票 (?:选择 )?(\d{1,12}) ([A-Za-z](?:[,，+ ]+[A-Za-z])*)", value)
    if match:
        choices = re.findall(r"[A-Za-z]", match.group(2).upper())
        return CommunityCommand("poll", "vote", {"poll_id": int(match.group(1)), "choices": choices})
    match = re.fullmatch(r"投票 排序 (\d{1,12}) ([A-Za-z](?:\s*[>＞,， ]\s*[A-Za-z])+)", value)
    if match:
        ranking = re.findall(r"[A-Za-z]", match.group(2).upper())
        return CommunityCommand("poll", "vote_ranked", {"poll_id": int(match.group(1)), "ranking": ranking})
    match = re.fullmatch(r"投票 撤票 (\d{1,12})", value)
    if match:
        return CommunityCommand("poll", "unvote", {"poll_id": int(match.group(1))})
    match = re.fullmatch(r"投票 (\d{1,12})", value)
    if match:
        return CommunityCommand("poll", "detail", {"poll_id": int(match.group(1))})
    return None


def _parse_achievement(value: str) -> CommunityCommand | None:
    if value in {"成就", "我的成就", "成就 我的"}:
        return CommunityCommand("achievement", "mine")
    match = re.fullmatch(r"成就 (佩戴|装备) ([a-zA-Z0-9_.-]{2,64})", value)
    if match:
        return CommunityCommand("achievement", "equip", {"code": match.group(2)})
    if value in {"成就 取消佩戴", "成就 卸下"}:
        return CommunityCommand("achievement", "unequip")
    match = re.fullmatch(r"成就 查看 (\d{5,12})", value)
    if match:
        return CommunityCommand("achievement", "view", {"user_id": int(match.group(1))})
    match = re.fullmatch(r"成就 (确认答疑|新人帮助) (\d{5,12})", value)
    if match:
        return CommunityCommand(
            "achievement",
            "confirm_helpful" if match.group(1) == "确认答疑" else "confirm_newcomer",
            {"user_id": int(match.group(2))},
        )
    return None


def _parse_pet(value: str) -> CommunityCommand | None:
    if value in {"小火猴状态", "小火猴 状态", "群宠", "群宠 状态"}:
        return CommunityCommand("pet", "status")
    if value in {"喂小火猴", "小火猴 喂食", "群宠 喂食"}:
        return CommunityCommand("pet", "feed")
    if value in {"陪小火猴玩", "小火猴 玩", "群宠 玩"}:
        return CommunityCommand("pet", "play")
    if value in {"小火猴 赛季", "群宠 赛季"}:
        return CommunityCommand("pet", "season_status")
    match = re.fullmatch(r"(?:小火猴|群宠) 赛季 创建 (.{1,80}?)(?: (\d{1,3})天)?", value)
    if match:
        return CommunityCommand(
            "pet",
            "season_create",
            {"name": match.group(1).strip(), "days": int(match.group(2) or 0)},
        )
    if value in {"小火猴 赛季 列表", "群宠 赛季 列表"}:
        return CommunityCommand("pet", "season_list")
    match = re.fullmatch(r"(?:小火猴|群宠) 赛季 (开始|结束|取消) (\d{1,12})", value)
    if match:
        return CommunityCommand(
            "pet",
            {"开始": "season_start", "结束": "season_end", "取消": "season_cancel"}[match.group(1)],
            {"season_id": int(match.group(2))},
        )
    match = re.fullmatch(r"(?:小火猴|群宠) 剧情投票 (.+)", value)
    if match:
        parts = [part.strip() for part in match.group(1).split("|") if part.strip()]
        if len(parts) < 3:
            return CommunityCommand("pet", "invalid", {"reason": "请用“标题 | 选项1 | 选项2”格式"})
        return CommunityCommand("pet", "story_poll", {"title": parts[0], "options": parts[1:]})
    return None


def _parse_knowledge(value: str) -> CommunityCommand | None:
    if value.startswith("收进资料库") or value.startswith("收录资料"):
        tags = re.findall(r"#([^#\s]{1,30})", value)
        title_match = re.search(r"标题[:：]\s*(.{1,80})", value)
        return CommunityCommand(
            "knowledge",
            "collect",
            {"tags": tags, "title": title_match.group(1).strip() if title_match else ""},
            requires_reply_target=True,
        )
    if value in {"资料", "资料 列表", "资料库", "资料库 列表"}:
        return CommunityCommand("knowledge", "list")
    match = re.fullmatch(r"(?:资料|资料库) 搜索 (.{2,200})", value)
    if match:
        return CommunityCommand("knowledge", "search", {"query": match.group(1).strip()})
    match = re.fullmatch(r"(?:资料|资料库) (\d{1,12})", value)
    if match:
        return CommunityCommand("knowledge", "detail", {"item_id": int(match.group(1))})
    match = re.fullmatch(r"(?:资料|资料库) 删除 (\d{1,12})", value)
    if match:
        return CommunityCommand("knowledge", "remove", {"item_id": int(match.group(1))})
    match = re.fullmatch(r"(?:资料|资料库) 标签 (\d{1,12}) (.{1,200})", value)
    if match:
        tags = [part.strip().lstrip("#") for part in re.split(r"[,，\s]+", match.group(2)) if part.strip()]
        return CommunityCommand("knowledge", "tags", {"item_id": int(match.group(1)), "tags": tags})
    return None


def _parse_capsule(value: str) -> CommunityCommand | None:
    if value in {"提醒", "提醒 列表", "时间胶囊", "时间胶囊 列表"}:
        return CommunityCommand("capsule", "list")
    match = re.fullmatch(r"(?:提醒|时间胶囊) 取消 (\d{1,12})", value)
    if match:
        return CommunityCommand("capsule", "cancel", {"capsule_id": int(match.group(1))})

    time_patterns = (
        r"(?:\d{1,5}|[一二两三四五六七八九十百]+)(?:分钟|小时|天|周|个月|月|年)后",
        r"(?:下)?周[一二三四五六日天]\s*\d{1,2}:\d{2}",
        r"(?:今天|明天|后天)\s*\d{1,2}:\d{2}",
        r"(?:\d{4}-)?\d{1,2}-\d{1,2}\s+\d{1,2}:\d{2}",
        r"明年今天",
    )
    time_expression = "(?:" + "|".join(time_patterns) + ")"
    match = re.fullmatch(rf"(全群提醒|提醒|时间胶囊)\s+({time_expression})\s+(.{{1,1000}})", value)
    if match:
        return CommunityCommand(
            "capsule",
            "create",
            {
                "target_type": "group" if match.group(1) == "全群提醒" else "user",
                "time_text": match.group(2).strip(),
                "content": match.group(3).strip(),
            },
        )

    match = re.fullmatch(rf"({time_expression})提醒我(.{{1,1000}})", value)
    if match:
        return CommunityCommand(
            "capsule",
            "create",
            {
                "target_type": "user",
                "time_text": match.group(1).strip(),
                "content": match.group(2).strip(),
            },
            confidence=0.98,
        )
    return None


def _parse_game(value: str) -> CommunityCommand | None:
    if value in {"游戏", "游戏 状态", "小游戏", "小游戏 状态"}:
        return CommunityCommand("game", "status")
    if value in {"游戏 猜谁说的", "猜谁说的", "小游戏 猜谁说的"}:
        return CommunityCommand("game", "quote_create")
    match = re.fullmatch(r"(?:猜|回答)\s*([ABCDabcd])", value)
    if match:
        return CommunityCommand("game", "quote_answer", {"answer": match.group(1).upper()})
    match = re.fullmatch(r"(?:游戏|小游戏) 故事接龙(?: (.{1,80}))?", value)
    if match:
        return CommunityCommand("game", "story_create", {"title": (match.group(1) or "群聊故事接龙").strip()})
    match = re.fullmatch(r"接龙 (.{1,200})", value)
    if match:
        return CommunityCommand("game", "story_line", {"text": match.group(1).strip()})
    if value in {"游戏 结束", "小游戏 结束"}:
        return CommunityCommand("game", "finish")
    if value in {"游戏 取消", "小游戏 取消"}:
        return CommunityCommand("game", "cancel")
    if value in {"游戏 故事总结", "小游戏 故事总结"}:
        return CommunityCommand("game", "story_summary")
    if value in {"游戏 故事封面", "小游戏 故事封面"}:
        return CommunityCommand("game", "story_cover")
    return None


_ENCOUNTER_RE = re.compile(r"邂逅\s*(图书馆|咖啡厅|冒险者公会)")


def _parse_encounters(value: str) -> CommunityCommand | None:
    if value == "角色邂逅":
        return CommunityCommand("encounters", "menu")
    match = _ENCOUNTER_RE.fullmatch(value)
    if match:
        return CommunityCommand("encounters", "encounter", {"location": match.group(1)})
    return None


def _parse_collection(value: str) -> CommunityCommand | None:
    if value == "我的收藏":
        return CommunityCommand("collection", "mine")
    if value == "收藏榜":
        return CommunityCommand("collection", "ranking")
    return None


_FATE_ANSWER_RE = re.compile(r"命定(?:测试)?\s*([ABCDabcd]{4})")


def _parse_fate_test(value: str) -> CommunityCommand | None:
    if value == "命定测试":
        return CommunityCommand("fate_test", "questions")
    match = _FATE_ANSWER_RE.fullmatch(value)
    if match:
        return CommunityCommand("fate_test", "match", {"answers": match.group(1).upper()})
    return None


def _parse_birthdays(value: str) -> CommunityCommand | None:
    if value == "今日生日":
        return CommunityCommand("birthdays", "today")
    return None


def _parse_popularity_cup(value: str) -> CommunityCommand | None:
    if value == "人气杯":
        return CommunityCommand("popularity_cup", "menu")
    if value == "人气杯 开始":
        return CommunityCommand("popularity_cup", "start")
    if value == "人气杯 结果":
        return CommunityCommand("popularity_cup", "results")
    if value == "人气杯 结束":
        return CommunityCommand("popularity_cup", "finish")
    match = re.fullmatch(r"人气杯 投\s+(.{1,40})", value)
    if match:
        return CommunityCommand("popularity_cup", "vote", {"name": match.group(1).strip()})
    return None


def _parse_affinity(value: str) -> CommunityCommand | None:
    if value == "好感度":
        return CommunityCommand("affinity", "overview")
    if value == "角色委托":
        return CommunityCommand("affinity", "delegate")
    match = re.fullmatch(r"好感度\s+(.{1,40})", value)
    if match:
        return CommunityCommand("affinity", "detail", {"name": match.group(1).strip()})
    match = re.fullmatch(r"送礼\s+(.{1,40})", value)
    if match:
        return CommunityCommand("affinity", "gift", {"name": match.group(1).strip()})
    return None


def _parse_quote_quiz(value: str) -> CommunityCommand | None:
    if value == "台词猜角色":
        return CommunityCommand("genshin_quiz", "start", {"game": "quote"})
    return None


def _parse_emoji_quiz(value: str) -> CommunityCommand | None:
    if value == "表情猜角色":
        return CommunityCommand("genshin_quiz", "start", {"game": "emoji"})
    return None


def _parse_meme(value: str) -> CommunityCommand | None:
    match = re.fullmatch(r"(?:做成表情包|表情包)(?: (字幕|黑白|新闻|结算|贴纸|九宫格))?(?: (.*))?", value)
    if not match:
        return None
    remainder = (match.group(2) or "").strip()
    top_match = re.search(r"(?:上|顶部)[:：]\s*(.*?)(?=\s+(?:下|底部)[:：]|$)", remainder)
    bottom_match = re.search(r"(?:下|底部)[:：]\s*(.*)$", remainder)
    sticker_match = re.search(r"贴纸[:：]\s*([^\s]{1,4})", remainder)
    return CommunityCommand(
        "meme",
        "create",
        {
            "template": _MEME_TEMPLATES.get(match.group(1) or "字幕", "caption"),
            "top_text": top_match.group(1).strip() if top_match else "",
            "bottom_text": bottom_match.group(1).strip() if bottom_match else remainder,
            "sticker": sticker_match.group(1) if sticker_match else "典",
        },
        requires_reply_target=True,
    )


def _parse_voice(value: str) -> CommunityCommand | None:
    if re.fullmatch(r"(?:发|来)(?:个|一条|条)?语音(?:听听|试试)?", value):
        return CommunityCommand(
            "voice",
            "speak",
            {"text": "小火猴在，语音功能正常。", "character": ""},
        )
    match = re.fullmatch(r"(?:用|发)(?:个|一条|条)?语音(?:说|念) (.{1,1000})", value)
    if match:
        return CommunityCommand(
            "voice",
            "speak",
            {"text": match.group(1).strip(), "character": ""},
        )
    match = re.fullmatch(r"念一下 (.{1,1000})", value)
    if match:
        return CommunityCommand("voice", "speak", {"text": match.group(1).strip(), "character": ""})
    match = re.fullmatch(r"语音(?: ([^\s]{1,40}))? (.{1,1000})", value)
    if match:
        return CommunityCommand(
            "voice",
            "speak",
            {"character": (match.group(1) or "").strip(), "text": match.group(2).strip()},
        )
    return None


def _parse_waifu(value: str) -> CommunityCommand | None:
    # Exact fullmatch only: “找老婆” appears in ordinary chat inside longer sentences.
    if value in {"今日老婆", "找老婆"}:
        return CommunityCommand("waifu", "draw")
    for theme in THEMES:
        if value == f"{theme}老婆":
            return CommunityCommand("waifu", "draw", {"theme": theme})
    return None


def _parse_husbando(value: str) -> CommunityCommand | None:
    # Exact fullmatch only: mirrors the waifu trigger discipline.
    if value in {"今日老公", "找老公"}:
        return CommunityCommand("husbando", "draw")
    for theme in THEMES:
        if value == f"{theme}老公":
            return CommunityCommand("husbando", "draw", {"theme": theme})
    return None


def _parse_genshin_quiz(value: str) -> CommunityCommand | None:
    if value in {"原神抢答", "原神问答"}:
        return CommunityCommand("genshin_quiz", "start")
    if value in {"原神抢答 剧透", "原神问答 剧透"}:
        return CommunityCommand("genshin_quiz", "start", {"spoiler": True})
    if value in {"原神问答 结束", "原神抢答 结束"}:
        return CommunityCommand("genshin_quiz", "finish")
    if value in {"原神排行", "原神问答 排行"}:
        return CommunityCommand("genshin_quiz", "ranking")
    if value in {"原神成绩", "原神问答 成绩"}:
        return CommunityCommand("genshin_quiz", "score")
    match = re.fullmatch(r"答\s*([ABCDabcd])", value)
    if match:
        return CommunityCommand("genshin_quiz", "answer", {"choice": match.group(1).upper()})
    return None


def _parse_genshin_account(value: str) -> CommunityCommand | None:
    actions = {
        "原神帮助": "help", "原神绑定状态": "status", "原神验证": "help",
        "我的原神": "profile", "原神刷新": "refresh", "原神解绑": "unbind",
    }
    if value in actions:
        return CommunityCommand("genshin_account", actions[value])
    if value == "原神绑定":
        return CommunityCommand("genshin_account", "help")
    if value.startswith("原神绑定 "):
        return CommunityCommand("genshin_account", "bind", {"uid": value[len("原神绑定 "):].strip()})
    match = re.fullmatch(r"原神面板 (.{1,40})", value)
    if match:
        return CommunityCommand("genshin_account", "panel", {"character_name": match.group(1).strip()})
    if value == "原神面板":
        return CommunityCommand("genshin_account", "help")
    return None


def parse_extended_command(value: str) -> CommunityCommand | None:
    for parser in (
        _parse_poll,
        _parse_achievement,
        _parse_pet,
        _parse_knowledge,
        _parse_capsule,
        _parse_game,
        _parse_waifu,
        _parse_husbando,
        _parse_encounters,
        _parse_collection,
        _parse_affinity,
        _parse_popularity_cup,
        _parse_quote_quiz,
        _parse_emoji_quiz,
        _parse_genshin_quiz,
        _parse_genshin_account,
        _parse_fate_test,
        _parse_birthdays,
        _parse_meme,
        _parse_voice,
    ):
        command = parser(value)
        if command is not None:
            return command
    return None


EXTENDED_PREFIXES = (
    "投票",
    "成就",
    "我的成就",
    "小火猴状态",
    "小火猴 ",
    "群宠",
    "资料",
    "资料库",
    "收进资料库",
    "收录资料",
    "提醒",
    "全群提醒",
    "时间胶囊",
    "游戏",
    "小游戏",
    "猜谁说的",
    "接龙",
    "台词猜角色",
    "表情猜角色",
    "好感度",
    "人气杯",
    "角色委托",
    "送礼 ",
    "角色邂逅",
    "邂逅 ",
    "我的收藏",
    "收藏榜",
    "今日生日",
    "今日老婆",
    "找老婆",
    "今日老公",
    "找老公",
    *(f"{theme}老婆" for theme in THEMES),
    *(f"{theme}老公" for theme in THEMES),
    "命定测试",
    "原神抢答",
    "原神问答",
    "原神成绩",
    "原神排行",
    "原神绑定",
    "原神验证",
    "我的原神",
    "原神面板",
    "原神刷新",
    "原神解绑",
    "原神帮助",
    "表情包",
    "做成表情包",
    "念一下",
    "语音",
    "发个语音",
    "发条语音",
    "发一条语音",
    "来个语音",
    "来条语音",
    "来一条语音",
    "用语音",
)
