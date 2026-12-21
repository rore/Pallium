# Report exact OpenCode wake routes

<!-- agent-workflow:start -->
**Outcome:** Relay API and Dashboard report an OpenCode chat as passively reachable when its exact notification route is absent, even if a sibling has an active wait or its writer lease has not expired.
**Target:** `fix/opencode-exact-route-status` from `b4d2ad2485a4245974d05728098a25158de4ea18`.
**Scope:** The read-only OpenCode activation projection through `core/opencode_wake_hub.py`, `core/relay.py`, and `storage/sqlite_relay.py`, plus exact API and Dashboard caller coverage.
**Constraints:** Preserve fresh enrollment grace, scope and state checks, and same-owner wait liveness for enrolled bindings. Do not change writer authority, custody, queue data, wait behavior, plugin, deployment, or protected tests. No live delivery or replay.
**Completion criteria:** API and Dashboard show passive for missing or mismatched exact hub membership even with a live sibling or residual lease, and show busy_queue after valid exact enrollment. Restart/purge, partial re-enrollment, stale detach, and close/scope invalidation preserve those facts without changing delivery state.
**Requirement baseline:** {"source":"roadmap/features/harden-relay-wake-reliability.md#1-close-the-missing-route-gap-first","outcome":"Relay API and Dashboard report an OpenCode chat as passively reachable when its exact notification route is absent, even if a sibling has an active wait or its writer lease has not expired.","scope":"The read-only OpenCode activation projection through `core/opencode_wake_hub.py`, `core/relay.py`, and `storage/sqlite_relay.py`, plus exact API and Dashboard caller coverage.","constraints":"Preserve fresh enrollment grace, scope and state checks, and same-owner wait liveness for enrolled bindings. Do not change writer authority, custody, queue data, wait behavior, plugin, deployment, or protected tests. No live delivery or replay.","completion_criteria":"API and Dashboard show passive for missing or mismatched exact hub membership even with a live sibling or residual lease, and show busy_queue after valid exact enrollment. Restart/purge, partial re-enrollment, stale detach, and close/scope invalidation preserve those facts without changing delivery state."}
**Relationships:** {"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":["https://github.com/rore/Pallium/pull/492"]}
**Risk:** High
**Complexity:** Simple
**Reason:** Relay contract and persisted Relay state files are red-zone. The change is limited to one read-only projection.
**Discovery:** Both callers already share `RelayService.opencode_wake_active`. The store currently accepts either a residual writer lease or owner-level wait liveness. Neither proves the hub routes this endpoint to the stored owner.
**Material assumptions:** A route stays eligible during its existing fresh lease grace only if the exact endpoint is present for the stored owner. A waiter by itself, or a lease by itself, does not route hints. Projection is a point-in-time observation and never authorizes a write or a wake.
**Plan:** Pass each caller row's existing `scope_generation` through its projection adapter so an older row cannot advertise a later scope's route. Read the durable owner, wake location, lease, active session and current scope in one joined SQLite statement; reject missing, stale or mismatched rows. Publish the scope and native location alongside the endpoint's existing hub owner in the same enrollment lock operation so a same-owner replacement cannot inherit a previous scope or location's route. Preserve the present owner-only hint and wait behavior. For projection, read exact membership and lease-or-wait liveness under the hub lock, then re-read the durable snapshot for a positive answer; return passive on change. Do not hold the hub or writer lock during either read, alter SQLite or native authority, or purge on status read.
**Verification plan:**
- Exact route, fresh lease and recent wait → both session endpoints across restart, partial re-enrollment, purge, owner/location mismatch and stale detach.
- No stale route during publication, close, or move → controlled caller interleavings around durable enrollment, hub publication and listing reads.
- No custody or routing behavior change → existing hub and wake cases, pending delivery readback, capacity checks and full hosted CI.
**Plan review:** Agent technical review: approved plan blob `1048aab10fbd9fead4815192d7c71633b9f8de39` against `b4d2ad24`. The joined read, exact hub match and fresh durable recheck cover the publication gap; the caller's original scope generation excludes newer routes from older rows. Both caller surfaces have deterministic verification planned.
**Approvals:** Approved by user 2026-12-21: "approved, and no need to ask, get this done"
**State:** Ready for review
<!-- agent-workflow:end -->

The separately reviewed client repair passed its stock 2.6.6 witness. This branch starts from `main` so the projection does not depend on either the client repair or the outside-page PR. Neither the installed service nor any held delivery is involved.

Baseline evidence on `b4d2ad24`: two Unicode-safe fixture chats enroll under one owner. Remove only one chat's binding from the in-memory hub, then complete an authenticated wait as the healthy sibling. The residual writer lease and owner liveness remain, but only one endpoint is routable. Both `/relay/sessions` and `/dashboard/api/relay/sessions` incorrectly return `busy_queue` for both chats. The exact expected `passive` assertion reproduces in both projections; the probe verified both database paths under its disposable test directory. No repository application or test file was edited for the probe.

The existing roadmap link at the pinned source is [First qualification](../../roadmap/features/harden-relay-wake-reliability.md#first-qualification); the detailed missing-route sequence is in the manager's current roadmap checkout. The two presentation adapters, `app/dependencies.py` and `app/dashboard.py`, only forward their existing generation field to this read predicate. No serialized fields change.

The first implementation check exposed a second instance boundary: production `create_app` built one Relay service for the Dashboard and another for the API, so the Dashboard could never see a real route in the API's hub. Pass the existing service into the API router when `create_app` wires the two surfaces; standalone router callers keep the existing service construction. This keeps one routing source for those surfaces. Include the wiring in independent result review.

## Result review

The first result review confirmed the shared-service wiring and found a mixed API listing row: the old container can survive alongside the new generation when the two listing statements straddle a move. The durable predicate now checks the caller container as well as its generation. An exact API test triggers the move between those statements and verifies the mixed row is passive. Both API surfaces cover a positive hub read followed by close or move, and close or move after durable enrollment but before hub publication. The partial re-enrollment case expires the lease before verifying that a recent wait still qualifies the exact sibling. The existing capacity-test observer forwards the projection arguments without changing its original assertions.

15 targeted projection and capacity cases passed on the final runtime. The three old-row cases passed after strengthening the split-API control to drive the actual read boundary. An earlier broader subsystem run reached 116 passes without a failure before its watchdog stopped it; it is not full qualification. The whole-change selector requires hosted full CI.

Agent technical review: Passed independent final delta review. The listed container and generation, actual mixed-row control, capacity observer, close/move before publication and lapsed-lease control address all findings.

Reviewed revision: base `b4d2ad24`; stable tracked patch ID `6b1b692995ed479217afd76bed34f31a31efe2d6`.

Verification adequacy: The disposable caller tests verify the corrected projection through both normal endpoints and exercise publication, invalidation and stale reads. Hosted full CI and human result review remain open.

CodeRabbit finding [5000509456](https://github.com/rore/Pallium/pull/492#discussion_r5000509456): a same-binding poll can renew the durable lease after the hub read and cause a false passive result. Reproduce a renewal during the positive read. Recheck identity and current eligible state without treating a renewed deadline as a different route.

The first hosted Linux 3.12 run failed in unchanged Claude and Codex cases. The Claude post-crash idle case passed once each on exact `main` and #492 in isolated Windows fixtures. This does not establish the Linux cause or turn the hosted failure green. Linux 3.13, Windows smoke, and governance passed; retain the failed log and JUnit.

Both real-poll renewal tests failed against `64a10147` and passed after the fix. All 17 route activation cases passed. Independent delta review approved patch `51eff5364488000a6ec680b2e84c3a3ad66c8e9b`: the fresh query still checks scope and active state, and compares owner/location without treating lease renewal as a route change.
