# Stop a finished Claude wake from blocking the next one

<!-- agent-workflow:start -->
**Outcome:**
An idle Claude chat still wakes for new mail after an earlier wake whose turn no hook confirmed.

**Target:**
The reservation the service keeps for a wake it granted to a Claude chat.

**Scope:**
The consumer path of attempt in core/claude_wake.py, take_claude_consumer_wake in app/claude_wake.py, tests in tests/test_claude_wake_consumer.py, and this Work Record.

**Constraints:**
A wake whose mail is unread or claimed keeps blocking, and so does a wake that belongs to another window. The same request never gets different mail. No new timer, retry, poll, stored field, hook change or change inside Claude Code.

**Completion criteria:**
Once the mail of an unconfirmed wake is delivered or expired, the next request from the same window gets the next mail exactly once, also after a service restart, and the required checks pass.

**Requirement baseline:**
{"source": "roadmap/features/harden-relay-wake-reliability.md", "outcome": "An idle Claude chat still wakes for new mail after an earlier wake whose turn no hook confirmed.", "scope": "The consumer path of attempt in core/claude_wake.py, take_claude_consumer_wake in app/claude_wake.py, tests in tests/test_claude_wake_consumer.py, and this Work Record.", "constraints": "A wake whose mail is unread or claimed keeps blocking, and so does a wake that belongs to another window. The same request never gets different mail. No new timer, retry, poll, stored field, hook change or change inside Claude Code.", "completion_criteria": "Once the mail of an unconfirmed wake is delivered or expired, the next request from the same window gets the next mail exactly once, also after a service restart, and the required checks pass."}

**Behavior changes:**
[]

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
When the same window asks for newer mail, look up the message of the reserved wake. If it is delivered or expired, that wake has nothing left to announce, so grant the newer mail in its place. This costs one read, and only when a reservation is in the way.

**Verification plan:**
- Blocked wake → reserve a wake, let no hook confirm it, settle its mail by reading or by expiry, and ask again, with and without a service restart. Before the mail is settled, the request must still be refused.
- Other window → a reservation of another window keeps blocking even after its mail was read.
- Other behaviour → all consumer and mailbox move tests.

**Plan review:**
Not reviewed yet.

**Approvals:**
No High-risk approval required.

**Exceptions:** —

**State:** Blocked
<!-- agent-workflow:end -->

## Changed expectation

`test_a_repeated_take_ignores_older_mail_that_became_due_since` expected that a wake keeps blocking after its own mail was delivered. That is the bug. The test now expects the other waiting mail to be granted in that case. It still checks that the first request never gets other mail, and that an unread wake keeps blocking.

## Evidence

- The four new cases fail on main and pass with the change. The other-window test fails when the window check is removed.
- The consumer and mailbox move tests pass.

## Not covered

- If no hook confirms the wake and its mail is still unread, the reservation still blocks until a person types.
- If the prompt of the earlier wake is still queued in Claude, it later runs as one turn without mail.
