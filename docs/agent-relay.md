# Relay

Relay sends a bounded plain-text message from one existing agent session to
another. Pallium stores the message before attempting delivery, so a busy or
unavailable recipient can receive it later.

Pallium ships Relay integrations for Claude Code, Codex, OpenCode, and Hermes
Desktop/TUI. Compare their [delivery and recovery support](#delivery-and-wake-behavior)
below. Acknowledgement records receipt in host context, not provider completion
or agent action.

Sessions must connect to the same local Pallium service. Cross-container routing is service-global; Session History and derived-memory scoping are unchanged. Routing uses explicit session identity; it does not use search,
embeddings, ranking, or an LLM.

## Hook identity for memory and history

PALLIUM_HOOK_ACTOR_REF remains attribution metadata for hook-provided memory and Session History records; raw history search does not filter by it unless the caller explicitly asks. Relay ignores this value: Relay sessions, names, messages, and wake state are global to the local Pallium service. The variable is not authentication and is separate from the paired MCP trusted-scope variables PALLIUM_ACTOR_REF and PALLIUM_CONTAINER_REF.

## Send a message

Tell an agent what to send and which session should receive it:

> List Pallium Relay recipients, verify `@review`, then send it: "The legacy
> endpoint is still used by mobile. Do not remove it."

If the target is ambiguous, ask the agent to list Relay recipients first.

Use Relay when another session should change its work because of what you
learned, when you need a decision from that session, when it is now unblocked,
or when you need a concrete review or action.

Avoid routine status, unrelated context, speculative “maybe useful” messages,
and open-ended chat. Regular sends reject a bare runtime selector; there is no broadcast send API yet. A delivered message can start a paid model turn on supported targets.

## Limits

Secret masking happens before storage. Harmless drive-qualified directory paths
using forward slashes survive in prose when their segments are not secret-shaped; direct
credential assignments and secret-shaped segments remain masked.

Messages contain at most 16,000 Unicode code points. New messages and replies
expire after 7 days when expiry is omitted. Explicit `expires_in_seconds: null`
requests durable delivery; finite expiry can range from 60 seconds through
7 days. HTTP turns claim three messages by default; a positive
`max_messages` sets an explicit cap, while `0` means unlimited. MCP receive
claims one delivery per call and keeps its compact JSON response within 2,000
characters. Its claim lease lasts 60 seconds. After paging, reply or acknowledge with `pallium_relay_ack` before either the source message expiry or claim lease ends. After ACK, reply later with the same receipt.

When their SessionStart claims (for Claude Code, see the source rule below),
Claude Code, OpenCode V1 and Codex claim within 2,360 characters,
reserving 40 characters for a compact backlog notice inside their 2,400-character
Relay output budget. Codex UserPromptSubmit instead requests up to eight messages
within 11,960 characters, reserving the same notice space inside a 12,000-character
Relay packet. Its scope block has its own existing bound. Optional memory does not
expand that Relay packet. OpenCode V2 reserves scope and notice space within
its 2,300-character context budget. Hermes uses its complete-context envelope
and can include up to three whole payloads.

Claude Code SessionStart claims only for sources other than `startup`, `clear`
and `compact`. After an interactive `startup` or `clear` SessionStart, pending deliveries stay
pending until the first eligible UserPromptSubmit hook of that session claims,
emits and acknowledges a bounded batch of them; a later `resume` or other
SessionStart, or a later prompt, can also claim what remains. The exception is an
interactive `resume` with the opt-in
[wake mod](claude-code-integration.md#opt-in-wake-mod): it registers only, and
the mod wakes the session to read its mail. If no eligible
prompt follows (for example under `--init-only`), they can expire unclaimed.
Their SessionStart still registers the session's Relay endpoint with a
zero-claim turn (a one-character budget), so a new session id, for example after
`/clear`, is addressable before its first prompt.

Finite pageable turns reserve room for fitting delivery envelopes before
expanding individual payloads. This lets a small sibling share a turn with a
long message. When the host supplies an exact wake trigger, it must fit and
appear first. Each selected message has its own lease and receipt.
A long message is injected as an attributed prefix with the exact omitted count
and a `pallium_relay_status` continuation call. Status pages use Unicode
code-point offsets and reconstruct the complete stored redacted body; continue with `next_offset` until it is null. The unpaged HTTP status response remains a
full-body compatibility view. `has_more` and `remaining_count` report eligible
work left at selection. A live lease is outside that count even if the host
never observed it. Integrations acknowledge only blocks actually added to model
context.

A Codex wake must include its exact trigger before it can collect eligible
siblings for the same endpoint. The trigger comes first, then siblings in queue
order. If the trigger is missing, expired, held by an unexpired claim, unsafe or
cannot fit, the wake claims no siblings. An explicit `max_messages: 1` retains
trigger-only selection. Finite Codex batches share the render budget across messages, including
their attribution and continuation notices; a first envelope that exceeds its
share can use the whole budget rather than starve. This can produce fewer than
eight blocks. Bodies remain readable through the existing status continuation.

The hook emits and flushes one packet before acknowledging individual blocks.
Unconfirmed ACKs leave lease-based recovery in place, so a previously emitted
message can appear again. Counts describe the selection snapshot; later arrivals
wait for a later eligible hook. A 27-message backlog can fit into four eight-item
hook batches when envelopes and budgets permit, but packet capacity does not
guarantee subsequent wake timing or autonomous backlog drainage.
Hook delivery appends a separately bounded exact-scope block so the same turn
can reply without a receipt. If trusted scope cannot be rendered safely, the hook
does not claim or acknowledge Relay work; the persisted delivery remains recoverable.

The HTTP turn request's `max_response_chars` is a pre-claim selection guard:
prospective delivery JSON must fit it before any claim is committed. It is not a
transport-size promise for an empty turn envelope. MCP receive removes session
metadata after that conservative check and separately guarantees its final tool
response budget.

Claimed hook messages and MCP receive results expose `claim_attempt` and
`possible_redelivery`. Attempt 1 reports false; later claims report true. A later
claim may follow failure before emission or emission followed by a lost ACK, so
the count does not prove that an agent saw the payload or performed its actions.
Missing or invalid metadata is `unknown` in hook text and `null` in MCP JSON.
These fields describe delivery history; they do not decide whether work is complete.

Check prior handling of the exact stable `delivery_id` in the current context or
existing work artifacts. A first claim does not prove that no equivalent business
action happened elsewhere.

Different IDs identify separate deliveries, not necessarily separate business
actions or new authority. Reconcile each message with the current authorized
task known to you and verified work state. Preserve useful late findings and
blockers. Do not repeat verified completed actions/checks or send routine
confirmation replies unless new evidence or an authorized change requires
action. When an outcome is unknown, make only the necessary state reconciliation
before irreversible retry; report unresolved conflicts rather than guessing
authority. Continue other accepted unfinished work unless authorized
instructions change it. Age or arrival order alone does not establish
supersession. Reply for substantive completion, blockers or requested decisions,
not just to reconfirm historical closure. Leads track explicit acceptance and
reviewed completion in the existing work source; saved/delivered/ACK does not
establish acceptance, and recipients cannot act on unseen instructions. ACK
means receipt, not completion. Hooks still own claim and ACK; the injected
guidance does not ask the receiving agent to claim or acknowledge the same
payload again.
Metadata and guidance consume the existing output budgets, so a long payload may
have a shorter preview with the same continuation mechanism.

## Get this session's address

Call `pallium_relay_address` when a user asks for the current agent's Relay
address. It resolves the integration-provided session identity itself and returns
the canonical `exact_selector`, `relay_name_state` (`named` or `unnamed`), and
optional `relay_name` / `alias_selector` when the session has a name. The caller
does not supply or guess a runtime or session ID. Missing, ambiguous, or malformed
identity fails closed.

## Select a recipient

`pallium_relay_recipients` returns a bounded envelope of recent sessions. Each item includes a canonical `exact_selector` and, when named, `alias_selector` (the internal wire-field name for its `@name`); when `has_more` is true, call it again with `next_offset`. When the session reference is known, pass both runtime and session_ref to return zero or one matching session in any lifecycle state without paging. `include_inactive` affects broad listings only. The HTTP session-list response remains container-local and exposes each endpoint ID.

When the target container is unknown, use the read-only
`pallium_relay_discover_recipients` MCP tool on the trusted local service.
It is unavailable on wildcard-bound HTTP MCP mounts; a transport environment
label cannot override the MCP server's configured bind host.
Omit filters to list recent candidates across all containers, or provide both
the target's exact `runtime` and `session_ref` to search all lifecycle states.
The exact pair can occur in multiple containers: inspect every candidate and
the `match_status` (`no_match`, `single_candidate`, or `ambiguous`), then follow
`next_offset` while `has_more` is true. `total_count` and `as_of` describe an
observation, not a frozen snapshot; concurrent registration can shift offset
pages. A missing row or incomplete listing is not proof of absence.

Each candidate gives a canonical `exact_selector`, `container_ref`, runtime,
session reference, lifecycle, last-seen time, and recorded
`destination_health`. The optional `title_hint` is untrusted and not an
identity check; recorded health is not observed live reachability. Compare the
candidate with independently known task/project context, not a cwd or title
alone. Even a single candidate does not prove intended ownership. If several
plausible endpoints remain, or verification cannot finish, ask the user or
target for `pallium_relay_address`, or use an app task-message fallback. For a
role recipient, verify its current `@name` instead of choosing by title.
Send with the sender's injected `container_ref`, never the target's, and
inspect the returned admission destination. Saved delivery is not receipt;
do not resend after a saved or uncertain send.

For an older integration without this MCP tool, the read-only
`GET /dashboard/api/relay/sessions` endpoint (or Dashboard Relay Sessions view
with Sessions set to `All history`) is a manual fallback. Omit
`container_ref` for global candidates; use exact `runtime` and `session_ref`
filters when known, or page with `limit` (maximum 200) and `offset`. Apply the
same identity, ambiguity, lifecycle, and pagination cautions.

Legacy selectors have three forms:

- `codex` — legacy runtime-wide compatibility selector; regular sends reject it
- `codex:<session_ref>` — legacy runtime/session compatibility selector; it may be ambiguous
- `codex:@review` — compatibility name selector; use `@review` instead

The canonical exact selector is `relay-session-<32 lowercase hex>`. The service-global name form is `@name`. A `runtime:@name` selector is compatibility only; if it does not match, the error says to use `@name`. Regular sends do not broadcast; a separate broadcast API may be added later.

For a role recipient, use its current `@name`, or rediscover and inspect the intended session and container before reusing an exact endpoint. The delivery identity returned by send or reply is the admission snapshot: it makes a misroute visible after persistence, not before enqueue. Aliases can transfer and endpoints can move between containers, so neither selector proves current role ownership or scope.

Legacy runtime-qualified forms apply to other supported runtimes.

`pallium_relay_name(name="…")` assigns or transfers a name. First try without takeover; if occupied, fail and ask the user. Retry with `replace_existing=true` only after explicit approval, or immediately when the original request explicitly says to take over. Transferring a name affects future sends; messages already queued remain addressed to the original session.

## Associate sessions with exact work

A session can retain up to three explicit work references alongside the two
structural references discovered from its branch and Agent Workflow record. Use
`pallium_relay_attach_work_ref(scope_ref, local_ref)` and
`pallium_relay_detach_work_ref(scope_ref, local_ref)` for the current session.
`pallium_relay_work_refs()` reads the current snapshot, and
`pallium_relay_participants(scope_ref, local_ref)` returns a bounded page of nonclosed
participants for one exact reference; pass a returned `next_offset` as `offset` to
continue. Pass `include_closed=true` only when closed sessions matter.

For board-style reads, `POST /relay/work-refs/participant-counts` accepts an
ordered `references` list of 1–200 unique exact `{scope_ref, local_ref}` pairs.
It returns `contract: relay-work-ref-counts/v1` and a `counts` row for every
requested pair in the same order, including zero. Each `participant_count` is
the number of distinct nonclosed Relay endpoints attached to that exact pair;
explicit and structural origins do not double-count an endpoint. Dormant or
unreachable sessions remain attached participants. Invalid, duplicate, empty,
or over-limit input returns 422. A failed read returns an error, not zero or a
partial result. The batch read does not enumerate a scope, disclose sessions,
or change Relay state; use the single-reference participants read for detail.

Each counts row also includes `recent_participant_count` and
`dormant_participant_count`; their sum equals `participant_count`. Batch and
detail responses include one UTC `as_of` classification time and
`recent_seconds=86400`. A nonclosed endpoint is recent when its `last_seen_at`
is at or after `as_of - recent_seconds`, otherwise dormant, including
unreachable endpoints. Detail retains its separate destination `state` and
`lifecycle`; closed detail remains opt-in and is never counted. Reads neither
refresh last-seen nor remove old associations. Recent means seen recently,
not working now. Different responses may observe clock or registry changes;
`as_of` does not promise a cross-request snapshot.

Normal inputs are a readable `scope_ref` and `local_ref`. Pallium returns their
fixed-length `work:v1:<sha256>` exact key for advanced lookup and exact Session
History search. Repository-scoped producers use a credential-free canonical Git
identity, so the same repository is stable across worktrees and unrelated
repositories do not collide. Bare tracker keys are ambiguous: supply their tracker
project scope instead of letting an agent guess.

Association is not ownership, activity, completion, wake, routing permission, or
History access. Participant discovery never sends, claims, or wakes. Alias transfer
does not transfer associations; close/reopen retains them. Structural refresh
replaces only structural origins, while explicit references survive branch changes.
Future hook turns capture the then-current bounded snapshot into immutable History
metadata; detaching later never relabels older turns. If caller or structural refs
already fill History's five-reference cap, hook output reports which registry refs
were omitted rather than claiming they are searchable.

Registry membership does not guarantee History coverage: attaching does not
backfill older turns, snapshot lookup can fail, and the five-reference cap can
omit a reference. Alias reassignment leaves captured History on the original
exact session. Explicit detach removes only that origin, not structural origins
or captured turns; structural removal needs a producer refresh. Existing source
forget is a separate explicitly authorized, soft and auditable retrieval
suppression, not hard deletion or automatic inactivity cleanup. Its scoped form
affects existing turns, not future ingests; hard deletion follows retention policy.

For retry safety, supply a unique `message_id` (1–128 characters) to
`pallium_relay_send` before the first call. If its response is lost, reuse that
same ID and identical arguments; Pallium returns the existing message instead
of creating another. A different sender, payload, recipient or explicitly
different expiry conflicts. Omitting `message_id` or passing null generates a
new identity on each call, so it cannot deduplicate separate tool calls. A
pending delivery alone is not a reason to send again.

## Replies

A received message includes a `delivery_id`. `pallium_relay_reply` uses that ID
to address a reply to the original sender.

One delivery permits one idempotent reply. Repeating the same reply is safe;
changing its text conflicts. Use a new `pallium_relay_send` message for a separate
follow-up rather than treating Relay as a continuous conversation.

Omitted expiry on a retry of an existing message ID or reply preserves its
recorded expiry. An explicitly different expiry conflicts. Existing durable
assignments remain durable after upgrades; the new default does not backfill
their deadlines. Expiry prevents further claims and unacknowledged delivery,
but does not delete history or prove that work was abandoned or completed.

Dashboard age and durable counts cover live unacknowledged deliveries across
all runtimes. The over-24-hour and over-7-day bands overlap; age does not prove
whether work was seen or completed. These totals need not match the separately
reported Codex wake-eligibility snapshot.

Delivery means that the message entered the recipient session's context. It
does not prove that the model acted on it.

## Delivery and wake behavior

Pallium persists first. The recipient integration determines how a stored
delivery enters context and which recovery paths are supported.

| Integration | Active delivery | Fallback and limits |
|---|---|---|
| [Claude Code](claude-code-integration.md#delivery-and-recovery) | Exact-session wake on qualified Windows and installed Linux UDS paths; Linux coverage used Ubuntu 24.04. | Pending messages can arrive on the next normal turn when wake is unavailable. macOS active wake is not qualified. |
| [Codex](codex-integration.md#delivery-and-recovery) | Exact-session wake for loaded Windows/Linux tasks. Supported Windows Desktop also uses authenticated retained MCP for unloaded tasks. | Working, unknown or disconnected tasks stay pending; normal hook turns provide fallback. Linux requires trusted hooks; macOS active wake is not qualified. No alternate native submission follows an attempted or uncertain wake. |
| [OpenCode](../integrations/opencode/README.md#delivery-and-recovery) | V1 is passive. Opt-in V2 adds native queued wake; combined coverage is isolated Windows OpenCode 2.0.24. | V1 delivers on normal turns. V2 claim-lease recovery can leave work for a later normal turn; unverified admission is not silently resubmitted. Other V2 releases/platforms and global installation are unqualified. |
| [Hermes Desktop/TUI](hermes-integration.md#delivery-and-recovery) | Native plugin wake with complete-context admission. Coverage includes Linux TUI and Windows Desktop/TUI on v0.22.0/v0.22.2. | Busy turns, outages and controlled relaunch are covered. Automatic standalone MCP reconnection, ordinary-turn fallback and uncertain claim/ACK recovery are not guaranteed; uncertain state stays fenced. Windows coverage is Server 2025/unpacked, not Windows 11/MSIX/updater/native Quit. |

Use each guide for setup, trust requirements and recovery instructions. Current
planning remains in the [wake roadmap](../roadmap/features/add-wake-first-relay-delivery.md);
a table entry does not extend one host's guarantees to another.

Relay session and delivery reads include an optional `activation` object. Its
`behavior`, `qualification`, current `availability`, and `fallback` distinguish
Codex `busy_queue`, Claude Code `idle_wake`, and passive natural-turn delivery.
`submission_attempted`, `transport_accepted`, and `payload_admitted` are separate
evidence kinds. `turn_started` is not supported evidence, and a successful native
write does not mean the payload entered model context. Missing, stale, closed, or
conflicting evidence is reported as unknown rather than inferred optimistically.

Claude Code and Codex keep one bounded current reservation per stable Relay
endpoint. An accepted or uncertain native submission remains the durable delivery
fence across worker completion, restart, registration, close, and delivery-status
reads. Successful ACK, MCP ACK, or atomic reply for that exact delivery releases
it. Retained Codex recovery may replace a never-claimed pending fence or an
expired unacknowledged claim's fence after its
persisted 60-second cooldown only when a fresh authenticated Desktop read shows
the current exact target idle or notLoaded and a SQLite generation compare-and-
swap still sees the same active target and no active claim. SessionStart claims
need not carry wake correlation to qualify after lease expiry. This permits a
new notification; it never retries unresolved native I/O. A large backward
wall-clock correction is clamped once to one cooldown. A delivery-specific Codex
wake also adds the existing claim recovery case: when
its successful `/relay/turn` result durably correlates the exact current
reservation and claim attempt, reconciliation enters the same immediate database
write boundary as Relay claims after the lease expires. Only a currently active
Codex recipient remains eligible; recovery derives its current session and
container from that boundary, atomically replaces the reservation with a fresh
uncorrelated generation, clears old-scope scheduling keys, and schedules one
replacement before claims resume. Mismatches and active claims remain fenced;
uncorrelated expired claims use the bounded retained recovery path above. A
delivery-specific Codex turn requires its eligible exact trigger first, then
selects eligible same-endpoint siblings within its count and output limits;
explicit `max_messages: 1` selects only the trigger. An expired claim lease can
be reclaimed. `has_more` and `remaining_count` still describe all unclaimed inbox
work. A positively pre-submit failure becomes retryable
only after the safe reset durably commits. A never-claimed legacy reservation
or expired unacknowledged claim can recover only after cooldown and fresh authenticated idle/notLoaded
eligibility; legacy uncorrelated active claims remain fenced. If a reservation
cannot be resolved, later messages still arrive on the next natural hook turn;
Pallium does not blindly resubmit. The Relay claim and trusted-local reservation update are
separate commits; a crash or callback failure between them preserves the active
lease, then permits bounded retained recovery after expiry. SQLite authority assumes one Pallium service process;
short transactions persist reservations and generation fences. Native
submission remains outside database transactions under the ownership guard.

A well-formed native tool failure can retain the authenticated registration for
same-identity reconnect and a fresh eligibility read. Malformed responses or
changed identity, epoch, catalog, or unresolved I/O do not gain this authority.
An owner-call failure still keeps its spent fence; reconnect is not submission
replay. Dispatch logs contain fixed category/stage and bounded delivery/generation
references, never native failure text or credentials.

## Inspecting a delivery trace

Use `pallium_relay_trace(message_id)` when a delivery looks delayed or a native
wake result was uncertain. Pass either the original message ID or the exact
`relay-delivery-<32 lowercase hex>` ID from a delivery-specific Codex wake.
The same nonmutating `relay-delivery-trace/v1` projection is available in the
message detail dashboard and at `GET /relay/messages/{message_id}/trace`.
If both explicit and configured Relay scope are absent, the MCP trace still works
when the service URL and MCP bind are trusted local addresses. Present invalid or
conflicting scopes remain errors; no scope is inferred.

A Codex wake turn accompanied by a `[Pallium Relay message ...]` block is normal.
If the delivery-specific wake appears without that block, inspect its exact
delivery ID with `pallium_relay_trace`; do not call receive or resend merely
because the injection is absent.

If OpenCode reports `Pallium internal wake restored authority refused
(delivery_id=…)`, pass that exact delivery ID to `pallium_relay_trace`.
If it says `delivered`, the ACK was recorded; check the existing task output
before assuming work resumed. If the trace is unavailable, record that
limitation and check service status separately. Do not resend, claim again,
or reset the session based on missing evidence.

The ordered `prepared`, `associated`, and `completed` events describe bounded
native activation evidence. Several deliveries can share one activation attempt. A shared stage is returned with
`shared: true` and `delivery_id: null`; only message-local delivery IDs are exposed.
Message IDs are service-global capabilities so either side of a cross-container Relay
can inspect the same persisted delivery; `container_ref` selects Relay context but is
not an authentication boundary. The delivery snapshots remain authoritative for pending, claimed, expired, and
delivered state; native acceptance does not prove payload admission, and delivery
does not imply a reply or completed work. Missing, legacy, truncated, or pruned
evidence is always labeled `best_effort`. Never resend a persisted delivery merely
because trace evidence is absent or uncertain.

Pass the exact returned `next_cursor` to continue an MCP trace. HTTP callers freeze
a page with `as_of_sequence` and continue with `after_sequence`; current delivery
state remains a live snapshot. Trace reasons are bounded and secret-redacted. The
store keeps at most eight activation attempts and twenty-four events per delivery,
sixty-four delivery associations per attempt, and 100,000 events total. The shared
cleaner removes events after thirty days and marks known affected deliveries as
pruned without changing Relay state.

Pallium can start a new turn in an existing supported session. It does not
create agents, assign work, restart sessions, or supervise a workflow.

There is no delayed or scheduled Relay product.

## Busy, unavailable, and dormant sessions

A busy or temporarily unavailable recipient keeps the delivery pending. Claims
that are interrupted become eligible again after their lease expires.

Offline operator repair may mark an explicitly classified duplicate `suppressed`. Suppressed deliveries are terminal audit records: they are visible in Relay inspection but are never claimed, woken, acknowledged, or counted as expiry failures.

Recent sessions appear in recipient discovery by default. A session becomes
dormant after 24 hours without a turn but remains exactly addressable. A close
event marks it closed and releases its name; a later turn reactivates the same
session ID.

Sending to a known closed endpoint or unambiguous exact runtime/session returns
`409 recipient session is closed` before a message or delivery is stored. The
same error applies when replying after the original sender closes. A released
name and an unknown selector remain not found; an unreachable destination keeps
its existing `409 recipient session is unreachable` result.

## Project scope transitions

A session managed by hooks has one Relay mailbox. The service finds it by runtime, host profile and session id, not by project. The profile is a hash of the host's configuration folder (`CLAUDE_CONFIG_DIR` or `~/.claude`, `CODEX_HOME` or `~/.codex`, or the Hermes profile), so the folder itself is never sent. Two profiles with the same session id therefore have separate mailboxes.

The first turn opens the mailbox in the project where the session works. The session keeps that mailbox in every other project, also after a restart, and other sessions keep reaching it at the same address. Wakes, injected messages, acknowledgements and the session's own Relay tools use the mailbox. Session History, memory and the injected scope use the working project. Only a host turn opens or reopens a mailbox. Tools, Stop hooks and wakes never do. A wake that arrives after the session closed leaves the mailbox closed and its messages waiting. The tools of such a session send and set a name only as that session: another session id is refused, and so is a call whose own session is unknown.

An address from before profiles were recorded is left as it is. When its session asks for a turn, the service answers `409` and changes nothing: the address, its name and its waiting messages stay. Add the address to the approved list with [`relay_session_bind`](context/operations.md#record-the-profile-of-older-relay-addresses). The next turn then finds it and reads its waiting messages.

Requests without a profile keep finding addresses by project. This covers OpenCode, direct API callers, and MCP servers with a configured project or session id. They cannot act for an address that records a profile.

Hooks no longer move a session when it changes project. They only finish a move that an earlier version saved: exactly once, when the service still shows the mailbox at the source of that move. The service accepts a move only for the supplied endpoint and scope generation. A confirmed move preserves the alias, manual work references, and pending or claimed deliveries. Historical delivery records keep their original container snapshots; follow-up wake routing resolves the endpoint's current container.

A stale, missing, closed, unreachable, or occupied transition fails without moving either endpoint. Pallium never searches globally for a source session or takes over a destination. OpenCode remains pinned to one project for the life of its current session.

## Limits and scope

- message and reply text: at most 16,000 Unicode code points
- new omitted expiry: 7 days; explicit null: durable; finite expiry range: 60 seconds to 7 days
- per-turn delivery: three messages by default; positive `max_messages` sets a
  cap and `0` means unlimited; the first oversized body may be a bounded preview
- MCP receive: one delivery and at most 2,000 serialized characters per call;
  `max_chars=0` selects that default, larger values clamp to it, and values from
  1 through 255 are rejected before claim
- storage: local persistent SQLite state
- security boundary: local single-user coordination

The generic secret redactor runs before persistence. `actor_ref` remains memory/history attribution metadata; Relay has no actor scope.

## Tools

Normal use:

- `pallium_relay_address`
- `pallium_relay_recipients`
- `pallium_relay_name`
- `pallium_relay_send`
- `pallium_relay_reply`
- `pallium_relay_status`
- `pallium_relay_trace`
- `pallium_relay_work_refs`
- `pallium_relay_attach_work_ref`
- `pallium_relay_detach_work_ref`
- `pallium_relay_participants`

Normal hook delivery is automatic. `pallium_relay_receive` and
`pallium_relay_ack` are recovery or non-hook integration tools. A runtime that
claims with `receive` follows any `next_offset` through `status`, then must
acknowledge with `ack`, or use `reply` with the receipt to acknowledge and reply
atomically.

Do not mix automatic hook delivery and MCP receive in the same session; they
compete for the same pending delivery.
