# Privacy and data flow

Operators are responsible for informing group members and complying with applicable platform rules and law.

## Local data

- In-memory context stores recent messages until restart.
- SQLite stores message content only when `FEATURE_PERSISTENT_HISTORY=true`.
- Usage and administrative audit records may still be stored for enabled features.
- Outbound delivery auditing stores the channel, numeric target, internal source label, status, attempt count, returned message ID, timestamps, and a SHA-256 payload digest. It does not store message text, prompts, files, images, audio, credentials, or model reasoning.
- AI request telemetry stores a request ID, group ID, route mode, requested/final profile and model, status, latency, attempt/fallback counts, token totals, a bounded error type, and a timestamp. It does not store user IDs, prompts, replies, provider URLs, credentials, media, or model reasoning, and follows `USAGE_LOG_KEEP_DAYS` retention.
- When the community master switch is enabled, per-group privacy preferences, sanitized audit records, durable jobs, delivery claims and domain-event metadata are stored in the same SQLite database. Enabled features may additionally store bounded report buffers, public highlight snapshots, activity participation, votes, positive achievement progress, group-pet ledgers, reviewed knowledge items, reminders, game sessions and media-usage counters. Audit details exclude raw private messages, preference values, credentials and model reasoning.
- Logs may contain group IDs, user IDs, message excerpts, URLs, tool arguments, and provider errors.

Keep `data/`, container log storage, cookies, and backups private. Project runtime data is ignored by Git and Docker build context but remains sensitive on disk.

## External transmissions

Depending on enabled features, the application can send:

- prompts, current messages, and recent context to chat providers;
- image URLs or image content to vision, moderation, or image providers;
- downloaded frames and metadata to multimodal providers;
- search queries to a search provider;
- video URLs and cookies to an optional media sidecar;
- explicit voice text and a configured character identifier to the OneBot/NapCat voice capability;
- logs, recent chat history, and source code to the self-maintenance provider.

Review each provider's retention, training, regional processing, and account terms before use.

The example configuration sets `LITELLM_LOCAL_MODEL_COST_MAP=true`, so importing the model client does not fetch a remote pricing map from GitHub during startup.

## Recommended minimum

- Keep persistent history off unless it provides a clear benefit.
- Limit the group allowlist.
- Use provider keys dedicated to this bot with spending limits.
- Avoid sensitive personal data in prompts and profiles.
- Establish a retention and deletion process for data, logs, and backups.
- Before enabling community content features, publish the group-facing opt-out commands and test `/导出我的社区数据` and `/清除社区画像` in that group. Report buffers must follow `REPORT_MESSAGE_RETENTION_DAYS`; activity/capsule reminders and proactive social actions must honor `allow_proactive_interaction` and never use `@all`. Meme and capsule images require explicit archive/review settings and safe cleanup.
- Disable self-maintenance in environments where source or chat data cannot leave the host.

Community privacy is scoped by both group and user: a choice made in one group does not silently change another group. Safety enforcement and minimal management audit are not deleted by the derived-profile clear command. See [community privacy](community-privacy.md) for the exact controls and boundaries.
