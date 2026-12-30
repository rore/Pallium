# Find recorded work and understand delivery warnings

Follow-up to [Operations and Relay](../../roadmap/features/add-dashboard-operations-and-relay-workspace.md) and [the warning fix](dashboard-journeys.md). The roadmap owner tracks this follow-up separately from the shipped refresh changes.

<!-- agent-workflow:start -->
**Outcome:** People can find a past conversation or saved memory and understand what to do about delivery warnings.
**Target:** Pallium dashboard.
**Scope:** Operations shortcuts, Session History, Memory Browser, Relay diagnostics, dashboard guide and browser and renderer tests.
**Constraints:** Preserve exact scope, visibility, redaction, server behavior, feature gates, refresh timing and read budgets. Use isolated data only.
**Completion criteria:** Users can select a workspace, search, read a match in context and return, inspect saved evidence, and follow delivery guidance on desktop and phone. Unavailable evidence does not imply success.
**Requirement baseline:**
{"source":"work-record-initial","outcome":"People can find a past conversation or saved memory and understand what to do about delivery warnings.","scope":"Operations shortcuts, Session History, Memory Browser, Relay diagnostics, dashboard guide and browser and renderer tests.","constraints":"Preserve exact scope, visibility, redaction, server behavior, feature gates, refresh timing and read budgets. Use isolated data only.","completion_criteria":"Users can select a workspace, search, read a match in context and return, inspect saved evidence, and follow delivery guidance on desktop and phone. Unavailable evidence does not imply success."}
**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:add-dashboard-operations-and-relay-workspace"}],"pull_requests":[]}
**Risk:** Routine
**Complexity:** Moderate
**Reason:** Blue paths. Multiple asynchronous views share selectors and navigation.
**Discovery:** The previous prototype predates #532 and #533. The current page checks immediately on return. History submits partial workspace IDs, results can hide matches and the diagnostics block mixes actions with technical data.
**Material assumptions:** Existing responses supply enough exact workspace and session information. Verify real projection shapes and handle unavailable or incomplete lists. Return to planning before any server or authorization change.
**Plan:** Invoke the `/agent-workflow` skill to create the Work Record and classify risk, before any code edit. Restore only the inspection hunks. Keep current timers and warning counts. Verify scope and retry behavior, then update the guide and request independent review.
**Verification plan:**
- Find and read records, return to results, inspect memory evidence and follow delivery warnings → intercepted Chromium desktop and phone journeys with keyboard, paging, unavailable data, recovery and refresh checks.
- Preserve request scope, visibility, stale response handling and wake evidence → renderer and wake-health harnesses and isolated dashboard and flag tests.
- Check change scope and eligibility → test selector, Redline and workflow checks. Full validation runs off-machine before delivery.
**Plan review:** Self-review of the saved design against current navigation and browser contracts. Preserve the installed focus behavior and avoid new background queries.
**Approvals:** Not required at this risk level.
**Exceptions:** —
**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

`feat/dashboard-inspection` started at `18ebddb1` and now uses `5fde36ff` (#534). Inventory opens History or Memory Browser. History supports keyboard workspace selection, highlighted excerpts, context and return to the selected result. Memory details lead with evidence. Relay distinguishes suggested actions from technical evidence and links to affected sessions and message states. Server projections and timers are unchanged.

## Evidence

On `18ebddb1`, dashboard `6c37ce77`, browser `fecb16a6`, renderer `31e56feb`, guide `da0ae21b`: intercepted Chromium, both Node harnesses and diff checks passed. Chromium covered narrow and short windows, ambiguous workspaces, exact filters, paging at 25 and 26 records, long Unicode matches, missing evidence, retry and refresh. The phone preview exposed a match below the viewport. The final test checks both the viewport and the pinned controls. The isolated dashboard and flag suites passed 79 tests before the final phone scroll adjustment.

An isolated three-way merge with #534 at `df2a1ca5` passed Chromium and both Node harnesses (dashboard `8c7b88d3`, browser `3363b40f`). The manual retry and immediate refresh on return both ran in that test. Redline is BLUE without boundary violations. The selector requires full hosted CI. Sustained polling performance remains unmeasured.

## Result review

Independent architect review of `6c37ce77` and `8c7b88d3` requested one correction: a delayed first successful status response reporting disabled derivation closed Memory Browser during inspection. The new held-response Chromium check reproduced the failure on `6c37ce77`. Status now preserves an open panel. Untouched disabled panels start closed and enabling derivation still opens them.

Dashboard `8f214875`, browser `1a46aa1a` and the isolated combination with #534 `df2a1ca5` (dashboard `9c56a0ce`, browser `b7d9440b`) passed Chromium and both Node harnesses. The new journey checks visibility, focus, query text and exact read counts on initial load and after an unavailable status.

**Independent re-review: PASS.** The architect verified the isolated and combined revisions, confirmed that reversing only the panel fix reproduced both prior HTML hashes, and checked that the fix adds no reads, timers, or state. The prior review covers the unchanged code.

**Final base:** #534 merged as `5fde36ff` with the same tree (`82c3073b`) as `df2a1ca5`. After applying the inspection changes, all five Git blobs match the reviewed combination: dashboard `9c56a0ce`, browser `b7d9440b`, renderer `f8d117da`, wake-health harness `6142c175` and guide `1a3721b5`. The combined review and Chromium and Node evidence apply unchanged. The owner approved continuing the release. Full hosted CI is required before merge and guarded installation.
