# Make the vector rebuild stall test deterministic

<!-- agent-workflow:start -->
**Outcome:** The rebuild stall test reaches its intended second-batch stall without depending on checkpoint I/O speed.
**Target:** `test_stalled_rebuild_cannot_publish_and_removes_its_files` on `938c9163`.
**Scope:** The existing vector rebuild test fixture.
**Constraints:** Keep real checkpoint publication, SQLite revocation, and file cleanup. No product, workflow, protected-test, or timing-pilot changes.
**Completion criteria:** Verify the first progress checkpoint exists, advance the test clock with the second batch held, and assert that the revoked rebuild cannot publish and leaves no files.
**Requirement baseline:**
{"source":"item:v1:optimize-developer-test-loop","outcome":"The rebuild stall test reaches its intended second-batch stall without depending on checkpoint I/O speed.","scope":"The existing vector rebuild test fixture.","constraints":"Keep real checkpoint publication, SQLite revocation, and file cleanup. No product, workflow, protected-test, or timing-pilot changes.","completion_criteria":"Verify the first progress checkpoint exists, advance the test clock with the second batch held, and assert that the revoked rebuild cannot publish and leaves no files."}
**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:optimize-developer-test-loop"}],"pull_requests":[]}
**Risk:** Routine
**Complexity:** Simple
**Reason:** Blue test and Work Record paths only.
**Approach:** Invoke the Agent Workflow skill before editing. Freeze the coordinator's test clock until the second embedding batch is held. Assert the first checkpoint was committed and its files exist, then advance the clock and keep the original revocation and cleanup checks.
**Verification:** Run the exact stalled-rebuild case and the affected checkpoint test file in isolated state. Before merge, require the normal full PR lane off this machine.
**State:** Ready for review
<!-- agent-workflow:end -->

The retained [Windows 3.13 first attempt](https://github.com/rore/Pallium/actions/runs/52798737001/job/163431034829) logged `progress commit refused` before the second embedding callback. The test's 50 ms clock started before actual checkpoint I/O; the log did not distinguish expiry from a storage fence refusal. No rerun of the hosted failure is needed.

The isolated Windows Python 3.13 run passed the exact case and all 68 tests in the checkpoint file, with no failures, skips, or errors. The test verifies that the first checkpoint is named in SQLite and both generation files exist before advancing the clock. It then revokes the stalled rebuild and checks worker exit, no publication, and file removal. Import boundaries, Redline, and the local workflow check passed. The selector requires the normal full off-machine lane before merge.
