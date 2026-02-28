# Knowledge agent

## Purpose and boundaries

The accepted B design separates grounded knowledge/news tasks from casual chat.
Ordinary conversation keeps the existing playful, short-reply policy. Grounded
tasks retrieve evidence, check its scope, generate an answer, and validate its
citations before passing the answer to the existing delivery path. This document
describes the implementation and operating limits; it is not a production rollout
or live QQ quality report.

`agent_runtime` uses a LangGraph workflow and LangChain message/document
contracts. The workflow has no QQ transport or management tools. Its caller owns
credentials, retrieval, authorization, current-thread checks, and final delivery.
No evidence, unknown citations, an unregistered answer URL, a superseded thread,
timeout, or cancellation prevents a usable answer from being sent.

## Knowledge and news sources

Knowledge retrieval reads active items from the existing group knowledge library.
Both the community master switch and `FEATURE_KNOWLEDGE_BASE` must remain enabled
for knowledge questions. Frozen-news questions are independently available.
It chunks source content with overlap and returns group-scoped evidence with
stable citation IDs and source metadata. Retrieval does not turn arbitrary chat
archives into a new shared knowledge corpus. The workflow checks group ownership
again before model input. Source edits/removals invalidate derived text and vector
records; the adapter must also recheck evidence visibility before delivery.

Keyword retrieval works without an embedding provider. Configuring a real
OpenAI-compatible embedding endpoint enables semantic retrieval alongside keyword
matching; their rankings are combined. Missing embedding configuration leaves the
keyword path available. Embedding timeout, invalid vectors, or provider failure
falls back to keyword results and records the semantic outcome in diagnostics.
A keyword miss is not replaced with unrelated recent material. Semantic retrieval
is bounded and can still miss relevant sources; it is not a guarantee of recall.

Frozen news is selected by a confirmed `sent` daily-news receipt for the requesting
group. A globally ready/published edition alone does not prove that this group
received it. An explicit quoted message uses its exact signed OneBot message ID;
failure to find that receipt does not fall back to another edition. A requested
day restricts the selection to that edition. Item numbers retain the order shown
in the PNG; if the latest edition has only two items, asking for its third item
does not select an older edition's third item.

Explaining an already-sent item uses its frozen summary, source-owned supporting
quotes, original URL, event date, and reporting window. The editor's impact text
is labeled as opinion. The reporting window does not establish current status.
Asking to verify truth or find newer developments requires fresh search evidence;
an old edition may supply context, but cannot stand in for that lookup. Rewriting
or explaining supplied content alone does not imply a new search request.
Missing tables, cleaned-up editions/receipts, malformed payloads, and items
without usable source URLs provide no news evidence. Retrieval does not prepare
or publish a new daily edition as a side effect.

The news bridge is `get_sent_edition(group_id, reply_message_id=0, day="")`,
which returns a `SentEdition` or `None`, followed by
`item_documents(edition, item_number=None)`. Each document keeps the group,
edition ID, original `item:<number>` identity, reporting window, and source URL
when adapted into workflow evidence.

## Configuration and request budgets

The feature is explicitly default-off. `KNOWLEDGE_AGENT_GROUPS` must be a subset
of `ENABLED_GROUPS`; an empty value inherits the enabled-group allowlist after
the master switch is enabled. Use an explicit subset for a production pilot.
Knowledge submissions, scheduled news, search, group mutations, and privacy
controls retain their own settings. This switch does not enable those separate
features or authorize background messages.

| Setting | Default | Purpose |
|---|---|---|
| `FEATURE_KNOWLEDGE_AGENT` | `false` | Enable the grounded-task adapter |
| `KNOWLEDGE_AGENT_GROUPS` | empty | Optional narrower group scope |
| `KNOWLEDGE_AGENT_TIMEOUT_SECONDS` | `45` | Logical workflow deadline; range 10–90 seconds |
| `KNOWLEDGE_AGENT_MAX_CONCURRENCY` | `2` | Per-process active task limit; range 1–4 |
| `KNOWLEDGE_AGENT_MAX_EVIDENCE` | `5` | Knowledge-library retrieval limit; range 1–8 |
| `KNOWLEDGE_AGENT_MAX_OUTPUT_TOKENS` | `700` | Answer generation budget; range 100–1500 |
| `KNOWLEDGE_AGENT_CHECKPOINT_PATH` | beside the application DB, `knowledge-checkpoints.db` | Dedicated SQLite checkpoint file |
| `KNOWLEDGE_AGENT_CHECKPOINT_KEEP_HOURS` | `24` | Checkpoint age budget; range 1–168 hours |
| `RAG_EMBEDDING_BASE_URL` | empty | OpenAI-compatible embedding base URL |
| `RAG_EMBEDDING_API_KEY` | empty | Dedicated embedding credential |
| `RAG_EMBEDDING_MODEL` | empty | Actual embedding model |

The three embedding settings are all-or-none. Credentials stay in the deployment
environment; they do not enter document metadata or vector-cache identity.
Model credentials and provider routes remain controlled by the existing AI
configuration. An embedding model is a separate capability from text completion.
When enabled, embeddings send the query and selected knowledge chunks to the
configured embedding endpoint; without that configuration, keyword retrieval
requires no embedding request.

The selected initial rollout leaves the embedding settings empty and uses keyword
retrieval. This document describes the implementation; verify deployed feature
settings, initialization, and provider behavior separately for each release.

The workflow rejects excess concurrent work as `busy` rather than retaining an
unbounded queue. Each task has its own ID/checkpoint thread and checks its original
conversation before and after work. Retrieval also has independent document,
chunk, vector-dimension, batch, cache, and timeout caps. The default embedding
timeout is 8 seconds, with at most 48 chunks newly embedded per retrieval request;
the workflow deadline still bounds the complete task.
The adapter keeps an admission slot through source revalidation, transport, and
receipt settlement, with a total deadline of the workflow setting plus 20 seconds
(65 seconds by default). Busy notifications have a separate five-second cap and
still use the existing QQ quotas. Ordinary chat and fresh-news search retain their
own budgets. A transport cancelled at the deadline has an unresolved outcome and
must not be automatically resent.

The QQ adapter gives the workflow a separate cap of 8 evidence chunks and 24000
characters, with at most 3000 characters per chunk. This accommodates up to eight
numbered news items. Knowledge-library retrieval still uses
`KNOWLEDGE_AGENT_MAX_EVIDENCE`, defaulting to 5; the graph's larger cap does not
increase that retrieval limit.

## Delivery, checkpoints, and privacy

`WorkflowResult.status='ready'` means the generated answer passed citation checks.
It does not mean QQ received it. Final output goes through the shared
`chat_reply`/outbound path; only a `sent` receipt enters assistant dialogue.
Knowledge-mode replies do not trigger automatic member or group profile
extraction: the shared `memory_hook` accepts only `casual`, `detailed`, and `tool`
modes. Failed, blocked, uncertain, or interrupted output does not become evidence
that the bot has already replied.
Before attempting transport, the graph records a durable delivery-attempt
reservation. A confirmed receipt settles that reservation as delivered; an
ambiguous receipt records uncertain. A crash before settlement therefore cannot
turn the generated checkpoint into permission for another send.

Checkpoint state may include the question, evidence, and generated text.
Persistent checkpoints follow `FEATURE_PERSISTENT_HISTORY`; with text persistence
disabled, they stay in memory with a 50-task retention cap and are not written to
disk. Persistent operation uses a separate SQLite file with a 500-task retention
cap. Both modes use the configured age budget, defaulting to 24 hours.
Cleanup runs at initialization, before tasks, and every 15 minutes; it removes
snapshots and pending writes while avoiding active tasks, so these budgets are
not an exact deletion deadline. Treat checkpoint state as private chat data when
backing up or exporting it. Stage telemetry contains anonymous task IDs, phase,
status, latency, and evidence counts; it does not contain query/answer text or
member/group identifiers.
The retention index contains group/user scope for deletion, but no source text.
The existing community-profile clear hook cancels current evidence handlers and
removes that group's derived checkpoints and follow-up cache. It deliberately
clears the whole group's task cache because a member's submitted source may have
been used by other members; source records and delivery/history ledgers keep
their existing deletion rules. This also clears an existing checkpoint file when
the Agent has been disabled. Snapshot backups and previously exported copies
are outside the live clear hook, and require their own retention handling.

`scripts/backup.sh` includes a checkpoint snapshot only when its host-side file
exists. Its default is `$ROOT/data/knowledge-checkpoints.db`, where `ROOT` comes
from `QQBOT_ROOT` (default `/opt/qqbot`). Set `QQBOT_CHECKPOINT_DB_PATH` to an
absolute host path when the runtime's `KNOWLEDGE_AGENT_CHECKPOINT_PATH` maps to a
different file. An absent file produces no checkpoint backup and is not created
by the backup script. Backup directories use mode `0700` and files use `0600`.

Checkpoint backup uses SQLite `.backup` for a consistent snapshot. A missing
`sqlite3` executable or failed checkpoint snapshot makes the script fail; it does
not fall back to copying the checkpoint file, and an existing successful snapshot
is preserved. The application database retains its existing `.raw` copy fallback.
Each SQLite `.backup` snapshot is independently consistent; the backups are not
atomic across the application and checkpoint databases.

The backup script's `QQBOT_BACKUP_RETENTION_DAYS` defaults to 14 days. Backup copies
can therefore outlive the live store's default 24-hour age budget. Live checkpoint
cleanup does not delete backups or exports; their retention must be managed
separately. The 24-hour setting does not promise deletion of every copy.

The runtime exposes low-level `inspect`, `resume`, and cancellation APIs for
explicit callers. There is no QQ command or automatic restart recovery channel
for them. Recovery still requires the originating conversation to be current;
after restart that check is not a supported promise of continued work. Cancelled,
superseded, delivery-attempted, confirmed-delivered, and uncertain-delivery tasks must not be replayed
into a new QQ send. Keeping a checkpoint does not authorize background follow-up
or guarantee cross-restart continuation.

## Production pilot and future scaling

The supported deployment is one bot process with a dedicated SQLite checkpoint
store, bounded concurrency, and short retention. Start with a named subset of
enabled groups and observe timeout/busy/no-evidence/citation outcomes separately
from transport results. Verify the deployed feature settings, checkpoint path and
cleanup, source isolation, and receipt handling before expanding the pilot.
Automated tests and synthetic model calls do not establish real group quality,
provider availability, or restart recovery behavior.

For a future multi-instance deployment, the engineering recommendation is a
shared durable checkpoint backend such as PostgreSQL, distributed task ownership
and concurrency budgets, shared idempotent delivery state, and explicit recovery
authorization. That is a separate migration: move checkpoint state or expire it
deliberately, preserve delivery/cancellation tombstones, validate scope and
recovery, and keep the single-instance deployment available for rollback. SQLite
and an in-process semaphore are not a distributed task coordinator. No such
multi-instance migration is included here.

## Compatibility, rollback, and non-goals

Existing knowledge-library records, frozen daily editions, chat archives, and
outbound ledgers are retained. Derived retrieval tables and the separate
checkpoint store add state without rewriting historical delivery evidence.
Unknown legacy assistant delivery remains unknown. Turning off
`FEATURE_KNOWLEDGE_AGENT` stops this adapter without deleting source data;
application-image rollback preserves the databases. Database restoration is a
separate operation with potential loss of newer state.

Compatibility compromises are retaining the existing knowledge/news storage
contracts and provider configuration, and building derived indexes alongside them.
The existing `AI_ROUTING_V2_ENABLED` setting remains parseable but does not select
a legacy chat mode. No automatic migration to a different storage service is
implied.

Deliberate non-goals include training a model on private chats, importing all old
chat text as knowledge, removing legacy archives, altering scheduled PNG news,
adding destructive agent tools, replacing moderation/community features, adding
an automatic background task scheduler, or promising exhaustive retrieval and
complete factual accuracy. Citation validation checks registered references and
URLs; it cannot prove that every sentence follows from its cited evidence.
