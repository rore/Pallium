<!-- agent-workflow:start -->
**Outcome:** While `run_supervisor` runs, it keeps custody of the exact API child `Popen` from the moment the spawn factory returns it: it never spawns an overlapping replacement while that child is alive, and it never reports a clean result while that child is still alive after terminal cleanup.
**Target:** `app/supervisor.py` `_start_api_with_retry` and its callers (initial start and slot restart), at base 68a83fcd.
**Scope:** Plan first, then a production change limited to `_start_api_with_retry`, its two `run_supervisor` callers (initial start and API slot replacement) and the terminal `finally` cleanup in `app/supervisor.py`, with focused tests in `tests/test_supervisor.py`. Only the API child; worker, cleaner and snapshot children are unchanged. Separate from the frozen #377 descendant-drain barrier.
**Constraints:** No new implementation, installation, service restart, live probe or publication until an independent plan scope review. No timeout, budget, attempt-count or backoff change. No descendant enumeration, Job Object or drain-barrier work (#377). Claude startup move-control result review goes first.
**Completion criteria:** Focused tests, red on base where behavior changes, show for both callers: the pending exact API child is cleaned up and checked on cancel, exhaustion and exceptions (including late logging failure); no overlapping spawn while the prior handle is alive; one retry force kill per child; a child still alive after final kill gives a failed-cleanup report, no snapshot and a non-clean result; early failure or stop still skips worker launch; the legacy exited-launcher bounded retry is unchanged. Post-exit custody is out of scope and recorded as open.
**Requirement baseline:**
{"source": "original task assignment (private evidence retained locally)", "outcome": "API startup retry never loses custody of an exact live child it launched: it never spawns a replacement that can only fail to bind while that child still runs, and it never returns failure or cancellation while leaving that child running unsupervised.", "scope": "Problem record and plan only. A later production change would be limited to `_start_api_with_retry` and the direct custody of its returned/abandoned `Popen`, with focused tests in `tests/test_supervisor.py`. Separate from the frozen #377 descendant-drain barrier.", "constraints": "No new implementation, installation, service restart, live probe or publication until an independent plan scope review. No timeout, budget, attempt-count or backoff change. No descendant enumeration, Job Object or drain-barrier work (#377). Claude startup move-control result review goes first.", "completion_criteria": "A reviewed plan that, for each case below, states the required behavior and a failing-then-passing isolated test: (1) poll-alive launcher vs actual port owner; (2) same-launch readiness proof for any adopted child; (3) repeated force-kill of the same child; (4) cancel during or after a failed wait; (5) final exhaustion and cleanup; (6) launcher exited while a descendant holds the port."}
**Behavior changes:**
[
 {
  "target": "task-context.outcome",
  "classification": "requirement-change",
  "before": "API startup retry never loses custody of an exact live child it launched: it never spawns a replacement that can only fail to bind while that child still runs, and it never returns failure or cancellation while leaving that child running unsupervised.",
  "after": "While `run_supervisor` runs, it keeps custody of the exact API child `Popen` from the moment the spawn factory returns it: it never spawns an overlapping replacement while that child is alive, and it never reports a clean result while that child is still alive after terminal cleanup.",
  "reason": "Rereview limited the deliverable to spawn-time custody of the exact API child during supervisor lifetime.",
  "impact": "Post-exit custody and exited-launcher repair are no longer promised.",
  "alternatives": "Promise post-exit custody without an owner that can hold it.",
  "authority": {
   "scope": "task",
   "name": "task-owner"
  },
  "approval": {
    "by": "user",
    "reference": "Task-owner reply to the exact c379bce2 API-only custody scope question.",
    "verbatim": "[Private approval text retained in the local evidence record]"
  }
 },
 {
  "target": "task-context.scope",
  "classification": "requirement-change",
  "before": "Problem record and plan only. A later production change would be limited to `_start_api_with_retry` and the direct custody of its returned/abandoned `Popen`, with focused tests in `tests/test_supervisor.py`. Separate from the frozen #377 descendant-drain barrier.",
  "after": "Plan first, then a production change limited to `_start_api_with_retry`, its two `run_supervisor` callers (initial start and API slot replacement) and the terminal `finally` cleanup in `app/supervisor.py`, with focused tests in `tests/test_supervisor.py`. Only the API child; worker, cleaner and snapshot children are unchanged. Separate from the frozen #377 descendant-drain barrier.",
  "reason": "Name the exact files, callers and API-only focus approved for the narrower design.",
  "impact": "Worker and other children unchanged; exited-launcher retry unchanged.",
  "alternatives": "Broader child custody.",
  "authority": {
   "scope": "task",
   "name": "task-owner"
  },
  "approval": {
    "by": "user",
    "reference": "Task-owner reply to the exact c379bce2 API-only custody scope question.",
    "verbatim": "[Private approval text retained in the local evidence record]"
  }
 },
 {
  "target": "task-context.completion_criteria",
  "classification": "requirement-change",
  "before": "A reviewed plan that, for each case below, states the required behavior and a failing-then-passing isolated test: (1) poll-alive launcher vs actual port owner; (2) same-launch readiness proof for any adopted child; (3) repeated force-kill of the same child; (4) cancel during or after a failed wait; (5) final exhaustion and cleanup; (6) launcher exited while a descendant holds the port.",
  "after": "Focused tests, red on base where behavior changes, show for both callers: the pending exact API child is cleaned up and checked on cancel, exhaustion and exceptions (including late logging failure); no overlapping spawn while the prior handle is alive; one retry force kill per child; a child still alive after final kill gives a failed-cleanup report, no snapshot and a non-clean result; early failure or stop still skips worker launch; the legacy exited-launcher bounded retry is unchanged. Post-exit custody is out of scope and recorded as open.",
  "reason": "Criteria must test the narrower deliverable, not the dropped exited-launcher repair.",
  "impact": "Adds both-caller, exception, final-kill and worker-launch controls; removes case 6 repair.",
  "alternatives": "Keep the original six-case criteria.",
  "authority": {
   "scope": "task",
   "name": "task-owner"
  },
  "approval": {
    "by": "user",
    "reference": "Task-owner reply to the exact c379bce2 API-only custody scope question.",
    "verbatim": "[Private approval text retained in the local evidence record]"
  }
 }
]
**Relationships:**
{"schema_version":1,"sources":[],"pull_requests":[]}
**Risk:** Elevated
**Complexity:** Moderate
**Reason:** Watched `app/**` runtime path that controls service startup and restart; a wrong change can orphan or double-launch the API. No API, schema, storage or policy change.
**Discovery:** See `## Discovery`. Key finding: on both base and candidate, a failed wait with a live child gets one force tree-kill whose failure or timeout is swallowed; on cancel and on exhaustion the function then returns `None` without confirming the child exited, so callers exit or give up with no handle to a possibly still-running child. This matches the observed incident shape (supervisor gave up, the API kept serving unsupervised). The existing candidate does not fix that and only partly addresses cases 1-3. Both callers (initial start and API slot replacement) drop the handle; the replacement path also leaves the slot pointing at the old exited process.
**Material assumptions:** (A2) The launch nonce is inherited by descendants, so the existing proof shows same-launch, not same-PID; custody and adoption apply only to the exact `Popen` object the spawn factory returned. (A3) A `taskkill` failure or timeout and a swallowed final `wait` timeout leave exit unknown; only `poll()` on the exact object confirms exit. (A5) No current owner can keep custody after the supervisor process exits; this change is not post-exit supervision. If any is disproved, stop and re-plan.
**Plan:** Revised to the rereview verdict on 8db5ff42 (HOLD as written; GO on the narrower no-overlap design). (a) Single pending owner: `run_supervisor` holds at most one pending exact API `Popen`. Both the initial and the replacement `_start_api_with_retry` calls get a spawn factory wrapper that records the returned object as pending synchronously, before any logging, readiness or backoff code runs. (b) Release only when `poll()` confirms exit, or after the identical object is assigned to its ready API slot. Exceptions from logging, readiness or backoff cannot bypass custody, because the pending record lives in `run_supervisor`, not in a return value. (c) No overlap: never spawn a replacement while the exact prior handle is alive. Keep that handle's original nonce, the existing wait and backoff, and the attempt count. One retry force tree-kill per child. (d) Terminal `finally` (review corrections on 02f2f4bd): the existing bounded three-pass cleanup runs unchanged over all slot processes plus the pending API object. Then one API-only final-exit check runs on the API object, chosen by object identity: the pending API handle if one is pending, otherwise the API slot's exact handle. Transfer to the ready slot removes pending ownership, so the ready object is checked once, through its slot. Worker and cleaner disposition is unchanged. Failures of kill, wait, poll and logging during cleanup are each caught and recorded. They never skip the API check and never replace an active startup exception. Exact API exit is confirmed only by a successful `poll()` returning a code. A live or unknown result (including a `poll()` that raises) is failed cleanup. Failed cleanup always reports the PID and skips the shutdown snapshot. When no exception is propagating, it also yields a non-zero result, including on stop. The early `return 0`/`return 1` paths inside the `try` become exit-code assignments so they pass through the same check. Genuine exceptions propagate unchanged; the `finally` never returns. Early startup failure or stop still skips worker launch, as today. The legacy exited-launcher bounded retry is unchanged. (e) Out of scope: post-exit custody (needs the supervisor to remain, or a proven longer-lived owner; stays open), exited-launcher/foreign-port policy and #377 descendant drain. No timeout, budget, attempt or backoff change.
**Verification plan:** - Initial caller: cancel and exhaustion with a live pending child → that exact object is in terminal cleanup, and the result is non-zero if it survives → `run_supervisor` unit test, red on base.
- Replacement caller: same for API slot restart; the old exited slot process is not re-killed → `run_supervisor` unit test, red on base.
- Late logging failure: emit_runtime_log raises after spawn → the exact child is still cleaned up and the exception propagates → unit test.
- Kill, wait or poll raises during terminal cleanup (with and without an active startup exception) → API check still runs; unknown exit is failed cleanup; the startup exception is preserved; non-zero result and no snapshot only when nothing propagates → unit tests.
- Worker/cleaner disposition unchanged when only a worker survives cleanup → unit test.
- Final kill returns with child live: fake `_kill_tree` leaves `poll()` None → failed cleanup reported, snapshot skipped, non-clean result even on stop → unit test.
- No overlap and one retry kill: a surviving handle is waited on with its original nonce, no second spawn, one retry force kill → unit test with spawn and kill recorders.
- Shutdown logging/callback raises during cleanup after a startup exception → original exception propagates and the pending child is still killed and checked → unit test.
- Early failure or stop → no worker launched → unit test (existing coverage reused if present).
- Legacy exited-launcher retry unchanged → existing crash-retry tests stay green.
- Ready release: the identical object is assigned to the slot and left out of terminal custody checks once the slot owns it → unit test.
- Fake PIDs never reach real taskkill → every new or touched test patches `app.supervisor._kill_tree` and passes `kill_fn` before running; grep audit of fake-PID fixtures in the touched file.
- Slow real child adopted, not respawned → retained real-process slow-child check, repeated once after the change.
- No regression in existing startup behavior → `tests/test_supervisor.py` full file plus supervisor-related tests.
**Plan review:** See Plan review below and Approvals for the task-owner scope decision.
**Approvals:** The task owner approved the exact API-only custody scope on 2026-11-30. The verbatim reply and its provenance are retained in the private evidence record.
**State:** Ready for review
<!-- agent-workflow:end -->

## Status

The reviewed corrections in `c379bce2` and the task owner's scope approval
authorize this implementation. The earlier prototype remains available as
local evidence.

## Plan review

Agent technical review: Independent architect rereview of plan `02f2f4bd`, supervisor design disposition, 2026-11-30.

The reviewer accepted the API-only custody design and required an exact
API-only exit check and preservation of the original exception through
kill, wait, poll, and logging failures. Plan `c379bce2` records both
corrections. The post-exit guarantee remains open.

## Implementation and verification

- A live but unverified API child keeps its original readiness nonce across
  the remaining wait windows. Confirm exact exit before launching again.
  The supervisor retains the pending child from spawn to confirmed exit or
  transfer into the ready slot.
- Both callers enter bounded cleanup on stop, exhaustion, and exceptions.
  A live or unknown API exit suppresses the shutdown snapshot and fails the
  command without replacing a propagating startup exception.
- Fourteen changed cases failed on `567d9d39`; the affected subsystem passed
  208 tests after the change, including both worker-survival controls.
  A separate real-process test passed: the same child answered signed
  health in a second window, with a single spawn, and was reaped.
- Whole-change selector chose the full lane. The first two collection
  attempts exposed missing Windows test dependencies. A corrected
  process-local dependency path imports `mcp`, `pywin32`, `pyte`, and the
  vector dependencies. That run reached 4,145 passes, then the Hermes
  bridge probe failed because its child strips `PYTHONPATH` and could
  not import `pydantic`. The exact failing node passed with the existing
  isolated full interpreter, whose site-packages remain visible to
  the child. The full non-slow lane with that interpreter finished:
  9,602 passed, 37 skipped, two expected failures, zero failures or
  errors. Log and JUnit: `local-full-isolated-interpreter.{log,xml}`.
- Import Linter and the local workflow check passed at the pre-review
  checkpoint.

## Result review

Agent technical review: Independent OpenCode scout, supervisor result rereview, 2026-11-30.
Reviewed revision: `567d9d39` plus `app/supervisor.py` blob `214b7dae01c04ff12026c74bb18a9fd4dcfc84bd` and `tests/test_supervisor.py` blob `5782e941ed22f8e2f8088b6cf148daa4fc1751ce`.
Verification adequacy: Accepted both API caller paths. Cleanup prefers the pending exact child and falls back to the ready slot only when there is no pending child. The tests assert the shutdown calls on that exact object and exclude the old process. The reviewer verified 9,602 passes, 37 skips, two expected failures, and zero failures or errors in the full local lane.

Hosted review of [#447](https://github.com/rore/Pallium/pull/447)
found two cleanup edge cases and a misleading escalation log. The
follow-up retains a non-API cleanup exception without masking an
active startup exception, and skips the snapshot when that legacy
cleanup fails. If API status is unknown at escalation, it attempts
bounded cleanup through the exact handle rather than sending a
PID-based tree kill. The force log now follows the escalation
decision. Both initial and replacement tests cover the new controls;
213 tests in the affected subsystem passed. Independent follow-up
review accepted `app/supervisor.py` blob
`17ffb537d3555694db5fbad1e69cae9fd14b5e72` and
`tests/test_supervisor.py` blob `58e1cbeb3b9cef4f5ac7a77410f683d612f1eff2`.
The 9,602-pass full lane applies to `31993da2`. Full validation on
the reviewed follow-up passed: 9,606 passed, 37 skipped, two expected
failures, and zero failures or errors. Log and JUnit:
`review-corrections-full.{log,xml}`.

The first hosted aggregate failed on three unchanged nodes: the
dashboard Relay window returned HTTP 503 on Linux 3.12; the Claude
lock isolation and unreachable-wake pickup cases failed on Linux
3.13. Windows smoke and governance passed. These failures remain
recorded and still need isolated disposition.

## Discovery

Incident shape (private details kept out of this record): the first API
attempt was slow (about 48 s to process start, then about 177 s in service
construction). It passed the 120 s startup budget. The force tree-kill timed
out. Later attempts each failed to bind because the port was still held. After
the last attempt the supervisor exited and the API kept serving with no
supervisor.

Code facts at base:

- `_wait_for_api` returns `False` as soon as `process.poll()` is not `None`,
  and accepts readiness only with the launch's nonce proof. Poll-alive is a
  fence, not ownership.
- After a failed wait with a live child, the loop calls `_kill_tree(force=True)`
  once, swallows any error, and spawns a new child next attempt regardless of
  whether the old one exited.
- On `stop` and on exhaustion the function returns `None` after that one
  unconfirmed kill. The last `proc` is not returned and its exit is not
  checked. The initial-start caller then returns 0 or 1; the handle is lost.

Existing candidate (retained, not proposed as-is):

- Waits on a poll-alive survivor with its original nonce instead of spawning.
  Covers part of cases 1-2.
- Still force-kills the same survivor after every failed wait (case 3 open).
- Cancel and exhaustion still drop a live child (cases 4-5 open).
- Launcher-exited descendant still triggers fresh spawns that hit the bind
  conflict (case 6 open).
- Evidence: 80/80 supervisor tests; two new tests red on base; real-process
  slow-child run spawned 5 children on base and 1 on the candidate (ready on
  the third wait window). The one other failing test also fails on base.
