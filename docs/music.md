# 点歌

设置 `FEATURE_MUSIC=true`，在群里发送「点歌 晴天」或「点歌榜」。`MUSIC_DAILY_PER_GROUP` 默认每群每天 30 次。歌曲搜索会将关键词发送给音乐服务，接口不可用时可能只返回分享链接。

### 可选中继

只配置自己信任的 HTTPS 服务。留空时不访问中继。中继只能提供有权分享的内容。

| 配置 | 请求和响应 |
| --- | --- |
| `NETEASE_RELAY_URL` | GET，参数 `s`、`type=1`、`limit=10`，返回 `result.songs` |
| `NETEASE_RELAY_AUDIO_URL` | GET，参数 `id`，返回音频流，最多 12 MiB。搜索匹配后可能使用公共 Meting 备用服务 |
| `NETEASE_RELAY_DAILY_URL` | POST，返回 `data.dailySongs`。「今日推荐」最多展示三首，可能反映服务账号的收听偏好 |
