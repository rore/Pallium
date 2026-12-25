# Unread Relay mail waits seven days by default

<!-- agent-workflow:start -->
**Outcome:**
A new Relay message or reply sent without an expiry can still be read for seven days, instead of 24 hours.

**Target:**
`core/relay.py`, `app/mcp/server.py`, `docs/agent-relay.md`

**Scope:**
The default expiry constant, the two tool descriptions and the two documentation lines that state it, the tests that assert it, and this Work Record.

**Constraints:**
Only new sends and replies that omit the expiry change. Recorded expiries stay as they are, also on a retry. Explicit null stays durable and explicit values stay 60 seconds to seven days. No backfill, schema, route, retention or cleanup change. This is not a wake fix.

**Completion criteria:**
Over HTTP and the registered MCP tools, an omitted expiry gives seven days for a send and a reply. The message can be claimed one second before the deadline and is expired at the deadline. A retry without an expiry of a message recorded with 24 hours keeps 24 hours.

**Requirement baseline:**
{"source": "work-record-initial", "outcome": "A new Relay message or reply sent without an expiry can still be read for seven days, instead of 24 hours.", "scope": "The default expiry constant, the two tool descriptions and the two documentation lines that state it, the tests that assert it, and this Work Record.", "constraints": "Only new sends and replies that omit the expiry change. Recorded expiries stay as they are, also on a retry. Explicit null stays durable and explicit values stay 60 seconds to seven days. No backfill, schema, route, retention or cleanup change. This is not a wake fix.", "completion_criteria": "Over HTTP and the registered MCP tools, an omitted expiry gives seven days for a send and a reply. The message can be claimed one second before the deadline and is expired at the deadline. A retry without an expiry of a message recorded with 24 hours keeps 24 hours."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:**
High

**Complexity:**
Simple

**Reason:**
It changes a public default that callers rely on. The code change is one constant.

**Discovery:**
Baseline `dd1c6480`.
- The 24-hour default came with `relay-expiry-retention.md`. Before it, new messages never expired and old unread work piled up. This change keeps a limit but makes it longer, so part of that cost returns.
- On one installation, 34 deliveries expired unread within seven days. All had the 24-hour default and none was ever claimed. Two of them trace to a wake that was held. The cause of the others is not established.
- HTTP, core and MCP share the one constant. Seven days is already the largest finite value a caller may set.

**Material assumptions:**
A message that arrives late is worth more than one that is gone. The receiver sees when it was sent.

**Plan:**
1. Set the default to seven days.
2. Correct the tool descriptions and the documentation.
3. Move the existing default tests to seven days and add a recorded 24-hour expiry to the retry tests.

Cost: a session that returns after some days gets older messages, a few per turn, and an old instruction can be out of date. A sender can still set a shorter expiry.

**Verification plan:**
New default -> HTTP and registered MCP send and reply
Deadline -> claimed one second before; claim, acknowledgment and reply refused at the deadline; history stays readable
Mail recorded before the change -> a retry without expiry keeps 24 hours, another explicit expiry conflicts
Unchanged choices -> explicit null, 60 seconds and seven days
Control -> the changed tests fail on the previous constant
Existing behavior -> the Relay, wake, dashboard and MCP test files that deal with expiry; the full suite in CI

**Plan review:**
Agent technical review: Pallium architect review over Relay, 2026-12-25, before the approval: design GO for this default, with the constraints and test cases above. The code, test and documentation edits were drafted at about 15:05Z that day, before the owner's approval at 16:01Z, and stayed uncommitted until then. They were not changed after it.

**Approvals:**
Approved by user 2026-12-25T16:01:52Z: "approved". That is the time of the owner's reply in Session History. The architect forwarded it at 16:02:06Z. It answered a request to approve the seven-day default for implementation and testing. Installation, publication and merge are not approved.

**State:** Ready for review
<!-- agent-workflow:end -->

## Result review

Agent technical review: Pallium manager and architect reviews over Relay, 2026-12-25: technical GO from both on the code and test change. No finding on the shared default, omitted and explicit values, the deadline or the kept 24-hour retries.
Reviewed revision: 647e61f553ab5409c990fe38451f5dfbc31917b3. Later commits change only this record.
Verification adequacy: the reviewers read the code and reused the reported runs. The one failing test is unrelated and fails on the baseline too. The full suite, the redline check and the human result review are still open.

## Results

- On Windows, in four groups of Relay, wake, dashboard and MCP test files: 2,130 passed, 2 skipped, 1 failed. The failing test, `test_capacity_limiter_reserves_released_token_for_waiting_borrower`, fails the same on the unchanged baseline.
- The full suite and Linux were not run.
