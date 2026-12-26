# A refused project move no longer cuts a Claude session off

<!-- agent-workflow:start -->
**Outcome:**
A Claude Code session whose move to another project is refused, because the destination already holds its other Relay address, is served and woken again once it is back in its confirmed project.

**Target:**
`integrations/claude-code/hooks/common.py`

**Scope:**
The handling of a saved move in `relay_turn` in the Claude Code hook helper, focused tests, and this Work Record.

**Constraints:**
A saved move is given up only when a read shows a different address of the same session in its exact destination, the service then accepts a turn for the exact confirmed address and generation, and the local state is saved. Otherwise the saved move stays. This applies only back in the move's own source project. A Stop never replays a move to another project, never claims mail and never changes the saved move. No HTTP error handling change. In the occupied project the hook fails closed. Existing deadlines and claim budgets stay. No service, schema, route or saved-format change. No Codex, endpoint-merge or MCP change.

**Completion criteria:**
With a refused move saved, a Stop back in the confirmed project registers an idle state bound to the exact confirmed address and generation, and leaves the saved move unchanged. The next natural prompt settles the move and delivers that address's mail once. A committed move whose answer was lost still completes. Neither address, its mail or its generation changes because of a refusal. All existing tests pass unmodified.

**Requirement baseline:**
{"source": "work-record-initial", "outcome": "A Claude Code session whose move to another project is refused, because the destination already holds its other Relay address, is served and woken again once it is back in its confirmed project.", "scope": "The handling of a saved move in `relay_turn` in the Claude Code hook helper, focused tests, and this Work Record.", "constraints": "A saved move is given up only when a read shows a different address of the same session in its exact destination, the service then accepts a turn for the exact confirmed address and generation, and the local state is saved. Otherwise the saved move stays. This applies only back in the move's own source project. A Stop never replays a move to another project, never claims mail and never changes the saved move. No HTTP error handling change. In the occupied project the hook fails closed. Existing deadlines and claim budgets stay. No service, schema, route or saved-format change. No Codex, endpoint-merge or MCP change.", "completion_criteria": "With a refused move saved, a Stop back in the confirmed project registers an idle state bound to the exact confirmed address and generation, and leaves the saved move unchanged. The next natural prompt settles the move and delivers that address's mail once. A committed move whose answer was lost still completes. Neither address, its mail or its generation changes because of a refusal. All existing tests pass unmodified."}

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
- The same 409 code also covers inactive sources, stale generations and ambiguous moves. The occupied text itself can also describe a move that committed and whose address was then closed. So neither the code nor the text proves that a saved move never committed.
- The Codex helper has the same natural-turn loop. It is not part of this change.

**Material assumptions:**
- The database allows one address per project, runtime and session. While a different address of this session is in the destination, the saved move cannot have committed. The exact lookup returns that address in any state, also closed or unreachable.
- The service checks the previous project, address and generation in one transaction. A same-project turn that it accepts proves the confirmed address at that moment.

**Plan:**
All steps run under the existing session lock and need a saved move whose source, address and generation equal the confirmed ones, with the current project equal to that source.
1. Natural prompt: read the exact destination for this session.
   - A different address is there: skip the replay. Send the normal turn for the confirmed address with the one normal claim budget. The saved move is dropped only by the state write that follows an accepted answer.
   - Anything else (empty, the same address, malformed, failed read): replay the saved move as today.
2. Stop: send the existing one-character metadata request for the confirmed address and bind idle to the answer. Do not read, replay, change or remove the saved move. A timed-out move can still commit later; the bound idle state then wakes nothing.
3. Every other case is unchanged: the occupied project, a third project, and a saved move that does not match the confirmed address.

Cost: one extra read on a prompt that has such a saved move. No cost otherwise.

Known limits:
- Staying in the occupied project gives no mail and no wake there. That is deliberate.
- Going from the occupied project straight to a third project stays stuck as today until the session returns to its confirmed project. The same proof would cover it, but it is outside the reviewed scope.
- If the destination is free again, a prompt back home replays the old move there and then moves back, as today.

**Verification plan:**
Stop alone, back home, no prompt before it -> one accepted metadata request, idle bound, state file byte-identical, then one wake and one delivery
Prompt back home -> one read, no replay, one claim; both addresses and the other project's mail unchanged; saved move gone
Destination address closed or unreachable -> same recovery as an active one
Destination read empty, failed, malformed or showing the same address -> no early drop; the existing replay runs
Turn refused, timed out or malformed after the proof -> state file byte-identical, no mail shown
Failed state write -> saved move kept, no mail shown
Occupied project -> nothing claimed, idle or woken; the saved move stays
Third project -> unchanged from the baseline, for Stop and for the prompt
Committed move with lost answers, then home -> Stop arms nothing; the prompt completes both moves
Move that commits after the home Stop -> the old idle state wakes nothing; the next prompt delivers
Address closed or moved between the read and the turn -> the service refuses; the saved move stays
Control -> the recovery cases fail on the unchanged baseline
Existing behavior -> Claude, Codex, shared-hook and scope-move test files unmodified; the full suite in CI
Installed acceptance -> the affected session finishes its work and receives a distinct later message unattended; owned by the architect

**Plan review:**
Agent technical review: Pallium architect over Relay, 2026-12-26: changes required on the first plan (`4af30c41`): Claude only, no decision on a 409 alone, prove the occupying address with a read, no replay at Stop. The manager asked for the same revision. This revision follows that direction and is not reviewed yet.

**Approvals:**
Pending.

**State:** Blocked
<!-- agent-workflow:end -->

## Prototype evidence

Throwaway copies of the baseline. No product or test file on this branch has changed.

| Prototype | New cases | Existing related tests |
|---|---|---|
| First plan (`4af30c41`): any 409, Claude and Codex | baseline 7 of 11 failed; with it 1 failed (staying in the occupied project) | 953 passed, 2 skipped |
| Second plan (`6dc4865e`): exact 409 text plus a read of the confirmed address, Claude only | baseline 21 of 24 failed; with it all passed | 953 passed, 2 skipped, before a last small edit; affected files passed again after it |

- Step 2 of this plan is unchanged from the second prototype. In its Stop-only case the saved move and the refused destination were in place and no prompt ran first. Stop sent one same-project request and got 200. The state file stayed byte-identical and idle was registered. One later message caused one wake and was delivered once.
- Step 1 replaces the 409 handling of the second prototype and has not been run.
- The Codex helper showed the same loop in the first prototype. It is follow-up evidence only.
- Not run: the full suite, Linux and a native session.
