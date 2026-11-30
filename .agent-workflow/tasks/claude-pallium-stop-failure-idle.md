<!-- agent-workflow:start -->
**Outcome:** A Claude turn that ends on an API error no longer leaves its wake registration `busy`. A new StopFailure hook registers the session idle, so later Relay wakes stay eligible.
**Target:** Claude Code hooks (`integrations/claude-code/hooks/stop_failure.py`), hook installer (`app/cli/setup_claude_code.py`).
**Scope:** One new hook script that only calls `register_claude_wake(..., idle=True)`, using the same container resolution as Stop. One installer row: `StopFailure`, timeout 8. Focused tests.
**Constraints:** No claim, emit or ACK in StopFailure, because its output is ignored and a claim would orphan. `register()` keeps preserving `wake_inflight`. The tested contract that compaction keeps busy is unchanged. No service or schema change.
**Completion criteria:** The installer adds exactly one StopFailure hook, idempotently. The hook registers idle with Stop's container arguments and exits 0. The hook deadline-safety suite covers the new script. Focused suites pass.
**Requirement baseline:**
{"source": "owner directive in session: fix the local service ASAP, then align main and local", "outcome": "API-error turn ends restore wake eligibility", "scope": "New StopFailure hook that only registers idle; one installer row; focused tests", "constraints": "No claim, emit or ACK in StopFailure; register() keeps preserving wake_inflight; the compaction keeps-busy contract is unchanged; no service or schema change", "completion_criteria": "Installer adds exactly one StopFailure hook idempotently; the hook registers idle with Stop's container arguments and exits 0; deadline-safety coverage; focused suites pass; a real hook/HTTP API-error qualification is recorded before merge"}
**Relationships:**
{"schema_version":1,"sources":[],"pull_requests":[]}
**Risk:** Elevated
**Complexity:** Simple
**Reason:** Adds an installed hook that writes wake-registry state on the Relay wake path. A wrong idle could wake a session that is still mid-turn. StopFailure fires only when a turn has ended, so the hook marks idle only after the turn is over.
**Discovery:** Incident 2026-11-30, sanitized. A Claude session handled one accepted wake. Its registry row then stayed `busy`, with no reservation, for 73 minutes: every wake attempt was deferred with `not_eligible` and recovered every 30s. Claude Code's idle compaction ran meanwhile. By the tested design, SessionStart(compact) keeps state, and idle compaction reports trigger `auto`, the same as mid-turn compaction. The row cleared only at the next typed prompt's Stop. Claude Code fires StopFailure, not Stop, when a turn ends on an API error, and Pallium installed no StopFailure hook. Other causes (Esc interrupt with no hook, or a failed Stop register call) are possible, unproven, and out of scope here; they were reported to the manager.
**Material assumptions:**
- (A1) StopFailure fires only after the turn has ended. Evidence: Claude Code hook semantics, where StopFailure runs instead of Stop on an API error.
- (A2) Registering idle while a reservation exists is safe, because `register()` preserves `wake_inflight`.
**Plan:**
- New `stop_failure.py`: read input, resolve the container as Stop does (`True, False`), call `register_claude_wake(session_id, container_ref, idle=True)`, swallow errors, exit 0.
- Installer: add `("StopFailure", "stop_failure.py", 8)`.
- Tests: installer idempotence plus hook arguments in `tests/test_claude_code_integration.py`, and add the script to `tests/test_hook_deadline_safety.py`.
**Verification plan:**
- `tests/test_claude_code_integration.py` and `tests/test_hook_deadline_safety.py` pass.
- No regression in `tests/test_agent_relay_hooks.py` compaction and Stop tests.
**Plan review:** Agent technical review: clean-context read-only subagent on diff da84c040, GO, 63 passed. It confirmed that `register()` preserves `wake_inflight`, the container arguments match Stop, the installer is idempotent, and uninstall removes StopFailure through its generic loop. Optional nit not applied: no test for the hook exiting 0 when register raises, because the whole body is in try/except and exits 0.
**Approvals:** Owner, in session: "we must fix this in the local service ASAP". Owner chose "Apply now" for the live hook and settings entry. Owner: "a local fix should not stay local - we must align the main version with it and then align local to be on main".
**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

Branch `claude-pallium/idle-restore` from `abff75b8`. Commit `da84c040`: the hook, the installer row and the tests.

## Live hotfix (owner-approved)

Applied before merge: the hook file was copied into the installed checkout (untracked), and a StopFailure entry was added to the Claude settings, with a backup. No service restart. After merge, the installed checkout drops the untracked copy and fast-forwards to main.

## Verification

- `tests/test_claude_code_integration.py` and `tests/test_hook_deadline_safety.py`: 63 passed.
- `tests/test_agent_relay_hooks.py -k "compact or stop"`: passed.

## Result review

Agent technical review: the same clean-context review covered the result (GO). It reviewed revision `da84c040`.
