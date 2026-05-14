# 社区系统运维

完整社区版包含 Release 1～4。不要一次打开所有功能；先部署代码、验证迁移与原聊天，再按数据敏感度和外部依赖逐步灰度。

## 启用前检查

1. 使用 SQLite backup API、项目备份脚本或停机备份 `QQBOT_DB_PATH`，并验证备份可打开。
2. 部署新镜像但保持 `FEATURE_COMMUNITY=false`。
3. 验证普通聊天、危机处理、审核、管理工具、图片、视频和健康检查。
4. 在测试群说明社区数据用途、保留和退出命令。
5. 确认 `data/` 可写、磁盘空间和时区正确。
6. 运行：

```bash
uv run ruff check .
uv run pytest -q
uv build
docker compose config --quiet
docker build -t nonebot-ai-group-assistant:complete .
```

## 阶段 1：基础层与隐私

```dotenv
FEATURE_COMMUNITY=true
FEATURE_COMMUNITY_PRIVACY=true

FEATURE_HIGHLIGHTS=false
FEATURE_GROUP_REPORTS=false
FEATURE_EVENT_CENTER=false
FEATURE_POLLS=false
FEATURE_ACHIEVEMENTS=false
FEATURE_GROUP_PET=false
FEATURE_KNOWLEDGE_BASE=false
FEATURE_TIME_CAPSULES=false
FEATURE_MINI_GAMES=false
FEATURE_MEME_WORKSHOP=false
FEATURE_VOICE_PERSONA=false
```

验证：

```text
/社区状态
/隐私状态
/群报退出
/群报加入
/主动互动关闭
/主动互动开启
/角色卡关闭
/角色卡开启
/导出我的社区数据
```

确认迁移版本、待执行任务、失败任务和功能开关一致。

## 阶段 2：名场面

```dotenv
FEATURE_HIGHLIGHTS=true
HIGHLIGHT_MEDIA_ARCHIVE=false
HIGHLIGHT_SYNC_ESSENCE=false
```

测试：回复收录、重复收录、投票、撤票、达标发布、搜索、随机考古、本人删除、退出与恢复。

图片归档需要 `FEATURE_IMAGE_MODERATION=true`；QQ 精华同步需要机器人权限。二者都应在纯文本流程稳定后单独开启。

## 阶段 3：群报预览

```dotenv
FEATURE_GROUP_REPORTS=true
REPORT_AUTO_PUBLISH=false
```

至少运行数日，仅使用人工生成、预览和发布。检查：

- 消息量、参与人数、高峰时间和话题；
- 审核、危机、命令和机器人消息是否排除；
- 退出用户是否不被引用；
- 模型失败是否回退模板；
- 每群每日 AI 调用是否受限；
- 缓冲和图片是否按保留策略增长；
- 长报告图片失败时是否回退文本。

稳定一周后才考虑 `REPORT_AUTO_PUBLISH=true`。

## 阶段 4：活动中心

```dotenv
FEATURE_EVENT_CENTER=true
```

创建小型测试活动，验证报名、候补、取消转正、请假、分组草稿、确认分组、提醒、签到、迟到、补签、结果、MVP、周期和重启恢复。

确认：

- 普通成员不能代报名，除非明确配置；
- 提醒不用 `@全体成员`；
- 关闭主动互动的成员不被单独提及；
- 取消活动后未执行任务被取消；
- 周期活动不重复创建同一期。

## 阶段 5：投票与成就

```dotenv
FEATURE_POLLS=true
FEATURE_ACHIEVEMENTS=true
```

先测试普通投票：单选、赞成/反对、多选、排序、改票、撤票、超时结束和平票。确认平票不会执行白名单动作。

然后验证成就：领域事件只计算一次、每日进度上限、获得、佩戴、取消佩戴、公开角色卡隐私和画像清除。

不要把投票连接到禁言、踢人、管理员或隐私操作。

## 阶段 6：群宠赛季

```dotenv
FEATURE_GROUP_PET=true
```

验证：状态、喂食/玩耍冷却、领域事件经验、每日个人上限、幂等账本、赛季创建/开始/结束、剧情投票和赛季任务恢复。

群宠没有充值、抽箱、交易和现实兑换。观察是否出现刷事件行为；优先降低每日上限，不要增加惩罚榜。

## 阶段 7：资料库与提醒

```dotenv
FEATURE_KNOWLEDGE_BASE=true
FEATURE_TIME_CAPSULES=true
TIME_CAPSULE_MEDIA_ARCHIVE=false
```

资料库验证：回复收录、链接/文件元数据、密钥检测、群隔离、搜索、标签、创建者删除和导出。

提醒验证：相对时间、日期时间、星期时间、最大天数、个人上限、取消、重启恢复、主动互动退出和发送声明。

图片胶囊需要：

```dotenv
FEATURE_IMAGE_MODERATION=true
TIME_CAPSULE_MEDIA_ARCHIVE=true
```

先保持关闭，确认纯文字提醒稳定。

## 阶段 8：小游戏

```dotenv
FEATURE_MINI_GAMES=true
```

“猜谁说的”至少需要四条仍公开且允许引用的名场面。验证每人一次答题、超时揭晓、得分和隐私退出。

“故事接龙”验证连续发言限制、内容审核、超时结束、明确虚构总结、可选封面和重启后的状态处理。

## 阶段 9：表情包和语音

表情包依赖 Pillow 与图片审核：

```dotenv
FEATURE_IMAGE_MODERATION=true
FEATURE_MEME_WORKSHOP=true
```

验证各模板、体积限制、字幕审核、九宫格、限频和临时文件清理。

语音：

```dotenv
FEATURE_VOICE_PERSONA=true
```

先确认部署的 OneBot/NapCat 支持 `send_group_ai_record` 或兼容接口。验证明确命令、最大文本、限频、失败文字回退，不得启用声音克隆。

## 持久任务

任务状态：

```text
pending → running → done
                  ↘ failed
pending/running → cancelled
```

任务包含唯一 `dedupe_key`、尝试次数、租约、错误类型和执行记录。worker 崩溃后租约过期可恢复；永久配置错误不会无限重试。

管理员：

```text
/社区任务 失败
/社区任务 重试 <ID>
/社区任务 取消 <ID>
```

只有配置管理员可以修改任务。重试前 handler 仍会检查对象状态和功能开关，已完成发送不会重复。

## 管理与审计

- `/社区状态`：功能、对象、任务、迁移和调用计数。
- `/社区审计 最近20`：本群脱敏动作记录。
- `/社区任务 …`：失败任务处理。

日志和审计只能记录 ID、状态、计数和错误类型，不打印完整群聊、隐私设置值、密钥、媒体二进制或 reasoning。

## 监控建议

定期采集：

```text
community_jobs_pending
community_jobs_failed
highlight_created / highlight_published
report_generated / report_published / report_ai_calls
event_created / event_signups / event_reminder_failures
poll_created / poll_closed
achievement_awarded
pet_xp_awarded / pet_seasons
knowledge_items
capsules_scheduled / capsules_failed
games_started / games_completed
meme_requests / voice_requests
privacy_opt_out_count
SQLite file size
```

## 数据清理

- 报告缓冲按 `REPORT_MESSAGE_RETENTION_DAYS`。
- 社区审计按 `COMMUNITY_AUDIT_KEEP_DAYS`。
- 表情包临时文件按 `MEME_TEMP_KEEP_MINUTES`。
- 已取消/送达胶囊的归档图片会清理。
- 数据库迁移表、发送声明和任务执行记录不能随意手工删除。

## 备份与恢复

高并发运行时优先使用 SQLite backup API，不要在写入中直接复制半一致数据库。备份中可能包含群号、用户号、活动、公开快照和隐私偏好，应加密并限制访问。

迁移是前向、事务式的。代码回滚不会自动 DROP 新表，这是为了避免数据破坏。只有迁移本身需要逆转时，才停机并恢复启用前的完整数据库备份。

## 回滚

全部关闭：

```dotenv
FEATURE_COMMUNITY=false
```

重启后社区 matcher、采集和任务领取停止，原聊天仍可工作，数据保留。

也可以关闭单项：

```dotenv
FEATURE_POLLS=false
FEATURE_GROUP_PET=false
FEATURE_MEME_WORKSHOP=false
```

重新启用时，过期提醒和任务会按 handler 规则跳过或有限恢复，不会集中补发所有历史内容。

## 完整验收

- 迁移 1～最新版本重复执行不报错并保留数据。
- 群之间不串对象、投票、资料、游戏和隐私。
- 同一领域事件、XP、成就、发布和提醒最多执行一次。
- 原作者删除或退出后公共名场面不可见。
- 群报只使用允许事实和引用。
- 活动在重启后保持报名、候补、队伍和提醒。
- 投票平票不产生副作用；危险动作不在 whitelist。
- 成就和群宠不能通过刷同一事件重复获得。
- 资料库不保存疑似秘密，不执行文件。
- 胶囊、小游戏、梗图和语音遵守隐私、审核、限频与失败降级。
- 所有子功能默认关闭并可独立回滚。
