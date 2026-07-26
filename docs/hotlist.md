# 今日热榜

设置 `FEATURE_HOTLISTS=true` 后，在白名单群发送「热搜」可查看微博、知乎和 B 站的热门条目。单个来源失败会跳过该板块。微博备用地址 `WEIBO_RELAY_URL` 默认为空，可填写返回相同 JSON 结构的可信服务地址。

定时推送使用 `HOTLIST_PUSH_HOUR` 和 `HOTLIST_PUSH_MINUTE`，默认按 `TZ` 在 08:30 发送。启用前请确认群白名单、时区和静默时段。
