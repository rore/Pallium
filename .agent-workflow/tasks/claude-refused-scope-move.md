# A refused project move no longer cuts a Claude session off

<!-- agent-workflow:start -->
**Outcome:**
A Claude Code session whose move to another project is refused, because the destination already holds its other Relay address, is served and woken again once it is back in its confirmed project.

**Target:**
`integrations/claude-code/hooks/common.py`

**Scope:**
The handling of a saved move in `relay_turn` in the Claude Code hook helper, focused tests, and this Work Record.

**Constraints:**
A saved move is given up only when a read shows a different address of the same session in its exact destination, the service then accepts a turn for the exact confirmed address and generation, and the local state is saved. Otherwise the saved move stays and nothing is armed. This applies only back in the move's own source project. A Stop never replays a move to another project and never claims mail. No HTTP error handling change and no change to wake admission or its pending-move guard. In the occupied project the hook fails closed. Existing deadlines and claim budgets stay. No service, schema, route or saved-format change. No Codex, endpoint-merge or MCP change.

**Completion criteria:**
With a refused move saved, a Stop back in the confirmed project settles it and registers an idle state bound to the exact confirmed address and generation. Two later messages then each cause one tagged wake and are each delivered once, with no typed prompt. A natural prompt back home recovers in the same way. A committed move whose answer was lost still completes. Neither address, its mail or its generation changes because of a refusal. All existing tests pass unmodified.

**Requirement baseline:**
{"source": "work-record-initial", "outcome": "A Claude Code session whose move to another project is refused, because the destination already holds its other Relay address, is served and woken again once it is back in its confirmed project.", "scope": "The handling of a saved move in `relay_turn` in the Claude Code hook helper, focused tests, and this Work Record.", "constraints": "A saved move is given up only when a read shows a different address of the same session in its exact destination, the service then accepts a turn for the exact confirmed address and generation, and the local state is saved. Otherwise the saved move stays and nothing is armed. This applies only back in the move's own source project. A Stop never replays a move to another project and never claims mail. No HTTP error handling change and no change to wake admission or its pending-move guard. In the occupied project the hook fails closed. Existing deadlines and claim budgets stay. No service, schema, route or saved-format change. No Codex, endpoint-merge or MCP change.", "completion_criteria": "With a refused move saved, a Stop back in the confirmed project settles it and registers an idle state bound to the exact confirmed address and generation. Two later messages then each cause one tagged wake and are each delivered once, with no typed prompt. A natural prompt back home recovers in the same way. A committed move whose answer was lost still completes. Neither address, its mail or its generation changes because of a refusal. All existing tests pass unmodified."}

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
1. Check that the saved destination is a valid project reference, then read the exact destination for this session. The answer counts only if it is one row for the same project, runtime and session with a well-formed address ID that differs from the confirmed one. Any other result keeps today's behavior: a natural prompt replays the move, a Stop sends nothing.
2. With that proof, skip the replay and send the normal turn for the confirmed address: with the one claim budget on a prompt, metadata only on a Stop. The state write after an accepted answer drops the saved move. If the answer is malformed or does not match the confirmed address and generation, or the write fails, the saved move stays.
3. A Stop then binds idle to the answer as today.

The Stop must settle the move itself. A saved move makes the hook omit the binding from the admission of a tagged wake. The service then never settles that wake, and every later message is blocked. Settling first avoids a change to wake admission.

Cost: one extra read on a prompt or Stop that has such a saved move. No cost otherwise.

The two checks prove different things and both are needed. The read shows only that another address occupies the destination now. The accepted turn shows that the original address is still in the confirmed project at the confirmed generation.

What an accepted turn proves: the address is in the confirmed project at the confirmed generation. It does not prove that the address was healthy before; the turn also makes an unreachable address active again, as any turn does today.

Known limits:
- Staying in the occupied project gives no mail and no wake there. That is deliberate.
- Going from the occupied project straight to a third project stays stuck as today until the session returns to its confirmed project.
- If the destination is free again, a Stop back home arms nothing. The next natural prompt replays the old move and moves back, as today.

**Verification plan:**
Stop alone, back home, no prompt before it -> one read, one metadata request, saved move gone, idle bound
Mail already waiting for the confirmed address at that Stop -> still pending with 0 attempts until the tagged pickup; the other project's unread mail unchanged
Then two later messages with the real tagged frame, prompt ID and ACK -> one wake, one delivery and one return to idle for each
Prompt back home -> one read, no replay, one claim; both addresses and the other project's mail unchanged; saved move gone
Destination read empty, failed, malformed, with a blank or badly formed address ID, or for another identity -> state file byte-identical; Stop sends nothing; the prompt replays as today
Invalid saved destination -> no read
Turn refused, timed out, malformed or mismatched, or home address moved after the proof -> state file byte-identical, nothing armed
Destination address closed or unreachable -> same recovery as an active one
Failed state write -> saved move kept, no mail shown
Occupied project -> nothing claimed, idle or woken; the saved move stays
Third project -> unchanged from the baseline, for Stop and for the prompt
Committed move with lost answers, then home -> Stop arms nothing; the prompt completes both moves
Address closed or moved between the read and the turn -> the service refuses; the saved move stays
Control -> the recovery cases fail on the unchanged baseline
Existing behavior -> Claude, Codex, shared-hook and scope-move test files unmodified; the full suite in CI
Installed acceptance -> the affected session finishes its work and receives a distinct later message unattended; owned by the architect

**Plan review:**
Agent technical review: Pallium architect over Relay, 2026-12-26: changes required on the first plan (`4af30c41`): Claude only, no decision on a 409 alone, prove the occupying address with a read, no replay at Stop. The manager asked for the same revision. Changes required on the second plan (`6dc4865e`): cover real tagged wakes and a second message. GO for the third plan (`3f52df7b`), with refinements: validate the saved destination and the address ID, reject malformed or mismatched answers, and test waiting mail and a failed save. They are included here. The review is technical guidance on the plan. It is not a result review or a human approval.

**Approvals:**
Approved by user 2026-12-26T12:57:38Z: "i always approve bug fixes!" This answered a request to approve implementing this fix in the Claude hook, on its own branch, with tests and without installing it. Product and test edits started after it.

**State:** Ready for review
<!-- agent-workflow:end -->

## Result review

Pending.

## Results

On this branch, on Windows, with stock test files unmodified:

- New file `tests/test_claude_wake_refused_move.py`: 34 passed. On the unchanged baseline 14 of them fail and 20 pass as controls. The failing ones include both recovery paths.
- Two unattended messages after a Stop alone: the message already waiting stayed pending with 0 attempts through that Stop. Each message then caused one tagged wake and one delivery, and the session returned to idle each time. The other project's unread mail did not change.
- Existing Claude hook, wake, scope-move, shared-hook and Relay hook files: 1,117 passed, 4 skipped.
- The tests use the real hooks, routes, database and frame text. The native socket and the host's prompt submission are simulated.
- Not run: the full suite, Linux and a native session.

## Prototype evidence

Throwaway copies of the baseline, before the branch had any product or test change.

| Prototype | New cases | Existing related tests |
|---|---|---|
| First plan (`4af30c41`): any 409, Claude and Codex | baseline 7 of 11 failed; with it 1 failed (staying in the occupied project) | 953 passed, 2 skipped |
| Second plan (`6dc4865e`): exact 409 text plus a read of the confirmed address, Claude only | baseline 21 of 24 failed; with it all passed, but with untagged wakes and one message | 953 passed, 2 skipped, before a last small edit; affected files passed again after it |
| This plan | baseline 4 of 22 failed; with it all passed. The other 18 are controls for behavior that must not change | the scope-move and wake-admission files: 49 passed |

- The second prototype armed idle at Stop and kept the saved move. With real tagged wakes its first message was delivered, but the wake was still held after the acknowledgment (three of three runs). A held wake blocks later ones. The architect found this gap in review.
- The Codex helper showed the same loop in the first prototype. It is follow-up evidence only.
- Not run: the full suite, the wider related files on this version, Linux and a native session.
