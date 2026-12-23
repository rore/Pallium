# Publish the reviewed OpenCode notification recovery

<!-- agent-workflow:start -->
**Outcome:** An OpenCode chat missed during discovery or enrollment can recover its exact notification route and receive its original payload while a healthy sibling keeps working.
**Target:** `fix/opencode-notification-recovery` from merged #490 (`6b756d7b`).
**Scope:** Publish the reviewed four-file client patch and its tests through the normal PR workflow.
**Constraints:** Preserve exact custody, scope, typed retry cadence and independent guarded requests. No server route projection, quiet-chat polling, replay, installed changes, or protected test edits.
**Completion criteria:** The exact reviewed client patch passes caller, controlled HTTP and isolated stock 2.6.6 mixed-enrollment verification, and is reviewed and qualified through the normal hosted PR workflow.
**Requirement baseline:** {"source":"roadmap/features/harden-relay-wake-reliability.md","outcome":"An OpenCode chat missed during discovery or enrollment can recover its exact notification route and receive its original payload while a healthy sibling keeps working.","scope":"Publish the reviewed four-file client patch and its tests through the normal PR workflow.","constraints":"Preserve exact custody, scope, typed retry cadence and independent guarded requests. No server route projection, quiet-chat polling, replay, installed changes, or protected test edits.","completion_criteria":"The exact reviewed client patch passes caller, controlled HTTP and isolated stock 2.6.6 mixed-enrollment verification, and is reviewed and qualified through the normal hosted PR workflow."}
**Relationships:** {"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}
**Risk:** Elevated
**Complexity:** Moderate
**Reason:** Background enrollment interacts with scope changes, wait-token recovery and existing successor proof.
**Discovery:** A rejected native lookup can strand a chat before enrollment. A healthy sibling's valid wait leaves no instance-wide recovery for that chat. The existing isolated task qualified one exact discovery revalidation and independent, bounded enrollment repair.
**Material assumptions:** The merged #490 tree is identical to the reviewed base. The exact reviewed client patch works independently of the server status projection in #492.
**Plan:** Verify the full base tree and the four reviewed files. Reuse the technical and test evidence for the unchanged patch. Open a stand-alone PR for normal hosted qualification.
**Verification plan:**
- Exact reviewed composition → identical base trees and tracked diff identity.
- Exact retry, stale results and custody fences → 23 targeted JavaScript cases and four controlled HTTP cases.
- Original payload and independent healthy sibling → stock 2.6.6 mixed-enrollment journey.
- Publication → hosted full CI, governance and PR review.
**Plan review:** Agent technical review: reuse the independent one-shot discovery, mixed-enrollment and combined delta reviews for the unchanged patch and byte-identical base.
**Approvals:** Not required at this risk level. Publish by PR under the existing redesign assignment.
**State:** Ready for review
<!-- agent-workflow:end -->

## Result review

Agent technical review: Independent clean-context reviewer approved all four final corrections against #490 head `8ea28621`: lifetime-scoped flights, preserving unrelated typed retries, independent due repairs and exact final native ownership. The next wait's actual token is asserted in the guarded overlap controls.

Reviewed revision: `8ea28621` and merged `6b756d7b` have identical trees. Tracked diff `4fd9a1a18a0dfdcccf00b2af44c7d13235438dc7` covers only the client plugin and three test files.

Verification adequacy: 23 focused JavaScript and four controlled HTTP cases passed. Stock 2.6.6 passed in 131.41 seconds with zero skips. The healthy sibling delivered during the target's two enrollment refusals. The target then recovered without another send or user turn. Each chat got the exact payload once, one marked input, one durable ACK and its first successful idle. The healthy sibling did not re-enroll. Two unchanged supersession assertions failed identically on the candidate, #490 and the prior `main`; their underlying cause is separate.

The real HTTP successor fixture now asserts plain-enrollment single flight; the distinct guarded-overlap cases check stale-response rejection and the next wait token. No claim of hosted qualification or live deployment follows from these isolated checks.
