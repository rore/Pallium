# Compare full hosted Linux suites for #495

<!-- agent-workflow:start -->
**Outcome:** Compare full Linux test outcomes and bounded Relay acquisition timing on the exact #495 base and head.
**Target:** Dispatch-only diagnostic branch for `6b756d7b` and `1de47de0`.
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
