<!-- agent-workflow:start -->
**Outcome:** A Claude turn that ends on an API error no longer leaves its wake registration `busy`. A new StopFailure hook registers the session idle, so later Relay wakes stay eligible.
**Target:** Claude Code hooks (`integrations/claude-code/hooks/stop_failure.py`), hook installer (`app/cli/setup_claude_code.py`).
**Scope:** One new hook script, `integrations/claude-code/hooks/stop_failure.py`, that only calls `register_claude_wake(..., idle=True)` using Stop's container resolution; one installer row (`StopFailure`, timeout 8) in `app/cli/setup_claude_code.py`; focused tests.
**Constraints:** No claim, emit or ACK in StopFailure, because its output is ignored and a claim would orphan. `register()` keeps preserving `wake_inflight`, so no in-flight fence is reopened. The tested contract that compaction keeps busy is unchanged. No elapsed-time or auto-compaction idle authority. No service or schema change.
**Completion criteria:** The installer adds exactly one StopFailure hook, idempotently. The hook registers idle with Stop's container arguments and exits 0. The hook deadline-safety suite covers the new script. Focused suites pass. A real hook/HTTP API-error qualification is recorded before merge.
**Requirement baseline:**
{"source": "owner directive in session: fix the local service ASAP, then align main and local; manager routing after #451 governance failure", "outcome": "A Claude turn that ends on an API error no longer leaves its wake registration `busy`. A new StopFailure hook registers the session idle, so later Relay wakes stay eligible.", "scope": "One new hook script, `integrations/claude-code/hooks/stop_failure.py`, that only calls `register_claude_wake(..., idle=True)` using Stop's container resolution; one installer row (`StopFailure`, timeout 8) in `app/cli/setup_claude_code.py`; focused tests.", "constraints": "No claim, emit or ACK in StopFailure, because its output is ignored and a claim would orphan. `register()` keeps preserving `wake_inflight`, so no in-flight fence is reopened. The tested contract that compaction keeps busy is unchanged. No elapsed-time or auto-compaction idle authority. No service or schema change.", "completion_criteria": "The installer adds exactly one StopFailure hook, idempotently. The hook registers idle with Stop's container arguments and exits 0. The hook deadline-safety suite covers the new script. Focused suites pass. A real hook/HTTP API-error qualification is recorded before merge."}
**Relationships:**
{"schema_version":1,"sources":[],"pull_requests":[]}
**Risk:** Elevated
**Complexity:** Simple
**Reason:** Adds an installed hook that writes wake-registry state on the Relay wake path. A wrong idle could wake a session that is still mid-turn. StopFailure fires only when a turn has ended, so the hook marks idle only after the turn is over.
**Discovery:** Incident 2026-11-30, sanitized. A Claude session handled one accepted wake. Its registry row then stayed `busy`, with no reservation, for 73 minutes: every wake attempt was deferred with `not_eligible` and recovered every 30s. Claude Code's idle compaction ran meanwhile. By the tested design, SessionStart(compact) keeps state, and idle compaction reports trigger `auto`, the same as mid-turn compaction. The row cleared only at the next typed prompt's Stop. Claude Code fires StopFailure, not Stop, when a turn ends on an API error, and Pallium installed no StopFailure hook. The incident's actual cause is unproven. Other candidates (Esc interrupt with no hook, a failed Stop register call) are out of scope here and were reported to the manager.
**Material assumptions:**
- (A1) StopFailure fires only after the turn has ended. Evidence: Claude Code hook semantics, where StopFailure runs instead of Stop on an API error. A real API-error qualification is still owed before merge.
- (A2) Registering idle while a reservation exists is safe, because `register()` preserves `wake_inflight`.
**Plan:**
- New `stop_failure.py`: read input, resolve the container as Stop does (`True, False`), call `register_claude_wake(session_id, container_ref, idle=True)`, swallow errors, exit 0.
- Installer: add `("StopFailure", "stop_failure.py", 8)`.
- Tests: installer idempotence plus hook arguments in `tests/test_claude_code_integration.py`, and add the script to `tests/test_hook_deadline_safety.py`.
**Verification plan:**
- Installer adds exactly one StopFailure hook and the hook registers idle with Stop's arguments → `tests/test_claude_code_integration.py::test_stop_failure_hook_is_installed_and_restores_idle`
- Deadline safety covers the new script → `tests/test_hook_deadline_safety.py`
- No regression in compaction and Stop behavior → `tests/test_agent_relay_hooks.py -k "compact or stop"`
- Real API-error turn ends with the registry idle → manual: isolated released-host qualification with a fixture provider returning an API error, before merge
**Plan review:** Agent technical review: clean-context read-only subagent on diff `da84c040`, GO, 63 passed. It confirmed that `register()` preserves `wake_inflight`, the container arguments match Stop, the installer is idempotent, and uninstall removes StopFailure through its generic loop. Optional nit not applied: no test for the hook exiting 0 when register raises, because the whole body is in try/except and exits 0.
**Approvals:** Owner, in session: "we must fix this in the local service ASAP". Owner chose "Apply now" for the live hook and settings entry. Owner: "a local fix should not stay local - we must align the main version with it and then align local to be on main".
**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

The hook, the installer row and the tests, as reviewed in `da84c040` on #451. This branch replaces #451, whose first Work Record commit lacked the required baseline fields. The code is identical.

## Live hotfix (owner-approved)

Applied before merge: the hook file was copied into the installed checkout (untracked), and a StopFailure entry was added to the Claude settings, with a backup. No service restart. The manager owns the rollout after merge.

## Verification

- `tests/test_claude_code_integration.py` and `tests/test_hook_deadline_safety.py`: 63 passed.
- `tests/test_agent_relay_hooks.py -k "compact or stop"`: passed.
- Released Claude Code 2.1.333, tested at `621d00e3` against a loopback fixture provider and an isolated Pallium service. Both turns returned the fixture API error and ran `UserPromptSubmit` followed by `StopFailure`, with no normal `Stop`. The observation-only control left the actual registry busy. The real StopFailure hook registered idle over HTTP. This verifies the API-error path only. See the [qualification receipt](https://github.com/rore/Pallium/pull/452#issuecomment-7305484577).
- Hosted Windows smoke and governance passed. Both Linux aggregates failed on Relay deadlines. All four exact failed nodes passed in isolation on `621d00e3`; the failed aggregates remain on record.

## Result review

Agent technical review: clean-context read-only subagent on #451 (`da84c040`), GO.
Reviewed revision: `da84c040`. This branch carries the identical code diff.
Verification adequacy: Independent source review covered installer idempotence, the exact registration arguments, deadline coverage and uninstall. A separate coordinator-run native control verified real hook dispatch and the HTTP registry transition against the same application blobs.
