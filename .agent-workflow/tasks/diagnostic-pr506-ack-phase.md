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
Reuse the two-checkout pattern from the prior Relay GC diagnostic. Check out the immutable #506 SHA separately, assert its tree and clean state, and load `tests/diagnostics/test_ack_phase_probe.py` from the diagnostic checkout as a pytest plugin. Enable the observer only for the exact failed node. Capture timing-only markers for the start and end of ASGI body receipt, route entry, runner submission and response start, with wall/thread CPU and bounded generation-two events. Never capture body bytes, parsed payloads, headers, tokens or credentials. Use the normal Linux 3.12 dependency install, worker configuration and test order. Omit only suite-wide fail-fast so another failure cannot hide the target. Export a separate JSON phase report, JUnit, dependencies, runner identity and pytest status. Trigger one diagnostic run without changing `main`, #506 or required checks.

**Verification plan:**
Exact source and branch scope → validate the SHA and tree guards, push filter, and read-only checkout.
Original test and worker count → compare the hosted command and explicitly preserve four xdist workers.
Timing-only evidence → use the isolated controls and inspect the exact target JUnit and bounded phase report.
Stop condition → classify the one hosted result; do not substitute it for required checks.

**Plan review:**
Agent technical review: clean-context scout reviewed `b0245053`. It found the scope, isolation, and stop condition appropriate, subject to explicitly making body markers timing-only and restricting them to the exact node. Those requirements are now in the plan.

**Approvals:**
Not required at this risk level.

**State:** Ready to implement
<!-- agent-workflow:end -->

## Implementation

The exact #506 tree stays in a separate checkout. Only `.github/workflows/pr506-ack-phase.yml` and `tests/diagnostics/test_ack_phase_probe.py` are added to the diagnostic branch.

The failed runner used Python 3.12.16 on `ubuntu-latest`; the diagnostic pins that patch version. It exports just the target's JUnit outcome and suite totals. Raw pytest output and JUnit stay on the ephemeral runner because failure text can include fixture tokens.

## Evidence before launch

The exact #506 test passed with the hosted observer on isolated Windows Python 3.12. The report captured all eight ordered timestamps, including the client return, with 0.624 ms from HTTP entry to runner submission. The separate 650 ms body-read control established the failure signature. Workflow YAML, pinned source tree, branch-only trigger, and four-worker command passed local checks.

## Result review

Agent technical review: the clean-context scout confirmed timing-only collection, an immutable candidate checkout, read-only workflow scope, an explicit four-worker match, and exact module-plus-parameter JUnit selection. The final fixture checks the exact node ID before installing any hooks.

Reviewed revision: `pr506-ack-phase.yml` and `test_ack_phase_probe.py` in the diagnostic branch. Hosted behavior remains unverified before launch.

Verification adequacy: the local run proves the observer emits the required phases; only the single hosted run can test recurrence in the Linux suite.
