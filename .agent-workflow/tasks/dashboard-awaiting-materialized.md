# Stop the dashboard's Codex awaiting query from starving /status

<!-- agent-workflow:start -->
**Outcome:** The dashboard relay summary answers in well under a second on a large real store, so dashboard polls no longer hold the diagnostic lane and /status and /debug/queue/health stay responsive.
**Target:** `app/dashboard.py`, `dashboard_relay_summary_body`, the Codex "awaiting recipient check-in" block.
**Scope:** Compute the awaiting set once through a MATERIALIZED CTE. Take the totals from window aggregates and the detail rows with LIMIT 25, in one statement. Add one regression test.
**Constraints:** Same latest-trace matching, count, oldest and failure semantics, and the same 25-row cutoff in SQL. No new index, no retention change, no limiter change. Diagnostic-lane isolation, a scale test, Codex registration growth and relay WAL size are follow-ups.
**Completion criteria:** On a read-only copy of the affected live relay store, the summary's awaiting statement finishes in under 0.1 s (before: aborted at 20 s), and the whole summary in under 1 s. The regression test fails on the previous code. Dashboard and relay wake health suites pass.
**Requirement baseline:**
{"source":"2026-12-09 local outage; owner request to fix, with manager review","outcome":"The dashboard relay summary answers in well under a second on a large real store, so dashboard polls no longer hold the diagnostic lane and /status and /debug/queue/health stay responsive.","scope":"Compute the awaiting set once through a MATERIALIZED CTE. Take the totals from window aggregates and the detail rows with LIMIT 25, in one statement. Add one regression test.","constraints":"Same latest-trace matching, count, oldest and failure semantics, and the same 25-row cutoff in SQL. No new index, no retention change, no limiter change. Diagnostic-lane isolation, a scale test, Codex registration growth and relay WAL size are follow-ups.","completion_criteria":"On a read-only copy of the affected live relay store, the summary's awaiting statement finishes in under 0.1 s (before: aborted at 20 s), and the whole summary in under 1 s. The regression test fails on the previous code. Dashboard and relay wake health suites pass."}
**Relationships:**
{"schema_version":1,"sources":null,"pull_requests":["https://github.com/rore/Pallium/pull/469"]}
**Risk:** Elevated
**Complexity:** Simple
**Reason:** It fixes a live outage of the service's diagnostic endpoints, so the result needs review before rollout. The change is one read-only query in one function.
**Discovery:** Installed `abb80846`: `/health` returned 200 in 4 ms while `/status` and `/debug/queue/health` hung for more than 120 s; Relay kept working. An owner-run stack dump showed both slots of the 2-slot diagnostic limiter executing the ordered awaiting query at `app/dashboard.py:813`. Its plan drove from 11,856 Codex relay sessions and range-scanned newer traces: 285,327,189 joined row pairs for 5 pending Codex deliveries. The count over the same subquery took 0.09 s under a different plan. Dropping #468's new index on a copy did not help. A plain subquery is flattened back into the same plan. The query dates from #188.
**Material assumptions:** The awaiting set (pending, unattempted Codex deliveries with a newer trace) is materialized in full before the window and the limit. That is bounded by pending Codex mail, not by sessions or traces. If pending Codex mail can reach very large numbers, revisit this together with diagnostic-lane isolation.
**Plan:** Replace the inlined subquery and the four statements with one `select(awaiting, count().over(), min(trace_recorded_at).over(), sum(failed or deferred).over())`, ordered by (trace time, delivery ID), LIMIT 25. Empty results default to 0 and None.
**Verification plan:**
- Plan regression and cap → `test_codex_awaiting_set_is_materialized_and_capped_in_sql`. Empty: count 0, failure 0, oldest None, no details, not truncated. With 27 awaiting deliveries, the only failure is the newest trace, outside the 25 details: it asserts count 27, failure 1, truncated, an oldest age from the oldest trace, the 25 details in oldest-trace order, exactly one awaiting statement with LIMIT, and `MATERIALIZE awaiting` in its plan. It fails on the previous code.
- No regression → `tests/test_dashboard.py` and `tests/test_relay_wake_health.py`.
- Real data → replay the summary's recorded SQL on read-only copies of the live stores.
**Plan review:** Agent technical review: independent Pallium manager, technical review of 2026-12-09 that rejected the first candidate. Materialize the set but keep the 25-row cap in SQL, using window aggregates or the existing totals queries. The first candidate `c0c7e685` read the whole set into Python.
**Approvals:** Approved by user 2026-12-09 08:40 UTC: "review the fix with the manager, then install locally, then merge to main and align local again so it runs main".
**Exceptions:** —
**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

- Mutation check: the new test fails on `origin/main` (no awaiting statement is materialized) and passes on the fix.
- `tests/test_dashboard.py` and `tests/test_relay_wake_health.py`: 172 passed.
- Read-only copies of the live stores, replaying the exact statements of the revision: the awaiting statement takes 0.079 s, its plan includes `MATERIALIZE awaiting`, and it returns the 3 live awaiting rows with total 3. The whole relay summary takes 0.515 to 0.548 s for 28 statements. Before, the ordered query was aborted at 20 s.
- Audit of every GET `/dashboard/api` route plus `/status` and queue health, replayed on the copies: all under 0.52 s. An AST scan found no per-row queries; the only loop is the fixed 3-runtime count. SQL was recorded on an empty store, and the app was not run on live copies, to keep wake machinery away from real pending deliveries.

## Result review

Agent technical review: independent Pallium manager, technical result review of 2026-12-09. GO on the runtime in `579a1d51`. The filter and latest-trace join are unchanged, the window aggregates cover the complete set before LIMIT 25, and empty results keep the old defaults. The test-only additions in `315af549` were reviewed.
Reviewed revision: `315af549` (runtime identical to `579a1d51`)
Verification adequacy: The exact revised replay (awaiting 79 ms, summary 515 ms) and the focused suites (172 passed) support the fix. Live install evidence and hosted CI follow.
