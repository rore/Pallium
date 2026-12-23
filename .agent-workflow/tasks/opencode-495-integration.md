# Integrate the OpenCode wake fixes for #495

<!-- agent-workflow:start -->
**Outcome:** A replaced wake token restores quiet OpenCode routes, including after owner purge. OpenCode 2.6.7 can settle an exact issued wake using the existing in-page proof and allow its successor to wake.
**Target:** [#495](https://github.com/rore/Pallium/pull/495), starting at `9907b04500c12cd113d0f14d61c7c5e72ce04323`.
**Scope:** Compose the reviewed owner-lifetime, wait recovery and exact 2.6.7 runtime changes; carry the corresponding tests and two separate caller fixture patches; address the outstanding test-review findings and retain the component Work Records.
**Constraints:** Preserve exact ownership and held-input proof, unresolved custody, wait backoff and disposal, all existing assertions, and the normal required checks. Keep outside-page settlement held on 2.6.7. Keep validation isolated. Installed rollout and merge have separate owners.
**Completion criteria:** The derived token changes after purge and the client restores the original quiet route without disturbing held custody. The old hint remains independently usable, and the original pending delivery is recovered once. The 2.6.7 controls settle only exact in-page evidence. The combined candidate passes independent review and required hosted checks on the exact head.
**Requirement baseline:** {"source":"roadmap/features/harden-relay-wake-reliability.md","outcome":"A replaced wake token restores quiet OpenCode routes, including after owner purge. OpenCode 2.6.7 can settle an exact issued wake using the existing in-page proof and allow its successor to wake.","scope":"Compose the reviewed owner-lifetime, wait recovery and exact 2.6.7 runtime changes; carry the corresponding tests and two separate caller fixture patches; address the outstanding test-review findings and retain the component Work Records.","constraints":"Preserve exact ownership and held-input proof, unresolved custody, wait backoff and disposal, all existing assertions, and the normal required checks. Keep outside-page settlement held on 2.6.7. Keep validation isolated. Installed rollout and merge have separate owners.","completion_criteria":"The derived token changes after purge and the client restores the original quiet route without disturbing held custody. The old hint remains independently usable, and the original pending delivery is recovered once. The 2.6.7 controls settle only exact in-page evidence. The combined candidate passes independent review and required hosted checks on the exact head."}
**Relationships:** {"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"},{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:fix-opencode-plugin-reliability"}],"pull_requests":["https://github.com/rore/Pallium/pull/495"]}
**Risk:** High
**Complexity:** Moderate
**Reason:** The exact-version proof can release existing issued custody. The combination also changes wake-wait authorization lifetime and recovery ordering across the hub and client.
**Discovery:** All five frozen patches applied cleanly to the exact #495 base in a scratch index. The component reviews require the HTTP fixture to observe the scheduled sweep explicitly and the reconnect fixture to distinguish durable registration from volatile hint routing.
**Material assumptions:** The integration can keep the exact composed runtime bytes. A runtime conflict, changed custody decision, or stale PR head returns the change to review before publication.
**Plan:** Prepare the exact reviewed runtime and the fixture follow-ups in isolation. Preserve distinct component and combined evidence. Inspect the complete change for private pointers before handing the candidate to the #495 release owner.
**Verification plan:**
- Synchronize the sweep fixture and confirm the stale wait, sibling hint and original ACK sequence over isolated ASGI.
- Run the focused reconnect regression on the exact base and combined runtimes. Prove the base handles the durable old hint and fails only at the missing independent quiet route.
- Reuse the exact-component results where the inputs are unchanged. Run checks for the combined runtime, then the complete caller file and full non-slow validation off-machine on the exact combined head.
- Verify work-record applicability and import boundaries, independent result review, and required PR checks. Keep native and installed evidence separate.
**Plan review:** Agent technical review: the architect reviewed the owner-lifetime and reconnect runtime behavior and directed the exact composition; the separate 2.6.7 review limits custody to the exact held input on that version. Combined result review is pending.
**Approvals:** Local composition and fixture evidence only. Exact combined publication and High-risk review evidence remain to be recorded by the release owner.
**State:** Blocked
<!-- agent-workflow:end -->

## Implementation

Prepare review evidence without modifying the published branch. The component snapshots and their requirement baselines remain separate.

The composed runtime changes only `core/opencode_wake_hub.py` and `integrations/opencode/.opencode/plugins/pallium-v2.mjs` relative to the PR head above. Their Git blobs are `892d6a6e419948f65a0a2021892488aa85523703` and `a8c181b2189f680995877ec24a71d30e0a595715`. The runtime-only diff SHA-256 is `8efdd9eb96a4f0049d0417a87cb8693989c6598db4c7bdb0ae6fd9687defdd8b`.

The review composition uses a bounded event to observe the actual scheduled sweep. The caller fixture retains the old durable registration across the simulated restart and waits for the old poll to succeed before allowing that chat's new enrollment. The old hint and the original quiet route remain distinct. Public component records retain their requirements and evidence summaries with public source references.

## Verification

On the exact PR base the old hint polled once, before re-enrollment, and the regression failed only at the missing quiet route. The composed candidate passed all 13 selected caller checks across two focused runs, and the synchronized purge/recovery case passed over isolated ASGI with separate disposable databases. Node syntax checks passed. No runtime bytes changed in the fixture follow-ups.

The separate 400/401 caller-file result and passing corrected named case are prior evidence, not a passing complete caller-file run. The combined independent result review, complete off-machine caller-file run, required hosted checks and publication coordination remain open.
