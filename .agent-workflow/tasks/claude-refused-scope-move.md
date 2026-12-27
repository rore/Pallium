# A refused project move no longer cuts a Claude session off

<!-- agent-workflow:start -->
**Outcome:**
A Claude Code session whose move to another project is refused, because the destination already holds its other Relay address, is served and woken again once it is back in its confirmed project.

**Target:**
`integrations/claude-code/hooks/common.py` and the Stop caller in `integrations/claude-code/hooks/stop.py`

**Scope:**
The handling of a saved move in the Claude Code hook helper and its Stop caller, focused tests, and this Work Record.

**Constraints:**
A saved move is given up only when a read shows a different address of the same session in its exact destination, the service then accepts a turn for the exact confirmed address and generation, and the local state is saved. Otherwise the saved move stays and nothing is armed. This applies only back in the move's own source project. A Stop never replays a move to another project and never claims mail. No HTTP error handling change and no change to wake admission or its pending-move guard. In the occupied project the hook fails closed. Existing deadlines and claim budgets stay. No service, schema, route or saved-format change. No Codex, endpoint-merge or MCP change.

**Completion criteria:**
With a refused move saved, a Stop back in the confirmed project settles it and registers an idle state bound to the exact confirmed address and generation. Two later messages then each cause one tagged wake and are each delivered once, with no typed prompt. A natural prompt back home recovers in the same way. A committed move whose answer was lost still completes. Neither address, its mail or its generation changes because of a refusal. All existing tests pass unmodified.

**Requirement baseline:**
{"source": "work-record-initial", "outcome": "A session whose move to another project is refused by the Relay service keeps receiving mail and wakes at its last confirmed address.", "scope": "The refusal handling in `relay_request` and `relay_turn` in the Claude Code and Codex hook helpers, focused tests, and this Work Record.", "constraints": "Only a 409 answer to `/relay/turn` counts as a refusal. Timeouts, 503, 404 and other failures keep the saved move for its exact retry. No service, schema, route, saved-format or timer change. Neither address, its mail or its scope generation changes on a refusal, and mail is never picked up across scopes.", "completion_criteria": "After a refused move, a turn in the last confirmed project delivers that address's mail once and a Claude session registers idle and can be woken. A session already holding a refused move recovers without a manual state edit. A committed move whose answer was lost still completes. Both addresses, their mail and their scope generation are unchanged by a refusal."}

**Behavior changes:**
[
  {"target":"task-context.outcome","classification":"requirement-change","before":"A session whose move to another project is refused by the Relay service keeps receiving mail and wakes at its last confirmed address.","after":"A Claude Code session whose move to another project is refused, because the destination already holds its other Relay address, is served and woken again once it is back in its confirmed project.","reason":"Only the original project has a confirmed return address.","impact":"No recovery while in the occupied or a third project.","alternatives":"Keep the move pending until another ordinary turn.","authority":{"scope":"task","name":"task-owner"},"approval":{"by":"user","reference":"#501 at 16e00f66, outcome, 2026-12-27T11:20:05.149895Z","verbatim":"i approve all that is needed for fixing and closing these prs"}},
  {"target":"task-context.scope","classification":"requirement-change","before":"The refusal handling in `relay_request` and `relay_turn` in the Claude Code and Codex hook helpers, focused tests, and this Work Record.","after":"The handling of a saved move in the Claude Code hook helper and its Stop caller, focused tests, and this Work Record.","reason":"The installed incident is in Claude Code. Its Stop hook has a separate metadata path.","impact":"Codex remains separate under RW-040.","alternatives":"Couple both integrations in one release.","authority":{"scope":"task","name":"task-owner"},"approval":{"by":"user","reference":"#501 at 16e00f66, scope, 2026-12-27T11:20:05.149895Z","verbatim":"i approve all that is needed for fixing and closing these prs"}},
  {"target":"task-context.constraints","classification":"requirement-change","before":"Only a 409 answer to `/relay/turn` counts as a refusal. Timeouts, 503, 404 and other failures keep the saved move for its exact retry. No service, schema, route, saved-format or timer change. Neither address, its mail or its scope generation changes on a refusal, and mail is never picked up across scopes.","after":"A saved move is given up only when a read shows a different address of the same session in its exact destination, the service then accepts a turn for the exact confirmed address and generation, and the local state is saved. Otherwise the saved move stays and nothing is armed. This applies only back in the move's own source project. A Stop never replays a move to another project and never claims mail. No HTTP error handling change and no change to wake admission or its pending-move guard. In the occupied project the hook fails closed. Existing deadlines and claim budgets stay. No service, schema, route or saved-format change. No Codex, endpoint-merge or MCP change.","reason":"A conflict alone cannot distinguish stale state from an occupied destination.","impact":"Recovery requires two matching service answers and a successful local save.","alternatives":"Treat any 409 as sufficient and risk dropping an unresolved move.","authority":{"scope":"task","name":"task-owner"},"approval":{"by":"user","reference":"#501 at 16e00f66, constraints, 2026-12-27T11:20:05.149895Z","verbatim":"i approve all that is needed for fixing and closing these prs"}},
  {"target":"task-context.completion_criteria","classification":"requirement-change","before":"After a refused move, a turn in the last confirmed project delivers that address's mail once and a Claude session registers idle and can be woken. A session already holding a refused move recovers without a manual state edit. A committed move whose answer was lost still completes. Both addresses, their mail and their scope generation are unchanged by a refusal.","after":"With a refused move saved, a Stop back in the confirmed project settles it and registers an idle state bound to the exact confirmed address and generation. Two later messages then each cause one tagged wake and are each delivered once, with no typed prompt. A natural prompt back home recovers in the same way. A committed move whose answer was lost still completes. Neither address, its mail or its generation changes because of a refusal. All existing tests pass unmodified.","reason":"A first delivery can be acknowledged while its wake still blocks a successor.","impact":"Two subsequent tagged wake cycles must settle without typing.","alternatives":"Check a single delivery and miss a held wake.","authority":{"scope":"task","name":"task-owner"},"approval":{"by":"user","reference":"#501 at 16e00f66, completion criteria, 2026-12-27T11:20:05.149895Z","verbatim":"i approve all that is needed for fixing and closing these prs"}}
]

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":["https://github.com/rore/Pallium/pull/501"]}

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
- Stop has two paths. The legacy pickup can run without credentials or after a listener omits binding support. It uses the ordinary claim budget, so only the frozen metadata call can recover a refused move at Stop.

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
Approved by user 2026-12-27T11:20:05.149895Z: "i approve all that is needed for fixing and closing these prs"
The decision covers the four exact changes above and the reviewed plan at `16e00f662cbbd510214a4d9d80a1dc213115e8cf` (plan `3f52df7b` with refinements). This release decision followed implementation.

**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

The Stop-first journey assumes no earlier tagged wake is still reserved. A separate ordering with a prior peer reservation is covered under Evidence below.

After `244fc7b0` the team checked the ordering where a peer frame was already held. The reviewed fix settles a saved move. It preserves existing reservations. A separate proposal to register the currently executing marked prompt again after the recovery save is held after independent plan review. It would require atomic preservation of conflicting wake intents, a time reserve for output and ACK, overlap and lost-response tests, and separate approval. It cannot settle an earlier failed turn. No change to the admission path is included here.

The initial baseline from `4af30c41` is restored here. Plan revisions `6dc4865e`, `b02603da` and `3f52df7b` had replaced it. After the isolated implementation, the owner explicitly approved the changes from that baseline on Dec 26. The manager confirmed the decision before publication. The revised plan defers Codex to RW-040, requires return to the original project and uses destination occupancy plus a confirmed home turn instead of a 409.

Review of `61691467` found that the legacy Stop caller could claim and acknowledge waiting mail during recovery. In a disposable copy, missing credentials and a missing or false binding advertisement each left the delivery at `delivered/1`. Wrong runtime, wrong session and an absent confirmed generation allowed idle. An error with a session cleared the intent. An empty destination caused a read. A closed source correctly refused the turn.

Correct the existing recovery in `integrations/claude-code/hooks/common.py`. Mark the legacy pickup at its `stop.py` call site so it cannot replay or recover a saved cross-project move. Require explicit generation, a valid destination and an exact successful home answer. Frozen recovery needs advertised binding support before saving so it cannot fall through to claiming pickup. Keep ordinary legacy moves unchanged. Extend `tests/test_claude_wake_refused_move.py` with these controls. The requirement and risk stay the same.

The follow-up checks the 512-character limit and rejects unpaired surrogates before encoding. It uses the hook's existing renderer to validate claimed deliveries before saving. The tests now pass the hook deadline to the transport and exercise one waiting message plus two subsequent sends.

## Result review

Agent technical review: independent non-implementer review on Dec 26 of helper `86ad6c05`, Stop `a4535698` and tests `f7c57021` requested changes. Enforce the destination query length and Unicode limits before the read. Reject malformed prompt deliveries before saving. Exercise two successor sends after the waiting message and pass the caller deadline through the test transport. The two-step proof and Stop distinction were sound. Follow-up on `cb6b1aea` found duplicate deliveries could still render twice. The final review cleared the unique rendered ID check and its regression test.

Reviewed revision: Git blobs `061b9e5f6679da1bac61a9337c544edd75bc2efa` (helper), `a4535698b0c0e2fef294b321a108a31721851f73` (Stop), `5e68ef80175d6e0c4de3ed3757c8b1b8c21f917f` (tests).

Verification adequacy: the reviewer inspected the real hook, request, route, storage and admission paths and the duplicate-row control. The tests check the saved bytes, claim state, output, acknowledgments and return to idle. The reviewer assessed simulated transport. Separate native checks are below. Full hosted validation remains open.

Human result review: The owner accepted the refused-move result at `16e00f66` on 2026-12-27 at 11:20:05 UTC. The installed chat required a manual restart. Unattended recovery of an earlier held wake remains unresolved.

## Evidence

On the first correction, 15 of 26 selected cases failed against `61691467`. All 50 new and 49 unchanged scope and admission cases passed on the corrected Windows copy. The native host and socket were simulated. Nine follow-up cases reproduced missing destination and response checks on `86ad6c05`. Import boundaries passed.

All 63 cases then passed with `cb6b1aea`. The added duplicate-row test failed on that helper. With the final reviewed helper the 14 affected tests passed, including the duplicate, malformed replies, maximum Unicode destination, prompt pickup and three consecutive tagged wake cycles. The other cases did not change. The local workflow check confirmed the original baseline at `a68433c7`. Full non-slow validation runs in hosted CI. The roadmap owner has the [draft PR](https://github.com/rore/Pallium/pull/501) for linkage.

On a disposable copy of the installed overlays, 19 of 20 selected tests passed immediately. The first idle assertion saw busy. The persisted registration subsequently showed idle, and the unchanged test passed on its own. This is compatibility evidence only.

At `244fc7b0`, stock Claude Code 2.1.358 with a local mock provider and a disposable copy of the installed overlays plus the reviewed hooks passed the Stop-first case. During a real turn the move received two 409s. Stop read the destination and confirmed home with a one-character budget. One waiting delivery and two later sends each produced a distinct tagged prompt, one model request containing the payload, one ACK, a matching successful Stop and idle with no frame left. The first harness run counted the initiating Stop as a second wake Stop. The corrected observer checked all four prompt IDs separately.

The same journey also passed on an archive of `244fc7b0` alone, with stock Claude Code 2.1.358, the native peer transport, no wake mod and no local overlays. Three distinct peer frames reached three distinct tagged prompts. Each delivered once and returned to idle. The provider was local and synthetic.

The [PR verification report](https://github.com/rore/Pallium/pull/501#issuecomment-8094441389) records the earlier attempts. On [the reviewed head](https://github.com/rore/Pallium/actions/runs/51981526863), all 113 recovery and adjacent cases passed on both Linux versions. The full runs failed in unchanged setup paths: Codex sender registration on Python 3.12 and an initial work-reference turn on Python 3.13.

In three additional disposable peer cases a reservation preceded recovery. A marked prompt and an ordinary prompt each delivered the first message once but left the successor pending with zero claims. Stop alone kept both messages pending. All three cleared the move but kept the frame. Only the first case has live proof of the exact tagged prompt.

In a separate stock 2.1.358 test the original peer frame and pending delivery survived normal exit. On resume of the same session in the same folder with the wake mod and the reviewed hooks, the original and a distinct later delivery each reached the mock provider once without typing. Each had one ACK and a successful Stop back to idle. This used the installed retirement overlay in isolation. It does not establish recovery in a running host or qualify retirement for release.

**Installed incident: manual workaround only.** The two reviewed hooks cleared the refused move and preserved the confirmed address and generation. The running host still held the original wake and left a newer message pending. The owner restarted the chat. Only after that restart did the waiting message and a distinct follow-up each reach the model, receive one acknowledgment and finish with a successful Stop. The held-wake bug stays open until the same running host recovers and completes both deliveries without a restart, typed prompt, manual pickup or replay.

## Earlier results at `61691467`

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
