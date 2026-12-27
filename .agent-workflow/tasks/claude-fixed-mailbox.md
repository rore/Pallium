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
[{"target": "task-context.outcome", "classification": "requirement-change", "before": "A running Claude session keeps its Relay mailbox, wakes and sender address when its working project changes.", "after": "A session of any integration keeps its Relay mailbox, wakes and sender address when its working project changes.", "reason": "The same split was reproduced with Codex, and the owner asked for general Relay behavior.", "impact": "All integrations use one rule in the service.", "alternatives": "Keep the rule Claude-only, which the owner rejected.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "Task owner's message, 2026-12-27T13:57:20.508Z. The architect relayed a later owner message that names all integrations: \"this should be a general relay infrastructure, we shouldn't have something different per integration\".", "verbatim": "i don't get the problem. a session is a session, why do we care what repo it is on?"}}, {"target": "task-context.scope", "classification": "requirement-change", "before": "Claude hooks, Claude MCP context and client, one shared endpoint check in Relay storage with its optional API fields, focused tests, docs/agent-relay.md and this Work Record.", "after": "Relay storage and service, one shared host-supplied session identity, the Claude and Codex hooks, wake callbacks and MCP tools, the Hermes profile identity, focused tests, docs/agent-relay.md and this Work Record.", "reason": "The rule moves from the Claude hooks into the shared service.", "impact": "Relay storage, the Codex hooks and the Hermes profile identity change too.", "alternatives": "Repeat the rule in each integration, which the owner rejected.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "Task owner's message, 2026-12-27T13:57:20.508Z. The architect relayed a later owner message that names all integrations: \"this should be a general relay infrastructure, we shouldn't have something different per integration\".", "verbatim": "i don't get the problem. a session is a session, why do we care what repo it is on?"}}, {"target": "task-context.constraints", "classification": "requirement-change", "before": "Keep History in the working project. Keep existing endpoints, mail, explicit close, saved-move recovery, hookless and configured scope, and other runtimes unchanged. No endpoint merge, swap, session-wide delivery, unreachable revival by a tool, or installed change.", "after": "Keep History in the working project. Keep existing endpoints, mail, exact sends and replies, explicit close, the move request, saved-move recovery, hookless and configured scope unchanged. Two profiles with the same session id keep separate mailboxes and wakes. No endpoint merge, swap, session-wide delivery, unreachable revival by a tool, or installed change.", "reason": "Other runtimes can no longer stay unchanged. Equal ids in two profiles must stay apart.", "impact": "Adds profile separation and drops only the promise that other runtimes stay unchanged.", "alternatives": "Refuse the second profile, which leaves a real session without a mailbox.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "Task owner's message, 2026-12-27T13:57:20.508Z. The architect relayed a later owner message that names all integrations: \"this should be a general relay infrastructure, we shouldn't have something different per integration\".", "verbatim": "i don't get the problem. a session is a session, why do we care what repo it is on?"}}, {"target": "task-context.completion_criteria", "classification": "requirement-change", "before": "From an occupied or free second project, exact mail to the mailbox and a reply to the session's own send each wake it once and are acknowledged. The other endpoint and its mail do not change. An uncertain or stale tool call refuses before any write. Until hooks, tools and service all support the behavior, today's behavior stays.", "after": "From an occupied or free second project, exact mail to the mailbox and a reply to the session's own send each wake a Claude and a Codex session once and are acknowledged. The other endpoint and its mail do not change. An uncertain or stale call refuses before any write. Until hooks, tools and service all support the behavior, today's behavior stays.", "reason": "The same result must hold for Codex.", "impact": "Adds Codex to the acceptance and covers every uncertain call, not only tools.", "alternatives": "Accept with Claude evidence only.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "Task owner's message, 2026-12-27T13:57:20.508Z. The architect relayed a later owner message that names all integrations: \"this should be a general relay infrastructure, we shouldn't have something different per integration\".", "verbatim": "i don't get the problem. a session is a session, why do we care what repo it is on?"}}]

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
See Verification below.

**Plan review:**
Agent technical review: architect, conditional GO for isolated work on revisions 267e0368 (2026-12-27T16:46:10Z) and ac33341c (2026-12-27T16:47:27Z), and acceptance of the list rule in 79048c97 (2026-12-27T16:52:03Z). This revision records those corrections and the manager's.

**Approvals:**
The owner directed that Relay session identity must not depend on the working project, and stated on 2026-12-26: "i already approved all that is needed for fixing problems!!!" The Behavior changes name the exact owner words. No approval covers a weaker requirement, a release or a live change. The owner then approved the shared approach, relayed by the manager on 2026-12-27T16:51:43Z: "i approve going to a generic approacg". Still pending with the owner: refusing sessions from before the switch until they are on the list.

**Exceptions:** —

**State:** Draft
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
- Hosted Linux and full non-slow tests.
