"""
共享状态 —— 跨模块复用的内存结构
- 抽出来是为了让 db.py 这种"反向操作 chat 内存"的模块不用引 chat/__init__.py（避免循环 import）
- 都是进程内 deque/dict，无锁；nonebot 单事件循环，单线程读写没问题

历史隔离策略：
- 真正对小火猴说的话按 (group_id, user_id) 隔离 → dialogue_history
- 普通群消息绝不进入 dialogue_history，只进入 group_recent，做"在场感"用
- 复读机/复读跟风 仍按 group_id（recent_texts / last_echoed）
"""

from collections import defaultdict, deque

# (group_id, user_id) → 该用户在该群真正和小火猴发生的对话上下文。
# 不能把所有群消息塞进来，否则模型会把成员对别人说的话误当成对自己说的。
# SQLite retains the archive; only this bounded, active thread is model context.
DIALOGUE_HISTORY_MAX_TURNS = 24
dialogue_history: dict[tuple[int, int], deque] = defaultdict(
    lambda: deque(maxlen=DIALOGUE_HISTORY_MAX_TURNS)
)

# 对话线程是短生命周期的现场状态；持久化层保存 turns，运行时只续接仍活跃的线程。
DIALOGUE_THREAD_TTL = 180.0
GROUP_SCENE_TTL = 300.0
dialogue_thread_id: dict[tuple[int, int], str] = {}
dialogue_active_until: dict[tuple[int, int], float] = {}
last_bot_reply_at: dict[tuple[int, int], float] = {}
# A stop request silences only this member's voluntary replies until a new direct call.
dialogue_closed_until: dict[tuple[int, int], float] = {}
dialogue_scene_after: dict[tuple[int, int], float] = {}
# A correction such as "这是假新闻" keeps the news route only inside its original thread.
dialogue_news_thread: dict[tuple[int, int], str] = {}

# 连续“测试/在吗”之类探针需要逐步转成表情或沉默，避免像永远在线的应答机。
probe_streak: dict[tuple[int, int], int] = defaultdict(int)
probe_last_at: dict[tuple[int, int], float] = {}

# group_id → 群最近若干条原文（仅作"环境感知"，不喂入用户主线）
# 每条是 {"nick": str, "content": str, "uid": int, "ts": float}
# uid 给 agent tools 用 — 让 GPT 看到"最近发言者的 QQ 号"才能引用执行管理操作
# Keep enough local scene context for tools and memory extraction while preventing
# a busy long-running group from growing process memory without a bound.
group_recent: dict[int, deque] = defaultdict(lambda: deque(maxlen=100))

# group_id → 最近 5 条用户原文（用于复读机检测，群级）
recent_texts: dict[int, deque] = defaultdict(lambda: deque(maxlen=5))

# group_id → 最近一次跟过的复读文本（避免连跟两次）
last_echoed: dict[int, str] = defaultdict(str)

# group_id → 最近一条 QQ 原生视频的 (url, ts)；用于"上条视频 + 下条@bot 解析"跨消息引用
# 视频 URL 有时效，5 分钟内有效
last_video: dict[int, tuple[str, float]] = {}
LAST_VIDEO_TTL = 300.0

# group_id → 外链视频解析最近活动时间（含分享卡片）。
# 解析是异步慢操作：跟进的"总结一下/看一下"如果落进普通聊天，
# 会得到"我没法看视频"这种与稍后到达的解析结果互相矛盾的回复，
# 所以解析窗口内的视频意图消息直接静默等待解析结果。
video_parse_active: dict[int, float] = {}
VIDEO_PARSE_WINDOW_SEC = 240.0

# group_id → 最近一张图片的 (url, ts)；用于"上下文图片联锁":
# 用户回复/引用一张图、或紧接着 @bot "评价刚才那张图 / 根据这图改"时，跨消息把图找回来
# 图片 URL（NapCat 给的 multimedia.nt.qq.com.cn）有时效，按 5 分钟有效
last_image: dict[int, tuple[str, float]] = {}
LAST_IMAGE_TTL = 300.0

# group_id → 最近一条 QQ 语音的 (url, ts)；只保存短时签名 URL，不下载或持久化原音频
last_audio: dict[int, tuple[str, float]] = {}
LAST_AUDIO_TTL = 300.0

recent_bot_replies: dict[int, deque] = defaultdict(lambda: deque(maxlen=5))

# group_id → 最近一次 bot 回复的时间；供"发个语音"重播判断新鲜度。
group_last_reply_at: dict[int, float] = {}
