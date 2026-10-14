# Deployment

See [quick start](../README.md) for bundled Compose services and [migration](../CHANGELOG.md) for existing installations. Set `BOT_UID` and `BOT_GID` to the non-root owner of `data/`.

## Base Docker deployment

The base `compose.yaml` uses:

- a non-root process;
- a read-only container root;
- dropped Linux capabilities;
- writable storage only for `data/` and the `/tmp` tmpfs;
- loopback-only port binding unless explicitly changed;
- a deep health check covering the listener, free disk space, SQLite read/write,
  QQ API probes, effective group membership, and durable jobs targeting disabled groups;
- an outbound-ledger gate that rejects a missing ledger or a message left in
  `sending` for more than `HEALTHCHECK_OUTBOUND_SENDING_STALE_SEC` (600 seconds by default);
- an AI-request-ledger gate that verifies the privacy-safe performance table was migrated;
- bounded `json-file` log rotation.

The health check defaults to requiring 1 GiB free on the filesystem that holds
`QQBOT_DB_PATH`. The application writes non-secret runtime state to
`QQBOT_HEALTH_STATE_PATH` after probing the QQ identity, group list, and live
group-member APIs with bounded concurrency. At least one enabled group must be
joined and answer a live member probe; an individual missing group or failed
member API is a group warning rather than a core session failure. This detects
an expired QQ session even when the reverse
WebSocket and Python listener still appear connected. The thresholds are
configurable with `HEALTHCHECK_MIN_FREE_BYTES`, `HEALTHCHECK_STATE_STALE_SEC`,
`HEALTHCHECK_QQ_PROBE_INTERVAL_SEC`, `HEALTHCHECK_QQ_PROBE_TIMEOUT_SEC`, and
`HEALTHCHECK_OUTBOUND_SENDING_STALE_SEC`.

Runtime-state schema 2 also records per-group `group_send_status` and
`group_warnings`, including the bot's own mute expiration. The outbound gateway
rejects a confirmed missing or muted group before claiming a send, but does not
infer restrictions from a pending, disconnected, or stale snapshot. A failed
member probe leaves that group's capability unknown. Blocked logical delivery
keys are not replayed automatically after recovery, and ambiguous adapter
outcomes remain `uncertain`. Diagnostics store only the exception class and
numeric OneBot `retcode`, never the remote error payload. The healthcheck still
accepts schema 1 state, while keeping its `qq_api_ok` requirement; schema 2 also
requires a fresh successful live probe.

The `outbound_deliveries` and `ai_requests` tables are created additively during
normal SQLite startup. Successful outbound rows are retained for 30 days,
definitive failures and blocked sends for 90 days, and ambiguous outcomes for
180 days. AI request metadata follows `USAGE_LOG_KEEP_DAYS`. Rolling back the
application does not require a reverse migration; older versions ignore both tables.

Ordinary chat uses one unified policy. `AI_ROUTING_V2_ENABLED` is still accepted
in existing environments, but changing it does not switch conversation behavior.
Use an application image rollback for a regression, as described below.

Run:

```bash
docker compose config --quiet
docker compose up -d --build
docker compose ps
```

## Chat quality rollout and rollback

Before rollout, take a consistent SQLite backup and preserve the current
environment, Compose configuration, and healthy application image reference.
Keep deployment-specific backup locations and operational identifiers outside
the public repository. Deploy through the normal image and health-gate process.

SQLite startup adds `chat_exchanges`, `chat_thread_closures`, and the
`exchange_id`, `delivery_status`, and `addressing` columns on `dialogue_turns`.
No archive rows are deleted or assigned invented delivery receipts. Existing
assistant turns receive `legacy_unknown` and are excluded from automatic context
restoration; only an explicitly requested archive search may use their labeled,
unverified text. New generated exchanges without a final receipt are marked
`interrupted` at startup and are never replayed.

Verify container health, SQLite integrity, and the additive schema after rollout.
Confirm that private `/status` reports the unified policy. Automated pipeline
tests exercise addressing, thread expiration, stop handling, output guards, and
delivery correlation; live QQ behavior and conversational quality require
separate observation. A healthy container alone does not verify those outcomes.
The existing scheduled PNG news workflow remains outside this chat change.

If a regression occurs, restore the previous healthy application image while
keeping the current database. Older code can ignore the additive columns and
tables; it resumes its own conversation behavior. Do not overwrite the database
with a pre-rollout backup merely to roll back code, because that would discard
messages and other state written since rollout. Database restoration is a
separate recovery action with its own data-loss assessment. No reverse migration
or archive purge is part of this rollout. See [chat quality](chat-quality.md).

## Guarded group switching

Do not edit `ENABLED_GROUPS` directly in production. The host-side switch tool
validates that the current QQ session is healthy and that the bot has joined
every target group, then backs up `.env` and SQLite, stops the scheduler,
cancels active jobs for removed groups, recreates the bot, and waits for the
deep health gate. Any failure restores both configuration and database. Set
`TARGET_GROUP_ID` to the target numeric group ID before using these examples.

```bash
python3 /opt/qqbot/scripts/switch_groups.py plan "$TARGET_GROUP_ID"
python3 /opt/qqbot/scripts/switch_groups.py apply "$TARGET_GROUP_ID"
```

The plan command is read-only. Backups are written under
`data/feature-backups/`.

## OneBot / NapCat

Configure a reverse WebSocket client to connect to `/onebot/v11/ws` and use the same access token as `ONEBOT_ACCESS_TOKEN`.

Network options:

- Same host: keep `QQBOT_BIND_HOST=127.0.0.1`.
- Another trusted host: bind a private interface address and restrict it with a firewall.
- Another container: place both services on an explicitly managed private Docker network.

Do not expose the listener directly to the public internet. NapCat state, QQ files, tokens, and login databases must remain outside this repository and image.

`PORT` is the listener inside the container; `QQBOT_BIND_PORT` is the host port. Compose maps the latter to the former, so either value may be changed independently.

NapCat has its own restrictive license. Compose pulls the image separately.

## Media

Install the `media` optional dependency group when not using the provided all-features image. `DOUYIN_API` may point to a separately operated compatible sidecar.

`FILE_RELAY_BASE_URL` must be reachable from the OneBot implementation, because that process fetches relayed video bytes from the bot. `127.0.0.1` works only when the OneBot process sees the same host loopback and published port. For separate containers, use an explicitly managed private network and a service name or other private address; do not make the relay public merely to connect the containers.

Do not use an unpinned `:latest` image in a production deployment. Choose an upstream version or immutable digest after reviewing its release and license. Cookie-bearing sidecar configuration belongs outside Git.

## Experimental self-maintenance

Read `SECURITY.md`, then use both Compose files only if you accept the risk:

```bash
docker compose -f compose.yaml -f compose.self-maintain.yaml up -d --build
```

The override makes the source mount writable. `FEATURE_SELF_MAINTAIN=true` and an Anthropic-compatible key are still required.

The host watchdog is a separate opt-in:

- `QQBOT_MAINTAIN_AUTO_COMMIT=0` by default;
- `QQBOT_MAINTAIN_AUTO_PUSH=0` by default;
- only paths recorded under `src/qqbot_app/plugin/` are eligible for staging.

The watchdog requires Bash, Python 3, and Docker Compose on the host; Git is required only for auto-commit/push. The backup script can use `sqlite3` for a consistent online snapshot and otherwise creates a clearly named raw copy. Both scripts require absolute host root paths and reject unsafe root destinations.

Host-side script settings are intentionally not part of the bot container `.env` contract:

| Variable | Purpose |
|---|---|
| `QQBOT_ROOT` | Host checkout root used by backup/watchdog scripts (default `/opt/qqbot`) |
| `QQBOT_BACKUP_ROOT` | Backup destination root |
| `QQBOT_BACKUP_RETENTION_DAYS` | Dated backup retention, default 14 |
| `QQBOT_BACKUP_SECRETS` | Include `.env` and cookies only when explicitly set to `1` |
| `QQBOT_BACKUP_LOG` | Backup script log path |
| `QQBOT_MAINTAIN_LOG` | Watchdog log path |
| `QQBOT_COMPOSE_SERVICE` | Compose service to restart, default `bot` |
| `QQBOT_MAINTAIN_AUTO_COMMIT` / `QQBOT_MAINTAIN_AUTO_PUSH` | Separate Git mutation opt-ins, both default 0 |

## Backup and restore

`scripts/backup.sh` backs up SQLite consistently when the `sqlite3` CLI is available. Secrets and cookies are excluded unless `QQBOT_BACKUP_SECRETS=1`.

Test restore procedures on a separate directory. Backups containing `.env` or cookies should be encrypted and access-controlled.

## Community rollout

Leave `FEATURE_COMMUNITY=false` during the first deployment of complete community code. The recommended rollout is:

1. Back up SQLite and deploy with every community flag off; verify ordinary chat and container health.
2. Enable only `FEATURE_COMMUNITY=true` and `FEATURE_COMMUNITY_PRIVACY=true`; verify `/社区状态`, `/隐私状态`, export, and migration status.
3. Enable highlights with media archive and essence sync off.
4. Enable reports in preview/manual-publication mode (`REPORT_AUTO_PUBLISH=false`).
5. Enable the activity center and test durable reminders across a restart.
6. Enable polls and achievements; verify ties do not execute actions and progress is event-idempotent.
7. Enable the group pet; observe the daily XP caps before adding a season.
8. Enable the knowledge library and text-only capsules. Add capsule media only after image moderation is stable.
9. Enable mini-games after enough opt-in highlights exist.
10. Enable the meme workshop only with Pillow and image moderation. Enable explicit voice only after the deployed OneBot implementation supports the required voice API.
11. Only after a preview period, consider automatic report publication.

Complete community migrations are forward-only and transactional. Application rollback does not automatically remove new tables; this is intentional so rollback cannot destroy polls, events, reminders, or public history. Restore the pre-change database backup only when a migration itself must be reversed.

Every subfeature is independently reversible by turning off its flag. `FEATURE_COMMUNITY=false` stops community matchers, report capture and new job claims while retaining data. Operational commands, failure recovery, staged configuration and verification are documented in [community operations](community-operations.md).
