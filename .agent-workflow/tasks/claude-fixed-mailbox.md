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
From an occupied or free second project, exact mail to the mailbox and a reply to the session's own send each wake it once and are acknowledged. The other endpoint and its mail do not change. An uncertain or stale tool call refuses before any write. Hooks, tools and service switch together in one coordinated change of the installation.

**Requirement baseline:**
{"source":"roadmap/features/add-wake-first-relay-delivery.md#RW-043","outcome":"A running Claude session keeps its Relay mailbox, wakes and sender address when its working project changes.","scope":"Claude hooks, Claude MCP context and client, one shared endpoint check in Relay storage with its optional API fields, focused tests, docs/agent-relay.md and this Work Record.","constraints":"Keep History in the working project. Keep existing endpoints, mail, explicit close, saved-move recovery, hookless and configured scope, and other runtimes unchanged. No endpoint merge, swap, session-wide delivery, unreachable revival by a tool, or installed change.","completion_criteria":"From an occupied or free second project, exact mail to the mailbox and a reply to the session's own send each wake it once and are acknowledged. The other endpoint and its mail do not change. An uncertain or stale tool call refuses before any write. Hooks, tools and service switch together in one coordinated change of the installation."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:add-wake-first-relay-delivery"}],"pull_requests":[]}

**Risk:** High

**Complexity:** Moderate

**Reason:**
The change selects which mailbox a session reads and sends from, and adds optional fields to Relay write requests. A mistake can claim or send mail as another endpoint.

**Discovery:**
On 040a10a0 a session whose second project already holds another address is refused every move. Registration there stays unbound, so it gets no wakes and no injected mail. Its tools use the second address. The hooks already save the confirmed project, endpoint and generation for each session. Storage creates an address in one place and moves one in one place.

**Material assumptions:**
Hooks save each confirmed project, endpoint and generation in one file per session, and the tools of a verified session can read it. This is a single installation, so no mixed-version mode is built.

**Plan:**
See Exact plan below.

**Verification plan:**
See Verification below.

**Plan review:**
The architect approved the isolated implementation with corrections: no automatic moves into free or occupied projects, the shared confirmed address also after a restart, an exact endpoint check inside each affected write, and a window that ends never closes the enrollment of a newer window. The manager ruled out a mixed-version mode. The architect reviewed the list of changed behavior tests. Its objection, that a closed address must stay closed, is implemented and tested.

**Approvals:**
The owner asked to fix and merge RW-043 and directed that Relay session identity must not depend on the working project.

**Exceptions:** —

**State:** In review
<!-- agent-workflow:end -->

## Exact plan

A Claude session has one mailbox: the project, endpoint and generation its hooks
last confirmed. It keeps it whatever project it works in, and after a restart.

### Hooks

- One helper returns the mailbox project. The Relay turn, acknowledgement, wake
  registration, enrollment, admission, idle and close use it. `relay_turn`
  decides again under the session lock.
- The injected scope, History, actor and work references use the working project,
  which is saved on its own and is never the source of a move.
- Hooks no longer move an address. They finish a move saved by earlier hooks in
  one exact turn, or drop it when another address holds the destination. The
  mailbox then stays where that turn confirmed it.
- Before any confirmed turn, the first project asked for is the mailbox. From
  another project, its exact address is read first, so a closed one stays closed.
- Damaged or incomplete state uses no project. The 30-day cleanup keeps files
  that name a mailbox.
- The end of a window closes the registration only if that window still owns it,
  by socket and token, checked under the intent lock.

### Tools

- For the verified current session, address, receive, name, send and work
  references use the mailbox. Explicit identities must be this session's own.
- State without a confirmed mailbox refuses. Without hook state, or with a
  configured scope or session, tools behave as before.
- A read names the exact active endpoint. It never creates, moves or revives one.

### Service

- Name, send, attach, detach and close accept an optional expected endpoint and
  generation. In the write transaction, an absent, inactive or different one
  answers 409 and changes nothing. Half a pair is a validation error.
- The structural reference refresh after a turn uses the endpoint of that turn.
  Without one, or on a conflict, it reports references unavailable.
- There is no database change, timer or poll. The tools read one small file per call.

### Switch

One coordinated switch to the merged revision. Affected Claude windows are then
reopened, so that hooks, tools and service run the same revision. Unread mail in
an additional address of a session needs an explicit decision before the switch.

## Verification

- Real hooks, tools, HTTP routes and SQLite: exact mail and a reply each wake the
  session once from a free and an occupied second project. The other address and
  its mail do not change.
- Restart in other projects, lost first answer, concurrent first prompts, saved
  move with a free, occupied and already committed destination, closed and
  unreachable mailbox, damaged and incomplete state, cleanup, and a replaced
  window that ends.
- Endpoint check: wrong endpoint, wrong generation, inactive endpoint and half a
  pair, for every affected write.
- One isolated native run with the real client.
- Hosted Linux and full non-slow tests.
