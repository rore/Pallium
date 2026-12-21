# Publish bounded OpenCode outside-page successor recovery

<!-- agent-workflow:start -->
**Outcome:** Publish the reviewed OpenCode 2.6.6 outside-page recovery with the inherited 2.5.1 behavior and regression tests through the normal main PR workflow.
**Target:** `fix/opencode-266-publication` from `b4d2ad2485a4245974d05728098a25158de4ea18`.
**Scope:** Carry the five runtime blobs from the sealed recovery snapshot and only their inherited and 2.6.6 verification; fix the inherited test-only old-writer barrier if needed. Separate #489 in-page and notification redesign.
**Constraints:** No rollout, installed changes, replay, or direct main push. Preserve exact writer and native history fences, current CI worker counts and normal review gates.
**Completion criteria:** All five runtime blobs match the reviewed recovery target, both official 2.6.6 stock cases deliver the original reply once, inherited tests remain covered, and required checks and reviews pass on the publication PR.
**Requirement baseline:** {"source":"2.6.6 main publication assignment","outcome":"Publish the reviewed OpenCode 2.6.6 outside-page recovery with the inherited 2.5.1 behavior and regression tests through the normal main PR workflow.","scope":"Carry the five runtime blobs from the sealed recovery snapshot and only their inherited and 2.6.6 verification; fix the inherited test-only old-writer barrier if needed. Separate #489 in-page and notification redesign.","constraints":"No rollout, installed changes, replay, or direct main push. Preserve exact writer and native history fences, current CI worker counts and normal review gates.","completion_criteria":"All five runtime blobs match the reviewed recovery target, both official 2.6.6 stock cases deliver the original reply once, inherited tests remain covered, and required checks and reviews pass on the publication PR."}
**Relationships:** {"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:fix-opencode-plugin-reliability"}],"pull_requests":[]}
**Risk:** High
**Complexity:** Moderate
**Reason:** Carries previously reviewed API, Relay, and SQLite custody changes; merge review must still verify the exact source, required regressions and caller contract.
**Discovery:** `main` is ahead of the original runtime base by documentation-only changes. #484 is open and supplies the inherited implementation and evidence; #489 is an independent in-page extension. Neither is merged.
**Material assumptions:** The sealed five-file runtime is byte-identical to the independently reviewed 2.6.6 result with its inherited #484 boundary. Extra evidence from a different binary or failed CI does not qualify this publication head.
**Plan:** Use the exact sealed runtime `e16304f4798c382501f573dc7ce2dee6c87ae9a0` on current main. Carry the two stock/controlled test files, fix only the inherited fixture synchronization where needed, and leave the CI worker experiment out.
**Verification plan:**
- Exact publication runtime → compare the five Git blob IDs to the sealed target and independently review the delta.
- Original reply and both native evidence shapes → run the two official 2.6.6 stock cases in disposable state; reuse the separate managed-host evidence.
- Inherited regressions and publication → focused fixture controls and normal hosted CI, CodeRabbit and Agent Workflow.
**Plan review:** Agent technical review: reuse the approved #484 successor plan and independent 2.6.6 plan and result review for unchanged runtime. Review the publication delta and any fixture barrier separately.
**Approvals:** Approved by user 2026-12-21: "Prioritize getting the reviewed fix into a PR; continue the isolated redesign while required checks run. No new rollout." Publication uses a PR and normal checks. Installed actions remain outside this assignment.
**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

#484 and #489 retain their own failed required runs. The four unchanged 2.6.6 baselines and both byte-matched candidate cases passed with native context; the candidate had the original reply once, durable ACK and first successful idle.

The official Windows 2.6.6 executable passed both candidate cases in 112.25 s, zero skips. Both cases used native compaction and verified one original reply, durable `delivered/1`, its own first successful idle, and a healthy sibling while the target was held. All five runtime blobs match the sealed target. Local import boundaries, Redline, and Agent Workflow reported no blockers; review checkpoints are still open. The whole-change selector requires full hosted CI.

The focused controlled HTTP run passed all 49 selected cases, including the inherited 2.5.1 revert case and the new 2.6.6 proof and non-adoption cases. The fixture stops generating old-owner polls after compaction, drains dispatched writers before advancing its test clock, and verifies the old lease state at replacement enrollment. Exact custody refusals remain asserted.

## Result review

Agent technical review: Independent December 21 publication review approved opening the PR.

Reviewed revision: main `b4d2ad24` plus the exact five runtime blobs from `e16304f4` and both publication fixtures.

Verification adequacy: confirmed the inherited owner-writer barrier, real stock and controlled HTTP coverage, and no unrelated CI or in-page changes. Human result review and required hosted checks remain open.
