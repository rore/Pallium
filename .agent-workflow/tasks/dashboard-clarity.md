# Dashboard clarity

<!-- agent-workflow:start -->
**Outcome:**
People can scan service health and follow a Relay exchange without reading long explanations.

**Target:**
Pallium dashboard, Operations and Relay.

**Scope:**
Review and redesign the two views, their labels, layout, status interpretation and inspection interactions. Update dashboard tests and user guidance.

**Constraints:**
Keep existing API, data boundaries, delivery and mutation semantics, keyboard access and feature gates. Leave Evaluation content for later. Use isolated fixtures only.

**Completion criteria:**
Show problems before inventory, distinguish unavailable evidence from healthy or empty states, and make it easy to find a session, follow messages, understand delivery and clear filters at desktop and phone widths. Protect foreground service performance from dashboard activity.

**Requirement baseline:**
{"source":"work-record-initial","outcome":"People can scan service health and follow a Relay exchange without reading long explanations.","scope":"Review and redesign the two views, their labels, layout, status interpretation and inspection interactions. Update dashboard tests and user guidance.","constraints":"Keep existing API, data boundaries, delivery and mutation semantics, keyboard access and feature gates. Leave Evaluation content for later. Use isolated fixtures only.","completion_criteria":"Show problems before inventory, distinguish unavailable evidence from healthy or empty states, and make it easy to find a session, follow messages, understand delivery and clear filters at desktop and phone widths."}

**Relationships:**
{"schema_version":1,"sources":[],"pull_requests":["https://github.com/rore/Pallium/pull/529"]}

**Behavior changes:**
[{"classification":"requirement-change","target":"task-context.completion_criteria","before":"Show problems before inventory, distinguish unavailable evidence from healthy or empty states, and make it easy to find a session, follow messages, understand delivery and clear filters at desktop and phone widths.","after":"Show problems before inventory, distinguish unavailable evidence from healthy or empty states, and make it easy to find a session, follow messages, understand delivery and clear filters at desktop and phone widths. Protect foreground service performance from dashboard activity.","reason":"User added service performance to dashboard acceptance.","impact":"Limit dashboard reads and check foreground impact in isolation.","alternatives":"Keep the existing periodic requests, which consume shared resources while idle.","authority":{"scope":"task","name":"task-owner"},"approval":{"by":"user","reference":"Dashboard performance follow-up","verbatim":"[Private approval text retained in the local evidence record]"}}]

**Risk:** Elevated

**Complexity:** Moderate

**Reason:**
The application, documentation and tests are blue. A proposed separate hosted load check adds an unclassified workflow path. Reassess and review before changing CI.

**Discovery:**
The completed dashboard workspace in roadmap/features/add-dashboard-operations-and-relay-workspace.md and docs/dashboard.md calls for simultaneous map, messages and inspection. The shipped work lookup and tall graph push messages below the fold. The countdown only refreshes health. Session lifecycle filters the directory, not message participants. Operations puts inventory above issues and can report health despite Relay attention or stale data.

**Material assumptions:**
Existing projections supply enough facts. Where data is partial, show its limits. Frontend scheduling and query tuning alone cannot protect Relay. Keep existing request and success contracts, storage, Relay admission, worker configuration and protected contracts. Only dashboard reads can yield to foreground writers.

**Plan:**
Lead Relay with a timestamped message list and clear filter scope. Group sessions and map with the list, preserve detailed evidence and move optional controls behind disclosure. Lead Operations with health, surface warnings, group secondary diagnostics. Keep existing endpoints and explicit actions.
Remove default periodic reads. Serialize health reads. Limit optional polling to the visible, focused view in Operations and Relay. Keep history, memory and evaluation requests scoped to their views.
In `app/dashboard.py`, reuse one activation observation per endpoint and the existing read-only reservation batch per response. Restrict identity work to groups with claimable deliveries and preserve hidden siblings. Page before joining generations. Reduce redundant summary scans and compute trace evidence for pending candidates only. Preserve exact totals, redaction, ordering, snapshots and warning semantics. Stop before schema, shared service or incompatible API changes.
Use the existing diagnostic runner for synchronous dashboard database reads. Keep the two diagnostic permits, existing health routes and explicit writes unchanged. Limit counts and sorting to narrow keys on payload-heavy searches. Verify filtered pagination, empty pages, cancellation and concurrent Relay progress. Stop if this needs a shared service change.
After measured overlap: let the browser opt in to low-priority reads. Use the existing local Relay writer signal without acquiring it. Use dedicated read-only, unpooled connections for direct file-backed SQL so the interrupt callback cannot leak to a writer. Interrupt expensive direct SQLite reads, release the reader, and report temporary unavailability to the browser under contention. Preserve existing API behavior for callers without the preference. Never intercept mutations or change shared pool settings. Test pre-admission refusal, interruption, reader cleanup, stale data, a succeeding write and recovery. Avoid the unused owner scan on memory open.
The workspace selector uses only ranked containers. Let it request `include_summary=false` on the overview so searches skip global session and message aggregates. Keep the default response unchanged and verify equivalent facets. Use the same dedicated reader for browser metrics via the existing MetricsStore factory parameter. Verify cancellation and partial health reporting.
Review fixes within the original application scope: start the timeline read transaction before selecting the page, compare the page generation with the batched owner observation, report unknown scheduling and interrupted health checks, and reload only the session directory on lifecycle changes. Keep activation outside the transaction. Cover a concurrent ACK, owner move, interrupted refresh and stale directory responses.
Validation follow-up: the ordinary PR suite excludes slow tests. The existing Relay load job runs on a schedule only. Proposed `tests/test_dashboard_relay_load.py` and `.github/workflows/dashboard-relay-load.yml`: one serial slow test on a time-limited hosted Ubuntu runner for dashboard PRs. Use read-only repository permissions, no persisted credentials or external data, and disposable SQLite files. Keep required CI and release routing unchanged. Stop before CI edits for independent plan review and scope confirmation.

**Verification plan:**
Health and warning accuracy → isolated browser responses for normal, incomplete, failed and recovered reads.
Relay inspection and navigation → browser checks for filters, empty results, long content, reply navigation, keyboard access and responsive layout.
High-volume connection patterns → review dashboard responses from a disposable paired backup. Check readability, coverage, and navigation in Chromium. Keep private data out of repository artifacts.
Existing dashboard contracts → affected dashboard checks, selector and workflow checks. Full application validation runs off-machine before publication.
Service impact → browser request counts, delayed responses, visibility and view transitions, and a bounded foreground comparison in a disposable app.
Projection cost and safety → instrument SQL and pool holds on a disposable pair, add HTTP regression checks in `tests/test_dashboard.py` and verify existing snapshot, activation, identity and lifecycle cases. Foreground concurrency gates remain off-machine.
Hosted comparison → warm synthetic data, alternate baseline and active blocks, check each send, claim, ACK and readback, report latency distributions and throughput, verify deferrals and recovery. Keep timing interpretation separate from deterministic lifecycle assertions. Investigate reproducible regressions before merge.

**Plan review:**
Agent technical review: independent architecture review of the hosted plan for `ff276e6c` and the Work Record amendment, 2026-12-29. Approved the two-file GRAY/Elevated scope. The reviewer verified the schedule-only smoke and split-file constraint. Use one bounded loopback HTTP test with matched warmed blocks, a real disconnect, successful reads under load and post-burst recovery. Compare aggregate latency and throughput manually. Leave required CI unchanged. See Result review for the separate application corrections.
Self-review against docs/designs/dashboard-operations-relay-ux.md and the existing dashboard tests. Keep reachability, delivery and task completion distinct. The added dashboard projection and test paths are blue. Use the read accessor already used by Relay, no cross-request cache, no changes to native action ownership or writer transactions.

**Approvals:** Not required at this risk level.

**Exceptions:** —

**State:** Blocked
<!-- agent-workflow:end -->

## Implementation

Second review corrections: give directory failures their own status and clear it after a successful retry. Preserve timeline notices. Split the hosted measurement into peak writes, mixed exchanges with intervening lookups, and lookups only. Require successful timelines overlapping foreground completions in both mixed and read-only traffic. Release the disconnect gate in cleanup, remove the SQL listener only after the server and operations drain, and surface abandoned-request exceptions on the test thread.

Review corrections: one timeline transaction covers page, deliveries, endpoint generations and collision evidence. The later OpenCode owner check requires the page generation. Unknown scheduling and interrupted checks no longer report healthy. Directory lifecycle changes keep the timeline and inspector intact. The hosted slow test uses a temporary HTTP server, the existing test fixture without lifespan workers, synthetic split stores, two foreground callers, two browser clients and a real TCP disconnect. Its small sample tails are descriptive. Pool checkout includes connection setup and waiting.

Implemented browser admission, read-only connections, a shared SQL budget and cooperative interruption. Canceled workers retain exclusive browser access until they exit. The workspace selector skips unused totals, and metrics use the same reader. The public overview still includes totals by default. Failed automatic reads preserve the previous timeline. Operations and Query Activity flag incomplete results.

Query and admission checkpoint: combined summary counts, narrowed collision and trace candidates, reused per-page activation, reduced repeated payload scans and routed dashboard database GETs through the existing diagnostic runner. Concurrent turns still slowed in a bounded comparison on the isolated pair. Add cooperative interruption within dashboard-owned reads. The dashboard and its browser journey remain blue. Review limit: the local writer signal cannot observe another process or all read-only Relay activity.

Large-database performance follow-up: instrumented the dashboard and supporting operations through the real app with an isolated archive pair. Found repeated wake reads using native ownership, broad SQL and shared pool use. Revise the frontend-only plan within the existing performance criterion. Limit changes to `app/dashboard.py`, `tests/test_dashboard.py`, `docs/dashboard.md` and this record. Do not infer foreground safety from a single read or change persistent indexes here.

Real-data follow-up: check the latest and dense message windows with an isolated copy of a paired backup, no live listener or background workers. Mask text and identities for visual review. Address observed crowding in the existing dashboard, browser journey and guidance. Keep the performance and full-suite gates.

Active-page refresh follow-up: change `app/dashboard.html`, `tests/dashboard_clarity_ui.mjs`, the existing extracted JS harnesses if needed, `docs/dashboard.md` and this record. Use page visibility and window focus. Test switching applications, hiding mid-check, resuming without catch-up bursts, and protecting Relay inspection and loaded history. Keep the 30-second opt-in interval because active requests share service capacity.

User requested a hands-on usability pass. Review rendered screens with realistic data on an isolated HTTP app. Exercise navigation, loaded and empty results, selection, inspection, explicit actions, and narrow layouts. Verify UI against service responses and address observed presentation and interaction gaps within the existing scope. Inspect Evaluation last. The active-read performance and off-machine validation gates still apply.

Performance follow-up: the first redesign still started nine requests every ten seconds, including two raw skip queries and unused activity counts. The three diagnostic endpoints share capacity. The same dashboard, browser test and documentation paths cover this change. A browser can prevent unnecessary calls; it cannot guarantee a free active read at every database size.

Direct user request. Isolated branch from `7591772c`. Files: `app/dashboard.html`, `tests/dashboard_clarity_ui.mjs`, `tests/dashboard_plain_language_renderer.mjs`, `tests/dashboard_relay_deep_link_ui.mjs`, `docs/dashboard.md`, and this record. No installed service interaction.

Initial isolated browser review confirmed that the first message was below a 920px viewport. Replaced the tall stack with a session list, message timeline and map with an inspector. Made delivery status, sender runtime, snapshot time and partial windows explicit. Moved health ahead of inventory and linked specific warnings to supporting details. First pass passed all four existing JavaScript harnesses. Follow-up: tighten the overview and check responsive navigation and failed reads.

Combined the duplicate processing and recent-failure refreshes. Added compact inventory, disclosure for diagnostics, responsive navigation and a single filter reset. Reviewed the final page with synthetic records. Left Evaluation reports and gating unchanged.

Performance changes: keep loaded snapshots on tab switches. Check health serially, with a 30-second opt-in timer after completion only while Operations is visible. Open optional panels to request their data. Use the existing newest-first skip query once for both windows. A populated timeline only reads 25 messages and their participants. Fetch directory, workspace counts, work references and traces on demand. Updated the deep-link harness to assert stale requests stop before the next read. No service or database changes.

## Evidence

The [second comparison](https://github.com/rore/Pallium/actions/runs/52505908037) at `1b5f515c` reported a pass, but its server log contained `RuntimeError: deque mutated during iteration` during disconnect cleanup. Reject that pass. All 16 peak dashboard queries deferred. Successful timeline overlaps came from later lookups. Send p95 was 19.80–25.79 ms active versus 15.85–18.29 ms off. One active journey p95 reached 107.93 ms. These are short samples with possible contention. The updated directory retry journey and deep-link harness passed. The revised hosted test collected locally. No local load run.

Hosted [first comparison](https://github.com/rore/Pallium/actions/runs/52505278209) at `123cd895`: 256 measured journeys completed. All targeted dashboard queries deferred during write bursts. Each of the four timeline probes succeeded during read-only traffic. The assertion requiring a foreground completion inside a successful timeline interval failed at the HTTP client. Readback latencies clustered near 45 ms. Disconnect coverage did not run. Move interval measurement to the service at ASGI body send, enable TCP_NODELAY on the pre-bound test socket, distinguish burst overlap from successful concurrent responses, and include directory and summary probes between bursts. Keep the successful timeline requirement.

After the application review: 75 dashboard and flag tests passed, including a real WAL ACK during the browser and ordinary timeline reads and a new owner after a scope change. Chromium passed stale directory response, retained inspection, unknown and degraded scheduling, interrupted failed status and queue checks, and recovery. All four JavaScript harnesses passed. The new slow test collected locally and runs only off-machine. The first hosted 3.13 suite stopped in unrelated Claude wake fixture setup: the initial turn succeeded and session-state file lock setup hit `pre_attempt_deadline` before the first native lock attempt. No dashboard read in that fixture. Windows smoke passed. Workflow advisory: the original Work Record and code shared the first commit. The record was created before implementation.

Backend follow-up on `7591772c`: `app/dashboard.py` blob `6c6a22bf`, HTML `9ac8ca36`, browser test `e9e77782`, Python dashboard test `ecc3d0b5`. The dashboard and flag files passed 72 cases. The metrics, operational preview, summary cancellation and standalone mount checks passed 94 cases before the final summary percentile and budget cleanup. Strengthened the interruption test (`b5b430a9`) to hold an actual HTTP turn inside its transaction and observe `SQLITE_INTERRUPT`, connection closure, deferral, turn completion and recovery. That test and nine cancellation, standalone and memory visibility checks passed on the final revision. All four extracted JavaScript checks passed. The final Chromium journey verified the background header, workspace request, deferred summary, retained timeline and interrupted metrics sequence. The isolated HTTP walkthrough passed with the background reader enabled, including explicit edits and undo. `git diff --check` passed.

Isolated high-volume profiling showed fewer SQL statements for directory, timeline, summary and workspace searches. The collision plan uses parent primary-key lookups. Session ordering still scans and sorts. Exact timeline totals and summary counts still scan messages. Direct dashboard reads released their connections and made no observed Relay writes. Context and Query Debug can record primary events.

Foreground comparison: warmed isolated HTTP routes via ASGI transport. Started a turn during each targeted SQL statement in alternating order. All foreground turns completed and all competing browser requests deferred. Latency remained variable. Private measurements establish interruption only.

Base `7591772c`, dashboard blob `47527636`, browser journey blob `6bb63a32`, renderer blob `c72c0d24`, deep-link harness blob `b6340841`. `node tests/dashboard_clarity_ui.mjs` with Playwright 1.62.1 and isolated Chromium passed at widths 320–1440. The test intercepts all requests and rejects writes. It covers missing health responses, a Relay-only warning, ordinary pending, filters, keyboard selection, reply navigation, paging, escaping, long content, empty/error/retry states and mobile navigation. All four dashboard JavaScript harnesses passed. `git diff --check` passed.

High-volume review: verified the copied database pair including WAL files, then used the service routes in process without lifespan workers. Selected the latest page and the most connected 25- and 200-message windows at page boundaries. Replayed masked responses in Chromium and inspected desktop and phone screenshots. Checked Operations layout with the archive totals. This cannot establish current health, load or latency. Disposed of both database copies.

The dense pages exposed overlapping counts, very small labels and repeated session names across workspaces. Default busy maps to one session and its peers. Keep all pairs available. Separate direction from receipt, add workspace context to repeated names, and show how much of the matching history is loaded. In the optional full graph, keep labels readable at initial zoom, hide dense badges and retain directional details on focus. Lines can still overlap and explicit Fit can shrink labels. Verified all peer counts in both directions against the projected records, distinct choices in the sampled windows, filtered message counts after keyboard selection, and no horizontal overflow. The browser regression covers a generic hub, long and repeated names, bidirectional traffic, narrow layouts and no new reads during exploration. Reran the browser checks after the final direction wording change.

Active-page refresh: separate opt-in controls share a single timer. The browser journey simulated visibility and focus transitions and advanced virtual time for both views. No polling while hidden or unfocused, no catch-up burst, and no overlap when changing views during a slow automatic read. Verified a new message appears, a failed read retains the last snapshot, a late response preserves selection, and paging or editing pauses polling. Reviewed the rendered controls on desktop and phone. Confirmed the selection pause notice in the interactive preview.

Hands-on review: inspected Chromium screenshots and exercised the page against a disposable HTTP app with 15 sessions, 32 messages, 28 history records and three memories. Confirmed the two expired deliveries matched the warning, loaded the second page, followed the reply, filtered to its four exchanges, attached, looked up and detached a work reference, cancelled a rename, saved it and restored the name. Checked history pagination, context, no matches, memory inspection, empty search, Query Debug and Evaluation with no reports. Reviewed desktop, tablet and phone layouts. A separate read-only preview uses sample data.

The first walkthrough exposed unreadable graph labels and a clipped reply. Show connection rows for larger groups, offer the full map on expansion and give the inspector room when reading. Arrange related sessions together and route long lines between rows. Dense or manually moved maps can still overlap. Use the list for unambiguous pairs. Edited history filters now clear stale rows. The renderer race test previously required an inverted page range. It now checks the empty-page message and rejects an older response containing a row. Surrounding messages show chronological text and keep technical details available. Fixed phone table clipping and exercised memory expansion from the keyboard.

Evaluation review only: the two tracking cards repeat the same status and all-time event count. The count measures lookup activity. It cannot establish downstream task effect. Missing offline reports were shown as unavailable. A failed report request can still leave loading or old content. Leave the separate Evaluation redesign and its report contracts for later.

In Chromium with synthetic responses and Evaluation off, the base Operations page started 13 API requests and issued 60 more over a simulated idle minute. The revised page started three and issued zero more. Browser assertions also cover delayed responses across multiple intervals, hidden startup, hiding mid-check, recovery, on-demand diagnostics, snapshot reuse, and a direct Relay load with Evaluation enabled.

Foreground check: disposable loopback app, isolated primary and Relay databases, queue-only wake, three synthetic sessions, eight messages, warmed HTTP clients. Six rounds, alternating order. Start a foreground `/relay/turn` alone, with the three serial Operations reads, or with the Relay snapshot. Before deferring directory and workspace reads, median turn times were 15.58 / 21.67 / 28.11 ms respectively. With the single message-page request, medians were 19.47 / 29.50 / 58.70 ms. No errors. The client and server ran in one process. The samples varied widely and do not establish a causal difference between versions or predict production latency. They show that active reads can still coincide with slower turns.

A separate client process repeated the same bounded HTTP comparison with the revised requests. Median turn times were 24.88 ms alone, 37.95 ms during Operations and 53.25 ms during Relay. Each condition had six samples. This is a small overlap check on synthetic data, not a load test. The optional MCP endpoint was unavailable in the test environment. Only the HTTP path was measured.

`tests/test_dashboard.py` and `tests/test_dashboard_flags.py` passed all 63 cases using temporary databases and an in-process client. One dependency deprecation warning. Workflow check clean, Redline blue, no import boundary violations.

## Result review

Agent technical review: independent architecture delta review of PR #529 on 2026-12-29.
Reviewed revision: `123cd895` and measurement update `1b5f515c`.
Verification adequacy: hold. The reviewer confirmed the original application corrections and accepted the separate hosted workflow. Directory recovery could leave a stale error. The disconnect listener could be removed during dispatch, and peak deferrals could be masked by successful read-only probes. Corrected those issues above. Pending delta review, hosted comparison and exact-head CI. No release clearance.

Independent dashboard review of `ff276e6c` application blobs: hold. The reviewer found a possible inconsistent timeline during an ACK, stale wake qualification after a move, incomplete health shown as healthy and unnecessary timeline queries on directory changes. The reviewer found the dedicated file reader and cancellation ownership sound. Require regression checks and delta review. Task cancellation does not prove disconnect handling. Include successful reads, recovery, shared diagnostics and foreground tails in the hosted comparison.

The release owner accepted coordination and retains merge and installation after the exact reviewed head is green. Two earlier deliveries precede this rollout. The release owner confirmed the need for matched hosted comparison if the existing job cannot run the candidate. Redline preflight for the approved job returned GRAY with no boundary violations.

Draft [PR #529](https://github.com/rore/Pallium/pull/529) at `ff276e6c`, based on `8ddbf184`. The base update left the dashboard blobs unchanged. The split-store activation, reservation batching and HTTP interruption tests passed after the update. Redline BLUE, workflow clean, no import violations. The developer owns review fixes, CI follow-up and coordination with the release owner before merge.

The task owner authorized merge and installation after review and validation. Independent technical review and rollout coordination requested. Use the draft PR for the full non-slow suite with MCP, including the native reconciliation collision test. Representative concurrency validation and a clean installation target are required before rollout. Keep `feat/dashboard-clarity` with the implementing developer for review fixes and delivery. The completed dashboard roadmap item describes the previous delivery. This follow-up leaves its status unchanged.

Proposed performance gate: compare identical warmed runs with the dashboard closed, idle, auto-refreshing and manually browsing from multiple clients. Include bursts, cancellations, slow reads, concurrent sends, claims, ACKs and read-only Relay traffic. Use the supported split file layout: `AppConfig.resolved_relay_sqlite_url` rejects a shared file. Measure turn and delivery p50/p95/p99, error and busy rates, throughput, pool waits, WAL growth, CPU and dashboard deferrals. Require zero additional failures, no leaked readers or permits, no foreground progress dependency on browser completion and no reproducible latency or throughput regression beyond baseline variation. Check that dashboards recover when traffic subsides. If these fail, reconsider isolation before release. Worker limits and local writer checks cannot isolate other processes, disk or CPU. Service-owned wake health, traces, work references, status and queue reads remain shared. Persistent indexes or shared admission changes need a separate risk assessment.
