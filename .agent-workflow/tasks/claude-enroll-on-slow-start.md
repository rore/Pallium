# Enroll a Claude window for wakes even when it opens during a stall

<!-- agent-workflow:start -->
**Outcome:**
A Claude Code window that opens while the service is slow is still woken by later messages.

**Target:**
`integrations/claude-code/hooks/session_start.py` and `register_claude_consumer` in `integrations/claude-code/hooks/common.py`.

**Scope:**
The SessionStart hook and its enrollment helper in `integrations/claude-code/hooks/`, their tests, and this Work Record.

**Constraints:**
No request timeout changes. A start whose answer is unclear claims no mail. A service that does not know enrollment keeps its own path. The service, the mod, schemas and routes stay unchanged.

**Completion criteria:**
When the start-up request is lost or late, the window is still enrolled, claims nothing, and the next message wakes it once. A later lost answer at the end of a turn does not leave the window asleep. The required checks pass.

**Requirement baseline:**
{"source": "roadmap/features/harden-relay-wake-reliability.md", "outcome": "A Claude Code window that opens while the service is slow is still woken by later messages.", "scope": "The SessionStart hook and its enrollment helper in `integrations/claude-code/hooks/`, their tests, and this Work Record.", "constraints": "No request timeout changes. A start whose answer is unclear claims no mail. A service that does not know enrollment keeps its own path. The service, the mod, schemas and routes stay unchanged.", "completion_criteria": "When the start-up request is lost or late, the window is still enrolled, claims nothing, and the next message wakes it once. A later lost answer at the end of a turn does not leave the window asleep. The required checks pass."}

**Behavior changes:**
[]

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:** Elevated

**Complexity:** Simple

**Reason:**
A small change that decides whether a window can be woken for as long as it is open.

**Discovery:**
One window opened while another operation held the Relay database for several seconds. A Relay turn in the same seconds took 1.7 seconds, and the hook waits 0.75. That this was the start-up request is inferred from the timing, there is no log of the hook. The window was found not enrolled. After an unanswered start the hook skips enrollment, and nothing enrolls a window later. That window depended on the older route, which needs a confirmed answer at the end of every turn. Forty-five minutes later one such answer took 1.2 seconds, the window stayed marked as busy, and the next message did not wake it.

The skip came from an earlier review. A session then had a mailbox in each project, so a saved one could be the wrong one. Since then a session has one mailbox.

**Material assumptions:**
- The enrollment request is saved on disk before it is sent, so the service completes it later when the answer is lost.
- The service checks the mailbox binding of every wake itself.

**Plan:**
- Enroll with the saved mailbox when the start-up request is not answered.
- Without a saved mailbox, ask the service for it once, as other registrations already do.
- Claim mail at start-up only when the start-up request was answered, also when the service does not know enrollment.

**Verification plan:**
- Start-up → the request is lost before or after the service handled it, the enrollment itself is answered, lost before or lost after, in the same project and in another one. Each case wakes once and claims nothing at start-up.
- The reported sequence → a lost start-up answer, then a lost answer at the end of a turn, then a message.
- Refusals → an unanswered start claims nothing when the enrollment is refused with 400, 404 or 409.
- First start → no saved mailbox, found by one lookup, or not found and not asked again.

**Plan review:**
Agent technical review: independent architect, 2026-12-28. The change to the old expectation was approved: a saved mailbox is only a hint, because the service checks the binding itself. The first version was held: an unanswered start could still claim mail when the enrollment was refused, and an unknown mailbox was looked up twice. This version passed.

**Approvals:**
No High-risk approval required.

**Exceptions:** —

**State:** Ready for review
<!-- agent-workflow:end -->

## Result review

Agent technical review: independent architect, PASS on 2026-12-28. The reviewer ran 31 cases on this change together with the separate fix for unconfirmed wakes. They include unanswered starts, refusals, an unknown mailbox, a damaged saved mailbox, a lost answer at the end of a turn, and a later window.

Reviewed revision: 71f9b45e80729069ea826167f5f63c8cdce5e087. After it, only this record changed.

Verification adequacy: real hook code runs against an isolated service that loses answers before or after it handled them.

## Evidence

- The new tests pass, and they fail on the hooks before this change.
- The consumer, mailbox, move, saved move and integration tests pass (462 passed).
- `test_an_unconfirmed_turn_enrolls_nothing_and_claims_nothing` asserted the old rule. It is replaced by the start-up cases. They keep its check that nothing is claimed.

## Not covered

- A window that is already open and not enrolled stays so until it is reopened.
- The first start of a new session, when the service has not yet created its mailbox and the request was lost. That window uses the older route.
- A window without the mod still stays busy after a lost answer at the end of a turn.
