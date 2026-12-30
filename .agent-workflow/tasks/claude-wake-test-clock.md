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

**Requirement baseline:**
{"source": "work-record-initial", "outcome": "A pause of the test machine before the new registration is published no longer fails `test_create_app_preserves_new_intent_during_old_cleanup`.", "scope": "`tests/test_claude_wake_dispatch.py::test_create_app_preserves_new_intent_during_old_cleanup` and this Work Record.", "constraints": "Test only. Every assertion, wait, lock limit and the hook's own one-second request limit stay as they are. No product change.", "completion_criteria": "With a 1.5 s delay before the service answers the first registration, the exact case `http-closed-idle-semantic` fails before the change and passes after it. All cases of this test pass without a delay."}

**Behavior changes:**
[]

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

**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

Hosted run [52787347526](https://github.com/rore/Pallium/actions/runs/52787347526), first attempt, Linux 3.13, failed `http-closed-idle-semantic` at `published.wait`. Its log shows a 2.7 s pause before the publication.

Local runs on Windows with Python 3.13. The delay is 1.5 s before the service answers the first registration, added from outside the test.

| Version | Delay | Cases | Result |
|---|---|---|---|
| Before | 1.5 s | the four `http` cases | 3 fail at `published.wait`, `http-idle-closed-semantic` passes |
| After | 1.5 s | all eight | 8 pass |
| After | none | all eight | 8 pass |

- A close does not build a second time limit, so the closing case was never affected.
- The one-second request limit still applies in the test. A pause of more than one second inside the request itself can still fail it.
- Why the hosted machine paused is unknown.

## Result review

- Self-review: nine added test lines. No assertion, wait or limit changed, and the replaced clock is restored after each request.

Agent technical review: Independent architect, PASS on 2026-12-30, no findings.
Reviewed revision: `5c74ab2942e4de038cd96ace20f5549ad3899f51` with Work Record revision `f38c808f`.
Verification adequacy: The review reused the reported runs, with and without the delay, and repeated none. A pause inside the request itself can still use up the real one-second limit. Hosted CI remains open.
