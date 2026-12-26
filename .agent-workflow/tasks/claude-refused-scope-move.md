# A refused project move no longer cuts a session off

<!-- agent-workflow:start -->
**Outcome:**
A session whose move to another project is refused by the Relay service keeps receiving mail and wakes at its last confirmed address.

**Target:**
`integrations/claude-code/hooks/common.py`, `integrations/codex/hooks/common.py`

**Scope:**
The refusal handling in `relay_request` and `relay_turn` in the Claude Code and Codex hook helpers, focused tests, and this Work Record.

**Constraints:**
Only a 409 answer to `/relay/turn` counts as a refusal. Timeouts, 503, 404 and other failures keep the saved move for its exact retry. No service, schema, route, saved-format or timer change. Neither address, its mail or its scope generation changes on a refusal, and mail is never picked up across scopes.

**Completion criteria:**
After a refused move, a turn in the last confirmed project delivers that address's mail once and a Claude session registers idle and can be woken. A session already holding a refused move recovers without a manual state edit. A committed move whose answer was lost still completes. Both addresses, their mail and their scope generation are unchanged by a refusal.

**Requirement baseline:**
{"source": "work-record-initial", "outcome": "A session whose move to another project is refused by the Relay service keeps receiving mail and wakes at its last confirmed address.", "scope": "The refusal handling in `relay_request` and `relay_turn` in the Claude Code and Codex hook helpers, focused tests, and this Work Record.", "constraints": "Only a 409 answer to `/relay/turn` counts as a refusal. Timeouts, 503, 404 and other failures keep the saved move for its exact retry. No service, schema, route, saved-format or timer change. Neither address, its mail or its scope generation changes on a refusal, and mail is never picked up across scopes.", "completion_criteria": "After a refused move, a turn in the last confirmed project delivers that address's mail once and a Claude session registers idle and can be woken. A session already holding a refused move recovers without a manual state edit. A committed move whose answer was lost still completes. Both addresses, their mail and their scope generation are unchanged by a refusal."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:**
High

**Complexity:**
Simple

**Reason:**
It changes when a hook abandons a saved Relay move, which decides where a session receives mail. The code change is small and is the same in both hook helpers.

**Discovery:**
Baseline `dd1c6480`. Tracked as RW-039.
- A session can hold two active addresses, for example after it reads the inbox of another project with an MCP tool. The service then refuses to move the first address into that project and answers 409.
- `relay_request` returns None for every failure, so `relay_turn` cannot tell a refusal from a lost answer. It keeps the saved move and replays it before every later turn. Each replay is refused and the turn ends there.
- Effect: no turn delivers mail. A Claude session also never registers idle, so it is never woken. This was observed in one live session.
- The Codex helper has the same loop, reproduced with the same test. Its effect on a live Codex session was not observed.
- Dropping a refused move loses nothing. The next turn builds the move again from the last confirmed address and the current project.

**Material assumptions:**
A 409 from `/relay/turn` means the service changed nothing. All its conflict checks raise inside the transaction, before commit.

**Plan:**
1. Return a definite refusal from `relay_request` for a 409 on `/relay/turn`. Keep its error line.
2. In `relay_turn`, drop the refused move. If it was an old move replayed first, continue with the current project from the last confirmed address. Otherwise end the turn as today.
3. Apply the same change to the Codex helper.

Open, not solved by this plan: a session that stays in the project that refused the move is still not woken and gets no mail from its confirmed address there. Two options are with the architect: serve the turn from the confirmed address, or let the service fold the session's own second address into the move. Also open: whether an MCP read should create a second address at all.

**Verification plan:**
Refused move, then back home -> mail delivered once; the Claude session registers idle and wakes
Session already holding a refused move -> recovers at its next turn end
Refusal -> both addresses, their mail, claims and generations are identical before and after; no mail from the other scope appears
Refusal, then a free project -> the same address moves there with the next generation
Timeout, 503, 404 -> the saved move is kept
Committed move with a lost answer -> the exact retry completes it
Both helpers -> the same refusal and recovery case for Claude Code and Codex
Control -> the recovery cases fail on the unchanged baseline
Existing behavior -> the Claude, Codex, shared-hook and scope-move test files; the full suite in CI

**Plan review:**
Pending architect review.

**Approvals:**
Pending.

**State:** Blocked
<!-- agent-workflow:end -->

## Prototype evidence

A throwaway copy of the baseline was tested before this plan. No product or test file on this branch has changed.

- New cases: 7 of 11 fail on the baseline. With the change, 10 pass and 1 fails. The remaining failure is the open case above.
- Existing Claude, Codex, shared-hook and scope-move test files with the change, on Windows: 953 passed, 2 skipped.
- Not run: the full suite, Linux and a native session.
