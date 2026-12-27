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
Keep History and memory in the working project. Keep existing endpoints, mail, scoped listings, explicit close and native wake ownership. No second mailbox table, endpoint merge, recipient rewrite, timer, poll, extra request per tool call, or installed change.

**Completion criteria:**
From a free or occupied second project, exact mail and a reply each wake a Claude and a Codex session once and are acknowledged. Concurrent first turns from two projects create one mailbox. Other addresses and their mail do not change, and new mail to one is refused with the right address instead of being lost. Service, hooks and tools switch together.

**Requirement baseline:**
{"source":"roadmap/features/add-wake-first-relay-delivery.md#RW-043","outcome":"Every session has one Relay mailbox, wake target and sender address, whatever project it works in.","scope":"Relay storage and service, the Claude and Codex hooks, the shared MCP client and context, the Hermes profile namespace, focused tests, docs/agent-relay.md and this Work Record.","constraints":"Keep History and memory in the working project. Keep existing endpoints, mail, scoped listings, explicit close and native wake ownership. No second mailbox table, endpoint merge, recipient rewrite, timer, poll, extra request per tool call, or installed change.","completion_criteria":"From a free or occupied second project, exact mail and a reply each wake a Claude and a Codex session once and are acknowledged. Concurrent first turns from two projects create one mailbox. Other addresses and their mail do not change, and new mail to one is refused with the right address instead of being lost. Service, hooks and tools switch together."}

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
The owner asked to fix and merge RW-043 and directed that Relay session identity must not depend on the working project.

**Exceptions:** —

**State:** Draft
<!-- agent-workflow:end -->

## Exact plan

One rule for every integration: a session is found by who it is, not by where it
works. The service owns it. Hosts supply the runtime, the session id and their
native wake.

### Storage

- `relay_sessions` gets one nullable unique column, `mailbox_key`: runtime,
  session id and an optional namespace from the host. Existing rows stay as they
  are until their session takes a turn.
- One lookup replaces the project lookup for every current-session operation:
  turn, receive, name, send as sender, work references, close, health and
  pending mail. A bound session gets its bound row. Scoped listings keep the
  project filter.
- A registering turn binds once, in its existing write transaction:
  1. A bound row exists: use it, whatever project the turn names.
  2. The caller's saved endpoint is one of this session's rows: bind that row.
  3. The session has exactly one row: bind it.
  4. It has none: create it in the project of the turn, already bound.
  5. It has several and no evidence: do not bind. The row of the named project
     works as today. No further row is created.
- The unique key and the write transaction make concurrent first turns converge.
  Reads and claims never bind or create.
- A bound session never changes its mailbox's project.
- `runtime:session` as a recipient means the bound row. New mail to another row
  of a bound session answers 409 and names the mailbox, so it is not lost silently.

### Same session id in two profiles

- A host whose ids are unique only within a profile sends its own profile name as
  the namespace. Today that is Hermes, in its plugin and in its tool requests. The
  working folder and the shared hook state file are never used as proof of a profile.
- The existing key allows one row per project, runtime and session id. If that row
  belongs to another namespace, the turn answers 409 and changes nothing. A lookup
  without a namespace never returns a row that has one. The second session gets no
  mailbox in that project, but it can never read or send as the first.
- Two rows in one project would need a rebuild of the sessions table. That is left
  out, because it needs equal ids in two profiles of one project.
- Claude, Codex and OpenCode ids do not repeat between profiles, unless a user copies
  a session file to another profile. Both copies then share one mailbox. Within one
  project that is already so today.

### Callers

- Claude and Codex hooks send their working project and session id, plus the
  saved endpoint as evidence. They save the mailbox that the answer names and use
  its project for wake registration and acknowledgement. The saved-move, replay,
  bootstrap and queued-close code is deleted from both.
- MCP tools send the caller's own identity, as now. They need no local file and
  no new request fields. An explicit identity must still be the caller's own.
- The structural reference refresh after a turn uses the endpoint of that turn.
- Hermes sends its profile as the namespace. OpenCode needs no change.
- Native wake ownership, saved registrations and History scope stay as they are.

### Kept from the Claude-only draft

The exact endpoint check inside a write, used by the structural refresh. The rule
that an ending window closes only its own registration. The separately saved
working project. The refusal of a foreign explicit identity. The mailbox tests
and the native test, which main fails and the draft passes.

### Deleted from the draft

The tools' reading of hook state, the public expected-endpoint fields and the
finishing of saved moves.

### Decision for the review

What a turn of an explicitly closed session does. The documented rule is that a
later turn reactivates it. Recommended: keep that rule in any project, because
the session is plainly alive and would otherwise get no more wakes. Tools and
wake callbacks never reactivate.

### Switch

One coordinated switch, then open sessions of the affected hosts are reopened.
Unread mail in an additional address needs an explicit decision before it.

## Verification

- One contract test set, run for all four runtimes: free and occupied second
  project, concurrent first turns, one row, saved endpoint, several rows without
  evidence, closed, unreachable, restart, stale write, and a claim that must not
  create an address.
- The same session id in two Hermes profiles: two mailboxes in two projects. In one
  project the second is refused and the first is unchanged.
- The architect's two-runtime test, reversed: a stale tool call from the first project
  uses the one mailbox, creates nothing, and the return turn succeeds.
- Real Claude and Codex hooks and the real MCP tools over HTTP and SQLite: exact
  mail and a reply each wake once from the second project.
- A tool call before the first hook turn, and a session without hooks.
- Upgrade of an existing database, and reading it with the previous version.
- The turn stays one indexed lookup. The query plan is checked on a large table.
- One isolated native Claude run, and a Codex run where the host allows it.
- Hosted Linux and full non-slow tests.
