# Leave mail pending when an OpenCode turn has stopped waiting

<!-- agent-workflow:start -->
**Outcome:**
A Relay message is not hidden for a minute because the service answered an OpenCode turn too late.

**Target:**
The ordinary Relay turns of both OpenCode plugin versions.

**Scope:**
relayRequest in integrations/opencode/.opencode/plugins/pallium-common.mjs, a test in integrations/opencode/tests/common.test.mjs, and this Work Record.

**Constraints:**
Only POST /relay/turn changes, and only when it reads mail. Wake requests, time limits, retries, claim leases, acknowledgements and the write lock stay as they are. No service, schema or host change.

**Completion criteria:**
Every ordinary OpenCode turn that reads mail sends an expiry that is never later than the end of its own wait, no other request does, and the required checks pass.

**Requirement baseline:**
{"source": "roadmap/features/harden-relay-wake-reliability.md", "outcome": "A Relay message is not hidden for a minute because the service answered an OpenCode turn too late.", "scope": "relayRequest in integrations/opencode/.opencode/plugins/pallium-common.mjs, a test in integrations/opencode/tests/common.test.mjs, and this Work Record.", "constraints": "Only POST /relay/turn changes. Wake requests, time limits, retries, claim leases, acknowledgements and the write lock stay as they are. No service, schema or host change.", "completion_criteria": "Every ordinary OpenCode turn sends an expiry that is never later than the end of its own wait, no other request does, and the required checks pass."}

**Behavior changes:**
[{"target": "task-context.constraints", "classification": "requirement-change", "before": "Only POST /relay/turn changes. Wake requests, time limits, retries, claim leases, acknowledgements and the write lock stay as they are. No service, schema or host change.", "after": "Only POST /relay/turn changes, and only when it reads mail. Wake requests, time limits, retries, claim leases, acknowledgements and the write lock stay as they are. No service, schema or host change.", "reason": "Review found that a turn with max_chars 1 only registers the chat. It reads no mail, so a late one must still be accepted.", "impact": "A late registration is accepted, exactly as before this change. It never claims mail, so nothing is locked by it.", "alternatives": "Sending the expiry on every turn was rejected in review, because the service then refuses a late registration.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "Owner message 2026-12-26, standing approval for bug fixes", "verbatim": "i always approve bug fixes!"}}, {"target": "task-context.completion_criteria", "classification": "requirement-change", "before": "Every ordinary OpenCode turn sends an expiry that is never later than the end of its own wait, no other request does, and the required checks pass.", "after": "Every ordinary OpenCode turn that reads mail sends an expiry that is never later than the end of its own wait, no other request does, and the required checks pass.", "reason": "Review found that a turn with max_chars 1 only registers the chat. It reads no mail, so a late one must still be accepted.", "impact": "A late registration is accepted, exactly as before this change. It never claims mail, so nothing is locked by it.", "alternatives": "Sending the expiry on every turn was rejected in review, because the service then refuses a late registration.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "Owner message 2026-12-26, standing approval for bug fixes", "verbatim": "i always approve bug fixes!"}}]

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:** Elevated

**Complexity:** Simple

**Reason:**
The change is small, but it affects when mail is claimed on every ordinary turn.

**Discovery:**
An OpenCode turn waits up to 6 s, or less when its own deadline comes first. When the service takes longer, it still claims the mail, but nobody reads the answer. The mail then stays hidden until the 60 s lease ends. The turn route already accepts `claim_expires_at_ms` for every runtime and refuses to claim after that time. The Claude and Codex hooks get the same change separately.

**Material assumptions:**
The plugin and the service run on the same machine and share its clock.

**Plan:**
Both plugin versions send their turns through `relayRequest`. Add the expiry there: the clock read before the wait starts, plus the time this request may wait. Leave out turns with `max_chars` 1: they only register the session and claim nothing, so they must not be refused for being late.

**Verification plan:**
- Request body → a test with a fixed clock checks the expiry with no deadline, an earlier one and a later one. It also checks that a wake request or a turn that only registers does not get one, and that a turn whose deadline has passed is not sent.
- Other plugin behaviour → all plugin tests.

**Plan review:**
Agent technical review: independent architect, 2026-12-28. The timing passed for turns that read mail. The review asked to leave out turns that only register, and to test limits of 1 and 0. This version does both.

**Approvals:**
No High-risk approval required.

**Exceptions:** —

**State:** Ready for review
<!-- agent-workflow:end -->

## Result review

Agent technical review: independent architect, PASS on 2026-12-28 for the timing of turns that read mail, with the correction for registration turns named above.

Reviewed revision: 25f84d037fe5e6eb6920af69a44cf95fbe07d10c. After it, the plugin leaves out registration turns, and the test covers both limits, as the review asked.

Verification adequacy: the body test uses fixed clocks. The reviewer ran a real expired request against the service, a shorter remaining time, and a delayed claim that left the mail pending.

## Not covered

- After its last check the service still has to commit and answer. If only that part is late, the mail can still be claimed for a turn that is gone.
- A refused turn also does not register the session or save its work references. The next turn does it.
