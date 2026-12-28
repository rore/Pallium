# Save the reply of a Claude wake turn (RW-037)

<!-- agent-workflow:start -->
**Outcome:**
The reply of a Claude turn that a wake notice started is saved in History.

**Target:**
The prompt hook and the end-of-turn hook of Claude.

**Scope:**
remember_wake_turn and is_wake_turn in integrations/claude-code/hooks/common.py, their use in user_prompt_submit.py and stop.py beside it, a new test file tests/test_hook_reply_history.py, and this Work Record.

**Constraints:**
No service or schema change, and no second request. A reply is saved without a link only when this exact turn started from a wake notice in the same project. Replies to a lost, forgotten or moved prompt stay refused. A wake notice is still never saved as the user's text. Hook time limits stay as they are.

**Completion criteria:**
The reply of a Claude wake turn is saved with one request each time the end-of-turn hook runs, without a link and in its own project, every other reply behaves as before, and the required checks pass.

**Requirement baseline:**
{"source": "roadmap/features/harden-relay-wake-reliability.md", "outcome": "The reply of a Claude turn that a wake notice started is saved in History.", "scope": "remember_wake_turn and is_wake_turn in integrations/claude-code/hooks/common.py, their use in user_prompt_submit.py and stop.py beside it, a new test file tests/test_hook_reply_history.py, and this Work Record.", "constraints": "No service or schema change, and no second request. A reply is saved without a link only when this exact turn started from a wake notice in the same project. Replies to a lost, forgotten or moved prompt stay refused. A wake notice is still never saved as the user's text. Hook time limits stay as they are.", "completion_criteria": "The reply of a Claude wake turn is saved once, without a link and in its own project, every other reply behaves as before, and the required checks pass."}

**Behavior changes:**
[{"target": "task-context.completion_criteria", "classification": "equivalent", "before": "The reply of a Claude wake turn is saved once, without a link and in its own project, every other reply behaves as before, and the required checks pass.", "after": "The reply of a Claude wake turn is saved with one request each time the end-of-turn hook runs, without a link and in its own project, every other reply behaves as before, and the required checks pass.", "reason": "Clearer wording. \"Once\" meant without the second request of the earlier version, as the constraint \"no second request\" says. It never promised that two runs of the hook for the same turn save one reply. Ordinary replies do not promise that either."}]

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:** Elevated

**Complexity:** Simple

**Reason:**
The change is small, but it decides what reaches a person's History.

**Discovery:**
The end-of-turn hook sends the reply with the ID of its prompt. The service refuses a reply whose prompt it does not have, and the hook then drops the reply. A Claude wake notice is never saved as a prompt, so every reply of a wake turn was lost. Codex saves its wake notices, so its replies are not affected.

**Material assumptions:**
The service already saves replies without a prompt ID. They have no Relay name attribution. Each prompt has its own ID.

**Plan:**
When a turn starts from a wake notice, the prompt hook saves its prompt ID and project in the session's hook state. It does so after it delivered the mail. The end-of-turn hook leaves out the prompt ID only if both values are the same. In every other case it sends the request as before, so the service still refuses a reply whose prompt it does not have.

**Verification plan:**
- Real hooks against an isolated service → a wake turn without mail, a wake turn that delivers a real message, an ordinary turn, an ordinary turn after a wake, a lost prompt, a forgotten prompt, and three turns that end in another project. The test checks the saved items, the number of requests, and what a History search finds in both projects.
- Other hook behaviour → the existing hook tests.

**Plan review:**
Agent technical review: independent architect, 2026-12-28. An earlier version sent a refused reply again without the prompt ID. Review showed that it could save a reply in another project, even after the original prompt was forgotten. It was dropped. This version passed. The review asked to state what "once" means and to test a wake that delivers a real message.

**Approvals:**
No High-risk approval required.

**Exceptions:** —

**State:** Ready for review
<!-- agent-workflow:end -->

## Result review

Agent technical review: independent architect, PASS on 2026-12-28 (13 controls).

Reviewed revision: d87736eb359feff3111fec7164fd54fc5a304641. After it, only the test and this record changed, as the review asked.

Verification adequacy: real hooks run against an isolated service with two Git projects. The hook recognises the wake notice, the turn and the project. That does not prove that mail was delivered, and a wake without mail is saved the same way.

## Not covered

- If the host runs the end-of-turn hook twice for one turn, the reply is saved twice. Ordinary replies behave the same.
- A reply whose prompt could not be saved is still refused.
- The note that a turn is a wake turn is written once. If the disk is too slow for that write, the reply is refused as before this change.
- A wake turn that ends in another project loses its reply, because nothing proves that it belongs there.
- OpenCode's plugin does not save replies of wake turns. That needs its own review.
- Replies that were already lost are not recovered.
