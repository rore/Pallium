# Dispatch OpenCode hints directly without walking idle chats

<!-- agent-workflow:start -->
**Outcome:** OpenCode starts an addressed backlog poll promptly on a hint without scanning unrelated quiet chats.
**Target:** `fix/opencode-addressed-hint-dispatch`, based on #493 at `63c4dfd1`.
**Scope:** Index the current binding by endpoint, dispatch up to three pending hinted polls, and remove the periodic full session walk. Extract the minimum existing active-wake and pending-receipt tracking needed to preserve recovery. Keep separate instance discovery fallback where late external registration has no native event.
**Constraints:** Preserve one in-flight poll and native wake per binding, exact ownership/scope and post-ACK recovery, typed retry handling, receipt timing, and no replay. A hint grants no authority. Keep the existing active-work safeguards until their event-driven replacements are proven. No server, protected test or installed change.
**Completion criteria:** A hint dispatches without the 2.5-second tick. Repeated hints during an in-flight poll cause one follow-up, a blocked chat does not hold a dispatch slot during native wait, and unrelated chats progress. Settled sessions incur no per-tick scans or per-session work; existing receipt, discovery and active-wake checks pass.
**Requirement baseline:** {"source":"roadmap/features/harden-relay-wake-reliability.md#2-remove-opencodes-idle-loop","outcome":"OpenCode starts an addressed backlog poll promptly on a hint without scanning unrelated quiet chats.","scope":"Index the current binding by endpoint, dispatch up to three pending hinted polls, and remove the periodic full session walk. Extract the minimum existing active-wake and pending-receipt tracking needed to preserve recovery. Keep separate instance discovery fallback where late external registration has no native event.","constraints":"Preserve one in-flight poll and native wake per binding, exact ownership/scope and post-ACK recovery, typed retry handling, receipt timing, and no replay. A hint grants no authority. Keep the existing active-work safeguards until their event-driven replacements are proven. No server, protected test or installed change.","completion_criteria":"A hint dispatches without the 2.5-second tick. Repeated hints during an in-flight poll cause one follow-up, a blocked chat does not hold a dispatch slot during native wait, and unrelated chats progress. Settled sessions incur no per-tick scans or per-session work; existing receipt, discovery and active-wake checks pass."}
**Relationships:** {"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}
**Risk:** Elevated
**Complexity:** Moderate
**Reason:** Changes the OpenCode background dispatch and retry lifetime. The existing writer and native proof remain authoritative.
**Discovery:** The owner wait searches every `sessions` entry per returned endpoint, and its interval walks every item for receipt maintenance and assigned wakes. `poll` releases its busy flag after initiating `runWake`, so the dispatch slot can end before native wait. External registration during an empty startup listing must still be found.
**Material assumptions:** The current exact `remember`/`retire` boundaries can update an endpoint index and scheduling membership synchronously. Pending receipt and active wake retry remain local recovery and may need intervals until separate evidence closes them.
**Plan:** First prove immediate addressed dispatch and hint coalescing through the existing caller fixture. Add an exact endpoint index, bounded FIFO ready work, and lifetime-scoped dirty entry that is cleared before dispatch; reuse `poll` and stop carrying a dispatch slot into its separately guarded native flight. Preserve failed addressed work on bounded backoff, and fence every stale response with its current binding. Prove callers before replacing the full scan with only active wakes and pending receipt work. Keep the existing timed recovery behavior for active entries initially; optimize exact terminal and receipt events only in their own verified slices.
**Verification plan:**
- Prompt hint, cap, coalescing, unrelated progress → caller tests with observable HTTP and native wait barriers, no manual clock tick to start addressed work.
- Retire, move, replacement, failure and reconnect → exact caller guards and bounded retry/late-listing controls.
- No quiet-chat recurrence and preserved active-work recovery → controlled large quiet set and existing receipt, native wake and custody cases; use off-machine scale and ordinary hosted validation before publication.
**Plan review:** Agent technical review: independent review at `63c4dfd1` approved the two-slice approach with exact-lifetime queue entries, shared hinted/maintenance dispatcher slots (not a global proof-request cap), follow-up after a stale-registration recovery returning null, and retry work separate from native wait. Keep retained terminal wakes active until authoritative release and keep retryable receipts separate from passive chats.
**Approvals:** Not required at this risk level.
**State:** Ready for review
<!-- agent-workflow:end -->

Implementation order: prove direct dispatch, three held dispatcher polls, coalescing, exact binding replacement and registration recovery. Keep the bounded instance tick for discovery and active/retry work. Use [the redesign roadmap](../../roadmap/features/harden-relay-wake-reliability.md) as the source; the detailed implementation-order anchor is in the manager's current roadmap checkout.

## Evidence

The addressed-dispatch test failed at the first held-poll barrier on the #493 base without a maintenance tick. The candidate passes the same case plus null-enrollment follow-up, three native waits with fourth-chat progress, capped typed retry, same-endpoint replacement during a held old result, and zero iteration of 100 quiet sessions. The 33 selected JavaScript cases also covered receipt recovery, active native wait and scope fences, and empty startup discovery. Completion of active wakes, receipt deadlines and discovery still use the existing instance maintenance interval, but its work sets exclude settled chats. The separate terminal-retry and time-based scheduler simplification remain in the roadmap.

Independent result review found two gaps in the dispatcher: a stalled ownership lookup can hold a shared slot forever, and a fetch deadline or lost successful response body can consume the only hint. Bound dispatcher native ownership reads with the existing HTTP timeout, release them on binding retirement, and ignore late results. For poll only, distinguish no response or unreadable successful response from a definitive HTTP refusal. Keep the original hint on retryable failure and use existing backoff. Verify both with a single hint and no server redelivery.

The focused 36-case run passed after the correction, including three stalled reads with fourth-chat progress, and one-hint recovery after a request deadline or lost 200 body. A timed-out native lookup remains outstanding in the host, which has no cancellation API for it. The final cleanup keeps just one such lookup per binding and does not attach a new waiter on backoff. Its late result cannot dispatch.

## Result review

Agent technical review: independent delta review cleared both stalled-lookup and incomplete-response findings. Six affected controls passed again on the final runtime, including the deadline, lost-body and exact replacement cases.

Reviewed revision: #493 `63c4dfd1`; plugin blob `824ab5cbb4c75a175bc1d55acea4a3afeea71de5`, caller tests `b8ff4a00aac8133da0843b8e68502e636de6b51b`.

Verification adequacy: The focused caller cases prove addressed dispatch, progress around a stalled read and maintenance without walking quiet bindings. This is not combined acceptance. Reconnect qualification still needs a synchronized repair burst and a stuck first discovery/401 lookup with healthy siblings. The three-slot cap applies only to poll dispatch. The existing active-work interval, terminal persistence, and idle/foreground budgets remain open.

## Combined Linux single-hint recovery

The clean composition of #495 `170cc396` and #496 `d6c8d0ea` produced tree `3f39ad10350b72ca9753dee97f6ca86d74d3c672`. In the same isolated Linux `unknown-type` history case that stalled on both main and #496, the test bridge let exactly one endpoint hint through and expired the first poll's acquisition before session setup. The real writer returned retryable `503 relay_busy` at `pre_attempt_deadline`. The next poll selected the original delivery. There was one issue, one native prompt under the existing fixture assertion, one successful public ACK for the original ID and one durable `delivered/1` row. The unmodified history case passed in 4.34 s, including its malformed-history rejection. No second hint, resend or ordinary pickup was used.

This uses the real Relay HTTP and SQLite paths with controlled native events. It verifies addressed retry against the reproduced refusal, not the cause of the hosted deadline or stock native idle.

## Restack and release qualification

Merged #496 into the local #495 branch as `ad92379a`, preserving the #493 base and both published histories. The runtime tree matches the earlier combined single-hint pass. Carried forward the one-line lost-grant fixture correction so each test step signals one hint without also firing maintenance.

- **Terminal persistence passed:** Isolated Linux real HTTP and SQLite with controlled native events. After one ACK, the fixture advanced the Relay clock 20 seconds and expired the first terminal write before acquisition. The original delivery stayed `delivered/1`; the terminal path returned `503` then `200` on the same generation and native input. A separate read confirmed the exact terminal row before poll cleared the anchor. One issue, one native prompt and one ACK; the unchanged `success` case passed in 1.95 s. This does not qualify stock native idle.
- **Reconnect failed:** With eight bindings and the first native lookup held, both startup discovery and the first post-401 pass withheld healthy sibling registrations. Baseline source explains both: `discover` awaits the first lookup and `enrollEach` awaits the first enrollment before visiting siblings. The later due-repair path and already-bound dispatcher progress passed and do not cover these first passes. Focused run: 14 passed, two reconnect diagnostics failed. Both failing diagnostics and logs are retained privately.

Publication is blocked on bounded progress around a stalled first discovery or 401 repair, without changing ownership, retry or settlement. Fix those two first-pass paths and qualify their shared behavior before restacking for release again. Hosted qualification remains open.

## Reconnect correction plan

Run up to three per-pass discovery/enrollment workers, taking the next sibling when one finishes. Bound background native ownership reads with the existing HTTP timeout and retirement cancellation. Keep one unresolved background lookup per item; after timeout ignore its result, and rearm discovery when that lookup settles if the exact candidate is still current. Keep the existing exact second discovery read for rejected candidates and the enrollment repair cadence; the due-repair timer skips a lookup still outstanding after timeout. Run only one token-recovery pass at a time, and resume the authenticated wait as soon as a healthy enrollment publishes a token, without waiting for the pass to finish. Preserve the exact item, pin, epoch, scope, wait-token, and custody checks. No changes to the wake dispatcher cap, foreground hooks or server.

Use the two saved reconnect regressions with eight bindings, and assert the healthy siblings restore the wait before release of the first lookup. Also cover all initially occupied worker slots, timeout and disposal, late recovery, existing stale enrollment and startup discovery controls. Verify the original one-hint 503 and after-ACK terminal persistence on the resulting plugin.

Agent technical review: clean-context GO on `8f04bcd5` with the explicit rules above: one active recovery pass, no wait blocked on the pass, one unresolved bounded lookup per binding, and late completion may rearm discovery only for the current candidate. Preserve all exact continuation fences and verify stale/retired results and healthy-token progress.

## Reconnect correction evidence

The 45 focused caller checks passed, including both eight-binding reconnect regressions, deadline release when all three slots are occupied, retired/disposed late results, existing repair cadence and custody controls. Both reconnect tests require the healthy sibling to process an addressed poll before releasing the held native lookup.

The isolated Linux HTTP/SQLite probes on tree `f7c7c7d346b78aa05875f024d221f762ebb81a0a` passed single-hint recovery (4.43 s) and terminal persistence (1.81 s). Both saw `503` then `200`, exactly one hint and ACK, and `delivered/1` for the original delivery. The terminal probe also read back the exact persisted terminal before teardown. The whole-change selector requires full non-slow qualification off this production machine.

Agent technical review: independent result review issued GO for the reconnect diff against `8f04bcd5`, tested tree `f7c7c7d346b78aa05875f024d221f762ebb81a0a`. It confirmed bounded workers, exact continuation fences, guarded late completion and wait resumption independent of a stalled sibling. Hosted qualification remains open.
