# A wake is confirmed while a refused move is saved

<!-- agent-workflow:start -->
**Outcome:**
A Claude Code session that holds a refused project move and has a turn end on an API error keeps waking for later messages, without typing or a restart.

**Target:**
`integrations/claude-code/hooks/common.py` and `integrations/claude-code/hooks/stop_failure.py`

**Scope:**
How a woken prompt confirms its own wake while a project move is saved, the same confirmation at the end of a failed turn, focused tests, and this Work Record. It builds on pull request 501.

**Constraints:**
A saved move still blocks an idle registration from carrying a binding. Only the confirmation of a wake that was already sent changes. It carries the exact last confirmed address and generation, and the service must still find that address live at that generation and matching the reserved wake. No new lock, route, schema, service change, replay, forced release or helper mode. A newer busy registration and a conflicting saved registration are not replaced by the confirmation. No repair of a wake that is already held.

**Completion criteria:**
After an API error with a refused move saved, each of three later messages wakes the running session once and is acknowledged once, including one whose own turn fails, and the session ends idle. A move that completed, a changed generation or a different wake is refused as before. A lost confirmation is retried at the failed turn's end for that prompt only. All existing tests pass unmodified.

**Requirement baseline:**
{"source": "work-record-initial", "outcome": "A Claude Code session that holds a refused project move and has a turn end on an API error keeps waking for later messages, without typing or a restart.", "scope": "How a woken prompt confirms its own wake while a project move is saved, the same confirmation at the end of a failed turn, focused tests, and this Work Record. It builds on pull request 501.", "constraints": "A saved move still blocks an idle registration from carrying a binding. Only the confirmation of a wake that was already sent changes. It carries the exact last confirmed address and generation, and the service must still find that address live at that generation and matching the reserved wake. No new lock, route, schema, service change, replay, forced release or helper mode. A newer busy registration and a conflicting saved registration are not replaced by the confirmation. No repair of a wake that is already held.", "completion_criteria": "After an API error with a refused move saved, each of three later messages wakes the running session once and is acknowledged once, including one whose own turn fails, and the session ends idle. A move that completed, a changed generation or a different wake is refused as before. A lost confirmation is retried at the failed turn's end for that prompt only. All existing tests pass unmodified."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":["https://github.com/rore/Pallium/pull/501","https://github.com/rore/Pallium/pull/503"]}

**Risk:**
High

**Complexity:**
Simple

**Reason:**
It decides when a sent wake counts as received, and an error there blocks every later wake or releases the wrong one.

**Discovery:**
Baseline `244fc7b0`.
- A woken prompt first confirms its wake to the service, then settles a refused move. While the move is saved, the hook leaves the confirmed address and generation out of that confirmation, so the service cannot match it and the wake stays held.
- The saved-move check came with idle registrations across repository moves on Dec 2. The confirmation started to use the same helper on Dec 8.
- The service does not rely on that check for a confirmation. It looks up the address live and requires the same project, the same generation and an open session. It then compares both values with the reserved wake.
- Stop retries a lost confirmation for its own prompt. StopFailure does not.

**Material assumptions:**
- StopFailure receives the same prompt ID as the prompt hook. Archived logs of the stock host confirm it.
- A saved move does not by itself change the live address. A completed move does, and the live lookup then refuses the old one.

**Plan:**
Phase 1 (technical GO on `6151eb10`, implemented locally in `509d9e0a`, result review requires the changes below): a woken prompt confirms its own wake while a move is saved.
- When the binding is missing only because of a saved move, use the last confirmed address and generation. The saved move must be well formed and start from exactly that project, address and generation. The prompt ID must be valid.
- Write that confirmation only if, under the existing lock, the service's saved state still holds this exact wake for this process, and no close, other owner, other binding, other wake or unreadable registration is waiting. A waiting plain registration of the same process, without a binding or with the same one, may be replaced.
- Required changes, now approved: the saved destination passes the same full check as in the refused-move recovery, through one shared function. The service's saved state is read through the existing strict reader of the close path. Saved values are compared by type as well, so `false` is not `0`. A waiting registration is replaceable only when it is complete and has no other field. The writer of a registration gets one optional guard, passed only for these two cases, so every other call stays as it was.

Phase 2 (technical GO with corrections on `9443e4e5`): a failed turn recovers its own lost confirmation in one request.
- StopFailure passes the prompt ID to its existing idle registration. This path applies only when the waiting registration is exactly this prompt's own confirmation. Every other StopFailure behaves as today.
- Under the existing session lock and then the existing registration lock, check again that the exact confirmation is waiting, that the service still holds that wake for this process, and which move state is saved. Both lock waits are bounded. No request is sent under a lock.
- Move settled: replace the confirmation with one idle that carries the same wake, address and generation. The service settles the wake and arms idle in one step.
- Move still saved: send only the exact waiting confirmation again. No idle follows, so the session stays busy until its next turn.
- If the confirmation changed or is gone, or a state cannot be read or locked, send nothing. Do not continue with an ordinary idle.

The architect confirmed these refinements again on `b6c4d44b` and asked for the recipient check.

- While that idle waits, a later ordinary registration of the same process takes its wake, address and generation along, under the existing registration lock and only while the service still holds that wake. A later busy stays busy and confirms the wake. A later idle does so only with the same binding, and otherwise leaves the waiting one. Another process takes nothing over.

Both phases are required. The task is not complete with phase 1 alone.

Remaining limits, to be reported and not claimed as recovered:
- Confirmation lost, turn failed and move still saved: the wake is released, but waking resumes only with the next turn.
- Confirmation and idle request both lost: nothing shows that idle is safe. The saved registration stays, and the next turn restores waking.
- The late first request is applied exactly between the read and the locked check: nothing is sent, and the next turn restores waking.
- A newer prompt took the wake along and its own request is lost too: the service confirms it later as busy, and the next turn restores waking.
- A newer turn that only marked the held wake busy leaves no trace. This path cannot see it, so it does not make overlapping turns safe in general.

**Verification plan:**
Refused move saved, API error, then a woken prompt -> wake confirmed, one delivery and acknowledgement, idle, and a later message wakes
The woken prompt's own turn fails -> same result, and a distinct successor wakes
Move completed but its answer was lost, changed generation, closed address -> confirmation refused, wake stays held
Different wake or different prompt -> refused
Idle registration with a saved move -> still carries no binding
Lost confirmation, before and after the service read it -> retried at the failed turn's end
Newer busy or conflicting registration, waiting or already consumed -> the retry sends nothing
Service lookup unavailable -> nothing confirmed, and the next turn end retries
Existing Claude wake and hook files -> pass unmodified
Stock Claude Code session with a local provider that answers 429 -> three messages wake the same process

**Plan review:**
First plan `ed573141`: independent High review by the architect on Dec 26, changes required. The confirmation could replace a newer busy registration of another process, and a retry in StopFailure followed by an idle request opened a new window for the same.

Agent technical review: phase 1 as described in `6151eb10`, independent High review by the architect on Dec 26. GO for the prevention change and its focused tests.

Result review of `509d9e0a` by the architect on Dec 26: changes required. An empty saved destination, a boolean generation in the saved wake and an incomplete waiting registration were accepted. The lost confirmation is still required.

Agent technical review: `9443e4e5`, independent High review by the architect on Dec 26. GO for the three validation fixes and the one-request phase 2 with the corrections now in the plan: no idle while a move is saved, nothing sent after a changed or missing confirmation, and no idle inferred from two lost requests.

Result review of `2c3f7afd` and `74592c63` by the architect on Dec 26: changes required. An ordinary prompt or a repeated failure between the write of the idle and its request replaced the waiting idle. The wake then stayed held for good. The architect cleared a focused correction within the existing single registration slot.

Installed-port review of `013f6a8a` by the architect on Dec 26: the native run is accepted for its path, and a correction is required. The exception also covered an unanswered turn that stays in the same project. It must cover only a refused move to another project. Only a session's own mod may look past an unanswered turn in the same project. Sending an already valid waiting confirmation again is a separate case and stays.

**Approvals:**
Approved by user 2026-12-27T11:20:05.149895Z: "i approve all that is needed for fixing and closing these prs"
This release decision covers the reviewed #503 plan at `13b039f5e4a3aab5335cb26b6b03beeb62c5d920`, including the failed-turn retry and the cross-project restriction. It followed implementation.

**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

Draft [#503](https://github.com/rore/Pallium/pull/503) packages the reviewed changes in `common.py`, `stop_failure.py`
and `tests/test_claude_wake_refused_move.py` on top of #501 (`244fc7b0`).
#501 merged at `9c1bfdfe`. Its Work Record was taken unchanged from
`main`. The two hooks and the test file match `13b039f5` exactly.
The intermediate revisions cited
below belong to the original development branch. Its first record
(`ed573141`) predates the first code change (`509d9e0a`).

## Result review

Agent technical review: independent architect review of the two hooks,
the end-to-end tests and the separate installation adapter on Dec 26.
Reviewed revision: `8f0237a2ef7bbae124fcd86cd7baee8f4ff4432d`, recorded in `27375296`.
Verification adequacy: sufficient for draft CI. Both overlapping turns
and repeated failures passed independent checks through a distinct
successor. The final correction restores all five same-project checks.
The native peer run below used the earlier adapter on the unchanged
cross-project path. It does not establish standalone completion of the
failed task, native mod behavior or recovery of an existing held frame.

Human result review: The owner accepted the #503 result at `13b039f5`
on 2026-12-27 at 11:20:05 UTC. Full CI on the merged base is pending.

On [the reviewed head](https://github.com/rore/Pallium/actions/runs/51981587072),
both Linux versions passed all 327 selected Claude cases. Windows smoke
and Linux 3.13 passed. Linux 3.12 failed during Hermes registration
before the bridge was created.

On Dec 27, isolated stock Claude Code 2.1.358 passed the same journey
on the standalone hooks and on the deployment variant with both peer
and mod transport. After a refused move, a provider error and a lost
confirmation, the next turn answered the first two messages. A third
message completed separately. Each message triggered one wake and
one ACK. The same process returned to idle without typing. The first
message needed the second turn. Existing held wakes remain out of scope.

## Correction and chronology

- `46a4e9f8` and `6151eb10` rewrote the scope, constraints and completion criteria and cited the general owner approval for that. The approval does not cover those reductions, and neither does the technical review. The original text from `ed573141` is restored above, and the three approval entries are removed.
- `509d9e0a` implemented phase 1 after the technical GO. `e32b7481` recorded its result and named the lost confirmation as an accepted limit. It is a requirement and stays open.
- The phase 1 run preceded adoption of the scope correction. Its evidence applies only to that version.

## Phase 1 evidence for `509d9e0a`

`509d9e0a` breaks 10 existing cases: 9 in the wake registration file and 1 in the hook deadline file. Their test doubles do not accept the new argument of the registration writer. The first result report missed this, because those files were not run. `2c3f7afd` fixes it without changing the tests.

| Check | Result |
|---|---|
| Refused-move file: 31 new cases and the 64 existing ones | 95 passed |
| Scope-move, frame confirmation and hook test files | 88 passed, unmodified |
| Wake registration and hook deadline files | 10 cases fail, see above |
| Full suite, Linux, Python 3.12 | not run |

Stock Claude Code 2.1.358 on that commit, one run in one running process, local provider answering 429, nothing typed after the setup:

| Turn | Ended by | Wake | Delivery | After the turn |
|---|---|---|---|---|
| Setup turn with the refused move saved, API error | StopFailure | none | none | idle, move still saved |
| Message 1 | successful Stop | 0.3 s | delivered once, one acknowledgement | idle |
| Message 2, its own turn gets the API error | StopFailure | 0.2 s | delivered once, one acknowledgement | idle |
| Message 3 | successful Stop | 0.2 s | delivered once, one acknowledgement | idle |

The model request of message 3 contains all three messages. The turn of message 2 failed, so its acknowledgement is not proof that the model acted on it. No confirmation was lost in this run.

With a registration of another process waiting or applied, the full prompt hook left the slot and the registration unchanged and still delivered the waiting message once. The prompt hook ignores a refused registration. That is a separate known gap.

## Result evidence for `df08fab8`, both phases

| Check | Result |
|---|---|
| Refused-move file: 78 new cases and the 64 existing ones | 142 passed |
| Scope-move, frame confirmation and hook files | 88 passed, unmodified |
| Wake registration, hook deadline, hook parity and instance isolation files | 351 passed, unmodified |
| Wake durability file | 134 passed, unmodified |
| Wake dispatch file, run alone | 74 passed, 2 skipped, unmodified |
| Relay hook and work-trace hook files | 290 passed, unmodified |
| Stock Claude Code on this commit | not run; the run above is on `509d9e0a` and lost no confirmation |
| Full suite, Linux, Python 3.12 | not run |

What the new phase 2 cases show, with the real hooks, routes and database and simulated sockets:

| Case | Result |
|---|---|
| Confirmation lost, move settled, turn fails | one request, idle, and the next message is offered a wake with no turn in between |
| The lost request arrives late | changes nothing |
| Confirmation lost, move still saved, turn fails | the same confirmation is sent once more; busy, no idle, no move, no claim; the next turn restores waking |
| Newer busy, waiting or applied, same or other process, before the write | nothing sent or replaced |
| Newer busy before the request | the request has no effect |
| Confirmation applied just before the check | nothing sent, busy |
| A new move is saved after the hook read the confirmation | only the confirmation is sent again; no idle |
| A lock is held, a state is unreadable, or the generation, wake, recipient or move source differs | nothing sent or changed |
| An ordinary prompt between the write of the idle and its request | the newer prompt stays busy and confirms the wake; its Stop or failure ends idle, and the next message is offered a wake with no turn in between |
| One or two repeated failures at the same point | idle, and the next message is offered a wake with no turn in between |
| A repeated failure there with a move saved again | the waiting idle stays and completes |
| Another process registers there | it takes nothing over; the wake stays held |
| A damaged waiting idle | replaced as before; the wake stays held |
| The newer prompt's own request is lost too | the service confirms later as busy; the next turn restores waking |
| Both requests lost | no idle is inferred; the next turn restores waking |
| A newer turn only marked the wake busy | not visible; the failed turn still ends idle |

In an earlier prototype run six dispatch cases timed out while five test files ran at once. They passed alone with and without the change, and in this run.

## Refused file replacement

In one run of the new cases, the newer prompt's registration was not saved, and the old idle then ended that newer prompt. It did not return in 108 repeated runs, and that run left no trace of the reason. A forced refusal of the file replacement gives the same result. So does a real open reader on Windows, where the plain replacement call fails. The writer now falls back to the replacement function that the session state already uses. The new case with an open reader fails without it and passes with it. The case that failed once then passed 60 of 60 runs.

If a save still fails, the prompt hook ignores it as before.

## Installed port, isolated qualification

The architect's result review of `df08fab8` on Dec 26 was GO for isolated qualification. The two hook files were ported onto the installed variant in a disposable copy. No live file was changed.

The port keeps the installed options for sessions whose own Pallium mod takes the wakes. It adds one guard. An enrollment never takes the frame of a waiting idle along, because the service refuses an enrollment with a frame. The new case for this fails without the guard.

| Check on the port | Result |
|---|---|
| Refused-move file | 140 passed, 2 failed; see below |
| New cases for the port: running newer process, enrollment, mod session with a move to another project saved | 9 passed; the 6 mod-session cases fail on the installed variant without the fix |
| Mod file | 274 passed, 6 failed; see below |
| Scope-move, frame confirmation and hook files | 88 passed |
| Wake registration, hook deadline, hook parity and instance isolation files | 351 passed |
| Wake durability file | 134 passed |
| Wake dispatch file, run alone | 74 passed, 2 skipped |

- The 2 refused-move failures register a newer process without a real inbox, which the installed service ignores by design. The same 2 cases pass when that inbox exists.
- 5 mod failures assert that only a session with the mod may confirm a wake past an unanswered turn in the same project. They were right: `df08fab8` and the port allowed it by mistake. An earlier version of this record wrongly called those assertions out of date.
- 1 mod failure is about the marketplace guide and also occurs without the fix.

One isolated run of stock Claude Code 2.1.358 on the port, in one process and without the mod: the harness wrote the saved move into the session state, with the other project's address already registered. No hook created it in this run. In the refused-move test file, the real Stop hook creates it. The first provider error ended that turn. Message 1 woke the session. Its tagged confirmation was dropped once before the service route, the pickup settled the move, and the turn ended with a 429. The one idle request of that failed turn settled the wake. Message 2 woke the session after 0.3 s. That request contained messages 1 and 2, and the reply to it answered both. Message 3 woke it after 0.3 s and was answered alone. Each message was delivered once with one ACK. The session ended idle with no held wake and no waiting registration. Nothing was typed after the setup.

The model was a stand-in that answers each message with its own text. The run shows that the answers reached the end of the turn, not how a real model acts.

## Correction: another project only, `8f0237a2`

A new confirmation looks past a saved move only when the move goes to another project. The port has the same change and keeps its same-project branch for a session's own mod.

| Check | Result |
|---|---|
| Branch: refused-move file with 2 new controls | 144 passed; the same-project control fails on `df08fab8` |
| Branch: scope-move and frame confirmation files | 49 passed |
| Branch: registration, deadline and parity files | passed |
| Port: the 5 negatives, own-mod, peer and enrollment cases of the mod file, unmodified | 119 passed, 161 not selected |
| Port: refused-move file | 142 passed, and the same 2 cases without a real inbox failed |
| Port: scope-move and frame confirmation files | 49 passed |
| Port: port cases, with 2 new ones for the retry in a mod session | 11 passed |

The retry of a lost confirmation in a mod session still works past an unanswered turn in the same project. It sends only the exact waiting request, also when the mod's marker is gone by then. The session is then busy, and a session with its mod wakes for the next message.

**Remaining gap, as before this task:** a session without the mod, an unanswered turn in its own project, and then a provider error. The next message still wakes the session once and is delivered. The wake then stays held, and later messages wait for a typed prompt. A typed prompt delivers one but does not restore waking. `df08fab8` avoided this by accident. The installed variant without the fix behaves the same way.
