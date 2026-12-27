# RW-043: One Relay mailbox per session, whatever project it works in

Source: [Relay roadmap, RW-043](../../roadmap/features/add-wake-first-relay-delivery.md).

<!-- agent-workflow:start -->
**Outcome:**
A session of any integration keeps its Relay mailbox, wakes and sender address when its working project changes.

**Target:**
The shared session lookup and binding in Relay storage, and the callers that move addresses today.

**Scope:**
Relay storage and service, one shared host-supplied session identity, the Claude and Codex hooks, wake callbacks and MCP tools, the Hermes profile identity, focused tests, docs/agent-relay.md and this Work Record.

**Constraints:**
Keep History in the working project. Keep existing endpoints, mail, exact sends and replies, explicit close, the move request, saved-move recovery, hookless and configured scope unchanged. Two profiles with the same session id keep separate mailboxes and wakes. No endpoint merge, swap, session-wide delivery, unreachable revival by a tool, or installed change.

**Completion criteria:**
From an occupied or free second project, exact mail to the mailbox and a reply to the session's own send each wake a Claude and a Codex session once and are acknowledged. The other endpoint and its mail do not change. An uncertain or stale call refuses before any write. Until hooks, tools and service all support the behavior, today's behavior stays.

**Requirement baseline:**
{"source":"roadmap/features/add-wake-first-relay-delivery.md#RW-043","outcome":"A running Claude session keeps its Relay mailbox, wakes and sender address when its working project changes.","scope":"Claude hooks, Claude MCP context and client, one shared endpoint check in Relay storage with its optional API fields, focused tests, docs/agent-relay.md and this Work Record.","constraints":"Keep History in the working project. Keep existing endpoints, mail, explicit close, saved-move recovery, hookless and configured scope, and other runtimes unchanged. No endpoint merge, swap, session-wide delivery, unreachable revival by a tool, or installed change.","completion_criteria":"From an occupied or free second project, exact mail to the mailbox and a reply to the session's own send each wake it once and are acknowledged. The other endpoint and its mail do not change. An uncertain or stale tool call refuses before any write. Until hooks, tools and service all support the behavior, today's behavior stays."}

**Behavior changes:**
[{"target": "task-context.outcome", "classification": "requirement-change", "before": "A running Claude session keeps its Relay mailbox, wakes and sender address when its working project changes.", "after": "A session of any integration keeps its Relay mailbox, wakes and sender address when its working project changes.", "reason": "The same split was reproduced with Codex, and the owner asked for general Relay behavior.", "impact": "All integrations use one rule in the service.", "alternatives": "Keep the rule Claude-only, which the owner rejected.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "Task owner's answer to the manager on the presented plan, relayed 2026-12-27T16:53:57Z. The owner also approved the shared approach (\"i approve going to a generic approacg\", relayed 2026-12-27T16:51:43Z).", "verbatim": "i approve, let's make sure we don't screw up any relay or wake reliability"}}, {"target": "task-context.scope", "classification": "requirement-change", "before": "Claude hooks, Claude MCP context and client, one shared endpoint check in Relay storage with its optional API fields, focused tests, docs/agent-relay.md and this Work Record.", "after": "Relay storage and service, one shared host-supplied session identity, the Claude and Codex hooks, wake callbacks and MCP tools, the Hermes profile identity, focused tests, docs/agent-relay.md and this Work Record.", "reason": "The rule moves from the Claude hooks into the shared service.", "impact": "Relay storage, the Codex hooks and the Hermes profile identity change too.", "alternatives": "Repeat the rule in each integration, which the owner rejected.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "Task owner's answer to the manager on the presented plan, relayed 2026-12-27T16:53:57Z. The owner also approved the shared approach (\"i approve going to a generic approacg\", relayed 2026-12-27T16:51:43Z).", "verbatim": "i approve, let's make sure we don't screw up any relay or wake reliability"}}, {"target": "task-context.constraints", "classification": "requirement-change", "before": "Keep History in the working project. Keep existing endpoints, mail, explicit close, saved-move recovery, hookless and configured scope, and other runtimes unchanged. No endpoint merge, swap, session-wide delivery, unreachable revival by a tool, or installed change.", "after": "Keep History in the working project. Keep existing endpoints, mail, exact sends and replies, explicit close, the move request, saved-move recovery, hookless and configured scope unchanged. Two profiles with the same session id keep separate mailboxes and wakes. No endpoint merge, swap, session-wide delivery, unreachable revival by a tool, or installed change.", "reason": "Other runtimes can no longer stay unchanged. Equal ids in two profiles must stay apart.", "impact": "Adds profile separation and drops only the promise that other runtimes stay unchanged.", "alternatives": "Refuse the second profile, which leaves a real session without a mailbox.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "Task owner's answer to the manager on the presented plan, relayed 2026-12-27T16:53:57Z. The owner also approved the shared approach (\"i approve going to a generic approacg\", relayed 2026-12-27T16:51:43Z).", "verbatim": "i approve, let's make sure we don't screw up any relay or wake reliability"}}, {"target": "task-context.completion_criteria", "classification": "requirement-change", "before": "From an occupied or free second project, exact mail to the mailbox and a reply to the session's own send each wake it once and are acknowledged. The other endpoint and its mail do not change. An uncertain or stale tool call refuses before any write. Until hooks, tools and service all support the behavior, today's behavior stays.", "after": "From an occupied or free second project, exact mail to the mailbox and a reply to the session's own send each wake a Claude and a Codex session once and are acknowledged. The other endpoint and its mail do not change. An uncertain or stale call refuses before any write. Until hooks, tools and service all support the behavior, today's behavior stays.", "reason": "The same result must hold for Codex.", "impact": "Adds Codex to the acceptance and covers every uncertain call, not only tools.", "alternatives": "Accept with Claude evidence only.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "Task owner's answer to the manager on the presented plan, relayed 2026-12-27T16:53:57Z. The owner also approved the shared approach (\"i approve going to a generic approacg\", relayed 2026-12-27T16:51:43Z).", "verbatim": "i approve, let's make sure we don't screw up any relay or wake reliability"}}, {"target": "repository-contract", "path": "tests/behavior_contracts/test_codex_busy_wake.py", "classification": "equivalent", "before": "The session under test is registered by a request that names no host profile, while its hook runs the real turn.", "after": "The session under test is registered with the profile that the real hook names, so the same hook finds the same address.", "reason": "Hooks now name their profile, and an address without one is refused until it is listed. Only the setup changes. Every wake assertion, the timing and the real hook stay as they are. The refused case is tested outside this file."}]

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:add-wake-first-relay-delivery"}],"pull_requests":[]}

**Risk:** High

**Complexity:** Moderate

**Reason:**
The change decides which mailbox every session reads and sends from, and adds one column to the Relay database. A mistake can claim or send mail as another session.

**Discovery:**
The same split was reproduced with Claude and Codex on main. Storage finds a session by project, runtime and session id, so a session in a second project gets a second address or a refused move. Messages, deliveries, names and work references already use the endpoint id. The turn makes its own lookup and insert, apart from the shared lookup that all other current-session operations use. Claude and Codex hooks each carry the same move code. OpenCode and Hermes never move. A session id can repeat in another profile: Claude accepts a chosen id, and a Hermes id is unique only within its profile.

**Material assumptions:**
The host supplies the runtime and session id of the caller. This is a single installation that switches in one step, so no mixed-version mode is built.

**Plan:**
See Exact plan below.

**Verification plan:**
One mailbox with its wakes and mail in every project → the tests listed under Evidence, one native Claude run, and pull request job `test`. Details are in Verification below.

**Plan review:**
Agent technical review: architect, conditional GO for isolated work on revisions 267e0368 (2026-12-27T16:46:10Z) and ac33341c (2026-12-27T16:47:27Z), and acceptance of the list rule in 79048c97 (2026-12-27T16:52:03Z). This revision records those corrections and the manager's. The architect accepted the exact setup edit in tests/behavior_contracts/test_codex_busy_wake.py as an equivalent repository-contract change (2026-12-27).

**Approvals:**
Approved by user 2026-12-27T16:53:57Z: "i approve, let's make sure we don't screw up any relay or wake reliability" and "the point is simplification and reliability". The manager relayed this answer to the plan, including the refusal of unlisted sessions from before the switch. It covers isolated work only, no release or live change.

**Exceptions:** —

**State:** Ready for review
<!-- agent-workflow:end -->

## Exact plan

One rule for every integration: a session is found by who it is, not by where it
works. The service owns it. Hosts supply the identity and their native wake.

### Identity

- The identity is runtime, profile and session id. The request field is
  `session_namespace`, an opaque hash of the host's own profile.

| Host | Profile comes from |
|---|---|
| Claude | The configuration folder of the running process, in hooks and tools |
| Codex | `CODEX_HOME` of the running process. Setup passes it on to the tool server |
| Hermes | The profile name from the plugin host, also in its tool requests |

- It never comes from a tool argument, the working folder or the shared hook state file.
- The field carries the identity but does not authenticate it. The Relay service has
  no caller login and listens locally. It trusts this field as it trusts the runtime
  and session id today.
- A managed caller that cannot name its profile is refused. It never falls back to a
  request without the field.
- A request without the field works as today on unbound rows. It never returns or
  changes a bound row by raw id. Exact endpoint requests keep working.

### Storage

- `relay_sessions` gets one nullable column, `session_namespace`. A row with a value
  is bound.
- Bound rows are unique by runtime, namespace and session id. Unbound rows keep the
  present uniqueness by project, runtime and session id. Both are partial indexes.
- SQLite cannot drop the present table constraint, so the table is rebuilt once, in
  one transaction under the existing schema lock. Ids and all rows are copied and
  counted before the swap. A failure leaves the old table.
- Going back to an older version is not claimed. The switch takes a backup first.
- With the field present, every current-session operation finds the row by identity.
  This includes the turn's own lookup and insert.

### Binding

A verified registering turn binds once, in its write transaction:

1. A bound row exists: use it, whatever project the turn names.
2. An unbound row of this runtime and session id exists, one or more: answer 409 and say what to do.
3. Otherwise create it in the project of the turn, already bound. Rows bound to other
   profiles do not matter and do not change.

A request without the field never creates a row for a session id that has a bound row,
so an old client cannot recreate a listed mailbox.

A 409 changes nothing and claims nothing. The unique index makes concurrent first
turns converge.

No request ever takes over an old row. The saved hook state is shared by all profiles,
so an endpoint in it does not prove the profile. Old rows get their profile once, at the
switch, from an approved list of exact endpoints and generations. An entry needs evidence
from the host's own session store that the session belongs to that one profile. The
service writes the profile only when endpoint, generation, runtime and session id
still match and no other row has that identity, in one transaction, all entries or none.
Repeating the same list changes nothing. State, name and mail stay as they are.

Before the switch, active sessions and sessions with waiting mail that would be refused
are identified. The switch waits until they are resolved. A session found later uses the
same step with one entry. Its next turn then enrolls it, and unexpired mail is delivered.

Keeping today's behavior for old sessions that are not on the list was considered and
rejected. A session of another profile with the same id could then claim and acknowledge
mail meant for the first.

### Which requests may do what

| Request | Creates | Reopens a closed mailbox | Claims mail |
|---|---|---|---|
| New verified host turn | Yes | Yes, its own. A released name stays released | Yes |
| Managed tool receive | No | No | Yes |
| Wake, claim, Stop, stale or repeated event | No | No | As today |
| Intentional hookless registration, without the field | As today | As today | As today |

### Wakes and callbacks

- The answer of a turn names the resolved endpoint, project and generation. Service
  callbacks use those, not the project in the request. This covers the Codex
  reservation lookup and the Claude busy mark.
- Hooks save the resolved mailbox and use its project for registration and acknowledgement.
- The Claude wake registry and the hook state keep two profiles with one id apart, so
  neither can take, overwrite or evict the other's wake.
- Existing wake fences and scoped listings stay.

### OpenCode

OpenCode stays on its current path in this first slice, to protect existing sessions.
Sending the field now would need about 400 recent sessions on the present installation
to be on the list first. OpenCode saves the working project of a session, which mostly
hides the defect. The saved value can expire or be missing. The session can then take
another project and get another address.

Before it sends the field, plugin and tools switch together, with the same service rule
and the same list. A lost saved project and a restart in another project are tested
first. The native location is no proof of a profile. The outcome for all integrations
is complete only after that step.

### Moves, sends and close

- The move request and its exact checks stay. A moved mailbox stays bound.
- Hooks finish a move that was saved before the switch, once, checked against the
  committed state. A project change starts no new move.
- Exact sends and replies to any endpoint work as documented. No response field is added.
- Mail in an additional address stays there. It is a decision for the switch.

### Reused from the Claude-only draft

The exact endpoint check inside a write, the reference refresh on the endpoint of the
turn, the rule that an ending window closes only its own registration, the separately
saved working project, and the mailbox and native tests. They are evidence for the
draft only and run again on this design. The tools' reading of hook state is dropped.

## Verification

- One contract test set for the service with every runtime name: free and occupied
  second project, concurrent first turns, one or more old rows (refused, nothing changed), closed, unreachable, restart, and a claim that must not create.
- The same id in two profiles, in one project and in two: separate mailboxes, claims
  and wakes. A request without a profile returns neither.
- Closed mailbox: a new host turn reopens it from another project. A managed receive,
  a wake, Stop and a repeated event do not.
- The architect's two-runtime test, reversed: a stale tool call from the first project
  uses the one mailbox, creates nothing, and the return turn succeeds.
- Real Claude and Codex hooks and the real tools over HTTP and SQLite, mailbox in one
  project and work in another: exact mail and a reply each wake once.
- Exact send and reply to an additional address, a move saved before the switch, and a
  move request on a bound mailbox.
- Hookless use, configured scope and the existing OpenCode tests: unchanged.
- A new profile next to a row bound to another profile gets its own row. An old client
  without the field cannot recreate a listed mailbox. Neither changes the other row.
- The list of old rows: exact match, one stale entry (nothing written), a repeated run.
- A refused old session, listed later: its waiting mail and a new message each arrive once.
- Table rebuild on a copy with many rows, a failure in the middle, and a second start.
- The turn stays one indexed lookup, checked on a large table.
- One isolated native Claude run, and a Codex run where the host allows it.
- Hosted Linux and full non-slow tests: pull request job `test`. It also runs the unchanged
  assertions of tests/behavior_contracts/test_codex_busy_wake.py.

## Implementation

- Hooks send one plain turn request and save the mailbox that the answer names. The
  move, replay and pending-close code in both hook files is gone.
- The profile's own state folder is used. From the state file of earlier versions, only
  the working project and a saved move are read.
- Saved move: after the turn is answered, the saved move is compared with the committed
  mailbox. Still at the source: that exact move is asked for once. Already at the
  destination: only the new state is saved. Any other mailbox: the saved move is dropped.
  A refusal drops it and the mailbox stays. An unclear answer keeps it for the next turn.
- An address book lookup by session id without a profile lists every matching address in
  that project. It is read only and lets another session find the right address.
- When the working project cannot be saved, the turn still uses the current project.
- When the mailbox cannot be saved, the running hook uses the one it was just given. The
  native run showed that a failed save would otherwise cost the session its wakes. The
  folder of a profile has a short name, because Windows limits the length of a path.
- The Codex fault observer script follows the renamed state writer.
- The first result review found four gaps between this plan and the code. All four are
  closed: a move request with a profile uses only the mailbox of that profile, also in the
  same project; a wake notice that arrives after a close no longer reopens the mailbox;
  send and name are refused unless they come from the calling session itself; and an
  entry that is already in place is checked for its generation like any other.
- A turn that only reads mail updates the last-seen time of an active mailbox. Otherwise a
  session that works on wakes alone would look inactive after a day. It revives neither a
  closed nor an unreachable mailbox. For an unreachable one, only the registration of the
  window itself, or a new host turn, shows that it can be reached again.
- The review of the pull request found gaps that are closed too. The wake record moves with
  its mailbox as one valid row. It keeps a wake that is still on its way and the enrollment
  of the window. A tool that reads mail no longer marks a waiting window as busy: without a
  later Stop, that window would get no more wakes. The Codex setup accepts a Relay profile
  that lists its own environment names.
- Each hook is a process of its own. When no state could be saved, or it cannot be read, a
  hook that reads no mail asks the service for the mailbox of its own profile. This covers
  the end of a turn on an API error and the end of the session. It is one bounded read, and
  only when nothing usable is saved. A state file that cannot be inspected no longer stops
  a hook.
- A turn's answer does not replace a newer mailbox of the same address that was saved while
  the request was open. If the newer one was already saved when the request started, the
  answer is right: the service was restored to an earlier state.
- A Claude tool that reads mail does not mark its window busy. If the prompt hook could
  neither save nor report the start of a turn, one early, empty wake is possible. Marking it
  busy would cost wakes when a background task reads mail after the turn ended.
- Tests that needed a second confirmation while a move was waiting are gone with that
  mechanism. On main without a waiting move, 26 of those 65 cases already behave
  differently, so they did not describe a general rule.
- The dashboard still groups addresses by runtime and session id. Two profiles with one
  id appear there as one group. It is a read-only list.

## Evidence

| Criterion | Test |
|---|---|
| One mailbox from a free or occupied second project, all runtimes | tests/test_relay_session_identity.py, tests/test_claude_relay_mailbox.py |
| Real hooks and real tools, Claude and Codex, stale tool call included | `test_the_real_hook_and_tools_share_the_mailbox_from_another_project` |
| Codex wakes while working elsewhere, idle and not loaded, two messages (real hook, simulated desktop connection) | `test_each_native_wake_reaches_a_session_that_works_in_another_project` |
| Unlisted old session: 409, mail pending with 0 attempts, then listed: pickup and wake | `test_a_session_left_off_the_list_keeps_its_mail_and_works_once_it_is_added` |
| A wake already sent before the list was applied | `test_a_wake_sent_before_the_binding_is_settled_after_it` |
| Two profiles with one session id | `test_two_profiles_with_one_session_id_stay_apart`, `test_two_profiles_with_one_session_id_wake_apart` |
| List: all or nothing, repeated, stale, conflicting | `test_a_list_is_written_whole_or_not_at_all` |
| Saved move, both interruption points, stale and occupied | tests/test_claude_wake_saved_move.py |
| Only the mailbox of the profile moves, same project included | `test_an_unlisted_address_is_never_moved_or_read_by_a_profile` |
| A late wake leaves a closed mailbox closed, a typed prompt reopens it | `test_a_wake_that_arrives_after_the_close_leaves_the_mailbox_closed`, `test_a_real_wake_that_arrives_after_the_close_leaves_the_mailbox_closed`, `test_a_codex_wake_that_arrives_after_the_close_leaves_the_mailbox_closed` |
| Tools send and name only as their own session, Claude and Codex | `test_a_managed_tool_sends_and_names_only_as_its_own_session` |
| Reading mail keeps an active mailbox recent and revives no other | `test_a_turn_that_only_reads_keeps_an_active_mailbox_recent_and_revives_no_other`, `test_a_tool_never_revives_an_unreachable_mailbox_but_its_own_window_does` |
| A move, also away and back, keeps a wake on its way and the enrollment | `test_a_wake_still_on_its_way_follows_the_mailbox`, `test_a_wake_sent_before_a_move_settles_and_the_next_message_wakes`, `test_an_enrolled_window_stays_enrolled_when_its_mailbox_moves` |
| A failed second write leaves records that load | `test_a_failed_second_write_leaves_wake_records_that_still_load` |
| Reading mail through a tool leaves a waiting window wakeable | `test_a_tool_that_reads_mail_leaves_a_waiting_window_wakeable` |
| Codex Relay profile with its own environment names | `test_codex_relay_profile_with_its_own_environment_names_gets_the_needed_ones` |
| Wakes when no state can be saved, each hook as a fresh process | `test_a_session_whose_state_cannot_be_saved_still_wakes`, `test_hooks_without_a_turn_find_a_mailbox_that_could_not_be_saved` |
| A late answer, or a restored service | `test_late_answers_from_before_a_move_do_not_cost_the_next_wake`, `test_a_late_answer_keeps_the_mailbox_saved_since_and_a_restored_service_is_believed` |
| State that cannot be read or inspected | `test_with_unreadable_state_the_service_names_the_mailbox_and_the_confirmation_settles`, `test_state_that_cannot_be_inspected_stops_no_hook_and_imports_nothing` |
| Table rebuild, failure in the middle, one index row per lookup | tests/test_relay_session_identity.py |

Native Claude 2.1.358 with the real hooks, mod and tools on an isolated service and a
fixture model, passed: an old session with two addresses was refused with its mail
untouched; after the list was applied it read the waiting message once. Working in the
other project, it was then woken by an exact message, by a reply to its own message, and
by a message after a restart. Each took one wake and one delivery attempt. The other
address and its mail did not change, and History has both projects.

Known failure on unchanged main too, on the Windows development machine only:
`test_capacity_limiter_reserves_released_token_for_waiting_borrower`.

Also on unchanged main: the two prompt cases of
`test_codex_hook_subprocess_preserves_scope_across_startup_delay` sometimes pass their
8 second limit on Windows. The hook prints its answer in time, after about 6.1 seconds.
Its process then sometimes ends late while a request is still held open. Unchanged main
did this in 11 of 40 runs, several at a time. It is a separate defect and is not changed here.

Slow tests, which pull request jobs do not run: the setup of the Relay load tests and of one
Hermes identity test did not name a profile, and does now. The two load tests with 50
simultaneous callers exceed their limits on the development machine: 9 of 12 runs here and
8 of 12 on unchanged main.

Not run on the development machine: `tests/test_hermes_terminal_screen.py`, which this
change does not touch and which needs a package that is not installed there.

Not run: a native Codex client. Its wakes are tested with the real hook and a fixture
desktop connection.

## Result review

Agent technical review: Independent architect, RW-043 result review of the candidate and its corrected revisions on 2026-12-27, with targeted reviews of the changes made after the pull request opened.
Reviewed revision: b01f1146623bb20838895d758175017040377959
Verification adequacy: The first review found four gaps and the second one more. The pull request's automated reviews found ten, and the targeted reviews two more: a wake on its way when the mailbox moved away and back, and a second late answer. All are corrected. One further finding needs no change: its cost is one empty wake, reproduced by the architect. The architect's 15 independent checks passed before the pull request and 13 of 13 pass on the reviewed revision, with the real hook code. The native Claude run is reported by the developer. Linux and the full suite remain for hosted CI. No installation was changed.

## Handoff

Hosted tests and the switch of an installation are open. The switch needs its own approval, the checked list, a backup, and no unresolved active
session or waiting message. See the
[operations guide](../../docs/context/operations.md#record-the-profile-of-older-relay-addresses).
