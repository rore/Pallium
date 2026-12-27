# RW-043: One Relay mailbox per session, whatever project it works in

Source: [Relay roadmap, RW-043](../../roadmap/features/add-wake-first-relay-delivery.md).

<!-- agent-workflow:start -->
**Outcome:**
Every session has one Relay mailbox, wake target and sender address, whatever project it works in.

**Target:**
The shared session lookup and binding in Relay storage, and the callers that move addresses today.

**Scope:**
Relay storage and service, the Claude and Codex hooks, the shared MCP client and context, the Hermes profile namespace, focused tests, docs/agent-relay.md and this Work Record.

**Constraints:**
Keep History and memory in the working project. Keep existing endpoints, mail, exact sends and replies, scoped listings, explicit close, the move request, saved-move recovery, hookless and configured scope, and native wake ownership. No second mailbox table, endpoint merge, recipient rewrite, timer, poll, extra request per tool call, or installed change.

**Completion criteria:**
From a free or occupied second project, exact mail and a reply each wake a Claude and a Codex session once and are acknowledged. Concurrent first turns from two projects create one mailbox. Other addresses and their mail do not change, and exact sends to them work as documented. Unclear ownership refuses before any write. Service, hooks and tools switch together.

**Requirement baseline:**
{"source":"roadmap/features/add-wake-first-relay-delivery.md#RW-043","outcome":"A running Claude session keeps its Relay mailbox, wakes and sender address when its working project changes.","scope":"Claude hooks, Claude MCP context and client, one shared endpoint check in Relay storage with its optional API fields, focused tests, docs/agent-relay.md and this Work Record.","constraints":"Keep History in the working project. Keep existing endpoints, mail, explicit close, saved-move recovery, hookless and configured scope, and other runtimes unchanged. No endpoint merge, swap, session-wide delivery, unreachable revival by a tool, or installed change.","completion_criteria":"From an occupied or free second project, exact mail to the mailbox and a reply to the session's own send each wake it once and are acknowledged. The other endpoint and its mail do not change. An uncertain or stale tool call refuses before any write. Until hooks, tools and service all support the behavior, today's behavior stays."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:add-wake-first-relay-delivery"}],"pull_requests":[]}

**Risk:** High

**Complexity:** Moderate

**Reason:**
The change decides which mailbox every session reads and sends from, and adds one column to the Relay database. A mistake can claim or send mail as another session.

**Discovery:**
Storage finds a session by project, runtime and session id, so a session in a second project gets a second address or a refused move. Messages, deliveries, names and work references already use the endpoint id. The turn makes its own lookup and insert, apart from the shared lookup that all other current-session operations use. Claude and Codex hooks each carry the same move code. OpenCode and Hermes never move. Session ids of Claude, Codex and OpenCode are unique without the project. A Hermes id is unique only within its profile.

**Material assumptions:**
The host supplies the runtime and session id of the caller. This is a single installation that switches in one step, so no mixed-version mode is built.

**Plan:**
See Exact plan below.

**Verification plan:**
See Verification below.

**Plan review:**
Pending. The owner asked for general Relay behavior instead of a Claude-only one. The Claude-only version is complete and held as a draft. The architect set the shared boundary that this plan follows.

**Approvals:**
The owner asked to fix and merge RW-043 and directed that Relay session identity must not depend on the working project. The architect relayed a later owner correction: this must be general Relay infrastructure, not something different per integration. The Requirement baseline above is the original one. See Changes from the baseline below.

**Exceptions:** —

**State:** Draft
<!-- agent-workflow:end -->

## Changes from the baseline

| Change | Basis |
|---|---|
| All integrations instead of Claude only | Owner correction, relayed by the architect |
| The service finds the mailbox, not the hooks | Same correction |
| A Claude or Codex session no longer starts a move when its project changes | Owner: session identity must not depend on the working project |

Everything else in the baseline stays, including exact sends, explicit close, the
move request, saved-move recovery, and hookless and configured scope.

## Exact plan

One rule for every integration: a session is found by who it is, not by where it
works. The service owns it. Hosts supply the identity and their native wake.

### Who the caller is

- Relay requests carry no login. The service listens locally and trusts what the
  local integration sends. This plan does not change that and does not claim more.
- One optional request field, `session_namespace`, marks an identity that the host
  itself supplied. Hooks and plugins set it. Tools set it only when the identity comes
  from the host, never from a tool argument. It is empty for hosts whose ids do not
  repeat, and the profile name for Hermes.
- A request without the field behaves exactly as today, by project. That covers
  hookless use, configured scope, the dashboard and any id a model passes in.
- The working folder and the shared hook state file never prove an identity.

### Storage

- `relay_sessions` gets one nullable unique column, `mailbox_key`: runtime,
  namespace and session id. Rows stay as they are until their session takes a turn.
- With the field present, every current-session operation finds the row by that key.
  This includes the turn's own lookup and insert.
- A registering turn binds once, in its existing write transaction:
  1. A bound row exists: use it, whatever project the turn names.
  2. The caller's saved endpoint and generation match one of its rows: bind that row.
  3. The session has exactly one row: bind it.
  4. It has none: create it in the project of the turn, already bound.
  5. Anything else is unclear: answer 409 and change nothing. No fallback to the row
     of the named project.
- The unique key and the write transaction make concurrent first turns converge.
- Reads, claims and wakes never bind, create or reopen.

### Two profiles with the same session id

The existing key allows one row per project, runtime and session id. If that row
belongs to another namespace, the turn answers 409 and changes nothing. So the two
sessions are never mixed, but the second has no mailbox in that project. Two rows
there would need a rebuild of the sessions table, which is left out. In two projects
the two sessions have two mailboxes.

### Sends, moves and close

- An exact send or reply to any endpoint works as documented, also to an additional
  address of a bound session. The answer gets one extra field that names the session's
  current mailbox. Nothing is redirected or rewritten.
- Mail in an additional address stays there. A bound session does not read it. New
  additional addresses no longer appear, so this concerns only sessions that have
  one today.
- The move request keeps its exact endpoint and generation check. Binding follows the
  identity, so a moved mailbox stays bound. Hooks finish a move that was saved before
  the switch, once and exactly. They start no new ones.
- Explicit close closes the bound mailbox. A project change, read, tool call or wake
  never reopens it. The documented reopening by a later registering turn stays the
  only way, and it reopens the same mailbox.

### Callers

- Claude and Codex hooks send their identity, working project and saved endpoint. They
  save the mailbox that the answer names, and use its project for wake registration
  and acknowledgement.
- The structural reference refresh after a turn uses the endpoint of that turn.
- OpenCode and Hermes add the field. Native wake ownership, saved registrations and
  History scope stay as they are.

### Kept and dropped from the Claude-only draft

Kept: the exact endpoint check inside a write, used by the structural refresh; an
ending window closes only its own registration; the separately saved working project;
the refusal of a foreign explicit identity; saved-move recovery; the mailbox tests and
the native test, which main fails and the draft passes.

Dropped: the tools' reading of hook state and the public expected-endpoint fields.

### Open for the review

1. A session with several rows and no saved endpoint is refused until someone chooses.
   On the one installation today that can affect up to ten long-unused sessions.
   Proposed exception: when exactly one row is not closed, that row counts as clear.
   The rest use the existing endpoint repair.
2. Whether the missing mailbox for equal ids in one project is acceptable.

Unread mail in an additional address is a decision for the switch, not for the merge.

## Verification

- One contract test set, run for all four runtimes: free and occupied second
  project, concurrent first turns, one row, saved endpoint, several rows without
  evidence (refused, nothing changed), closed, unreachable, restart, stale write, and a claim that must not
  create an address.
- The same session id in two Hermes profiles: two mailboxes in two projects. In one
  project the second is refused and the first is unchanged.
- The architect's two-runtime test, reversed: a stale tool call from the first project
  uses the one mailbox, creates nothing, and the return turn succeeds.
- Real Claude and Codex hooks and the real MCP tools over HTTP and SQLite: exact
  mail and a reply each wake once from the second project.
- A tool call before the first hook turn. A session without hooks, a configured scope
  and a model-supplied id: exactly as today.
- Exact send and reply to an additional address: accepted, not redirected.
- A move saved before the switch, and a move request on a bound mailbox.
- Upgrade of an existing database, and reading it with the previous version.
- The turn stays one indexed lookup. The query plan is checked on a large table.
- One isolated native Claude run, and a Codex run where the host allows it.
- Hosted Linux and full non-slow tests.
