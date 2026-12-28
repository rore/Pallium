# Stop a finished Claude wake from blocking the next one

<!-- agent-workflow:start -->
**Outcome:**
An idle Claude chat still wakes for new mail after an earlier wake whose turn no hook confirmed.

**Target:**
The reservation the service keeps for a wake it granted to a Claude chat.

**Scope:**
The consumer path of attempt in core/claude_wake.py, take_claude_consumer_wake in app/claude_wake.py, the reader of the wake state in app/tools/relay_endpoint_repair.py, tests in tests/test_claude_wake_consumer.py, tests/test_claude_wake_scope_move.py and tests/test_relay_endpoint_repair_e2e.py, and this Work Record.

**Constraints:**
A wake whose mail is unread or claimed keeps blocking, and so does a wake that belongs to another window. The same request never gets different mail. No new timer, retry, poll, hook change or change inside Claude Code. One new stored field: the enrollment that a reservation belongs to.

**Completion criteria:**
Once the mail of an unconfirmed wake is delivered or expired, the next request from the same window gets the next mail exactly once, also after a service restart, and the required checks pass.

**Requirement baseline:**
{"source": "roadmap/features/harden-relay-wake-reliability.md", "outcome": "An idle Claude chat still wakes for new mail after an earlier wake whose turn no hook confirmed.", "scope": "The consumer path of attempt in core/claude_wake.py, take_claude_consumer_wake in app/claude_wake.py, tests in tests/test_claude_wake_consumer.py, and this Work Record.", "constraints": "A wake whose mail is unread or claimed keeps blocking, and so does a wake that belongs to another window. The same request never gets different mail. No new timer, retry, poll, stored field, hook change or change inside Claude Code.", "completion_criteria": "Once the mail of an unconfirmed wake is delivered or expired, the next request from the same window gets the next mail exactly once, also after a service restart, and the required checks pass."}

**Behavior changes:**
[{"target": "task-context.constraints", "classification": "requirement-change", "before": "A wake whose mail is unread or claimed keeps blocking, and so does a wake that belongs to another window. The same request never gets different mail. No new timer, retry, poll, stored field, hook change or change inside Claude Code.", "after": "A wake whose mail is unread or claimed keeps blocking, and so does a wake that belongs to another window. The same request never gets different mail. No new timer, retry, poll, hook change or change inside Claude Code. One new stored field: the enrollment that a reservation belongs to.", "reason": "Review showed that a repeated request must be tied to the enrollment that got the wake. Two versions derived this from existing fields, and each could give a wake to the wrong window or lose a valid repeat.", "impact": "The state file gets one more top-level key. Earlier versions ignore it, so a rollback still loads. A wake that was reserved before the update has no saved enrollment, so its exact request is not answered again. It stays reserved and its mail stays unread, never given to another window.", "alternatives": "Encoding the enrollment in the saved order was tried twice and rejected in review.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "Owner's answer on 2026-12-28 to the question whether to add this field", "verbatim": "i approve whatever is needed for fixing reliability issues, no need to ask again and again"}}, {"target": "task-context.scope", "classification": "requirement-change", "before": "The consumer path of attempt in core/claude_wake.py, take_claude_consumer_wake in app/claude_wake.py, tests in tests/test_claude_wake_consumer.py, and this Work Record.", "after": "The consumer path of attempt in core/claude_wake.py, take_claude_consumer_wake in app/claude_wake.py, the reader of the wake state in app/tools/relay_endpoint_repair.py, tests in tests/test_claude_wake_consumer.py, tests/test_claude_wake_scope_move.py and tests/test_relay_endpoint_repair_e2e.py, and this Work Record.", "reason": "The mailbox repair tool refuses a state file with a field it does not know. Without this, it could no longer read files that it reads today.", "impact": "The repair tool accepts exactly this one field and checks it. It refuses every other unknown field as before, and it changes no wake.", "alternatives": "Saving the field only for connected enrollments was tried. After a service restart, an enrollment that was only interrupted could then not repeat its wake.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "Owner's answer on 2026-12-28 about this fix", "verbatim": "i approve whatever is needed for fixing reliability issues, no need to ask again and again"}}]

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:** Elevated

**Complexity:** Simple

**Reason:**
A small change in one check, but it decides when a chat may be woken again.

**Discovery:**
The service reserves each wake until a hook of the woken turn confirms it. If no hook does, the reservation stays, also over a restart, until a person types. Every newer message is then refused although the chat keeps asking. This happened in a real chat: its woken turn used another mailbox, the model read the message with a tool, and the chat then missed two messages, one for more than four hours.

**Material assumptions:**
The part inside Claude asks only while no turn is running, and only after its previous prompt was handed over.

**Plan:**
When the same window asks for newer mail, look up the message of the reserved wake. If it is delivered or expired, that wake has nothing left to announce, so grant the newer mail in its place. This costs one read, and only when a reservation is in the way. The first contact of a reloaded copy also rules out every older copy while a wake is reserved. Otherwise a delayed request of an old copy could take the place of the finished wake and block the new copy. A repeated request is recognised by the reservation itself, so it keeps its answer. It is only accepted from the enrollment that was granted it. The reservation is saved together with the name of that enrollment, under a new top-level key that earlier versions ignore. The order of the copies is saved as before, so an earlier version still enforces it after a rollback.

**Verification plan:**
- Blocked wake → reserve a wake, let no hook confirm it, settle its mail by reading or by expiry, and ask again, with and without a service restart. Before the mail is settled, the request must still be refused.
- Reloaded copy → the new copy makes contact before the read, after it, or during a delayed request of the old copy. The old copy must get nothing and the new one the next mail.
- Late prompt → the prompt of the finished wake arrives after the next grant. The new mail is read once, and later wakes still work.
- Newer window → a window that took over the same connection asks for the frame of the window before it, after one or two contacts and a service restart. It must get nothing, and a window must still be able to repeat its own request.
- Other window → a reservation of another window keeps blocking even after its mail was read.
- Other behaviour → all consumer and mailbox move tests.

**Plan review:**
Agent technical review: independent architect, 2026-12-28. The first version was held: a delayed request of a copy from before a reload could take the next mail and block the reloaded copy. The second version was held too: after a contact, a newer window could be given the grant of the window before it. The third version read the saved order for this check, which was wrong for the highest possible wake number. This version saves the enrollment with the reservation instead, and passed.

**Approvals:**
No High-risk approval required.

**Exceptions:** —

**State:** Ready for review
<!-- agent-workflow:end -->

## Result review

Agent technical review: independent architect, PASS on 2026-12-28 for wakes granted by this version (11 of 11 cases). They include the highest possible wake number, reloads, and a newer window on the same connection.

Reviewed revision: f097cb3f1598fc75bc9756c78b054a1affff9298. PASS on 2026-12-28 (13 of 13 cases). It also covers the review findings about the repair tool, interrupted windows and leaving windows. The new field stays saved until its window leaves. The repair tool accepts and checks this field. Only a code comment and this record changed after that.

Verification adequacy: the tests drive the real wake code of the service and of Claude, with service restarts and damaged state files.

## Changed expectation

`test_a_repeated_take_ignores_older_mail_that_became_due_since` expected that a wake keeps blocking after its own mail was delivered. That is the bug. The test now expects the other waiting mail to be granted in that case. It still checks that the first request never gets other mail, and that an unread wake keeps blocking.

`test_a_contact_leaves_a_live_reservation_alone_and_counts_once_it_is_settled` and `test_an_uncertain_wake_keeps_its_fence_against_every_newer_frame` expected that a newer copy's contact saves nothing while a wake is reserved. It now saves the order of the copies. Both tests still check that the reservation itself does not change and that a repeated request gets the same answer.

## Evidence

- The four new cases fail on main and pass with the change. The other-window test fails when the window check is removed.
- The six reload cases fail on the first version of this change and pass now.
- The newer-window cases fail on the second version and pass now.
- A window that leaves cannot repeat its wake, and an interrupted window still can. Both are tested with and without a service restart, and with failed saves.
- The consumer and mailbox move tests pass (480 passed).

## Rollout

Update only when no wake is reserved. A wake reserved by an earlier version has no saved enrollment, so a repeat of its request is refused. Nothing is migrated or released by force.

## Not covered

- A window that was replaced by another one on the same connection cannot prove its leave. It can still repeat exactly its own wake until that wake is settled.
- If no hook confirms the wake and its mail is still unread, the reservation still blocks until a person types.
- If the prompt of the earlier wake is still queued in Claude, there is one turn without mail. When it runs before the newer prompt, it reads the newer mail and the newer prompt runs empty.
