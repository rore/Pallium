# Compare full hosted Linux suites for #495

<!-- agent-workflow:start -->
**Outcome:** Compare full Linux test outcomes and bounded Relay acquisition timing on the exact #495 base and head.
**Target:** Dispatch-only diagnostic branch. Completed acquisition comparison: `6b756d7b` and `1de47de0`. Current isolated resource comparison: `6b756d7b` and `307651c7` (see follow-up below).
**Scope:** One matched full non-slow base/head pair on each of the original hosted Python versions. Reuse the three exact acquisition timing targets from run 50827504955.
**Constraints:** Keep required CI, PR #495, application source, tests, deadlines and retries unchanged. Use the same diagnostic overlay and dependencies within a pair, four workers, fresh hosted profiles per arm, and no application credentials.
**Completion criteria:** Both full-suite arms run per lane without fail-fast. Keep exact tree evidence, test exit status, JUnit and bounded timing; report missing evidence or timeouts separately from observed test failures.
**Requirement baseline:** {"source":"roadmap/features/harden-relay-wake-reliability.md","outcome":"Compare full Linux test outcomes and bounded Relay acquisition timing on the exact #495 base and head.","scope":"One matched full non-slow base/head pair on each of the original hosted Python versions. Reuse the three exact acquisition timing targets from run 50827504955.","constraints":"Keep required CI, PR #495, application source, tests, deadlines and retries unchanged. Use the same diagnostic overlay and dependencies within a pair, four workers, fresh hosted profiles per arm, and no application credentials.","completion_criteria":"Both full-suite arms run per lane without fail-fast. Keep exact tree evidence, test exit status, JUnit and bounded timing; report missing evidence or timeouts separately from observed test failures."}
**Risk:** Elevated
**Complexity:** Simple
**Reason:** Changes a temporary hosted workflow at the primary CI path. No change is delivered to required CI or a runtime.
**Discovery:** The exact traces from all four smaller cohorts passed with complete timing and no refusals. Required CI on the same candidate failed during full suites. Reuse the reviewed observer and JUnit validator unchanged.
**Material assumptions:** Same-runner pairing limits environment differences; it cannot reproduce the scheduler exactly. The successful full Linux main lane took about ten minutes. Fresh runners have no production listener or application credentials.
**Plan:** Branch from the previous diagnostic. Change only its dispatch workflow and this record. Preserve exact source guards and identical overlay. Select `tests/` with the existing non-slow policy and four workers; omit `-x` so later nodes contribute evidence after an earlier failure. Allow 16 minutes per arm and 36 minutes per job, retain the second arm after a first failure. Keep profiles and databases separate while avoiding injected Pallium endpoint overrides that would change full-suite default-config checks. Reuse existing bounded samples and artifacts; report both outcome and evidence coverage.
**Verification plan:** Check Bash syntax, branch-only trigger, pinned inputs, unchanged observer and target assertions, and bounded two-arm execution. After hosted completion compare totals, all failures and exact target samples for both revisions and Python versions. Do not treat an instrumented result as required CI.
**Plan review:** Agent technical review: reuse the previous approved observer and pinned source checks. Independent delta review identified the inherited 5-minute arm, 15-minute job, file-only selection and forced endpoint values as the exact settings to replace before dispatch. Review the implemented changes before publication.
**Approvals:** Not required at this risk level.
**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation and checks

The workflow-only delta keeps the previous observer and JUnit validator byte-identical. YAML and Bash checks confirm the dispatch guard, four-worker full non-slow suite, no fail-fast, both arms and bounds. A shell control confirmed inherited Pallium endpoint and SQLite overrides and `PYTEST_ADDOPTS` are cleared. Independent diff review cleared source identity, isolation, result retention and the workflow scope.

## Hosted results

[Run 50829650550](https://github.com/rore/Pallium/actions/runs/50829650550) verified both exact commits and trees. Both Python jobs used SQLite 3.46.1 and SQLAlchemy 2.1.10. All four arms completed within their budgets and uploaded JUnit and logs; each recorded 116 skips and two expected failures.

| Python | Base | Candidate |
| --- | --- | --- |
| 3.12.16 | 9,878 passed, one failed | 9,875 passed, four failed |
| 3.13.18 | 9,877 passed, two failed | 9,874 passed, five failed |

All 12 exact target executions passed with complete timing and no recorded refusal. Their slowest successful acquisitions ranged from 0.735 to 2.146 ms wall.

Two diagnostic setup effects are separable. The workflow exported `BASE_SHA` and `HEAD_SHA` to the checker test's temporary repository, which has no such commits. This failed all four arms at `requirements.baseline_unchanged`. The candidate's longer temporary path made the Claude Unix socket exceed its path limit on both lanes. These are not product comparisons. Future diagnostics should keep pin variables out of the test environment and use equally short pytest roots.

Main additionally had one Claude SessionStart HTTP timeout. The candidate had three OpenCode stock-history failures across the two lanes. `redirect` and `success` each logged a retryable wake refusal (2,670 ms before the attempt and 3,027 ms during setup); `interrupted` failed the one-ACK assertion with no captured acquisition refusal. Two unchanged shared Relay tests also saw 3.13 setup refusals at 1,936 and 2,808 ms. The four recorded refusals spent 1.93–2.89 seconds of acquiring-thread CPU, with no native SQLite errors. No split or GC samples exist for those different nodes. The diagnostic did not reproduce the original three failures or qualify the release.

## Resource qualification plan for #495

Reuse this diagnostic branch for one hosted Linux comparison. Pin main `6b756d7b` and the green #495 head `307651c7` by commit and tree. Keep both candidate source trees intact and apply diagnostic-only fixture additions in disposable copies. Run both arms on the same runner and preserve results independently. This is an isolated release check; it changes no production or protected contract.

- Use the existing OpenCode caller fixture and enrollment clock for 100 concurrently due repairs. Measure peak enrollment concurrency; the three-slot poll cap is not an enrollment cap. One held native lookup must not block healthy sibling repair or an addressed poll. Check all originals re-enrolled exactly once after the refusal, and no native wake from repair alone.
- Compare 0, 1, 100, and 1,000 quiet bindings across the same number of maintenance ticks, with two one-binding controls. Record walks, native reads, requests, timers, CPU, memory, and periodic cadence. The controlled caller measurement accelerates ticks; it does not prove ten minutes of real host idle, host CPU or disk use.
- Use the existing real HTTP/SQLite 1,000-chat / 100-owner test. Preserve the quiet SQL, all 100 `delivered/1`, drain and foreground ceilings. Add two foreground-only samples using the identical turn/send/ACK/reply loop on the same database, and report p95 under the burst and refusal counts. Keep candidate gate failures distinct from baseline failures.

Independent plan review required sealed source and fixture identities, isolated short paths, no checkout pin variables in the test environment, raw logs/JUnit and arm exit codes. The timed repair runs only on the candidate because main has no scheduled-repair path. This run provides bounded caller and real service evidence, not ten-minute stock host or single-owner load measurements. It cannot authorize release by itself.

The comparison reports both bracketing foreground control distributions and the raw burst samples. It does not turn drift or an unequal mix of active and draining cycles into a relative pass/fail rule. The existing absolute foreground and drain requirements still run. The workflow retains the baseline result independently of the candidate result and fails if setup prevents either arm from reporting.

Independent result review cleared this bounded diagnostic after those changes. Validation: the generated Python fixture compiles and preserves the original SQL, drain, foreground and delivery assertions; workflow YAML, Bash and Node syntax passed; one isolated one-chat caller smoke check performed 240 ticks with zero visits, native reads or requests. All resource workloads run on the hosted runner.

### First resource run

[50844980688](https://github.com/rore/Pallium/actions/runs/50844980688) verified both pinned commits and trees. Both HTTP/SQLite arms passed: four quiet SQL statements and 100 `delivered/1` outcomes each. Drain was 5.64 s on main and 5.40 s on #495; maximum foreground cycle was 0.649 s and 0.629 s. Foreground p95 under the burst was 638 ms and 574 ms respectively, versus 25–27 ms without the burst. Zero 503s were seen in the counted retry paths. These are diagnostic control samples, not a passing relative foreground gate.

Across 240 accelerated ticks, 1,000 settled bindings had 240,000 visits on main and zero on #495, with zero Relay requests and native reads on both. At zero bindings both made 240 discovery requests; this is one instance fallback in the accelerated fixture. This is not a stock idle resource measurement.

The candidate repair probe stopped before the workload because the startup tokenless delay and the repair timer shared a deadline. Distinguishing the startup timer at discovery, and the request timer at wait dispatch, leaves the intended repair timer. The corrected isolated fixture smoke passed with all 100 exact repairs and a healthy addressed poll while one native lookup was held; peak repaired enrollment requests was 99. Run only the corrected repair probe off-machine. That peak concerns enrollment requests, not the three-slot addressed poll dispatcher or real server throughput.

### Real HTTP/SQLite repair follow-up

The task owner requested the real-writer contrast on exact `307651c7`. Keep the previous artifacts and dispatch branch. Reuse the caller and its controlled clock: seed 100 first refusals in the fixture, then forward every due enrollment through TCP to the unchanged ASGI app and disposable SQLite pair. Use the real client timers for HTTP; advance only the scheduled repair delay if a retry is needed, and report that separately from wall-clock work. Use the same foreground send/claim/ACK/reply operations and connection for before, during and after controls. Count completed cycles (including failures), elapsed time, and identify the subset overlapping writer activity; a short burst may give too few cycles to establish a relative p95 gate. Record client and ASGI concurrency and dispositions, drain of exact enrollments confirmed in SQLite, and raw samples. Do not change release code or required CI.

Independent plan and implementation reviews approved the bounded dispatch, including isolated TCP and database paths, the repair-only marker on ASGI requests, delay advancement, and foreground overlap accounting. Python, Node, YAML and Bash syntax checks passed. No load was run on the everyday host.

### Repeated burst and relative foreground latency

[The first real-writer probe](https://github.com/rore/Pallium/actions/runs/50847705485) persisted 100 repairs in 493 ms with no refusals, but recorded only one overlapping cycle. Reuse the reviewed harness on exact `307651c7` for 40 serial bursts on one hosted runner. Each repetition uses its own database pair and Uvicorn listener. Preserve the exact 100-enrollment readback, real HTTP, fake seed only, and unchanged runtime deadlines. Measure five foreground-only cycles on each side of the burst using the same client and operations; retain all timing and error records. Count the first cycle with actual ASGI overlap per burst in the primary p95, so a slow burst cannot get extra weight. Compare its nearest-rank p95 to pooled bracketing foreground-only p95 plus `max(10%, 10 ms)`, and report the two controls separately. Require 40 valid overlapping samples, one per burst, for the relative gate; record zero-overlap and failures, never silently drop them. Keep repeat count and host time bounded. This measures synchronized repair contention, not native stock idle or normal mixed user workload.

Independent plan review flagged missing overlap and control drift. Missing samples leave the comparison incomplete, any foreground error fails it, and a difference between before/after p95 larger than the same tolerance leaves the comparison incomplete. The runner records its raw distributions and the verdict separately from the 40 repair tests.

Independent implementation review cleared the batch and summary after making failure-path status capture explicit. Python and workflow syntax passed. Local synthetic summary checks covered pass, latency regression, missing overlap, drift, and refusal. A shell check verified both the batch timeout and summary failure survive their logging pipelines. The 40 real load repetitions run only on the hosted runner.

### Investigate due-repair fan-out

The archived 40-burst trace puts 1,043 ms p95 inside the enrollment span (1,176 ms foreground cycle overall; 192 ms p95 from last enrollment completion to foreground completion). Peak server request overlap was 98–99 in every wave. The due timer launches every eligible `enroll()` directly; the router uses the four-slot shared Relay runner for enrollments and for foreground work. Only `poll` takes the additional three-slot wake gate. The trace does not split worker queue time from SQLite time.

Test the transport-pressure hypothesis without changing the candidate: retain the validated 40-burst harness and exact source, but allow only three actual TCP requests in flight for due repairs via a FIFO in the diagnostic wrapper. Keep the first held lookup, healthy poll, 100 exact repairs, response recording, original client HTTP deadline and before/after controls. Compare with the archived uncapped data and normalize each run by its own controls; runners may differ. Require all enrollments and foreground cycles, track actual start and drain, and report the same predeclared p95 comparison. This probe limits only diagnostic HTTP, not native lookups or production scheduling. A result can justify evaluating a reuse of the existing bounded enrollment workers; it cannot qualify a production patch or a multi-owner aggregate cap.

The independent implementation review caught that a queued request could wait past its original abort. The wrapper now removes it immediately on abort, rechecks the same signal after transfer and counts attempts, queued requests, dispatches, and pre-dispatch aborts separately.

Independent follow-up review cleared the final FIFO. Local checks exercised 100 submissions in order with three slots, including a queued cancellation that did not dispatch, plus zero leaked slots. Node syntax and diff checks passed. The real pressure comparison runs only on the hosted runner.
