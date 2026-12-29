# Show automatic dashboard refresh progress

<!-- agent-workflow:start -->
**Outcome:**
Make refresh activity visible even when consecutive checks return the same warning.

**Target:**
Operations and Relay in the browser dashboard.

**Scope:**
Dashboard refresh feedback, browser regression checks and dashboard documentation.

**Constraints:**
Keep opt-in polling, focus and inspection pauses, one timer, 30-second waits, request counts and health semantics.

**Completion criteria:**
Users can see the next refresh, pauses and active checks, and tell repeated deferred attempts apart without treating stale values as fresh.

**Requirement baseline:**
{"source":"work-record-initial","outcome":"Make refresh activity visible even when consecutive checks return the same warning.","scope":"Dashboard refresh feedback, browser regression checks and dashboard documentation.","constraints":"Keep opt-in polling, focus and inspection pauses, one timer, 30-second waits, request counts and health semantics.","completion_criteria":"Users can see the next refresh, pauses and active checks, and tell repeated deferred attempts apart without treating stale values as fresh."}

**Relationships:**
{"schema_version":1,"sources":null,"pull_requests":[]}

**Risk:** Routine

**Complexity:** Simple

**Reason:**
Blue paths only. The existing browser scheduler owns the display. No service changes.

**Approach:**
Use the existing timeout to display seconds to the next check. Show pauses and in-flight state beside each checkbox. Timestamp unsuccessful attempts separately from successful data.

**Verification:**
Run isolated Chromium with controlled time and intercepted requests, dashboard renderer checks and focused dashboard tests. Check the full change with the repository selector, Redline and workflow. Full suites run in hosted CI only.

**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

At `6678bf10`, isolated Chromium made two complete three-request Operations cycles 30 seconds apart. With Relay summary deferred both times, the entire heading, warning and controls were identical. Blur also cancels the timeout without showing a pause. The documented focus requirement remains in force.

The existing timeout now shows the time left to a fixed deadline. Both views display pauses and in-flight work. Incomplete checks show the attempt time. Successful readings and retained snapshots keep their own timestamps.

Review found that two successful Relay snapshots 30 seconds apart could show the same minute. Show seconds for the snapshot and verify that unsuccessful checks preserve it.

## Evidence

- The isolated dashboard and feature flag suite passed 79 checks. Redline reported BLUE. The selector requires full hosted CI before merge.
- After final display edits, Chromium journeys and the plain-language, deep-link, work-reference and wake-health harnesses passed. Two identical Operations deferrals produced distinct attempt times and recovered automatically. Relay advanced from 12:00:00 to 12:00:30, kept the snapshot through failure and deferral, then cleared the warning and advanced to 12:02:00 on recovery. The browser checked countdown boundaries, narrow layouts, focus loss, selection pauses, delayed responses, disabled polling and view changes.
- A separate Chromium run with intercepted responses and real time displayed a deferral after 30.04 seconds and a successful reading after 60.14 seconds. Each cycle made one status, queue and summary request.

## Result review

Agent technical review: independent architect review passed with no blocking findings.

Reviewed revision: `6678bf10` plus dashboard `aac17d30`, browser checks `4ee68c72`, guide `e67d8524` and Work Record `0386cf45` before this verdict.

Verification adequacy: the reviewer confirmed that the countdown adds no requests. Polling remains opt-in and respects the active view, visibility, focus, pending work and Relay inspection. The browser and timing evidence covers this change. Failed automatic Relay reads retain the previous snapshot time. Operations replaces its full-check time with the latest attempt and can update individual components. Manual Relay reset remains separate.

The implementing developer retains `fix/dashboard-refresh-visibility` pending publication authorization and full hosted CI. No installed files changed.
