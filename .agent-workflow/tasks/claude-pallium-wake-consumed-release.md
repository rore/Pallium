<!-- agent-workflow:start -->
**Outcome:** A Claude wake reservation whose wake frame the host has already consumed no longer blocks later wakes: when the Claude UserPromptSubmit hook runs an internal wake turn and the server admits that turn, the session's `wake_inflight` reservation becomes `busy`, so the turn's Stop can re-arm idle and the still-pending delivery is woken again once any orphaned claim lease expires.
**Target:** Claude wake registry (`core/claude_wake.py`), Relay turn admission (`app/dependencies.py`, `api/schemas.py`), Claude UserPromptSubmit hook (`integrations/claude-code/hooks/user_prompt_submit.py`), base origin/main 3c132274.
**Scope:** One new `claude_turn_admission` value (`"wake"`) sent only by internal wake turns; server admission releases that session's `wake_inflight` to `busy`; focused route/hook boundary tests in `tests/test_claude_wake_dispatch.py`; this record.
**Constraints:** ACK release and elapsed-time behavior unchanged (time still never releases a reservation). A refused or failed wake-turn admission keeps the fence. Ordinary prompts, Stop hooks and Codex/OpenCode unchanged. No change to frame content (the marker fix is a separate release). No installed service, active host, commit or publication changes without manager approval.
**Completion criteria:** Boundary control reproducing incident M2 through the real router, Relay store and actual hooks is red on base: the Stop claim orphans the reserved delivery, the wake turn claims nothing, and recovery never re-wakes after lease expiry. On the candidate, the same sequence re-wakes exactly once after lease expiry and the delivery is delivered and ACKed. The existing crash-after-claim fence test and wake, dedup, resume and durability tests stay green.
**Requirement baseline:**
{"source":"owner directive relayed to manager, message claude-pallium-m2-owner-priority-2026-11-30","outcome":"A Claude wake reservation whose wake frame the host has already consumed no longer blocks later wakes: when the Claude UserPromptSubmit hook runs an internal wake turn and the server admits that turn, the session's `wake_inflight` reservation becomes `busy`, so the turn's Stop can re-arm idle and the still-pending delivery is woken again once any orphaned claim lease expires.","scope":"One new `claude_turn_admission` value (`\"wake\"`) sent only by internal wake turns; server admission releases that session's `wake_inflight` to `busy`; focused route/hook boundary tests in `tests/test_claude_wake_dispatch.py`; this record.","constraints":"ACK release and elapsed-time behavior unchanged (time still never releases a reservation). A refused or failed wake-turn admission keeps the fence. Ordinary prompts, Stop hooks and Codex/OpenCode unchanged. No change to frame content (the marker fix is a separate release). No installed service, active host, commit or publication changes without manager approval.","completion_criteria":"Boundary control reproducing incident M2 through the real router, Relay store and actual hooks is red on base: the Stop claim orphans the reserved delivery, the wake turn claims nothing, and recovery never re-wakes after lease expiry. On the candidate, the same sequence re-wakes exactly once after lease expiry and the delivery is delivered and ACKed. The existing crash-after-claim fence test and wake, dedup, resume and durability tests stay green."}
**Relationships:**
{"schema_version":1,"sources":[],"pull_requests":[]}
**Risk:** High
**Complexity:** Simple
**Reason:** Changes an accepted wake-reservation invariant on the Relay wake path (`app/**`, `core/**`, installed hook) and adds an additive field to the red-zone `api/schemas.py` Relay turn contract. A wrong release could put two wake frames in one host queue; a missing release leaves recipients unwakeable until a typed prompt.
**Discovery:** Incident M2, 2026-11-30, recipient's own transcript plus service log and traces:
1. The recipient's Stop hook registered idle at about 13:00:22Z, which triggered a wake attempt for a pending delivery.
2. The attempt's pending check passed, and the Stop hook's `relay_turn` claimed the delivery at 13:00:23.574.
3. The wake transport was accepted at 13:00:23.82, leaving `wake_inflight` set for that delivery.
4. The Stop hook neither emitted nor ACKed. Its 0.75s turn timeout is the likely reason; this is unproven.
5. The wake turn ran ("wake notice without any message attached"), and its claim got nothing while the lease was held.
6. After the lease expired, the delivery was pending again, but `registration.idle` was False. Every 30s recovery attempt was deferred until a typed prompt's ACK.
Code facts:
- `register()` preserves `wake_inflight`.
- `mark_busy()` is a no-op on `wake_inflight`.
- Only `release_delivery(exact id)` on ACK releases a reservation, and `rearm_inflight`/`clear_inflight` are no-ops.
- `_relay_turn_admission` runs only after a successful turn.
Existing test `test_crash_after_claim_idle_stop_rewakes_actual_claude_hook_once` requires the fence to hold when the wake turn's claim is refused (503).
**Material assumptions:**
- (A1) A strictly recognized internal-wake prompt in UserPromptSubmit proves the host consumed the queued wake frame for that session, and at most one Pallium frame per session is outstanding because of `reservation_exists`. Evidence against: a second Pallium frame for the same session queued while a reservation exists. Action: bind the release to the reserved frame's marker instead.
- (A2) The admission callback runs only for successfully admitted turns. Evidence against: the callback runs on refusal. Action: gate on result.
- (A3) A hook/service version skew is bounded by the install procedure, which updates and then restarts. An old service rejects `"wake"` with 422, so wake turns lose their claim until restart. Action: the plan reviewer decides whether the hook needs a 422 fallback.
**Plan:**
- Schema: `claude_turn_admission: Literal["none", "wake"]`.
- Registry: new `release_consumed(recipient_endpoint_id, runtime, session_ref)`. It moves the single `wake_inflight` whose `recipient_endpoint_id` matches (or a legacy endpoint-less reservation for the same runtime and session) to busy, with the same durable write and fencing as `release_delivery`. It is independent of container, so a container remap still releases. `mark_busy` is unchanged.
- Admission: for `"wake"`, call `release_consumed` with the admitted turn's `result["session"]["endpoint_id"]`, then the usual `mark_busy`. `"none"` and default behavior are unchanged.
- Hook: when `internal_wake` is true, pass `claude_turn_admission="wake"` to `relay_turn`.
- Tests: the M2 boundary control through `create_router`, the Relay store, the actual Stop and UserPromptSubmit hooks, and a controlled clock and transport (red on base, green on candidate). A refused wake-turn claim keeps the fence (the existing test). An ordinary prompt never releases. Schema rejects other values and non-Claude runtimes.
**Verification plan:**
- M2 re-wake after an orphaned Stop claim → new boundary test in `tests/test_claude_wake_dispatch.py`, red on base.
- The fence holds when the wake-turn admission is refused → the existing `test_crash_after_claim_idle_stop_rewakes_actual_claude_hook_once` stays green.
- An ordinary prompt never releases a reservation → new registry/route assertion.
- No regression → `tests/test_claude_wake_dispatch.py`, `tests/test_claude_wake_durability.py`, `tests/test_claude_wake_registration.py`, `tests/test_agent_relay_hooks.py`.
**Plan review:** Agent technical review: clean-context read-only subagent, GO with required changes:
- Use an endpoint-exact `release_consumed` instead of `mark_busy(release_inflight)`, which also covers the container-remap gap.
- Update the schema tests to make `"wake"` valid for Claude and invalid for other runtimes.
- Add the M2 boundary test on the crash-after-claim fixture, and fix the stale fence comment.
Reviewer findings recorded:
- A1 holds: at most one frame per session.
- The fence is kept on 503 and on errors, because admission runs only after success.
- A timeout before admission keeps the fence, and the session is stuck until a typed prompt, as on base.
- Version skew: an old service returns 422 for `"wake"` and the hook swallows it, so a wake turn claims nothing until restart. No hook fallback; the install procedure must restart the service when the new hooks go live.
**Approvals:** Owner directive (verbatim, in session): "i want to validate the fix and to get it ready, and tell the manager i want to prioritize it". Manager notified; isolated worktree only, no live changes. Approved by user 2026-11-30T15:46:05Z: "Approve" (answer to the question: "PR #450 (the stuck-wake fix) touches the Relay API schema, so the repo's workflow classes it High risk. High risk requires a recorded human approval, quoted word for word, and the manager is an agent, so their approval doesn't count. Do you approve this High-risk change?"). Publication approver per owner: "the manager should approve this".
**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

Branch `claude-pallium/wake-consumed-release`, base `3c132274`, isolated worktree.

- `core/claude_wake.py`: `release_consumed()` (endpoint-exact, legacy session fallback, durable write and fencing copied from `release_delivery`).
- `app/dependencies.py`: on `claude_turn_admission == "wake"`, release via the admitted session's endpoint, then the existing `mark_busy`.
- `api/schemas.py`: `Literal["none", "wake"]`. The Claude-only validator is unchanged.
- `integrations/claude-code/hooks/user_prompt_submit.py`: passes `claude_turn_admission="wake"` only when `internal_wake` is true.
- Tests:
  - `test_orphaned_stop_claim_after_accepted_wake_rewakes_once_after_lease_expiry`, through the real router, Relay store and actual Stop and UserPromptSubmit hooks.
  - `test_release_consumed_is_endpoint_exact_and_never_touches_non_inflight`.
  - Schema tests: `"wake"` is valid for Claude and rejected for Codex.
  - Fence comment updated.

## Verification

- RED on base: the M2 boundary test fails with "consumed wake left the reservation pinned". Recovery never re-wakes after lease expiry. The registry test fails because there is no `release_consumed`.
- GREEN on the candidate. These files at below-normal priority give 591 passed, 4 skipped, 0 failed:
  - `test_claude_wake_dispatch.py`
  - `test_claude_wake_durability.py`
  - `test_claude_wake_registration.py`
  - `test_agent_relay_hooks.py`
  - `test_claude_code_integration.py`
  - `test_claude_wake_instance_isolation.py`
- One Codex subprocess test (`test_codex_recognized_wake_output_failures_exit_two_in_subprocess`) failed once under full-suite load. It passes in isolation on both base and candidate, and in a full-file rerun of `test_agent_relay_hooks.py` (270 passed). It is unrelated to this change.
- The existing crash-after-claim fence test (refused wake-turn claim) stays green.
- Live: not run. No installed service or active host changes. Rollout needs a service restart together with the hook update (version skew note above).

## Result review

Agent technical review: clean-context read-only subagent on candidate diff `1aa8bccb`, GO.
Reviewed revision: working-tree diff `1aa8bccb` on base `3c132274`. The follow-up diff is `3a55ac7d` and changes tests only.
Verification adequacy: Adequate. The reviewer re-ran the focused tests (13 passed) and found the boundary test faithful to the incident through the real router, store, recovery and actual hooks.

Findings applied:
- The boundary test now drains the wake workers before the exactly-once transport count (`drain_claude_relay_wakes`).
- A typed prompt that runs ahead of the queued frame is asserted to leave `wake_inflight` untouched.
- The registry-test comment is clarified.

Re-verified after the fixes:
- RED on base, with "consumed wake left the reservation pinned".
- `tests/test_claude_wake_dispatch.py`: 72 passed, 2 skipped.

Recorded limits:
- If A1 fails on the base path (a Stop that claims, emits and ACKs the reserved delivery), the next Stop can reserve delivery B while frame A is still queued, and A's wake turn then releases B early. The effect is at most one extra queued wake turn per cycle: bounded and harmless. Binding the release to the frame marker (after the marker release) closes it.
- Rollout: hooks and service must ship together. An old service returns 422 for `"wake"`, which leaves wake turns claiming nothing until restart. `scripts/install-service.ps1` performs the restart.

## Delta plan v2 (manager assignment: exact frame identity, old-service compatibility)

Requirements:
- An old service must still admit and claim turns from new hooks.
- A late old frame must not release a newer reservation.
- The marker is the exact frame identity, compared with the durable reservation identity. A release fails closed when proof is absent or mismatched.

The branch is restacked on the marker commit (PR #449, `284b4204`). The v1 candidate diff is retained privately.

Design:
1. `app/claude_wake.py`: each attempt generates `frame_id = uuid4().hex` and passes it to the registry and the transport (`claude_wake_transport(socket, token, frame_id=frame_id)`). The default two-argument transport contract is unchanged, so test transports keep working.
2. `app/claude_wake_transport.py`: `_wake_frame(frame_id=None)` uses the given lowercase 32-hex id as both `msg_id` and marker, or generates one. An invalid id makes the transport fail before the frame (outcome deferred, native-retry-safe).
3. `core/claude_wake.py`:
   - `attempt(..., frame_id=None)` stores `wake_frame_id` on the `wake_inflight` reservation in the same durable write that precedes transport.
   - The loader accepts the optional `wake_frame_id` key.
   - `release_consumed(recipient_endpoint_id, frame_id)` releases only the single `wake_inflight` whose endpoint and `wake_frame_id` both equal the given values. Absent, None or mismatched proof leaves it unchanged. Endpoint-less legacy matching is dropped.
4. Wire contract, which is additive so an old service ignores it:
   - The schema drops the `"wake"` enum value. `claude_turn_admission` goes back to `Literal["none"]`.
   - It gains an optional `claude_wake_frame_id: str | None` with pattern `^[0-9a-f]{32}$`, Claude-only, and incompatible with `claude_turn_admission="none"`.
   - The route strips it from the store call, like `claude_turn_admission`.
5. `app/dependencies.py`: on an admitted Claude turn with `claude_wake_frame_id`, call `release_consumed(endpoint, frame_id)`, then the existing `mark_busy`.
6. Hooks:
   - `user_prompt_submit.py` extracts the marker from a strictly matched v1 notice and passes `claude_wake_frame_id` to `relay_turn`. A legacy notice sends nothing (fail closed).
   - `common.relay_turn` gains the passthrough parameter.

Tests:
- The existing M2 boundary test, adapted so the marker comes from the actual transported frame: RED on base, GREEN on the candidate.
- New late-old-frame regression:
  1. Reserve A (frame fa) and transport it.
  2. A's delivery is claimed and ACKed by Stop (`release_delivery`, so busy), and Stop goes idle.
  3. Reserve B (frame fb).
  4. The wake turn carrying marker fa is admitted: B stays `wake_inflight`, with no re-transport.
  5. The fb turn releases B.
- Registry exactness: wrong frame, wrong endpoint, None frame, legacy reservation without a frame id, and the durable round-trip of `wake_frame_id` across a reload.
- Schema: a valid frame id is accepted, while a bad pattern, a non-Claude runtime and the combination with `"none"` are rejected.
- Old-service compatibility: post the new field to the base-schema route and verify admission and claim, or prove extra-field tolerance with `RelayTurnRequest`.

Rollback note: an older service would reject a durable item that carries `wake_frame_id`, and loader behavior on an unknown key decides what happens. The plan review must check this.

## Delta plan v2 review

Agent technical review: clean-context read-only subagent, GO with required changes. All of them are applied:
- The frame id omits its key when None.
- Every transition out of `wake_inflight` clears it: the attempt reset, `mark_busy`, `release_delivery` and `release_consumed`.
- The loader accepts the key only on `wake_inflight` rows, as 32 lowercase hex.
- `probe` forwards the id.
- A rollback runbook step is added.
- Test transport fakes stay unchanged because the id reaches the transport through a context variable, as explained below.

Confirmed by the review:
- `RelayTurnRequest` uses pydantic's default `extra="ignore"`, and `model_dump()` drops unknown keys, so an old service admits and claims a new hook's turn.
- A late old frame cannot match because the frame id is a per-attempt uuid4.

## Implementation v2

The branch is restacked on the marker commit (PR #449, `284b4204`).
- `app/claude_wake.py`: the wake worker generates `frame_id = uuid4().hex`. It sets it on `app.claude_wake_transport.wake_frame_id`, a `ContextVar` that is reset in `finally`, and passes `frame_id` to `registry.attempt`. The existing transport fakes keep their two-argument signature.
- `app/claude_wake_transport.py`: `_wake_frame()` uses the context frame id as both `msg_id` and marker, falling back to a fresh uuid4.
- `core/claude_wake.py`:
  - `_Registration.wake_frame_id` is stored in the durable write that precedes transport, and cleared on every exit from `wake_inflight`.
  - `release_consumed(recipient_endpoint_id, frame_id)` requires a single exact match of endpoint and durable frame. The endpoint-less legacy match is removed.
  - The writer omits a None key. The loader accepts it only on `wake_inflight` rows, as 32 lowercase hex.
- `api/schemas.py`:
  - `claude_turn_admission` is back to `Literal["none"]`.
  - The new additive optional field `claude_wake_frame_id` (pattern `^[0-9a-f]{32}$`) is Claude-only and incompatible with `"none"`.
- `api/routes.py`: the field is stripped from the store call, like `claude_turn_admission`.
- `app/dependencies.py`: an admitted Claude turn carrying `claude_wake_frame_id` calls `release_consumed`, then the existing `mark_busy`.
- `integrations/claude-code/hooks/user_prompt_submit.py`: `_WAKE_NOTICE_RE` captures the marker. A strict v1 notice sends `claude_wake_frame_id`; the legacy notice sends nothing (fail closed).
- `common.relay_turn`: passes the field through.

Rollback runbook: an older service's loader refuses a canonical file containing `wake_frame_id`, which happens only while a reservation is in flight. That refusal is fail-closed (no unsafe wake), but it stops all Claude wakes. Before starting an older service, move `capabilities.json` aside in the configured Claude wake directory (`wake_dir` from the service's binding: `claude-wake/` next to the data directory by default, or `PALLIUM_CLAUDE_WAKE_DIR`). Moving it aside drops any in-flight fence, which risks at most one duplicate wake per affected session.

## Verification v2

- RED on the marker base `284b4204`, 8 tests failing:
  - the M2 boundary test (pinned reservation);
  - registry exactness;
  - the late-old-frame test;
  - the durable round-trip;
  - four schema cases.
- The mixed-version tolerance test passes on both base and candidate, as expected: the old schema ignores the field.
- GREEN on the candidate:
  - the focused set: 18 passed;
  - `test_claude_wake_dispatch.py`, `test_claude_wake_durability.py`, `test_claude_wake_registration.py`, `test_agent_relay_hooks.py`, `test_claude_code_integration.py`, `test_claude_wake_instance_isolation.py` and `test_health.py`: 669 passed and 9 skipped. The one failure was the known Codex subprocess timing test, which passes in isolation.
- Exact regressions:
  - `test_orphaned_stop_claim_after_accepted_wake_rewakes_once_after_lease_expiry` now takes its marker from the actual transported frame, and asserts each wake turn reports exactly its own frame.
  - `test_late_old_frame_cannot_release_newer_reservation`: A is ACKed, B is reserved, and A's marker leaves B fenced; B's marker releases it.
- Candidate diff hash `e1192f13` (`git diff HEAD | git hash-object --stdin`).

## Result review v2

Agent technical review: clean-context read-only subagent on candidate diff `e1192f13` at HEAD `284b4204`, GO.
Reviewed revision: diff `e1192f13`. The follow-up changes only tests and this record: a stronger mixed-version test, a frame-builder assertion, and runbook detail.
Verification adequacy: Adequate. The reviewer re-ran the focused set (18 passed) and confirmed:
- every exit from `wake_inflight` clears the frame id;
- the writer omits a None key and the loader is strict;
- the ContextVar is read synchronously by the transport in the same thread, so the frame `msg_id` equals the stored id;
- the route strips the field before the store call.

Findings applied:
- The mixed-version test now sends `claude_wake_frame_id` and claims a pending delivery. It passes on the marker base, where the field is unknown and ignored, and on the candidate, which proves (a) directly.
- New test: the real `_wake_frame()` uses the reserved frame id.
- The runbook names the configured wake dir and the fence-drop consequence.

Optional nits not applied:
- `attempt` stores None for an invalid id while the ContextVar keeps it. The worker always generates valid hex, so this fails closed.
- No loader negative tests for the key on non-inflight rows or with bad hex. The loader code is reviewed.

## v3 delta: late admission and rollback custody

Findings:
- CodeRabbit (core/claude_wake.py:495), confirmed by the manager. An admission callback that lands after the turn's Stop strands the session `busy` with no recovery candidate. It happens both with and without a prior ACK.
- Manager. A `wake_frame_id` inside registration rows makes the base registry loader and the hook reader `_captured_wake_admission` refuse the whole snapshot while any reservation is in flight. Rollback then required moving the live registry aside.

Rejected direction: a wall-clock admission deadline. The hook can lose its request early (connection reset), so its Stop can register before the deadline while the callback is still running. The manager's probe showed the deadline-only candidate still flips to busy.

Delta:
- Persistence. Rows are back to the base shape. Frame ids live in one optional top-level `wake_frames: {recipient_endpoint_id: {"frame_id": 32-hex, "idle"?: bool}}` in the same atomic snapshot. `idle` is the last applied in-flight registration, absent when unknown. The new reader is strict about shape and refuses a non-dict map, a bad endpoint, a bad frame, a non-bool `idle` or an extra key. An orphan entry is dropped with a warning, and its row keeps the fence. Base readers ignore the key, and the base writer drops it while keeping `wake_inflight`. After that, a frame release fails closed and only the exact ACK releases the fence (lease recovery skips `wake_inflight`).
- Causal ordering. Registrations already apply in hook order through the intent compare-before-apply in `register()`. The UserPromptSubmit hook already registers busy through it. Changes:
  - The hook now always sends `claude_turn_admission="none"`, so the server never applies an unfenced busy stamp for a prompt, even when the busy registration's response is lost.
  - `claude_wake_frame_id` may ride with `"none"`.
  - Admission releases the exact frame, then returns for `"none"`.
- Release target. The registry keeps `inflight_idle`, persisted as the entry's `idle`: the last registration applied while in flight. It is None (unknown) on a new reservation. The owner asked that it survive a reload, because recovery skips `wake_inflight` and an unknown state would never release. Release goes to idle when Stop's idle came last (the turn ended), and to busy when the prompt's busy came last. An unknown disposition keeps the fence for ACK. Nothing invents a Stop. The ACK release (`release_delivery`) follows the same rule: idle only after a Stop idle came last; otherwise busy, as before.
- Accepted residual. A prompt whose busy registration failed completely leaves the row idle or unreachable during its turn. A wake may then queue an extra turn. That is recoverable; stranding the session busy is not. Old hooks (no `"none"`) keep the existing unfenced path. Ceiling: an in-memory registry (no `state_dir`, tests only) has no intents, so registrations apply in arrival order.

Plan review: Agent technical review: clean-context read-only subagent, GO with changes, on the deadline variant. Its persistence advice (lenient orphan drop, strict shape) is applied. The manager rejected the deadline part. The causal variant was then validated by the manager's independent probes: both confirmed-registration late orderings pass; the reload false-idle and lost-response fallback cases were found RED and are fixed in these bytes.

Verification:
- `test_admission_after_stop_idle_keeps_session_recoverable`: 4 cases (wake or typed turn × in-flight or ACKed). Red on 93fc662a.
- `test_on_time_fenced_wake_admission_releases_to_busy`.
- `test_reload_keeps_the_last_applied_disposition`: the prompt-busy and stop-idle reload arms.
- `test_release_follows_the_last_applied_registration_in_order`: ACK and exact release × idle, idle-then-busy, busy-then-idle.
- The M2 boundary through the real hooks asserts both wake prompts send `"none"`.
- Durability: top-level persistence, malformed shapes refused, orphan dropped, base registry read and rewrite keep the fence, hook reader accepts the new shape.
- Updated expectations: the short-prompt payload now carries `"none"`; the stubbed-registration failed-wake case stays `unreachable`.
- Pre-existing local failure, unrelated (it also fails on 93fc662a): `test_capacity_limiter_reserves_released_token_for_waiting_borrower`.

Rollback runbook (replaces the earlier one; corrected in v5): no registry move is needed and none is allowed, because moving the registry drops in-flight fences. An older service reads the snapshot, and its first write drops only `wake_frames`. In-flight fences survive. Lease recovery skips `wake_inflight`, so only the exact ACK releases them. The older service's ACK always releases to `busy`, so a session whose turn had already ended stays busy (not wake-eligible) until its next Stop or prompt registration. That is fail-closed, with no unsafe wake. Operator action to restore it: submit any prompt in that Claude session. Its Stop registers idle, and queued Relay messages then wake normally. The registry must not be edited or moved.

## Result review v3

Agent technical review: clean-context read-only subagent on the working-tree delta over `93fc662a`, GO-with-changes, 216 passed and 4 skipped.
Reviewed revision: working-tree delta over `93fc662a` before the persisted disposition and ACK rule. Its two changes were applied afterwards (ACK release follows the disposition; flip-back test), and the in-memory ceiling is documented.
Verification adequacy: Good for the registry and persistence logic, and adequate for the hook and compatibility. Every registration that applies to a `wake_inflight` row goes through the one `replace` that sets the disposition, including intent replay. Close and remove leave in-flight rows. The base loader accepts the new row key set, and the hook reader ignores the top-level key. Accepted residual: a prompt whose busy registration fails outright stamps no busy.

## v4 delta: pending intent outranks the applied disposition

Finding (independent delta review on `0312fbdb`, low): the reservation is made after the Stop hook's first idle registration, and the Stop's trailing idle then sets `inflight_idle=True`. If the woken prompt's busy registration is refused before it applies, a frame release would idle a running turn, because the hook always sends `"none"`.

Fix: `release_consumed` and `release_delivery` now read the disposition through `_disposition_locked`. The hook writes its intent before the request, and only a registration that applies deletes it. A pending intent with a boolean `idle` is therefore newer than the last applied registration, and it wins. Replaying the intent later still applies it. A missing or unreadable intent falls back to `inflight_idle`, which is the behaviour before this fix. Closed intents carry no `idle`, so they fall back too. The earlier accepted residual ("a prompt whose busy registration fails outright stamps no busy") is closed for releases.

CI fix: the rollback test now reads a pinned copy of the released registry (`tests/fixtures/claude_wake_abff75b8.py.txt`, byte-identical to `abff75b8:core/claude_wake.py`). CI test checkouts are shallow. The `test (3.12)` e2e `relay_busy` 503 failure is in a Codex-runtime test. It passed on 3.13 in the same run and passes locally.

Manager evidence (independent gate, before v4): core SHA-256 `59AFBA41…D48E` and durability tests `1F9C2D7A…BFD18E`. Actual hook plus held HTTP passed both lost-response arms (wake_inflight → idle, idle → idle). Private reload check: unknown stayed fenced, busy stayed busy, and idle became eligible only after the exact release. 10 durability/rollback tests passed.

Verification:
- New `test_pending_prompt_intent_outranks_an_earlier_stop_idle[frame|ack]` fails without the fix (2 failed) and passes with it.
- Durability, dispatch, Relay hooks and Claude Code integration: 532 passed, 4 skipped.

## Result review v4

Agent technical review: clean-context read-only subagent. On `0312fbdb` over `93fc662a`: GO, 492 passed and 4 skipped, one low finding and two nits. On `1e5f8cf4` (the fix): GO. The unlocked intent read is safe because writes are atomic with `os.replace` and server deletes run under `_lock`. Leftover intents carry the hook's latest intention, and close leaves no `idle`.
Reviewed revision: `1e5f8cf4`, plus this Work Record text.
Verification adequacy: Good. The late ACK, lost response, reload, rollback and refused-registration arms each have a test. The rollback test no longer depends on git history. One nit was applied (the `app/dependencies.py` comment). Not applied: the generation bump before the disposition read in `release_delivery`, which is the existing pattern and harmless.

## v5 delta: unknown intent, frame forwarding and rollback outcome

Findings (manager reproduction of CodeRabbit on `40a5280a`):
- A real pending busy intent that could not be read was treated as absent. An older Stop's idle then released both the frame and the ACK to idle.
- The prompt hook forwarded the frame even when no intent was published.
- The rollback runbook claimed lease recovery releases fences.

Fix:
- `_disposition_locked` reads the intent directly. FileNotFoundError means absent, and the applied disposition applies. Any other read error, or a malformed intent, is unknown: the frame release keeps the fence, and the ACK releases to busy. A pending closed intent falls back to the applied disposition.
- `register_claude_wake` now returns None when no intent was published, False when it was published but unconfirmed, and True when it applied. `user_prompt_submit` sends `"none"` and the frame only once the intent is published, so a lost HTTP confirmation still keeps both. Without a published intent the turn forwards no frame and keeps the server's busy stamp.
- `mark_busy` on a `wake_inflight` row now records the busy disposition durably, so a later ACK releases to busy. This fails closed: a session can stay busy until its next prompt only when the trailing Stop also publishes no intent.
- The rollback runbook is corrected, with the operator action.

Verification:
- The new tests below fail on `40a5280a` (6 failed) and pass on the candidate. The `absent`, `applied` and `lost-response` controls pass on both.
  - `test_unreadable_pending_intent_is_unknown_not_absent[unreadable|malformed × frame|ack]`
  - `test_absent_intent_follows_the_last_applied_stop[frame|ack]`
  - `test_unfenced_stamp_on_a_reservation_records_busy`
  - `test_claude_wake_prompt_forwards_frame_only_after_intent_publication[applied|lost-response|unpublished]`
- Two hook tests return to their base expectations, because their hook publishes no intent and keeps the server stamp.
- Focused suites, covering durability, dispatch, the Relay hooks, Claude Code integration and hook deadline safety: 542 passed and 4 skipped, plus 61 passed.

## Result review v5

Agent technical review: clean-context read-only subagent on `6365976b` over `40a5280a`, GO, 14 selected passed. No caller relies on a plain False. A lost HTTP confirmation keeps `"none"` and the frame. The `mark_busy` write-failure branch mirrors the existing busy branch. The `mark_busy` stamp from Stop's legacy turn is corrected by its trailing idle registration, and otherwise fails closed.
Reviewed revision: `6365976b`. `8b1ce2fa` adds only the runbook's operator action.
Verification adequacy: Good. Each manager and CodeRabbit arm has a test that fails on the previous head, plus controls for the absent intent and lost confirmation. Residual: a dropped frame leaves the fence to the exact ACK alone, as the runbook states.
