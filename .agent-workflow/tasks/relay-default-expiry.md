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
Approved by user 2026-12-25T16:01:52Z: "approved". The architect forwarded the reply at 16:02:06Z. This approval covered implementation and testing. The later result disposition below was separate.

**State:** Blocked
<!-- agent-workflow:end -->

## Result review

Agent technical review: Pallium manager and architect reviews over Relay, 2026-12-25: technical GO from both on the code and test change. No finding on the shared default, omitted and explicit values, the deadline or the kept 24-hour retries.
Reviewed revision: 647e61f553ab5409c990fe38451f5dfbc31917b3. Later commits change only this record.
Verification adequacy: the reviewers read the code and reused the reported runs. The local limiter failure also reproduced on the unchanged baseline. Hosted workflow and Redline passed; required Linux CI remains red as described below.

Human result review: On December 26 the owner directed the team to complete the reviewed rollout after the architect reported the tested seven-day result and proposed deployment after final validation. The manager reconciled that direction with the unchanged implementation at `647e61f5`. Reuse it for this result. Required PR checks still apply.

## Results

- On Windows, in four groups of Relay, wake, dashboard and MCP test files: 2,130 passed, 2 skipped, 1 failed. The failing test, `test_capacity_limiter_reserves_released_token_for_waiting_borrower`, fails the same on the unchanged baseline.
- [Hosted CI at `282d30b2`](https://github.com/rore/Pallium/actions/runs/51936689386) passed Python 3.13, including all 17 changed-function HTTP and MCP expiry cases, and Windows smoke. Both Python 3.12 attempts passed all six changed HTTP cases and did not reach MCP. The first attempt failed in OpenCode context restore (`relay_busy`) and passed the Codex and Hermes cases that failed on retry. The retry did not reach OpenCode context restore.
- Archived JUnit reports for [both](https://github.com/rore/Pallium/actions/runs/51599287613) [baseline runs](https://github.com/rore/Pallium/actions/runs/51795116149) at `dd1c6480` show all three individual failure cases passed on both Linux versions. Other baseline cases failed. This compares existing runs; it does not establish a controlled reproduction or clear required CI. The Codex fixture substitutes turn and ACK. Hermes exceeded the SQLite setup budget before the next send.
- The architect installed the unchanged expiry runtime with the reviewed close-only fix after 32 focused composition checks. Paired backup, restart, source readback and health checks passed. This was a local rollout over existing overlays; #500 is still a draft and has not merged.
- [Exact-head CI at `1572aff8`](https://github.com/rore/Pallium/actions/runs/51942122771) passed Windows smoke and all six changed HTTP expiry cases on each Linux version. Neither Linux job reached the changed MCP coverage; the earlier passing Python 3.13 run used identical runtime and tests. Linux 3.13 stopped at Codex registry initialization; Linux 3.12 stopped on two unrelated setup sends with SQLite deadline refusals. Required application CI remains failed. [Agent Workflow and Redline](https://github.com/rore/Pallium/actions/runs/51942122792) passed.
- [Scheduled `main` at `dd1c6480`](https://github.com/rore/Pallium/actions/runs/51952176084) also recorded a setup-deadline refusal, before an OpenCode context-restore assertion. Acquisition used 2,075 ms thread CPU in 2,113 ms wall time, with no native SQLite error. #500's connection-setup refusal used 2,273 ms thread CPU in 2,310 ms. This establishes the failure class on unchanged `main`, not reproduction of all three exact failing tests or a proven cause.

Release verification: the approved expiry implementation is unchanged. Refresh the branch onto current `main` at `b3feba53`, which adds the independently shipped OpenCode #502 fix. The merge preflight was conflict-free. Run normal PR checks on that release composition once; preserve the prior failures and the unaffected expiry test evidence. The first [push CI on `b3feba53`](https://github.com/rore/Pallium/actions/runs/52082535190) also recorded `setup_deadline` before a Codex assertion, without the expiry change. That corroborates the failure class, not the cause of every failed node.

#504's isolated FastAPI cleanup reduced retained app graphs but its hosted Linux jobs still failed. It is not a dependency of this release. Preserve assertions, production deadlines and the full selection.
