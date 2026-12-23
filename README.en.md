# NoneBot AI Group Assistant

Optional [daily AI news](docs/ai-news.md) combines official feeds and bilingual search with evidence checks, frozen editions, durable delivery keys, and administrator-only private previews. Enable it independently with `FEATURE_AI_NEWS`.

[简体中文](README.md) | English

A profile-driven AI group assistant built with NoneBot2 and OneBot v11. It combines conversational context, provider fallback, optional image/video features, moderation, group tools, and an experimental self-maintenance workflow.

> Status: alpha. The default configuration is intentionally conservative: it replies only when addressed or given an explicit local command, does not persist chat history, and disables every state-changing or costly optional feature.

## Why this repository exists

- Reuse one maintained application across multiple bot identities by changing a Profile instead of editing business code.
- Give new operators a documented, reproducible path from a clean clone to a running bot.
- Keep secrets, QQ/NapCat state, production logs, and personal deployment details outside source control and Docker images.

## Safe defaults

The following capabilities are **off until explicitly enabled**:

- passive interjections and scheduled messages;
- persistent group chat history;
- text and image moderation actions;
- self-service titles and group event automation;
- LLM group-management tools;
- image generation, vision, and video parsing;
- member and shared group memories, daily group topics, and TTS voice replies;
- AI self-maintenance, automatic Git commits, and pushes.

`ENABLED_GROUPS` is also required, so a missing allowlist cannot accidentally activate the bot in every group.

## Quick start with Docker

Prerequisites:

- Docker with Compose v2;
- an OpenAI-compatible chat API;
- an external OneBot v11 implementation such as NapCat, configured separately.

```bash
cp .env.example .env
```

Edit at least these values in `.env`:

```dotenv
ENABLED_GROUPS=100000001
AI_PRIMARY_API_KEY=replace-me
AI_PRIMARY_BASE_URL=https://api.openai.com/v1
AI_PRIMARY_MODEL=gpt-4.1-mini
ONEBOT_ACCESS_TOKEN=replace-me
```

Start the bot:

```bash
mkdir -p data
# Give the non-root container user write access to data, or set BOT_UID and BOT_GID.
docker compose up -d --build bot
docker compose logs -f bot
```

After the OneBot client reports a successful reverse WebSocket connection, mention the bot in a group listed in `ENABLED_GROUPS`. If startup exits, the strict validation error names every missing or malformed setting.

The base Compose file binds to `127.0.0.1:8080`. Point the OneBot reverse WebSocket client at:

```text
ws://127.0.0.1:8080/onebot/v11/ws
```

If OneBot runs on another host or container, set `QQBOT_BIND_HOST` deliberately and protect the port with a firewall and matching access token. See [deployment](docs/deployment.md).

## Optional features

| Feature | Environment variable | Default | Notes |
|---|---|---:|---|
| Passive chat | `FEATURE_PASSIVE_CHAT` | off | Allows keyword/probability interjections and repeat-following |
| QQ message reactions | `FEATURE_MESSAGE_REACTIONS` | off | Uses a non-standard NapCat extension API |
| Persistent history | `FEATURE_PERSISTENT_HISTORY` | off | Stores recent message content in SQLite |
| Local text moderation | `FEATURE_TEXT_MODERATION` | off | Applies the bundled policy to input/output/image prompts and may recall, mute, or kick members |
| Image moderation | `FEATURE_IMAGE_MODERATION` | off | `IMAGE_MODERATION_MODE=observe` logs only; enforce may act |
| Group Agent tools | `FEATURE_GROUP_TOOLS` | off | Mutating tools remain administrator-only by default |
| Grounded knowledge/news Agent | `FEATURE_KNOWLEDGE_AGENT` | off | LangGraph evidence workflow, group-isolated RAG, checked citations; see [knowledge Agent](docs/knowledge-agent.md) |
| Member Agent mutations | `ALLOW_MEMBER_GROUP_TOOLS` | off | High-risk compatibility switch; not recommended |
| Self-service titles | `FEATURE_TITLE_REQUESTS` | off | Supports “头衔帅哥” and “帅哥头衔”, with or without @ |
| Group events | `FEATURE_GROUP_EVENTS` | off | Handles invites, friend requests, joins, and kick abuse |
| Image generation | `FEATURE_IMAGE_GENERATION` | off | Media credentials may reuse the primary provider |
| Vision | `FEATURE_VISION` | off | Sends image URLs/content to the multimodal provider |
| Native audio input | `FEATURE_AUDIO_INPUT` | off | Dots audio understanding with ephemeral local transcription fallback |
| TTS voice replies | `FEATURE_TTS` | off | Explicit “用语音说/发个语音” requests; `edge` free voices (`tts` extra) or any OpenAI-compatible `/audio/speech` endpoint such as SiliconFlow CosyVoice2 with a cloned persona voice |
| MJ topic GIF | `FEATURE_MJ_REACTION` | off | Sends the operator-provided GIF in `data/mj.gif` once per matching MJ/Midjourney message; optional per-group cooldown; no model call |
| Video | `FEATURE_VIDEO` | off | Install media extras; sidecar is external |
| Profile scheduled messages | `FEATURE_SCHEDULER` | off | Sends matching messages at `SCHEDULED_MESSAGE_HOUR`; set `TZ`; retention always runs |
| Daily group topic | `FEATURE_DAILY_TOPIC` | off | One persona-consistent opener per group per day at `DAILY_TOPIC_HOUR`; model-generated with a seeded fallback |
| Member long-term memory | `FEATURE_MEMORY` | off | Self-reported and extracted facts about the speaker only; per group and per user, with “忘掉我” erasure |
| Shared group memories | `FEATURE_GROUP_MEMORY` | off | Group events/jokes/conventions for the whole group; written only by extraction or the configured admin; requires `FEATURE_MEMORY`; see [memory operations](docs/memory.md) |
| Static data query | `FEATURE_GUN_CODES` | off | Project-specific extension; public dataset is empty |
| Self-maintenance | `FEATURE_SELF_MAINTAIN` | off | Experimental; read [SECURITY.md](SECURITY.md) first |
| Community foundation | `FEATURE_COMMUNITY` | off | Requires its privacy center; content features are independently gated |
| Genshin UID association and image panels | `FEATURE_GENSHIN_ACCOUNT` | off | One-command UID association, public showcase only, no cookies; see [Genshin accounts](docs/genshin-account.md) |
| Highlights / reports / events | `FEATURE_HIGHLIGHTS` / `FEATURE_GROUP_REPORTS` / `FEATURE_EVENT_CENTER` | off | Roll out separately |
| Polls / achievements / group pet | `FEATURE_POLLS` / `FEATURE_ACHIEVEMENTS` / `FEATURE_GROUP_PET` | off | Deterministic facts and positive-only progression |
| Knowledge / capsules / games / daily waifu / daily husbando / collection book / encounters / emoji quiz / affinity / birthdays / fate test / Genshin quiz | `FEATURE_KNOWLEDGE_BASE` / `FEATURE_TIME_CAPSULES` / `FEATURE_MINI_GAMES` / `FEATURE_DAILY_WAIFU` / `FEATURE_DAILY_HUSBANDO` / `FEATURE_COLLECTION_BOOK` / `FEATURE_ENCOUNTERS` / `FEATURE_AFFINITY` / `FEATURE_QUOTE_QUIZ` / `FEATURE_EMOJI_QUIZ` / `FEATURE_BIRTHDAYS` / `FEATURE_FATE_TEST` / `FEATURE_GENSHIN_QUIZ` | off | Group-scoped storage and durable jobs |
| Meme workshop / explicit voice output | `FEATURE_MEME_WORKSHOP` / `FEATURE_VOICE_PERSONA` | off | Media prerequisites and rate limits apply |

The full environment reference is in [configuration](docs/configuration.md).
See [community features](docs/community-features.md) for scope, privacy controls, commands, and rollout. The complete ecosystem implements highlights, reports, events, general polls, positive achievements, group-pet seasons, a reviewed knowledge library, durable capsules, persistent mini-games, local meme templates, and explicit voice requests. Every capability remains off by default and independently gated.

## Customize the bot identity

The bundled generic profile lives in `src/qqbot_app/profiles/default`. A profile contains:

- `profile.toml`: display name, aliases, trigger probabilities, and welcome messages;
- `personality.txt`: system persona;
- `agent_tools_hint.txt`: tool-use behavior;
- `self_portrait_prompt.txt`: optional generated self-image identity.

Create a separate profile without editing Python:

```bash
cp -R src/qqbot_app/profiles/default profiles/mybot
```

For Docker, set:

```dotenv
QQBOT_PROFILE_DIR=/app/profiles/mybot
```

The `profiles/` directory is mounted read-only by Compose. Do not put API keys, QQ IDs, or cookies in a profile.

## Project layout

```text
src/qqbot_app/
├── app.py                 # NoneBot application factory
├── config.py              # typed environment configuration and feature flags
├── profile_loader.py      # profile boundary
├── profiles/default/      # bundled generic identity
├── community/             # full community ecosystem and durable jobs
└── plugin/                # orchestration, delivery, media context, and feature modules
tests/                     # pytest regression and security tests
docs/                      # architecture, configuration, deployment, privacy
scripts/                   # optional host-side backup and experimental watchdog
```

There is one authoritative source tree: `src/qqbot_app`. Persistent runtime data belongs in `data/`, which is ignored by Git and Docker build context. Container logs use standard output with Compose rotation limits.

## Local development

Python 3.11 or 3.12 is supported.

```bash
uv sync --all-extras --frozen
uv run pytest
uv run ruff check .
uvx pip-audit==2.10.1 --no-deps -r requirements.lock --progress-spinner off
```

Run with local environment variables:

```bash
cp .env.example .env
uv run qqbot
```

## Security and privacy

- Never commit `.env`, NapCat state, QQ databases, cookies, logs, or production backups.
- Docker copies only the application manifest, entry point, and `src/`; it does not use `COPY . .`.
- The container runs as a non-root user with dropped Linux capabilities and a read-only root filesystem in the base profile.
- Enabling an AI feature can send text, images, video frames, search queries, or code to external providers.
- Self-maintenance can rewrite source code and is not part of the safe base deployment.

Read [SECURITY.md](SECURITY.md) and [privacy](docs/privacy.md) before enabling privileged features.

## NapCat and third-party boundaries

NapCat is an external runtime dependency and is **not bundled or relicensed by this project**. Its current repository uses a Limited Redistribution License containing non-commercial and redistribution restrictions. Review the [NapCat license](https://github.com/NapNeko/NapCatQQ/blob/main/LICENSE) yourself before use.

NoneBot2 is MIT-licensed, LiteLLM's non-enterprise code is MIT-licensed, and the optional Douyin/TikTok sidecar is Apache-2.0. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Contributing

Read [CONTRIBUTING.md](CONTRIBUTING.md). Security issues should be reported privately as described in [SECURITY.md](SECURITY.md).
