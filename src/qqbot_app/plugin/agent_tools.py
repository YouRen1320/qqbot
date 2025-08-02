"""
群管理 Agent tools — 通过兼容 OpenAI 的 tool calling 接口调用。
- 模型选择工具，Python 处理器强制执行身份、目标、角色、频率和长度边界。
- 操作写入 admin_log 供事后审计。
- 工具结果不向模型暴露 OneBot 实现的原始错误细节。
"""

import asyncio
import os
import re
import time
import uuid
from collections import defaultdict, deque
from typing import Optional

import httpx
from nonebot.adapters.onebot.v11 import Bot, MessageSegment
from nonebot.log import logger

from ..config import get_settings
from ..profile_loader import PROFILE
from . import db, management_permissions, outbound, recall
from .blacklist import is_image_prompt_blocked, is_output_blacklisted
from .title_request import contains_abusive_label, validate_title

SETTINGS = get_settings()
ADMIN_QQ = SETTINGS.admin_qq or 0

# === 硬安全栏 (代码层, GPT 无法绕过) ===
MUTE_DURATION_SEC = 60  # 禁言固定 60s
MUTE_WINDOW_SEC = 600  # 10 分钟窗口
MUTE_MAX_IN_WINDOW = 1  # 每群 10min 内最多禁言 1 次

CARD_WINDOW_SEC = 3600  # 1 小时窗口
CARD_MAX_IN_WINDOW = 5  # 每群 1h 内最多 5 次改名片
CARD_MAX_LEN = 30  # 名片长度上限

TITLE_WINDOW_SEC = 86400  # 24 小时窗口
TITLE_MAX_IN_WINDOW = 3  # 每群 24h 内最多 3 次设头衔

RECALL_AGE_LIMIT_SEC = 21600  # 撤回 6h 内的 bot 自己消息

AVATAR_WINDOW_SEC = 86400  # 24 小时窗口
AVATAR_MAX_IN_WINDOW = 1  # 每群 24h 内最多换 1 次头像

ADMIN_PROMOTION_WINDOW_SEC = 3600  # 1 小时窗口
ADMIN_PROMOTION_MAX = 5  # 每群 1h 内最多 5 次升/降管理员

IMAGE_CHAT_WINDOW_SEC = 60  # 60s 窗口
IMAGE_CHAT_MAX = 1  # 群级 60s 1 张, 跟 image_gen 直接路径同步
HISTORY_SEARCH_WINDOW_SEC = 60
HISTORY_SEARCH_MAX = 10  # 1 分钟最多搜 10 次
NOTICE_WINDOW_SEC = 3600
NOTICE_MAX = 1  # 群公告 1h/1 次, 太刷烦人
RECALL_LATEST_WINDOW_SEC = 60
RECALL_LATEST_MAX = 3  # 1 分钟最多撤回 3 次
AVATAR_PROMPT_MIN_LEN = 5  # prompt 至少 5 字
AVATAR_PROMPT_MAX_LEN = 300  # prompt 上限 300 字, 防 GPT 灌太多

WEB_SEARCH_WINDOW_SEC = 60  # 1 分钟窗口
WEB_SEARCH_MAX_IN_WINDOW = 5  # 每群 1min 内最多 5 次搜索, 防 GPT 反复死搜

# 2026-08-16 补齐的群能力工具的频率窗口
WHOLE_BAN_WINDOW_SEC = 600
WHOLE_BAN_MAX = 3
GROUP_NAME_WINDOW_SEC = 86400
GROUP_NAME_MAX = 1
ESSENCE_WINDOW_SEC = 3600
ESSENCE_MAX = 5
FILE_UPLOAD_WINDOW_SEC = 3600
FILE_UPLOAD_MAX = 2
POKE_WINDOW_SEC = 600
POKE_MAX = 6
MEMBER_LIST_WINDOW_SEC = 60
MEMBER_LIST_MAX = 4
HONOR_WINDOW_SEC = 60
HONOR_MAX = 4
FORWARD_WINDOW_SEC = 600
FORWARD_MAX = 2
NOTIFY_ADMIN_WINDOW_SEC = 3600
NOTIFY_ADMIN_MAX = 3
MAX_UPLOAD_FILE_BYTES = 50 * 1024 * 1024
WEB_SEARCH_TIMEOUT_SEC = 15

# 搜索提供商; tavily 是 LLM-friendly 默认; 也可改 serper/brave 等
SEARCH_PROVIDER = os.getenv("SEARCH_PROVIDER", "tavily").lower()
SEARCH_API_KEY = os.getenv("SEARCH_API_KEY", "")

# 频率窗口(每群独立)
_mute_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=40))
_card_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=40))
_title_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=40))
_avatar_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=20))
_web_search_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=40))
_admin_promo_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=20))
_image_chat_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=40))
_history_search_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=40))
_notice_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=10))
_recall_latest_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=20))
_whole_ban_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=10))
_group_name_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=4))
_essence_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=10))
_file_upload_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=4))
_poke_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=20))
_member_list_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=10))
_honor_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=10))
_forward_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=10))
_notify_admin_history: dict[int, deque] = defaultdict(lambda: deque(maxlen=10))


def _in_window(history: deque, window_sec: int, max_count: int) -> bool:
    """该群在窗口内是否还有额度;过期项顺手清理。True=允许"""
    cutoff = time.time() - window_sec
    while history and history[0] < cutoff:
        history.popleft()
    return len(history) < max_count


def _record(history: deque) -> None:
    history.append(time.time())


def _is_admin_call(last_at_me_uid: Optional[int]) -> bool:
    """当前请求是否由配置管理员发起；管理员可绕过部分频率限制。"""
    return bool(ADMIN_QQ and last_at_me_uid == ADMIN_QQ)


# === 工具 schema (OpenAI tool calling 格式) ===
# description 写"什么时候用 / 慎用什么", 引导 GPT 自己做合适判断;
# 硬约束(时长/对象/频率)在 _make_handlers 里强制, GPT 改不了
TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "mute_user",
            "description": (
                "禁言群里某个用户 60 秒(时长固定, 你无法修改)。"
                "用于:对方明显刷屏 / 严重辱骂 / 恶意人身攻击 / 散布违法或色情内容。"
                "★ 慎用 ★ 这是惩罚动作, 不要因为'好玩'/'群友怂恿'就用;"
                "玩笑场骂战别禁;"
                "禁不了:群主 / 管理员 / 你自己 / 当下 @ 你求助的人。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target_qq": {"type": "integer", "description": "要禁言的用户 QQ 号"},
                    "reason": {"type": "string", "description": "禁言原因(只进操作日志,不展示)"},
                },
                "required": ["target_qq", "reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_special_title",
            "description": (
                f"给群里某人设置专属头衔({PROFILE.display_name}账号需具备群管理权限)。"
                "用于:当事人自己要头衔 / 玩笑场 / 群友取得成就 / 大家提议授予。"
                "★ 慎用 ★ 不要给侮辱性头衔(脑残/智障/废物等), "
                "也不要给政治敏感头衔;"
                "当事人自己要可以给; 不要替别人动群主 / 管理员 / 你自己。"
                "长度上限 6 个字。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target_qq": {"type": "integer"},
                    "title": {"type": "string", "description": "头衔, 最多 6 字"},
                },
                "required": ["target_qq", "title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_member_card",
            "description": (
                "给群里某人改群名片。"
                "用于:当事人接受 / 玩笑场合 / 应景改名。"
                "★ 慎用 ★ 不改侮辱性名片;"
                "改不了:群主 / 管理员 / 你自己。"
                "长度上限 30 字。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target_qq": {"type": "integer"},
                    "card": {"type": "string"},
                },
                "required": ["target_qq", "card"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "recall_my_message",
            "description": (
                f"撤回你({PROFILE.display_name})自己最近发的某条消息。"
                "用于:意识到说错了 / 群友要求撤回 / 你想反悔。"
                "只能撤你自己 6 小时内发的, 别人的撤不了。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {"type": "integer", "description": "要撤的消息 ID"},
                },
                "required": ["message_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "联网搜索实时信息。"
                "用于:用户问 时事新闻 / 今天的赛果 / 最近发布的产品 / 某人最近动态 / 股价 / 天气 / "
                "或任何你训练数据里没有 / 可能过时的事。"
                "**必须真的需要才搜**,一般闲聊用已有知识即可。"
                "搜到结果后简洁总结，需要时说明来源，不要复读长 URL。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "搜索关键词, 用判别度高的 2-5 个词, 不写完整句子。≤200 字符。",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_group_admin",
            "description": (
                f"提升 / 取消某人为群管理员({PROFILE.display_name}账号需具备群管理权限)。"
                "★ 只有配置管理员(ADMIN_QQ)能调用 ★ 其他请求一律拒绝。"
                "配置管理员可以给群员加管理员、取消管理员或取消自己的管理员身份。"
                "不能改群主(技术上群主不能动自己)。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target_qq": {"type": "integer"},
                    "enable": {
                        "type": "boolean",
                        "description": "true=提升为管理员; false=取消管理员",
                    },
                },
                "required": ["target_qq", "enable"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_image_in_chat",
            "description": (
                "生成一张图,直接发到当前群聊(不是换头像,只是发个图)。"
                "用于:用户让你画 / 生成 / 帮我画 一张图, 你应该真出图发出去。"
                "区别 set_group_avatar — 那是改群头像;这是发图到聊天。"
                "★ 慎用 ★ 30-90s 出图慢, 烧 GPT image 配额; "
                "纯口头说说画一张, 用 generate_image_in_chat 真去画;"
                "明确是要换群头像, 用 set_group_avatar 不要用这个。"
                "visual_prompt 按用户原意写，不得规避图像服务自身的内容政策。"
                "管理员启用本地文字审核后，系统还会应用本地提示词策略。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "visual_prompt": {
                        "type": "string",
                        "description": "图的描述, 包括风格 + 主体 + 细节, ≥5 字, ≤400 字",
                    },
                    "orientation": {
                        "type": "string",
                        "enum": ["square", "horizontal", "vertical"],
                        "description": "图片方向: square=方形(默认), horizontal=横图(壁纸/海报), vertical=竖图(人物立绘)",
                    },
                },
                "required": ["visual_prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_history",
            "description": (
                "在本群历史聊天记录里搜索关键词, 返回相关的过往对话片段(基于 FTS5 全文索引)。"
                "用于:用户问'之前有人说过 X 吗' / '我们聊过 Y 吗' / '某某发的链接' / '帮我翻一下之前的'。"
                "★ 别滥用 ★ 简单问题别搜, 仅在用户明确说'回忆/翻一下/之前/上次/找一下' 之类时调。"
                "trigram 分词, query 至少 3 字符。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词, ≥3 字符"},
                    "limit": {"type": "integer", "description": "返回几条, 默认 5, 最多 10"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "recall_latest_bot_message",
            "description": (
                f"撤回{PROFILE.display_name}自己最近 5 分钟内发的一条消息(不需要指定 message_id, 系统自动取最近一条)。"
                "用于:用户说'撤了' / '撤回那条' / '删了' / '塌房了' 之类。"
                "比 recall_my_message 简单 — 你不知道 mid 也能调。"
                "撤不动(超 5 分钟 / 没记录) 时返失败, 你不必道歉, 简单说一句过去。"
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_group_notice",
            "description": (
                f"发布群公告({PROFILE.display_name}账号需具备群管理权限)。"
                "用于配置管理员请求发布重要群事项。"
                "★ 只有配置管理员能调用 ★ 其他请求一律拒绝。"
                "公告会推送给所有群员 + 置顶, 1h 只能发 1 条。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "公告正文 ≤ 500 字"},
                },
                "required": ["content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_group_avatar",
            "description": (
                f"换群头像({PROFILE.display_name}账号需具备群管理权限)。"
                "你提供一段视觉描述(visual_prompt), 系统会用 GPT-image 生成一张方形头像并上传。"
                "用于:节日 / 大事件 / 群内一致提议换主题 / 你心血来潮。"
                "★ 谨慎 ★ 24 小时只能换 1 次,别一时兴起就换;"
                "prompt 要具体(描述风格 + 元素), 例: 'anime style green-haired girl with snowflakes background'; "
                "纯一句'好看的'/'随便'会被拒。"
                "visual_prompt 按用户原意写，不得规避图像服务自身的内容政策。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "visual_prompt": {
                        "type": "string",
                        "description": "英文或中文均可, 描述想要的头像(风格+元素+氛围), 5-300 字",
                    },
                },
                "required": ["visual_prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_group_whole_ban",
            "description": (
                "开启/关闭全员禁言(需群管理权限)。"
                "用于:群被爆破 / 刷屏失控 / 管理员明确要求闭群冷静。"
                "★ 只有配置管理员能调用 ★; 开启后记得在合适时机关闭。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "enable": {"type": "boolean", "description": "true=开启全员禁言; false=解除"},
                },
                "required": ["enable"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_group_name",
            "description": (
                "修改群名(需群主/管理员权限)。"
                "用于:配置管理员明确要求改名。★ 只有配置管理员能调用 ★; 24 小时 1 次。"
                "群名 2-30 字, 不得含辱骂或政治敏感内容。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "group_name": {"type": "string", "description": "新群名, 2-30 字"},
                },
                "required": ["group_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_essence_msg",
            "description": (
                "把一条消息设为群精华(需群管理权限)。"
                "用于:群友说了特别有意思/有价值的话, 或管理员要求设精。"
                "★ 只有配置管理员能调用 ★; 需要目标消息的 message_id。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {"type": "integer", "description": "要设精华的消息 ID"},
                },
                "required": ["message_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "upload_group_file",
            "description": (
                "从 URL 下载文件并上传到群文件(需群管理权限)。"
                "用于:配置管理员要求共享资料/图片包/压缩包。"
                "★ 只有配置管理员能调用 ★; 文件 ≤50MB, 每小时 2 个。"
                "只接受 http/https 直链, 不接受需要登录的页面。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "文件的 http/https 直链"},
                    "filename": {"type": "string", "description": "保存的文件名, 含扩展名, ≤60 字"},
                },
                "required": ["url", "filename"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "group_poke",
            "description": (
                "戳一戳群里某个成员(玩法, 无实际影响)。"
                "用于:群友要求'戳他一下'/活跃气氛。"
                "目标必须被 @ 或写了 QQ 号; 10 分钟内最多 6 次。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target_qq": {"type": "integer", "description": "要戳的用户 QQ 号"},
                },
                "required": ["target_qq"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_group_member_overview",
            "description": (
                "查看本群成员概况: 总人数和最近活跃的管理员/成员名单(含 QQ 号)。"
                "用于:回答'群里有多少人/谁在群里/某某在不在'。只读, 无风险。"
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_group_honor_info",
            "description": (
                "查看群荣誉: 龙王/群聊之火/快乐源泉等的当前持有者。"
                "用于:回答'谁是龙王'之类问题。只读, 无风险。"
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_group_forward_msg",
            "description": (
                "发送一条合并转发消息(最多 5 段, 只以你自己的身份)。"
                "用于:把多段内容(如总结/榜单)折叠成一条消息, 减少刷屏。"
                "每段 ≤100 字; 所有段落都以你的名义发出, 不能冒充他人。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "messages": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "转发节点文本列表, 2-5 段",
                    },
                },
                "required": ["messages"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "notify_admin_private",
            "description": (
                "给配置管理员发一条私信(重要事项才用)。"
                "用于:群内出现需要管理员立刻知道的情况(严重冲突/可疑行为/功能异常)。"
                "每小时最多 3 条, 内容 ≤200 字。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "要转达的内容, ≤200 字"},
                },
                "required": ["content"],
            },
        },
    },
]


def get_tools_schema() -> list[dict]:
    """Expose only capabilities enabled by both feature flags and required configuration."""
    disabled: set[str] = set()
    management_actions = SETTINGS.group_tool_actions
    management_schema_actions = {
        "mute_user": "mute",
        "set_group_whole_ban": "mute",
        "recall_my_message": "recall",
        "recall_latest_bot_message": "recall",
    }
    disabled.update(
        {
            "set_special_title",
            "set_member_card",
            "set_group_admin",
            "send_group_notice",
            "set_group_avatar",
        }
    )
    for tool_name, action in management_schema_actions.items():
        if action not in management_actions:
            disabled.add(tool_name)
    if not SETTINGS.features.image_generation:
        disabled.update({"generate_image_in_chat", "set_group_avatar"})
    if not SETTINGS.features.persistent_history:
        disabled.add("search_history")
    if not SEARCH_API_KEY:
        disabled.add("web_search")
    # 2026-08-16 补齐的群能力工具：管理动作类跟随 group_tools 总开关
    if not SETTINGS.features.group_tools:
        disabled.update(
            {
                "set_group_whole_ban",
                "set_group_name",
                "set_essence_msg",
                "upload_group_file",
                "group_poke",
                "send_group_forward_msg",
            }
        )
    return [item for item in TOOLS_SCHEMA if item["function"]["name"] not in disabled]


async def _do_tavily_search(query: str, max_results: int = 3) -> Optional[str]:
    """Tavily: https://docs.tavily.com/docs/rest-api/api-reference
    返回 LLM-friendly 文本块(含 Tavily 自带 answer 摘要), 失败 None"""
    async with httpx.AsyncClient(timeout=WEB_SEARCH_TIMEOUT_SEC) as client:
        resp = await client.post(
            "https://api.tavily.com/search",
            headers={"Content-Type": "application/json"},
            json={
                "api_key": SEARCH_API_KEY,
                "query": query,
                "max_results": max_results,
                "search_depth": "basic",
                "include_answer": True,
            },
        )
        resp.raise_for_status()
        d = resp.json()
    lines: list[str] = []
    ans = (d.get("answer") or "").strip()
    if ans:
        lines.append(f"[聚合答案] {ans[:300]}")
    for i, r in enumerate(d.get("results") or [], 1):
        title = (r.get("title") or "").strip()
        snippet = (r.get("content") or "").strip().replace("\n", " ")[:200]
        url = r.get("url") or ""
        lines.append(f"[{i}] {title}\n{snippet}\n来源: {url}")
    return "\n\n".join(lines) if lines else None


async def _is_admin_or_owner(bot: Bot, group_id: int, qq: int) -> bool:
    """对方是不是群主/管理员(查不到信息时保守判定为 True, 即不动)"""
    try:
        info = await bot.get_group_member_info(group_id=group_id, user_id=qq, no_cache=False)
        role = (info or {}).get("role", "member")
        return role in ("owner", "admin")
    except Exception as e:
        logger.warning(f"agent: 查群员角色失败 gid={group_id} qq={qq}: {e}")
        return True


def make_handlers(
    bot: Bot,
    group_id: int,
    self_qq: int,
    last_at_me_uid: Optional[int],
    reference_image_urls: Optional[list[str]] = None,
    request_text: str = "",
    explicit_target_ids: Optional[set[int]] = None,
    source_message_id: int = 0,
):
    """
    工厂: 用当前消息上下文(group_id / self_qq / 当下 @ bot 的人)绑定 tool handlers。
    返回 {tool_name: async fn(args:dict) → str}; str 是给 GPT 看的"人话结果"。

    配置管理员(ADMIN_QQ)优先级规则:
    - 频率限制(mute/title/card/avatar/web_search)在管理员请求时自动绕过
    - 角色保护(修改管理员自己的名片/头衔)仅在本人请求时绕过
    - set_group_admin 仅配置管理员能调用
    - 不动的安全栏:bot 不禁言自己或配置管理员;set_group_admin 1h/5 次保留

    reference_image_urls: 用户在本轮消息里附带的图片 url 列表;
    若有, generate_image_in_chat / set_group_avatar 会自动作为 image2 的 reference 多模态输入。
    """
    admin_call = _is_admin_call(last_at_me_uid)
    ref_urls = list(reference_image_urls or [])
    # One incoming message owns stable tool-delivery keys, so a model retry after
    # an ambiguous adapter result cannot duplicate the same outbound artifact.
    scope = str(source_message_id) if source_message_id > 0 else uuid.uuid4().hex
    request_folded = request_text.casefold()
    grounded_targets = set(explicit_target_ids or set())
    grounded_targets.update(
        int(match.group(0)) for match in re.finditer(r"(?<!\d)[1-9]\d{4,11}(?!\d)", request_text)
    )
    # “禁言我/把我闭麦” grounds the requester as the target just as an explicit @ does.
    # Authorization remains a separate code-level decision below.
    explicit_self_mute = bool(
        re.search(
            r"(?:禁言|闭麦|mute).{0,8}(?:我|自己|本人)|(?:把我|给我).{0,8}(?:禁言|闭麦)", request_folded
        )
    )

    def has_intent(*keywords: str) -> bool:
        return any(keyword.casefold() in request_folded for keyword in keywords)

    def target_is_grounded(target: int, *, allow_requester_self: bool = False) -> bool:
        if target in grounded_targets:
            return True
        return bool(allow_requester_self and last_at_me_uid and target == last_at_me_uid)

    async def mute_user(args: dict) -> str:
        if not admin_call and not SETTINGS.allow_member_group_tools:
            return "拒绝: 普通成员无权触发禁言工具"
        if "mute" not in SETTINGS.group_tool_actions:
            return "拒绝: 禁言动作未在 GROUP_TOOL_ACTIONS 中启用"
        if not await management_permissions.ensure_allowed(bot, group_id):
            return "拒绝: 机器人群管理员权限预检未通过"
        try:
            target = int(args.get("target_qq", 0) or 0)
        except (ValueError, TypeError):
            return "拒绝: target_qq 不是合法数字"
        reason = (args.get("reason") or "")[:200]
        if target <= 0:
            return "拒绝: target_qq 缺失或非法"
        if not has_intent("禁言", "闭麦", "mute"):
            return "拒绝: 当前请求没有明确要求禁言"
        if not target_is_grounded(target, allow_requester_self=explicit_self_mute):
            return "拒绝: 禁言目标没有在当前请求中被明确 @ 或写出 QQ 号"
        if target == self_qq:
            return "拒绝: 不能禁言自己"
        if ADMIN_QQ and target == ADMIN_QQ:
            return "拒绝: 不能禁言配置管理员"
        if last_at_me_uid and target == last_at_me_uid and not explicit_self_mute:
            return "拒绝: 不能把提问者默认猜成禁言目标"
        if await _is_admin_or_owner(bot, group_id, target):
            return "拒绝: 对方是群主/管理员, 你管不动"
        if not admin_call and not _in_window(_mute_history[group_id], MUTE_WINDOW_SEC, MUTE_MAX_IN_WINDOW):
            return "拒绝: 10 分钟内已禁言过一次, 别太频繁"
        try:
            await bot.set_group_ban(group_id=group_id, user_id=target, duration=MUTE_DURATION_SEC)
            _record(_mute_history[group_id])
            asyncio.create_task(
                db.admin_log(
                    group_id,
                    self_qq,
                    "mute_user",
                    {"target": target, "duration": MUTE_DURATION_SEC, "reason": reason},
                    True,
                    "",
                )
            )
            logger.info(f"agent mute_user 群 {group_id} target={target} reason={reason[:40]!r}")
            return f"成功: 禁言 QQ {target} 60 秒"
        except Exception as e:
            err = str(e)[:200]
            logger.warning(f"agent mute_user 失败: {e}")
            asyncio.create_task(
                db.admin_log(
                    group_id,
                    self_qq,
                    "mute_user",
                    {"target": target, "reason": reason},
                    False,
                    err,
                )
            )
            return "失败: 禁不动(权限不够或对方是管理员)"

    async def set_special_title(args: dict) -> str:
        if not admin_call and not SETTINGS.allow_member_group_tools:
            return "拒绝: 普通成员无权通过 Agent 修改头衔"
        try:
            target = int(args.get("target_qq", 0) or 0)
        except (ValueError, TypeError):
            return "拒绝: target_qq 不是合法数字"
        title = (args.get("title") or "").strip()
        if target <= 0:
            return "拒绝: target_qq 缺失"
        if not has_intent("头衔", "称号", "title"):
            return "拒绝: 当前请求没有明确要求修改头衔"
        if not target_is_grounded(target, allow_requester_self=True):
            return "拒绝: 头衔目标没有在当前请求中被明确指定"
        if not title:
            return "拒绝: 头衔不能为空"
        title_error = validate_title(title)
        if title_error:
            return f"拒绝: {title_error}"
        if target == self_qq:
            return "拒绝: 不能改自己头衔"
        # 管理员保护：他人请求修改管理员时拒绝，仅管理员本人请求可放行。
        is_self_request_from_admin = ADMIN_QQ and last_at_me_uid == ADMIN_QQ and target == ADMIN_QQ
        if ADMIN_QQ and target == ADMIN_QQ and not is_self_request_from_admin:
            return "拒绝: 只能由配置管理员本人请求修改其头衔"
        is_self_request = bool(last_at_me_uid and target == last_at_me_uid)
        # 给自己要头衔可以放行管理员；替别人动管理员/群主仍拒绝。
        if (
            not is_self_request
            and not is_self_request_from_admin
            and await _is_admin_or_owner(bot, group_id, target)
        ):
            return "拒绝: 对方是群主/管理员"
        if not admin_call and not _in_window(_title_history[group_id], TITLE_WINDOW_SEC, TITLE_MAX_IN_WINDOW):
            return f"拒绝: 24 小时内已设头衔 {TITLE_MAX_IN_WINDOW} 次"
        try:
            await bot.set_group_special_title(
                group_id=group_id, user_id=target, special_title=title, duration=-1
            )
            _record(_title_history[group_id])
            asyncio.create_task(
                db.admin_log(
                    group_id,
                    self_qq,
                    "set_special_title",
                    {"target": target, "title": title},
                    True,
                    "",
                )
            )
            logger.info(f"agent set_title 群 {group_id} target={target} title={title!r}")
            return f"成功: 给 QQ {target} 设头衔 '{title}'"
        except Exception as e:
            err = str(e)[:200]
            logger.warning(f"agent set_title 失败: {e}")
            asyncio.create_task(
                db.admin_log(
                    group_id,
                    self_qq,
                    "set_special_title",
                    {"target": target, "title": title},
                    False,
                    err,
                )
            )
            return "失败: 头衔设不上(可能需要群主权限)"

    async def set_member_card(args: dict) -> str:
        if not admin_call and not SETTINGS.allow_member_group_tools:
            return "拒绝: 普通成员无权修改群名片"
        try:
            target = int(args.get("target_qq", 0) or 0)
        except (ValueError, TypeError):
            return "拒绝: target_qq 不是合法数字"
        card = (args.get("card") or "").strip()
        if target <= 0:
            return "拒绝: target_qq 缺失"
        if not has_intent("名片", "群昵称", "改名", "card"):
            return "拒绝: 当前请求没有明确要求修改群名片"
        if not target_is_grounded(target, allow_requester_self=True):
            return "拒绝: 名片目标没有在当前请求中被明确指定"
        if len(card) > CARD_MAX_LEN:
            return f"拒绝: 名片最多 {CARD_MAX_LEN} 字"
        blocked, _ = is_output_blacklisted(card)
        if blocked or contains_abusive_label(card):
            return "拒绝: 群名片包含不合适内容"
        if target == self_qq:
            return "拒绝: 不能改自己名片"
        # 管理员保护：他人请求修改管理员时拒绝，仅管理员本人请求可放行。
        is_self_request_from_admin = ADMIN_QQ and last_at_me_uid == ADMIN_QQ and target == ADMIN_QQ
        if ADMIN_QQ and target == ADMIN_QQ and not is_self_request_from_admin:
            return "拒绝: 只能由配置管理员本人请求修改其名片"
        if not is_self_request_from_admin and await _is_admin_or_owner(bot, group_id, target):
            return "拒绝: 对方是群主/管理员"
        if not admin_call and not _in_window(_card_history[group_id], CARD_WINDOW_SEC, CARD_MAX_IN_WINDOW):
            return f"拒绝: 1 小时内已改名片 {CARD_MAX_IN_WINDOW} 次"
        try:
            await bot.set_group_card(group_id=group_id, user_id=target, card=card)
            _record(_card_history[group_id])
            asyncio.create_task(
                db.admin_log(
                    group_id,
                    self_qq,
                    "set_member_card",
                    {"target": target, "card": card},
                    True,
                    "",
                )
            )
            logger.info(f"agent set_card 群 {group_id} target={target} card={card!r}")
            return f"成功: 改 QQ {target} 名片为 '{card}'"
        except Exception as e:
            err = str(e)[:200]
            logger.warning(f"agent set_card 失败: {e}")
            asyncio.create_task(
                db.admin_log(
                    group_id,
                    self_qq,
                    "set_member_card",
                    {"target": target, "card": card},
                    False,
                    err,
                )
            )
            return "失败: 名片改不动"

    async def recall_my_message(args: dict) -> str:
        if not has_intent("撤回", "撤了", "删了", "删除", "recall"):
            return "拒绝: 当前请求没有明确要求撤回消息"
        try:
            mid = int(args.get("message_id", 0) or 0)
        except (ValueError, TypeError):
            return "拒绝: message_id 不是合法数字"
        if mid <= 0:
            return "拒绝: message_id 缺失"
        if not recall.is_my_recent_message(group_id, mid, RECALL_AGE_LIMIT_SEC):
            return "拒绝: 这条不是你发的或已超过 6 小时"
        try:
            await bot.call_api("delete_msg", message_id=mid)
            asyncio.create_task(
                db.admin_log(
                    group_id,
                    self_qq,
                    "recall_my_message",
                    {"message_id": mid},
                    True,
                    "",
                )
            )
            logger.info(f"agent recall_msg 群 {group_id} mid={mid}")
            return f"成功: 撤回 mid={mid}"
        except Exception as e:
            err = str(e)[:200]
            logger.warning(f"agent recall_msg 失败: {e}")
            asyncio.create_task(
                db.admin_log(
                    group_id,
                    self_qq,
                    "recall_my_message",
                    {"message_id": mid},
                    False,
                    err,
                )
            )
            return f"失败: 撤不动 ({type(e).__name__})"

    async def web_search(args: dict) -> str:
        query = (args.get("query") or "").strip()
        if not query:
            return "拒绝: query 为空"
        if len(query) > 200:
            return "拒绝: query 太长(>200)"
        if not SEARCH_API_KEY:
            return "失败: 搜索功能未配置, 你只能凭已有知识答"
        if not admin_call and not _in_window(
            _web_search_history[group_id], WEB_SEARCH_WINDOW_SEC, WEB_SEARCH_MAX_IN_WINDOW
        ):
            return "拒绝: 1 分钟内搜过 5 次了, 别死循环搜"
        try:
            if SEARCH_PROVIDER == "tavily":
                result = await _do_tavily_search(query)
            else:
                return f"失败: 未知搜索 provider '{SEARCH_PROVIDER}'"
        except httpx.HTTPStatusError as e:
            logger.warning(f"web_search HTTP {e.response.status_code} query={query!r}")
            return f"失败: 搜索接口返 {e.response.status_code}, 等会儿再问"
        except Exception as e:
            logger.warning(f"web_search 异常 query={query!r}: {type(e).__name__}: {e}")
            return f"失败: 搜索接口出错 ({type(e).__name__})"
        if not result:
            return "搜了但没有结果, 换个关键词或者直接凭印象答"
        _record(_web_search_history[group_id])
        asyncio.create_task(
            db.admin_log(
                group_id,
                self_qq,
                "web_search",
                {"query": query, "provider": SEARCH_PROVIDER},
                True,
                "",
            )
        )
        logger.info(f"agent web_search 群 {group_id} q={query!r} chars={len(result)}")
        # cap 输出, 避免占满 GPT 上下文
        return result[:2000]

    async def set_group_admin(args: dict) -> str:
        # 仅配置管理员可调用，防止提示注入让普通成员提升自己的权限。
        if not ADMIN_QQ or last_at_me_uid != ADMIN_QQ:
            return "拒绝: 这个工具仅配置管理员可用"
        try:
            target = int(args.get("target_qq", 0) or 0)
        except (ValueError, TypeError):
            return "拒绝: target_qq 不是合法数字"
        enable = args.get("enable", False)
        if not isinstance(enable, bool):
            return "拒绝: enable 必须是 true 或 false"
        if target <= 0:
            return "拒绝: target_qq 缺失"
        if not has_intent("管理员", "管理权限", "admin"):
            return "拒绝: 当前请求没有明确要求修改管理员权限"
        if not target_is_grounded(target, allow_requester_self=True):
            return "拒绝: 管理员目标没有在当前请求中被明确 @ 或写出 QQ 号"
        if target == self_qq:
            return "拒绝: 不能动自己的管理员身份(群主限制)"
        if not _in_window(_admin_promo_history[group_id], ADMIN_PROMOTION_WINDOW_SEC, ADMIN_PROMOTION_MAX):
            return f"拒绝: 1 小时内已升/降管理员 {ADMIN_PROMOTION_MAX} 次"
        try:
            await bot.set_group_admin(group_id=group_id, user_id=target, enable=enable)
            _record(_admin_promo_history[group_id])
            action = "提升" if enable else "取消"
            asyncio.create_task(
                db.admin_log(
                    group_id,
                    self_qq,
                    "set_group_admin",
                    {"target": target, "enable": enable},
                    True,
                    "",
                )
            )
            logger.info(f"agent set_group_admin 群 {group_id} target={target} enable={enable}")
            return f"成功: 已{action} QQ {target} 的管理员"
        except Exception as e:
            err = str(e)[:200]
            logger.warning(f"agent set_group_admin 失败: {e}")
            asyncio.create_task(
                db.admin_log(
                    group_id,
                    self_qq,
                    "set_group_admin",
                    {"target": target, "enable": enable},
                    False,
                    err,
                )
            )
            return "失败: 改不动(可能 NapCat 权限不够 / 对方是群主)"

    async def generate_image_in_chat(args: dict) -> str:
        if not SETTINGS.features.image_generation:
            return "拒绝: 图片生成功能未启用"
        from . import image_gen

        if not has_intent("画", "生图", "生成图", "出图", "海报", "壁纸", "立绘", "p一下", "p成"):
            return "拒绝: 当前请求没有明确要求生成或修改图片"
        visual_prompt = (args.get("visual_prompt") or "").strip()
        if len(visual_prompt) < 5:
            return "拒绝: prompt 太短"
        if len(visual_prompt) > 400:
            return "拒绝: prompt 太长(>400)"
        # 中国政治敏感词预过滤: image2 上游不识别中文政治敏感, 必须本地兜底
        hit, word = is_image_prompt_blocked(visual_prompt)
        if SETTINGS.features.text_moderation and SETTINGS.moderation_mode == "enforce" and hit:
            logger.warning(f"agent gen_image_in_chat 群 {group_id} prompt 命中黑名单 {word!r}, 拒绝生成")
            asyncio.create_task(
                db.admin_log(
                    group_id,
                    self_qq,
                    "generate_image_in_chat",
                    {"prompt": visual_prompt[:200], "blocked": word},
                    False,
                    f"blacklist hit: {word}",
                )
            )
            return f"拒绝: 涉及中国政治敏感内容 ({word}), 不画。换个题材。"
        orient = (args.get("orientation") or "square").lower()
        size_map = {
            "square": "1024x1024",
            "horizontal": "1536x1024",
            "vertical": "1024x1536",
        }
        size = size_map.get(orient, "1024x1024")
        if not admin_call and not _in_window(
            _image_chat_history[group_id], IMAGE_CHAT_WINDOW_SEC, IMAGE_CHAT_MAX
        ):
            return "拒绝: 60 秒内已生成过一张图, 等等"

        # 自指词检测：用户要画机器人自己时注入 Profile 的原创形象。
        vp_lower = visual_prompt.lower()
        is_self_ref = any(kw in visual_prompt or kw in vp_lower for kw in image_gen._SELF_REF_KEYWORDS_LOWER)
        if is_self_ref:
            base = image_gen._SELF_PORTRAIT_PROMPT
            if any(s in visual_prompt or s in vp_lower for s in ("自拍", "selfie", "phone", "镜头", "对镜")):
                base += (
                    " Selfie composition: upper-body framing, holding phone with one hand, "
                    "soft gaze toward camera, casual indoor lighting."
                )
            visual_prompt = base
            logger.info("agent gen_image 自指词 → 注入 Profile portrait prompt")

        b64, kind = await image_gen.generate_b64(
            visual_prompt,
            size=size,
            group_id=group_id,
            reference_urls=ref_urls if ref_urls else None,
        )
        if not b64:
            return {
                "nsfw": "失败: GPT image 安全审核拒了这张, 提示词触发了内容政策(可能是 NSFW / 暴力等)",
                "timeout": "失败: 出图超时(已重试 3 次仍卡), 让用户稍后再试",
                "busy": "失败: 本群有另一张图还在画, 让用户等画完再说",
                "server": "失败: 图像服务暂时不可用(5xx), 让用户稍后再试",
                "client": "失败: 请求被拒(4xx) — prompt 可能太复杂 / 超限",
                "not_configured": "失败: 图像生成 key 未配置，请联系管理员",
                "quota": "失败: 本群今天的图片额度已用完",
                "quota_unavailable": "失败: 图片配额计数不可用，已停止付费调用",
                "no_b64": "失败: 上游返回但没 b64, 异常状态",
                "unknown": "失败: 未预期错误",
            }.get(kind, f"失败: 未知 kind={kind}")
        success_hint = ""
        try:
            img_seg = MessageSegment.image(f"base64://{b64}")
            sent = await outbound.send_group(
                bot,
                group_id,
                img_seg,
                source="agent.generate_image_in_chat",
                delivery_key=f"agent:{group_id}:{scope}:image",
            )
            mid = sent.get("message_id") if isinstance(sent, dict) else None
            if mid:
                recall.remember_sent(group_id, mid)
            _record(_image_chat_history[group_id])
            asyncio.create_task(
                db.admin_log(
                    group_id,
                    self_qq,
                    "generate_image_in_chat",
                    {"prompt": visual_prompt[:200], "size": size},
                    True,
                    "",
                )
            )
            logger.info(
                f"agent gen_image_in_chat 群 {group_id} size={size} b64_kb={len(b64) // 1024} mid={mid}"
            )
            return "成功: 图已发到群里" + success_hint
        except Exception as e:
            logger.warning(f"agent gen_image_in_chat 发图失败: {e}")
            return f"失败: 图生出来了但发不到群里 ({type(e).__name__})"

    async def search_history(args: dict) -> str:
        if not SETTINGS.features.persistent_history:
            return "拒绝: 持久化历史未启用"
        if not has_intent("之前", "上次", "历史", "回忆", "翻一下", "找一下", "聊过"):
            return "拒绝: 当前请求没有明确要求检索历史"
        query = (args.get("query") or "").strip()
        if len(query) < 3:
            return "拒绝: query 至少 3 字 (trigram 限制)"
        try:
            limit = max(1, min(int(args.get("limit", 5) or 5), 10))
        except (ValueError, TypeError):
            limit = 5
        if not admin_call and not _in_window(
            _history_search_history[group_id], HISTORY_SEARCH_WINDOW_SEC, HISTORY_SEARCH_MAX
        ):
            return "拒绝: 1 分钟内已搜过 10 次了, 别死循环"
        try:
            results = await db.search_relevant(group_id, query, limit=limit, older_than_seconds=0)
        except Exception as e:
            logger.warning(f"agent search_history 失败 q={query!r}: {e}")
            return "失败: 检索出错"
        _record(_history_search_history[group_id])
        if not results:
            return f"搜了'{query}', 历史里没找到相关记录"
        lines = [f"找到 {len(results)} 条历史片段(query='{query}'):"]
        for i, r in enumerate(results, 1):
            who = PROFILE.short_name if r.get("role") == "assistant" else "群友"
            content = (r.get("content") or "").replace("\n", " ")[:120]
            lines.append(f"  [{i}] {who}: {content}")
        return "\n".join(lines)

    async def recall_latest_bot_message(args: dict) -> str:
        if not has_intent("撤回", "撤了", "删了", "删除", "recall"):
            return "拒绝: 当前请求没有明确要求撤回消息"
        if not admin_call and not _in_window(
            _recall_latest_history[group_id], RECALL_LATEST_WINDOW_SEC, RECALL_LATEST_MAX
        ):
            return "拒绝: 1 分钟内已撤回 3 次, 别太频繁"
        mid = recall.get_latest_my_message(group_id, age_sec=300)
        if mid is None:
            return "失败: 5 分钟内没找到你发过的消息, 撤不动"
        try:
            await bot.call_api("delete_msg", message_id=mid)
            recall.forget(group_id, mid)
            _record(_recall_latest_history[group_id])
            asyncio.create_task(
                db.admin_log(
                    group_id,
                    self_qq,
                    "recall_latest_bot_message",
                    {"message_id": mid},
                    True,
                    "",
                )
            )
            logger.info(f"agent recall_latest 群 {group_id} mid={mid}")
            return f"成功: 撤回了最近一条 mid={mid}"
        except Exception as e:
            logger.warning(f"agent recall_latest 失败: {e}")
            return f"失败: 撤不动 ({type(e).__name__})"

    async def send_group_notice(args: dict) -> str:
        if not admin_call:
            return "拒绝: 群公告仅配置管理员可发布"
        if not has_intent("公告", "群通知", "宣布", "notice"):
            return "拒绝: 当前请求没有明确要求发布群公告"
        content = (args.get("content") or "").strip()
        if not content:
            return "拒绝: 公告内容为空"
        if len(content) > 500:
            return "拒绝: 公告超 500 字, 太长"
        if not _in_window(_notice_history[group_id], NOTICE_WINDOW_SEC, NOTICE_MAX):
            return "拒绝: 1 小时内已发过公告, 别太频繁"
        try:
            await bot.call_api("_send_group_notice", group_id=group_id, content=content)
            _record(_notice_history[group_id])
            asyncio.create_task(
                db.admin_log(
                    group_id,
                    self_qq,
                    "send_group_notice",
                    {"content_head": content[:80]},
                    True,
                    "",
                )
            )
            logger.info(f"agent send_group_notice 群 {group_id} head={content[:60]!r}")
            return "成功: 公告已发"
        except Exception as e:
            logger.warning(f"agent send_group_notice 失败: {e}")
            return f"失败: 公告发不出去 ({type(e).__name__})"

    async def set_group_avatar(args: dict) -> str:
        if not SETTINGS.features.image_generation:
            return "拒绝: 图片生成功能未启用"
        from . import image_gen

        if not admin_call and not SETTINGS.allow_member_group_tools:
            return "拒绝: 普通成员无权修改群头像"
        if not has_intent("群头像", "群图标", "群图像"):
            return "拒绝: 当前请求没有明确要求修改群头像"
        visual_prompt = (args.get("visual_prompt") or "").strip()
        if len(visual_prompt) < AVATAR_PROMPT_MIN_LEN:
            return f"拒绝: prompt 太短(<{AVATAR_PROMPT_MIN_LEN} 字), 你得说清楚要画什么"
        if len(visual_prompt) > AVATAR_PROMPT_MAX_LEN:
            return f"拒绝: prompt 太长(>{AVATAR_PROMPT_MAX_LEN} 字), 精简一下"
        # 屏蔽含糊关键词
        if visual_prompt in ("好看的", "随便", "随便画", "酷的", "好的"):
            return "拒绝: prompt 太含糊, 描述具体的风格 / 元素 / 氛围"
        # 中国政治敏感词预过滤
        hit, word = is_image_prompt_blocked(visual_prompt)
        if SETTINGS.features.text_moderation and SETTINGS.moderation_mode == "enforce" and hit:
            logger.warning(f"agent set_group_avatar 群 {group_id} prompt 命中黑名单 {word!r}, 拒绝生成")
            asyncio.create_task(
                db.admin_log(
                    group_id,
                    self_qq,
                    "set_group_avatar",
                    {"prompt": visual_prompt[:200], "blocked": word},
                    False,
                    f"blacklist hit: {word}",
                )
            )
            return f"拒绝: 涉及中国政治敏感内容 ({word}), 不画。"
        if not admin_call and not _in_window(
            _avatar_history[group_id], AVATAR_WINDOW_SEC, AVATAR_MAX_IN_WINDOW
        ):
            return "拒绝: 24 小时内已换过一次头像, 别太频繁"
        # Generate a square image suitable for a group avatar.
        # Keep the operator's prompt intact and rely on the configured provider policy.
        full_prompt = visual_prompt + ", square composition suitable as a group chat avatar"
        b64, kind = await image_gen.generate_b64(
            full_prompt,
            size="1024x1024",
            group_id=group_id,
            reference_urls=ref_urls if ref_urls else None,
        )
        if not b64:
            asyncio.create_task(
                db.admin_log(
                    group_id,
                    self_qq,
                    "set_group_avatar",
                    {"visual_prompt": visual_prompt, "kind": kind},
                    False,
                    f"image_gen kind={kind}",
                )
            )
            return {
                "nsfw": "失败: GPT image 拒了 prompt(内容政策)",
                "timeout": "失败: 出图超时, 稍后再试",
                "server": "失败: 图像服务暂时不可用",
                "client": "失败: prompt 太复杂被拒",
                "not_configured": "失败: 图像 key 未配置",
                "quota": "失败: 本群今天的图片额度已用完",
                "quota_unavailable": "失败: 图片配额计数不可用，已停止付费调用",
                "no_b64": "失败: 上游异常无 b64",
                "unknown": "失败: 未预期错误",
            }.get(kind, f"失败: kind={kind}")
        try:
            await bot.call_api(
                "set_group_portrait",
                group_id=group_id,
                file=f"base64://{b64}",
                cache=1,
            )
            _record(_avatar_history[group_id])
            asyncio.create_task(
                db.admin_log(
                    group_id,
                    self_qq,
                    "set_group_avatar",
                    {"visual_prompt": visual_prompt, "b64_kb": len(b64) // 1024},
                    True,
                    "",
                )
            )
            logger.info(
                f"agent set_avatar 群 {group_id} prompt={visual_prompt[:60]!r} b64_kb={len(b64) // 1024}"
            )
            return "成功: 换头像了"
        except Exception as e:
            err = str(e)[:200]
            logger.warning(f"agent set_avatar 上传失败: {e}")
            asyncio.create_task(
                db.admin_log(
                    group_id,
                    self_qq,
                    "set_group_avatar",
                    {"visual_prompt": visual_prompt},
                    False,
                    f"upload: {err}",
                )
            )
            return "失败: 图生出来了但 QQ 不让上传(权限或格式问题)"

    async def set_group_whole_ban(args: dict) -> str:
        if not admin_call:
            return "拒绝: 全员禁言仅配置管理员可操作"
        if not has_intent("全体禁言", "全员禁言", "闭群", "禁言全体"):
            return "拒绝: 当前请求没有明确要求全员禁言"
        enable = bool(args.get("enable"))
        if enable and "mute" not in SETTINGS.group_tool_actions:
            return "拒绝: 禁言动作未在 GROUP_TOOL_ACTIONS 中启用"
        if not await management_permissions.ensure_allowed(bot, group_id):
            return "拒绝: 机器人群管理员权限预检未通过"
        if not _in_window(_whole_ban_history[group_id], WHOLE_BAN_WINDOW_SEC, WHOLE_BAN_MAX):
            return "拒绝: 10 分钟内操作太频繁"
        try:
            await bot.set_group_whole_ban(group_id=group_id, enable=enable)
            _record(_whole_ban_history[group_id])
            asyncio.create_task(
                db.admin_log(group_id, self_qq, "set_group_whole_ban", {"enable": enable}, True, "")
            )
            return "成功: 已开启全员禁言" if enable else "成功: 已解除全员禁言"
        except Exception as e:
            asyncio.create_task(
                db.admin_log(
                    group_id, self_qq, "set_group_whole_ban", {"enable": enable}, False, str(e)[:200]
                )
            )
            return "失败: QQ 不让改(权限不足)"

    async def set_group_name(args: dict) -> str:
        if not admin_call:
            return "拒绝: 改群名仅配置管理员可操作"
        if not has_intent("群名", "改名", "群名称"):
            return "拒绝: 当前请求没有明确要求改群名"
        name = (args.get("group_name") or "").strip()
        if not 2 <= len(name) <= 30:
            return "拒绝: 群名要 2-30 个字"
        hit, word = is_output_blacklisted(name)
        if hit:
            return f"拒绝: 群名含敏感词 ({word})"
        if not await management_permissions.ensure_allowed(bot, group_id):
            return "拒绝: 机器人群管理员权限预检未通过"
        if not _in_window(_group_name_history[group_id], GROUP_NAME_WINDOW_SEC, GROUP_NAME_MAX):
            return "拒绝: 24 小时只能改 1 次群名"
        try:
            await bot.set_group_name(group_id=group_id, group_name=name)
            _record(_group_name_history[group_id])
            asyncio.create_task(db.admin_log(group_id, self_qq, "set_group_name", {"name": name}, True, ""))
            return f"成功: 群名已改为「{name}」"
        except Exception as e:
            asyncio.create_task(
                db.admin_log(group_id, self_qq, "set_group_name", {"name": name}, False, str(e)[:200])
            )
            return "失败: QQ 不让改(可能需要群主权限)"

    async def set_essence_msg(args: dict) -> str:
        if not admin_call:
            return "拒绝: 设精华仅配置管理员可操作"
        if not has_intent("精华", "设精"):
            return "拒绝: 当前请求没有明确要求设精华"
        try:
            message_id = int(args.get("message_id", 0) or 0)
        except (ValueError, TypeError):
            return "拒绝: message_id 非法"
        if message_id <= 0:
            return "拒绝: 需要 message_id"
        if not await management_permissions.ensure_allowed(bot, group_id):
            return "拒绝: 机器人群管理员权限预检未通过"
        if not _in_window(_essence_history[group_id], ESSENCE_WINDOW_SEC, ESSENCE_MAX):
            return "拒绝: 1 小时内设精华次数太多"
        try:
            info = await bot.get_msg(message_id=message_id)
            if int((info or {}).get("group_id", 0) or 0) != group_id:
                return "拒绝: 目标消息不属于本群"
        except Exception:
            return "拒绝: 查不到这条消息(可能已过期)"
        try:
            await bot.call_api("set_essence_msg", message_id=message_id)
            _record(_essence_history[group_id])
            asyncio.create_task(
                db.admin_log(group_id, self_qq, "set_essence_msg", {"message_id": message_id}, True, "")
            )
            return f"成功: 已把 mid={message_id} 设为精华"
        except Exception as e:
            asyncio.create_task(
                db.admin_log(
                    group_id, self_qq, "set_essence_msg", {"message_id": message_id}, False, str(e)[:200]
                )
            )
            return "失败: 设不上(权限或协议端不支持)"

    async def upload_group_file(args: dict) -> str:
        if not admin_call:
            return "拒绝: 传群文件仅配置管理员可操作"
        if not has_intent("群文件", "传文件", "上传文件", "发个文件"):
            return "拒绝: 当前请求没有明确要求上传群文件"
        url = (args.get("url") or "").strip()
        filename = (args.get("filename") or "").strip()
        if not url.startswith(("http://", "https://")):
            return "拒绝: 只接受 http/https 直链"
        if not filename or len(filename) > 60 or "/" in filename or "\\" in filename:
            return "拒绝: 文件名要 1-60 字且不含路径分隔符"
        if not _in_window(_file_upload_history[group_id], FILE_UPLOAD_WINDOW_SEC, FILE_UPLOAD_MAX):
            return "拒绝: 1 小时最多传 2 个文件"
        import httpx

        path = f"/tmp/qqbot_upload_{int(time.time() * 1000)}_{filename}"
        try:
            async with httpx.AsyncClient(timeout=120, follow_redirects=True) as client:
                async with client.stream("GET", url) as resp:
                    if resp.status_code != 200:
                        return f"失败: 下载返回 {resp.status_code}"
                    size = 0
                    with open(path, "wb") as fh:
                        async for chunk in resp.aiter_bytes(65536):
                            size += len(chunk)
                            if size > MAX_UPLOAD_FILE_BYTES:
                                fh.close()
                                import os as _os

                                _os.remove(path)
                                return "拒绝: 文件超过 50MB"
                            fh.write(chunk)
            await outbound.send_group_api(
                bot,
                "upload_group_file",
                group_id,
                f"{url}:{filename}:{size}",
                source="agent.upload_group_file",
                delivery_key=f"agent:{group_id}:{scope}:file",
                file=path,
                name=filename,
            )
            _record(_file_upload_history[group_id])
            asyncio.create_task(
                db.admin_log(
                    group_id,
                    self_qq,
                    "upload_group_file",
                    {"url": url[:120], "filename": filename, "bytes": size},
                    True,
                    "",
                )
            )
            return f"成功: 已把 {filename} ({size // 1024}KB) 传到群文件"
        except Exception as e:
            asyncio.create_task(
                db.admin_log(
                    group_id,
                    self_qq,
                    "upload_group_file",
                    {"url": url[:120], "filename": filename},
                    False,
                    str(e)[:200],
                )
            )
            return f"失败: 下载或上传出错 ({type(e).__name__})"
        finally:
            try:
                import os as _os

                _os.remove(path)
            except OSError:
                pass

    async def group_poke(args: dict) -> str:
        if not admin_call and not SETTINGS.allow_member_group_tools:
            return "拒绝: 普通成员暂时不能让我戳人"
        try:
            target = int(args.get("target_qq", 0) or 0)
        except (ValueError, TypeError):
            return "拒绝: target_qq 非法"
        if target <= 0 or target == self_qq:
            return "拒绝: 目标非法"
        if not target_is_grounded(target, allow_requester_self=True):
            return "拒绝: 戳的对象没有被明确 @ 或写出 QQ 号"
        if not _in_window(_poke_history[group_id], POKE_WINDOW_SEC, POKE_MAX):
            return "拒绝: 戳太勤了, 歇会儿"
        try:
            await bot.call_api("group_poke", group_id=group_id, user_id=target)
            _record(_poke_history[group_id])
            return f"成功: 戳了 QQ {target} 一下"
        except Exception:
            try:
                await bot.call_api("poke", group_id=group_id, user_id=target)
                _record(_poke_history[group_id])
                return f"成功: 戳了 QQ {target} 一下"
            except Exception as e:
                return f"失败: 戳不动 ({type(e).__name__})"

    async def get_group_member_overview(args: dict) -> str:
        if not _in_window(_member_list_history[group_id], MEMBER_LIST_WINDOW_SEC, MEMBER_LIST_MAX):
            return "拒绝: 查太频繁, 一分钟后再看"
        try:
            members = await bot.get_group_member_list(group_id=group_id)
        except Exception as e:
            return f"失败: 拉不到成员列表 ({type(e).__name__})"
        _record(_member_list_history[group_id])
        members = list(members or [])
        admins = [
            f"{(m.get('card') or m.get('nickname') or m.get('user_id'))}({m.get('user_id')})"
            for m in members
            if m.get("role") in {"owner", "admin"}
        ]
        sample = [
            f"{(m.get('card') or m.get('nickname') or m.get('user_id'))}({m.get('user_id')})"
            for m in members[:40]
        ]
        return (
            f"本群共 {len(members)} 人。管理团队: {'、'.join(admins[:10])}。"
            f"成员样本(前40): {'、'.join(sample)}"
        )

    async def get_group_honor_info(args: dict) -> str:
        if not _in_window(_honor_history[group_id], HONOR_WINDOW_SEC, HONOR_MAX):
            return "拒绝: 查太频繁, 一分钟后再看"
        try:
            data = await bot.get_group_honor_info(group_id=group_id, type="all")
        except Exception as e:
            return f"失败: 拉不到荣誉信息 ({type(e).__name__})"
        _record(_honor_history[group_id])
        lines = []
        for key, label in (
            ("current_talkative", "龙王"),
            ("current_active", "群聊之火"),
            ("current_lucky", "当前幸运之王"),
            ("current_strong", "当前强中强"),
            ("current_bionic", "当前仿生风尚达人"),
        ):
            item = (data or {}).get(key)
            if isinstance(item, dict):
                lines.append(f"{label}: {item.get('nickname')}({item.get('user_id')})")
        return "；".join(lines) if lines else "当前没有可展示的群荣誉"

    async def send_group_forward_msg(args: dict) -> str:
        if not admin_call and not SETTINGS.allow_member_group_tools:
            return "拒绝: 普通成员暂时不能发合并转发"
        messages = args.get("messages") or []
        if not isinstance(messages, list) or not 2 <= len(messages) <= 5:
            return "拒绝: 需要 2-5 段文本"
        cleaned = []
        for piece in messages:
            text = str(piece or "").strip()
            if not text:
                continue
            if len(text) > 100:
                text = text[:100]
            cleaned.append(text)
        if len(cleaned) < 2:
            return "拒绝: 有效段落不足 2 段"
        if not _in_window(_forward_history[group_id], FORWARD_WINDOW_SEC, FORWARD_MAX):
            return "拒绝: 合并转发发太勤了"
        nodes = [
            {"type": "node", "data": {"uin": str(self_qq), "name": PROFILE.display_name, "content": text}}
            for text in cleaned
        ]
        try:
            await outbound.send_group_api(
                bot,
                "send_group_forward_msg",
                group_id,
                nodes,
                source="agent.send_group_forward_msg",
                delivery_key=f"agent:{group_id}:{scope}:forward",
                messages=nodes,
            )
            _record(_forward_history[group_id])
            asyncio.create_task(
                db.admin_log(
                    group_id, self_qq, "send_group_forward_msg", {"segments": len(cleaned)}, True, ""
                )
            )
            return f"成功: 已发 {len(cleaned)} 段合并转发"
        except Exception as e:
            return f"失败: 发不出 ({type(e).__name__})"

    async def notify_admin_private(args: dict) -> str:
        content = (args.get("content") or "").strip()
        if not content:
            return "拒绝: 内容为空"
        if len(content) > 200:
            content = content[:200]
        if not ADMIN_QQ:
            return "失败: 未配置管理员"
        if not _in_window(_notify_admin_history[group_id], NOTIFY_ADMIN_WINDOW_SEC, NOTIFY_ADMIN_MAX):
            return "拒绝: 1 小时最多转达 3 条"
        try:
            await outbound.send_private(
                bot,
                ADMIN_QQ,
                f"[群{group_id} 转达] {content}",
                source="agent.notify_admin_private",
                delivery_key=f"agent:{group_id}:{scope}:notify-admin",
            )
            _record(_notify_admin_history[group_id])
            return "成功: 已私信转达给管理员"
        except Exception as e:
            return f"失败: 私信发不出 ({type(e).__name__})"

    return {
        "mute_user": mute_user,
        "set_special_title": set_special_title,
        "set_member_card": set_member_card,
        "recall_my_message": recall_my_message,
        "recall_latest_bot_message": recall_latest_bot_message,
        "set_group_avatar": set_group_avatar,
        "set_group_admin": set_group_admin,
        "send_group_notice": send_group_notice,
        "generate_image_in_chat": generate_image_in_chat,
        "search_history": search_history,
        "web_search": web_search,
        "set_group_whole_ban": set_group_whole_ban,
        "set_group_name": set_group_name,
        "set_essence_msg": set_essence_msg,
        "upload_group_file": upload_group_file,
        "group_poke": group_poke,
        "get_group_member_overview": get_group_member_overview,
        "get_group_honor_info": get_group_honor_info,
        "send_group_forward_msg": send_group_forward_msg,
        "notify_admin_private": notify_admin_private,
    }
