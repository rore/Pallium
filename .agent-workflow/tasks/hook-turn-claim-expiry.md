# Leave mail pending when a hook has stopped waiting

<!-- agent-workflow:start -->
**Outcome:**
A Relay message is not hidden for a minute because the service answered a Claude or Codex hook too late.

**Target:**
The ordinary Relay turns of the Claude and Codex hooks.

**Scope:**
relay_request in integrations/claude-code/hooks/common.py and integrations/codex/hooks/common.py, a new test file tests/test_hook_turn_claim_expiry.py, tests that check the exact body of an ordinary turn, and this Work Record.

**Constraints:**
Only ordinary turns that read mail change. Exact Codex wakes, saved mailbox moves, turns that only register, hook time limits, retries, claim leases, acknowledgements and the write lock stay as they are. No service, schema or plugin change.

**Completion criteria:**
A turn that the service admits or finishes after its hook stopped waiting leaves the mail pending with no attempt counted, the next turn delivers it once, and the required checks pass.

**Requirement baseline:**
{"source": "roadmap/features/harden-relay-wake-reliability.md", "outcome": "A Relay message is not hidden for a minute because the service answered a Claude or Codex hook too late.", "scope": "relay_request in integrations/claude-code/hooks/common.py and integrations/codex/hooks/common.py, a new test file tests/test_hook_turn_claim_expiry.py, tests that check the exact body of an ordinary turn, and this Work Record.", "constraints": "Only ordinary turns that read mail change. Exact Codex wakes, saved mailbox moves, turns that only register, hook time limits, retries, claim leases, acknowledgements and the write lock stay as they are. No service, schema or plugin change.", "completion_criteria": "A turn that the service admits or finishes after its hook stopped waiting leaves the mail pending with no attempt counted, the next turn delivers it once, and the required checks pass."}

**Behavior changes:**
[]

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:** Elevated

**Complexity:** Simple

**Reason:**
The change is small, but it affects when mail is claimed on every ordinary turn.

**Discovery:**
An ordinary hook turn waits 0.75 s. When the service takes longer, it still claims the mail, but the hook is gone and nobody sees it. The mail then stays hidden until the 60 s lease ends. The turn route already accepts `claim_expires_at_ms` for every runtime and refuses to claim after that time. Only exact Codex wakes sent it.

**Material assumptions:**
The hook and the service run on the same machine and share its clock.

**Plan:**
In `relay_request`, add `claim_expires_at_ms` to a turn that reads mail. Its value is now plus the time this request may still wait, so a shorter hook budget gives an earlier expiry. The clock is read before the remaining time, so a stalled read cannot move the expiry past the hook's own limit. Leave out exact Codex wakes, which set it themselves, and requests with `max_chars` 1, which read no mail.

**Verification plan:**
- Late turn → the real Claude prompt, Claude stop and Codex prompt hooks run against an isolated service. It is delayed once before the claim and once at the final write. The mail must be pending with no attempt, then delivered once by the next run, followed by a second message.
- Request body → both hooks send the expiry for turns that read mail, with a shorter one under a shorter hook budget, and never for the turns left out above.
- Other hook behaviour → the existing hook, exact wake, saved move and mailbox tests.

**Plan review:**
Agent technical review: independent architect, technical YES on 2026-12-28 for this change on a separate branch, limited to late claims. The review of the first version asked for the clock to be read before the remaining time, and for the marked Claude wake and the saved move to stay in the tests. The corrected version passed. The review asked for one more test change: the clock test uses a virtual clock instead of a real sleep.

**Approvals:**
No High-risk approval required.

**Exceptions:** —

**State:** Ready for review
<!-- agent-workflow:end -->

## Result review

Agent technical review: independent architect, Technical PASS on 2026-12-28 for late claims only. The reviewer ran separate clock checks and reused the marked wake and saved move checks.

Reviewed revision: fc4390f937e2dc4da67fcd60adca39ade7ae03e9. After it, only this record and the clock test changed, as the review asked.

Verification adequacy: real hook scripts run against an isolated service that answers too late, at two points, for both runtimes. The clock test uses a virtual clock for every expiry it checks, so machine load cannot change its result. The last two of those checks moved to it after the pull request review.

## Evidence

All 11 new tests pass with the change, and all 11 fail with the hooks from main. Nine of them run real hooks. They include a marked Claude wake with its 3 s limit, and a saved mailbox move, which stays saved after the late turn and is then made once. The clock test also fails with the first version of this change.

## Not covered

- After the last check the service still has to commit and answer. If only that part is late, the mail can still be claimed for a hook that is gone.
- A refused turn also does not register the session or save its work references. The next turn does it.
- OpenCode's ordinary turn does not send the expiry either. That needs a separate change.
- This does not explain why the service is slow, and it does not reduce refused writes.
