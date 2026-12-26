# A refused project move no longer cuts a Claude session off

<!-- agent-workflow:start -->
**Outcome:**
A Claude Code session whose move to another project is refused, because the destination already holds its other Relay address, is served and woken again once it is back in its confirmed project.

**Target:**
`integrations/claude-code/hooks/common.py`

**Scope:**
The refusal handling in `relay_request` and `relay_turn` in the Claude Code hook helper, focused tests, and this Work Record.

**Constraints:**
Only the service's exact occupied-destination answer to an unredirected `POST /relay/turn` qualifies. Every other answer, a lost answer and a failed state write keep the saved move. A Stop never replays a move to another project and never claims mail. In the occupied project the hook fails closed: no claim, no idle and no mail from the confirmed project. Existing deadlines and claim budgets stay. No service, schema, route or saved-format change. No Codex, endpoint-merge or MCP change.

**Completion criteria:**
With a refused move saved, a Stop back in the confirmed project registers an idle state bound to the exact confirmed address and generation, and leaves the saved move unchanged. The next natural prompt settles the move and delivers that address's mail once. A committed move whose answer was lost still completes. Neither address, its mail or its generation changes because of a refusal. All existing tests pass unmodified.

**Requirement baseline:**
{"source": "work-record-initial", "outcome": "A Claude Code session whose move to another project is refused, because the destination already holds its other Relay address, is served and woken again once it is back in its confirmed project.", "scope": "The refusal handling in `relay_request` and `relay_turn` in the Claude Code hook helper, focused tests, and this Work Record.", "constraints": "Only the service's exact occupied-destination answer to an unredirected `POST /relay/turn` qualifies. Every other answer, a lost answer and a failed state write keep the saved move. A Stop never replays a move to another project and never claims mail. In the occupied project the hook fails closed: no claim, no idle and no mail from the confirmed project. Existing deadlines and claim budgets stay. No service, schema, route or saved-format change. No Codex, endpoint-merge or MCP change.", "completion_criteria": "With a refused move saved, a Stop back in the confirmed project registers an idle state bound to the exact confirmed address and generation, and leaves the saved move unchanged. The next natural prompt settles the move and delivers that address's mail once. A committed move whose answer was lost still completes. Neither address, its mail or its generation changes because of a refusal. All existing tests pass unmodified."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:**
High

**Complexity:**
Simple

**Reason:**
It changes when a hook gives up a saved Relay move, which decides where a session receives mail.

**Discovery:**
Baseline `dd1c6480`. Tracked as RW-039.
- A session can hold two active addresses, for example after it reads the inbox of another project with an MCP tool. The service then refuses to move the first address into that project and answers 409.
- `relay_request` returns None for every failure, so `relay_turn` cannot tell a refusal from a lost answer. A natural turn replays the saved move first, is refused and ends. A Stop with a saved move to another project ends before any request.
- Effect: no turn delivers mail, and the session never registers idle, so it is never woken. This was observed in one live session.
- The same 409 code also covers inactive sources, stale generations and ambiguous moves. The occupied text itself can also describe a move that committed and whose address was then closed. So neither the code nor the text proves that the confirmed address is still where it was.
- The Codex helper has the same natural-turn loop. It is not part of this change.

**Material assumptions:**
The service checks the previous project, address and generation in one transaction. A same-project turn that it accepts therefore proves the confirmed address at that moment.

**Plan:**
1. `relay_request` returns the refusal only for a 409 to `POST /relay/turn` from the requested URL, with a strict JSON body of at most 1,024 bytes that equals the occupied-destination answer. It still prints its error line.
2. Natural turn outside the occupied project, with a saved move that matches the confirmed address: after that refusal, read the confirmed address back under the same session lock. Continue with the current project only if project, address, generation and active health all match. Otherwise change nothing.
3. Stop back in the confirmed project with a saved move to another project: send the existing one-character metadata request for the confirmed address and bind idle to the answer. Do not replay, change or remove the saved move, because a timed-out move can still commit later.
4. Stop in any third project: unchanged. The natural turn settles it.

Cost: at most one extra read, only on a prompt that recovers. No cost for a session without a saved move.

Not solved here: a session that stays in the occupied project gets no mail and no wake there. That is deliberate, because serving another project's mail there would cross scopes. Whether an MCP read should create the second address is a separate review.

**Verification plan:**
Stop alone, back home -> one accepted request, idle bound, state file byte-identical, then one wake and one delivery
Prompt back home -> refusal, read, one claim; both addresses and the other project's mail unchanged
Occupied project -> nothing claimed, idle or woken; the saved move stays
Timeout, 503, 404, other 409 texts, malformed, oversized, duplicate-key and redirected answers -> state file byte-identical, nothing claimed
Address closed, unreachable, moved, at another generation or unreadable at the read -> state file byte-identical, nothing claimed
Failed state write -> move kept, nothing claimed
Third project -> Stop sends nothing; the prompt moves the same address with the next generation
Committed move with lost answers, then home -> Stop arms nothing; the prompt completes both moves
Move that commits after the home Stop -> the old idle state wakes nothing; the next prompt delivers
Control -> the recovery cases fail on the unchanged baseline
Existing behavior -> Claude, Codex, shared-hook and scope-move test files unmodified; the full suite in CI

**Plan review:**
Pending. The architect gave a direction for a narrow Claude-only fix with the constraints above. The revised plan and diff are not reviewed yet.

**Approvals:**
Pending.

**State:** Blocked
<!-- agent-workflow:end -->

## Prototype evidence

A throwaway copy of the baseline was tested before this plan. No product or test file on this branch has changed.

- New cases: 24 of 24 pass with the change. 21 fail on the baseline. The three that pass there are controls for behavior that must not change.
- Existing Claude, Codex, shared-hook and scope-move test files, unmodified: 953 passed, 2 skipped. A small bound on the answer size was added after that run; the scope-move, shared-hook and move-related cases were run again and passed.
- Not run: the full suite, Linux and a native session.
