# Evaluate Relay claim expiry when the writer is acquired

<!-- agent-workflow:start -->
**Outcome:**
Relay claims honor message and claim-lease expiry when the writer transaction begins.

**Target:**
The ordinary and exact `/relay/turn` claim path and OpenCode wake context, including continuation and restore.

**Scope:**
Take the existing wall clock sample inside the Relay turn transaction. Forward explicit clock overrides unchanged through OpenCode context. Add HTTP and SQLite checks for eligibility at the boundaries.

**Constraints:**
Keep request deadlines, all acquisition guards, exact proof, caller scope, cancellation, ordering and idempotence. Leave ACK, reply, other OpenCode operations, polling and scheduling unchanged.

**Completion criteria:**
A held writer crossing message expiry refuses the message. Crossing claim-lease expiry makes it reclaimable with a full lease. An expired OpenCode owner cannot use context to claim. Existing deadline and exact-claim behavior remains intact.

**Requirement baseline:**
{"source":"roadmap/features/harden-relay-wake-reliability.md","outcome":"Relay claims honor message and claim-lease expiry when the writer transaction begins.","scope":"Take the existing wall clock sample inside the Relay turn transaction. Forward explicit clock overrides unchanged through OpenCode context. Add HTTP and SQLite checks for eligibility at the boundaries.","constraints":"Keep request deadlines, all acquisition guards, exact proof, caller scope, cancellation, ordering and idempotence. Leave ACK, reply, other OpenCode operations, polling and scheduling unchanged.","completion_criteria":"A held writer crossing message expiry refuses the message. Crossing claim-lease expiry makes it reclaimable with a full lease. An expired OpenCode owner cannot use context to claim. Existing deadline and exact-claim behavior remains intact."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:** High

**Complexity:** Moderate

**Reason:**
`storage/sqlite_relay.py` is a Redline persistence boundary. A clock change affects stored claim and lease timestamps and exact wake eligibility.

**Discovery:**
Five of six before/at/after boundary assertions failed on `f0fa5b4d`. Ordinary turn samples before writer acquisition; initial OpenCode context passes an earlier sample into the same method. The guarded `require_unclaimed` context already samples after writer acquisition.

**Material assumptions:**
The request deadline remains monotonic and separate from wall-clock eligibility. If tests identify an ordering or proof change outside claim eligibility, stop and narrow the plan.

**Plan:**
Move the existing `_now(now)` in `relay_turn` after acquisition and its deadline guard; keep the supplied override. Forward `now` directly for OpenCode context, leaving its other verbs unchanged. Reuse the held-writer boundary controls. Treat late ACK, atomic reply and other owner operations as separate slices.

**Verification plan:**
- Message and lease expiry → HTTP candidate/wake/turn comparison before, at and after expiry; reopen for exact attempt and full lease; refuse the old token.
- Owner or message expiry → HTTP OpenCode context with the same held-writer seam and unchanged request fences.
- Explicit clock overrides and monotonic deadlines → existing exact claim, request expiry, concurrent lease, and context retry controls.
- Release compatibility → independent persistence review, full required off-machine CI and exact overlay qualification.

**Plan review:**
Agent technical review: independent architect, 2026-12-29. Approved moving the shared claim clock on `f0fa5b4d`, preserving deadline ownership. Verify exact and ordinary callers and the explicit OpenCode override; settlement and other wake operations remain separate.

**Approvals:**
The repository owner authorized the scoped reliability fixes and local rollout. The verbatim approval is retained privately.

**Exceptions:**
- rule: approval.high_risk_approval_recorded
  reason: Keep the verbatim task-owner approval private.
  scope: Public approval quotation for the Relay writer claim-clock fix only.
  approver: repository owner
  expiry: 2027-01-12
  compensating_validation: Retain the exact approval privately; keep independent persistence review and required CI.

**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

On the unchanged runtime, five of six ordinary-turn comparisons
failed after moving the clock by about 10 ms at writer acquisition.
Both unguarded OpenCode cases also failed: the expired-message
request claimed the anchor and its sibling, and the expired-owner
request returned 200 instead of 409. The five existing guarded
cases passed.

With the clock change, all 14 focused checks passed in 13.7 seconds.
They cover ordinary eligibility and full renewed lease, guarded
and unguarded OpenCode context, and rollback after final flush on
an expired request. The clock seam advances time at real SQLite
writer acquisition, without extending any wall-clock wait budget.
The four adjacent test files passed all 361 cases in 397.1 seconds:
exact claims, OpenCode HTTP wakes, managed expiry and writer
diagnostics. Full off-machine validation remains.

## Result review

Agent technical review: independent architect, PASS on 2026-12-29, including persistence review.

Reviewed revision: `f0fa5b4d` plus storage blob `d7206adada337e0bb84ed6561928c7bdb4a75235` and test blobs `36a5eb10` and `b42c799a`.

Verification adequacy: five independent controls verified stored
session recency and explicit clock overrides. OpenCode continuation
and restore check owner and live claim expiry at writer time;
delivered restore retains its existing policy. Registered-session
recency uses the same sample. Unbound non-registering turns still
do not refresh recency. No stall cause is established by these checks.
