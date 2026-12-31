# Remove unused mailbox setup from the Claude custom-port test

<!-- agent-workflow:start -->
**Outcome:** The custom-port test verifies binding and duplicate-hook behavior without seeding an unused mailbox.
**Target:** `test_setup_pins_custom_port_without_duplicate_hooks` on `938c9163`.
**Scope:** The hook loader in `tests/test_claude_wake_instance_isolation.py` and its custom-port call.
**Constraints:** Keep all assertions and other callers' mailbox setup. No production change, CI rerun, or timing-pilot change.
**Completion criteria:** The original custom-port test passes without calling the mailbox seeder, and the affected test file still passes.
**Requirement baseline:**
{"source":"item:v1:optimize-developer-test-loop","outcome":"The custom-port test verifies binding and duplicate-hook behavior without seeding an unused mailbox.","scope":"The hook loader in `tests/test_claude_wake_instance_isolation.py` and its custom-port call.","constraints":"Keep all assertions and other callers' mailbox setup. No production change, CI rerun, or timing-pilot change.","completion_criteria":"The original custom-port test passes without calling the mailbox seeder, and the affected test file still passes."}
**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:optimize-developer-test-loop"}],"pull_requests":[]}
**Risk:** Routine
**Complexity:** Simple
**Reason:** Blue test and Work Record paths only.
**Approach:** Let the custom-port test load the real hook without seeding a mailbox. Preserve the loader's default for other callers.
**Verification:** Run the exact custom-port test with the seeder forbidden, then run the affected file in isolation and check the diff and local workflow. Require normal off-machine CI before merge.
**State:** Ready for review
<!-- agent-workflow:end -->

The retained [#546 Linux 3.13 first attempt](https://github.com/rore/Pallium/actions/runs/52822061508/job/163510162836) stopped before the custom-port assertion. The unused mailbox seed exhausted the 100 ms session-lock budget before the first native lock attempt (`pre_attempt_deadline`). The cause of the elapsed setup time is unknown.

The exact test passed with `_save_mailbox` patched to raise if called. All 13 cases in the affected file passed on isolated Windows Python 3.13 (JUnit SHA-256 `b839c59f936453109590b56efc43b459cd9e50673929297618cb1769a4bcc74a`). Self-review confirmed that both setup calls and all binding, port, and duplicate-hook assertions remain intact; other hook loader callers still seed a mailbox. Import boundaries, Redline, and local Agent Workflow passed. No hosted job was rerun.
