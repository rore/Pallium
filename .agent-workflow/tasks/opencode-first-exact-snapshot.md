# Allow one OpenCode admission reread after the first exact snapshot

<!-- agent-workflow:start -->
**Outcome:** Recover the same OpenCode tool continuation when a retryable no-snapshot reply precedes the first exact delivered but unadmitted snapshot.
**Target:** OpenCode V2 on `0eba0446311befe6959e46425f466e0fb27d7752`.
**Scope:** Isolated caller qualification of the post-tool admission guard and its caller tests.
**Constraints:** Preserve exact attachment, tool, owner, scope, input, delivery, attempt, deadline and Retry-After. No extra claim, ACK, issue, prompt, enrollment, or fallback on reread failure. No protected contract edits, native run, publication, installation, or live attribution.
**Completion criteria:** The first exact pending delivered snapshot can trigger one reread only if its request was sent before known admission. Use only a fresh exact admitted result. Refuse stale evidence, regression and reread failure without fallback.
**Requirement baseline:** {"source":"roadmap/features/restore-opencode-unattended-wakes.md","outcome":"Recover the same OpenCode tool continuation when a retryable no-snapshot reply precedes the first exact delivered but unadmitted snapshot.","scope":"Isolated caller qualification of the post-tool admission guard and its caller tests.","constraints":"Preserve exact attachment, tool, owner, scope, input, delivery, attempt, deadline and Retry-After. No extra claim, ACK, issue, prompt, enrollment, or fallback on reread failure. No protected contract edits, native run, publication, installation, or live attribution.","completion_criteria":"The first exact pending delivered snapshot can trigger one reread only if its request was sent before known admission. Use only a fresh exact admitted result. Refuse stale evidence, regression and reread failure without fallback."}
**Relationships:** {"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:restore-opencode-unattended-wakes"}],"pull_requests":[]}
**Risk:** Elevated
**Complexity:** Moderate
**Reason:** Gray integration paths. The guard spans concurrent admission, tool continuation and native ownership checks.
**Discovery:** A retryable busy reply sets `pendingRestore` before a snapshot arrives. That state excludes the first exact unadmitted delivered snapshot from the existing reread branch. The Dec 30 isolated reproduction hit the same refusal line as the installed error; the installed response sequence is unknown.
**Material assumptions:** In this branch an eligible no-snapshot response is the only way to loop before consuming a snapshot. The one admission reread exits or refuses, with no transition back to the recovery loop.
**Plan:** In `integrations/opencode/.opencode/plugins/pallium-v2.mjs`, allow #516's reread on the first exact delivered/unadmitted snapshot instead of only the first post-tool response. Require `unadmittedAtSend` for that response's request, retaining the exact entry, attachment, tool and admitted-state checks. Keep `pendingRestore` for all other boundaries. Cover the delta in `integrations/opencode/tests/v2-plugin.test.mjs` using the existing mocked clock and caller fixture.
**Verification plan:**
- Same-turn recovery → typed busy, repeated eligible no-snapshot replies and Retry-After, then exact pending delivery and one admitted reread. Assert only fresh text and identical context requests.
- Admission and custody → promote before versus during the snapshot-bearing request; refuse stale tool/owner/attempt, deadline, pending or failed reread. Preserve one ACK and no issue, claim, enrollment or native prompt.
- Adjacent controls → #516 reread, tool continuation, pending/confirmed ACK and direct registration recovery caller cases; syntax, diff, and exact replay checks before delta review.
**Plan review:** Agent technical review: the architect cleared isolated qualification on `0eba0446` with a mandatory `unadmittedAtSend` guard and the controls above. See [OpenCode recovery roadmap](../../roadmap/features/restore-opencode-unattended-wakes.md).
**Approvals:** Not required at this risk level. The manager assigned isolated caller qualification only.
**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

Use branch `fix/opencode-first-exact-snapshot` based on `0eba0446`. The existing [#516 Work Record](opencode-pending-tool-read.md) retains its original plan and evidence. Change only the V2 plugin and caller test above. No additional retry state or API change is needed.

The admission reread now checks whether the request carrying the first exact snapshot was sent before known admission. A prior retryable reply can set `pendingRestore` without supplying a snapshot, so that flag no longer blocks the reread. The reread still either returns fresh admitted proof or refuses; it never reenters the retry loop.

## Evidence

The nine new caller cases found five expectation failures on the unchanged plugin: three valid continuations were refused and two last-reread refusal cases did not reach that read. The candidate passed all nine on Node 24.14.1. This includes promotion before versus during the snapshot-bearing request and exact tool, attempt, deadline and Retry-After checks. Removing only the new admission-at-send guard wrongly accepted the before-request regression. The 21 existing reread and still-unadmitted controls and 71 adjacent continuation and registration controls also passed. No completed candidate run skipped, cancelled or fell back to network. The first combined run hit its watchdog; all named cohorts then completed separately. Syntax, whitespace, import boundaries and the local workflow checker passed. Redline reports gray paths; the selector requires full off-machine validation when released.

The exact tested source tree is `3815024be25bb2f1e2ccbff65c6456fa381b4d29`; its source patch replays from `0eba0446` with SHA-256 `a8252ba3bbc5cc4b799c1df7e0ca92d06945d088c6811b17908502c9557fb4ea`. Plugin blob `d80b7f7546a6a32b207a999cf0fad27c3b09d4c1`; caller blob `2452c2b3c52a88fd8bfa4f301d8538d4cb69007a`; nine-case TAP SHA-256 `74406dd5900b8dc3f97c9f04371bc90a2e29f1f1fb1d3cf1fc77147f7c00a5d6`. The installed failure sequence remains unverified.

## Result review

Agent technical review: Architect and independent reviewer passed the caller result, as recorded in the [OpenCode recovery roadmap](../../roadmap/features/restore-opencode-unattended-wakes.md).

Reviewed revision: `8f30a8ca114edee00bbb520035644f5b512eec3c`.

Verification adequacy: The 101 caller checks and send-time guard control cover the reviewed caller change. The review confirmed exact restored authority and at most one admission reread without fallback. Native qualification remains open.

## Native qualification plan — preparation only

The manager assigned preparation of the isolated stock OpenCode 2.6.7 witness. Keep the frozen caller packet unchanged and retain the uncommitted `fix/opencode-first-exact-snapshot` worktree for this next phase. Use the existing #516 stock harness: its retained control already proves lost ACK body, delayed admission, same-input tool result and successful distinct successor. Reuse that result instead of rerunning it. The older ACK-writer refusal case is a different failure class and stays separate.

Pin the reviewed V2 and common helper (`d80b7f7546a6a32b207a999cf0fad27c3b09d4c1`, `feceee1d12cfaf6807fa4d51c03d77bccf0d6cde`). The sandbox must use a provisioned exact stock executable and managed registration matching its child PID, version and distinct loopback service port. Hash the imported plugin and helper from the test wrapper during setup and correlate that wrapper's context callback with the host's first primary provider request. A directory listing or on-disk hash alone does not prove the load.

Use one new profile and separate primary, Relay and native databases per arm. Verify resolved paths before any host run. The initial environment is an allowlist of process essentials and fixture-owned variables; no inherited auth, proxies or production targets. Assert the Relay and mock model listeners are distinct allocated loopback ports, never 19836. Deny redirects and non-fixture origins. Stop before start if the stock binary, actual target paths, captured fault barriers, or exact inputs are unverified. Bound all waits and prove child and listener cleanup.

Use three arms of the same fixture:

1. **Recovery:** Let A attach, then commit its one real ACK and lose its reply at the bridge. Wait for A's one tool to complete. Hold independent admission and return one typed busy response to the first post-tool context request; verify its `Retry-After` and lack of a snapshot. Return the exact stored `delivered/1`, unadmitted snapshot on the next request. Release the real admission write after computing that response and before the single reread. Only the fresh admitted response can reach model context. Send B to the same endpoint while A is still in flight, after A's initial batch was selected. Prove B `pending/0`, absent from A's attachment and tool continuation, until A's successful first idle and matching terminal. Then require B to complete unattended, with its own input, claim, one attachment-before-ACK, final answer and first successful idle/terminal. A has one issue, prompt, tool effect and final answer, with no repeat claim, ACK, enrollment or prompt during recovery.
2. **Admission already known:** Capture a real admitted poll and a caller-observable barrier proving application before the snapshot-bearing context request starts. Return the otherwise exact pending snapshot as stale evidence. Require refusal at that response, no reread or additional provider payload and no mutation or reissue. Do not count a poll sent or received as evidence of application.
3. **Reread refused:** Use the recovery ordering, but make its one reread fail with the typed busy reply. Assert the first idle records refusal, no continuation payload reaches the provider, no fallback context, enrollment, ACK, issue or prompt, and B remains independently pending at the refusal boundary. Do not treat either negative arm as an unattended success; keep observation finite and retire its disposable host.

Before launch, the architect must verify the stock executable and fixture fork, the exposure and ordering of each injected fault, and the exact expected reply and durable readback. Candidate success and both controls must be observed within the original deadlines. No native run or live change was made during preparation. Publication, full off-machine validation and installed acceptance remain separate.

### Exact inputs for fixture review

- Use the retained #516 `test_arch_admission.py` late-ACK arm as the fixture source (blob `1f2337d21dc940d08a4ce7341c793d9fdc5c839a`). Its retained `final-native.log` (SHA-256 `9dc30cefe3620c0f5cd314e8adde8d8f958c7903ff2aeb234cd918260bbaef20`) records a 503 ms ACK abort, a fresh restore after 2.84 s, and one ACK for each completed input. The historical result used V2 `de98c156` and SQLite overlay `640aaa08`. The retained archive identifies `492349f5` as its base. Reuse the fixture source and receipt; do not copy its backend or rerun that control.
- Use reviewed tree `8f30a8ca114edee00bbb520035644f5b512eec3c` for the entire disposable app. In that tree, `api/routes.py` is `ae37d8a4`, `storage/sqlite.py` is `d81b7308`, `storage/sqlite_relay.py` is `d7206ada`, `storage/sqlite_queue.py` is `cb5603c6`, `storage/sqlite_schema.py` is `d24e99c3`, and `tests/conftest.py` is `21401f4c`. Use the real `client` fixture, with `test.db` and `test-relay.db` under the arm’s temporary directory. Verify the resolved engine URLs and native DB/profile paths before starting the stock process.
- Select the [official v2.6.7 Windows x64 release](https://github.com/anomalyco/opencode/releases/tag/v2.6.7), `opencode-windows-x64.zip`, 131,273,528 bytes, published SHA-256 `f0714eb89b2dc8390b75f1a739f7ac6bd1a873b046db6673672dd9d8d939f1c2`. The retained harness launches its supplied `BINARY` directly. Check the archive and sole extracted executable in the disposable environment before launch; match version and child PID via both the owned `service.json` and `/api/info`. The archive metadata is pinned; there is no provisioned executable yet.

### Smallest fixture changes to review

- Fork only the retained late-ACK arm. Keep its real Relay bridge, managed host, mock model, native read tool, and message/terminal readback. Replace the inherited environment and redirect-capable client with the allowlist and no-proxy/no-redirect pattern in `tests/test_opencode_native_wake_e2e.py`. Restrict the disposable runner to fixture traffic. The test wrapper delegates unmodified production hooks. Record imported source hashes during setup, and correlate each context hook with its input and first primary provider request. At the wrapper’s ACK `fetch` entry, assert that the active input already contains its own rendered body. The bridge forwards A’s ACK to completion, confirms `delivered/1`, then drops only its reply; the wrapper must record the transport failure. B’s ACK returns normally.
- Count A’s post-tool context calls separately from the initial claim. Match the exact original binding, owner, input and delivery on the wire, and the exact tool result in the wrapper. In recovery and failed-reread arms, request 1 gets typed `503` with `Retry-After` before backend dispatch. Request 2 uses the real backend while admission is held; assert exact `restored`, `delivered/1`, unadmitted proof, then release the real admission write. Require its commit after the snapshot was computed and before request 3 is sent. Request 3 returns the real fresh admitted proof in recovery and typed `503` without backend dispatch in the refusal arm.
- In the already-admitted arm, use request 1 to capture the real pending response from the disposable backend before releasing admission, but send only the typed busy response to the caller. Require a later real admitted poll to be applied before request 2. The wrapper can witness the exact session’s `runWake` call to `ctx.session.wait` at the admitted-only branch (V2 line 1089 in this blob), after the second ownership check. That branch requires the applied wake to match the captured poll; exclude all other wait call sites and correlate its sequence with the admitted poll and the outbound context request. Do not change the production module or hold request 2 after send to satisfy the ordering. Request 2 returns the saved pending response. Missing or late application proof means the arm did not qualify.
- Assert exactly **3 / 2 / 3** post-tool requests for recovery / already admitted / failed reread. A’s initial context and ACK are counted separately. Send B after A’s initial batch is fixed and before A resolves; read durable `pending/0` at the last unresolved checkpoint. Check native history and Relay independently for the first idle and matching terminal. Only the recovery arm requires B to finish; refusal arms stop at their bounded custody checkpoint. Keep raw evidence private.

This pins the review inputs and fixture changes. The disposable fixture fork and archive have not been prepared or run. Keep the reviewed caller packet and this worktree for the architect’s fixture review.

### Fixture implementation authorization

The architect passed the design at Work Record SHA-256 `06c1faf0`; the manager’s [roadmap handoff](../../roadmap/features/restore-opencode-unattended-wakes.md) authorizes the actual isolated fixture fork. Keep the fork and diff in the private evidence packet. Count caller sends and capture durable B custody before forwarding A’s terminal, including after a failed first idle. Verify the fork statically and return it with its isolation evidence for review. Launch, binary provisioning, and live changes remain held.

### Exact fixture delta ready for review

`native-fixture-review/fixture-only.patch` in the private candidate packet replays on `8f30a8ca` to fixture tree `b0438945cdeaf8cad83d4b5c877b0e34b3a77287` (patch SHA-256 `b1d4c7d1fc81ce859f41e437e56b5e03a7e2bb973c79479bcf4e5f4e1fe68afe`). It adds only `tests/test_opencode_first_snapshot_stock.py` and `tests/opencode_first_snapshot_observer.mjs`. The `retained-516-to-fork.patch` comparison also replays from the exact retained fixture (SHA-256 `934d27f0cc035eee057d1b4e4bee3f563b80ab27a6a5032ccc19763e37aec592`). The packet README records the VM, network, environment, binary, profile and path preflight.

The observer records sends at `fetch` entry and uses the exact admitted-only wait frame to witness poll application. The bridge proves one committed ACK before dropping the reply, reads B at the decisive response and before forwarding A’s terminal, and keeps caller and bridge error evidence. Each arm matches the first idle to its own input and Relay terminal. Syntax checks, the barrier's positive and four negative controls, path-containment checks, and both patch replays passed without launching OpenCode. The reviewed runtime and 101 caller results are unchanged. The executable, VM network restriction, actual managed registration and native stack format still need verification after review. No native test, download, or change to installed state occurred.

The architect held launch on `b0438945`. Correct the private fixture's pytest parent check, unread final-503 evidence, provider and caller-entry tracing, and marked native input sequence. Verify the changes hermetically, including the parent check inside pytest. Keep the external runner isolation and teardown checks as launch gates.

The corrected `native-fixture-review/fixture-only-r2.patch` replays on `8f30a8ca` to `6c997be398b7565e885e26f75f92b72b0a04ccc1` (SHA-256 `34406ab25613591f4d8f5561ab93c696680cd4192ff81f7f2009c46549679dbe`). The retained-source comparison `retained-516-to-fork-r2.patch` also replays (SHA-256 `984b79c48bcd81eb6541c17f0d5119f226f2355246a7fa53a93e5535eeb13de7`). Only the two private fixture sources differ from the reviewed application tree.

The parent accepts only pytest’s matching version and does not pass it to the host. The final 503 is proved by the bridge and caller headers before the same invocation’s refusal, with no body read or transport error. The provider checks the exact delivery marker and linked tool result; explicit model tags and caller-entry counts expose otherwise missed requests. The native journal must show exactly marked A then marked B through B’s first idle, with B’s durable custody read before A’s terminal. The runner instructions require external checks before imports, a hard process-scope deadline and teardown evidence, and `-x` with three passing arms and no skips.

Six hermetic pytest checks passed using pytest 8.4.2 (receipt SHA-256 `e93660d9f83b238a4ed37caf8c2cb49be444bfa2fefd3252146548d66b34fdb0`). The isolated check emitted one warning because it imported the native fixture without the repository’s `slow` marker configuration. A separately stubbed Node check passed for exact caller sends, unread 503s, explicit model kinds, and observer cleanup. No stock executable was provisioned or run. Exact fixture review and off-machine isolation evidence remain launch gates.

### Stock qualification — waiting for an isolated runner

The architect cleared fixture tree `6c997be3`. The manager authorized one fail-fast run of all three arms once off-machine preflight passes. The private staging repository remains empty. The custom hosted firewall and process supervisor draft was discarded before staging.

Use the reviewed r2 packet once on an approved disposable Windows runner that already provides network isolation, a hard timeout and process teardown. Follow the packet’s existing preflight for the pinned executable, interpreter/import roots and per-arm state. Keep one result receipt and reuse the 101 caller checks. The existing hosted OpenCode job targets a different fixture and version. No stock run or installed change has occurred.

### Current-main check and separate live refusal

The reviewed source delta composes cleanly on `938c9163` as tree `d79bc656710d1c97abe6ba8759a21af8934343dd`. It changes only the V2 plugin and its caller tests. The entire OpenCode integration tree is byte-identical to the reviewed source, so the 101 isolated caller results still cover those inputs. This does not establish hosted or native acceptance.

The later screenshot shows a distinct failure after the final admission reread. Relay recorded one ACK at attempt one, and the OpenCode stack points to the final restore check at line 1647. Existing logs show nearby writer contention but do not tie it to that reread or identify the failed condition. The reviewed patch changes the earlier decision to start the reread and does not change its final validation. Keep the new incident separate and do not infer a need for another retry from the error text.

Proceed through the normal draft PR on `938c9163`. The exact plugin and caller blobs carry forward their 101-check receipt. Local import boundaries, Redline and workflow checks passed; the selector requires the normal hosted full lane. Stock and installed acceptance remain separate.
