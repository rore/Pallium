# Keep an OpenCode tool turn running through a temporary Relay outage

<!-- agent-workflow:start -->
**Outcome:** A temporary context lookup failure after a tool runs does not end the original wake when Relay can restore the exact delivered attempt.
**Target:** Pallium OpenCode V2 integration on b3feba53.
**Scope:** Context continuation after an attached claim and tool result, including a lost ACK response or pending admission. Caller and isolated native coverage.
**Constraints:** Preserve the original deadline, owner, scope, input, attempt and admission checks. No cached payload, new prompt, duplicate ACK, new claim or extra enrollment. Preserve first lookup and permanent refusals.
**Completion criteria:** Restore the original payload alongside its tool result through first successful idle and handle a distinct unattended successor. Refuse missing or changed proof, permanent errors and exhausted deadlines without attachment.
**Requirement baseline:** {"source":"roadmap/features/fix-opencode-plugin-reliability.md","outcome":"A temporary context lookup failure after a tool runs does not end the original wake when Relay can restore the exact delivered attempt.","scope":"Context continuation after an attached claim and tool result, including a lost ACK response or pending admission. Caller and isolated native coverage.","constraints":"Preserve the original deadline, owner, scope, input, attempt and admission checks. No cached payload, new prompt, duplicate ACK, new claim or extra enrollment. Preserve first lookup and permanent refusals.","completion_criteria":"Restore the original payload alongside its tool result through first successful idle and handle a distinct unattended successor. Refuse missing or changed proof, permanent errors and exhausted deadlines without attachment."}
**Relationships:** {"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:fix-opencode-plugin-reliability"}],"pull_requests":["https://github.com/rore/Pallium/pull/506"]}
**Risk:** Elevated
**Complexity:** Moderate
**Reason:** Both OpenCode paths are gray. The context hook crosses asynchronous request and native ownership boundaries. No service or schema change.
**Discovery:** The hook runs again after tools. A committed ACK whose 500 ms response was lost leaves no local confirmation. The next six-second lookup timeout can end the turn. Pending admission also restricts recovery to connection rejection. SQLite returns an existing attempt for a matching wake with claim_attempts set; a delivered restoration carries no new claim. The incident proves tool execution and failed idle but does not identify the HTTP outcome.
**Material assumptions:** Stock context exposes a tool result after the exact marked user. Verify this in the isolated fixture before depending on its shape. Stop if recovery requires a new grant, backend change or weaker validation.
**Plan:**
- In `integrations/opencode/.opencode/plugins/pallium-v2.mjs`, remember only the exact attached claimed attempt and wake identity within its current binding lifetime. Keep this evidence separate from ACK confirmation. Require a subsequent tool result on that input. Reuse the existing bounded pending restoration loop for a no-headers timeout or connection loss, decoded retryable Relay busy or exact startup refusal. Leave confirmed admitted recovery and direct 409 rules intact.
- Revalidate ownership, binding, unchanged attempt evidence and current tool input across waits and before attachment. From the first post-tool response onward, including an immediate 200, require the exact restored delivered attempt. A still-claimed response supplies no payload and receives no second ACK. Require admission once observed. Pending admission still needs local ACK evidence to attach an unadmitted restoration. Never promote an uncertain ACK to confirmation. Stop on stale or malformed state. Clear with the wake lifetime. Keep transport and service unchanged.
**Verification plan:**
- Exact continuation → Drive `integrations/opencode/tests/v2-plugin.test.mjs` through a lost ACK response, tool result, lookup timeout and restoration. Compare unchanged baseline. Check reset, busy, startup, pending admission, repeated outage, owner or marker changes, no proof, attempt mismatch, claimed response both immediately and after retry, stale registration, malformed/permanent refusals and deadline. Assert exact requests, payload, tool result and no repeated effects. Retain existing outage and registration controls.
- Unattended completion → Use the isolated stock 2.6.7 lifecycle fixture with a disposable profile, listener and database pair. Commit the ACK, lose its reply, time out the next lookup and restore. Verify the first successful idle, terminal, one tool execution, one prompt and ACK each and a distinct subsequent message without typing. Run the selector and keep full validation off the live machine.
**Plan review:** Agent technical review: independent GO on plan blob `688c5b0d56ae0bfcda1193927f713bf68011b771` after the immediate response correction below.
**Approvals:** Not required at this risk level.
**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

Implementation is limited to `integrations/opencode/.opencode/plugins/pallium-v2.mjs` and `integrations/opencode/tests/v2-plugin.test.mjs`. The manager owns the shared roadmap.

The hook remembers the attached attempt for the current wake. A later tool result permits a bounded context read. A successful response must independently restore that exact delivered attempt. The same deadline, ownership and retirement checks apply across retries. No payload or receipt is cached.

Result review caught an early refusal of a direct stale-registration 409 on an admitted input with a lost ACK reply. Keep the existing single guarded enrollment on that first response and require exact restoration afterward. A 409 during a retry remains refused.

## Plan review

Review of `130f48e5` identified the immediate still-claimed response. The plan now requires exact restoration on the first response as well as retries.

## Evidence

On unchanged runtime bytes, isolated stock 2.6.7 received a real tool result after a marked user and assistant tool call. Relay committed the ACK but the fixture withheld its body from the plugin. The next context request aborted before headers and the first idle failed with the reported lookup error. This reproduces one cause; the installed response remains unknown.

The timeout and immediate still-claimed controls both failed before the fix. All 25 new caller cases passed on plugin `da75ee1f`, tests `d6a04726`. The same isolated stock fixture restored the original payload and tool result once, finished with a successful first idle and terminal, then handled a distinct unattended successor. Each had one issue, prompt and ACK and reached delivered on attempt one. The selector requires the full off-machine suite.

The first combined run passed the 83 adjacent controls but failed eight new cases because an absent Retry-After was treated as invalid. The corrected branch accepts the helper's no-delay sentinel. The 25 passing cases include two added Retry-After boundaries. The same stock journey passed with the deployment overlay in isolation. Import boundaries and the local workflow check passed.

On `afe7d026`, the direct 409 control went from premature refusal to two reads in the same turn. Four tests missed their transient one-read boundary. Waiting for two reads in the direct cases fixed the fixture. All four passed with the original outcome and count assertions. Seven related controls passed, including 409 after a retry, busy, timeout and the prior direct registration paths. The unchanged isolated stock journey passed again on both the final plugin and its deployment composition.

## Result review

Agent technical review: Independent source and evidence review against `b3feba53`, followed by focused review of the direct 409 correction. GO after preserving the existing enrollment path.

Reviewed revision: `afe7d0265e5fee293c0894a1d325cc5e300c8669` with caller tests `1bbfe98ea9c9e4be7c9e143427bfcb788a145174`. The subsequent test-only synchronization correction in `b094a918` waits for both reads on direct 409.

Verification adequacy: The caller cases distinguish immediate, retried and refused restoration. Stock before/after evidence covers actual tool execution and both successful idles. Risk remains Elevated. Full hosted validation is pending.
