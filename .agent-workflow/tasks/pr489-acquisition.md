# Diagnose the PR #489 Linux acquisition deadline

<!-- agent-workflow:start -->
**Outcome:** Attribute a reproduced native Relay acquisition failure to measured setup, driver, cleanup, residual, and natural same-thread GC time, or report incomplete evidence.
**Target:** Manual diagnostic ref `diagnostic/pr489-acquisition`; failed CI run `50752203522`, source commit `88fb0122837629b6f65c56c99efca50652a0a356`, tree `b76e649b759bff4db8b5a5ea6bf164ad8e84933b`.
**Scope:** Extend the test-only recorder and dispatch one diagnostic with two Linux jobs. Overlay only the recorder and its fixture wiring on the failed source.
**Constraints:** Keep the failed runs and required CI gates. Preserve native deadlines, assertions, test selection, fail-fast, worker count, dependency setup, and Python patches. No product or PR changes, forced collection, GC tuning, broad local suite, or installed access.
**Completion criteria:** Focused probes verify accounting, bounds, and cleanup. Hosted jobs record exact source and probe identity before running. Report a measured result, non-reproduction, or explicit evidence gap.
**Requirement baseline:** {"source":"December 21 isolated PR #489 diagnostic assignment","outcome":"Attribute a reproduced native Relay acquisition failure to measured setup, driver, cleanup, residual, and natural same-thread GC time, or report incomplete evidence.","scope":"Extend the test-only recorder and dispatch one diagnostic with two Linux jobs. Overlay only the recorder and its fixture wiring on the failed source.","constraints":"Keep the failed runs and required CI gates. Preserve native deadlines, assertions, test selection, fail-fast, worker count, dependency setup, and Python patches. No product or PR changes, forced collection, GC tuning, broad local suite, or installed access.","completion_criteria":"Focused probes verify accounting, bounds, and cleanup. Hosted jobs record exact source and probe identity before running. Report a measured result, non-reproduction, or explicit evidence gap."}
**Relationships:** {"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:fix-opencode-plugin-reliability"}],"pull_requests":[]}
**Risk:** Elevated
**Complexity:** Moderate
**Reason:** The main CI workflow path is red-zone; this manual branch cannot qualify a PR. The test-only instrumentation must preserve the failing behavior and remain bounded.
**Discovery:** Both failed jobs checked out the pinned merge commit on Ubuntu 26.04, one on Python 3.12.16 and one on 3.13.18. Both reported CPU-heavy time in `setup_pragma`, but no native SQLite error or cause attribution. Previous focused instrumentation measured a different node.
**Material assumptions:** Same-thread GC start and stop callbacks are observable throughout native acquisition on these standard CPython builds. Unpaired, overflowed or missing measurements must be marked incomplete. Dependency resolution and hosted image revision may vary.
**Plan:**
- Reuse `tests/conftest.py` and `tests/codex_wake_setup.py`. Keep existing diagnostics by default. Add an opt-in for both Linux CI versions. Attribute wall and thread CPU to existing nested spans, cleanup, and outer residual. Record bounded natural GC intervals against the active same-thread span, ignoring semantic acquisition clocks. Restore callbacks and wrappers at fixture teardown.
- Use focused deterministic tests in `tests/test_sqlite_write_retry.py` for the probe. Exclude those additions from the hosted overlay so test selection stays exact.
- Reuse the dispatch-only CI path on a separate ref. Verify the pinned checkout and print the overlay changes and file identities before the original Linux jobs run. Obtain independent architecture delta review before publishing or dispatching.
**Verification plan:**
- Probe preserves outcomes → focused exact failure, timing, limit, callback/wrapper restoration and clock-gate tests.
- Exact comparison → verify source Git identity and static workflow parity with the original Linux lanes, then inspect one hosted run and both JUnit receipts.
**Plan review:** Agent technical review: the independent cross-PR triage traced the current deadline boundary and prescribed this test-only, same-thread GC and nested setup discriminator. No deadline or worker tuning was recommended. Exact implementation needs independent delta review before dispatch.
**Approvals:** Diagnostic publication and one dispatch are authorized by the scoped task-owner direction.
**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

Change the shared test fixture, recorder, focused recorder tests, and manual diagnostic workflow only. Preserve the separate product worktrees.

## Evidence

- The source checkout and tree match both failed lanes. The tree also matches the PR head. The workflow uses Ubuntu 26.04 with Python 3.12.16 and 3.13.18. Static comparison passed: same dependency setup, default non-slow selection and four workers, `-x`, and per-lane JUnit. The dispatch overlays only the two test helpers. Focused test additions stay outside the hosted checkout.
- Twenty-one focused tests passed. The recorder observes real SQLAlchemy setup and cleanup; synthetic callback sequences test generation, duration, same-thread filtering, cap, and incomplete evidence without forcing GC. Tests verify restoration of callbacks and wrapped SQLAlchemy methods. Import-linter and diff checks passed. Redline reports the expected CI workflow path; this branch has no PR.
- The recorder distinguishes nested execute and driver time, measured reset/rollback and session close, and the remaining interval. The residual includes other acquisition code and recorder overhead. The GC callbacks show overlap on the acquiring thread; an incomplete split or a non-reproducing run cannot assign a cause. The workflow logs its exact dependency versions and runner image may differ within the pinned family.

## Result review

Agent technical review: December 21 independent architecture GO for measurement only. The reviewer confirmed the pinned overlay and original suites, bounded thread-local callback with cleanup, and non-additive nested timing.

Reviewed revision: base `b4d2ad24`; workflow `9808148c923d584680aa506df737312427702f66`, recorder `35baa9c73960dc8e8e89af710d57cfda71267c6e`, fixture `184f08afdc09e7cbff3c229b14d3903ba2a3f6ea`, and focused tests `ac605cbf45ff2bf2c8874a50d533fe58f304bd13`. All four reviewed blobs matched before publication.

Verification adequacy: The focused checks and workflow parity support dispatch of one hosted run. Incomplete measurements or non-reproduction are inconclusive. The diagnostic cannot satisfy the required PR check.
