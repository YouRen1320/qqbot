# Configuration

Copy `.env.example` to `.env`; never commit the resulting file.

## Core

| Variable | Required | Description |
|---|---:|---|
| `ENABLED_GROUPS` | yes | Comma-separated numeric group allowlist |
| `ADMIN_QQ` | privileged features | Authorized operator account |
| `ONEBOT_ACCESS_TOKEN` | yes | Must be non-empty and match the OneBot implementation |
| `HOST` / `PORT` | no | NoneBot listener inside the process, defaults to `0.0.0.0:8080` |
| `QQBOT_BIND_HOST` / `QQBOT_BIND_PORT` | no | Compose host-side bind address and port, defaults to `127.0.0.1:8080` |
| `QQBOT_DB_PATH` | no | SQLite path, default `./data/qqbot.db` (also resolves to `/app/data/qqbot.db` in Docker) |
| `QQBOT_HEALTH_STATE_PATH` | no | Non-secret deep runtime state, default beside `QQBOT_DB_PATH` |
| `HEALTHCHECK_MIN_FREE_BYTES` | no | Minimum free bytes on the database filesystem, default 1 GiB |
| `HEALTHCHECK_STATE_STALE_SEC` | no | Maximum runtime-state age, default 90 seconds |
| `HEALTHCHECK_QQ_PROBE_INTERVAL_SEC` | no | QQ API probe interval, default 30 seconds |
| `HEALTHCHECK_QQ_PROBE_TIMEOUT_SEC` | no | Per-operation QQ probe timeout, default 15 seconds |
| `QQBOT_PROFILE` | no | Name of a bundled profile, default `default` |
| `QQBOT_PROFILE_DIR` | no | Custom Profile directory; takes precedence (use `/app/profiles/<name>` with Compose) |
| `QQBOT_STRICT_CONFIG` | no | Fail startup on missing required configuration, default true |
| `TZ` | no | Process/container timezone, default `UTC` in `.env.example` |

## Model providers

The primary provider uses an OpenAI-compatible API through LiteLLM:

- `AI_PRIMARY_API_KEY`
- `AI_PRIMARY_API_KEYS` (optional comma-separated pool; combined and deduplicated with the single key)
- `AI_PRIMARY_BASE_URL`
- `AI_PRIMARY_MODEL`
- `AI_PRIMARY_MODEL_PRO`
- `AI_REASONING_EFFORT` (optional; forwarded to compatible providers)
- `AI_PROVIDER_PREFIX`
- `AI_MEDIA_TIMEOUT_SECONDS` (30-600 seconds, default 180, used by native media requests)
- `AI_TIMEOUT_SECONDS` (5-120 seconds, default 30, per-attempt chat completion timeout before provider failover)
- `AI_ROUTING_V2_ENABLED` (default true; accepted for configuration compatibility; both values use the unified chat policy)

`LITELLM_LOCAL_MODEL_COST_MAP=true` prevents a startup request for LiteLLM's remote pricing map and uses the version bundled with the installed dependency. Set it to false only if you intentionally accept that extra network request.

Three optional recovery providers can be configured. Each provider is enabled only when
all three values in its group are present, and requests are attempted in this order:
primary, secondary, tertiary, then final fallback.

When the primary endpoint is Dots, `AI_PRIMARY_API_KEYS` enables a round-robin key pool.
Authentication, rate-limit, timeout, and upstream failures may rotate through the remaining
pool members before the request moves to a recovery provider. The unified text-chat policy selects one
round-robin key slot per provider, disables LiteLLM's internal retry, and permits at most
one recovery provider per logical casual, detailed, or tool request. Independently scoped
multimodal paths retain their documented provider behavior. Keys are never logged.

- `AI_SECONDARY_API_KEY`
- `AI_SECONDARY_BASE_URL`
- `AI_SECONDARY_MODEL`

- `AI_TERTIARY_API_KEY`
- `AI_TERTIARY_BASE_URL`
- `AI_TERTIARY_MODEL`

The final fallback group is:

- `AI_FALLBACK_API_KEY`
- `AI_FALLBACK_BASE_URL`
- `AI_FALLBACK_MODEL`

`AI_OMNI_*`, `AI_PRO_*`, and `AI_AGENT_*` can override capability-specific endpoints. Blank values reuse the primary provider and primary model. Any non-empty override URL must be an absolute HTTP(S) URL.

The optional admin-only Loomy route is independent from the normal provider path:

- `FEATURE_LOOMY_REMOTE=true`
- `LOOMY_API_BASE_URL` points to the private bridge `/v1` base URL.
- `LOOMY_API_KEY` is a dedicated bridge key with at least 32 characters.
- `LOOMY_TIMEOUT_SECONDS` defaults to 180 and must stay between 5 and 600.

Only the configured `ADMIN_QQ` may use `/loomy`. Keep the bridge on localhost and expose it only through a private network such as Tailscale; never proxy Loomy's raw OpenCode port.

Image moderation is intentionally stricter: enabling `FEATURE_IMAGE_MODERATION` requires an explicit independent `AI_IMAGE_REVIEW_MODEL`. Blank review key/base values reuse the primary provider credentials, while the review model name must differ from the initial omni model so the second pass is not merely the same classifier called twice. `IMAGE_MODERATION_MODE=observe` runs and logs both passes without deleting or punishing; switch it independently to `enforce` only after reviewing production observations.

Provider URLs and model names are configuration, not application contracts. Verify that a selected model supports vision or tool calling before enabling the corresponding feature.

### Dots native multimodal behavior

The Dots OpenAI-compatible adapter sends `image_url`, `video_url`, and `audio_url` content
blocks without translating them through LiteLLM. Image requests retain the configured
visual provider chain. Native video and audio are sent only to a documented Dots model;
video then falls back to the existing four-frame image summary, while audio falls back to
ephemeral local Whisper transcription and the normal text-provider chain. Original voice
bytes and signed QQ media URLs are not persisted by the chat path.

Every native Dots media request enables deep thinking. Tool schemas remain available only
after the deterministic chat policy detects an explicit action request, and completed
state-changing tool calls are not repeated during provider or key failover.

### Chat modes and DeepSeek V4

Ordinary conversation no longer inherits one global generation style. The chat policy selects a deterministic mode before building model context:

| Mode | Typical trigger | Thinking | Temperature | Context and output |
|---|---|---:|---:|---|
| Casual | Ordinary group chat | disabled | omitted | Last 6 active-thread messages, 180 output tokens, at most 120 cleaned characters and 2 sentences, 18-second logical deadline |
| Detailed | Explicit detail request or complex technical question | enabled (`high`) | omitted | Last 12 active-thread messages, 1,200 output tokens, 45-second logical deadline; preserves paragraphs and code |
| Tool | Explicit action or a directly addressed current-news request | enabled (`high`) | omitted | Last 12 active-thread messages, 1,000 output tokens, bounded model iterations and 60-second provider-call deadlines; preserves result formatting and code |

The runtime keeps at most 24 turns per active group/member thread. Threads expire
after 180 seconds; a new topic starts a fresh thread. Scene context includes only
the last 300 seconds of group chat, including the current speaker's recent messages.
Old archives are searched only when the member explicitly asks to recall older context;
detailed and tool modes do not enable archive recall merely by selecting that mode.
Direct current-news requests expose only the configured `web_search` tool. Without
usable search sources, the bot states that it cannot verify the news. See
[chat quality](chat-quality.md) for addressing, stop requests, and delivery evidence.

DeepSeek V4 enables thinking by default, so the application always sends an explicit `thinking` value for `deepseek-v4-*` models or the official DeepSeek API base. With the pinned LiteLLM version, the application uses `extra_body` so `thinking` and `reasoning_effort` reach the upstream JSON unchanged. Provider-specific parameters are rebuilt at every step in the provider chain, so DeepSeek fields are not sent blindly to another provider.

Recommended text-chat values for DeepSeek V4 Flash:

```env
AI_PROVIDER_PREFIX=openai
AI_PRIMARY_BASE_URL=https://api.deepseek.com
AI_PRIMARY_MODEL=deepseek-v4-flash
AI_PRIMARY_MODEL_PRO=deepseek-v4-flash
AI_AGENT_MODEL=deepseek-v4-flash
AI_REASONING_EFFORT=high
```

Keep the real API key only in the deployment `.env`. Do not copy it into this file, logs, tests, or commits. If vision uses a different provider, configure the `AI_OMNI_*` override explicitly rather than assuming a text model accepts images. See the official [DeepSeek thinking-mode guide](https://api-docs.deepseek.com/guides/thinking_mode) and [chat-completion reference](https://api-docs.deepseek.com/api/create-chat-completion) for current provider behavior.

`AI_ROUTING_V2_ENABLED=false` does not restore the previous request budgets or
conversation behavior. Roll back the application image when investigating a
regression; see [deployment](deployment.md#chat-quality-rollout-and-rollback).
The content-free performance ledger remains separate from persisted chat text.

## Limits and retention

- `DAILY_LIMIT_PER_GROUP`; `0` disables the application-level daily send limit.
- `PER_MINUTE_LIMIT`; `0` disables the application-level per-minute send limit.
- `HISTORY_KEEP_PER_GROUP`; `0` disables persisted history trimming.
- `USAGE_LOG_KEEP_DAYS`, default 90 days.
- `ai_requests` uses the same `USAGE_LOG_KEEP_DAYS` retention period.
- `SCHEDULED_MESSAGE_HOUR`, process-local hour from 0 to 23, default 10.
- `IMAGE_GEN_DAILY_PER_GROUP`, successful paid image calls per group/day; must be positive when image generation is enabled.
- `AI_PRIMARY_BREAKER_THRESHOLD`, default 0 (disabled); a positive value opens the fallback circuit after that many recent primary failures.

In-memory context is always bounded and lost on restart. SQLite message content is stored only when `FEATURE_PERSISTENT_HISTORY=true`.
Retention housekeeping runs regardless of `FEATURE_SCHEDULER`; that flag controls only optional Profile-owned messages scheduled at `SCHEDULED_MESSAGE_HOUR` in the `TZ` process timezone.

## Feature flags

Every flag accepts `true/false`, `1/0`, `yes/no`, or `on/off`.

The complete list and defaults are maintained in `.env.example`. Invalid boolean spellings fail startup instead of silently becoming false. New features that spend money, transmit additional data, or mutate external state must default to false.

## Feature prerequisites

One-command Genshin UID association uses `FEATURE_GENSHIN_ACCOUNT` with the community master switch and privacy center. No login credentials are required. `GENSHIN_API_TIMEOUT_SECONDS`, `GENSHIN_API_COOLDOWN_SECONDS`, `GENSHIN_API_MAX_PER_GROUP_DAY` and `GENSHIN_API_MAX_PER_USER_DAY` bound public showcase access; association does not perform an ownership check. See [Genshin account operations](genshin-account.md).

| Feature | Additional requirements |
|---|---|
| `FEATURE_MESSAGE_REACTIONS` | NapCat-compatible `set_msg_emoji_like` extension; not part of base OneBot v11 |
| `FEATURE_TEXT_MODERATION` | Use `MODERATION_MODE=observe` to log matches without recall/mute/kick; switch explicitly to `enforce` only after reviewing observations |
| `FEATURE_GROUP_TOOLS` | `ADMIN_QQ`; set `GROUP_TOOL_ACTIONS=mute,kick,recall,title`. Bot role is checked at startup and again before actions; kick requires a 60-second confirmation code |
| `ALLOW_MEMBER_GROUP_TOOLS` | Requires `FEATURE_GROUP_TOOLS=true`; intentionally high risk |
| `FEATURE_TITLE_REQUESTS` | Bot account needs the relevant group permission |
| `FEATURE_GROUP_EVENTS` | `ADMIN_QQ`; enables request/join automation and kick-abuse handling |
| `FEATURE_IMAGE_GENERATION` | `IMAGE_GEN_MODEL`; blank `IMAGE_GEN_API_KEY`/`IMAGE_GEN_BASE_URL` reuse the primary provider |
| `FEATURE_IMAGE_MODERATION` | Independent `AI_IMAGE_REVIEW_MODEL`; blank review key/base reuse the primary provider; `IMAGE_MODERATION_MODE=observe` is non-enforcing |
| `FEATURE_VISION` | A vision-capable primary or `AI_OMNI_*` profile |
| `FEATURE_VIDEO` | `media` extras for a local install; valid `FILE_RELAY_BASE_URL`; optional `DOUYIN_API` |
| `FEATURE_AUDIO_INPUT` | Dots native audio; `media` extras provide local ffmpeg/Whisper fallback when available |
| `FEATURE_MEMORY` | Stores self-reported and model-extracted facts about each speaker in `member_memories`; scope is per group and per user, capped per person, and fully erasable with “忘掉我” |
| `FEATURE_GROUP_MEMORY` | Requires `FEATURE_MEMORY=true` and `ADMIN_QQ`; shared group facts in `group_memories` are written only by model extraction or the configured admin (“群记：”), listed with “群的记忆”, and any member can remove entries mentioning them |
| `FEATURE_DAILY_TOPIC` | One persona-consistent opener per enabled group per day at `DAILY_TOPIC_HOUR` (0-23, default 12); model-generated, seeded deterministic fallback, respects per-group rate limits and skip-once semantics |
| `FEATURE_TTS` | Explicit voice replies (“用语音说X”, “发个语音” replays the last reply); `TTS_PROVIDER=edge` needs the `tts` extra, `TTS_PROVIDER=openai` targets `TTS_BASE_URL`/`TTS_API_KEY` (`TTS_MODEL`, `TTS_VOICE`, e.g. a cloned persona voice); `TTS_MAX_CHARS`/`TTS_RATE_LIMIT_SECONDS`/`TTS_TIMEOUT_SECONDS` bound each request |
| `FEATURE_MJ_REACTION` | Sends the local GIF from `data/mj.gif` once for every message containing `mj` (case-insensitive) or `Midjourney`; `MJ_REACTION_COOLDOWN_SECONDS` (default 0, range 0-3600) can optionally limit each group; no model call |
| Agent web search | `SEARCH_API_KEY`; only `SEARCH_PROVIDER=tavily` is currently implemented |
| `FEATURE_SELF_MAINTAIN` | `self-maintain` extra, `ADMIN_QQ`, Anthropic-compatible settings, and the writable Compose override |
| `FEATURE_COMMUNITY` | Requires `FEATURE_COMMUNITY_PRIVACY=true`; runs versioned migrations and the durable job scheduler on the existing SQLite database |
| Community content features | `FEATURE_HIGHLIGHTS`, `FEATURE_GROUP_REPORTS`, `FEATURE_EVENT_CENTER`, `FEATURE_POLLS`, `FEATURE_ACHIEVEMENTS`, `FEATURE_GROUP_PET`, `FEATURE_KNOWLEDGE_BASE`, `FEATURE_TIME_CAPSULES`, `FEATURE_MINI_GAMES`, `FEATURE_DAILY_WAIFU`, `FEATURE_DAILY_HUSBANDO`, `FEATURE_COLLECTION_BOOK`, `FEATURE_ENCOUNTERS`, `FEATURE_AFFINITY` / `FEATURE_QUOTE_QUIZ`, `FEATURE_EMOJI_QUIZ`, `FEATURE_BIRTHDAYS`, `FEATURE_FATE_TEST`, `FEATURE_GENSHIN_QUIZ`, `FEATURE_MEME_WORKSHOP`, and `FEATURE_VOICE_PERSONA` all require `FEATURE_COMMUNITY=true` |
| `FEATURE_MEME_WORKSHOP` | Requires Pillow/media extras and `FEATURE_IMAGE_MODERATION=true` |
| `TIME_CAPSULE_MEDIA_ARCHIVE` | Requires `FEATURE_TIME_CAPSULES=true`, `FEATURE_IMAGE_MODERATION=true`, and a writable database data directory |

## Community system

Community capabilities are opt-in twice: `FEATURE_COMMUNITY=true` enables the common runtime, then each content feature has its own switch. `FEATURE_COMMUNITY_PRIVACY` defaults true and may not be disabled while the master switch is active. `REPORT_AUTO_PUBLISH` additionally requires `FEATURE_GROUP_REPORTS=true`.

The shared runtime settings are `COMMUNITY_TIMEZONE`, `COMMUNITY_JOB_POLL_SECONDS`, `COMMUNITY_JOB_BATCH_SIZE`, `COMMUNITY_JOB_LEASE_SECONDS`, and `COMMUNITY_AUDIT_KEEP_DAYS`. Feature-specific limits use the `HIGHLIGHT_*`, `REPORT_*`, `EVENT_*`, `POLL_*`, `ACHIEVEMENT_*`, `GROUP_PET_*`, `KNOWLEDGE_*`, `TIME_CAPSULE_*`, `MINI_GAME_*`, `MEME_*`, `VOICE_*`, `WAIFU_*`, `GENSHIN_QUIZ_*`, and `SOCIAL_ACTION_*` variables documented with defaults in `.env.example`. Invalid timezones, ranges, dependencies, media prerequisites, or reminder lists fail strict startup validation.

The complete runtime exposes privacy controls, the highlight museum, daily/weekly reports, the activity center, polls, positive achievements, group-pet seasons, a reviewed knowledge library, durable reminders, persistent mini-games, local meme templates, explicit voice requests, and operator-only `/社区状态`, `/社区任务 …`, and `/社区审计 …`. Media archive requires image moderation; essence sync requires highlights; meme generation requires Pillow plus image moderation. All capabilities remain independently default-off. See [community features](community-features.md), [privacy controls](community-privacy.md), and [operations](community-operations.md).

### Complete community limits

| Area | Variables |
|---|---|
| Polls | `POLL_MAX_ACTIVE_PER_GROUP`, `POLL_MAX_OPTIONS`, `POLL_DEFAULT_DURATION_MINUTES` |
| Achievements | `ACHIEVEMENT_DAILY_XP_CAP`, `ACHIEVEMENT_PUBLIC_BY_DEFAULT` |
| Group pet | `GROUP_PET_SEASON_DAYS`, `GROUP_PET_DAILY_XP_CAP` |
| Knowledge | `KNOWLEDGE_MAX_ITEMS_PER_GROUP`, `KNOWLEDGE_MAX_CONTENT_CHARS` |
| Capsules | `TIME_CAPSULE_MAX_DAYS`, `TIME_CAPSULE_MAX_PER_USER`, `TIME_CAPSULE_MEDIA_ARCHIVE`, `TIME_CAPSULE_MEDIA_MAX_MB` |
| Mini-games | `MINI_GAME_MAX_ACTIVE_PER_GROUP`, `MINI_GAME_DEFAULT_TIMEOUT_SECONDS` |
| Daily waifu | `WAIFU_IMAGE_MAX_MB`, `WAIFU_HISTORY_KEEP_DAYS` |
| Genshin quiz | `GENSHIN_QUIZ_QUESTIONS_PER_GAME`, `GENSHIN_QUIZ_ROUND_SECONDS`, `GENSHIN_QUIZ_REVEAL_GAP_SECONDS`, `GENSHIN_QUIZ_COOLDOWN_SECONDS`, `GENSHIN_QUIZ_SCORE_PER_CORRECT` |
| Meme workshop | `MEME_MAX_IMAGE_MB`, `MEME_RATE_LIMIT_SECONDS`, `MEME_TEMP_KEEP_MINUTES` |
| Voice | `VOICE_MAX_CHARS`, `VOICE_RATE_LIMIT_SECONDS`, `VOICE_DEFAULT_CHARACTER` |
| Proactive actions | `SOCIAL_ACTION_COOLDOWN_SECONDS` |

The Docker image installs the `all` extra. A normal wheel install includes only base chat dependencies; from a checkout use `pip install '.[media]'` or `pip install '.[self-maintain]'` for those optional paths.

### Text moderation policy

With `FEATURE_TEXT_MODERATION=true` and `MODERATION_MODE=enforce`, text is normalized
for full/half width, common traditional/variant characters, repeated characters, and
split-character evasion before classification.

- Severe family curses, real-world threats, privacy threats, and identity abuse are
  recalled immediately and enter the 10-minute / 30-minute / kick ladder.
- Ordinary targeted insults are recalled; a third occurrence inside ten minutes enters
  the formal ladder.
- Explicit political discussion is recalled on the first occurrence, then escalates to
  10-minute mute, 30-minute mute, and kick within a rolling 24-hour window.
- Ambiguous country or region names need political context, so phrases such as “美国服务器”
  or “台湾奶茶” are not classified as political by the contextual rule.
- The configured `ADMIN_QQ` and a group owner are exempt from automatic mute/kick, but the
  bot still attempts to recall their matching message. Ordinary group admins are not exempt.
- Video titles and uploader metadata are checked after a supported share link is resolved.

Image politics remains governed separately by `IMAGE_MODERATION_MODE`. Keep it in
`observe` during the initial production review window before enabling image actions.

`FEATURE_GUN_CODES` is a project-specific extension example. The public repository ships an empty dataset; set `GUN_CODES_PATH` to an operator-maintained JSON file if you enable it. Do not add scraped or third-party data without documenting its provenance and redistribution license.

## Configuration changes

Environment settings are loaded at process start. Restart the bot after changing `.env`; runtime admin commands that alter limits are temporary and do not rewrite `.env`.

For guarded changes, use `python scripts/feature_presets.py plan <preset>` and then
`python scripts/feature_presets.py apply <preset>`. Available presets are
`admin-management`, `moderation-observe`, `moderation-enforce`,
`image-moderation-observe`, `creator`, `community-safe-media`, `community-core`,
`community-release1`, `community-complete`, `video-summary`, and `safe-chat`. Apply creates an environment backup, validates Compose, waits for the
new bot to stabilize, and automatically restores the previous environment if rollout
or permission preflight fails. The `creator` and `community-safe-media` presets refuse
to start without effective image provider settings and enforce a default five successful
images per group/day. `community-safe-media` combines text enforcement, image observation,
vision, and image generation without enabling image punishments.
