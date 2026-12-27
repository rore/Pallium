# OpenCode owner-lifetime wait tokens

<!-- agent-workflow:start -->
**Outcome:**
Purging a resident OpenCode owner makes its next enrollment observable as a new wait token, so the reconnect client can restore quiet sibling routes.

**Target:**
OpenCode wake hub on `9907b04500c12cd113d0f14d61c7c5e72ce04323`.

**Scope:**
Hub implementation, focused hub and HTTP caller tests, and this Work Record.

**Constraints:**
Keep the opaque token format and one stable derived token per resident owner; store no raw token. Preserve wait, expiry, capacity, delivery and custody rules. Keep #495 and the separate reconnect, timer and Claude candidates frozen. No commits, publication, live changes, native launches, stress or full suite.

**Completion criteria:**
Sibling enrollments share a token until purge. Both HTTP authorization and parking reject the old token after reenrollment, preserving fresh hints. Held waits and the expiry boundary retain existing behavior; purge frees lifetime state, including after an allocation error. Reenrollment and one bounded due sweep recover the original pending delivery once while a healthy sibling continues. Verify compatibility with the frozen reconnect client and report the evidence limits.

**Requirement baseline:**
{"source":"roadmap/features/harden-relay-wake-reliability.md","outcome":"Purging a resident OpenCode owner makes its next enrollment observable as a new wait token, so the reconnect client can restore quiet sibling routes.","scope":"Hub implementation, focused hub and HTTP caller tests, and this Work Record.","constraints":"Keep the opaque token format and one stable derived token per resident owner; store no raw token. Preserve wait, expiry, capacity, delivery and custody rules. Keep #495 and the separate reconnect, timer and Claude candidates frozen. No commits, publication, live changes, native launches, stress or full suite.","completion_criteria":"Sibling enrollments share a token until purge. Both HTTP authorization and parking reject the old token after reenrollment, preserving fresh hints. Held waits and the expiry boundary retain existing behavior; purge frees lifetime state, including after an allocation error. Reenrollment and one bounded due sweep recover the original pending delivery once while a healthy sibling continues. Verify compatibility with the frozen reconnect client and report the evidence limits."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:**
Elevated

**Complexity:**
Moderate

**Reason:**
The hub is a watched core path outside the Redline red zones. This changes the lifetime of wait authorization for hints without changing claim authority, scope, storage or the HTTP schema. Two runtime boundaries and controlled response ordering drive verification.

**Discovery:**
The hub derives a token from owner ID alone, so after purge one sibling can make the old token usable again while a quiet route stays absent. The HTTP route checks authorization before scheduling a bounded sweep; wait registration must check again under the hub lock. The frozen reconnect client requests the existing coalesced pass on decoded 401 or a token change after response handling.

**Material assumptions:**
Real HTTP handlers can be tested with in-process transport and disposable databases. If test or child paths cannot be verified, stop that run and report the evidence gap.

**Plan:**
Allocate one random nonce per resident owner before publishing any binding changes. Derive the existing-form token using the hub secret and drop the nonce on owner purge. Validate under the existing lock in both authorization and wait registration, preserving purge cadence and the order of the endpoint and capacity checks. Extend `tests/test_opencode_wake_on_send.py` without weakening existing checks. Keep client changes in the separate frozen packet.

**Verification plan:**
Check boundary, held-wait protection, cleanup and allocation failure with a controlled hub clock. Drive both rejection points through HTTP and prove a queued fresh hint survives. On disposable SQLite databases, send once, recover the original via reenrollment and a bounded sweep, and read back one durable attempt after ACK. Reuse exact frozen caller receipts for decoded 401, lost response with sibling token publication, no repeated pass, and held custody; exercise combined behavior with isolated transport if feasible.

**Plan review:**
Agent technical review: the architect reviewed the prototype and its three offline controls on `9907b045`, approved isolated implementation, and specified the HTTP, allocation and custody checks. See [Harden Relay wake reliability](../../roadmap/features/harden-relay-wake-reliability.md).

**Approvals:**
Not required at this risk level.

**State:** Blocked
<!-- agent-workflow:end -->

## Implementation

Separate worktree `fix/opencode-owner-lifetime`. The reconnect caller-file investigation belongs to the architect; its worktree and evidence are separate.

The hub keeps one nonce per resident owner and uses the existing HMAC and token encoding. Issuance completes before changing the endpoint binding. Purge drops the nonce alongside the other owner indexes. Both authorization and wait admission check the resident token under the hub lock. The wait repeats that check before it can register or drain a hint.

## Evidence

- On the exact base, the HTTP regression failed because the reissued token equaled the old one. The candidate passed the same transition. One old request paused after HTTP preflight and received 401 at wait admission; a second received 401 at preflight. The new waiter got the sibling hint. Reenrollment and one real bounded sweep then yielded the quiet endpoint, whose original delivery was still `pending/0`. The sibling and original each went through exact poll, issue, context and one ACK; both finished `delivered/1`. A post-ACK context restored the same receipt without another claim. The requests used one in-process ASGI loop and distinct disposable primary and Relay databases.
- Final `tests/test_opencode_wake_on_send.py`: 22 passed, one slow stress case deselected. This includes strict expiry, last-detach stability, held-wait protection, allocation failure before replacement and after purge, hints/capacity, and custody controls. Seven selected `tests/test_opencode_relay_wake_e2e.py` checks also passed. The earlier wider two-file run was cut off after 47 reported passes; its log is retained.
- Reused the frozen reconnect client's 13 focused passes (receipt SHA-256 `16df7038e67db8eea9c4d3924db127c29b7ac8709a1fd422479d46c291b442f0`). The client controls supply the other side of the HTTP evidence: decoded 401 or replacement during transport backoff requests one coalesced pass, restores the quiet route, and skips unresolved custody. The HTTP and client checks compose at the wait response/token contract; they did not run together or validate a native host.
- Import boundaries passed. Redline classified the hub GRAY with no boundary violations or additional checkpoints. Local implementation-readiness passed with advisory findings; PR history was not supplied.

## Review handoff

The selector requires the full non-slow suite for this change. The assignment excludes that run and publication. Keep this isolated worktree for review and approved validation; full verification and independent result review remain open. The owner-lifetime patch stays separate from #495, the reconnect and timer patches, and Claude r17.
