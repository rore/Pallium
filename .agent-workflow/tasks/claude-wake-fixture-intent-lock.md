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

**State:** Ready to implement
<!-- agent-workflow:end -->
