# Preserve Claude wake eligibility across repository moves

<!-- agent-workflow:start -->
**Outcome:** After a recoverable repository-move response loss, a credentialed Claude session can wake unattended and receive its queued Relay delivery through the same endpoint.
**Target:** Claude hooks, Relay wake registration and dispatch, SQLite pending-candidate lookup, and strict wake-state readers.
**Scope:** Confirm the moving Stop's destination and bind wake eligibility to its exact endpoint and generation. Preserve ordinary pull and endpoint-owned aliases and delivery custody.
**Constraints:** No cross-container wake authority, claim or credential transfer; no lease or timeout change. Preserve exact ACKs, legacy hooks and ordinary prompts. No in-place downgrade after writing bound rows.
**Completion criteria:** Both single-response-loss orderings deliver the same queued payload once with one durable ACK and first successful native Stop. A replacement endpoint or stale generation does not wake. A return trip refreshes the binding and credential-loss cleanup removes a valid bound row.
**Requirement baseline:**
{"source":"Repository-move reliability task","outcome":"After a recoverable repository-move response loss, a credentialed Claude session can wake unattended and receive its queued Relay delivery through the same endpoint.","scope":"Confirm the moving Stop's destination and bind wake eligibility to its exact endpoint and generation. Preserve ordinary pull and endpoint-owned aliases and delivery custody.","constraints":"No cross-container wake authority, claim or credential transfer; no lease or timeout change. Preserve exact ACKs, legacy hooks and ordinary prompts. No in-place downgrade after writing bound rows.","completion_criteria":"Both single-response-loss orderings deliver the same queued payload once with one durable ACK and first successful native Stop. A replacement endpoint or stale generation does not wake. A return trip refreshes the binding and credential-loss cleanup removes a valid bound row."}
**Risk:** High
**Complexity:** Moderate
**Reason:** Changes the Relay API and persistent wake authorization across repository scopes.
**Discovery:** Stop can publish idle in the destination while the endpoint remains in the source. An exact metadata-only move preserves the endpoint and historical delivery scope. An idle bound only to the scope can arm a replacement or stale generation.
**Material assumptions:** The existing one-character rendering limit prevents claim mutation. One exact retry within the existing hook deadline can recover either loss ordering. If both responses are lost or registration is unconfirmed, the delivery remains available to ordinary pull.
**Plan:** Use the locked existing endpoint move with a one-character budget and at most one identical retry. Publish bound idle only after a confirmed move from a listener advertising support. Use a single intent slot for old and new hooks. Check the endpoint and generation before registration and in the final SQLite pending-candidate read. Refresh bound idle on confirmed return trips. Validate the optional binding pair in strict readers while preserving exact close and ACK rules. Keep the old listener and no-credential Stop pickup paths.

Address the final PR review within the same scope: distinguish a definite binding mismatch from an unavailable lookup. Preserve a matching scoped intent on lookup failure, before any mutation. Return a distinct 503 for this case only. The live bound hook retries that response once with the identical POST, within the original one-second request budget and overall hook deadline. Generic errors and mismatches do not retry; replay still cannot grant idle. In `state_for`, keep the existing exact `wake_inflight` endpoint check first, regardless of the current binding. For other bound rows, return unknown unless both endpoint and generation match. API projections already have the generation; dashboard projections read it alongside the endpoint without per-row lookups. In the shared wake worker, capture the original callback scope and suppress `on_unreachable` when dispatch retargets to another container; for same-scope updates retain the storage `last_seen_at` guard.
**Verification plan:**
- Both response-loss orderings and custody → `tests/test_claude_wake_scope_move.py` and isolated stock Claude 2.1.334 qualification.
- Replacement, stale generation, delayed idle, return trip, and bound-row cleanup → exact controls in `tests/test_claude_wake_scope_move.py`.
- Compatibility and regression → affected Claude wake suites and required whole-change CI.
- Transient lookup failure, stale readiness, and retargeted unreachable outcome → focused registration, projection, and dispatch controls with the real hook/router/storage paths.
**Plan review:** Agent technical review: independent architecture review approved the single-intent-slot plan. Later review covered the move retry, generation checking, binding refresh, and strict readers. A clean-context plan review approved the three final PR corrections after confirming the exact retry budget, in-flight custody priority, and original-scope guard.
**Approvals:** Approved by user 2026-12-02: "i approve". Covers the repository-move plan and API wiring correction. The task owner's separate result approval for `90c3ea4d` is recorded on PR #455. The final review corrections stay within the approved repository-move scope.
**Exceptions:** —
**State:** Ready to implement
<!-- agent-workflow:end -->

## Evidence

- Focused scope-move suite: 26 passes on the reviewed code. The return-trip regression verified one wake, one real prompt-hook emission, and `delivered/1`. Credential-loss cleanup removed a valid bound row; malformed pairs were rejected.
- Isolated stock Claude Code 2.1.334 passed both single-loss orderings. The moving Stop retried the same metadata-only request, followed by one marked native wake, payload flush before one exact HTTP 200 ACK, and one model request carrying the payload. The first native Stop exited 0 and the destination was idle at its new generation. Both deliveries ended `delivered/1` without any intervening prompt or replay. Send-to-model was 0.93 s and 0.75 s, respectively.
- The earlier loaded regression run reported 1,089 passes, 4 skips, and three failures that did not reproduce when rerun in isolation or in the same order. A later seven-file hook/wake slice reported 640 passes and four skips. Whole-change CI remains required.

## Result review

Agent technical review: independent Pallium architecture review of the final return-trip, binding reader, and unbound-idle corrections.
Reviewed revision: `89b2709b` code and test snapshot, plus the independently approved wiring correction on `10d1dc59`: `a7cf41ea`, `05d69423`, `db71341d`, `800f62b6`, and `c879204e`.
Verification adequacy: Technical review accepted the focused and isolated native evidence for the move and gave GO on the verified wiring delta. The separate human result review and whole-change CI remain pending.

## Publication preflight

The import-boundary check found `api.routes → app.claude_wake`, which violates the thin API contract. Move construction of the same binding verifier into `app.dependencies.build_router` and pass it to the route as an optional callback. Keep direct router callers and legacy requests compatible; bound registration without a verifier must fail closed. Recheck the import boundary, the bound registration and refusal cases, and the full selected CI lane. The independent native evidence applies to the reviewed implementation; the wiring change still needs verification.

Independent architecture review and the task owner approved the wiring correction.

`app.dependencies.build_router` now supplies the existing verifier to the thin API. Verification still runs under the registry lock; direct router callers without a verifier reject bound requests in both durable and memory-only mode. Legacy registration remains supported. The refusal fixture exercises a failed endpoint lookup through the actual injected verifier.

Import-linter reported zero violations. `tests/test_claude_wake_scope_move.py` and `tests/test_claude_wake_registration.py` passed together: 105 tests.

The Windows full non-slow suite on `6aa7879a` (AnyIO 4.14.2) stopped at 3,135 passes, five skips, one xfail, and two Codex failures. The dashboard timing test passed serially on both the candidate and base. The delayed prompt subprocess hit its eight-second deadline again on the candidate and passed once serially on the base. The same timeout occurred during earlier OpenCode-only qualification, so a regression is not established. Preserve these failures without changing assertions or retrying the broad local suite. A draft PR can run the required hosted checks; merge remains blocked pending those checks and human result review.

## Final PR review

On `90c3ea4d`, Linux 3.12 and 3.13, Windows smoke, aggregate CI, Redline and Agent Workflow passed. The task owner approved the result. Final review found three actionable gaps in the same repository-move contract: transient verifier errors were treated as definitive mismatches, projections could report a stale bound row as ready, and a retargeted wake could mark an endpoint in the original scope unreachable. Correct these on this branch and reuse the prior native evidence for the unchanged move-loss path.

The correction preserves the intent on lookup errors, bounds the live retry to the typed response, and keeps replay busy-only. The API and dashboard pass the endpoint generation to the registry; a retargeted attempt cannot report an unreachable result to its old scope. The focused scope-move file passed 30 tests and the import-boundary check reported zero violations.

The affected scope-move, registration, dispatch, and dashboard files passed 243 tests with two skips. Independent result review cleared all three corrections after the retry test confirmed exact pending delivery custody before retry, no premature wake or ACK, and one successful ACK for that delivery after hook emission. Both final retry cases passed. The full non-slow lane is running on this correction; hosted CI must pass again on the new PR head.

## Qualification at `72b748ed`

The local full lane stopped after 6,065 passes at the Codex ACK boundary test's
initial claim. It returned `503 relay_busy` with 487 ms in `setup_pragma` before
the test reached its ACK scenario. The unchanged exact node passed serially.
This is a failed full run, with no evidence that the Claude correction caused it.

[Hosted Linux 3.12](https://github.com/rore/Pallium/actions/runs/46933345066/job/143648185333)
stopped after 9,628 passes at the periodic generation-race case. The real moving
Stop failed to establish initial idle before the test induced the generation
change. No transport or pending-delivery oracle in the race ran. The unchanged
case passed serially on Windows; the original hosted result remains failed.
No phase evidence identifies what refused the initial Stop.

Proposed test-only amendment: retain the real moving Stop and bound registry
write. In the immediate and periodic generation-race cases, run only that
prerequisite's Relay writers inside the existing audited semantic
admission scope. Assert the real bound state was established and include the
observed turn and registration HTTP statuses if it was not. Restore native
time before the send, the two intervening moves, and the final pending read.
Separate moving-Stop and native loss-ordering tests retain real timing. This
removes one source of unrelated deadline sensitivity; it does not attribute
the original failure to SQLite. Keep all generation-race assertions. Review
this plan before editing the fixture.

Independent review held the assumed writer count. The binding lookup itself
is read-only, but after `relay_turn` the registration calls `mark_active` as
a separate SQLite writer. The audited scope must cover exactly two admissions.
Assert the clock and storage writer are restored before sending and assert
native clock at both injected moves and the final pending read. Verify the
count with the fixture, which fails on either a missing or extra admission.

Clean-context plan review cleared that two-admission boundary. The fixture
observed HTTP 200 for the move and 204 for live bound registration, then
restored the original writer and clock. Both race variants passed with
assertions that the exact endpoint moved twice, the pending selector ran
under native timing, no transport was attempted, and D stayed `pending/0`.
All 30 scope-move tests passed before the final race-oracle strengthening;
both strengthened variants then passed. The two unrelated failures in the
PR-triggered Linux jobs also passed their unchanged exact serial cases.
The hosted aggregate remains failed.

Independent result review cleared the test-only amendment. It confirmed the
audited setup statuses, two endpoint-preserving moves, the exercised
native-time selector, and the unchanged pending-delivery custody assertion.
The final focused command passed both variants in 2.56 seconds. Import
boundaries are clean; local Agent Workflow has only the existing advisory
architecture checkpoint. Fresh hosted checks are required on the amended
head before merge.

The later [PR-triggered CI](https://github.com/rore/Pallium/actions/runs/46934821551)
also failed. One Linux job failed the Codex enrichment-cutoff fixture; the
other failed the Claude durability fixture with an initial `503 relay_busy`
and 1,404 ms in `setup_pragma`. Windows smoke and the separate [Redline and
Agent Workflow run](https://github.com/rore/Pallium/actions/runs/46934821529)
passed. Preserve both Linux failures and the earlier manual-run failure;
there is no green aggregate check for this head.

## Hosted qualification at `8d8fa8cf`

[CI run 46939892464](https://github.com/rore/Pallium/actions/runs/46939892464)
failed both Linux jobs. Windows smoke, Redline and Agent Workflow passed.
Linux 3.13 refused the Codex scope-move fixture's setup send before it
scheduled a worker: `503 relay_busy`, `pre_attempt_deadline`, 1,415 ms
acquisition-and-cleanup thread CPU in 1,422 ms wall. There was no native
SQLite error or phase breakdown. The unchanged exact node passed locally.
Linux 3.12 failed the initial Claude registration in the compaction-state
fixture and the enrollment in the Codex response-projection fixture. The
projection traceback reached `setup_deadline`. The Claude output gives no
refusal phase. None of the failed cases reached its intended behavior.

Test-only plan for the confirmed setup send: use the existing audited
admission fixture for exactly one HTTP send writer in
`tests/test_codex_wake.py`. Capture the actual post-persistence scheduling
arguments in the existing scheduler stub, and assert HTTP 200 plus one
callback. Outside the audited scope, assert the clock and original writer
were restored, then invoke the original scheduler with those exact
arguments and retain the worker, dispatch, move/refusal, durable outcome,
trace and historical custody assertions. Apply it to both standard cases
and the existing forced-move-refusal control. No production deadline or
behavior changes. Review the amendment before editing the test. Preserve
the Linux 3.12 failures independently; don't attribute either to the send.

Independent plan review gave GO on the one-writer boundary and exact
callback arguments. Both Linux 3.12 failures passed unchanged in a focused
local rerun. Their hosted failures remain on record.

All three affected Codex cases passed, including forced move refusal.
Independent result review confirmed that the response and callback identify
the same delivery, and that the native clock and writer were restored before
scheduling. Import boundaries passed; local Agent Workflow reported only the
existing architecture advisory. The selected full suite is running. Fresh
hosted checks are required before merge.

## Hosted qualification at `547778e8`

[CI run 46947143392](https://github.com/rore/Pallium/actions/runs/46947143392)
passed Linux 3.13 and Windows smoke. Redline and Agent Workflow passed; no
inline review finding remains. Linux 3.12 failed the non-compact SessionStart
branch check and the scope-move harness's initial enrollment. Both logged
`session_state_write_failed phase=pre_attempt_deadline`: the hook's file
lock budget expired before its first OS lock call or Relay request. This
signal does not measure SQLite or prove which file setup operation was slow.

Proposed test-only amendment: share a narrowly scoped test context for one
expected Claude session-file lock in these two paths. Use the hook module's
private clock only inside its real `_acquire_file_lock` for the uncontended
acquisition, following the cached-actor seed test pattern. Audit the exact
lock path and one acquisition; fail if the lock is not acquired or retries.
Restore native time before state I/O or HTTP and leave the scope-move
subject, hook deadlines, and lock failure/contended tests unmodified. Keep
the existing one turn and exact ACK assertions. No application changes.
Verify the same two failures with an injected file-open delay against a
disposable fixture before and after the test change, or reuse the
existing deterministic pre-attempt deadline control if it checks the same
boundary. Independently review the amendment before editing the tests.

Independent plan review gave GO on the exact-path, single-acquisition
boundary. The existing lock diagnostic test covers the reported phase by
advancing the clock between lock-file setup and the first native lock call.

The two fixture changes passed 46 focused cases, including the unchanged
lock deadline controls. Independent result review confirmed that the real
lock runs once at the expected path, and native time is restored before
state writes, HTTP, moving Stop, and ACK. Import boundaries passed; the
local workflow check reported only its existing architecture advisory.
## Qualification at `7cb3e80e`

[CI run 47063219800](https://github.com/rore/Pallium/actions/runs/47063219800)
passed Windows smoke. Redline, Agent Workflow, and CodeRabbit passed. Both
Linux lanes and aggregate CI failed. Linux 3.12 stopped at the restricted
Claude prompt: `pre_attempt_deadline` in the hook-local session lock,
before Relay HTTP. Linux 3.13 stopped at the first SessionStart in the
two-move `[clear]` test: no `/relay/turn` was recorded and the fixture
lost the child's stderr at the failing assertion. The proxy logged a
broken pipe without the request path. This does not prove a lock failure
or SQLite refusal in that case.

The full local Windows run stopped before the Codex restart-recovery
assertions (initial `reserve` refused, 569 ms in `setup_pragma`) and on
the OpenCode oversize-registration case (zero ACK responses observed).
The retained fixture databases confirm Codex `pending/0` without a
reservation and OpenCode `delivered/1` with an admitted, nonterminal
fence. The OpenCode ACK committed even though the caller did not
observe its response.
All four exact failed cases passed unchanged in one focused Windows run
at `7cb3e80e` (4 passed). Keep the full runs failed.

Proposed test-only amendment: reuse the audited single-lock fixture for
the restricted-prompt case, where the lock budget is outside the
restricted delivery and exact ACK contract. Keep the actual lock,
native HTTP and database timing, and all claim and ACK assertions.
In the subprocess move test, fail explicitly when a SessionStart
produces no turn and include child stderr and the seen HTTP paths.
Keep its subprocess, moves, budgets, and custody assertions unchanged.
Do not infer the missing phase or add clock isolation to that path
without evidence. Leave Codex and OpenCode intact in this amendment;
their first failures and serial controls stay recorded separately.

Independent plan review gave GO for the one-lock boundary and the
subprocess diagnostics. Preserve native timing on the subprocess path.

Eleven focused tests passed: the restricted prompt, both subprocess move
variants, and all eight unchanged lock diagnostics. Independent result
review gave GO on the test-only delta. It verified that the lock still
runs at its exact path and that the existing move, claim, and ACK checks
remain intact. Fresh hosted full qualification is required.

## Qualification at `374b63e8`

[CI run 47066571124](https://github.com/rore/Pallium/actions/runs/47066571124)
passed Linux 3.13 and Windows smoke. Linux 3.12 stopped with 3,389
passes, 38 skips, one xfail, and one setup error. The retargeting test's
shared harness reached the server, but its initial Relay turn returned
busy at `setup_deadline`: 1,479 ms in `setup_pragma`, writer unknown.
The existing recorder measured 1,410 ms of acquisition-and-cleanup
thread CPU in 1,481 ms wall time, with no native SQLite error.
No retargeted wake or unreachable callback ran. Redline and Agent
Workflow passed. CodeRabbit was rate-limited; the existing review
thread is resolved.

Test-only amendment: use the existing audited admission fixture for the
harness's one initial enrollment writer, for every case that uses the
same seed. Use the fixture's semantic mode by default when explicitly
requested without a parameter; existing native and semantic
parametrizations retain their modes. Assert successful enrollment and
restore native SQLite timing before registration or any test action.
Keep the live hook lock, actual HTTP and transaction, all wake and
custody assertions, and the production limits. Verify the exact failed
case and the full scope-move file, including its separately audited
generation-race setup, then publish for one fresh hosted run.

The unchanged exact case passed serially (1 passed). Independent plan
review gave GO for the one audited enrollment writer, with explicit
fixture modes preserved and native registration and dispatch.

With the hosted fixture recorder enabled, 32 focused cases passed:
the entire scope-move file and both explicit admission modes in the
MCP wrong-receipt test. Independent result review gave GO on the
exact one-writer audit, real HTTP 200 at generation zero, and native
registration and subject timing. The local workflow check reported
only its existing architecture advisory.

## Qualification at `d66a70a2`

[Linux 3.13](https://github.com/rore/Pallium/actions/runs/47070068481/job/144126997162)
stopped after 1,832 passes, 38 skips, and one xfail. In the existing
expired-claim restart test, native recovery had queued exactly one wake
and the retained delivery was still `claimed/1`. The following Stop did
not reach its expected exit 2; its hook logged `pre_attempt_deadline`
before the first OS lock attempt. The restart fixture's test-owned
wake-intent writer already uses a private clock; the fresh session-state
lock in Stop uses native time. The exact unchanged test passed locally
in 1.78 s. Preserve the hosted failure and the separate 251 ms
mark-active observation.

Proposed test-only amendment: use the existing exact-path one-lock
fixture for each of the two Stop calls in this restart test. Each call
must still acquire and release its real lock. Native timing resumes
before session-state writes, HTTP, claim, emission, and ACK. Keep the
real two-app restart, recovery worker clock, lease expiry, exact
`delivered/2` custody, once-only transport, and all registration oracles.
Dedicated native lock-deadline tests stay unchanged. Review before editing.

Independent plan review gave GO for two separate uses of the audited
session-lock fixture, with native timing restored after each acquisition.
The restart case and all eight unchanged deadline diagnostics passed
together (9 passed in 1.82 s). The local workflow check reports no
blocking predicate. Independent result review gave GO and confirmed
that each Stop still acquires the real lock and all restart, recovery,
custody, and ACK assertions remain intact. The patch was held until
Linux 3.12 finished so both first failures could be addressed in one push.

[Linux 3.12](https://github.com/rore/Pallium/actions/runs/47070068481/job/144126997300)
then stopped after 5,650 passes, 48 skips, and one xfail. Hermes's cached
refresh test `[wake-missing]` had no enrolled session because its setup
turn returned `503 relay_busy` before any race. The acquisition recorder
reported 2,747 ms in `setup_pragma`, 2,695 ms thread CPU and no native
SQLite error. The unchanged exact case passed serially (1.25 s). The
rest of the Claude dispatch file passed 73 tests with two skips.

Test-only amendment for Hermes: audit exactly one writer during the
real seed hook, require a successful session read with exactly one row,
and restore native timing before sending, injecting the race, and
checking the endpoint, generation and delivery. Apply this to the
shared seed for all variants. Include it with the reviewed restart
fixture fix, and verify all Hermes fence variants before pushing.
Independent plan review gave GO on the one-writer seed and unchanged
race, generation, and custody assertions.

All 12 Hermes fence variants passed in 6.11 s with the CI recorder
enabled. Independent result review confirmed the real seed writer
and that native timing resumes before send and race. The combined
test-only patch passes `git diff --check` and local Agent Workflow
with no blocking predicates. Publish once for fresh hosted qualification.

## Installed follow-up: marked wake turn claim timeout (after `979fa81d`)

Installed incident: a wake was accepted and reserved one delivery
(`wake_inflight`). The marked turn's UserPromptSubmit `/relay/turn` took
913 ms on the service, under writer contention, and the hook gave up at
0.75 s. The claim committed (the delivery later ended `delivered/2`, and
no other turn could claim in between), but the payload never reached the
model. Only the exact ACK releases the reservation, and elapsed time
does not, so no further wake happened. A typed prompt picked the delivery
up about two hours later. The answer was late, not lost.

Fix: a 3 s per-request timeout only for marked wake prompts, where no
person waits. Typed prompts keep 0.75 s. With 7 s of usable
UserPromptSubmit budget, the normal worst case is about 4.5 s: 1 s
registration, a 3 s claim and a 0.5 s ACK. Every request stays capped by
the shared deadline. Unchanged: a lost or slower-than-3 s answer still
waits for a natural turn, and there is no blind retry.

Evidence:
- New tests:
  - `test_slow_claim_on_a_marked_wake_turn_still_emits_the_payload`:
    fails with 0.75 s, passes with 3 s;
  - `test_late_claim_on_a_typed_prompt_keeps_the_short_budget`: a typed
    prompt's late answer leaves the delivery claimed after 1 attempt
    without emitting it; fails if typed prompts get 3 s.
- `tests/test_claude_*.py`: 365 passed, 4 skipped.
- Stock Claude, isolated, claim turns answered after 1.2 s, on
  `979fa81d` without the move-timeout change:
  - before: UserPromptSubmit timed out at 765 ms, no payload, the
    delivery claimed after 1 attempt, the row stuck in `wake_inflight`;
  - after: the payload reached the model 2.0 s after send and the model
    acted on it, delivered after 1 attempt, the row back to bound idle,
    and the wake turn's Stop completed.

Tracked separately, not in this change: a legacy Stop pickup also uses
0.75 s, and 36 single Stop timeouts showed up in recent transcripts.
Acceptance case: a Stop pickup answered after 1.2 s while the row is
idle must emit the exact payload once, with one ACK, and no wake for it.
