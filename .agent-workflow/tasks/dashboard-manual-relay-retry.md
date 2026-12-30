# Recover a deferred Relay summary on manual health checks

<!-- agent-workflow:start -->
**Outcome:**
A manual health check can fill in Relay stats after a temporary deferral.

**Target:**
Operations health controls and Relay summary.

**Scope:**
Dashboard client, browser regression coverage, and dashboard guide.

**Constraints:**
Preserve Relay read priority, single in-flight checks, automatic refresh intervals, and opt-in behavior. Keep the retry bounded and do not invent counts.

**Completion criteria:**
A manual check retries a deferred Relay summary once and shows the returned stats. If it still fails, report unavailable or stale counts honestly. Automatic and initial checks do not retry.

**Requirement baseline:**
{"source":"work-record-initial","outcome":"A manual health check can fill in Relay stats after a temporary deferral.","scope":"Dashboard client, browser regression coverage, and dashboard guide.","constraints":"Preserve Relay read priority, single in-flight checks, automatic refresh intervals, and opt-in behavior. Keep the retry bounded and do not invent counts.","completion_criteria":"A manual check retries a deferred Relay summary once and shows the returned stats. If it still fails, report unavailable or stale counts honestly. Automatic and initial checks do not retry."}

**Relationships:**
{"schema_version":1,"sources":null,"pull_requests":[]}

**Risk:** Routine

**Complexity:** Simple

**Reason:**
The manual button was using the same one-shot background read as the automatic check. The server already distinguishes a deferral from other failures with `503` and `Retry-After`.

**Approach:**
Retry only the deferred summary after the server's one-second wait, while Operations is visible. Keep both manual controls on the same path. Show unavailable when there are no prior counts.

**Verification:**
Use intercepted browser requests to cover initial failure, first-snapshot recovery, repeated deferrals, ordinary failure, leaving the view, stale totals, and unchanged automatic behavior. Run the dashboard renderer checks and required CI.

**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

The isolated Chromium journey reproduced the blank summary after a deferral on the base build. With the fix, the first retry filled all Relay stats; persistent deferral stopped after that retry and marked the old counts stale. The journey also checked the header control, hidden page, ordinary failure, and automatic checks. The plain-language, wake-health, and deep-link renderer checks passed.
