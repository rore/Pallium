# Recheck admission after an OpenCode tool result

<!-- agent-workflow:start -->
**Outcome:** Evaluate whether one fresh admission check keeps the same tool turn running after an ACK response times out.
**Target:** Pallium OpenCode V2 on 492349f5.
**Scope:** Isolated plugin context recovery and caller tests, with disposable native verification.
**Constraints:** Preserve the existing deadline and proof requirements. No cached payload, new issue, prompt, claim, ACK or enrollment. No publication or live change.
**Completion criteria:** One fresh admitted restoration of the same delivered attempt succeeds. Missing proof or failure refuses. Verify one tool execution, first successful idle and a distinct unattended successor.
**Requirement baseline:** {"source":"roadmap/features/fix-opencode-plugin-reliability.md","outcome":"Evaluate whether one fresh admission check keeps the same tool turn running after an ACK response times out.","scope":"Isolated plugin context recovery and caller tests, with disposable native verification.","constraints":"Preserve the existing deadline and proof requirements. No cached payload, new issue, prompt, claim, ACK or enrollment. No publication or live change.","completion_criteria":"One fresh admitted restoration of the same delivered attempt succeeds. Missing proof or failure refuses. Verify one tool execution, first successful idle and a distinct unattended successor."}
**Relationships:** {"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:fix-opencode-plugin-reliability"}],"pull_requests":["https://github.com/rore/Pallium/pull/516"]}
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
**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

Local evaluation on `fix/opencode-pending-tool-read`, base `492349f5`. Target files: `integrations/opencode/.opencode/plugins/pallium-v2.mjs` and `integrations/opencode/tests/v2-plugin.test.mjs`. Manager owns [the roadmap item](../../roadmap/features/fix-opencode-plugin-reliability.md).

The hook discards the pending snapshot, waits one existing poll interval under the original deadline, verifies the native session and reads the same context once. It requires fresh admitted proof before and after the last ownership lookup. This request bypasses the outage and registration retry paths. No service or protocol change.

An observer on the disposable stock host confirmed that the call identifier is `id`, and that the part includes `result`. The candidate now requires the original attachment, the same part, its nonblank call ID and its result across the waits. There is no fallback to an inferred call ID.

## Plan review

Independent review confirmed Elevated risk and required a stable tool result, proof that only the fresh payload is used and explicit refusal without fallback. The reviewer cleared the revised plan after those corrections.

## Evidence

The new success case failed on the base plugin with one read instead of two. On plugin `78b82527` and tests `f5226769`, 16 new hook checks and 78 adjacent controls passed. These include pending admission, direct registration recovery, outage, and tool continuations. Import boundaries passed. Redline classified the two integration files gray with no boundary violations or protected contract changes. The selector requires the full suite off this production machine before publication.

Stock OpenCode 2.6.7 ran in a disposable profile against isolated databases with the installed SQLite overlay. The fixture delayed the committed ACK response by 737 ms and held the pending post-tool response until independent admission completed. Base `e14188f0` refused and failed its first idle. Candidate `78b82527` read the same context 2.73 s after the pending snapshot. The new response restored the same admitted delivery on attempt one. The local model fixture received the payload and tool result together. One real read completed, the model finished the answer and the first idle succeeded with matching terminal. A distinct unattended input succeeded. Both had one issue, prompt and ACK and reached delivered on attempt one.

The initial fixture counted all startup enrollments. Two occurred even on the baseline. The comparison checks the recovery interval starting at the post-tool response and found no enrollment there. Both test reports show one pass and zero errors or failures. The combined shell returned nonzero with connection resets from the disposable HTTP server. This reproduces a failure mode in isolation; the installed incident's exact ordering remains unverified.

On `de98c156` with SQLite overlay `640aaa08`, the observer measured a local ACK abort after 503 ms. The same attempt was restored and admitted 2.84 s after the pending snapshot. The stock journey passed again. Read-only history confirmed exactly two distinct marked inputs, one completed read and two successful first idles without other inputs.

## Result review

Agent technical review: Independent source and evidence review of the local evaluation against `492349f5`. GO, Elevated risk. The reread cannot enter enrollment or outage recovery. Exact binding and attempt checks preserve custody. The reviewer requested final evidence references, recorded here.

Reviewed revision: `51d7fc849ffd1d59310c72c816f081d06b1cfe9f`, plugin `de98c1565941db85a98d80ecd31333774307981a`, tests `6b38d73d3cfefa9f0e832f1c3b00117035c24cf9`.

Verification adequacy: All 20 new `post-tool pending admission reread` cases and five adjacent controls passed on the reviewed revision. The stock host loaded the reviewed plugin and its native test report recorded one pass. The failed baseline and successful first idle, terminal and distinct successor establish the isolated result. The active roadmap item remains open for off-machine validation, publication and installed acceptance.

## Hosted qualification

The local evaluation ended at `f78ad81f`. The release lead then requested [PR #516](https://github.com/rore/Pallium/pull/516) under the owner's reliability approval. Both merge previews (`072177b7` and `11ccd753`) produced the same plugin (`a24f9a8f`) and tests (`6b38d73d`). The integration patch matches the independent review. Four focused caller checks passed on the latter preview, including a pending reread and a replaced tool result. Workflow validation passed. The full suite runs on hosted CI. The roadmap owner will link the PR. Installation and live acceptance remain separate.
