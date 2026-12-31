# Report destination wake registration outcomes on saved-move failures

<!-- agent-workflow:start -->
**Outcome:** A saved-move failure reports whether the fixture started a destination wake registration and observed an HTTP response.
**Target:** The saved Claude wake and mailbox move test on `938c9163`.
**Scope:** The existing saved-move test, its shared fixture's in-process HTTP observer, and the dashboard sessions test's SQL capture.
**Constraints:** Preserve the original assertions, coverage, request behavior, and deadlines. Report no request bodies or credentials. No production changes, hosted rerun, or timing-pilot changes.
**Completion criteria:** At the existing state assertion, report zero starts, a refused HTTP status, or a started request with no observed response distinctly.
**Requirement baseline:**
{"source":"item:v1:optimize-developer-test-loop","outcome":"A saved-move failure reports whether the fixture started a destination wake registration and observed an HTTP response.","scope":"The existing test and its shared fixture's in-process HTTP observer.","constraints":"Preserve the original assertions, coverage, request behavior, and deadlines. Report no request bodies or credentials. No production changes, hosted rerun, or timing-pilot changes.","completion_criteria":"At the existing state assertion, report zero starts, a refused HTTP status, or a started request with no observed response distinctly."}
**Behavior changes:**
[{"classification":"coverage-only","target":"task-context.scope","before":"The existing test and its shared fixture's in-process HTTP observer.","after":"The existing saved-move test, its shared fixture's in-process HTTP observer, and the dashboard sessions test's SQL capture.","reason":"Repair test instrumentation exposed by the required full CI run. The four-query limit, separate-reader contract, saved-move assertions and caller-visible behavior are unchanged."}]
**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:optimize-developer-test-loop"}],"pull_requests":[]}
**Risk:** Routine
**Complexity:** Simple
**Reason:** Blue test and Work Record paths only. No changed assertion or product contract.
**Approach:** Record the start and status at the fixture's existing registration transport. Add only a destination-scoped diagnostic to the unchanged assertion. Mark the dashboard request's context before the call and filter the SQL observer to that context.
**Verification:** Reuse the saved-move controls and both 100-case hosted inventories. Show that an unrelated matching query triggers the old dashboard failure but does not affect the fixed assertion. Run the dashboard file and local workflow checks. Require normal PR CI before merge.
**State:** Ready for review
<!-- agent-workflow:end -->

The [#545 first attempt](https://github.com/rore/Pallium/actions/runs/52817462748/job/163494592084) reached the correct mailbox and rendered the message once, but the destination had no busy registration. Its retained output does not show whether the registration was sent.

The exact saved-move test passed normally on isolated Windows Python 3.13. The same test failed at the original state assertion under each injected control and printed the expected destination statuses: `[]` for no POST, `[409]` for a refusal, and `[None]` for a POST with no HTTP response observed. These controls check the diagnostics, not the cause of the hosted failure.

The two affected files passed all 100 cases on the initial observer implementation (JUnit SHA-256 `96b5da74d2b7cdc810584e1638fe7764f0ccf37bb541c9b811bb6039528a72ee`). That run started before the per-request record refinement. The normal case and all three diagnostic controls were verified separately on the final diff.

Self-review confirmed that the existing completed-response list, assertions, test inventory, and HTTP calls are preserved. The assertion reports only statuses for destination registrations started during the first moved wake turn. Each request updates its own record, so overlapping requests cannot overwrite each other's status. Diff, import boundaries, Redline, and local workflow checks passed. The selector requires normal full off-machine CI when published.

The [run after reopening](https://github.com/rore/Pallium/actions/runs/52914639083) passed all 100 affected cases on each Linux version but failed an unchanged dashboard test on Linux 3.12. Its process-wide SQL listener counted a fifth query, a `relay_deliveries` read outside the four-query sessions handler. The additional test-only change narrows the observer to the request without changing the database, handler, or query-count contract.

An isolated control injected a matching SQL statement outside the request context. The unmodified dashboard test failed with `5 == 4`; the fixed test passed with the same injection. All 78 dashboard HTTP tests passed on isolated Windows Python 3.13. Diff, import boundaries, Redline, and local workflow checks passed. The full PR lane remains required.

The [normal CI run on `836f3151`](https://github.com/rore/Pallium/actions/runs/52917185842) passed both Linux versions and Windows smoke. Both Linux reports matched all 178 affected test IDs without missing, extra, duplicate, or skipped cases. GitHub's PR summary showed a cached old base, but its synthetic merge had `76a928e5` and `836f3151` as parents and matched local tree `9b7cbf34`. The [governance run](https://github.com/rore/Pallium/actions/runs/52917185813) rejected the rewritten requirement baseline. Restore that baseline exactly and record the instrumentation refinement as coverage-only.
