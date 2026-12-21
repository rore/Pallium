<!-- agent-workflow:start -->
**Outcome:** The architect routinely challenges unnecessary work against the user's goal.
**Target:** Pallium architect guidance.
**Scope:** roles/architect.md and this Work Record.
**Constraints:** Preserve required behavior, safety, verification and role boundaries. No new review gate.
**Completion criteria:** The guide asks about necessity, simpler alternatives and fit to the goal at planning, scope changes and review, and directs the architect to challenge unnecessary work.
**Requirement baseline:**
{"source":"direct-user-request","outcome":"The architect routinely challenges unnecessary work against the user's goal.","scope":"roles/architect.md and this Work Record.","constraints":"Preserve required behavior, safety, verification and role boundaries. No new review gate.","completion_criteria":"The guide asks about necessity, simpler alternatives and fit to the goal at planning, scope changes and review, and directs the architect to challenge unnecessary work."}
**Relationships:**
{"schema_version":1,"sources":[],"pull_requests":["https://github.com/rore/Pallium/pull/498"]}
**Risk:** Routine
**Complexity:** Simple
**Reason:** Both paths are blue. Only the existing architect guidance changes.
**Approach:** Replace the existing simplification bullet with the three questions and a clear action.
**Verification:** Compare the guide with the request and unchanged safeguards. Run the governance lane, Redline and Agent Workflow.
**State:** Ready for review
<!-- agent-workflow:end -->

Invoke the `/agent-workflow` skill to create the Work Record and classify risk, before any code edit. Completed. Self-review found the existing review guidance covers complexity but misses early scope decisions.

Replaced one bullet. Verified the three questions, action and unchanged review boundaries on `6b756d7b`. The governance lane passed locally on Windows with Python 3.13 (`python -m pytest --noconftest -q -n 0`): 22 tests in `tests/test_agent_workflow_ci.py` and 119 reused from `tests/test_test_plan.py` and `tests/test_ci_workflow.py` after checking the tests, selector, workflows and configuration were identical. Redline: blue. Published for review in #498. Future adoption remains to be observed.
