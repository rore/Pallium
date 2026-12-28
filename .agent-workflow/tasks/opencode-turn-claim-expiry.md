# Leave mail pending when an OpenCode turn has stopped waiting

<!-- agent-workflow:start -->
**Outcome:**
A Relay message is not hidden for a minute because the service answered an OpenCode turn too late.

**Target:**
The ordinary Relay turns of both OpenCode plugin versions.

**Scope:**
relayRequest in integrations/opencode/.opencode/plugins/pallium-common.mjs, a test in integrations/opencode/tests/common.test.mjs, and this Work Record.

**Constraints:**
Only POST /relay/turn changes. Wake requests, time limits, retries, claim leases, acknowledgements and the write lock stay as they are. No service, schema or host change.

**Completion criteria:**
Every ordinary OpenCode turn that reads mail sends an expiry that is never later than the end of its own wait, no other request does, and the required checks pass.

**Requirement baseline:**
{"source": "roadmap/features/harden-relay-wake-reliability.md", "outcome": "A Relay message is not hidden for a minute because the service answered an OpenCode turn too late.", "scope": "relayRequest in integrations/opencode/.opencode/plugins/pallium-common.mjs, a test in integrations/opencode/tests/common.test.mjs, and this Work Record.", "constraints": "Only POST /relay/turn changes. Wake requests, time limits, retries, claim leases, acknowledgements and the write lock stay as they are. No service, schema or host change.", "completion_criteria": "Every ordinary OpenCode turn sends an expiry that is never later than the end of its own wait, no other request does, and the required checks pass."}

**Behavior changes:**
[{"target": "task-context.completion_criteria", "classification": "equivalent", "before": "Every ordinary OpenCode turn sends an expiry that is never later than the end of its own wait, no other request does, and the required checks pass.", "after": "Every ordinary OpenCode turn that reads mail sends an expiry that is never later than the end of its own wait, no other request does, and the required checks pass.", "reason": "Clearer wording. The original Reason and Discovery describe an ordinary turn as one in which mail is claimed. A turn that only registers the chat claims none, so it was never an ordinary turn, and the criterion already said that no other request sends an expiry. The first code sent it there too, and review corrected that."}]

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

Agent technical review: independent architect, PASS on 2026-12-28, including the correction for registration turns.

Reviewed revision: 31d092748deaa3f2d10a8367e84c8ff3f76b3a10. After it, only this record changed.

Verification adequacy: the body test uses fixed clocks. The reviewer ran real requests against the service. A late registration is accepted, limits of 0 and above expire, refused mail stays pending, and exact wake requests are unchanged.

## Not covered

- After its last check the service still has to commit and answer. If only that part is late, the mail can still be claimed for a turn that is gone.
- A refused turn also does not register the session or save its work references. The next turn does it.
