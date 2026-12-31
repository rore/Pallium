# Keep Relay stats refresh from starving during routine writes

<!-- agent-workflow:start -->
**Outcome:** A Relay summary refresh can finish during ordinary Relay traffic.
**Target:** Operations browser requests to `/dashboard/api/relay/summary`.
**Scope:** Keep the existing priority and resource bounds; stop discarding an admitted summary just because a Relay writer starts.
**Constraints:** Keep read-only SQLite access, one browser reader, its deadline, actual SQLite contention handling, and the last-good dashboard state. No live configuration or install changes.
**Completion criteria:** The summary finishes over committed data while a real WAL writer is held, and genuine busy, cancellation, and deadline paths remain bounded.
**Requirement baseline:**
{"source":"item:v1:add-dashboard-operations-and-relay-workspace","outcome":"A Relay summary refresh can finish during ordinary Relay traffic.","scope":"Keep the existing priority and resource bounds; stop discarding an admitted summary just because a Relay writer starts.","constraints":"Keep read-only SQLite access, one browser reader, its deadline, actual SQLite contention handling, and the last-good dashboard state. No live configuration or install changes.","completion_criteria":"The summary finishes over committed data while a real WAL writer is held, and genuine busy, cancellation, and deadline paths remain bounded."}
**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:add-dashboard-operations-and-relay-workspace"}],"pull_requests":[]}
**Risk:** Routine
**Complexity:** Simple
**Reason:** Dashboard-only read policy using the existing SQLite WAL and browser reader limits.
**Approach:** Let the bounded summary finish once admitted. Keep writer priority before admission and the progress handler for deadline, cancellation, and real SQLite busy handling. Use one committed snapshot for the summary counts, and derive its recent delivery count from the already-fetched latency rows to remove the timestamp scan from the all-time count. No schema change.
**Verification:** Use `tests/test_dashboard.py` for committed counts, held writer, admission, deadline, busy and cancellation; run the existing browser and Dashboard Relay load checks and the repository's full non-slow PR CI. Compare paced mixed foreground traffic in the disposable fixture and verify the installed Operations dashboard after the guarded restart.
**State:** Ready for review
<!-- agent-workflow:end -->

The isolated caller-surface regression reproduced a typed 503 after a
Relay writer started during an admitted summary. The cause of the
installed warning has not been attributed.

The follow-up copied-database comparison used managed expiry and the
real HTTP routes. With the current guard, the covering message index
alone left all three mixed refreshes at 503; SQLite reported interruption
while the writer was active. In disposable runtime-only variants, the
summary finished all three refreshes with increasing counts either with
or without the index. These short runs establish the targeted mechanism.
They do not qualify the foreground tails or identify the installed 503
stage.

The anonymized split-database probe also verified exact totals and atomic
reply linkage. The unindexed variant reproduced the 0/3 versus 3/3 refresh
result. Claim p95 was higher in one small uneven sample (26 to 108 ms).
The indexed range seek returned identical counts but did not improve whole
request latency in its separate smoke comparison. The owner authorized
implementation, merge, and guarded installation of the dashboard fix.
Use the no-schema candidate first. Compare its refresh and foreground
behavior before rollout.

## Evidence

All 80 dashboard tests passed on the candidate application diff,
including the held-writer regression, both deadline cases and the
24-hour boundary and missing-parent counts. The full non-slow suite
and paced comparison run in PR CI. The change does not alter the
remaining dashboard reads or the browser refresh schedule.
