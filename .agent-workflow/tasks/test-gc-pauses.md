# Keep full garbage collections out of timed tests

<!-- agent-workflow:start -->
**Outcome:** Hosted test runs no longer fail because Python's full garbage collection stops a timed Relay request, or because a test helper mistakes a send's own wake signal for the one it is watching.

**Target:** `tests/conftest.py` and the `signalled` helper in `tests/test_claude_wake_consumer.py`.

**Scope:** In hosted runs on Python 3.12 and 3.13, start full collections only between tests, one every 50 tests, and restore the thresholds at the end of the session. Settle signals already on their way before the helper resets the signal file.

**Constraints:** No change to product code, deadlines, assertions, test selection, worker count, required checks or workflows. Nothing is frozen, so cycles are still reclaimed during the run. Local runs and child processes keep Python's own collection.

**Completion criteria:** No full collection starts inside a test in the hosted Linux suites on 3.12 and 3.13, peak memory and elapsed time stay near main's, and the required hosted checks run unchanged and pass.

**Requirement baseline:**
{"source":"roadmap/features/harden-relay-wake-reliability.md","outcome":"Hosted test runs no longer fail because Python's full garbage collection stops a timed Relay request, or because a test helper mistakes a send's own wake signal for the one it is watching.","scope":"In hosted runs on Python 3.12 and 3.13, start full collections only between tests, one every 50 tests, and restore the thresholds at the end of the session. Settle signals already on their way before the helper resets the signal file.","constraints":"No change to product code, deadlines, assertions, test selection, worker count, required checks or workflows. Nothing is frozen, so cycles are still reclaimed during the run. Local runs and child processes keep Python's own collection.","completion_criteria":"No full collection starts inside a test in the hosted Linux suites on 3.12 and 3.13, peak memory and elapsed time stay near main's, and the required hosted checks run unchanged and pass."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:** Routine

**Complexity:** Simple

**Reason:** Test support only. Redline classifies both paths as blue.

**Approach:** Raise only the threshold for full collections, and let a pytest hook around each test start one every 50 tests in the process that runs them. The threshold changes when a process starts its first test, so the process that only hands out tests keeps its own setting. Young collections stay as they are. In the helper, drain the wake registry before resetting the signal file's time.

**Verification:** Count full collections inside and between tests with and without the hosted setting. Measure pauses, peak memory and elapsed time on hosted Linux 3.12 and 3.13 against main. Force the helper race with a delay. Run the normal hosted checks.

**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

**Cause.** Late in a hosted run a worker holds 1.4 to 1.9 million live objects, and one full collection takes up to several seconds. It runs on whichever thread allocates next. When that is a Relay request with a limit of about half a second, the request returns `relay_busy` with `setup_deadline`, and an unrelated test fails. Which test fails changes from run to run.

**Policies compared** in [run 52250854034](https://github.com/rore/Pallium/actions/runs/52250854034), 10,372 tests, four workers, no `-x`. Ranges are per worker.

| Policy | Python | Failed | Full collections inside tests | Longest | Peak memory (MB) | Dead objects at the end | Suite time |
|---|---|---|---|---|---|---|---|
| main | 3.12 | 5 | 92 to 111 | 3.8 s | 1,628 to 3,195 | up to 0.27 million | 876 s |
| main | 3.13 | 1 | 81 to 93 | 3.6 s | 2,953 to 3,487 | up to 0.07 million | 842 s |
| Freeze once after collection | 3.12 | 1 | 183 to 267 | 3.7 s | 3,014 to 3,210 | up to 0.05 million | 597 s |
| Freeze once after collection | 3.13 | 0 | 97 to 106 | 3.5 s | 3,007 to 3,232 | up to 0.16 million | 592 s |
| Collect and freeze before every test | 3.12 | 0 | 1 to 12 | 23 ms | 3,339 to 4,783 | up to 10 million | 667 s |
| Collect and freeze before every test | 3.13 | 0 | 0 | none | 3,176 to 4,367 | up to 8.2 million | 843 s |

Both freezing policies are rejected. Freezing once leaves the long collections inside tests. Freezing before every test keeps dead objects until the process ends.

**Selected policy.** A local sample of 202 Relay tests started 11 full collections inside tests without the hosted setting and none with it; four ran between tests. With two workers and with none, each process that ran tests had no full collection inside a test, nothing frozen, and Python's own thresholds back at exit. The process that only handed out tests never changed its thresholds. Fifty tests is an interval, not a limit on time or memory. Hosted measurements are reported on the pull request, so that adding them does not restart its checks.

**Signal helper.** A send signals by itself on another thread. If that touch lands before the helper resets the file's time, the action under test finds a signal already sent and adds none, and the helper reports a missing signal. This failed `test_a_lost_stop_answer_strands_neither_the_next_mail_nor_the_one_after[after]` once on hosted Python 3.12, with no long collection involved. With a 0.3 s delay in the send's own signal the failure occurs every time without the change and never with it.
