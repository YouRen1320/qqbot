# Memory system operations

Two default-off layers share one pipeline:

- `FEATURE_MEMORY` — personal memories. Facts, preferences, and running jokes
  about one speaker, scoped to `(group_id, user_id)`, injected only when that
  person talks in that group.
- `FEATURE_GROUP_MEMORY` — shared group memories. Group events, milestones,
  jokes, and conventions, injected for everyone in that group. Requires
  `FEATURE_MEMORY=true` and `ADMIN_QQ`.

Both store content in the existing SQLite database (`member_memories`,
`group_memories`). No raw chat text is copied; only distilled one-line memories
(4–60 chars from extraction, up to 120 chars from the explicit “记住：”
command) survive the filters below.

## Write paths

Only two gates write memories:

1. **Post-reply extraction** — after a conversational reply, one cheap
   completion (`profile="memory"`) proposes at most two new lines and optional
   rewrites of extraction-authored lines. Personal extraction is per-person
   (10-minute cooldown); group extraction is per-group (30-minute cooldown) and
   also sees the last few ambient chat lines. Anything the model returns is
   validated server-side: owner-scoped ids, secret-shape rejection, normalized
   deduplication, length caps.
2. **The configured admin** — “群记：” writes a group line; “群忘掉：关键词”
   and “群忘掉全部” remove them. All admin actions are audited to
   `admin_log` (visible via `/agent_log group_memory_write` etc.).

Admin-authored group lines are exempt from the 50-line extraction cap and can
never be rewritten by model output; only admin commands delete them.

## Member commands (require @, except confirmations)

| Command | Effect |
|---|---|
| `记住：xxx` | Store a personal memory (this group only) |
| `我的记忆` | Numbered list of the speaker's memories |
| `忘掉我` | Two-step confirm; erases all of the speaker's memories in this group |
| `忘掉：关键词` / `忘掉第N条` | Remove matching personal memories |
| `群的记忆` | List shared group memories (latest 15) |
| `忘掉群里提到我的` | Two-step confirm; removes group lines containing the speaker's card |

Secret-shaped content (`api_key=…`, cookies, passwords) is refused before
insert on every path.

## Grey-release checklist

1. Set `FEATURE_MEMORY=true` for one group first; restart and verify the help
   menu line appears.
2. Watch cost: `/cost` shows extraction under the `memory` profile, separate
   from ordinary chat.
3. Watch volume and quality: `/memory_stats` per-group overview, then
   `/memory_stats <gid>` to spot-check recent lines. Extraction writing
   personal details into group lines or nonsense lines means tightening the
   rollout (turn the feature back off; stored lines stay inspectable).
4. Seed group context as admin with a few `群记：` lines, then enable
   `FEATURE_GROUP_MEMORY=true`.
5. Announce the erasure commands in the group; `忘掉我` is the one members
   care about.

## Retention and erasure

- Personal memories: capped at 30 per person per group; oldest pruned on
  insert. No time-based expiry — pruning is count-based.
- Group extraction lines: capped at 50 per group; admin lines unlimited.
- `忘掉我` erases all personal lines for that person in that group.
- `群忘掉全部` (admin, confirmed) erases all group lines including admin ones.
- Full reset for a group: both commands, or delete rows from the two tables
  directly while the bot is stopped.

## Related settings

| Variable | Meaning |
|---|---|
| `FEATURE_MEMORY` | Personal memory layer |
| `FEATURE_GROUP_MEMORY` | Shared group layer (requires the above) |
| `AI_TIMEOUT_SECONDS` | Per-attempt model timeout used by extraction too |

Daily topics (`FEATURE_DAILY_TOPIC`) consume group memories as generation
context when both features are on.
