# Compare the two PR #495 writer refusals on hosted Linux

<!-- agent-workflow:start -->
**Outcome:** Determine whether the two hosted writer refusals recur on the base, candidate, both, or neither under a matched Linux comparison.
**Target:** A temporary dispatch-only ref for PR #495 at `64481e27`.
**Scope:** One hosted comparison of the two affected test files, one base/head pair per original Python lane; diagnostic workflow and this record only.
**Constraints:** Match base and head within each job. Use unchanged source, fixture assertions, deadlines and four-worker execution. Use disposable hosted Linux, no application secrets, and no modification to either PR or required CI.
**Completion criteria:** Verify both source trees, run both arms regardless of test outcome, and retain exact test and writer evidence including any missing target. Interpret non-reproduction as limited to this cohort.
**Requirement baseline:** {"source":"roadmap/features/harden-relay-wake-reliability.md","outcome":"Determine whether the two hosted writer refusals recur on the base, candidate, both, or neither under a matched Linux comparison.","scope":"One hosted comparison of the two affected test files, one base/head pair per original Python lane; diagnostic workflow and this record only.","constraints":"Match base and head within each job. Use unchanged source, fixture assertions, deadlines and four-worker execution. Use disposable hosted Linux, no application secrets, and no modification to either PR or required CI.","completion_criteria":"Verify both source trees, run both arms regardless of test outcome, and retain exact test and writer evidence including any missing target. Interpret non-reproduction as limited to this cohort."}
**Risk:** Elevated
**Complexity:** Simple
**Reason:** Uses the primary CI path on a disposable branch so GitHub can dispatch it. The normal CI path on main and all PR branches stays unchanged; this temporary ref has no PR or deployment job.
**Discovery:** Both original Linux jobs failed before reaching the relevant invariants. The exact nodes passed separately on base and head in local Linux; no further serial local rerun is useful. GitHub's normal CI has no focused paired input. Reuse the dispatch-only ref approach from the #484 comparison.
**Material assumptions:** `ubuntu-26.04` offers both exact Python patches. Both source trees have identical Python packaging, tests under comparison and Relay server sources. Same runner within each job ensures matching runtime and dependencies but cannot guarantee original CI scheduling.
**Plan:** Replace `.github/workflows/ci.yml` on the temporary ref with a manual workflow gated to that branch and hosted runners, with read-only contents, separate clean checkouts with no persistent credentials, and exact source commit and tree guards. Run the full affected Codex retained wake file under Python 3.12.16 and the Relay E2E file under 3.13.18. In each job install the ordinary CI extras once, record versions, and run base then candidate serially with native deadlines and four pytest workers. Use separate temporary homes and databases and keep logs and JUnit; mark the diagnostic failed if either arm fails. No retry or change to the required CI workflow on main is implied.
**Verification plan:** Check manual-only ref guard, exact trees, shared dependencies, separate disposable profiles, both arms and test pass/fail status aggregation. Examine JUnit and existing writer diagnostics for each original node. A sampled run cannot establish the full-suite cause.
**Plan review:** Agent technical review: see Plan review below.
**Approvals:** Not required at this risk level.
**State:** Ready for review
<!-- agent-workflow:end -->

## Plan review

Independent pre-edit review cleared the bounded design against base `6b756d7b` and candidate `64481e27`. Same-runner controls, exact tree checks, disposable profiles and the scope limit are appropriate. Review the actual workflow before publishing. The existing base full CI is separate evidence: Linux 3.12 passed and Linux 3.13 stopped on an unchanged Hermes case.

## Implementation

The diagnostic workflow uses the existing CI workflow path for dispatch on the temporary ref. Each job checks out and verifies both published inputs, then runs the paired cohort with shared dependencies and separate profiles. Each arm has its own test timeout, log, and JUnit output.

Local YAML checks verified the dispatch-only guard and the unconditional artifact step. Bash syntax passed. A mocked run observed both arms execute and the comparison exit nonzero when the base arm failed.

## Result review

Independent pre-dispatch review cleared the workflow after strict setup errors and both pipeline statuses were handled explicitly. The hosted samples are needed to complete the comparison.
