# Isolate two Codex test prerequisites from runner latency

<!-- agent-workflow:start -->
**Outcome:** The Codex projection and malformed native reply tests reach their target behavior when runner latency affects only the prerequisite claim or reservation.

**Target:** The two Codex test suites and their existing test helper.

**Scope:** Use a thread-local logical acquisition clock only for the real prerequisite claim and reservation.

**Constraints:** Keep native SQLite writes, all existing assertions, refusal injection and native-read, release and projection behavior. Leave production clocks, timing tests, CI and #500's expiry change unchanged.

**Completion criteria:** The two archived failures reach their target assertions under a controlled prerequisite delay. Native deadline controls still pass and the normal full hosted checks remain required.

**Requirement baseline:**
{"source":"roadmap/features/harden-relay-wake-reliability.md","outcome":"The Codex projection and malformed native reply tests reach their target behavior when runner latency affects only the prerequisite claim or reservation.","scope":"Use a thread-local logical acquisition clock only for the real prerequisite claim and reservation.","constraints":"Keep native SQLite writes, all existing assertions, refusal injection and native-read, release and projection behavior. Leave production clocks, timing tests, CI and #500's expiry change unchanged.","completion_criteria":"The two archived failures reach their target assertions under a controlled prerequisite delay. Native deadline controls still pass and the normal full hosted checks remain required."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:** Routine

**Complexity:** Simple

**Reason:** The Redline blue test paths use the existing functional-test clock pattern. No protected behavior contract changes.

**Approach:** Use the real SQLite path with the existing millisecond tick pattern in a thread-confined scope, restoring its clock before postclaim projection or native handling. Audit the exact claim and single reservation.

**Verification:** Run the two archived nodes, their refusal controls, and `test_http_claim_native_acquisition_expiry_preserves_pending_delivery`. Contrast the original and corrected tests under a controlled delay in each prerequisite. Run normal full hosted checks on the reviewed composition.

**State:** Blocked
<!-- agent-workflow:end -->

## Evidence

[#500 Linux CI at `40fadfed`](https://github.com/rore/Pallium/actions/runs/52089246619) stopped before the target assertions: 3.12 exact claim returned `relay_busy` after 1,451 ms in connection setup; 3.13 reserve returned `setup_deadline` after 1,189 ms in PRAGMA setup. No expiry code or assertion was shown to fail.

On isolated Windows archives of `b3feba53`, injecting one 1.25 s delay after the exact claim's connection setup reproduced HTTP 503 on 3.12. Injecting it after the reservation's busy-timeout PRAGMA reproduced the retained-registration assertion on 3.13. Both unchanged nodes passed with the test-only clock correction and the same injected delay. Native SQLite still performed the writes.

The affected families passed 14 projection and 21 malformed-reply cases. Both native acquisition-expiry controls passed, including the pre-BEGIN and late-BEGIN boundaries. An unchanged forced-release case also passed. Isolation blocked real network and subprocesses and used disposable profiles and SQLite files. Import boundaries, Blue Redline and Agent Workflow passed locally. Full hosted verification has not been run.
