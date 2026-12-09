# OpenCode wake stays dead after a plugin reload during a granted wake

<!-- agent-workflow:start -->
**Outcome:** After an OpenCode location refresh reloads the Pallium plugin while a granted wake is still queued, the reloaded plugin regains wake ownership once that exact wake input has drained, so the next addressed delivery wakes the idle chat once without a user turn.
**Target:** `storage/sqlite_relay.py` (`relay_opencode_wake` enroll), `api/schemas.py` (`RelayOpenCodeWakeRequest`), `integrations/opencode/.opencode/plugins/pallium-v2.mjs` (`enroll`, successor proof, event loop).
**Scope:** An enroll may carry a complete settlement proof (generation, delivery, native input ID, terminal record ID). Relay accepts it only from a different owner after the previous owner's lease lapsed, at the same scope generation and native location, while custody is unresolved, and only when the exact binding snapshot matches. It then settles the wake (admitted, terminal) and continues the normal handoff. The plugin builds the proof from native history under strict rules, retries enroll on a custody refusal with that proof, and retries a refused enroll on that chat's next idle with one bounded follow-up.
**Constraints:** No OpenCode patch, polling loop, replay, lease-only handoff, live row edit or model-note fallback. Absent, partial or ambiguous proof, a live previous lease and moves keep custody. The proof never authorizes a claim or a prompt.
**Completion criteria:** The stock 2.4.4 reload reproduction (grant, queued input, location refresh, successor refused, original input drains to a succeeded idle) settles after the drained input's idle and the second addressed delivery wakes exactly once with Relay context. Relay negatives refuse a live lease, a missing proof, a non-distinct terminal, a stale snapshot and a move; a partial proof is a 422.
**Requirement baseline:**
{"source": "2026-12-09 installed OpenCode bare wake followed by a chat whose automatic wake stopped; owner assignment through the Pallium manager", "outcome": "After an OpenCode location refresh reloads the Pallium plugin while a granted wake is still queued, the reloaded plugin regains wake ownership once that exact wake input has drained, so the next addressed delivery wakes the idle chat once without a user turn.", "scope": "An enroll may carry a complete settlement proof (generation, delivery, native input ID, terminal record ID). Relay accepts it only from a different owner after the previous owner's lease lapsed, at the same scope generation and native location, while custody is unresolved, and only when the exact binding snapshot matches. It then settles the wake (admitted, terminal) and continues the normal handoff. The plugin builds the proof from native history under strict rules, retries enroll on a custody refusal with that proof, and retries a refused enroll on that chat's next idle with one bounded follow-up.", "constraints": "No OpenCode patch, polling loop, replay, lease-only handoff, live row edit or model-note fallback. Absent, partial or ambiguous proof, a live previous lease and moves keep custody. The proof never authorizes a claim or a prompt.", "completion_criteria": "The stock 2.4.4 reload reproduction (grant, queued input, location refresh, successor refused, original input drains to a succeeded idle) settles after the drained input's idle and the second addressed delivery wakes exactly once with Relay context. Relay negatives refuse a live lease, a missing proof, a non-distinct terminal, a stale snapshot and a move; a partial proof is a 422."}
**Relationships:**
{"schema_version": 1, "sources": null, "pull_requests": ["https://github.com/rore/Pallium/pull/474"]}
**Risk:** High
**Complexity:** Moderate
**Reason:** It adds a second way to settle wake custody (SQLite) and changes when a reloaded plugin retries enrollment.
**Discovery:** See "Investigation" below. A plugin instance draws a random owner ID, so a reload is a new owner. While a granted wake is unsettled, Relay refuses that owner (first as a live owner, then as unresolved custody), and only the vanished original owner could settle it. The plugin retries a refused enroll once after 30 s, and never again after a custody refusal.
**Material assumptions:** Stock OpenCode treats a same-ID prompt as idempotent (measured on 2.4.4 and 2.4.6; later versions are not proven): while queued it returns the existing inbox item, and after delivery it creates no new input and no model call (it may add one input-less idle). The native wake input ID is deterministic per endpoint and generation, and only the Pallium plugin submits IDs with that prefix. If either stops holding, the proof is unsound.
**Plan:** Server: on enroll, if the request carries a complete proof, the previous owner differs and its lease lapsed (the live-lease refusal still runs first), the scope generation and location are unchanged, and custody is unresolved, then the existing binding check has already matched generation, delivery and native input ID exactly. A terminal ID equal to the input ID is refused. Otherwise the wake is marked admitted and terminal with the terminal operation's retry delay, and the normal handoff continues. Without proof, or after a move, the existing deferral applies. Plugin:
- Proof: this endpoint's last wake marker in native history with the exact text, deterministic ID and valid metadata, appearing once, with no other marker for its generation. The next user-or-idle record after it must be an idle with a distinct valid ID and a recognized outcome (succeeded, failed or interrupted). Any intervening user input fails the proof.
- On a custody refusal outside restore recovery, read native history once; if the proof holds, retry enroll once with it.
- A live-owner or custody refusal marks the item refused; success clears it. On that chat's execution-finished or idle event, a refused item retries enroll; if refused again, one retry 16 s later (one per item until it runs).
**Verification plan:**
- Relay proof rules and schema strictness → `tests/test_opencode_wake_on_send.py`.
- Stock 2.4.4 reload acceptance and the same-ID resubmission fact → `tests/test_opencode_queued_stale_wake_e2e.py`.
- Existing wake suites and the plugin suite stay green → `tests/test_opencode_relay_wake_e2e.py`, `integrations/opencode/tests/v2-plugin.test.mjs`.
**Plan review:** Agent technical review: independent Pallium manager, technical plan review of 2026-12-09. The strict exact-input/first-idle proof and the bounded event-driven retry were accepted as the right shape, conditional on the same-ID probe on the installed OpenCode version, which was then run (see Evidence). Result review is still required.
**Approvals:** Approved by user 2026-12-09 14:28 UTC: "Yes, install now (Recommended)" (install before review of the reload fix)
**Exceptions:** —
**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

- Stock 2.4.4 reload reproduction `test_plugin_reload_after_grant_keeps_waking`, on main: the second addressed message stays pending and never wakes (1 wake row, delivery pending). With the candidate, strict proof, passing: the successor is refused while the old instance stays live during the held model call; after release the original input drains to a succeeded idle; the idle retry is still refused by the live lease; the 16 s retry is refused for custody, then accepted with proof. The second message is granted, its context returns 200, the idle succeeds and it reaches terminal: exactly one new wake input, delivery delivered.
- Stock 2.4.4 `test_same_id_native_prompt_resubmission_report`: a same-ID prompt while queued returns the existing item (one inbox row). After delivery and its idle, it creates no new input and no model call, and adds one idle with no input before it.
- Stock 2.4.6 (the installed OpenCode version) same-ID probe: identical to 2.4.4. There is one inbox row while queued, and after the first idle no new input or model request, only one input-less idle.
- Installed witness (with the owner's approval to install before review): after a service restart and one location refresh, the reloaded plugin settled the stranded wake through the proof path, because the owner changed while that generation was unsettled. Native history shows that generation's marker once, followed by its idle (succeeded) with no user input between. The next addressed delivery then woke the chat without a user turn. Its marker appears once, its first idle succeeded, and it reached admitted and terminal.
- Result review round 1 (two findings), corrected:
  - (1) A proof read or retry rejection during location disposal was unhandled, and overlapping idle events could start parallel retries. The proof read now catches and defers only that chat. Idle-event retries allow one in flight per chat; the delayed retry clears only its own handle. Plugin control `a refused successor survives a rejected proof read and overlapping idle events with one retry in flight` fails on the previous plugin and passes now.
  - (2) The stock assertion accepted any later enroll 200. It now requires the accepted successor enroll to carry the exact original generation, delivery, native input ID and the ID of that input's first idle (no user input between), and it correlates the second delivery: one granted generation, its input carrying that delivery, delivery attempts 1, first idle succeeded. It passes on stock 2.4.6.
- Result review round 2, corrected: the delayed +16 s retry called enroll outside the in-flight guard, so an idle event and the timer could overlap. Both now go through one per-chat guard (checked and set before enroll, cleared when it settles); the timer handle is kept until its own retry completes. Plugin control `the delayed successor retry shares the in-flight guard with idle retries` (fake clock, delayed enroll held, idle events during it) asserts one request in flight and no extra scheduled retry. It fails on the previous plugin and passes now.
- Relay: `test_a_successor_settles_a_drained_granted_wake_only_with_exact_native_proof` and `test_enroll_settlement_proof_must_be_complete` pass. Earlier candidate runs: wake suites 126 passed; plugin suite 345 of 347 (the known "fresh supersession" pair).

## Investigation

Installed symptom: a wake turn reached the model without Relay context and its
first idle succeeded. Afterwards the chat received no automatic wakes; its mail
was picked up only on ordinary turns. The stored wake stayed granted, not
admitted and not terminal, with an owner whose lease had lapsed about 15 s
after a location refresh, and no later renewal or new owner.

Trigger: a scoped location refresh after an install disposed the OpenCode
location and reloaded its plugins while a granted wake was queued behind a busy
turn.

Stock reproduction, in order: grant, queued wake input, location refresh, new
plugin instance. The old instance keeps polling (and re-issuing `legacy`)
while the busy model call runs, so the successor is refused as a live owner,
including its single 30 s retry. When the busy turn ends, the old instance's
detach is refused for custody and it stops. The original input then drains in
the successor's chat with no binding, which is the bare successful turn. No
later enroll runs, so later deliveries never wake the chat.

Limits:
- The installed enqueue time is inferred, not captured.
- A coalesced case (another user input between the marker and its idle) is
  not accepted: that chat keeps the pre-fix behavior (no automatic wake; mail
  arrives on ordinary turns) unless a stock proof shows the case is safe.
- An obsolete queued wake input still produces one bare turn. Stock exposes
  `session.inbox.cancel` ("Cancel an inbox item that has not yet been
  delivered"), a candidate follow-up that is not exercised here.
- The old owner re-issues `legacy` every poll while its wake is queued behind
  a busy model call; stock dedupes the same-ID prompts, but each issue is a
  Relay write. Pre-existing, separate.

## Result review

- Agent technical review: Pallium manager result review over Relay, 2026-12-09, in three rounds (round 1 at 1875a0ec: unhandled proof-read rejection and an assertion that accepted any later enroll; round 2 at 5d32ea4f: the delayed retry bypassed the in-flight guard; round 3 at a0c3e28b: GO).
- Reviewed revision: a0c3e28b7befcfb8af3f910236dd8aeccb1c733c
- Verification adequacy: Adequate. The shared guard holds through both idle and delayed enroll calls; its mutation control fails on 5d32ea4f and passes on a0c3e28b, with 11 focused plugin tests passing. The exact stock 2.4.6 proof, handoff and next-idle assertions passed on 5d32ea4f, and the guard change does not alter the tested stock behavior, so they were not rerun. The earlier installed witness stands.
