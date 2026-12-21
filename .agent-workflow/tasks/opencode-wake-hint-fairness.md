# Keep quiet OpenCode recipients from starving behind hot hints

<!-- agent-workflow:start -->
**Outcome:** When more than one wait batch is pending for an OpenCode owner, an older distinct hint is not starved by the same hot endpoints being re-hinted.
**Target:** `fix/opencode-wake-hint-fairness` from `6b756d7b`.
**Scope:** The existing in-memory OpenCode hint buffer and an authenticated HTTP regression.
**Constraints:** Keep all current bounds, deduplication, owner checks, wait semantics and due-mail fallback. No durable queue, new timer, delivery attempt, native authority, or installed change.
**Completion criteria:** Under continuous refills of a full hot batch, an older cold hint appears in the next wait. Duplicate hints keep their place. Existing overflow, release, purge, and wake behavior still pass.
**Requirement baseline:** {"source":"roadmap/features/harden-relay-wake-reliability.md","outcome":"When more than one wait batch is pending for an OpenCode owner, an older distinct hint is not starved by the same hot endpoints being re-hinted.","scope":"The existing in-memory OpenCode hint buffer and an authenticated HTTP regression.","constraints":"Keep all current bounds, deduplication, owner checks, wait semantics and due-mail fallback. No durable queue, new timer, delivery attempt, native authority, or installed change.","completion_criteria":"Under continuous refills of a full hot batch, an older cold hint appears in the next wait. Duplicate hints keep their place. Existing overflow, release, purge, and wake behavior still pass."}
**Relationships:** {"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}
**Risk:** Elevated
**Complexity:** Simple
**Reason:** Shared runtime hub code; the buffer change is narrowly bounded but affects scheduling across sessions.
**Discovery:** Each wait sorts distinct pending endpoint IDs and takes 32; a resupplied prefix can indefinitely exclude an already pending higher-sorting endpoint.
**Material assumptions:** Endpoint list ordering carries no delivery authority. Hints need bounded fairness; the durable due-mail pass remains recovery for overflow.
**Plan:** Reproduce starvation through the existing authenticated wait. Use the standard library's insertion order for distinct resident hints. Remove at most `MAX_HINTS` from the front and preserve owner detach, purge and overflow bookkeeping.
**Verification plan:**
- A resident cold hint survives continuous hot refills → exact authenticated HTTP wait with a reduced test batch size. Re-hint the cold endpoint after the hot refill and verify it stays first, appearing once.
- Existing router and owner behavior → focused hub, wait, send and purge controls; hosted full checks at publication.
**Plan review:** Agent technical review: GO on `6b756d7b`, with the cold duplicate verification above. Confirmed sorted-prefix starvation, no lexical-order contract, and unchanged bounds, detach, purge and signaling.
**Approvals:** Not required at this risk level.
**State:** Ready for review
<!-- agent-workflow:end -->

## Result review

Agent technical review: independent GO on exact code and regression. Arrival order is the only wait-response change; duplicate signaling, caps, accounting, detach, rebind and purge retain their behavior.

Reviewed revision: `6b756d7b`, stable tracked patch ID `b3ef2254214147647ecf2507f240af712302b7a2`.

Verification adequacy: The new authenticated HTTP test failed on the base when a hot batch refilled before the second wait. After replacing sorting with insertion order, all 20 selected hub and wake-on-send tests passed in 17.60 seconds. The separate 1,000-chat scale case is left to hosted validation. No installed check or native wake was needed for this hint-order change.
