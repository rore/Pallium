<!-- agent-workflow:start -->
**Outcome:** A Claude session that was started or resumed and is waiting for input can be woken by Relay, even if it has had no turn since. A prompt that already began in that Claude process keeps the session busy.
**Target:** Claude Code hooks (`integrations/claude-code/hooks/session_start.py`, `user_prompt_submit.py`, `common.py`).
**Scope:** SessionStart `startup`, `resume` and `clear` arm idle after their Relay turn. UserPromptSubmit records a per-scope prompt mark holding this Claude process's credential digest. The idle intent from SessionStart is refused under the scope's intent lock when that mark matches the current process. Focused tests.
**Constraints:** No registry, route, schema or service change. Compaction behavior is unchanged. No polling, timer or elapsed-time idle rule. Stop, StopFailure and wake-frame admission are unchanged. A replayed intent still never grants eligibility.
**Completion criteria:** A real-hook, real-registry regression shows that after a new Claude process's SessionStart (`startup`, `resume`, `clear`), a later delivery wakes the session with the new process's credentials. The same regression shows that when that process's first prompt began before SessionStart's idle, the registration stays busy and no wake is sent. Negative controls fail without each half of the change. The focused Claude wake and hook suites pass.
**Requirement baseline:**
{"source": "Owner directive in the implementing Claude Code session, 2026-12-21: \"i want you to fix this, a claude session should be able to wake even if it's not been used for a while\"", "outcome": "A Claude session that was started or resumed and is waiting for input can be woken by Relay, even if it has had no turn since. A prompt that already began in that Claude process keeps the session busy.", "scope": "SessionStart `startup`, `resume` and `clear` arm idle after their Relay turn. UserPromptSubmit records a per-scope prompt mark holding this Claude process's credential digest. The idle intent from SessionStart is refused under the scope's intent lock when that mark matches the current process. Focused tests.", "constraints": "No registry, route, schema or service change. Compaction behavior is unchanged. No polling, timer or elapsed-time idle rule. Stop, StopFailure and wake-frame admission are unchanged. A replayed intent still never grants eligibility.", "completion_criteria": "A real-hook, real-registry regression shows that after a new Claude process's SessionStart (`startup`, `resume`, `clear`), a later delivery wakes the session with the new process's credentials. The same regression shows that when that process's first prompt began before SessionStart's idle, the registration stays busy and no wake is sent. Negative controls fail without each half of the change. The focused Claude wake and hook suites pass."}
**Relationships:**
{"schema_version":1,"sources":[],"pull_requests":[]}
**Risk:** Elevated
**Complexity:** Simple
**Reason:** Changes when a Claude session is marked idle on the Relay wake path. A wrong idle could reserve a wake into a running turn.
**Discovery:** Incident 2026-12-21, sanitized. After a machine reboot, a Claude session was resumed in a new process and left waiting for input. A Relay delivery about 2 hours later got one wake attempt, deferred `not_eligible`. The 30 s reconciler never retried, because it only schedules idle registrations. The delivery waited until the user typed. Before this change, SessionStart (non-compact) registered only busy, and only Stop sets idle. A resumed session that is waiting for input has no Stop to come, so it stays unwakeable for as long as it sits.
**Material assumptions:**
- (A1) After SessionStart `startup`, `resume` or `clear`, an interactive session is waiting for input unless a prompt has begun. Evidence: the incident session's log shows the resume and no activity until the user's prompt.
- (A2) Claude Code gives each process its own messaging socket and token, so a restarted process has a different credential digest. If it does not, the guard refuses idle (today's behavior), so the change is fail-safe.
- (A3) Ordering: a prompt writes its mark before its busy intent, and the SessionStart idle check and intent write happen under the same scope lock. Either the check sees the mark, or the prompt's later busy intent replaces the idle intent. The service's compare-before-apply rejects a stale idle request in that case.
**Plan:**
- `common.py`: `_claude_process_mark()` (sha256 of socket and token). `_write_wake_intent(payload, origin)`: `origin="prompt"` writes `<intent>.prompt` before taking the lock; `origin="session_start"` refuses under the lock when the mark equals the current process. The `origin` argument is passed only when set, so the existing single-argument seam is unchanged.
- `user_prompt_submit.py`: both busy registrations pass `origin="prompt"`.
- `session_start.py`: after the Relay turn, `startup`, `resume` and `clear` call `register_claude_wake(..., idle=True, origin="session_start")`.
**Verification plan:**
- Wake after restart, and prompt-first stays busy → `tests/test_agent_relay_hooks.py::test_claude_session_start_arms_idle_unless_prompt_began` (3 sources × 2 cases)
- Each half of the change is needed → negative controls: without the SessionStart change the 3 idle cases fail; without the prompt mark the 3 prompt-first cases fail.
- Regression → `tests/test_agent_relay_hooks.py`, `tests/test_claude_wake_*.py`, `tests/test_claude_code_hooks`, `tests/test_claude_code_integration.py`, `tests/test_relay_wake_contract.py`
**Plan review:** Pending: manager review on the PR.
**Approvals:** Owner, in the implementing session: "i want you to fix this, a claude session should be able to wake even if it's not been used for a while".
**State:** Ready for review
<!-- agent-workflow:end -->

## Verification

- New regression: 6 passed.
- Negative controls: the SessionStart change alone reverted → 3 failed (idle cases); the prompt mark alone reverted → 3 failed (prompt-first cases).
- Focused suites: 849 passed, 4 skipped.
- Existing tests updated for the new second (idle) registration at SessionStart `startup`, `resume` and `clear`. Their delivery and custody assertions are unchanged and pass.
- Not done: a native Claude Code resume-and-wake qualification on a released host. The manager decides whether it is required before merge.
