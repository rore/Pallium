# Retain exact native identity during discovery repair

<!-- agent-workflow:start -->
**Outcome:** A transient final native lookup failure does not leave a revalidated OpenCode chat without its bounded enrollment repair.

**Target:** OpenCode V2 native discovery and enrollment repair.

**Scope:** Reuse the existing repair queue for revalidated discovery and retain the exact native ID requirement across retries for the same binding.

**Constraints:** Preserve one live repair slot, existing backoff, custody, known mismatch, scope and retirement fences. Do not retry untyped HTTP failures from revalidated discovery.

**Completion criteria:** An inconclusive final lookup gets one repair. Any repair derived from exact revalidation still refuses a different native session ID, including after a typed busy response and queue coalescing.

**Requirement baseline:**
{"source":"roadmap/features/fix-opencode-plugin-reliability.md","outcome":"A transient final native lookup failure does not leave a revalidated OpenCode chat without its bounded enrollment repair.","scope":"Reuse the existing repair queue for revalidated discovery and retain the exact native ID requirement across retries for the same binding.","constraints":"Preserve one live repair slot, existing backoff, custody, known mismatch, scope and retirement fences. Do not retry untyped HTTP failures from revalidated discovery.","completion_criteria":"An inconclusive final lookup gets one repair. Any repair derived from exact revalidation still refuses a different native session ID, including after a typed busy response and queue coalescing."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:fix-opencode-plugin-reliability"}],"pull_requests":[]}

**Risk:** Elevated

**Complexity:** Moderate

**Reason:** Unclassified integration paths affect concurrent native ownership and wake enrollment.

**Discovery:** On `4a9cdf87`, a revalidated chat's final native lookup may fail with no queued repair. A typed busy retry can also lose exact ID validation. Neither observation establishes the cause of the earlier missed wake.

**Material assumptions:** Repair entries remain scoped to the same live binding. If retirement or another successful enrollment changes that binding's authority, the old entry cannot grant work.

**Plan:** Queue the existing bounded repair for an inconclusive final lookup. Carry exact-native verification through the current queue and merge it before coalescing or replacing a current entry. Do not change initial HTTP retry policy.

**Verification plan:**
- Bounded recovery and exact ID → two-chat caller tests with distinct endpoints, final lookup failure, typed busy, wrong ID and a healthy wait.
- Compatibility → existing queued repair, retirement, custody, invalidation and untyped failure tests; normal required CI.

**Plan review:** Agent technical review: independent architect, GO on `4a9cdf87` for the narrow repair and sticky exact ID check in both coalescing orders.

**Approvals:** Not required at this risk level.

**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

The unmodified plugin failed the final-lookup case because no repair
was queued, and posted an enrollment for the wrong native ID after
typed busy. The untyped failure control stayed closed. After the
change, 19 focused caller checks passed in 2.3 seconds, including
the overlapping weaker 401 repair case. Added the reviewer's
replacement, mismatch-during-reconnect and addressed-poll tests.
All 60 selected enrollment, repair and recovery checks passed
in 33.5 seconds. Local Agent Workflow and import boundaries passed.

## Result review

Agent technical review: independent architect, PASS on 2026-12-29.

Reviewed revision: `4a9cdf87` plus plugin blob `efb7e287` and
test blob `aa8ac292`. A later whitespace correction leaves the
runtime unchanged; added tests retain the independent controls.

Verification adequacy: six isolated caller checks passed, including
both queue-coalescing orders, the finalizer on known mismatch,
rebind to a different generation, one-shot exhaustion and addressed
polling with the repaired token. No historical attribution or
native installation claim.
