# Release expired OpenCode wakes from before the issue grant

<!-- agent-workflow:start -->
**Outcome:**
An OpenCode chat is no longer kept from new wakes by an old wake whose mail was read in an ordinary turn and has expired.

**Target:**
OpenCode wake rows whose `issued` value is NULL because they are older than that column.

**Scope:**
The poll operation of relay_opencode_wake in storage/sqlite_relay.py, its tests in tests/test_opencode_relay_wake_e2e.py, a real OpenCode journey in tests/test_opencode_issue_native_e2e.py, and this Work Record.

**Constraints:**
Only wakes with no recorded issue state are affected. Wakes that were granted, admitted or claimed by the wake itself, wakes with unexpired mail and wakes whose delivery is missing stay held as before. No plugin, schema or wire change, and no edit of live data.

**Completion criteria:**
The next poll releases such a wake and picks newer mail, a late input of the old wake gets nothing and changes nothing, every other kind of held wake stays held, and the required checks pass.

**Requirement baseline:**
{"source": "roadmap/features/harden-relay-wake-reliability.md", "outcome": "An OpenCode chat is no longer kept from new wakes by an old wake whose mail was read in an ordinary turn and has expired.", "scope": "The poll operation of relay_opencode_wake in storage/sqlite_relay.py, its tests in tests/test_opencode_relay_wake_e2e.py, and this Work Record.", "constraints": "Only wakes with no recorded issue state are affected. Wakes that were granted, admitted or claimed by the wake itself, wakes with unexpired mail and wakes whose delivery is missing stay held as before. No plugin, schema or wire change, and no edit of live data.", "completion_criteria": "The next poll releases such a wake and picks newer mail, a late input of the old wake gets nothing and changes nothing, every other kind of held wake stays held, and the required checks pass."}

**Behavior changes:**
[{"target": "task-context.scope", "classification": "coverage-only", "before": "The poll operation of relay_opencode_wake in storage/sqlite_relay.py, its tests in tests/test_opencode_relay_wake_e2e.py, and this Work Record.", "after": "The poll operation of relay_opencode_wake in storage/sqlite_relay.py, its tests in tests/test_opencode_relay_wake_e2e.py, a real OpenCode journey in tests/test_opencode_issue_native_e2e.py, and this Work Record.", "reason": "Adds a regression test with a real OpenCode host. The product change and its limits stay the same."}]

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:** Elevated

**Complexity:** Simple

**Reason:**
The change is one condition, but it releases a wake without native proof that its input was handled.

**Discovery:**
Two database backups, three days apart, hold the same wake. It has no issue state, was never admitted and never claimed by the wake. Its message was read in an ordinary turn and expired weeks earlier. The plugin cannot prove what happened to the old input, so it holds the wake and polls every 2.5 s. While a wake is held, the chat is not woken for newer mail.

**Material assumptions:**
An empty `claim_attempts` means that the wake never claimed its delivery. That column is as old as the table, so it has no unknown values from an earlier version.

**Plan:**
In the writer's poll, release the wake when all of this holds: no issue state, not admitted, not terminal, never claimed by the wake, its delivery exists and is delivered, and its message has expired. The poll then picks the next mail as usual.

**Verification plan:**
- Release → a test builds such a wake and expects the next poll to pick newer mail with a new generation and input ID.
- Late input → the old input is refused for context, issue, admission and terminal, and the newer wake is unchanged.
- Successor → a new owner takes over the newer wake and receives its mail once.
- Real host → a stock OpenCode with a held legacy wake receives two newer messages. The old input arrives late, once after the newer mail was picked and once while that wake runs. Each newer message wakes the chat once.
- Still held → the same test with unexpired mail, an admitted wake, a wake that claimed its mail, a granted wake, and a missing delivery.

**Plan review:**
Agent technical review: independent architect, review of the product change at `9c0da20e` against main `492349f5` on 2026-12-28. It recommends advancing only this narrow release, with the visible stale-input error tracked separately. The added real-host test still needs review.

**Approvals:**
No High-risk approval required.

**Exceptions:** —

**State:** Blocked
<!-- agent-workflow:end -->

## Evidence

| Check with stock OpenCode 2.6.7 | Without the change | With the change |
|---|---|---|
| Newer mail reaches the chat, old input arrives after it was picked | Never picked in 40 s | Woken once, read once |
| Same, old input arrives while the newer wake runs | Not run | Woken once, read once |

In both journeys a second message then wakes the chat as well. The old input gets no mail.

## Remaining risk

This does not prove that the old input was never submitted. If OpenCode still holds it, it can start one turn without mail.

In one more timing the architect saw that old input end with a visible error in the chat. Main shows a similar error in the same order of events, and newer mail still arrived. That error is tracked separately and is not changed here.
