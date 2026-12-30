# Follow health warnings and find recorded work

<!-- agent-workflow:start -->
**Outcome:**
People can follow changing health warnings and find the original work or saved memory they need.

**Target:**
Operations in the Pallium dashboard.

**Scope:**
Browser scheduling and presentation, Relay diagnosis, History and memory interactions, dashboard tests and guide.

**Constraints:**
Check Operations after 15 focused seconds with three sequential reads per cycle. Keep Relay at 30 seconds. Preserve opt-in checks, focus and visibility pauses, scope, redaction, feature gates and server behavior. Use isolated fixtures only.

**Completion criteria:**
Automatic checks update and clear counted warnings across short focus periods. Diagnostics explain actions and uncertainty. Users can choose an exact workspace, find a match, read its context and return, or inspect stored memory evidence on desktop and phone.

**Requirement baseline:**
{"source":"work-record-initial","outcome":"People can follow changing health warnings and find the original work or saved memory they need.","scope":"Browser scheduling and presentation, Relay diagnosis, History and memory interactions, dashboard tests and guide.","constraints":"Preserve opt-in checks, focus and visibility pauses, read budgets, scope, redaction, feature gates and server behavior. Use isolated fixtures only.","completion_criteria":"Automatic checks update and clear counted warnings across short focus periods. Diagnostics explain actions and uncertainty. Users can choose an exact workspace, find a match, read its context and return, or inspect stored memory evidence on desktop and phone."}

**Behavior changes:**
[{"classification":"requirement-change","target":"task-context.constraints","before":"Preserve opt-in checks, focus and visibility pauses, read budgets, scope, redaction, feature gates and server behavior. Use isolated fixtures only.","after":"Check Operations after 15 focused seconds with three sequential reads per cycle. Keep Relay at 30 seconds. Preserve opt-in checks, focus and visibility pauses, scope, redaction, feature gates and server behavior. Use isolated fixtures only.","reason":"The task owner selected 15 seconds for Operations after comparing intervals.","impact":"Up to 12 automatic health reads per focused minute instead of six, with no overlap or polling while paused.","alternatives":"Keep the reviewed 30-second Operations wait.","authority":{"scope":"task","name":"task-owner"},"approval":{"by":"user","reference":"Operations interval selection after browser comparison","verbatim":"[Private approval text retained in the local evidence record]"}}]

**Relationships:**
{"schema_version":1,"sources":null,"pull_requests":[]}

**Risk:** Routine

**Complexity:** Moderate

**Reason:**
Blue paths only. The browser has several interacting views and asynchronous reads.

**Discovery:**
On `0eba0446` Operations starts a new 30-second wait on every focus event as documented. Changing failure counts leaves static warnings unchanged. Relay mixes immediate actions with technical evidence. History sends partial workspace input as an exact filter and shows only the start of each result. Memory details lead with internal identifiers.

**Material assumptions:**
The dashboard projections provide the counts, redacted content and scopes needed. If a specific delivery or session cannot be identified, show the limitation and use existing filters. Stop before changing backend contracts.

**Plan:**
Retain remaining Operations time while paused. Keep the three sequential reads and Relay inspection rules. Show warning counts and actions before technical detail. Add direct Inventory links and a workspace picker, matching excerpts, context and return controls. Lead saved memory inspection with content and evidence. Update guidance and browser tests. No protected behavior contract edits.

**Verification plan:**
Warning counts, focus transitions, recovery and read counts → intercepted Chromium, plain-language renderer and wake-health harness.
Filtering, detail and context, empty and failed reads, keyboard use, Unicode and responsive layouts → intercepted Chromium in the separate design candidate.
Regression checks → focused dashboard tests, selector, Redline and workflow. Full suite runs off the production machine in hosted CI.
Dashboard priority and reader cancellation → run the dashboard tests on AnyIO 4.16 and 4.17. Check that held workers still count, background requests obey their limits, and Relay progresses before releasing workers and awaiting cancellation.
Relay capacity and cancellation regressions exposed by the same AnyIO update → run the capacity test file in isolation on both versions. Preserve the drain, permit, and custody assertions. Model a detached caller explicitly in the closed-loop fault test.

**Plan review:**
Self-review against dashboard contracts, read budgets and existing browser tests. Only Operations resumes remaining focused time. Relay retains a fresh wait.

**Approvals:**
Not required at this risk level.

**Exceptions:**
—

**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

`fix/dashboard-journeys` starts at `0eba0446`. In isolated Chromium, three 20-second focus periods produced zero checks. A continuous 30 seconds then cleared the warning. A prior automatic check changed the failed count from two to one without changing the warning text. The original incident's server responses are unknown.

The task owner approved resuming the countdown after focus and visibility pauses. Operations now accumulates focused time across those pauses. Switching dashboard views, starting a check or disabling the option resets the wait. The summary counts both failed and deferred wakes. Warnings show the counts, keep the action links and clear stale guidance on unavailable data.

The first review covers only warnings and the countdown. The separate design prototype links to supplied sessions, groups advice ahead of technical detail and adds Inventory shortcuts, workspace filtering, match excerpts, context navigation and evidence-first memory inspection. It is preserved separately for design review, outside this diff. The broader task remains open.

After the initial review the task owner selected 15 seconds for Operations. Separate the two intervals, update the label and guide, and check pause, resume, interruption and recovery at the new boundary. The risk classification is unchanged.

## Evidence

Focused snapshot on `0eba0446`: dashboard `f61d5204`, browser `a91bb256`, renderer `61526aef`, guide `f517601a`. Chromium, both renderer harnesses and diff checks passed. The test verifies a change from two to one, a deferred read and recovery to healthy. After 20 seconds, losing focus and hiding the page both preserved the last ten seconds. There were zero reads during the pauses and three per completed check. Redline reported BLUE with no boundary violations. The selector requires hosted full CI.

The earlier isolated prototype passed Chromium and 79 dashboard and flag tests. That evidence does not qualify the separate design for delivery.

The task owner asked about shorter intervals. In intercepted Chromium, 30, 20, 15 and 10 seconds produced 6, 9, 12 and 18 requests respectively per minute of focused time with immediate responses. Each stayed idle by default and held one in-flight status request without overlap. The [hosted comparison](https://github.com/rore/Pallium/actions/runs/52527101419) measured 730–806 ms for three sequential Operations reads during four bursts, including priority waits. It did not measure sustained polling.

All 79 isolated dashboard and flag checks also passed on the focused snapshot. The workflow checker returned clean. A sustained comparison would need separate hosted validation.

15-second update: dashboard `06ff5727`, Chromium `76c3841a`, guide `7c0ac23f`, renderer unchanged. Chromium verified no reads during 90 seconds unfocused or 90 seconds hidden. After 10 focused seconds the countdown resumed with five seconds left and refreshed once. Four completed cycles in 60 simulated focused seconds produced 12 requests. Relay kept its 30-second wait. Both renderer harnesses, diff and workflow checks passed. Redline remained BLUE. The earlier 79 checks cover the prior snapshot. Hosted CI remains required.

## Result review

Independent architect review passed for the initial 30-second snapshot and Work Record `cd6b25af` before this verdict. The reviewer verified that counts include failed and deferred wakes before the detail limit, stale guidance clears, and only Operations resumes its remaining wait.

Independent architect review also passed the 15-second update above and Work Record `e7898346`. The reviewer checked the displayed interval, resets, pause and resume behavior, separate Relay timer settings and sequential requests against the existing Chromium evidence. Sustained load remains unmeasured. The implementing developer retains `fix/dashboard-journeys` for coordinated publication and hosted CI. Installation and the separate design prototype remain outside this review.

Hosted CI twice failed the unchanged dashboard worker-cancellation regression. On the base revision, the focused test passed with AnyIO 4.16.0 and reproduced the hosted failure with 4.17.0. The newer version waits for the worker before returning native task cancellation; the test awaited cancellation before releasing the worker, so the worker's fixture timeout ended the operation. The test now checks accounting and priority while the workers are held, releases them, then awaits cancellation. All four priority tests passed on each version. Server and dashboard code are unchanged by this follow-up.

The next hosted run reached the background-reader test, which had the same ordering problem. It now checks the reader limit and Relay progress before releasing the reader and awaiting cancellation. All 77 dashboard tests passed on each of AnyIO 4.16.0 and 4.17.0.

The following hosted run exposed the same assumption in Relay capacity tests. Those tests now check capacity and custody before releasing held workers, then verify cancellation. The closed-loop fault explicitly detaches the caller and checks operation drain rather than pooled-thread exit. All 80 capacity tests passed on AnyIO 4.16.0; on 4.17.0, 77 passed in the file run and the three affected closed-loop cases passed after the final correction. No runtime or dependency changes.
