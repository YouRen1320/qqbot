# Chat quality

## Goal and scope

Keep the bot's teasing, playful persona while making ordinary replies shorter
and more attentive to the current conversation. The change covers reactive chat
addressing, short-term context, output quality, factual evidence, and the link
between generated text and its delivery result.

Completion means ordinary chat has a bounded current thread, respects explicit
stop requests, produces concise replies, and remembers assistant text only after
a confirmed send. Requested detailed answers and tool results retain paragraphs
and code. Current-news answers require sources from the current search turn.
These are runtime rules; live model quality still needs observation after rollout.

## Conversation behavior

- Direct calls include an at-mention, a configured bot name, or a reply to the bot.
  A short active conversation may continue without a new mention. Messages
  clearly addressed to another member do not become that member's bot dialogue.
  Existing optional, occasional ambient participation remains available.
- Each group/member thread lasts 180 seconds and holds at most 24 runtime turns.
  Expiration or an explicit topic change starts fresh context. Model prompts use
  the latest 6 active-thread messages for casual chat and 12 for detailed/tool
  requests. Group scene context includes only the last 300 seconds, including
  the current speaker's recent messages, with duplicate context removed.
- Ordinary casual replies use 180 output tokens, at most 120 cleaned characters,
  and at most two sentences. Repeated segments and near-duplicate recent casual
  replies are guarded. Detailed answers and tool results keep the
  formatting needed for the requested task, including code.
- An explicit stop closes the thread durably and suppresses voluntary replies to
  that member for 180 seconds. A new direct call reopens conversation. Closure
  removes live context without deleting the stored archive.
- A delayed response checks its originating thread before transport dispatch.
  A closed or superseded thread blocks that old response. A QQ send already in
  flight cannot be automatically recalled by this guard.

The current request and explicit quotation take priority over persona and older
context. Archive search runs only when the member asks to recall old context.
Recalled text keeps its role and attribution; old bot text is labeled as
unverified for delivery and factual accuracy. It must not become evidence of a
current fact or the current member's experience.

## Evidence and delivery

Direct requests for current news and relevant follow-ups use a search-only tool
route. It requires the existing configured `web_search` capability
(`FEATURE_GROUP_TOOLS` and search provider credentials). Search failure, an
unavailable search route, or results without usable source links produce an
explicit inability-to-verify reply. The bot does not fill missing news from model
memory. Source links support inspection; they do not guarantee every generated
claim is correct. Known unsupported claims of real-world personal experience or
private acquaintance are also guarded.

`chat_exchanges` links the source message, thread, addressing, generated reply,
delivery key, returned reply message ID, status, and guard reason. Reply text is
stored only with `FEATURE_PERSISTENT_HISTORY=true`. Signed OneBot message IDs
are retained without treating negative values as invalid. Generated text is
diagnostic evidence; only an adapter-confirmed `sent` reply enters assistant
context and downstream memory extraction. `uncertain`, `blocked`, `failed`, and
`interrupted` outputs cannot serve as proof that the bot previously replied.
`sent` confirms the transport result, not that a member read the message.

The content-free `outbound_deliveries` and `ai_requests` ledgers remain distinct
from these chat records. Stop metadata in `chat_thread_closures` contains no
message text and persists even when chat-text persistence is disabled.

## Migration and rollback

Startup performs an additive migration on the existing SQLite database. It adds
the exchange and closure tables plus correlation/status columns on
`dialogue_turns`; it does not delete archives or infer receipts for old text.
Existing assistant rows default to `legacy_unknown` and are excluded from
automatic warm loading. Restart restores only an eligible, still-active thread
and respects persisted closure metadata. A generated exchange left without a
final receipt becomes `interrupted`, with no automatic resend.

Take a consistent backup and record the healthy image before rollout. Code
rollback selects that image while retaining the current database and additive
records. Restoring an older database is a separate recovery operation that can
lose newer state. See [deployment](deployment.md#chat-quality-rollout-and-rollback).

## Compatibility and deliberate non-goals

`AI_ROUTING_V2_ENABLED` remains accepted so existing environment files parse, but
both values use the unified runtime policy. The legacy policy constants and
`policy_for_decision(..., optimized=False)` helper remain for existing callers
and offline comparisons; they are not a production rollback switch. Existing
archives and delivery ledgers are retained without fabricated historical links.

This change does not remove old archives, add a retention/purge policy, change
the scheduled PNG news workflow, add background follow-up tasks, or redesign
moderation and community features. It does not claim complete factual accuracy
or proven improvement in live QQ chats from automated tests alone.
