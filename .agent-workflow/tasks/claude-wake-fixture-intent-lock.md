# Keep a slow lock file from failing the Claude wake test setup

<!-- agent-workflow:start -->
**Outcome:**
A lock file that opens slowly no longer fails the shared setup of the Claude wake tests.

**Target:**
Pallium Claude wake test fixtures.

**Scope:**
`claude_setup_session_lock` in `tests/conftest.py`, the `harness` setup in `tests/test_claude_wake_scope_move.py`, and this Work Record.

**Constraints:**
Test only. The hook keeps its 0.1 s lock limit, which includes opening the file. The setup still takes the real lock, tries it once, and restores the real clock before the HTTP request. No assertion changes in any test.

**Completion criteria:**
With a 0.15 s delay while the setup's registration lock file is opened, `test_a_managed_tool_cannot_act_for_an_address_outside_its_profile[an unlisted address]` fails in setup before the change and passes after it. Without a delay the scope-move and mailbox modules pass.

**Requirement baseline:**
{"source": "work-record-initial", "outcome": "A lock file that opens slowly no longer fails the shared setup of the Claude wake tests.", "scope": "`claude_setup_session_lock` in `tests/conftest.py`, the `harness` setup in `tests/test_claude_wake_scope_move.py`, and this Work Record.", "constraints": "Test only. The hook keeps its 0.1 s lock limit, which includes opening the file. The setup still takes the real lock, tries it once, and restores the real clock before the HTTP request. No assertion changes in any test.", "completion_criteria": "With a 0.15 s delay while the setup's registration lock file is opened, `test_a_managed_tool_cannot_act_for_an_address_outside_its_profile[an unlisted address]` fails in setup before the change and passes after it. Without a delay the scope-move and mailbox modules pass."}

**Behavior changes:**
[]

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:verify-relay-mailbox-continuity"}],"pull_requests":[]}

**Risk:** Routine

**Complexity:** Simple

**Reason:**
Only test setup and a Work Record change.

**Approach:**
The setup already protects its first lock with `claude_setup_session_lock`. The next line takes a second, uncontended lock for the registration without that protection. Let the fixture accept the expected lock path and use it for that line too.

**Verification:**
The exact case with the delay, before and after. The scope-move and mailbox modules without a delay. The full suite runs in hosted CI.

**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

The setup line failed with `pre_attempt_deadline` in hosted run [52787347526](https://github.com/rore/Pallium/actions/runs/52787347526) (Linux 3.12, first attempt) and in nine Windows jobs of seven earlier runs.

Local runs on Windows with Python 3.13. The delay is 0.15 s while the setup's registration lock file is opened, added from outside the test.

| Version | Delay | Cases | Result |
|---|---|---|---|
| Before | 0.15 s | the exact mailbox case | error in setup |
| After | 0.15 s | the exact mailbox case | passes |
| After | none | mailbox and scope-move modules | 55 pass |

This changes the setup only. The hook still refuses a registration when its lock file takes more than 0.1 s to open, and the tests that require that refusal are unchanged. Tests that take this lock after the setup can still fail on a slow machine.

## Result review

- Self-review: the fixture takes one optional lock path, and its other callers are unchanged. The setup makes one real lock attempt, so a held lock now fails at once instead of being retried for 0.1 s. No other process uses this lock during setup.

Agent technical review: Architect, PASS on 2026-12-30, no code findings. The architect suggested this approach, so this is a technical review and not an independent sign-off.
Reviewed revision: `6c9fa51ae430071688aea8545b0c739a53343147`.
Verification adequacy: The review reused the reported runs, with and without the delay, and repeated none. The busy-retry, saved-move and consumer tests use the same setup and were not run locally. Hosted CI must cover them.

Independent review: a second reviewer who had no part in the approach, PASS on 2026-12-30, no code findings, for the same code revision. They read the code and found nothing else that can hold this lock during setup. They repeated no test runs.
