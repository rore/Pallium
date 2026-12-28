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
Outside-page proof reads and late poll custody → `test_compacted_admitted_wake_uses_exact_stock_page` positive and delayed-poll cases.

**Plan review:**
Agent technical review: independent plan review on `9a6c1c6e`, GO with explicit missing/malformed marker, legacy and custody coverage. Text and metadata must agree at each authority-bearing check. Legacy text alone confers no authority. Native host retention still needs qualification.

**Approvals:**
Not required at this risk level.

**Exceptions:** —

**State:** Blocked
<!-- agent-workflow:end -->

## Implementation

The reservation-derived ID is now visible in the native notice. The plugin checks its agreement with metadata before using the notice in an exact custody path. New malformed notices cannot fall through to ordinary pickup. Stored bare notices retain their existing exact recognition.

The compacted-history fixture counts the two proof reads when the first terminal request is dispatched. A companion holds a real admitted, nonterminal poll response until after settlement, releases it, and observes a fresh poll return no wake. The original one-prompt, one-ACK, and exact terminal checks still apply; the companion also counts rejected terminal attempts.

## Evidence

- Production read-only incident check: the failed reply and trace used an ID different from OpenCode's recorded wake. The real delivery traced as `delivered/1`. No cross-service mismatch or lost mail was established.
- `git diff --check`, import boundaries, Redline, and the local Agent Workflow check passed. The whole-change selector requires full application validation, which must run off the production machine.
- Seven focused V2 cases passed, including native notice text/metadata agreement, no claims for mismatched or missing metadata, legacy consumer reentry, ordinary pickup, one ACK per attached delivery, and idle settlement.
- Isolated stock OpenCode 2.6.7 passed the issue-gate, unattended wake, quiet successor, and host restart journey. The final run passed in 83.66 seconds: the test extracted the exact ID from the native notice, traced it via the Relay API, and replied using the same ID without a receipt. The reply linked to the original message. The wake reached one durable ACK and its first successful native idle.
- Two real-HTTP continuation controls failed at promotion/admission in the first candidate run; the same tests failed at the same assertions on unchanged `9a6c1c6e`. No assertions were weakened.
- The first package-wide Node run used the wrong working directory. From `integrations/opencode`, the broader run reached the fresh-supersession group but timed out after six minutes with no final summary. The next fresh-supersession test passed alone. The V1 in-flight retry test timed out both in the candidate's common/V1 run and when run alone on unchanged `9a6c1c6e`.
- [Off-machine CI 52258400762](https://github.com/rore/Pallium/actions/runs/52258400762) tested `254d1fab` on `b0b348bd`. Linux 3.12 and Windows smoke passed. Linux 3.13 had 10,369 passes and one failure in `test_compacted_admitted_wake_uses_exact_stock_page[o-success]`: three exact reads rather than two. The architect reproduced that count on both base and candidate by holding a pre-terminal poll response until after settlement. Both reproductions kept one prompt, one durable ACK, and one terminal for the exact delivery. The hosted run did not capture response order. Both full Windows jobs were still running when this failure was recorded.
- The corrected fixture passed all six focused real-HTTP cases (`o-success`, `o-244`, `o-late-poll`, `o-exact-wrong`, `o-no-idle`, `o-changed`) in 25.30 seconds using temporary profiles, disposable SQLite, and a fixture-owned loopback listener. After making the pre-terminal tick robust to an in-flight poll, `o-late-poll` passed again in 5.90 seconds. Full validation of the corrected revision is pending.

## Result review

Agent technical review: independent source review against `9a6c1c6e`, GO; no authority widening, saved notice regression, or ordinary pickup finding.
Reviewed revision: the five implementation and test files on `fix/opencode-wake-delivery-id` against `9a6c1c6e`.
Verification adequacy: focused V2 controls and real isolated native witness verify the changed behavior. Full application validation remains a pre-publication gate.

Agent technical review of fixture correction `fd812c3f`: PASS. The independent real-HTTP run passed in 4.68 seconds, with two exact reads before terminal dispatch, three overall, one prompt, one durable ACK, and one matching terminal. The architect verified that the fixture counts rejected terminal attempts and preserves the exact input and delivery checks and the negative controls. The reviewed files are unchanged in `efc21207`, whose base includes merged RW-043 at `6cabbf72`.

The task owner directed completion through merge. Full off-machine validation is pending. Both full Windows jobs in run `52258400762` passed their serial selections and were still executing the remaining tests at review. Classify their terminal results before dispatching the corrected revision. The installed environment is outside this task.
