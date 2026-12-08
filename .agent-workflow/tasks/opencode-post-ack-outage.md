# Preserve OpenCode wake continuation after durable ACK

<!-- agent-workflow:start -->
**Outcome:** The original native wake can finish its tool-driven turn through a bounded Pallium outage after durable Relay ACK.

**Target:** OpenCode V2 integration on `979fa81de4ded770bc2bc42460cd7c4755f80a13`; first witness on released OpenCode 2.4.4.

**Scope:** Post-ACK wake continuation, the existing plugin and real-HTTP native harness, and a separate reviewed PR after the RED decision.

**Constraints:** Keep the pre-model context guard, existing timeouts, native input identity and exact delivery custody. Use test-owned loopback ports, disposable main and Relay SQLite files and an isolated host profile. No live fault, replay, broad test run, or product edit before RED review.

**Completion criteria:** A released-host RED captures exact durable ACK, the next context lookup's outage and first idle on the original input. GREEN requires the same input, one durable ACK, assistant completion and first successful idle without another claim, user input or injection copy. Report through an independently reviewed PR.

**Requirement baseline:**
{"source":"Pallium Relay revised post-ACK brief, 2026-12-03","outcome":"The original native wake can finish its tool-driven turn through a bounded Pallium outage after durable Relay ACK.","scope":"Post-ACK wake continuation, the existing plugin and real-HTTP native harness, and a separate reviewed PR after the RED decision.","constraints":"Keep the pre-model context guard, existing timeouts, native input identity and exact delivery custody. Use test-owned loopback ports, disposable main and Relay SQLite files and an isolated host profile. No live fault, replay, broad test run, or product edit before RED review.","completion_criteria":"A released-host RED captures exact durable ACK, the next context lookup's outage and first idle on the original input. GREEN requires the same input, one durable ACK, assistant completion and first successful idle without another claim, user input or injection copy. Report through an independently reviewed PR."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:fix-opencode-plugin-reliability"}],"pull_requests":["https://github.com/rore/Pallium/pull/460"]}

**Risk:** Elevated

**Complexity:** Moderate

**Reason:** Continuation affects pre-model Relay authority in a native turn. The scratch witness keeps production source and durable custody rules unchanged. Reassess once the exact production fix is known.

**Discovery:** Existing continuation loops require locally confirmed ACK plus admission evidence for the original binding. A first context can ACK while separate native admission reporting is still pending. A later transport error shares the reported context guard message with other unusable results. The live failure has a correlated failed idle after an ACKed tool step, but no matched context HTTP result.

**Material assumptions:** A disposable stock host can observe the exact second hook and first idle. A fixture-controlled pending admission report models one ordering; it cannot attribute the installed failure.

**Plan:**
1. Invoke Agent Workflow before source edits. Pin and hash the released CLI. Reuse the released test harness's native context/ACK and local provider boundaries in isolated test data.
2. Verify the test process and child isolation. Hold the exact asynchronous admission report before sending the tool result, then drop the next original-input context connection after durable ACK. Retain the exact binding, transport exception, projected payload, first native idle and public delivery. Stop for RED review.
3. In `pallium-v2.mjs`, reuse the exact matching local confirmation from the initial ACK to admit the existing bounded retry loop on headerless context failure even if admission reporting is still pending. Keep this narrower permission separate from admitted continuation, HTTP error handling and reenrollment. Retry the same context request under the same deadline, with native ownership and binding checked at the existing wait and send boundaries. A successful retry must be an exact server-restored delivery for the confirmed attempt. Accept a literal unadmitted restore only while the exact local ACK still matches and admission has not advanced; once admitted, require an admitted restore. Keep the existing pre-model check and restoration renderer. Do not reuse cached payload or add an ACK, claim, native input, registration, or admission write to recovery. If the exact authority changes, budget expires, or the response is unusable, fail before model dispatch.
4. In the next necessary stock run, observe the original ACK body by delegating to its existing `text()` read; record only whether the unchanged body meets the real exact receipt predicate. Do not clone, pre-read, rewrite or delay the response. Record attachment, read of valid ACK body, admission gate, context loss and restored response in order. Prove actual disposable `debug paths`, including the host database and config, and set isolated `PROGRAMDATA` for parent and child before launch. Do not repeat stock RED for bookkeeping.

**Verification plan:**
- RED -> released OpenCode 2.4.4, exact original context and durable ACK, one provider tool step, next context transport drop, first native idle, delivered/1.
- GREEN -> stock 2.4.4, same held-admission transport fault, original input, valid exact ACK body consumed, restored delivered response for the same attempt with admission still held, one payload copy on each provider step, assistant completion, first successful idle and public `delivered/1`.
- Guard and lifecycle -> focused caller checks for exact locally confirmed ACK vs. absent or lost ACK body; headerless vs. typed or ambiguous HTTP response while admission is held; exact attempt/binding and monotonic admission on successful restore; rotation or retirement during wait and unchanged deadline. Reuse existing admitted continuation and first-context tests.

**Plan review:** Agent technical review: architect GO on `4ed889830074bf1a92f9235bb3be462ba16c984c` at `979fa81d`. Require a dispatched fetch failure, and keep pending-admission authority limited to exact context retry. Test stale registration after reset, claimed and wrong-attempt results, admission advancement, and a locally skipped or aborted request. Manager accepted the controlled RED.

**Approvals:** Not required at this risk level. Manager owns rollout.

**State:** Ready for review
<!-- agent-workflow:end -->

## Discovery

Authorized to prepare and run one isolated discovery witness. Product edits are held for review of that result. The released Windows x64 archive matches the official v2.4.4 SHA-256 `17b890858f5d13a1adca08bacaf866d15baa63c46cf68ff9309493989a7ffa2d`. Extracted CLI SHA-256 `09325decbff4915a45a2ec626b32eccfdee5579db088a6e8271c3d3ec11db824`.

## Released-host RED

At `979fa81d`, fixture Git content `3876e5c9bb7f3fa8b417cf42f30bae69c231a927`, the isolated OpenCode 2.4.4 run reached the expected failed first idle in 46.53 seconds. The original native input and generation matched both context requests. The first context returned HTTP 200 with `admitted: false`; its attachment preceded the sole ACK. The first provider request carried the payload, and the provider checked durable `delivered/1` before releasing its tool result. With the native admission report held at the fixture gate, the next request for the exact same context got `TypeError` / `ECONNRESET` with no HTTP response. The production hook threw the unusable-context error and no second payload request reached the provider. The final delivery was unchanged. This reproduces the failure under one controlled ordering; it does not attribute the installed incident.

The runner cleared inherited environment settings, used disposable service and host profiles, set the child working directory outside the checkout, and checked both effective Pallium databases, child paths, allocated loopback endpoints, managed PID/version and owned child exit. `PROGRAMDATA` was not inherited. The independent preflight arrived after launch. A separate `debug paths` preflight and a direct child-side ACK response observation were not recorded; the witness directly proves commit and attachment ordering, with the response observation still open. No repeat run or product edits. The source-matched receipt and capture are retained privately (capture SHA-256 `c200a2f3963f444f3eb42ca9d4b802061e4bed7ce92fc26ff579590aa65e5e54`). Next gate: independent RED review, then a scoped fix plan if the evidence is accepted.

## Continuation plan

The manager accepted this RED on December 3 and required passive observation of the original ACK body and effective paths on the next necessary stock run. A durable read alone cannot establish the plugin's local confirmation. The proposed retry uses the existing exact context tuple. The SQLite path checks the current binding and returns the delivered same-attempt anchor before claim selection, regardless of `admitted`. Verification must show `restored: true` and public `delivered/1` throughout. Missing or uncertain ACK response, timeout changes, backend outage attribution, and pre-ACK recovery are outside this slice.

The manager's follow-up clarified the stock evidence: passively record the original ACK fetch signal's abort state at body read, alongside the exact receipt predicate. Keep one test owner and reuse the accepted RED.

The architect cleared the narrow implementation. Observe a non-aborted fetch rejection at the shared HTTP boundary so a preflight null, cancellation or unreadable HTTP response cannot qualify. Keep the pending-admission retry lane restricted to fresh exact restoration even if admission advances while the request is in flight. It carries no registration recovery authority.

## Evidence

- Final isolated stock OpenCode 2.4.4 passed in 19.54 seconds on the exact four-file candidate. Attachment preceded the sole ACK. The original body read returned a valid HTTP 200 receipt with a non-aborted signal. `ECONNRESET` preceded the same-attempt delivered restore, which explicitly observed the admission report still held. Both provider projections carried exactly one payload copy, the assistant completed, and the original input reached its first successful idle. Public delivery stayed `delivered/1`; the owned child exited. Effective host paths, separate SQLite files and loopback listeners were verified. The source-matched capture SHA-256 is `c03bc05b6d3495b562b36adde892631f441824aac598434ae5210cf625abfbf1`.
- The prior stock GREEN passed in 23.98 seconds with the same production files. The final fixture releases the gate after transcript capture on the normal path and in outer teardown if a check fails. The assertion at the restoring response proves admission was still held at that boundary. RED and both GREEN receipts are retained separately.
- 64 focused V2 cases passed, including first-context, pending and admitted continuation, and 15 new cases for exact ACK authority, transport failures, refusal and admission advancement. Five existing shared HTTP and ACK cases passed. The selector requires the full lane; import boundary and diff checks passed. Full qualification remains pending.

The candidate on `fix/opencode-post-ack-outage` is based on `979fa81d`. Git content hashes: shared helper `7806bf1128fb585d4a2fbff6aa70880cab1b9ed0`, V2 plugin `4c7206ad9cdd4bfb02784fc585e96be19234d13c`, V2 tests `a1ddd1cfceb389006b544c7cc2dcff8f55131818`, native fixture `003933dc37db431f0f82a602f5aea1b1fafa3b60`. The owning roadmap item remains open; this evidence does not attribute the installed outage.

## Result review

Agent technical review: Independent architect GO via Pallium Relay on December 3, on Work Record content `b94d05135684234a45a6ecd6ea63148991b8b06a`.

Reviewed revision: `979fa81de4ded770bc2bc42460cd7c4755f80a13` plus the four Git content hashes above.

Verification adequacy: The architect matched all four files to the stock receipt and verified capture digest `c03bc05b6d3495b562b36adde892631f441824aac598434ae5210cf625abfbf1`. The review confirmed the exact ACK, binding, transport and restore requirements, no reenrollment or admission regression, one native input, one payload per projection and successful first idle. The nonblocking indentation note is deferred until the hunk next changes. Full qualification, publication and installed acceptance remain pending.

## Publication

Published [PR #460](https://github.com/rore/Pallium/pull/460) with reviewed head `611120edff60a5a0a4bdcb8f425d80946db24b98`, tree `d2de17a2251b97cd2e1750050541e47258ed5d90`, and base `979fa81de4ded770bc2bc42460cd7c4755f80a13`.

## Hosted fixture correction

In the [first automatic CI run](https://github.com/rore/Pallium/actions/runs/47385730114),
both Linux jobs failed when the existing CI oracle compiled `Provider.do_POST`
by itself. The fixture-only correction moves the post-ACK fault into a
callback, gives the extracted handler its explicit `post_ack=False` mode,
and makes an invalid isolated home fail with the required layout. The fault
ordering, waits, delivery assertions, and isolation checks are unchanged.

The exact `tests/test_ci_workflow.py::test_opencode_primary_provider_actual_first_gate_and_public_oracle`
passed in 0.52 s against the corrected fixture in isolation. Both production
plugin blobs are unchanged. Preserve the first hosted failure. The Windows
FastAPI/OpenTelemetry failure and the two Codex pre-transaction delays are
separate from this correction. The next hosted run passed Windows smoke.
Both Linux lanes reached a second extracted fixture, whose namespace
still defined `urlopen` after the native helper switched to `open_api`.
Pass the renamed stub to the extracted helper. The Linux 3.12 run also
hit a separate Codex setup refusal (`503 relay_busy`).
