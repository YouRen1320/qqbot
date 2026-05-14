"""Deterministic, feature-aware menu pages; rendering never calls a model or reads user data."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .config import Settings
    from .news.config import NewsSettings
    from .profile_loader import BotProfile

MenuPage = Literal["home", "games", "tools", "privacy"]

_PAGE_COMMANDS: dict[str, MenuPage] = {
    "菜单": "home",
    "帮助": "home",
    "help": "home",
    "功能菜单": "home",
    "使用说明": "home",
    "菜单 首页": "home",
    "玩法菜单": "games",
    "游戏菜单": "games",
    "菜单 玩法": "games",
    "菜单 游戏": "games",
    "工具菜单": "tools",
    "菜单 工具": "tools",
    "隐私菜单": "privacy",
    "菜单 隐私": "privacy",
}
_CAPABILITY_QUESTIONS = frozenset(
    {
        "有什么功能",
        "有啥功能",
        "功能列表",
        "功能介绍",
        "你有什么功能",
        "你有啥功能",
        "你会什么",
        "你会啥",
        "你会些什么",
        "你会点什么",
        "会些什么",
        "会些啥",
        "会点什么",
        "都会什么",
        "你都会什么",
        "你能干什么",
        "你能干嘛",
        "能干什么",
        "能干嘛",
        "会干什么",
        "会干嘛",
        "怎么用你",
        "你怎么用",
    }
)
_MENU_REQUEST = re.compile(
    r"(?:(?:请|麻烦)?(?:给我|给个|发个|发一下|看看|看下|看一下|来个))?"
    r"\s*(?:你的)?(功能菜单|玩法菜单|游戏菜单|工具菜单|隐私菜单|菜单|使用说明|帮助)"
)
_TITLES = {"home": "功能菜单", "games": "玩法菜单", "tools": "工具菜单", "privacy": "隐私菜单"}
_COMMUNITY_TOOLS = frozenset({"群报", "活动", "投票", "资料库", "提醒", "表情包", "语音"})


def resolve_menu_page(text: str, at_me: bool = False, *, call_names: tuple[str, ...] = ()) -> MenuPage | None:
    """Only complete commands match ambient chat; addressed requests use a narrow grammar."""
    value = " ".join((text or "").strip().casefold().split())
    if value.startswith(("/", "／")):
        value = value[1:].strip()
    page = _PAGE_COMMANDS.get(value)
    if page is not None or not at_me or len(value) > 40:
        return page
    for name in sorted(call_names, key=len, reverse=True):
        if value.startswith(name.casefold()):
            value = value[len(name) :].lstrip(" ，,：:")
            break
    value = value.rstrip(" 。.!！?？~～")
    if value.startswith(("/", "／")):
        value = value[1:].strip()
    page = _PAGE_COMMANDS.get(value)
    if page is not None:
        return page
    if value in _CAPABILITY_QUESTIONS:
        return "home"
    match = _MENU_REQUEST.fullmatch(value)
    return _PAGE_COMMANDS.get(match.group(1)) if match else None


def _label(line: str) -> str:
    return line.removeprefix("- ").split("：", 1)[0]


def _community_pages(settings: Settings, lines: tuple[str, ...]) -> tuple[list[str], list[str]]:
    games: list[str] = []
    tools: list[str] = []
    if settings.community.features.enabled:
        # Existing helpers own feature gating. Future gameplay entries flow into
        # this menu without a second registry that can go stale after a release.
        for line in lines:
            label = _label(line)
            if label == "隐私中心":
                continue
            (tools if label in _COMMUNITY_TOOLS else games).append(line)
    # Keep the three released game entry points visible on the compact homepage;
    # the stable sort preserves the upstream order for every other feature.
    featured = {"今日老婆": 0, "今日老公": 1, "原神问答": 2}
    games.sort(key=lambda line: featured.get(_label(line), 3))
    return games, tools


def _tool_lines(settings: Settings, news: NewsSettings | None) -> list[str]:
    features = settings.features
    lines = ["- 问答聊天：@机器人后提问", "- 群统计：@机器人 + 水群榜 / 我的发言 / 今日群水量"]
    if features.vision:
        lines.append("- 看图：@机器人并附图，或回复图片提问")
    if features.image_generation:
        lines.append("- 生图：生图 / 画图 / 画一张 + 描述")
    if features.video:
        lines.append("- 视频：发送支持站点的链接，查看信息和摘要")
    if features.audio_input:
        lines.append("- 听语音：@机器人并发送语音，或回复语音请求转写")
    if features.tts:
        lines.append("- 语音回复：@机器人说“用语音说 + 内容”；“发个语音”重播上一条")
    if features.title_requests:
        lines.append("- 自助头衔：@机器人说“给我头衔 + 称号”")
    if features.gun_codes:
        lines.append("- 改枪码：枪名 + 改枪码 / 配装")
    if features.music:
        lines.append("- 点歌：点歌 歌名，发可直接播放的语音；「今日推荐」看网易云每日推荐；「点歌榜」看统计")
    if features.hotlists:
        lines.append("- 今日热榜：发送「热搜」看微博/知乎/B站热榜，每天早上定时推送")
    if features.bilibili:
        lines.append("- B站解析：发B站视频链接，自动回封面和数据")
    if features.weather:
        lines.append("- 天气：发送「天气 城市」或「城市天气」")
    if features.memory:
        lines.append("- 记住我：@机器人说“记住：内容”；“我的记忆”查看")
        if features.group_memory:
            lines.append("- 群共同记忆：“群的记忆”查看；管理员“群记：内容”记录")
    if features.text_moderation or features.image_moderation:
        lines.append("- 自动审核：由管理员配置群内审核规则")
    if features.group_tools:
        lines.append("- 群管理：管理操作需要相应权限")
        if "kick" in settings.group_tool_actions:
            lines.append("- 自助退群：“把我踢了”；60 秒内“确认踢我”才执行")
    if features.loomy_remote:
        lines.append("- Loomy：机器人管理员使用 /loomy + 问题")
    if news is not None and news.enabled:
        zone = "北京时间" if news.timezone == "Asia/Shanghai" else news.timezone
        lines.append(f"- AI 日报：每天 {news.hour:02d}:{news.minute:02d}（{zone}）自动推送新闻图片")
    return lines


def _game_details(settings: Settings, lines: list[str]) -> list[str]:
    expanded: list[str] = []
    for line in lines:
        label = _label(line)
        if label == "今日老婆":
            expanded.append("- 今日老婆 / 找老婆：每天抽一位女角色；同群当天结果不变")
        elif label == "今日老公":
            expanded.append("- 今日老公 / 找老公：每天抽一位男角色；同群当天结果不变")
        elif label == "原神问答":
            quiz = settings.community
            expanded.extend(
                (
                    "- 原神抢答 / 原神问答：发指令开局，群友都可参与",
                    f"  每局 {quiz.genshin_quiz_questions_per_game} 题，每题 {quiz.genshin_quiz_round_seconds} 秒",
                    f"  答题：答A / 答B / 答C / 答D；每题最先答对的人 +{quiz.genshin_quiz_score_per_correct} 分",
                    "  战绩：原神排行 / 原神成绩",
                    "  结束：原神问答 结束（发起人或管理员）",
                )
            )
        else:
            expanded.append(line)
    return expanded


def render_help_menu(
    page: MenuPage,
    *,
    settings: Settings,
    profile: BotProfile,
    community_lines: tuple[str, ...] = (),
    news: NewsSettings | None = None,
) -> str:
    """Build public instructions from configuration, never from group or member records."""
    games, community_tools = _community_pages(settings, community_lines)
    lines = [f"🐒 {profile.display_name} · {_TITLES[page]}"]
    if page == "home":
        lines.extend((profile.help_menu_intro, "", "🎮 玩法菜单 — 抽角色、群互动与小游戏"))
        if games:
            preview = " / ".join(_label(line) for line in games[:4])
            suffix = f" 等 {len(games)} 项" if len(games) > 4 else ""
            lines.append(f"  {preview}{suffix}")
        else:
            lines.append("  目前没有开启玩法，先来聊天吧")
        lines.extend(
            (
                "🧰 工具菜单 — 查看日常功能与使用方法",
                "🔒 隐私菜单 — 查看可用的隐私与清理选项",
                "",
                "试试：@机器人 + 一个问题",
                "发分类名打开详情；发“菜单”返回首页",
            )
        )
    elif page == "games":
        lines.append("")
        lines.extend(_game_details(settings, games) or ["目前没有开启玩法，先来聊天吧。"])
        lines.extend(("", "直接发送上面的指令即可；发“菜单”返回首页"))
    elif page == "tools":
        lines.append("")
        lines.extend(_tool_lines(settings, news))
        lines.extend(community_tools)
        lines.extend(("", "需要 @ 的功能已标明；发“菜单”返回首页"))
    else:
        features = settings.community.features
        lines.append("")
        if features.enabled and features.privacy_center:
            lines.extend(
                (
                    "- 隐私状态：查看自己的本群社区隐私设置",
                    "- 群报退出 / 群报加入：修改群报统计与引用意愿",
                    "- 名场面退出 / 名场面加入：修改消息收录意愿",
                    "- 统计退出 / 统计加入：修改公开个人社区统计意愿",
                    "- 角色卡关闭 / 角色卡开启：修改公开角色卡意愿",
                    "- 主动互动关闭 / 主动互动开启：修改主动互动意愿",
                    "- 导出我的社区数据：查看自己的社区记录",
                    "- 清除社区画像：清理自己的社区画像与玩法记录",
                )
            )
        if settings.features.memory:
            lines.append("- 我的记忆 / 忘掉我：@机器人查看或清理自己的长期记忆")
        if len(lines) == 2:
            lines.append("目前没有开启社区隐私中心或长期记忆。")
        else:
            lines.extend(("", "这些设置只作用于你自己；必要的安全管理记录不会一并删除"))
        lines.extend(("", "发“菜单”返回首页"))
    return "\n".join(lines)
