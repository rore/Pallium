# Compare the three latest #495 Relay acquisition failures

<!-- agent-workflow:start -->
**Outcome:** Compare Relay acquisition evidence for the three failed Linux nodes on exact base and candidate revisions.
**Target:** Dispatch-only diagnostic branch for #495 head `1de47de0` and base `6b756d7b`.
**Scope:** One same-runner pair per original Python lane, restricted to the three affected test files with timing enabled only for the three exact nodes.
**Constraints:** No change to PR #495, required CI, product source, test assertions, deadlines or retry policy. Use no application secrets, separate disposable profiles/databases, original four-worker setting and shared dependencies within each job.
**Completion criteria:** Both arms run, log exact source and versions, preserve each target outcome, and report bounded acquisition timing including successful samples when there is no refusal.
**Requirement baseline:** {"source":"roadmap/features/harden-relay-wake-reliability.md","outcome":"Compare Relay acquisition evidence for the three failed Linux nodes on exact base and candidate revisions.","scope":"One same-runner pair per original Python lane, restricted to the three affected test files with timing enabled only for the three exact nodes.","constraints":"No change to PR #495, required CI, product source, test assertions, deadlines or retry policy. Use no application secrets, separate disposable profiles/databases, original four-worker setting and shared dependencies within each job.","completion_criteria":"Both arms run, log exact source and versions, preserve each target outcome, and report bounded acquisition timing including successful samples when there is no refusal."}
**Risk:** Elevated
**Complexity:** Simple
**Reason:** Temporary workflow at the main CI path and test-only timing overlay on disposable hosted runners.
**Discovery:** All three failed before their target behaviors after a Relay turn acquisition refusal. Shared Python and fixture sources are identical. Claude uses the shared client storage for its own test router. The earlier paired workflow is reusable; the existing split observer already measures pool and driver spans plus wall and thread CPU on refusal.
**Material assumptions:** The same hosted image and exact Python versions are available. The paired cohort will not reproduce the full-suite scheduling environment. Observation can alter timing, and a GC overlap is not causal proof.
**Plan:** Reuse the reviewed paired workflow on a new diagnostic-only ref. Run all three full files on both arms, retaining the exact targets and no fail-fast so all are observed. Verify immutable checkouts first; apply the same narrow test-only overlay to each arm. Reuse the existing acquisition observer and its refusal output; enable split timing for only the exact three nodes, report the slowest successful acquisition per target at teardown, and count natural GC overlap by same vs other thread for observed acquisition samples. Do not issue extra storage calls. Confirm exact target and timing presence in JUnit; preserve both arms even if one fails.
**Verification plan:** Verify branch guard, shared sources and dependencies, capped output, teardown, status aggregation, and unchanged deadlines/assertions. Review exact JUnit outcomes and timing from both arms. Compare observed subphases and CPU/GC; treat non-reproduction as limited to the sampled cohort.
**Plan review:** Agent technical review: independent pre-edit GO for the bounded overlay; verify exact JUnit targets, slowest-success samples and same/other-thread GC counts without modifying refusals or deadlines.
**Approvals:** Not required at this risk level.
**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation and checks

The diagnostic checks the clean, exact source trees before applying the same two test-support files. It runs both arms even after a test failure and validates the three exact JUnit samples separately from pytest's status. The observer leaves the original refusal intact, records at most four refusals and one slowest successful acquisition per target, and removes its GC callback at fixture teardown. Counts identify collections completing during an observed window, not the cause of a delay.

Python AST, YAML guard, Bash syntax and diff checks passed. A synthetic control observed a successful acquisition and an unchanged refusal, counted same-thread and other-thread collections, removed the callback, and validated all three sample properties through the JUnit reader. Independent pre-dispatch diff review cleared the overlay and immutable source checks.

## Hosted results

[The diagnostic](https://github.com/rore/Pallium/actions/runs/50827504955) verified both exact source trees, applied the same observer overlay and ran all four arms. Both jobs used SQLite 3.46.1 and SQLAlchemy 2.1.10. Each arm passed 208 tests without skips, including all three exact targets.

| Python | Base | Candidate |
| --- | --- | --- |
| 3.12.16 | 208 passed, 102.66 s | 208 passed, 102.26 s |
| 3.13.18 | 208 passed, 80.92 s | 208 passed, 84.05 s |

All 12 exact target samples had complete split timing and zero recorded refusals. Their slowest successful acquisitions ranged from 0.561 to 1.298 ms wall. Three had one same-thread GC completion and none had another-thread completion. The slowest sample was a main Claude case with 0.492 ms of thread CPU and 0.895 ms wall in pool checkout. Neither that sample nor the observed GC completions explain the original full-suite stalls.

Independent final review confirmed both immutable tree identities, the four complete JUnit reports, all 12 exact target samples, and no refusals. The diagnostic is complete. Required application CI and stock-host qualification remain with #495.

## Attempt-2 follow-up

One additional matched dispatch compares `6b756d7b` with `9907b045`. Each original Linux lane runs only its exact failed node, on both immutable trees with the same image, dependencies, worker setting and separate disposable state. Use the unmodified fixtures and existing server logging, without the old observer overlay. Preserve logs and JUnit even when a node fails. A pass in this small cohort cannot qualify the required full suite or rule out an interaction with that load. This readout informs a reliability investigation; #495 remains held, with no third full retry and no test, deadline, or product changes.

## Full selection with reduced inter-test concurrency

The exact-node comparison passed all four executions. Two full required attempts on unchanged `9907b045` failed at different Relay setup or local-gate deadlines with four pytest workers. The same tests passing alone supports testing inter-test pressure; it does not establish runner contention as the cause.

For the newly assigned diagnostic, run the complete non-slow PR selection on exact candidate `9907b045` once per original Linux version. Compare against the retained four-worker attempts. Change only pytest-xdist worker count to two, equally for both lanes. Preserve `tests/`, fail-fast, test-internal threads and concurrent fixtures, assertions, production deadlines, dependency installation and MCP preflight. Match the observed Ubuntu image family and Python patch versions; log runner and dependency versions so drift can be reported. No overlay, special retry, skipped nodes or required-workflow change. Retain both JUnit reports, durations and logs.

Success means both full lanes complete without failures or errors, with comparable test counts and required concurrency tests present. This gives evidence for a separate, reviewed Linux worker-count change in the required workflow. It cannot turn #495 green itself. If either lane fails, stop and give the failure as the blocker; no second diagnostic or release PR.

Independent plan review: GO for the bounded diagnostic. A pass cannot establish that four-worker pressure caused the previous failures. The archived required logs identify GitHub merge commit `84797e05`, whose tree is exactly the candidate tree `a0aa2d17`. The diagnostic checks out that candidate tree directly. Keep each result scoped to its runner and dependency versions.
