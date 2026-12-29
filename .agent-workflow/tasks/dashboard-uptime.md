# Keep uptime moving and Relay statistics in view

<!-- agent-workflow:start -->
**Outcome:**
Make uptime advance with the Operations countdown and show when the reading is unavailable.

**Target:**
The Operations header in the browser dashboard.

**Scope:**
Uptime display, compact desktop Operations layout, dashboard browser coverage and user guide.

**Constraints:**
Reuse the existing timer and status requests. Preserve view, focus and opt-in rules, health evidence and server behavior.

**Completion criteria:**
The active countdown shows an advancing estimate based on the latest valid service reading. A new sample can reset it after a restart. Failed or invalid status readings clear the value. No extra requests. All five Relay statistics fit below three warnings in a short desktop window.

**Requirement baseline:**
{"source":"work-record-initial","outcome":"Make uptime advance with the Operations countdown and show when the reading is unavailable.","scope":"Uptime display, dashboard browser coverage and user guide.","constraints":"Reuse the existing timer and status requests. Preserve view, focus and opt-in rules, health evidence and server behavior.","completion_criteria":"The active countdown shows an advancing estimate based on the latest valid service reading. A new sample can reset it after a restart. Failed or invalid status readings clear the value. No extra requests."}

**Behavior changes:**
[{"classification":"requirement-change","target":"task-context.scope","before":"Uptime display, dashboard browser coverage and user guide.","after":"Uptime display, compact desktop Operations layout, dashboard browser coverage and user guide.","reason":"The task owner requested a more compact Operations view.","impact":"Tighten desktop spacing and display warnings side by side where space permits.","alternatives":"Keep the current vertical layout and scroll to Relay.","authority":{"scope":"task","name":"task-owner"},"approval":{"by":"user","reference":"Desktop Operations screenshot follow-up","verbatim":"[Private approval text retained in the local evidence record]"}},{"classification":"requirement-change","target":"task-context.completion_criteria","before":"The active countdown shows an advancing estimate based on the latest valid service reading. A new sample can reset it after a restart. Failed or invalid status readings clear the value. No extra requests.","after":"The active countdown shows an advancing estimate based on the latest valid service reading. A new sample can reset it after a restart. Failed or invalid status readings clear the value. No extra requests. All five Relay statistics fit below three warnings in a short desktop window.","reason":"The statistics were cut off below the visible area.","impact":"Check the complete statistics row at desktop window sizes with three warnings.","alternatives":"Keep the existing scroll requirement.","authority":{"scope":"task","name":"task-owner"},"approval":{"by":"user","reference":"Desktop Operations screenshot follow-up","verbatim":"[Private approval text retained in the local evidence record]"}}]

**Relationships:**
{"schema_version":1,"sources":null,"pull_requests":[]}

**Risk:** Routine

**Complexity:** Simple

**Reason:**
Blue paths only. This is a browser display change with the existing scheduling and health contracts.

**Approach:**
Record the monotonic time of the status sample. Render estimated uptime on Operations countdown ticks. Distinguish the measured value from an estimate. On short desktop screens, group warnings across the available width and reduce vertical spacing without hiding data.

**Verification:**
Use intercepted Chromium journeys to check elapsed seconds, pause and resume, reset, missing and failed samples, exact network reads and visible Relay statistics with three warnings. Verify wrapping and access to diagnostics. Run dashboard harnesses, focused tests, selector, Redline and workflow. Full suites run in hosted CI only.

**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

At `6bec51e5`, a controlled browser clock advanced eleven seconds without changing uptime. The next status changed the value after thirty seconds. A later 503 left the previous value in place. The server already computes elapsed time for every status request. Only the browser needs to change.

The status handler records the browser's monotonic time when it receives a reading. The existing Operations countdown adds elapsed seconds to the reported uptime. Turning off automatic checks shows the measured value. Invalid samples and failed status requests clear it.

The task owner added desktop layout coverage. At 1490 × 728 CSS pixels, the original Relay metrics started at 730 and ended at 799. Three stacked warnings took 109 pixels. The additional scope stays within the same routine browser files.

At widths of at least 1100 pixels and heights up to 900 pixels, warnings share the available width and the Operations cards use less vertical spacing. Font sizes, controls, source order and the separate Relay view are unchanged.

## Evidence

The Chromium journeys passed, including a restart to zero, rollover into the next hour, absent, negative and nonnumeric values, status failure, pause, recovery and unchanged request counts. In a separate real-time Chromium run with intercepted responses, the warning stayed visible while estimated uptime advanced from 20m 22s to 20m 33s with 19s left. No requests occurred in those eleven seconds. A simulated restart reset uptime to 3s on the next three-request check.

All 79 isolated dashboard and flag checks passed, as did the wake-health harness, diff check and workflow. Redline reported BLUE. The selector requires full hosted CI before merge.

After the CSS change, Chromium verified all five statistics in the viewport with three warnings at 2000 × 996, 1490 × 728 and 1366, 1280 and 1100 × 720. At 1490 × 728 the metrics ended at 634 and the closed panel at 709. The warning links still opened diagnostics. Width and warning wrapping checks passed down to 320 pixels. The original uptime and network journeys passed again.

## Result review

Independent architect review passed for uptime at dashboard `15454d0c`, browser checks `8e7f6800` and guide `6f0bd90a` over `6bec51e5`. The reviewer confirmed the sample reset, invalid readings, pause and resume behavior and unchanged request count. The estimate assumes continuous service until the next status reading.

Independent architect review passed the combined change at dashboard `333527f1`, browser checks `65a27102`, guide `6f0bd90a` and Work Record `39e51671` before verdict notes. The reviewer confirmed that the layout preserved font sizes, controls, data and request behavior. The 1490 × 728 preview shows all three warnings, Inventory, System Health, all five Relay statistics and collapsed diagnostics. Longer warnings or shorter windows may require scrolling.

The implementing developer verified the added requirement against the original private task-owner wording and retains the isolated checkout pending publication authorization and hosted CI. No installed files changed.
