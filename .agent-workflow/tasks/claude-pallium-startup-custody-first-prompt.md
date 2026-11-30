# Claude SessionStart stops claiming Relay; the first admitted prompt picks up

<!-- agent-workflow:start -->
**Outcome:**
Claude SessionStart with source exactly `startup` or `clear` never claims or acknowledges a Relay delivery. A delivery pending at such a start stays pending on its own endpoint until the first eligible UserPromptSubmit hook of that same session, which emits it and then acknowledges it once. Every other SessionStart source keeps today's behavior.

**Target:**
`integrations/claude-code/hooks/session_start.py`, non-compact sources: the Relay claim, emit and ACK block.

**Scope:**
Claude SessionStart for exact source `startup` and `clear`: it keeps wake registration and orientation, and keeps its one `relay_turn` helper call only to register or move the session's own endpoint, with every `/relay/turn` request at `max_chars` 1 so it claims nothing. Preserved unchanged: `resume` (launch or in-session), `fork`, empty, missing, explicit null, non-string values such as `[]` and `{}`, and any other unknown source keep today's claim, emit, ACK and orientation behavior; `compact` stays skipped. Out of scope, unchanged: the UserPromptSubmit claim path and its gates; Stop; wake eligibility, registration and idle ordering; endpoint identity and delivery routing; OpenCode, Codex and Hermes SessionStart contracts.

**Constraints:**
Plan only until independent plan review, which must verify this narrowed scope before implementation. No source edits, no live host tests, no induced host events. Keep the original ACK custody: claim, emit, then ACK, with the exact delivery and claim from the same request; an emit failure sends no ACK. No new protocol or persisted fields. A delivery to one endpoint is never moved to another. Existing tests are moved or updated explicitly, never weakened silently.

**Completion criteria:**
1. Claude SessionStart with source exactly `startup` or `clear` makes one `relay_turn` helper call and no claim or ACK. Every `/relay/turn` request it issues carries `max_chars` 1: one for the final destination, plus one intermediate replay when a saved scope intent from an earlier move is pending. The helper's legacy endpoint lookup and its early returns on invalid state, invalid scope or an unavailable session lock are unchanged. It keeps exactly one `idle=False` wake registration and runs orientation. After a successful final registration, and without native wake credentials, the session's endpoint is listed by `GET /relay/sessions` with the exact runtime, session and container before any prompt, and a real send to it before the first prompt is accepted and stays `pending` with attempts 0 until the first eligible prompt.
2. Claude SessionStart with source `resume`, `fork`, `""`, missing, explicit null, `[]`, `{}` or any other unknown value keeps today's behavior: one `idle=False` registration and one `/relay/turn`; the exact ACK is sent only after the exact scope line and payload were emitted, and only for the emitted delivery ids with their claim tokens and container; if emission fails there is no ACK and the hook returns before orientation; with nothing rendered, orientation runs; an invalid scope makes no claim.
3. A delivery pending before a `startup` or `clear` SessionStart is still `pending` with attempts 0 after it, including across a same-session scope move, which keeps the endpoint id and advances the scope generation exactly as on main. This includes a `startup` SessionStart under `--init-only`, which exits with no prompt: no claim or ACK, and the delivery can expire if no eligible pickup follows.
4. After a `startup` or `clear` SessionStart, the first eligible UserPromptSubmit hook of the same session emits that delivery with the exact scope line and payload, then sends the exact ACK for that delivery id with its claim token and container, and the delivery ends `delivered` with attempts 1. Eligible means the existing gates pass: a session id, a non-empty string prompt not starting with `/`, no dedup hit (the internal wake prompt skips dedup), content non-empty after IDE stripping, and a valid scope. The internal wake prompt is eligible. The criterion covers emission by the hook, not receipt by Claude.
5. If that hook's emission fails, it sends no ACK, and the delivery is not `delivered`.
6. A repeated or duplicate prompt does not re-emit or re-ACK a delivered delivery.
7. An ineligible first prompt (slash command, dedup hit, empty after IDE stripping, invalid scope) makes no claim. The next eligible prompt picks the delivery up.
8. After a `clear` SessionStart with a new session id, a delivery addressed to the old endpoint is not claimed, emitted or ACKed by the new session. It stays on the old endpoint.
9. `compact` SessionStart is unchanged from main.
10. `docs/agent-relay.md` states that Claude Code SessionStart claims only for sources other than `startup`, `clear` and `compact`, and records the deferred pickup and possible expiry for `startup` and `clear`, and that their SessionStart still registers the endpoint so the session is addressable before its first prompt. OpenCode and Codex statements are unchanged.

**Requirement baseline:**
{"source": "work-record-initial", "outcome": "A Claude session that is launched, resumed at launch or cleared never has a Relay delivery acknowledged into SessionStart context that the host can discard. Pending deliveries stay pending until the first admitted ordinary prompt, which emits them and acknowledges them once.", "scope": "SessionStart for `startup`, `resume`, `clear`, `fork`, and empty or missing `source`. It keeps wake registration and orientation, and makes no `/relay/turn`. Out of scope, unchanged: `compact`, which is already skipped; the UserPromptSubmit claim path; Stop; wake eligibility, registration and idle ordering; OpenCode, Codex and Hermes SessionStart contracts.", "constraints": "Plan only until independent plan review. No source edits, no live host tests, no induced host events. Keep the original ACK custody: claim, emit, then ACK, with the exact delivery and claim from the same UserPromptSubmit request. No new protocol or persisted fields. The existing non-compact test and the docs are updated explicitly, never weakened silently.", "completion_criteria": "1. SessionStart with source `startup`, `resume`, `clear`, `fork`, `\"\"` or missing makes no `/relay/turn`, claim or ACK. It keeps exactly one `idle=False` wake registration and runs orientation.\n2. A delivery pending before SessionStart stays `pending` with attempts 0 after SessionStart, including when SessionStart output is discarded.\n3. The first admitted ordinary UserPromptSubmit emits that delivery once and ACKs it once. The delivery ends `delivered` with attempts 1.\n4. A repeated or duplicate prompt does not re-emit or re-ACK a delivered delivery.\n5. A first prompt that is a slash command, a dedup hit or empty after IDE stripping makes no claim. The next ordinary prompt picks the delivery up.\n6. `compact` SessionStart and in-session `/resume` behavior is unchanged from main.\n7. `docs/agent-relay.md` no longer lists Claude Code among the SessionStart claimers. OpenCode and Codex statements are unchanged."}

**Behavior changes:**
[{"target": "task-context.outcome", "classification": "requirement-change", "before": "A Claude session that is launched, resumed at launch or cleared never has a Relay delivery acknowledged into SessionStart context that the host can discard. Pending deliveries stay pending until the first admitted ordinary prompt, which emits them and acknowledges them once.", "after": "Claude SessionStart with source exactly `startup` or `clear` never claims or acknowledges a Relay delivery. A delivery pending at such a start stays pending on its own endpoint until the first eligible UserPromptSubmit hook of that same session, which emits it and then acknowledges it once. Every other SessionStart source keeps today's behavior.", "reason": "The `resume` source does not distinguish launch resume from in-session `/resume`. Per user direction, narrow the fix to the always-background sources `startup` and `clear` and preserve existing `/resume` behavior.", "impact": "Only `startup` and `clear` defer pickup to the first eligible prompt hook: the sender sees pending longer, a delivery can expire unclaimed if no eligible prompt follows, and two possible batches become one. Launch-resume discard risk is kept as today.", "alternatives": "Option A: defer every non-compact source, including `resume` (not selected). No change (not selected).", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "User direction relayed by the project manager via Relay on 2026-11-27", "verbatim": "narrow the Claude startup fix to preserve existing /resume behavior and have the independent reviewer verify that scope before implementation."}}, {"target": "task-context.scope", "classification": "requirement-change", "before": "SessionStart for `startup`, `resume`, `clear`, `fork`, and empty or missing `source`. It keeps wake registration and orientation, and makes no `/relay/turn`. Out of scope, unchanged: `compact`, which is already skipped; the UserPromptSubmit claim path; Stop; wake eligibility, registration and idle ordering; OpenCode, Codex and Hermes SessionStart contracts.", "after": "Claude SessionStart for exact source `startup` and `clear`: it keeps wake registration and orientation, and makes no `/relay/turn`. Preserved unchanged: `resume` (launch or in-session), `fork`, empty, missing, explicit null, non-string values such as `[]` and `{}`, and any other unknown source keep today's claim, emit, ACK and orientation behavior; `compact` stays skipped. Out of scope, unchanged: the UserPromptSubmit claim path and its gates; Stop; wake eligibility, registration and idle ordering; endpoint identity and delivery routing; OpenCode, Codex and Hermes SessionStart contracts.", "reason": "Narrow the change to exact sources `startup` and `clear`; preserve `resume`, `fork`, empty, missing and unknown sources; record endpoint routing as out of scope.", "impact": "Only `startup` and `clear` defer pickup to the first eligible prompt hook: the sender sees pending longer, a delivery can expire unclaimed if no eligible prompt follows, and two possible batches become one. Launch-resume discard risk is kept as today.", "alternatives": "Option A: defer every non-compact source, including `resume` (not selected). No change (not selected).", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "User direction relayed by the project manager via Relay on 2026-11-27", "verbatim": "narrow the Claude startup fix to preserve existing /resume behavior and have the independent reviewer verify that scope before implementation."}}, {"target": "task-context.constraints", "classification": "requirement-change", "before": "Plan only until independent plan review. No source edits, no live host tests, no induced host events. Keep the original ACK custody: claim, emit, then ACK, with the exact delivery and claim from the same UserPromptSubmit request. No new protocol or persisted fields. The existing non-compact test and the docs are updated explicitly, never weakened silently.", "after": "Plan only until independent plan review, which must verify this narrowed scope before implementation. No source edits, no live host tests, no induced host events. Keep the original ACK custody: claim, emit, then ACK, with the exact delivery and claim from the same request; an emit failure sends no ACK. No new protocol or persisted fields. A delivery to one endpoint is never moved to another. Existing tests are moved or updated explicitly, never weakened silently.", "reason": "Require reviewer verification of the narrowed scope; add emit-failure-no-ACK and no endpoint transfer; allow explicit test moves.", "impact": "Only `startup` and `clear` defer pickup to the first eligible prompt hook: the sender sees pending longer, a delivery can expire unclaimed if no eligible prompt follows, and two possible batches become one. Launch-resume discard risk is kept as today.", "alternatives": "Option A: defer every non-compact source, including `resume` (not selected). No change (not selected).", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "User direction relayed by the project manager via Relay on 2026-11-27", "verbatim": "narrow the Claude startup fix to preserve existing /resume behavior and have the independent reviewer verify that scope before implementation."}}, {"target": "task-context.completion_criteria", "classification": "requirement-change", "before": "1. SessionStart with source `startup`, `resume`, `clear`, `fork`, `\"\"` or missing makes no `/relay/turn`, claim or ACK. It keeps exactly one `idle=False` wake registration and runs orientation.\n2. A delivery pending before SessionStart stays `pending` with attempts 0 after SessionStart, including when SessionStart output is discarded.\n3. The first admitted ordinary UserPromptSubmit emits that delivery once and ACKs it once. The delivery ends `delivered` with attempts 1.\n4. A repeated or duplicate prompt does not re-emit or re-ACK a delivered delivery.\n5. A first prompt that is a slash command, a dedup hit or empty after IDE stripping makes no claim. The next ordinary prompt picks the delivery up.\n6. `compact` SessionStart and in-session `/resume` behavior is unchanged from main.\n7. `docs/agent-relay.md` no longer lists Claude Code among the SessionStart claimers. OpenCode and Codex statements are unchanged.", "after": "1. Claude SessionStart with source exactly `startup` or `clear` makes no `/relay/turn`, claim or ACK. It keeps exactly one `idle=False` wake registration and runs orientation.\n2. Claude SessionStart with source `resume`, `fork`, `\"\"`, missing, explicit null, `[]`, `{}` or any other unknown value keeps today's behavior: one `idle=False` registration and one `/relay/turn`; the exact ACK is sent only after the exact scope line and payload were emitted, and only for the emitted delivery ids with their claim tokens and container; if emission fails there is no ACK and the hook returns before orientation; with nothing rendered, orientation runs; an invalid scope makes no claim.\n3. A delivery pending before a `startup` or `clear` SessionStart is still `pending` with attempts 0 after it. This includes a `startup` SessionStart under `--init-only`, which exits with no prompt: no claim or ACK, and the delivery can expire if no eligible pickup follows.\n4. After a `startup` or `clear` SessionStart, the first eligible UserPromptSubmit hook of the same session emits that delivery with the exact scope line and payload, then sends the exact ACK for that delivery id with its claim token and container, and the delivery ends `delivered` with attempts 1. Eligible means the existing gates pass: a session id, a non-empty string prompt not starting with `/`, no dedup hit (the internal wake prompt skips dedup), content non-empty after IDE stripping, and a valid scope. The internal wake prompt is eligible. The criterion covers emission by the hook, not receipt by Claude.\n5. If that hook's emission fails, it sends no ACK, and the delivery is not `delivered`.\n6. A repeated or duplicate prompt does not re-emit or re-ACK a delivered delivery.\n7. An ineligible first prompt (slash command, dedup hit, empty after IDE stripping, invalid scope) makes no claim. The next eligible prompt picks the delivery up.\n8. After a `clear` SessionStart with a new session id, a delivery addressed to the old endpoint is not claimed, emitted or ACKed by the new session. It stays on the old endpoint.\n9. `compact` SessionStart is unchanged from main.\n10. `docs/agent-relay.md` states that Claude Code SessionStart claims only for sources other than `startup`, `clear` and `compact`, and records the deferred pickup and possible expiry for `startup` and `clear`. OpenCode and Codex statements are unchanged.", "reason": "Narrow deferral to `startup` and `clear`; add an explicit preserved-branch criterion; define the first eligible hook including the internal wake; cover emission, not receipt; add failure-no-ACK and no endpoint transfer.", "impact": "Only `startup` and `clear` defer pickup to the first eligible prompt hook: the sender sees pending longer, a delivery can expire unclaimed if no eligible prompt follows, and two possible batches become one. Launch-resume discard risk is kept as today.", "alternatives": "Option A: defer every non-compact source, including `resume` (not selected). No change (not selected).", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "User direction relayed by the project manager via Relay on 2026-11-27", "verbatim": "narrow the Claude startup fix to preserve existing /resume behavior and have the independent reviewer verify that scope before implementation."}}, {"target": "task-context.scope", "before": "Claude SessionStart for exact source `startup` and `clear`: it keeps wake registration and orientation, and makes no `/relay/turn`. Preserved unchanged: `resume` (launch or in-session), `fork`, empty, missing, explicit null, non-string values such as `[]` and `{}`, and any other unknown source keep today's claim, emit, ACK and orientation behavior; `compact` stays skipped. Out of scope, unchanged: the UserPromptSubmit claim path and its gates; Stop; wake eligibility, registration and idle ordering; endpoint identity and delivery routing; OpenCode, Codex and Hermes SessionStart contracts.", "after": "Claude SessionStart for exact source `startup` and `clear`: it keeps wake registration and orientation, and keeps its one `relay_turn` helper call only to register or move the session's own endpoint, with every `/relay/turn` request at `max_chars` 1 so it claims nothing. Preserved unchanged: `resume` (launch or in-session), `fork`, empty, missing, explicit null, non-string values such as `[]` and `{}`, and any other unknown source keep today's claim, emit, ACK and orientation behavior; `compact` stays skipped. Out of scope, unchanged: the UserPromptSubmit claim path and its gates; Stop; wake eligibility, registration and idle ordering; endpoint identity and delivery routing; OpenCode, Codex and Hermes SessionStart contracts.", "classification": "requirement-change", "reason": "Keep pre-prompt Relay addressability for `startup` and `clear`, including sessions without wake capability, without claiming at SessionStart.", "impact": "After a successful final registration a new session id is addressable from SessionStart as on main. Custody is unchanged from the approved deferral: no claim, emit or ACK at SessionStart; pickup at the first eligible prompt; finite message expiry still applies.", "alternatives": "No `/relay/turn` at SessionStart (held candidate; a new id is unaddressable until its first prompt). A new registration-only route or field (protocol change). `register_session=false` (cannot create an endpoint). `max_messages=0` (does not cap claims).", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "Task-owner approval relayed verbatim by the project manager via Relay on 2026-11-29; the direction to preserve pre-prompt addressability came from the project manager (2026-11-29) under that approval.", "verbatim": "i approve, don't ask for more approvals - you have blanket approval for getting shit done"}}, {"target": "task-context.completion_criteria", "before": "1. Claude SessionStart with source exactly `startup` or `clear` makes no `/relay/turn`, claim or ACK. It keeps exactly one `idle=False` wake registration and runs orientation.\n2. Claude SessionStart with source `resume`, `fork`, `\"\"`, missing, explicit null, `[]`, `{}` or any other unknown value keeps today's behavior: one `idle=False` registration and one `/relay/turn`; the exact ACK is sent only after the exact scope line and payload were emitted, and only for the emitted delivery ids with their claim tokens and container; if emission fails there is no ACK and the hook returns before orientation; with nothing rendered, orientation runs; an invalid scope makes no claim.\n3. A delivery pending before a `startup` or `clear` SessionStart is still `pending` with attempts 0 after it. This includes a `startup` SessionStart under `--init-only`, which exits with no prompt: no claim or ACK, and the delivery can expire if no eligible pickup follows.\n4. After a `startup` or `clear` SessionStart, the first eligible UserPromptSubmit hook of the same session emits that delivery with the exact scope line and payload, then sends the exact ACK for that delivery id with its claim token and container, and the delivery ends `delivered` with attempts 1. Eligible means the existing gates pass: a session id, a non-empty string prompt not starting with `/`, no dedup hit (the internal wake prompt skips dedup), content non-empty after IDE stripping, and a valid scope. The internal wake prompt is eligible. The criterion covers emission by the hook, not receipt by Claude.\n5. If that hook's emission fails, it sends no ACK, and the delivery is not `delivered`.\n6. A repeated or duplicate prompt does not re-emit or re-ACK a delivered delivery.\n7. An ineligible first prompt (slash command, dedup hit, empty after IDE stripping, invalid scope) makes no claim. The next eligible prompt picks the delivery up.\n8. After a `clear` SessionStart with a new session id, a delivery addressed to the old endpoint is not claimed, emitted or ACKed by the new session. It stays on the old endpoint.\n9. `compact` SessionStart is unchanged from main.\n10. `docs/agent-relay.md` states that Claude Code SessionStart claims only for sources other than `startup`, `clear` and `compact`, and records the deferred pickup and possible expiry for `startup` and `clear`. OpenCode and Codex statements are unchanged.", "after": "1. Claude SessionStart with source exactly `startup` or `clear` makes one `relay_turn` helper call and no claim or ACK. Every `/relay/turn` request it issues carries `max_chars` 1: one for the final destination, plus one intermediate replay when a saved scope intent from an earlier move is pending. The helper's legacy endpoint lookup and its early returns on invalid state, invalid scope or an unavailable session lock are unchanged. It keeps exactly one `idle=False` wake registration and runs orientation. After a successful final registration, and without native wake credentials, the session's endpoint is listed by `GET /relay/sessions` with the exact runtime, session and container before any prompt, and a real send to it before the first prompt is accepted and stays `pending` with attempts 0 until the first eligible prompt.\n2. Claude SessionStart with source `resume`, `fork`, `\"\"`, missing, explicit null, `[]`, `{}` or any other unknown value keeps today's behavior: one `idle=False` registration and one `/relay/turn`; the exact ACK is sent only after the exact scope line and payload were emitted, and only for the emitted delivery ids with their claim tokens and container; if emission fails there is no ACK and the hook returns before orientation; with nothing rendered, orientation runs; an invalid scope makes no claim.\n3. A delivery pending before a `startup` or `clear` SessionStart is still `pending` with attempts 0 after it, including across a same-session scope move, which keeps the endpoint id and advances the scope generation exactly as on main. This includes a `startup` SessionStart under `--init-only`, which exits with no prompt: no claim or ACK, and the delivery can expire if no eligible pickup follows.\n4. After a `startup` or `clear` SessionStart, the first eligible UserPromptSubmit hook of the same session emits that delivery with the exact scope line and payload, then sends the exact ACK for that delivery id with its claim token and container, and the delivery ends `delivered` with attempts 1. Eligible means the existing gates pass: a session id, a non-empty string prompt not starting with `/`, no dedup hit (the internal wake prompt skips dedup), content non-empty after IDE stripping, and a valid scope. The internal wake prompt is eligible. The criterion covers emission by the hook, not receipt by Claude.\n5. If that hook's emission fails, it sends no ACK, and the delivery is not `delivered`.\n6. A repeated or duplicate prompt does not re-emit or re-ACK a delivered delivery.\n7. An ineligible first prompt (slash command, dedup hit, empty after IDE stripping, invalid scope) makes no claim. The next eligible prompt picks the delivery up.\n8. After a `clear` SessionStart with a new session id, a delivery addressed to the old endpoint is not claimed, emitted or ACKed by the new session. It stays on the old endpoint.\n9. `compact` SessionStart is unchanged from main.\n10. `docs/agent-relay.md` states that Claude Code SessionStart claims only for sources other than `startup`, `clear` and `compact`, and records the deferred pickup and possible expiry for `startup` and `clear`, and that their SessionStart still registers the endpoint so the session is addressable before its first prompt. OpenCode and Codex statements are unchanged.", "classification": "requirement-change", "reason": "Keep pre-prompt Relay addressability for `startup` and `clear`, including sessions without wake capability, without claiming at SessionStart.", "impact": "After a successful final registration a new session id is addressable from SessionStart as on main. Custody is unchanged from the approved deferral: no claim, emit or ACK at SessionStart; pickup at the first eligible prompt; finite message expiry still applies.", "alternatives": "No `/relay/turn` at SessionStart (held candidate; a new id is unaddressable until its first prompt). A new registration-only route or field (protocol change). `register_session=false` (cannot create an endpoint). `max_messages=0` (does not cap claims).", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "Task-owner approval relayed verbatim by the project manager via Relay on 2026-11-29; the direction to preserve pre-prompt addressability came from the project manager (2026-11-29) under that approval.", "verbatim": "i approve, don't ask for more approvals - you have blanket approval for getting shit done"}}]

**Risk:**
High

**Complexity:**
Simple

**Reason:**
The change moves when deliveries are claimed and acknowledged for two SessionStart sources, so a mistake can lose or duplicate a message. That makes Risk High. It guards one existing block in one hook with no server or protocol change, so Complexity is Simple.

**Discovery:**
Current behavior (main)

- `session_start.py`: every source except `compact` registers busy, runs `relay_turn`, emits with `emit_utf8`, returns without ACK if emission fails, ACKs the rendered deliveries, then `sys.exit(0)`. Orientation runs only when nothing was rendered.
- Pinned by `tests/test_agent_relay_hooks.py::test_claude_session_start_non_compact_keeps_relay_turn` (`startup`, `resume`, `clear`, `""`, `None`), `::test_claude_session_start_delivery_includes_exact_scope` (source `startup`: exact scope line, ACK of the rendered delivery) and `::test_claude_session_start_invalid_scope_never_claims`.
- `user_prompt_submit.py` registers busy, then returns early on a non-string, empty or `/` prompt, on a dedup hit (skipped for the internal wake prompt and when `prompt_id` is present), and on empty content after IDE stripping. Otherwise it runs `relay_turn`, emits with `emit_utf8`, returns without ACK if emission fails, and ACKs the rendered deliveries on success.

Host contract (docs, verbatim)

From `code.claude.com/docs/en/hooks.md`:
- "When you start an interactive session, resume a conversation at launch with `--continue` or `--resume`, or run `/clear`, SessionStart hooks run in the background. You can type right away, and a conversation you resumed appears without waiting for the hooks. Claude's first response still waits for the hooks to finish, so their context reaches Claude."
- "When you switch conversations with `/resume` inside a session, the switch waits for the hooks to finish instead. If you run `/clear` or switch to another conversation while background hooks are still running, nothing they return applies to the session."
- "During either wait, press `Esc` to take the prompt back into the input without sending it. The hooks keep running."
- UserPromptSubmit: "Runs when a prompt is submitted, before Claude processes it." Also: "If you press `Esc` or interrupt the session while hooks are still checking a prompt, the check stops and the prompt doesn't reach Claude. Text you typed at the terminal returns to the prompt input, and the hooks check it again when you resend it."

From `code.claude.com/docs/en/commands.md`, `/clear`: "Start a new conversation with empty context. … Resume the previous conversation with `/resume` …".

Why `startup` and `clear` only

The official docs list SessionStart sources including `startup`, `resume`, `clear`, `fork` and `compact`. For an interactive launch or `/clear`, the hooks run in the background, where a later `/clear` or switch can discard what they return. `resume` covers both launch resume (background) and in-session `/resume` (waited), and the source does not distinguish them. `fork` is kept unchanged. Empty, missing, null and non-string values are not host contracts and keep today's path. The guard uses only exact string equality on `source`, through a tuple so non-string values such as `[]` and `{}` compare unequal instead of raising, and invents no host signal. `--init-only` runs a `startup` SessionStart and then exits with no prompt.

Changed timing by SessionStart source

| Source | Today | Proposed |
|---|---|---|
| `startup` | Claimed and ACKed in SessionStart | Pending until the first eligible prompt hook |
| `clear` | Claimed and ACKed in SessionStart for the new session id | Pending until the first eligible prompt hook of that session; no transfer from the old endpoint |
| `startup` under `--init-only` | Claimed and ACKed in SessionStart, then exit | No claim or ACK; pending, can expire with no eligible pickup |
| `resume`, `fork`, `""`, missing, null, `[]`, `{}`, other | Claimed and ACKed in SessionStart | Unchanged |
| `compact` | No claim | Unchanged |

Effects, for `startup` and `clear` only:
- The sender sees `pending` until the first eligible prompt hook.
- If no eligible prompt follows before the delivery's expiry (for example under `--init-only`), the delivery can expire unclaimed. Today SessionStart would have claimed it.
- There is one fewer hook pickup opportunity: SessionStart no longer claims, so pending deliveries wait for the first eligible prompt hook, bounded by the existing UserPromptSubmit Relay budget. This gives no model-visibility guarantee, today or after the change.
- An ineligible first prompt does not claim.
- Orientation memory always runs at start.

Remaining risk

- Launch-resume discard stays: a `resume` SessionStart still claims and ACKs, and a `/clear` or switch while its background hooks run can drop that output. This is today's behavior, deliberately preserved.
- `fork`, empty, missing, null, non-string and unknown sources keep today's claim and its same exposure.

What the offline discarded-stdout control proves

On main, running the real SessionStart hook and discarding its stdout leaves the delivery ACKed. That proves a custody gap: the ACK does not depend on the host applying the output. It does not prove the host discards output in any real path.

Open evidence, retained as unverified

- `/clear` and `fork` session-id identity: not documented. Retained counts: compact 147, startup 33, resume 20, fork 3, clear 0. Criterion 8 forbids transfer either way.
- Esc ordering: not documented whether UserPromptSubmit runs at submit or after the SessionStart wait. A hook that has already emitted and ACKed can be cut off before its context reaches Claude. That residual exists in the UserPromptSubmit path today. Unverified, not new.
- `-p` ordering: not verified whether a non-interactive prompt's UserPromptSubmit runs before or after SessionStart completes. Unverified.

**Material assumptions:**
- M1: UserPromptSubmit's claim, emit and ACK path is the accepted ordinary pickup. No other caller relies on Claude SessionStart's Relay output for `startup` or `clear`.
- M2: For `startup` and `clear`, there is one fewer hook pickup opportunity. Neither today's path nor the change guarantees model visibility; the criteria cover hook emission only. Esc and `-p` ordering stay unverified.
- M3: Delivery routing is by endpoint (`runtime`, `session_ref`, `container_ref`), so a new session id never receives an old endpoint's delivery unless code moves it. This plan adds no such code.

**Plan:**
1. Test first. Split `test_claude_session_start_non_compact_keeps_relay_turn` explicitly:
   - deferred cases `startup` and `clear`: one `relay_turn` helper call with `max_chars` 1 and no claim, zero ACKs, one `idle=False` registration, orientation queried;
   - preserved cases `resume`, `fork`, `""`, missing, explicit `None`, `[]`, `{}` and one unknown value (`"other"`): today's assertions unchanged; explicit `None` and missing stay separate cases.
2. Change `test_claude_session_start_delivery_includes_exact_scope` explicitly from source `startup` to source `resume`, so it pins the preserved branch. Its ACK observer verifies that, when the ACK is called, the exact scope line and payload are already emitted and the ACK carries the matching delivery id, claim token and container. Add a preserved-branch case where `emit_utf8` fails: zero ACKs and orientation not called. Run `test_claude_session_start_invalid_scope_never_claims` with source `resume`, so the invalid-scope control covers a branch that still claims.
3. Add a Claude UserPromptSubmit first-eligible-prompt test with the same ACK observer: exact scope line and payload already emitted, matching delivery id, claim token and container; emit failure sends no ACK; `pending`/0 before, `delivered`/1 after, no duplicate on a repeat.
4. Add the offline caller control below. Run it on main first to show the custody gap for `startup` and `clear`, then on the candidate.
5. In `session_start.py`, keep the existing Relay guard `source != "compact"` and pass `max_chars=1` instead of `RELAY_TURN_BUDGET` when `source in ("startup", "clear")`. One character is below the server's smallest rendered delivery, the same zero-claim budget `relay_turn` already sends for intermediate scope replays, so each request registers or moves the endpoint and returns no deliveries; with nothing rendered, orientation runs. Message expiry still applies: a delivery whose message expires before pickup ends `expired`; the turn's inline expiry sweep runs only when the server does not manage expiry itself. The registration guard `source != "compact"` stays unchanged. SessionStart keeps registration plus orientation for `startup` and `clear`.
6. Update `docs/agent-relay.md:49`.
7. Run the Claude hook, wake and compaction suites, changed only by steps 1 to 3.

**Verification plan:**
- Criterion 1 → the split SessionStart test, deferred cases `startup` and `clear`: one `relay_turn` helper call with `max_chars` 1, zero ACK, one `idle=False` registration, orientation queried; a saved A→B intent then start in C gives two `/relay/turn` requests, both `max_chars` 1, no claim, endpoint id kept; legacy lookup, invalid-state and lock-unavailable cases return as on main. HTTP control, with wake registration failing (no native wake credentials): the new session id is listed with exact runtime, session and container after SessionStart and before any prompt, and a real send to it stays `pending`/0 until the first eligible ordinary prompt emits it with the exact scope line and ACKs exactly that delivery and claim token once; a repeat prompt does not re-emit or re-ACK. Distinct REDs: the held no-turn candidate fails the addressability assertions; main with SessionStart stdout discarded fails custody (the delivery is ACKed at SessionStart).
- Criterion 2 → the split SessionStart test's preserved cases (`resume`, `fork`, `""`, missing, explicit `None`, `[]`, `{}`, `"other"`); the moved scope test on `resume` with its ACK observer (scope line and payload already emitted, matching delivery id, claim token and container) and its emit-failure case (zero ACKs, orientation not called); the invalid-scope test on `resume`; and the control: a `resume` SessionStart claims D, emits it, then ACKs it, as on main.
- Criterion 3 → offline caller control: send D, run the real SessionStart hook for `startup` and for `clear` with stdout discarded. Main shows D acknowledged (custody gap). The candidate shows D `pending`/0, with only `max_chars` 1 Relay turns and no ACK. `--init-only` is the `startup` case with no following prompt: D stays `pending`/0.
- Criterion 4 → the new prompt test and the control: after a `startup` or `clear` SessionStart, the first eligible prompt, and separately the internal wake prompt, emit D with the exact scope line and payload; the ACK observer sees one exact ACK with D's delivery id, claim token and container after emission. D ends `delivered`/1.
- Criterion 5 → the new prompt test: a failing `emit_utf8` gives zero ACKs and D not `delivered`.
- Criterion 6 → the control: the same prompt again gives no re-emit and no second ACK.
- Criterion 7 → the existing `test_slash_and_duplicate_turns_never_claim` and `test_invalid_scope_never_claims_prompt_delivery`, plus the control: an ineligible first prompt makes no claim, and the next eligible prompt picks D up.
- Criterion 8 → the control: D sent to session A. SessionStart `clear` and then an eligible prompt for session B. D stays `pending`/0 on A, and B emits nothing for D.
- Criterion 9 → the existing compact SessionStart tests run unchanged.
- Criterion 10 → manual: review the `docs/agent-relay.md` diff.

**Plan review:**
Agent technical review: The independent architect gave GO on exact plan blob `a2fc26b7259e81ffb839db367bf2c4aad5204339`, verified in the recipient's native turn ending `idle succeeded`. The plan changes only `startup` and `clear`, preserves both resume paths, malformed and unknown inputs, registration and compaction, and requires proof of exact emission before ACK and no endpoint transfer. It documents `--init-only` as no-prompt startup. The reviewer’s nonblocking clarification about interactive background timing is applied above. This is pre-implementation scope approval; no source, test, or installed behavior has changed.

Amended plan: the independent architect gave technical GO on exact plan blob `d07dec3ff1e68f3dfc522c8c5c014d5c244d7a62` (one-character registration for `startup` and `clear`), verified by the project manager on 2026-11-29.

**Approvals:**
Approved by user 2026-11-27: "narrow the Claude startup fix to preserve existing /resume behavior and have the independent reviewer verify that scope before implementation." The scope authorization is recorded against the original baseline. The user's standing approval to finish the reliability goal covers the next isolated implementation phase now that the independent scope review has passed. No installed action is authorized by this record.

Task owner, 2026-11-29 (relayed verbatim by the project manager): "i approve, don't ask for more approvals - you have blanket approval for getting shit done". Separately, the project manager directed on 2026-11-29 that the fix preserve existing pre-prompt Relay addressability and both `/resume` paths; that direction is the manager's, not the owner's words. The original 2026-11-27 owner decision preserving `/resume` stands.

**State:**
Ready for review
<!-- agent-workflow:end -->

## Isolated implementation and initial evidence

On `e73531d8`, only the Relay guard in `session_start.py` changes:
exact `startup` and `clear` join `compact` in skipping the claim.
Registration uses its existing guard. The manager verified the
implementation pickup in the recipient's actual turn.

The final baseline control had 5 expected failures and 13 passes.
The initial candidate passed 29 focused cases, all 256 cases in the
hook test file, and 18 existing contract and guidance tests.
These results cover hook `be605f5d`, tests `22e6b8ad`, and docs
`a0509bd3`. They do not qualify an amended test or live Claude host.

## Independent result review

The independent architect accepted the guard and preserved `/resume`
behavior but held release. The initial HTTP fixture pre-registered
the recipient, so it cannot establish when a new session first becomes
addressable. Verify the new endpoint through the existing session read
path before and after a registering turn, and document the observed
timing. Tighten the deferred-pickup fixture to compare the complete
emitted scope and exact delivery against the wire ACK. Exercise an
ordinary first prompt and failed emission with no ACK and durable
`claimed/1`. The Claude owner has the bounded follow-up; no publication
or installed action before amended evidence and independent readback.

The follow-up verified hook `01db37b9`, tests `0026d484`, and guide
`eef3a2a0`. The candidate passed 32 focused tests and 18 contract and
guidance tests. Using baseline hook source, six deferred cases failed
and the preserved `resume` control passed. The real session listing
showed the fresh ID absent before and after wake registration, then
present after the first registering prompt. The old delivery remained
`pending/0`. Successful ordinary and wake prompts emitted the seeded
delivery before the matching wire ACK. Failed output sent no ACK and
left the delivery `claimed/1`.

The architect confirmed these results in the exact native review turn,
which ended successfully. The guard is approved technically. Release
is blocked on a task-owner decision: previously a successful `startup`
or `clear` Relay turn made a fresh ID addressable before the first
prompt; with the guard it is absent until a later registering turn,
which may never occur with `--init-only`. Prior approval addressed
pickup timing and preserving `/resume`. Ask whether to accept delayed
addressability or preserve pre-prompt addressability.

Both assertion corrections are complete in test blob `48baf788`.
The exact fixture passed all seven cases with the unchanged hook and
guide. The test compares all five emitted scope fields and requires
HTTP 200 and the exact runtime, session, and container in the listing.
The candidate remains unpublished pending the addressability decision.

If early addressability must be preserved, the current guard alone
cannot do it. The wake registration route marks only an existing Relay
endpoint active and tolerates a missing endpoint. The hook's wake
registration also needs native wake credentials, which ordinary Relay
enrollment does not. In `/relay/turn`, `register_session=false` cannot
create a fresh endpoint, and `max_messages=0` does not cap claims. A
preserving design needs explicit registration without claim, including
for sessions without wake credentials, before the existing pickup path.
That design has not been approved or implemented.

## Amended plan: one-character registration

The task owner chose to keep pre-prompt addressability. The amended
plan keeps the SessionStart Relay turn for `startup` and `clear` but
sends `max_chars` 1, which is below any rendered delivery, so the turn
registers or moves the endpoint without claiming. Both `/resume`
paths, `fork`, malformed and unknown sources, and `compact` stay
unchanged. The original baseline and the four approved Behavior
changes entries are unchanged; two requirement-change entries record
this amendment. The held no-turn candidate (hook `01db37b9`) is
superseded by this plan once implemented; its evidence above stays as
history.

## One-character registration: isolated implementation and evidence

Hook `84d4d13e`, tests `27faf9a8`, guide `2d58f12f`, on base `e73531d8`.
`session_start.py` keeps the Relay guard `source != "compact"` and sends
`max_chars=1` for exact `startup` and `clear`. The registration guard is
unchanged. The guide now states that SessionStart still registers the
endpoint, so a new session id is addressable before its first prompt.

Tests changed: the HTTP fixture adds a no-wake-credentials new-session
case, records each SessionStart `/relay/turn` body (exactly one, with
`max_chars` 1, for the start session and container), and makes a real
send to a new session id after SessionStart and before any prompt. The
first eligible ordinary prompt then emits that delivery with the exact
scope line and ACKs exactly its delivery id and claim token once; a
repeat does not re-emit or re-ACK; the old endpoint's delivery stays
`pending`/0. The unit test expects one one-character turn. A new unit
test covers a saved A to B intent then start in C (two requests, both
one character, endpoint kept, generation 2), the legacy endpoint lookup
(GET then one one-character POST), and invalid state and lock-unavailable
early returns (no request, orientation runs), for `startup` and `clear`.

Distinct REDs with the amended tests (focused `-k claude_session_start`):
- Held no-turn hook `01db37b9`: 13 failed, 23 passed. New-session cases
  fail at the real pre-prompt send ("relay entity not found in the
  requested scope"); existing-session cases fail the one-turn assertion.
- Base hook `cb373487`: 13 failed, 23 passed. Existing-session cases
  fail custody (`delivered`/1 after SessionStart, expected `pending`/0);
  new-session cases fail the one-character budget (2360); the helper
  cases fail because SessionStart claimed and ACKed.

GREEN: focused 36 passed; full `tests/test_agent_relay_hooks.py` 268
passed; `tests/test_guidance_budget.py` 11 passed. Composition: main
`68a83fcd` changes none of the candidate's files; the three candidate
files applied onto a detached `68a83fcd` worktree gave 279 passed for
both files. No live host, installed service or publication action.


## Same-session move control (result-review HOLD)

The result review asked for one real-HTTP control. Test
`test_claude_session_start_move_keeps_pending_delivery_for_prompt_at_destination`
(`startup` and `clear`) runs the real SessionStart hook for one session id
in three Git projects, A, B and C. A registers the endpoint at generation
0. A delivery sent there stays `pending`/0 while SessionStart moves the same
endpoint to B (generation 1) and C (generation 2). Every SessionStart turn
uses `max_chars` 1 and makes no ACK. The first prompt at C makes one full-budget
turn, emits the original delivery before the matching ACK, and the delivery
ends `delivered`/1.

- Candidate hook: 2 passed. Base hook: 2 failed (SessionStart claims at the move).
- Full `tests/test_agent_relay_hooks.py` at below-normal priority: 269 passed,
  1 failed: `test_codex_hook_subprocess_preserves_scope_across_startup_delay[prompt-two-second-delay]`,
  a Codex timing case this change does not touch. It passed 3 of 3 runs in isolation.
- Hook source unchanged by this control; only the test file changed.

## Verification follow-up

The strengthened move-control test (`0075ecff`) verifies all five emitted
destination scope fields and the exact wire ACK (delivery ID, claim token,
and destination container). Both real HTTP cases passed on `bbe76036`
in 11.30 seconds; the independent reviewer accepted them.

The first full Windows run stopped with 3,364 passes and one failure.
An old registration test expected full-budget delivery at `startup`
and used a fake that returned a claimed payload regardless of budget.
Move that test's stimulus to the preserved `resume` source so every
emit, scope, ACK, and budget assertion stays meaningful. The two real
startup/clear cases continue to assert registration-only custody. All
78 registration tests passed after this test-only update (`b7cbe39d`).
Retain the first full failure. No production file changed in this follow-up.

The corrected full Windows run on `f8bcdb03` stopped after 5,971
passes, with five skips, two expected failures and one unchanged
Codex SQLite test failure. Claim setup hit a 469 ms PRAGMA deadline
before the HTTP ACK or the modeled successor race. The exact node
passed in isolation on both `f8bcdb03` and the candidate. Both full
receipts remain available; the setup delay's cause is unknown.

## Result review

Agent technical review: Independent architect accepted the one-character
registration hook and the destination-scope control on Nov 30. The final
review separately accepted moving the unchanged full-budget assertions
to the preserved `resume` path.

Reviewed revision: `f8bcdb03` with hook `84d4d13e`, guide `2d58f12f`,
hook tests `0075ecff`, and registration tests `b7cbe39d`.

Verification adequacy: The distinct negative controls catch lost
pre-prompt addressability and premature startup ACK. The real HTTP move
cases prove exact endpoint and delivery continuity, destination scope
emission and one matching ACK. All 78 registration cases passed.
The unchanged Codex setup failure in the full run passed in isolation
on both revisions. The failed aggregate remains recorded. This verifies
isolated hook behavior; host receipt and unattended wake are separate.
