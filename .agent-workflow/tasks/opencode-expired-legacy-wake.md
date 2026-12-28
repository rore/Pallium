# Release expired OpenCode wakes from before the issue grant

<!-- agent-workflow:start -->
**Outcome:**
An OpenCode chat is no longer kept from new wakes by an old wake whose mail was read in an ordinary turn and has expired.

**Target:**
OpenCode wake rows whose `issued` value is NULL because they are older than that column.

**Scope:**
The poll operation of relay_opencode_wake in storage/sqlite_relay.py, its tests in tests/test_opencode_relay_wake_e2e.py, the prompt hook in integrations/opencode/.opencode/plugins/pallium-v2.mjs, a real OpenCode journey in tests/test_opencode_issue_native_e2e.py, and this Work Record.

**Constraints:**
Only wakes with no recorded issue state are affected. Wakes that were granted, admitted or claimed by the wake itself, wakes with unexpired mail and wakes whose delivery is missing stay held as before. The plugin changes in one way only: a valid wake notice that is no longer current is not handled as the user's text. No schema or wire change, and no edit of live data.

**Completion criteria:**
The next poll releases such a wake and picks newer mail, a late input of the old wake gets nothing, changes nothing and does not interrupt the newer wake, every other kind of held wake stays held, and the required checks pass.

**Requirement baseline:**
{"source": "roadmap/features/harden-relay-wake-reliability.md", "outcome": "An OpenCode chat is no longer kept from new wakes by an old wake whose mail was read in an ordinary turn and has expired.", "scope": "The poll operation of relay_opencode_wake in storage/sqlite_relay.py, its tests in tests/test_opencode_relay_wake_e2e.py, and this Work Record.", "constraints": "Only wakes with no recorded issue state are affected. Wakes that were granted, admitted or claimed by the wake itself, wakes with unexpired mail and wakes whose delivery is missing stay held as before. No plugin, schema or wire change, and no edit of live data.", "completion_criteria": "The next poll releases such a wake and picks newer mail, a late input of the old wake gets nothing and changes nothing, every other kind of held wake stays held, and the required checks pass."}

**Behavior changes:**
[{"target": "task-context.scope", "classification": "requirement-change", "before": "The poll operation of relay_opencode_wake in storage/sqlite_relay.py, its tests in tests/test_opencode_relay_wake_e2e.py, and this Work Record.", "after": "The poll operation of relay_opencode_wake in storage/sqlite_relay.py, its tests in tests/test_opencode_relay_wake_e2e.py, the prompt hook in integrations/opencode/.opencode/plugins/pallium-v2.mjs, a real OpenCode journey in tests/test_opencode_issue_native_e2e.py, and this Work Record.", "reason": "The review found that the old input could stop the newer wake's first turn. It made the plugin fix the chat's project for the first time while the newer wake was waiting for its mail.", "impact": "OpenCode chats that load the new plugin. The text of an outdated old-style wake notice is also no longer saved to History as a user message.", "alternatives": "Leave the plugin alone. The newer message then still arrives, but its first turn fails and it is read about a minute later.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "Standing approval for bug fixes, given on 2026-12-26, before this change was found.", "verbatim": "i always approve bug fixes!"}}, {"target": "task-context.constraints", "classification": "requirement-change", "before": "Only wakes with no recorded issue state are affected. Wakes that were granted, admitted or claimed by the wake itself, wakes with unexpired mail and wakes whose delivery is missing stay held as before. No plugin, schema or wire change, and no edit of live data.", "after": "Only wakes with no recorded issue state are affected. Wakes that were granted, admitted or claimed by the wake itself, wakes with unexpired mail and wakes whose delivery is missing stay held as before. The plugin changes in one way only: a valid wake notice that is no longer current is not handled as the user's text. No schema or wire change, and no edit of live data.", "reason": "The review found that the old input could stop the newer wake's first turn. It made the plugin fix the chat's project for the first time while the newer wake was waiting for its mail.", "impact": "OpenCode chats that load the new plugin. The text of an outdated old-style wake notice is also no longer saved to History as a user message.", "alternatives": "Leave the plugin alone. The newer message then still arrives, but its first turn fails and it is read about a minute later.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "Standing approval for bug fixes, given on 2026-12-26, before this change was found.", "verbatim": "i always approve bug fixes!"}}, {"target": "task-context.completion_criteria", "classification": "requirement-change", "before": "The next poll releases such a wake and picks newer mail, a late input of the old wake gets nothing and changes nothing, every other kind of held wake stays held, and the required checks pass.", "after": "The next poll releases such a wake and picks newer mail, a late input of the old wake gets nothing, changes nothing and does not interrupt the newer wake, every other kind of held wake stays held, and the required checks pass.", "reason": "The review found that the old input could stop the newer wake's first turn. It made the plugin fix the chat's project for the first time while the newer wake was waiting for its mail.", "impact": "OpenCode chats that load the new plugin. The text of an outdated old-style wake notice is also no longer saved to History as a user message.", "alternatives": "Leave the plugin alone. The newer message then still arrives, but its first turn fails and it is read about a minute later.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "Standing approval for bug fixes, given on 2026-12-26, before this change was found.", "verbatim": "i always approve bug fixes!"}}]

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:** High

**Complexity:** Simple

**Reason:**
The change is one condition in the service and one early return in the plugin, but it releases a wake without native proof that its input was handled.

**Discovery:**
Two database backups, three days apart, hold the same wake. It has no issue state, was never admitted and never claimed by the wake. Its message was read in an ordinary turn and expired weeks earlier. The plugin cannot prove what happened to the old input, so it holds the wake and polls every 2.5 s. While a wake is held, the chat is not woken for newer mail.

**Material assumptions:**
An empty `claim_attempts` means that the wake never claimed its delivery. That column is as old as the table, so it has no unknown values from an earlier version.

**Plan:**
In the writer's poll, release the wake when all of this holds: no issue state, not admitted, not terminal, never claimed by the wake, its delivery exists and is delivered, and its message has expired. The poll then picks the next mail as usual.

In the plugin's prompt hook, return for every valid wake notice, not only for the current one. An outdated notice then no longer fixes the chat's project or user, and is not saved as the user's text.

**Verification plan:**
- Release → a test builds such a wake and expects the next poll to pick newer mail with a new generation and input ID.
- Late input → the old input is refused for context, issue, admission and terminal, and the newer wake is unchanged.
- Successor → a new owner takes over the newer wake and receives its mail once.
- Real host → a stock OpenCode with a held legacy wake receives two newer messages. The old input arrives late, in three timings: while the newer wake's grant is on its way back, while its mail is on its way back, and while the model answers it. Each newer message wakes the chat once.
- Still held → the same test with unexpired mail, an admitted wake, a wake that claimed its mail, a granted wake, and a missing delivery.

**Plan review:**
Agent technical review: independent architect, review of the product change at `9c0da20e` against main `492349f5` on 2026-12-28. It recommends advancing only this narrow release, with the visible stale-input error tracked separately. The review then asked for the plugin change on 2026-12-28 and held the first version of the real-host test. The same reviewer then passed the plugin change and the second timing, run together with the read isolation change. They added a private case in which the newer wake used a tool before the old input ran. On 2026-12-28 the reviewer passed the corrected first and third timings at `a92fe29f` as well.

**Approvals:** Approved by user 2026-12-28: "i already gave you approval for eveyrthing needed for reliability fixes. no need to ask again and again"

This was the answer to the question whether to publish this fix, after which a valid stale wake notice no longer pins the project or appears as user text in Session History.

**Exceptions:** —

**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

Stock OpenCode 2.6.7. The old input arrives while:

| Timing | Result with both changes |
|---|---|
| The newer wake's grant is on its way back | Woken once, read once, first turn succeeds |
| The newer wake's mail is on its way back | Woken once, read once, first turn succeeds |
| The model answers the newer wake | Woken once, read once, first turn succeeds |

In each journey a second message then wakes the chat as well. The old input gets no mail.

Without the service change, newer mail was not picked in 40 s. With the service change but without the plugin change, the second timing fails: the newer wake ends without confirming its mail. The review saw that mail arrive after 65.8 s, on the second claim.

## Result review

Agent technical review: independent architect, technical PASS on 2026-12-28.
Reviewed revision: a92fe29f
Verification adequacy: The reviewer ran all three timings with stock OpenCode 2.6.7 and all passed, plus the private case in which the newer wake used a tool before the old input ran. The plugin tests passed apart from one check that only runs through npm. The hosted checks still have to run on the pull request.

## Remaining risk

This does not prove that the old input was never submitted. If OpenCode still holds it, it can start one turn without mail.

In one more timing the architect saw that old input end with a visible error in the chat. Main shows a similar error in the same order of events, and newer mail still arrived. That error is tracked separately and is not changed here.

OpenCode chats that are already open keep the old plugin until they load it again.
