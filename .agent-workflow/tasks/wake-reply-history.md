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
The reply of a Claude wake turn is saved once, without a link and in its own project, every other reply behaves as before, and the required checks pass.

**Requirement baseline:**
{"source": "roadmap/features/harden-relay-wake-reliability.md", "outcome": "The reply of a Claude turn that a wake notice started is saved in History.", "scope": "remember_wake_turn and is_wake_turn in integrations/claude-code/hooks/common.py, their use in user_prompt_submit.py and stop.py beside it, a new test file tests/test_hook_reply_history.py, and this Work Record.", "constraints": "No service or schema change, and no second request. A reply is saved without a link only when this exact turn started from a wake notice in the same project. Replies to a lost, forgotten or moved prompt stay refused. A wake notice is still never saved as the user's text. Hook time limits stay as they are.", "completion_criteria": "The reply of a Claude wake turn is saved once, without a link and in its own project, every other reply behaves as before, and the required checks pass."}

**Behavior changes:**
[]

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
- Real hooks against an isolated service → a wake turn, an ordinary turn, an ordinary turn after a wake, a lost prompt, a forgotten prompt, and three turns that end in another project. The test checks the saved items, the number of requests, and what a History search finds in both projects.
- Other hook behaviour → the existing hook tests.

**Plan review:**
An earlier version sent a refused reply again without the prompt ID. Review showed that it could save a reply in another project, even after the original prompt was forgotten. It was dropped. This version is not reviewed yet.

**Approvals:**
No High-risk approval required.

**Exceptions:** —

**State:** Blocked
<!-- agent-workflow:end -->

## Not covered

- A reply whose prompt could not be saved is still refused.
- A wake turn that ends in another project loses its reply, because nothing proves that it belongs there.
- OpenCode's plugin does not save replies of wake turns. That needs its own review.
- Replies that were already lost are not recovered.
