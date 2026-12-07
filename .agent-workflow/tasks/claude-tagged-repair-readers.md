<!-- agent-workflow:start -->
**Outcome:** Offline Relay repair understands tagged Claude wake state without clearing unresolved wake custody.
**Target:** Pallium offline Relay endpoint repair on the Claude reader-first base `543c2304`.
**Scope:** Repair evidence readers in `app/tools/relay_endpoint_repair.py`, caller-surface regressions in `tests/test_relay_endpoint_repair_e2e.py`, and this Work Record.
**Constraints:** Preserve legacy parsing, strict malformed-state rejection, existing adoption and suppression rules, and fingerprints of complete evidence. Use disposable databases and profiles. No live writes or installation. Publication is limited to the approved qualification branch and hosted run.
**Completion criteria:** Valid tagged capability state and all four marked registration intent combinations parse. Invalid markers, invalid bindings and orphan markers fail closed. An unresolved reservation still blocks adoption; unrelated evidence remains usable.
**Requirement baseline:**
{"source":"user request: verify Claude tagged repair compatibility before rollout","outcome":"Offline Relay repair understands tagged Claude wake state without clearing unresolved wake custody.","scope":"Repair evidence readers in `app/tools/relay_endpoint_repair.py`, caller-surface regressions in `tests/test_relay_endpoint_repair_e2e.py`, and this Work Record.","constraints":"Preserve legacy parsing, strict malformed-state rejection, existing adoption and suppression rules, and fingerprints of complete evidence. Use disposable databases and profiles. No live writes, installation, or publication.","completion_criteria":"Valid tagged capability state and all four marked registration intent combinations parse. Invalid markers, invalid bindings and orphan markers fail closed. An unresolved reservation still blocks adoption; unrelated evidence remains usable."}
**Behavior changes:**
[{"classification":"equivalent","target":"task-context.constraints","before":"Preserve legacy parsing, strict malformed-state rejection, existing adoption and suppression rules, and fingerprints of complete evidence. Use disposable databases and profiles. No live writes, installation, or publication.","after":"Preserve legacy parsing, strict malformed-state rejection, existing adoption and suppression rules, and fingerprints of complete evidence. Use disposable databases and profiles. No live writes or installation. Publication is limited to the approved qualification branch and hosted run.","reason":"User approved committing and pushing the combined qualification branch to run the full non-slow suite off-machine. This changes validation delivery, not product behavior."}]
**Relationships:**
{"schema_version":1,"sources":null,"pull_requests":[]}
**Risk:** Elevated
**Complexity:** Simple
**Reason:** `app/**` is Redline watch; this changes offline evidence parsing without changing the repair transaction or runtime wake authority.
**Discovery:** Exact `27a54bdc` writer snapshots and its hook-written intents are rejected by the two strict repair readers. `543c2304` honors the same unresolved writer snapshot. Existing repair adoption is blocked by matching scope, endpoint, or delivery; suppression preserves the fence.
**Material assumptions:** The writer always stores each tag against its exact in-flight delivery and original endpoint. Preserve the original socket and generation as evidence without requiring equality with subsequently refreshed registration credentials. If the actual writer emits unmatched metadata, stop and reconcile the producer format.
**Plan:** Expand only the documented top-level marker map and registration-intent variants. Validate map entries against in-flight rows and their recipient endpoint, retaining strict legacy shape checks. Actual hook registration writes `frame_id` on either busy or idle and may include the exact endpoint and generation as a pair; validate the marker as lowercase hexadecimal and apply the same registration field checks to all four combinations. Retain the complete evidence digest and existing custody checks.
**Verification plan:** Use isolated repair E2E to exercise legacy, tagged, malformed, and drifted evidence and confirm blocked application leaves database and wake state unchanged. Cross-check writer-produced bytes. Run the existing repair test file.
**Plan review:** Agent technical review: independent pre-edit review for this Work Record, GO with producer-shape and verification corrections incorporated above.
**Approvals:** Not required at this risk level.
**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

The two offline readers now validate the writer's `frame_ids` map and marked registration intents. The existing repair evidence digest and adoption/suppression decisions still own the custody checks.

## Evidence

- Isolated repair E2E: 87 passed. Focused tagged cases: 13 passed.
- Exact `27a54bdc` writer output and all four hook-written intent variants parsed. Unresolved wake evidence remained blocked, the unrelated sibling was clean, and the registry bytes were unchanged.
- Full non-slow application qualification must run off-machine before rollout. The qualification branch is only a vehicle for that run.
- Qualification composition: fast-forwarded the local checkout from reader `543c2304` to writer `27a54bdc`. The reviewed parser and test diffs are byte-identical. The combined wake and repair slice passed 25 tests in 6.43 s using disposable profiles and databases. `scripts/test-plan.py --base origin/main` selected the full lane.
- Hosted qualification uses the reviewed CI-only dependency constraint from PR #461. That removes the known Windows FastAPI/OpenTelemetry setup failure without changing the application candidate. This branch inherits the staggered OpenCode baseline for source matching. A hosted pass does not approve unattended OpenCode activation or installation.

## Result review

Agent technical review: independent result review for this Work Record, GO with no findings.
Reviewed revision: local parser and E2E diff against `543c2304`.
Verification adequacy: adequate for the scoped reader result; whole-change test selector requires the full non-slow lane.
