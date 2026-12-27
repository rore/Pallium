# RW-043: Keep one Relay mailbox for a Claude session across projects

Source: [Relay roadmap, RW-043](../../roadmap/features/add-wake-first-relay-delivery.md).

<!-- agent-workflow:start -->
**Outcome:**
A running Claude session keeps its Relay mailbox, wakes and sender address when its working project changes.

**Target:**
Claude hook and MCP mailbox selection, and the exact Relay write boundary.

**Scope:**
Claude hooks, Claude MCP context and client, one shared endpoint check in Relay storage with its optional API fields, focused tests, docs/agent-relay.md and this Work Record.

**Constraints:**
Keep History in the working project. Keep existing endpoints, mail, explicit close, saved-move recovery, hookless and configured scope, and other runtimes unchanged. No endpoint merge, swap, session-wide delivery, unreachable revival by a tool, or installed change.

**Completion criteria:**
From an occupied or free second project, exact mail to the mailbox and a reply to the session's own send each wake it once and are acknowledged. The other endpoint and its mail do not change. An uncertain or stale tool call refuses before any write. Until hooks, tools and service all support the behavior, today's behavior stays.

**Requirement baseline:**
{"source":"roadmap/features/add-wake-first-relay-delivery.md#RW-043","outcome":"A running Claude session keeps its Relay mailbox, wakes and sender address when its working project changes.","scope":"Claude hooks, Claude MCP context and client, one shared endpoint check in Relay storage with its optional API fields, focused tests, docs/agent-relay.md and this Work Record.","constraints":"Keep History in the working project. Keep existing endpoints, mail, explicit close, saved-move recovery, hookless and configured scope, and other runtimes unchanged. No endpoint merge, swap, session-wide delivery, unreachable revival by a tool, or installed change.","completion_criteria":"From an occupied or free second project, exact mail to the mailbox and a reply to the session's own send each wake it once and are acknowledged. The other endpoint and its mail do not change. An uncertain or stale tool call refuses before any write. Until hooks, tools and service all support the behavior, today's behavior stays."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:add-wake-first-relay-delivery"}],"pull_requests":[]}

**Risk:** High

**Complexity:** Moderate

**Reason:**
The change selects which mailbox a session reads and sends from, and adds optional fields to Relay write requests. A mistake can claim or send mail as another endpoint.

**Discovery:**
On 040a10a0 a session whose second project already holds another address is refused every move. Registration there stays unbound, so it gets no wakes and no injected mail. Its tools use the second address. The hooks already save the confirmed project, endpoint and generation for each session. Storage creates an address in one place and moves one in one place.

**Material assumptions:**
Hook and tool processes of one Claude process share its messaging socket and token. This held in the isolated native check across start, /clear and in-app /resume. A restart changes both.

**Plan:**
See Exact plan below.

**Verification plan:**
See Verification below.

**Plan review:**
Pending. The architect gave a conditional GO on one mailbox across projects for a verified continuing process. This revision answers those conditions.

**Approvals:**
The owner asked to fix and merge RW-043 and directed that Relay session identity must not depend on the working project.

**Exceptions:** —

**State:** Draft
<!-- agent-workflow:end -->

## Exact plan

### When the mailbox is fixed

All of these must hold. Otherwise hooks and tools behave as today.

1. The session state holds a confirmed project, endpoint and generation.
2. This Claude process confirmed them. When the service accepts a turn,
   `relay_turn` also saves a one-way fingerprint of the hook's own socket and
   token. Only an accepted turn writes it. A busy registration never does, so an
   inherited binding is not proof.
3. The service supports the exact check. The turn response advertises it, and
   the hooks save that with the confirmation, next to the existing
   `claude_wake_binding` flag.
4. The loaded tools support it. At start, the MCP process writes a marker named
   by the same fingerprint next to the session state. Tools loaded before the
   update write none, so hooks stay on today's behavior for that process.

### Hooks

- One helper returns the mailbox project when the mailbox is fixed, and the
  working project otherwise. Relay turn, acknowledgement, wake registration,
  enrollment, admission recovery, idle and close use it.
- The injected scope, History, actor and work references keep the working project.
- A confirmed turn no longer changes the session's saved working project.
  Otherwise tool-use and compaction records would go to the mailbox project.
- A queued close of the previous project never closes the mailbox.
- A saved move stays saved. Turns now name the mailbox project, so the existing
  recovery settles it: an occupied destination is ruled out, and a free one is
  replayed exactly and returned.

### Tools

- For the current session, address, receive, name, send, reply, acknowledge,
  status, trace and work references use the mailbox project. Listing and
  discovery keep the requested project.
- Explicit sender and name identities must equal the current session.
- If the session has a fixed-mailbox confirmation made by another process, or an
  incomplete one, the call refuses. The next call looks again.
- Configured scope and sessions without hook state behave as today.

### Service

- `_relay_session` takes an optional expected endpoint and generation. When
  given, the row must exist, be active and match both, or the transaction
  answers 409 and changes nothing. Half a pair is a validation error.
- Receive, send, name, attach and detach pass it through optional request fields.
- The separate structural reference refresh gets the endpoint and generation of
  the turn that just committed. On a conflict it reports references unavailable
  and does not repeat the claim.
- Tools send the fields only when the service advertised the check. There is no
  database change.

### Restart

A new process has another fingerprint, so the mailbox is not fixed until it
confirms a turn. At start it behaves as today. After an occupied refusal, the
next prompt makes one exact turn on the saved mailbox: same session, project,
endpoint and generation, checked in the service transaction. If accepted, that
turn is this process's own confirmation. If refused, nothing else is tried.
Today a restarted process uses the same saved record to move the mailbox.
This paragraph is separable: without it, recovery needs one prompt in the
mailbox project, and the rest stays under RW-044.

### Upgrade order

| Service | Hooks | Tools | Behavior |
| --- | --- | --- | --- |
| old | any | any | today's |
| new | old | any | today's |
| new | new | old | today's |
| new | new | new | fixed mailbox |

## Verification

- Each hook and tool from the mailbox project into a free and an occupied
  project, then into a third one.
- Every row of the upgrade table, and a service that stops advertising.
- Wrong process, missing marker, changed generation, other endpoint, closed and
  unreachable mailbox: refused with no write. Conflict in the structural refresh.
- Saved move with a free, occupied and already committed destination.
- /clear, restart in each project, hookless and configured scope.
- History, tool-use and compaction records stay in the working project.
- One isolated native run: exact mail and a reply each wake the session once
  while it works in an occupied project. RW-045 evidence is reused.
- Hosted Linux and full non-slow tests.
