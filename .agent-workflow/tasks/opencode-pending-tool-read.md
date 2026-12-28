# Recheck admission after an OpenCode tool result

<!-- agent-workflow:start -->
**Outcome:** Evaluate whether one fresh admission check keeps the same tool turn running after an ACK response times out.
**Target:** Pallium OpenCode V2 on 492349f5.
**Scope:** Isolated plugin context recovery and caller tests, with disposable native verification.
**Constraints:** Preserve the existing deadline and proof requirements. No cached payload, new issue, prompt, claim, ACK or enrollment. No publication or live change.
**Completion criteria:** One fresh admitted restoration of the same delivered attempt succeeds. Missing proof or failure refuses. Verify one tool execution, first successful idle and a distinct unattended successor.
**Requirement baseline:** {"source":"roadmap/features/fix-opencode-plugin-reliability.md","outcome":"Evaluate whether one fresh admission check keeps the same tool turn running after an ACK response times out.","scope":"Isolated plugin context recovery and caller tests, with disposable native verification.","constraints":"Preserve the existing deadline and proof requirements. No cached payload, new issue, prompt, claim, ACK or enrollment. No publication or live change.","completion_criteria":"One fresh admitted restoration of the same delivered attempt succeeds. Missing proof or failure refuses. Verify one tool execution, first successful idle and a distinct unattended successor."}
**Relationships:** {"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:fix-opencode-plugin-reliability"}],"pull_requests":[]}
**Risk:** Elevated
**Complexity:** Moderate
**Reason:** Gray integration paths. A second asynchronous read crosses owner and admission transitions.
**Discovery:** On stock 2.6.7 a delayed committed ACK response and a pending post-tool restoration reproduced refusal. Admission completed independently before the pending snapshot returned. Existing recovery requires local ACK to use a pending response.
**Material assumptions:** A fresh read can return exact admitted proof. Stop if a change to the service or a weaker proof is needed.
**Plan:**
- On the first post-tool read only, require the original attached unadmitted claim, no confirmation, and exact restored delivered pending proof. Discard that response. Allow one poll interval under the existing guard, recheck authority, then read context once with the same fields.
- Capture the original tool-result part and call identity after the exact user at context entry. Require the same part and call after that input before rereading, after the response and after final ownership verification. Require fresh admitted proof for the same attempt. Refuse any reread failure without fallback. Leave prior outage, registration and pending local ACK behavior alone.
**Verification plan:**
- Attachment and refusal boundaries → Drive the plugin hook through admitted, still pending, unavailable, 409, expired, stale, mismatched and retired cases. Give pending and admitted replies different payloads. Require only fresh text, two identical context requests, no third request or enrollment. Replace the original tool result with another valid result during the reread and at final ownership verification. Require refusal and no attachment. Keep existing caller controls.
- Same-turn completion → Reuse isolated stock 2.6.7 with a delayed ACK response and independent admission. Match committed ACK timeout, pending response and admitted reread to the same delivery and attempt. Verify one completed tool and final response, first successful idle and terminal, then a distinct unattended delivery with one ACK per input.
**Plan review:** Agent technical review: independent GO on revised plan blob `e7d41d31`, see Plan review below.
**Approvals:** Not required at this risk level.
**State:** Ready to implement
<!-- agent-workflow:end -->

## Implementation

Local evaluation on `fix/opencode-pending-tool-read`, base `492349f5`. Target files: `integrations/opencode/.opencode/plugins/pallium-v2.mjs` and `integrations/opencode/tests/v2-plugin.test.mjs`. Manager owns [the roadmap item](../../roadmap/features/fix-opencode-plugin-reliability.md).

## Plan review

Independent review confirmed Elevated risk and required a stable tool result, proof that only the fresh payload is used and explicit refusal without fallback. The reviewer cleared the revised plan after those corrections.
