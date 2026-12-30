# Measure one Claude wake test's request limit on one clock

<!-- agent-workflow:start -->
**Outcome:**
A pause of the test machine before the new registration is published no longer fails `test_create_app_preserves_new_intent_during_old_cleanup`.

**Target:**
Pallium Claude wake dispatch tests.

**Scope:**
`tests/test_claude_wake_dispatch.py::test_create_app_preserves_new_intent_during_old_cleanup` and this Work Record.

**Constraints:**
Test only. Every assertion, wait, lock limit and the hook's own one-second request limit stay as they are. No product change.

**Completion criteria:**
With a 1.5 s delay before the service answers the first registration, the exact case `http-closed-idle-semantic` fails before the change and passes after it. All cases of this test pass without a delay.

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:verify-relay-mailbox-continuity"}],"pull_requests":[]}

**Risk:** Routine

**Complexity:** Simple

**Reason:**
Only a test and its Work Record change.

**Approach:**
The test gives the hook a clock that moves 1 ms per call, so that a slow machine cannot use up the 0.1 s lock limit. `_post_claude_wake_registration` starts its request limit on that clock, but `HookDeadline` measures it on the native clock. After a pause of more than one second the limit has passed before the request starts. Give that one call the native clock, so both ends use the same one.

**Verification:**
The exact case with the delay, before and after. All cases of the test without a delay. The full suite runs in hosted CI.

**State:** Ready to implement
<!-- agent-workflow:end -->
