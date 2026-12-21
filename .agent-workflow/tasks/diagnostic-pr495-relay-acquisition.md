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
**State:** Ready to implement
<!-- agent-workflow:end -->
