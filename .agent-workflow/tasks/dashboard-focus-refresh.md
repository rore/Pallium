# Refresh dashboard data when returning to the window

<!-- agent-workflow:start -->
**Outcome:**
The active dashboard view refreshes immediately when the user returns and its auto-refresh is enabled.

**Target:**
The dashboard's focus and visibility handling.

**Scope:**
Dashboard refresh scheduling, browser regression coverage, and the dashboard guide.

**Constraints:**
Preserve separate opt-ins, inactivity and inspection pauses, active-view request counts, single in-flight checks, and the existing 15- and 30-second intervals between checks. Do not catch up missed checks.

**Completion criteria:**
Returning to a visible, focused window performs one immediate check in the eligible active view and shows fresh data. Duplicate focus and visibility events, disabled auto-refresh, and an in-flight check do not start another request.

**Requirement baseline:**
{"source":"work-record-initial","outcome":"The active dashboard view refreshes immediately when the user returns and its auto-refresh is enabled.","scope":"Dashboard refresh scheduling, browser regression coverage, and the dashboard guide.","constraints":"Preserve separate opt-ins, inactivity and inspection pauses, active-view request counts, single in-flight checks, and the existing 15- and 30-second intervals between checks. Do not catch up missed checks.","completion_criteria":"Returning to a visible, focused window performs one immediate check in the eligible active view and shows fresh data. Duplicate focus and visibility events, disabled auto-refresh, and an in-flight check do not start another request."}

**Relationships:**
{"schema_version":1,"sources":null,"pull_requests":[]}

**Risk:** Routine

**Complexity:** Simple

**Reason:**
Dashboard-only change. The task owner explicitly requested an immediate check on return, replacing the wait after focus or visibility pauses in #532.

**Approach:**
Treat focus and visibility as one foreground transition. Use the existing scheduler for the immediate check and remove saved countdown time.

**Verification:**
Run the isolated Chromium dashboard journey for blur, hide, return, duplicate events, disabled polling, and in-flight reads. Run required hosted CI before merge.

**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

The isolated Chromium dashboard journey passed with intercepted responses. Operations and Relay refresh on return without advancing the test clock. Duplicate events, outstanding reads, disabled auto-refresh, and Relay inspection do not trigger another read. The renderer harness also passed.
