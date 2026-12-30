# Recover Relay activity after a deferred read

<!-- agent-workflow:start -->
**Outcome:** Opening Relay or refreshing activity recovers from a temporary read deferral.

**Target:** Relay activity in the dashboard.

**Scope:** Shared dashboard retry, Relay activity loading, Operations status wording, browser regression, and dashboard guide.

**Constraints:** Preserve Relay priority, filters, deep links, and existing automatic refresh cadence. Use one retry per foreground activity load, only on a deferral and while the same view and filter scope remain current.

**Completion criteria:** A deferred message or directory read can recover without another click. A persistent deferral stops after one retry. The retry does not run for ordinary errors, automatic refresh, or abandoned loads. Operations distinguishes a deferred stats read from unavailable data and labels previous values as stale.

**Requirement baseline:**
{"source":"work-record-initial","outcome":"Opening Relay or refreshing activity recovers from a temporary read deferral.","scope":"Shared dashboard retry, Relay activity loading, Operations status wording, browser regression, and dashboard guide.","constraints":"Preserve Relay priority, filters, deep links, and existing automatic refresh cadence. Use one retry per foreground activity load, only on a deferral and while the same view and filter scope remain current.","completion_criteria":"A deferred message or directory read can recover without another click. A persistent deferral stops after one retry. The retry does not run for ordinary errors, automatic refresh, or abandoned loads. Operations distinguishes a deferred stats read from unavailable data and labels previous values as stale."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:add-dashboard-operations-and-relay-workspace"}],"pull_requests":[]}

**Risk:** Routine

**Complexity:** Simple

**Reason:** Blue paths. Dashboard recovery for an existing server deferral; server behavior is untouched.

**Approach:** Reuse the manual health check's one-second deferral retry. Share one retry across the message page and any directory read needed to finish loading it.

**Verification:** Use intercepted Chromium requests to check entry, manual refresh, directory deferral, persistent errors, cancellation by navigation, and unchanged auto-refresh. Run dashboard harnesses and the required hosted CI.

**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

The isolated Chromium journey passed for a deferred first message page, a deferred directory, an exhausted shared retry, a hidden page, and the existing ordinary-error and automatic-refresh paths. Operations shows “Relay stats check deferred” and retains the previous counts with a stale label. The plain-language, wake-health, and deep-link harnesses passed.

PR review caught an interrupted automatic check reverting the Relay label without a new Relay read. The dashboard now retains the most recent summary disposition until a new summary completes. The Chromium regression checks interruption after `/status`, no extra Relay read, and recovery when a new summary succeeds.
