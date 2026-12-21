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
