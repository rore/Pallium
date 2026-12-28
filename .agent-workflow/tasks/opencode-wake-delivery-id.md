# RW-041: Put the exact Relay delivery ID in OpenCode wake notices

<!-- agent-workflow:start -->
**Outcome:**
An OpenCode Relay wake gives the agent the exact delivery reference for a reply or read-only trace.

**Target:**
OpenCode V2 native wake notice and its exact marker checks.

**Scope:**
The OpenCode V2 plugin and its wake lifecycle tests.

**Constraints:**
Keep existing wake authority, delivery custody, service APIs, hook ACK ownership, and existing saved notices compatible. Do not include payload, receipt, or claim token in the native notice.

**Completion criteria:**
The native notice includes the verified delivery ID, delegates substantive work to Relay context, and supports an exact trace when that context is missing. A notice whose ID conflicts with metadata never authorizes a claim or ACK. Existing exact wake settlement and ordinary prompts still work.

**Requirement baseline:**
{"source":"roadmap/features/add-wake-first-relay-delivery.md#RW-041","outcome":"An OpenCode Relay wake gives the agent the exact delivery reference for a reply or read-only trace.","scope":"The OpenCode V2 plugin and its wake lifecycle tests.","constraints":"Keep existing wake authority, delivery custody, service APIs, hook ACK ownership, and existing saved notices compatible. Do not include payload, receipt, or claim token in the native notice.","completion_criteria":"The native notice includes the verified delivery ID, delegates substantive work to Relay context, and supports an exact trace when that context is missing. A notice whose ID conflicts with metadata never authorizes a claim or ACK. Existing exact wake settlement and ordinary prompts still work."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:add-wake-first-relay-delivery"}],"pull_requests":[]}

**Risk:** Elevated

**Complexity:** Simple

**Reason:**
The plugin is outside a Redline blue zone and its marker checks participate in wake settlement. No API or storage change.

**Discovery:**
The installed native wake metadata holds an exact delivery whose trace reports one durable ACK. The agent's reply and trace used an unrelated, nonexistent ID. The durable user-facing wake text contains no ID. The plugin adds a separate transient Relay block and the incident does not establish what survived in each model request.

**Material assumptions:**
The host retains the submitted native notice text. If qualification shows the host strips or alters the delivery reference, do not claim native qualification.

**Plan:**
Submit the reserved ID in the durable notice alongside short missing-context guidance. Match new notice text against its metadata everywhere that currently matches the bare notice; still recognize already-stored bare notices using the existing exact fences. A recognizable but unproven new notice must not fall through to ordinary pickup. Do not infer a target from a session, guess an ID, or redirect a failed reply.

**Verification plan:**
Exact notice, no payload or tokens, one ACK and idle settlement → V2 singleton/batch fixture and isolated stock OpenCode wake journey.
Malformed or mismatched metadata cannot authorize a claim → V2 singleton fixture negative controls.
Stored legacy wake recovery and ordinary pickup → existing V2 plugin controls.
Whole-change application validation → full off-machine application suite selected by `scripts/test-plan.py`, with the repository's required CI checks before merge.

**Plan review:**
Agent technical review: independent plan review on `9a6c1c6e`, GO with explicit missing/malformed marker, legacy and custody coverage. Text and metadata must agree at each authority-bearing check. Legacy text alone confers no authority. Native host retention still needs qualification.

**Approvals:**
Not required at this risk level.

**Exceptions:** —

**State:** Blocked
<!-- agent-workflow:end -->

## Implementation

The reservation-derived ID is now visible in the native notice. The plugin checks its agreement with metadata before using the notice in an exact custody path. New malformed notices cannot fall through to ordinary pickup. Stored bare notices retain their existing exact recognition.

## Evidence

- Production read-only incident check: the failed reply and trace used an ID different from OpenCode's recorded wake. The real delivery traced as `delivered/1`. No cross-service mismatch or lost mail was established.
- `git diff --check`, import boundaries, Redline, and the local Agent Workflow check passed. The whole-change selector requires full application validation, which must run off the production machine.
- Seven focused V2 cases passed, including native notice text/metadata agreement, no claims for mismatched or missing metadata, legacy consumer reentry, ordinary pickup, one ACK per attached delivery, and idle settlement.
- Isolated stock OpenCode 2.6.7 passed the issue-gate, unattended wake, quiet successor, and host restart journey. The final run passed in 83.66 seconds: the test extracted the exact ID from the native notice, traced it via the Relay API, and replied using the same ID without a receipt. The reply linked to the original message. The wake reached one durable ACK and its first successful native idle.
- Two real-HTTP continuation controls failed at promotion/admission in the first candidate run; the same tests failed at the same assertions on unchanged `9a6c1c6e`. No assertions were weakened.
- The first package-wide Node run used the wrong working directory. From `integrations/opencode`, the broader run reached the fresh-supersession group but timed out after six minutes with no final summary. The next fresh-supersession test passed alone. The V1 in-flight retry test timed out both in the candidate's common/V1 run and when run alone on unchanged `9a6c1c6e`.

## Result review

Agent technical review: independent source review against `9a6c1c6e`, GO; no authority widening, saved notice regression, or ordinary pickup finding.
Reviewed revision: the five implementation and test files on `fix/opencode-wake-delivery-id` against `9a6c1c6e`.
Verification adequacy: focused V2 controls and real isolated native witness verify the changed behavior. Full application validation remains a pre-publication gate.

The task owner directed completion through merge. Preserve the reviewed files in an exact local commit for off-machine validation. The architect is checking the isolated validation route. The installed environment is outside this task.
