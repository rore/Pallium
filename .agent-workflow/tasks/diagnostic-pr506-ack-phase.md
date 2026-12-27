# Trace ACK before the Relay runner on Linux 3.12

<!-- agent-workflow:start -->
**Outcome:**
Measure where the #506 ACK capacity case spends time before worker submission in the hosted Linux 3.12 suite.

**Target:**
Exact #506 head `a5081e5432b26b9028755e3d7cdaab05ec1f1c34`, tree `51c8c50d8f5d6b696883f13eb9ee72a9df5db8c9`.

**Scope:**
One diagnostic branch, one branch-only GitHub Actions job, and one test-scoped pytest observer.

**Constraints:**
No production or required CI changes, no assertion or deadline changes, and no secrets, request bodies, installed service access or live delivery actions.

**Completion criteria:**
Archive exact source and dependency identity, pytest status and bounded phase evidence. If the target passes, report that the hosted stall did not recur and leave required CI red.

**Requirement baseline:**
{"source":"work-record-initial","outcome":"Measure where the #506 ACK capacity case spends time before worker submission in the hosted Linux 3.12 suite.","scope":"One diagnostic branch, one branch-only GitHub Actions job, and one test-scoped pytest observer.","constraints":"No production or required CI changes, no assertion or deadline changes, and no secrets, request bodies, installed service access or live delivery actions.","completion_criteria":"Archive exact source and dependency identity, pytest status and bounded phase evidence. If the target passes, report that the hosted stall did not recur and leave required CI red."}

**Relationships:**
{"schema_version":1,"sources":null,"pull_requests":[]}

**Risk:** Elevated

**Complexity:** Simple

**Reason:**
The new workflow path is unclassified. Limit it to a single push branch, read-only repository access, an ephemeral Linux runner, and a short-lived diagnostic artifact.

**Discovery:**
[#506 Linux 3.12](https://github.com/rore/Pallium/actions/runs/52094963428) timed out in the original ACK capacity assertion after HTTP entry but before the recorded AnyIO submission. A private Windows control passed on the exact tree. A 650 ms pause before body receipt reproduced the original assertion and missing submission marker.

**Material assumptions:**
The Linux target needs normal suite context to expose load-dependent timing. If it does not recur in one run, retain the evidence and stop. A marker after the client timeout is not evidence that the client received the ACK.

**Plan:**
Reuse the two-checkout pattern from the prior Relay GC diagnostic. Check out the immutable #506 SHA separately, assert its tree and clean state, and load `tests/diagnostics/test_ack_phase_probe.py` from the diagnostic checkout as a pytest plugin. Enable the observer only for the exact failed node. Capture body read/receipt, route entry, runner submission and response start, wall/thread CPU, bounded generation-two events, and the test's own unchanged assertion. Use the normal Linux 3.12 dependency install, worker configuration and test order. Omit only suite-wide fail-fast so another failure cannot hide the target. Export a separate JSON phase report, JUnit, dependencies, runner identity and pytest status. Trigger one diagnostic run without changing `main`, #506 or required checks.

**Verification plan:**
Validate the exact source and branch-only trigger before push. Preserve normal test entry, synthetic loopback and disposable databases; no credentials in the checkout. Confirm the observer is inactive outside the target. Use the existing isolated passing and fault-injection controls. Inspect the one hosted artifact and classify the exact test result and last phase.

**Plan review:**
Pending independent review.

**Approvals:**
Not required at this risk level.

**State:** Blocked
<!-- agent-workflow:end -->
