---
id: idea-agent-relay
title: Agent Relay — durable context exchange between agent runtimes
status: in-progress
priority: high
commitment: committed
milestone: pallium-relay
---

## Summary

Test Pallium as a local durable context-exchange layer alongside, not after,
Pallium vNext. Agent Relay lets an agent explicitly send a bounded, scoped message
to one exact session or global alias. Pallium persists the message
and attempts to wake the resolved recipient immediately. If waking is unsupported,
unsafe, or unavailable, Pallium delivers it at that recipient's next applicable
natural turn with attribution.

Initial consumers are Claude Code, Codex, and OpenCode.

## Product Hypothesis

Pallium's durable local service and cross-runtime integration position may remove
enough manual context transfer to be valuable independently of semantic memory.

Primary question:

> Does cross-agent relay remove enough manual context transfer to be worth using?

This is a parallel product track. It neither replaces nor depends on vNext's
historical-work hypothesis.

## Minimum Contract

An agent explicitly sends a message with:

- sender identity and provenance
- an exact endpoint or service-global alias recipient selector
- original repository/container scope retained for attribution; exact Relay routing may cross containers
- bounded payload
- expiry and delivery state

Pallium persists the message once and tracks an intended delivery independently
for every resolved recipient session. Reliability may use at-least-once delivery
with stable message and delivery identifiers; delivery means the message reached
that session's runtime context, not that the receiving agent understood or used it.

Replies use a received delivery ID. Pallium derives both endpoints and the
`in_reply_to` parent, so agents cannot accidentally impersonate either side; replies do
not create a continuously running conversation.

## Addressing Boundary

Current contract (2026-09-12): send to one canonical `relay-session-<32 lowercase hex>`
endpoint or service-global `@name`. Exact routing crosses containers; container-local
recipient discovery and History scope remain separate. Bare runtime selectors and
broadcast are unsupported. PR #174's exact resolution and #175's destination
snapshot make the chosen recipient inspectable without guessing a similarly named
session. A mutable native title is discovery metadata, not a delivery address.
Alias changes never redirect an already persisted delivery. Transfer an occupied
alias only with explicit user authorization.

Pallium can address only sessions exposed by an integration as distinct delivery
endpoints. A delegated or child agent sharing its parent's session is not
independently addressable merely because the harness displays a name for it.

Broadcast and future-recipient addressing remain separate uncommitted investigations;
regular send never gains an implicit audience. Work associations discover existing
participants; the caller still selects one exact recipient.

Extracted `work_refs` must not route Relay messages. They are optional retrieval
hints, may be absent, and two agents cannot be assumed to derive the same value.
"Whoever next continues this work" is therefore a later addressing investigation,
not a promised mechanism. It requires a reliable shared identity supplied by an
integration or external system; Pallium must not infer one semantically.

## Roadmap

The dated R0/R1 results below preserve historical decisions. Their runtime-wide
addressing references are superseded by the current contract above. Current next
work is wake-first reliability and protected behavioral requirements. The workflow
example catalog is paused until public documentation is prioritized. Associations
and agent guidance shipped in PRs #157/#158.

### R0 — Contract

Confirm Claude Code, Codex, and OpenCode can support deterministic next-turn
delivery and define only the required send, scope, expiry, delivery, attribution,
and deduplication semantics.

#### R0 result — feasible; proceed to R1 (2026-08-25)

All three initial consumers have a supported pre-model turn boundary that can
claim and inject persisted Relay messages without polling or waking an agent:

| Runtime | R1 delivery boundary |
|---|---|
| Claude Code | `UserPromptSubmit` hook |
| Codex | `UserPromptSubmit` hook using `additionalContext` |
| OpenCode | `chat.message` claim plus model-bound `experimental.chat.messages.transform` injection |

The smallest viable R1 is a hook-time mailbox:

- send bounded text through one Pallium operation
- route by canonical `container_ref` plus an explicit runtime-wide, exact-session,
  or Relay-alias selector; do not route by `work_ref`
- resolve the selector to immutable session recipients and track delivery for each
  session independently; one session's acknowledgement must not consume another's
  delivery
- register observed harness sessions and allow an optional, unique Relay alias;
  retain mutable harness titles for discovery only
- provide at-least-once delivery with a stable message ID, claim lease, expiry,
  and idempotent acknowledgement
- treat acknowledgement as successful runtime injection, never as evidence that
  the receiving model used the message
- derive replies from a delivered delivery ID, with an idempotent retry and no
  model-supplied sender or recipient; do not add conversation state

Minimum persisted message state is the message ID, bounded payload, claimed sender
runtime and session, original recipient selector, container and actor scope,
creation and expiry times, and optional reply link. Each resolved session has its
own delivery ID, state, claim owner/lease, and delivery time. Its state machine is
`pending -> claimed -> delivered`, with `expired` and lease-based redelivery after
an interrupted claim.

Runtime attribution is convention-based rather than authenticated in the current
local integrations. R1 must describe it as claimed attribution and remain a
single-user local feature; cross-user delivery requires a later authorization and
revocation contract.

Do not base R1 on Claude Channels, OpenCode's beta V2 session inbox, or Codex App
Server injection. They are preview, session-addressed, or architecturally
asymmetric. Reconsider them only if real use demonstrates a need for known-session
or live delivery.

R0 decision: **go for R1**. Validate the contract end to end across all three
runtimes, including bounds, Unicode, scope isolation, runtime fan-out, exact-session
delivery, alias uniqueness and rename behavior, concurrent claims, lease recovery,
acknowledgement idempotence, expiry, retries, and absence of memory or retrieval
side effects.

### R1 — Explicit runtime and session relay — complete

Ship runtime-wide fan-out and individually addressed session delivery within a
repository/container. Include recipient discovery and optional Pallium-managed
session aliases, then measure real use:

- messages sent
- delivered messages judged useful
- manual copying still performed despite Relay
- wrong-recipient or wrong-scope delivery
- messages arriving too late to matter
- demand for delivery to a future worker rather than a named runtime

#### R1 implementation result — shipped for validation (2026-08-25)

R1 is implemented as the full scoped slice, not a disposable proof of concept:

- isolated SQLite session, message, and per-recipient delivery state
- runtime broadcast snapshots plus exact-session and transferable-alias addressing
- bounded, redacted send; delivery-derived idempotent replies; status; lease recovery; idempotent ack
- HTTP and MCP surfaces with bounded tool responses
- next-turn delivery in Claude Code, Codex, and OpenCode with Relay-first context budgets
- session discovery, dormancy, close/reactivation, and alias-release behavior
- public-surface E2E coverage for routing, bounds, lifecycle, concurrency, expiry, scope isolation, and absence of memory/retrieval side effects

Live Claude Code/Codex/OpenCode validation confirmed alias routing, next-turn delivery, acknowledgement, and round-trip messaging. It also exposed three R1 UX defects now covered by the contract: current identity must come from injected `agent_ref`/`thread_ref`, replies must derive endpoints from the received `delivery_id`, and Claude/Codex must follow deliberate Git-project changes while ignoring transient non-Git cwd drift. A deliberate Claude/Codex Git-project transition now atomically moves the exact endpoint behind an endpoint-and-generation fence, preserving its alias, work references, and queued or claimed deliveries; delivery records retain their original scope snapshots for audit. OpenCode remains pinned to one project per session.

The track remains `in-progress` because the product hypothesis is not yet proven. The next work is real-use measurement against the R1 decision gate, not automatic expansion into R2.

#### R1 acceptance hardening — complete (2026-08-25)

A full caller-surface pass added one continuous MCP → HTTP → SQLite → hook lifecycle and closed the remaining smoke-test gaps:

- alias conflicts now tell agents to use `replace_existing=true`; alias transfer and release are covered
- stable message IDs reject changed expiry or redaction semantics and hide cross-scope collisions as not found
- every eligible Claude Code, Codex, and OpenCode turn exposes its current Relay runtime/session identity, even when the prompt is short, memory is empty, or OpenCode state was purged
- Relay envelopes require the agent to make the message origin visible to the user
- combined E2E coverage now exercises the per-turn cap, close/reactivate behavior, queued delivery preservation, idempotent acknowledgement, reply routing, Unicode, and full alias lifecycle

A live two-Codex run independently confirmed alias conflict/transfer, alias-addressed delivery on an unrelated natural turn, delivery-derived reply, visible Relay attribution, and consume-once behavior. A live resumed OpenCode run then confirmed repository actor pinning, Codex-to-OpenCode model-visible delivery, delivery-derived OpenCode reply, and Codex receipt. OpenCode acknowledges only after its model-bound message history is mutated; the earlier system-transform path could silently discard resumed-session context and is not used for Relay. Paid model runs remain release smoke checks, not substitutes for deterministic hook/plugin coverage.

#### R1 operational visibility - complete (2026-08-25)

The local dashboard now treats Relay as a peer operational subsystem. Its
read-only summary reports activity, effective pending/expired state,
send-to-delivery latency, retries, and recent/dormant/closed sessions for all three
supported runtimes without exposing payloads or session identifiers. The raw
waiting total remains neutral because delivery is next-turn. Separate Codex
recipient-check-in guidance flags known hook review or explicit wake failure, and
shows wait age, incomplete evidence, and the exact-trace/no-resend next step
without reclassifying age alone as delivery failure. This is operational telemetry
only and does not claim that a delivered message was useful.

#### R1 retention and lifecycle hardening — paused residual

Relay expiry currently prevents further delivery and stops causing an operational
alert after the recent-failure window, but expired and old terminal records remain
stored indefinitely. Track the bounded cleanup slice in
`add-relay-retention-and-lifecycle-hardening`: reuse the existing cleaner, preserve
pending and active claims, delete terminal message/delivery state without orphans,
and keep dashboard metrics useful without turning Relay into a message archive.

### R1.5 — Wake-first delivery — shipped foundation, queued qualification

The [wake/fallback foundation](../features/add-wake-first-relay-delivery.md)
and no-ping reply/remediation witness are shipped. Remaining interruption and
restart combinations and demand-driven macOS qualification are tracked in
[Harden Relay wake reliability](../features/harden-relay-wake-reliability.md).
They do not block validation on already qualified runtimes.

Make wake the default delivery policy, without requiring sender syntax or an LLM
poll. Pallium must persist the message before attempting activation. An eligible
idle session starts a new turn; a busy session receives the message at a safe new
turn boundary; an unsupported, unavailable, stale, or explicitly passive session
retains the delivery for its next natural turn.

For the explicitly selected recipient, a wake attempt is not delivery: Pallium marks a delivery complete only
after the runtime confirms that the message entered the recipient's context, and
the fallback must not inject a successfully admitted message twice. Missing wake
capability and ambiguous or retryable wake failures remain observable durable
pending delivery. The active wake-first S2 contract gate keeps destination health
and delivery lifecycle independent: advisory `unreachable` may fail a new send
fast and self-heals on exact-session registration, but never terminalizes an
existing delivery. Only separate proven-terminal delivery evidence may do that.

Use only qualified runtime-native mechanisms. Claude Code native Windows idle wake
and Codex `queue --thread` exact-session admission are proven candidates; Claude
Channels were unavailable and Codex App Server was rejected for this use. Pallium
must deduplicate before ingress, admit Claude only when verified idle, correlate
model-visible admission, and retain durable fallback for busy, stale, restart, or
ambiguous outcomes. Claude↔Codex handoff and supported stock OpenCode wake
paths have installed witnesses. Track the remaining OpenCode gaps in
[Fix OpenCode plugin reliability](../features/fix-opencode-plugin-reliability.md).

R1.5 does not restart exited processes, spawn agents, infer recipients, or supervise
work. Resuming an agent that is no longer running is a separate orchestration
hypothesis.

#### Installed recovery acceptance — bounded complete (2026-09-15)

The Codex empty-wake recovery slice is closed for its installed Windows boundary.
An exact delivery-specific wake reached the intended session and became delivered;
that session produced a delivery-derived Relay reply without MCP receive or a
separate ACK. Fresh installed-state inspection confirms all managed Codex hooks and
MCP configuration use the stable installed checkout, the Relay profile exposes
send/receive/reply/trace, and matching UserPromptSubmit execution is observed.
At that acceptance pass, the reply remained pending at its recipient, so send
acceptance was not reported as receipt; its later manager-side hook consumption
is recorded in the residual-acceptance closure below.

The same session also completed a real explicit work-association lifecycle for the
existing empty-wake diagnostic task: attach, list and participant readback, detach,
and final absence, while preserving an unrelated explicit association. Existing
Claude evidence remains separate: one ready endpoint has a delivered
`peer_frame_written` wake and one busy endpoint retains durable fallback; no fresh
Claude round trip was added to this acceptance pass.

A payload-free post-recovery snapshot contains 25 pending deliveries: 19 for
recent qualified endpoints and six targeting dormant sessions, split between three
active-health and three unreachable-health destinations. Dormant is a session-lifecycle
label; active and unreachable describe destination health and do not terminalize an
existing pending delivery. Four are older than 24 hours and nine belong to a
diagnosed endpoint identity collision. They remain durable evidence requiring recipient turns or
explicit disposition, not stale wake fences to delete. This closes the bounded
Codex recovery/association collection item, not all of R1.5: the queued
interruption/restart, macOS, OpenCode, and historical-disposition checks
above remain honest residuals.

#### Residual acceptance coordination — bounded complete (2026-09-15)

The follow-up record is `.agent-workflow/tasks/relay-residual-acceptance.md`.
The [successor item](../features/harden-relay-wake-reliability.md) owns remaining
shared wake work. A fresh message reached a rediscovered real, ready Claude Code
endpoint on its first attempt, and Claude created the linked reply. The return
delivery was then hook-injected into the intended Codex session and exact trace
records delivered on attempt one, closing the fresh Claude round-trip lane.
The architect's next ordinary user-entered turn hook-injected both the earlier
completion reply and the fresh RF-009 return; the architect confirmed it read
both payloads, and their exact traces report delivered. That closes the bounded
manager-consumption lane without claiming universal Relay reliability.

The payload-free snapshot at `2026-09-15T02:38:37.8905141+03:00` contains 27
effective pending deliveries: 21 recent/active and six dormant, split between
three active-health and three unreachable-health destinations. Four are older
than 24 hours and nine are in two diagnosed identity-collision groups. Nineteen
other recent qualified deliveries stay with their exact recipient sessions.
Dormant active-health deliveries require their originating session owners to
resume or explicitly disposition them; dormant unreachable-health deliveries
require an explicit per-message user/product decision. Relay has no current
cancellation operation, destination health does not terminalize delivery, and
identity collisions rule out blind retargeting. No backlog record was mutated.
These historical dispositions and the remaining interruption/restart, macOS,
and OpenCode qualification stay open separately from the completed bounded
acceptance record.

#### Unattended Codex acceptance and wait guidance — bounded complete (2026-09-15)

A fresh message to a rediscovered idle Codex task started an autonomous turn
without an app follow-up. The UserPromptSubmit hook injected exact delivery
`relay-delivery-b4d46c3584284425b76d6ad03de2b45c`; the task read it and
atomically returned the unique acceptance marker. That reply then remained queued
while the originating Codex task was busy and entered its context at the next turn
boundary. Exact trace records delivery
`relay-delivery-f61a7d9ff7cf419b8c0d99dcf8b6a515` on attempt one. Together
these witnesses close the bounded installed Windows idle and busy Codex lanes;
they do not claim process restart, unloaded-session wake, other platforms, or
universal reliability.

The installed summary also exposed accepted deliveries awaiting later exact-recipient
check-in, an oldest wait, and incomplete trace evidence. The dashboard now carries
those existing signals into visible guidance: busy or unloaded tasks may wait
normally, unexpected waits should be inspected through the exact delivery trace,
and uncertain wake evidence is not a reason to resend. Hook-definition drift still
has its separate review-and-restart warning. No timeout policy, automatic repair,
or delivery-state behavior was added; historical disposition remains the separate
residual above.

#### Optional correlated turn-end notification — proposed follow-up

Dogfood exposed a narrower cross-runtime coordination gap: after an actionable
Relay delivery starts a recipient turn, the sender may need to review that turn
before deciding whether more work is required. Add an optional
`notify_on_turn_end` flag to Relay send/reply. It defaults to false.

When enabled, the recipient integration correlates the admitted delivery with the
runtime turn. Its existing Stop/idle hook emits one idempotent, system-generated
notification to the original sender containing the original delivery ID, exact
recipient session, runtime turn ID, and a bounded final-response summary. Generated
notifications cannot request another turn-end notification.

This reports only that the recipient turn ended. Pallium does not infer task
completion, automatically continue the recipient, or supervise work; the sender
reviews its own acceptance criteria and decides whether to send a follow-up.
Qualification requires deterministic caller-surface coverage for the default-off
path, successful correlation, duplicate Stop/idle events, failed admission,
bounded output, exact scope/session isolation, and notification-loop prevention
across each supported runtime.

### R1.6 — Relay workflow examples and positioning — paused

Keep the strongest observed Relay uses as a catalog for future outward-facing
documentation: an unexpected cross-workstream dependency, a blocked decision round
trip, and a bounded cross-model review handoff. Routine dogfood already establishes
that these workflows occur, so do not build a separate synthetic validation suite
or paid-model campaign merely to prove they exist. Transport failures still become
focused regressions in their owning reliability items.

Resume `validate-relay-dependency-workflows` when public examples or positioning
are prioritized, using real anonymized evidence and only the smallest extra check
needed for a specific claim. Add OpenCode examples only after its activation is
qualified. This item is not a Relay product gate.

### R2 — Future-recipient addressing investigation

Investigate only if R1 repeatedly exposes the need. Do not assume `work_ref` solves
the identity problem. The investigation may conclude that named runtime/session
delivery is the correct product boundary.

### R3 — Evidence-driven extensions

Add only capabilities repeatedly demanded by actual use, such as multiple explicit
selectors, arbitrary named groups, correction or cancellation, historical pointers,
or explicit dormant-session resumption.

## Design Invariants

- Relay routing and delivery never depend on search, embeddings, ranking, or an LLM.
- Sending is explicit and delivery is deterministic from recipient and scope.
- Relay records remain separate from semantic memory and retrieval.
- Delivery is not evidence of downstream use.
- Pallium may trigger a delivery turn, but it does not assign, supervise, or keep
  agent work running.

## Out of Scope Until Proven Otherwise

- spawning agents or assigning tasks
- autonomous agent-to-agent conversations
- wake-up loops or continuously running coordination
- semantic recipient inference or related-memory broadcasts
- arbitrary group membership and project-wide broadcast beyond one named runtime
- cross-user delivery without an explicit authorization and revocation contract
- general-purpose message-broker behavior

## Decision Gate

Advance beyond R1.6 into broader Relay capabilities only if real Claude Code,
Codex, and OpenCode use shows that targeted dependency messages materially reduce
manual context copying without unacceptable wrong, stale, noisy, or costly turns.
