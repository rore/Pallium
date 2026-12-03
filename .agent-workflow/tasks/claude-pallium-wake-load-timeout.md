# Give the metadata-only Claude scope move a 3 s timeout

<!-- agent-workflow:start -->
**Outcome:** A moving Claude Stop whose metadata-only scope move is answered late, but within 3 s, still arms bound idle, so a queued delivery wakes the session unattended when no wake is already in flight.
**Target:** Claude Stop hook scope move (`integrations/claude-code/hooks/common.py`).
**Scope:** Change the per-request timeout of the frozen metadata-only move from 0.75 s to 3 s. Add one regression test.
**Constraints:** Keep the move metadata-only (max_chars=1, no claim). Keep one exact retry and no blind retry. Two missing responses still arm nothing. Typed prompts, the marked wake turn's claim, legacy Stop pickup, the wake registry and dispatch are unchanged. Keep everything within the existing Stop deadline.
**Completion criteria:** With the move answered after 1.2 s and a delivery queued while the session was busy in the old scope, stock Claude wakes unattended, the model receives the exact payload, the delivery ends delivered/1, and the wake turn's first native Stop succeeds. Before the fix, the same setup misses the wake.
**Requirement baseline:**
{"source":"Manager assignment: Claude wake reliability, moving-Stop timeout slice (split from the marked-turn claim)","outcome":"A moving Claude Stop whose metadata-only scope move is answered late, but within 3 s, still arms bound idle, so a queued delivery wakes the session unattended when no wake is already in flight.","scope":"Change the per-request timeout of the frozen metadata-only move from 0.75 s to 3 s. Add one regression test.","constraints":"Keep the move metadata-only (max_chars=1, no claim). Keep one exact retry and no blind retry. Two missing responses still arm nothing. Typed prompts, the marked wake turn's claim, legacy Stop pickup, the wake registry and dispatch are unchanged. Keep everything within the existing Stop deadline.","completion_criteria":"With the move answered after 1.2 s and a delivery queued while the session was busy in the old scope, stock Claude wakes unattended, the model receives the exact payload, the delivery ends delivered/1, and the wake turn's first native Stop succeeds. Before the fix, the same setup misses the wake."}
**Relationships:**
{"schema_version":1,"sources":null,"pull_requests":["https://github.com/rore/Pallium/pull/457"]}
**Risk:** Elevated
**Complexity:** Simple
**Reason:** Redline reports a gray path (`integrations/claude-code/hooks/common.py`), so the floor is Elevated. Simple: one constant and one test.
**Discovery:** On installed `979fa81d`, a moving Stop under service writer contention got both frozen move attempts back as TimeoutError at about 750 ms. The service logged those turns at 234 and 458 ms, so the rest was queueing. The outcome was `unknown` and nothing was armed. Recent installed logs show committed `/relay/turn` at p99 1051 ms and max 1796 ms service-side. Seven pre-admission `relay_busy` rejections came back in 0.5–1.0 s, except one in 15.1 s. That installed incident's two-hour block was not caused by this: an earlier wake held a same-endpoint `wake_inflight` reservation, which only the exact ACK releases (`reservation_exists`). This fix covers the case with no wake in flight.
**Material assumptions:** A move that is answered late is committed and idempotent under its exact frozen payload; if a late answer turns out not to be replay-safe, stop and return to planning. A 3 s cap covers committed turns plus queueing seen on installed services; if late answers above 3 s become common, revisit the bound rather than add retries. Two POSTs (plus one GET on a legacy pin) fit inside the 14 s usable Stop budget, and every request stays capped by the shared deadline.
**Plan:** Raise the metadata-only move timeout to 3 s in `claude_scope_move_then_bind_idle`. Add `test_slow_move_answer_still_arms_bound_idle`, which answers the move after 1.2 s through the real hook, HTTP and SQLite fixture. Reuse the existing tests for both-lost, one exact retry, and no claim. Qualify on stock Claude with an isolated home, service and a delaying proxy, before and after.
**Verification plan:**
- Late move still arms bound idle → new regression test (fails at 0.75 s, passes at 3 s).
- Both responses lost arms nothing; at most one identical retry; no claim during the move → existing `tests/test_claude_wake_scope_move.py` controls.
- No regression → all `tests/test_claude_*.py`; required hosted CI on the PR head.
- Unattended native wake → isolated stock Claude, before and after, with the move answered after 1.2 s.
**Plan review:** Agent technical review: independent Pallium architecture review gave GO on plan and result at `b2afd733` against `979fa81d`. It confirmed the 3 s cap, the same frozen payload for both POSTs, and that two missing responses still arm nothing. Its timing note: on a legacy pin, a GET runs first under the same timeout, so up to 9 s of the 14 s usable Stop budget. No product change was needed. A second note narrowed the incident attribution to the no-in-flight case.
**Approvals:** Not required at this risk level.
**Exceptions:** —
**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

- `b2afd733`: timeout 0.75 → 3 s in `claude_scope_move_then_bind_idle`, plus the regression test and a `slow` mode in the test harness.
- The first record text was appended to #455's Work Record by mistake. This commit restores that record and moves the evidence here. The Work Record was written after the code commit; the `workrecord.commit_order` advisory reflects that honestly.

## Evidence

- `test_slow_move_answer_still_arms_bound_idle` fails with 0.75 s and passes with 3 s. Whole file: 31 passed. All `tests/test_claude_*.py`: 364 passed, 4 skipped.
- Isolated stock Claude, move answered after 1.2 s, delivery queued while busy in the old scope:
  - before (`979fa81d`): two Stop TimeoutErrors (771 and 754 ms), the row busy in the old scope, the delivery pending with 0 attempts, no wake.
  - after: bound idle in the new scope, wake 2.8 s after send, the model received the exact payload and acted, `delivered/1`, and the wake turn's first native Stop completed.

## Hosted CI

First failure on head `b5ef0e6d`: hosted run 47117612528, Linux 3.13, at `test_hook_ack_rearms_next_codex_batch_without_changing_ack_contract`. It failed during `/relay/messages` seeding, with `setup_pragma` at 1531 ms and 1519 ms of acquisition CPU. The Claude regressions passed on both Linux versions, and the failing Codex node passed locally unchanged. Redline, Agent Workflow and Windows smoke were green. The manager is investigating a setup-path failure shared with #458 and kept the first logs and JUnit results. No repeated CI and no timeout or test changes here.

Fixture isolation for that node, separate from the product change and not a SQLite root-cause fix: each of its two seed sends to `/relay/messages` runs inside the existing audited `relay_admission_clock` with `expected_admissions=1` on the client fixture's storage. Native time is restored and asserted before the claims, stale ACK, exact ACK and every rearm/custody assertion. Those assertions and all production bytes are unchanged. The audit proves one writer per send: the node passes at 1 and fails the audit at 2. Locally, `tests/test_codex_wake.py` and `tests/test_claude_wake_scope_move.py` give 284 passed and 1 failed. The scope-move module alone, which this diff does not touch, gives 1 to 2 setup errors per run under local machine load, where `register_claude_wake` returns False inside its 1 s timeout. That is recorded as an observation, not changed here.

Agent technical review of the fixture isolation: independent Pallium architecture review, GO for plan and result on test blob `dcc67d83` over `2503a24d`. It confirmed one audited writer per seed send on the router storage, native time before the first claim, and unchanged assertions and production files. It reused the subject pass and the expected-count negative control. This is not a green combined run, and not a diagnosis of hosted SQLite latency.

## Result review

Agent technical review: independent Pallium architecture review, GO for the slow moving Stop with no wake in flight.
Reviewed revision: `b2afd733`.
Verification adequacy: the timeout-threshold regression test and the isolated stock Claude before/after support this slice. The test-suite result was reused with no rerun. Hosted CI on the revised head remains required.
