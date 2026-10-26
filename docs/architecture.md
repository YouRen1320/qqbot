# Architecture

## Boundaries

The application is a modular monolith with four explicit boundaries:

1. **Application** — initializes NoneBot, validates configuration, and loads one plugin package.
2. **Profile** — owns the bot's identity, aliases, prompt, and visual self-description.
3. **Feature modules** — own focused behavior such as moderation, media, storage, scheduling, and group tools.
4. **Deployment** — owns environment variables, OneBot connectivity, storage mounts, and optional host scripts.

Production credentials and runtime state do not cross into source or Profile files.

Within the plugin boundary, `delivery.py` owns OneBot output formatting and file/image fallback, while `outbound.py` is the only module allowed to invoke OneBot message transports. It checks the group allowlist at send time and records routing metadata, a payload digest, status, attempts, and the returned message ID in `outbound_deliveries`; message content and media bytes are never stored there. `media_context.py` owns current-message and quoted-message media extraction, explicit recent-image references, and self/mentioned-member avatar resolution. Image-review requests never fall through to text-only chat when no accessible image exists or the vision provider fails. The main handler coordinates these modules without owning their transport parsing details.

Reactive replies pass through the gateway immediately and therefore add no queue latency. Proactive reports, reminders, daily topics, and maintenance alerts provide deterministic delivery keys. A completed key is suppressed on replay. A timeout, network failure, process exit during transport, or other ambiguous adapter result becomes `uncertain` and cannot be retried automatically; only a locally definitive rejection can reuse the same key. This deliberately prefers a possible missed notification over duplicate group spam.

`chat_policy.py` deterministically separates casual, detailed, and tool requests.
The runtime always applies the unified thinking, context, output, deadline, retry,
and provider-fallback budgets. `AI_ROUTING_V2_ENABLED` remains an accepted setting
for configuration compatibility and does not select a legacy runtime mode.
`ai_client.py` records one content-free
`ai_requests` row per logical model request. The row contains routing, timing,
outcome, attempt, fallback, and token metadata only—never prompts, replies, user
IDs, provider URLs, credentials, or reasoning.

`conversation.py` resolves direct calls, conservative continuations, ambient
chatter, and messages addressed to another member. Its live thread is scoped to
one group/member pair, lasts 180 seconds, and holds at most 24 turns. A topic
change clears that live context; the SQLite archive remains intact.
`prompt_builder.py` gives the current request and explicitly quoted source
priority, limits group scene context to 300 seconds, and labels requested archive
recall by role and attribution. Legacy assistant text is identified as unverified
for both delivery and factual accuracy, rather than restored as a past bot reply.
`output_filter.py` bounds casual replies to 120 characters and two sentences while
preserving detailed/tool formatting and code. `chat_grounding.py` guards known
unsupported personal-experience claims and requires current-news requests to use
actual search sources; that route exposes search alone.

`chat_reply.py` links a generated reactive reply to its input, originating thread,
and transport receipt in `chat_exchanges`. This table includes reply text only
when persistent history is enabled; it is separate from the content-free outbound
and AI ledgers. Only `sent` receipts enter assistant dialogue context and memory
extraction. Failed, blocked, uncertain, and interrupted generations remain
diagnostic outcomes. Signed OneBot message IDs are preserved as identities.
`chat_thread_closures` durably records a stop without deleting the archive. A stop
suppresses voluntary responses to that member for 180 seconds, and a new direct
call reopens conversation. The gateway checks the originating thread again before
dispatch, so a delayed old response can be blocked after a stop or topic change.
An already-dispatched OneBot request cannot be automatically recalled by this guard.
See [chat quality](chat-quality.md) for migration and compatibility boundaries.

`topic_reactions.py` owns deterministic media reactions such as the optional operator-supplied MJ
GIF. These handlers run only after allowlist and moderation checks, use the same
rate limits and outbound gateway, and do not invoke a model.
`conversation.py` rejects both false completion claims and promises of future
actions unless the current turn contains a successful tool result. The bot has
no background continuation channel, so it must report a real result in the same
turn or state that nothing was executed.
Modules that perform moderation, media work, group mutations, event automation, or self-maintenance are imported only when their feature flag is enabled. Profiles also own scheduled copy and dates, so identity reuse does not require editing scheduler code.

The optional `community/` package is a modular-monolith boundary rather than a second application. It owns versioned migrations, privacy decisions, sanitized audit records, transport-neutral cards, durable jobs, the highlight museum, bounded report aggregation, persistent activity state, polls, positive achievements, group-pet seasons, knowledge items, capsules, game sessions, and media-action quotas. Feature services use the public database transaction API and never open a competing SQLite connection.

`community_plugin.py` and `community_extended_plugin.py` are thin OneBot adapters: they resolve replies and media, enforce current group permissions, and call transport-neutral services. Deterministic state-changing commands are handled before conversational AI and never delegated to a model. Report/story AI receives validated structured facts or explicitly submitted fictional content; registration, votes, awards, XP, reminders, game state and publication claims remain code/database facts.

A persisted domain-event stream connects independent features. Producers emit stable event IDs such as `event.attended`, `poll.voted`, or `knowledge.created`; named consumers update achievements and group-pet XP at most once. Durable delivery claims separately prevent a successful notification or whitelisted poll action from being replayed after worker recovery.

## Message flow

```mermaid
flowchart TD
    A[OneBot group event] --> B{Group allowlist}
    B -->|disabled| Z[Ignore]
    B -->|enabled| C[Optional moderation]
    C --> G[Resolve addressing and active thread]
    G --> D[Record in-memory context]
    D --> E[Deterministic feature handlers]
    E -->|handled| Y[Rate-limited delivery]
    E -->|not handled| F{Should reply?}
    F -->|no| Z
    F -->|yes| P[Build current request and bounded context]
    P --> H{Tool or sourced-news request?}
    H -->|no| I[Bounded chat provider route]
    H -->|yes| J[Agent provider and code-level permissions]
    I --> K[Output and evidence guards]
    J --> K
    K --> R[Record generated exchange]
    R --> Y
    Y --> S[Record receipt and remember eligible confirmed replies]
    I --> L[Content-free latency and route ledger]
    J --> L
```

## Safety model

- An empty group allowlist denies every group.
- Costly and state-changing features are opt-in.
- Member-triggered Agent mutations are separately disabled even after Agent tools are enabled.
- Model instructions are guidance; authorization is enforced in Python handlers.
- Model-controlled CQ-looking output is escaped before OneBot delivery; only allowlisted face markers may become segments.
- Persistent chat history is separately opt-in.
- Community content features are independently gated behind the default-off `FEATURE_COMMUNITY` master switch; the privacy center is mandatory whenever that switch is on.
- Community jobs use database deduplication, bounded retries, worker leases, and a visible failed state rather than in-memory timers. Outbound notifications additionally use the shared delivery ledger; event reminders carry the scheduled event start so stale jobs are rejected.
- Community-derived public content always consults group-scoped privacy. Media tools add MIME/size checks, review gates, rate limits and safe-path cleanup.
- Self-maintenance has a path allowlist, syntax validation, backups, and explicit confirmation, but remains experimental.

## Extension points

- Add or copy a Profile for a new bot identity.
- Add a focused module under `plugin/` for a new feature.
- Add provider settings in `ai_client.py` without changing message orchestration.
- Add deterministic tests before registering a new state-changing tool.
- Add community domain logic under `community/`; keep OneBot calls and matcher permissions in the plugin adapter.

The current orchestration module remains intentionally compatible with the original application behavior. New work should continue extracting coherent stages rather than adding more branches to the main handler.
