# QQ 群聊 AI Bot

用 NoneBot2 和 NapCat 在 QQ 群里接入 AI 助手。群友可以 @ 机器人聊天、发图提问，或输入 `/菜单` 查看当前群可用的功能。支持 OpenAI 兼容接口、多个备用模型和自定义人设。

**v0.2.0** · [升级说明](CHANGELOG.md) · [功能菜单](docs/menu.md) · [配置参考](docs/configuration.md) · [English](README.en.md)

| 群里可以做什么 | 示例 | 启用方式 |
| --- | --- | --- |
| 查天气、解析 B 站视频 | 杭州天气、发送 BV 号 | `FEATURE_WEATHER`、`FEATURE_BILIBILI` |
| [点歌](docs/music.md)、[看热榜](docs/hotlist.md) | 点歌 晴天、热搜 | `FEATURE_MUSIC`、`FEATURE_HOTLISTS` |
| 读 [AI 早报](docs/ai-news.md)、发语音 | 订阅每日要闻、请求语音回复 | `FEATURE_AI_NEWS`、`FEATURE_TTS` |
| [群活动与游戏](docs/community-features.md) | 投票、报名、角色问答 | `FEATURE_COMMUNITY` 和对应子开关 |
| [群资料问答](docs/knowledge-agent.md)与[记忆](docs/memory.md) | 检索已审核资料、延续话题 | 按文档分别配置 |

## 主模型迟迟不回复，备用模型还能接手吗？

[模型客户端](src/qqbot_app/plugin/ai_client.py)给一次对话设定总时限后，会按剩余模型数分配等待时间。例如总预算为 18 秒、两个模型都可用时，主模型约有 10 秒。主模型用满这段时间，备用模型还剩约 8 秒。续写也沿用原来的截止时间，用户取消则直接结束请求。

在仓库根目录按下方开发说明安装依赖后，运行 `uv run pytest -q tests/test_ai_client_deadlines.py`。[这组测试](tests/test_ai_client_deadlines.py)用模拟响应覆盖慢主模型、全部超时和调用方取消，无需连接 QQ。更多消息处理细节见[架构说明](docs/architecture.md)。

## 安全默认值

以下功能默认全部关闭：

- 概率插话、复读跟随和定时消息；
- 群聊内容持久化；
- 文字/图片审核及撤回、禁言、踢人动作；
- 群管理 Agent 工具、自助头衔、群事件自动处理；
- 生图、看图和视频解析；
- 成员与群级长期记忆、每日群话题、TTS 语音回复；
- [国内外 AI 每日要闻](docs/ai-news.md)：官方源与双语搜索、来源核查、定稿去重和管理员私聊预览；
- AI 自维护、自动 Git 提交和推送。

`ENABLED_GROUPS` 必须显式配置。未配置群白名单时，严格模式会拒绝启动，而不是默认响应所有群。

## 首次启动

准备 Docker Compose v2、一个 QQ 账号和模型服务。旧版用户请先看[迁移步骤](CHANGELOG.md)。

```bash
git clone https://github.com/YouRen1320/qqbot.git
cd qqbot
cp .env.example .env
mkdir -p data
cp napcat/config/napcat.json.example napcat/config/napcat.json
# 将 123456789 换成机器人 QQ 号
cp napcat/config/onebot11.json.example napcat/config/onebot11_123456789.json
```

1. 在 `.env` 里设置 `ENABLED_GROUPS`、`AI_PRIMARY_API_KEY`、`AI_PRIMARY_BASE_URL` 和 `AI_PRIMARY_MODEL`。多个群号用英文逗号分隔。
2. 将同一串随机值填入 `ONEBOT_ACCESS_TOKEN` 和刚复制的 OneBot JSON 的 `token`。保留 `ws://nonebot:8080/onebot/v11/ws`。使用私聊管理命令时填写 `ADMIN_QQ`。
3. 确保容器可写入 `data/`。Linux 下可用 `stat -c '%u:%g' data` 查看属主，将非 root 的 UID、GID 写入 `BOT_UID`、`BOT_GID`。新建空目录也可执行 `sudo chown 10001:10001 data`。

```bash
docker compose up -d --build
docker compose logs napcat
```

从 NapCat 日志获取 WebUI 登录令牌，打开 [本机管理页](http://127.0.0.1:6099) 扫码。远程服务器可用 SSH 转发 6099 端口。登录后，在白名单群里 @ 机器人，用 `docker compose logs -f bot` 查看连接状态。

已有独立 OneBot 服务时可单独执行 `docker compose up -d --build bot`，同机反向连接地址为 `ws://127.0.0.1:8080/onebot/v11/ws`。可选视频服务用 `docker compose --profile video up -d` 启动。详见[部署说明](docs/deployment.md)。

## 更换机器人身份

内置通用 Profile 位于 `src/qqbot_app/profiles/default`：

- `profile.toml`：名称、别名、触发概率和欢迎语。
- `personality.txt`：系统人设。
- `agent_tools_hint.txt`：Agent 工具使用约束。
- `self_portrait_prompt.txt`：可选的自画像描述。

创建自己的 Profile：

```bash
cp -R src/qqbot_app/profiles/default profiles/mybot
```

Docker 环境设置：

```dotenv
QQBOT_PROFILE_DIR=/app/profiles/mybot
```

Compose 会以只读方式挂载 `profiles/`。Profile 中不要放 API 密钥、真实 QQ 号、Cookie 或其他私密数据。

## 常用功能开关

| 能力 | 环境变量 | 默认值 |
|---|---|---:|
| 概率插话 | `FEATURE_PASSIVE_CHAT` | 关闭 |
| QQ 消息贴表情 | `FEATURE_MESSAGE_REACTIONS` | 关闭。依赖 NapCat 扩展接口 |
| 聊天记录持久化 | `FEATURE_PERSISTENT_HISTORY` | 关闭 |
| 本地文字审核 | `FEATURE_TEXT_MODERATION` | 关闭。作用于输入、输出和生图提示，可能撤回、禁言或踢人 |
| 图片审核 | `FEATURE_IMAGE_MODERATION` | 关闭 |
| 群管理 Agent 工具 | `FEATURE_GROUP_TOOLS` | 关闭 |
| 允许普通成员触发修改类工具 | `ALLOW_MEMBER_GROUP_TOOLS` | 关闭，不建议开启 |
| 自助头衔 | `FEATURE_TITLE_REQUESTS` | 关闭 |
| 群事件自动处理 | `FEATURE_GROUP_EVENTS` | 关闭 |
| 生图 | `FEATURE_IMAGE_GENERATION` | 关闭 |
| 看图 | `FEATURE_VISION` | 关闭 |
| 原生音频输入 | `FEATURE_AUDIO_INPUT` | 关闭。Dots 音频理解失败时临时本地转写 |
| TTS 语音回复 | `FEATURE_TTS` | 关闭。显式“用语音说/发个语音”，`edge` 免费音色（`tts` extra）或任意 OpenAI 兼容 `/audio/speech` 端点（如 SiliconFlow CosyVoice2 复刻人设音色） |
| MJ 话题 GIF | `FEATURE_MJ_REACTION` | 关闭。群消息包含 `mj`（不区分大小写）或 Midjourney 时，每条匹配消息发送一次自备的 `data/mj.gif`。可选按群冷却，不调用模型 |
| 视频解析 | `FEATURE_VIDEO` | 关闭 |
| Profile 定时消息 | `FEATURE_SCHEDULER` | 关闭。按 `SCHEDULED_MESSAGE_HOUR`/`TZ` 发送，数据库清理始终运行 |
| 每日群话题 | `FEATURE_DAILY_TOPIC` | 关闭。每天 `DAILY_TOPIC_HOUR` 点每群一条人设开场，模型生成 + 日期种子兜底 |
| 成员长期记忆 | `FEATURE_MEMORY` | 关闭。只记说话人本人的稳定信息，按群+用户隔离，“忘掉我”可全清 |
| 群级共同记忆 | `FEATURE_GROUP_MEMORY` | 关闭。群事件/梗/约定全群共享，只从提取和管理员指令写入。依赖 `FEATURE_MEMORY`，见 [记忆系统运维](docs/memory.md) |
| 静态配置码查询 | `FEATURE_GUN_CODES` | 关闭。公开数据集为空 |
| AI 自维护 | `FEATURE_SELF_MAINTAIN` | 关闭，实验性 |
| 社区系统基础层 | `FEATURE_COMMUNITY` | 关闭。开启时强制保留隐私中心 |
| 原神账号绑定与面板图片 | `FEATURE_GENSHIN_ACCOUNT` | 默认关闭。一条指令直接关联 UID，无 Cookie，只查公开展柜。见[使用说明](docs/genshin-account.md) |
| 社区内容与活动 | `FEATURE_HIGHLIGHTS` / `FEATURE_GROUP_REPORTS` / `FEATURE_EVENT_CENTER` | 分别关闭，独立灰度 |
| 投票 / 成就 / 群宠 | `FEATURE_POLLS` / `FEATURE_ACHIEVEMENTS` / `FEATURE_GROUP_PET` | 分别关闭 |
| 资料 / 提醒 / 小游戏 / 今日老婆 / 今日老公 / 收藏册 / 角色邂逅 / 表情猜角色 / 好感度 / 生日活动 / 命定测试 / 原神问答 | `FEATURE_KNOWLEDGE_BASE` / `FEATURE_TIME_CAPSULES` / `FEATURE_MINI_GAMES` / `FEATURE_DAILY_WAIFU` / `FEATURE_DAILY_HUSBANDO` / `FEATURE_COLLECTION_BOOK` / `FEATURE_ENCOUNTERS` / `FEATURE_AFFINITY` / `FEATURE_QUOTE_QUIZ` / `FEATURE_EMOJI_QUIZ` / `FEATURE_BIRTHDAYS` / `FEATURE_FATE_TEST` / `FEATURE_GENSHIN_QUIZ` | 分别关闭 |
| 表情包 / 显式语音输出 | `FEATURE_MEME_WORKSHOP` / `FEATURE_VOICE_PERSONA` | 分别关闭。媒体能力有额外依赖 |

完整变量见 [.env.example](.env.example) 和 [配置说明](docs/configuration.md)。
社区功能的范围、隐私命令和运维流程见 [社区系统说明](docs/community-features.md)。完整社区版已实现名场面、群报、活动、通用投票、正向成就、群宠赛季、资料库、时间胶囊、小游戏、本地表情包模板和显式语音。全部默认关闭并按隐私、审核、权限、限频和持久任务规则独立灰度。

## 项目结构

```text
src/qqbot_app/
├── app.py                 # NoneBot 应用入口
├── config.py              # 类型化环境配置与功能开关
├── profile_loader.py      # Profile 边界
├── profiles/default/      # 内置通用身份
├── community/             # 完整社区生态：隐私、活动、投票、养成、资料、游戏和持久任务
└── plugin/
    ├── __init__.py        # 消息主编排
    ├── delivery.py        # 文字、长代码文件和长文图片投递
    ├── media_context.py   # 图片、视频与回复引用解析
    └── ...                # 审核、模型、存储和群工具等模块
tests/                     # 回归与安全测试
docs/                      # 架构、配置、部署和隐私说明
scripts/                   # 可选备份与实验性自维护脚本
```

唯一权威源码目录是 `src/qqbot_app`。持久化运行数据放入 `data/`，该目录已从 Git 和 Docker 构建上下文排除。容器日志写入标准输出，并由 Compose 限制轮转大小。

## 本地开发

支持 Python 3.11 和 3.12：

```bash
uv sync --all-extras --frozen
uv run pytest
uv run ruff check .
uvx pip-audit==2.10.1 --no-deps -r requirements.lock --progress-spinner off
```

本地运行：

```bash
cp .env.example .env
# 填写必需配置后
uv run qqbot
```

## 安全、隐私与第三方许可

- 不要提交 `.env`、NapCat 状态、QQ 数据库、Cookie、日志或生产备份。
- 开启 AI 功能后，文字、图片、视频帧、搜索词或代码可能发送给外部服务商。
- 自维护可以上传源码和日志并改写文件，不属于安全基础部署。
- NapCat 只作为外部运行依赖，本仓库不捆绑、不重新许可。其仓库当前采用包含非商业和再分发限制的许可，请在使用前自行核对 [NapCat LICENSE](https://github.com/NapNeko/NapCatQQ/blob/main/LICENSE)。
- 本项目代码采用 [MIT License](LICENSE)，外部组件、模型、内容平台和数据集仍适用各自条款。

正式部署前请阅读 [SECURITY.md](SECURITY.md)、[隐私数据流](docs/privacy.md) 和 [第三方声明](THIRD_PARTY_NOTICES.md)。


## 使用边界与免责声明

- 本项目仅供学习交流，请遵守腾讯 QQ 用户协议与相关法律法规。使用机器人可能违反平台自动化条款，**账号存在被风控或封禁的风险，需自行承担**。
- 仅将机器人用于你自有或已获得管理员授权的群：`ENABLED_GROUPS` 白名单就是为此设计的，请勿配置到未经授权的群。
- 不得用于骚扰、刷屏、垃圾营销、价格欺诈或任何违法用途；群管理功能（禁言、改头衔等）仅应作用于你有权管理的群。
- NapCat 为第三方独立项目，与本仓库作者无关；其行为与风险请查阅其自身文档。
- 你配置的外部 AI 服务（模型 API、搜索 API）产生的费用与数据处理责任由使用者自行承担；请勿让 bot 处理或转发你不愿公开的个人信息。
