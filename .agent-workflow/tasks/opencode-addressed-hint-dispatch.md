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

## Hosted qualification at `64481e27`

Hosted Redline, Agent Workflow, and Windows smoke passed. Both fail-fast Linux jobs stopped on unchanged Relay cases:

- [Linux 3.12](https://github.com/rore/Pallium/actions/runs/50813833334/job/156818722627): 3,065 passed; `test_write_is_fenced_across_concurrency_recovery_restart[lost]` received a send `503 relay_busy` at `local_gate` while another send had held the writer in its transaction for at least 1,033 ms. The test stopped before its restart and duplicate-wake assertions.
- [Linux 3.13](https://github.com/rore/Pallium/actions/runs/50813833334/job/156818722499): 2,530 passed; `test_reply_payload_boundaries_and_long_preview` received a turn `503 relay_busy` at `setup_deadline` after 1,026 ms in session factory setup. It stopped before sending a reply.

The tests, common fixture, and Python Relay implementation are unchanged between main `6b756d7b` and the candidate. Both nodes passed in one isolated Linux run per revision (2.64 s on main, 2.49 s on head) using separate database pairs and native transport doubles. This did not reproduce the hosted load or explain the stalls. Hosted qualification stays failed; stock-host qualification has not started.

Both exact nodes also passed in both Linux JUnit reports from the [full hosted run on `6b756d7b`](https://github.com/rore/Pallium/actions/runs/50787818380), with the same Python, SQLite, and SQLAlchemy versions as the candidate run. Linux 3.12 passed that lane; Linux 3.13 later stopped at an unchanged Hermes assertion. Those jobs ran separately from the candidate; they do not establish a reproducible difference.

The [matched hosted diagnostic](https://github.com/rore/Pallium/actions/runs/50816682893) verified both exact trees. With four workers on each shared runner, the Codex retained-wake file passed 271/271 on each tree (Python 3.12.16); the Relay E2E file passed 118/118 on each tree (Python 3.13.18). JUnit confirms both original nodes ran and passed in both arms. Both lanes used SQLite 3.46.1 and SQLAlchemy 2.1.10. Neither refusal recurred in this test selection. The original fail-fast full run remains failed; this comparison does not establish what happened under full-suite load.

## Double restart with a late wait refusal

Extend the existing caller verification for stale wait responses. Model two service restarts with a separate enrollment set and a distinct token for each service lifetime. Hold one sibling lookup across the second restart and hold the second 401 until that sibling has received a fresh token. Check whether a chat enrolled before the second restart rejoins and can receive an addressed hint even though the new token already authorizes a wait. Run against the unmodified `64481e27` plugin with fake Relay and native calls. This is a reproduction checkpoint; no production correction or publication is included.

The new caller test reached an authenticated wait after the late 401, then failed because the earlier endpoint never re-enrolled. No hint was sent to that endpoint. In `waitForMail`, the refusal only requests re-enrollment if the rejected token is still current. When a fresh token has already arrived, the code preserves it but skips the repair for siblings registered before the second restart. Seven adjacent caller controls passed, including single-restart repair, progress around a held lookup, retirement, and due repair. The test remains local and intentionally fails on the published head. Reconnect qualification is blocked on fixing this race and passing the regression; synchronized due-repair load is a separate open check.

### Late-refusal correction plan

Separate wait-token invalidation from endpoint repair. An observed wait 401 clears only the token presented by that wait, and always requests a pass through the existing guarded enrollment path. Keep a single active pass; coalesce requests arriving during it into one follow-up that starts when the pass finishes, even if a fresh wait is already parked. Keep the bounded workers, existing due-repair and custody fences, and tokenless backoff. A fresh token can start a wait independently of all enrollment work. No server or wake-authority changes.

Run the saved caller regression and an ordering control where an extra native lookup keeps the previous pass active while the fresh wait starts. In that control the fresh wait can dispatch a hint before the previous pass finishes; the missing endpoint only repairs after that pass settles. Rerun the existing reconnect controls and the OpenCode caller file with an isolated profile and fake HTTP/native transport.

Agent technical review: independent pre-edit GO against `64481e27` and the saved regression. Queue every decoded wait refusal, clear only the identical rejected token, and keep tokenless recovery on the same single-flight path. The worker must drain any request queued during the current pass before clearing its state, and stop on disposal.

### Late-refusal correction evidence

The wait loop now requests endpoint repair for every decoded 401 and only clears the wait token if it still matches the rejected request. A single recovery worker drains queued passes independently of the authenticated wait. The additional ordering case shows that a fresh wait can process a hint while the previous pass is held; the missing endpoint re-enrolls after release and polls its addressed hint without a maintenance tick.

Both cases fail at missing re-enrollment with the unmodified `64481e27` runtime. Both pass on the correction, alongside eight reconnect and retry controls (10 passed). Independent result review cleared token handling, the single-flight queue, teardown, and the ordering assertions. Syntax and diff checks passed; the local Agent Workflow check found only the existing non-blocking commit-order advisory. The whole-change selector still requires the full non-slow lane off-machine.

The first full caller-file attempt hit its 115-second command cap. Both late-refusal cases passed before cutoff; four pending-admission transport cases reported failures before the test runner could print their assertions. All four passed in focused runs on both `64481e27` and the corrected runtime. The 420-second TAP attempt also timed out, with 250 passing and 28 failing records before cutoff. Both new reconnect checks passed again. Using the identical caller test file and isolated profiles, all 28 cases failed on both `64481e27` and the corrected runtime, with no difference in the assertion text or expected/actual values. The failures include poll recovery, coalesced terminal evidence, and fresh supersession. This comparison shows those failures predate the late-401 correction; it does not diagnose them or qualify the full caller file.

### Coalesced-wake fixture diagnosis

The `succeeded` case passed on `6b756d7b` and `63c4dfd1`, and failed on `170cc396` and `64481e27`. With addressed dispatch, `callerFixture.tick()` first delivers a hint and lets the resulting poll finish, then starts maintenance. Maintenance polls the still-tracked wake again. The fixture returns the original unadmitted snapshot after successful `admitted` and `terminal` writes, so the second poll leads to a second native wait and terminal write. The trace shows only one issue and one native prompt.

Two independent controls passed all original assertions on the unchanged `64481e27` runtime. Sending one hint with no maintenance produced one poll, one native wait and one terminal write. Keeping both triggers but returning the persisted admission and terminal flags from the fake server produced two polls, one native wait and one terminal write. The latter matches the public Relay contract, which retains terminal state until poll clears the anchor or a later generation is eligible. No caller or runtime change from these disposable probes is included.

The 28-case disposable cohort on `64481e27` passed 24 cases when `tick()` sent only a hint, without changing their assertions. Two retry cases then passed when maintenance ran after the 2.5-second retry deadline. The registration case passed when the fake server stopped refusing poll after successful re-enrollment, letting the automatic recheck see an empty result. The remaining producer-promotion case expected one native wait; one poll actually calls both `runWake` and its stock-history fallback when visible admitted input has no terminal. This also occurs on `main` at `6b756d7b`. A diagnostic assertion checked one poll and both call sites, preserving the admission and terminal assertions. With these controls combined, all 28 passed on unchanged `64481e27`. The permanent fixture changes and full caller verification are still open.

### Caller fixture correction plan

Expose the hint-only step alongside the existing maintenance and combined steps. Move only the reproduced test families to the hint-only step, leaving other callers' timing alone. Assert one poll, native wait and terminal write for a single coalesced-wake hint. For ownership rejection and poll timeout, assert no retry at 2,499 ms and one retry at 2,500 ms by running maintenance without another hint. A non-retryable 503 still needs a later hint. Model the exact registration 409 until successful re-enrollment and assert `enroll, poll, enroll, poll` from one hint, with an authoritative empty result from the recheck. For producer promotion, assert one poll, the two existing waits, and no premature terminal; preserve both the valid promotion and no-retroactive-proof branches. Preserve all delivery, admission and terminal assertions and leave the reviewed late-401 runtime unchanged. Verify the exact 28-case cohort and 10 reconnect controls together, plus adjacent unchanged combined-tick controls. The broader full-file and full CI results remain separately tracked.

Agent technical review: independent pre-edit GO after adding exact retry boundaries, the ordered recheck and the unchanged combined-tick controls.

### Caller fixture correction evidence

The affected cases now deliver each hint separately from maintenance. Retry checks assert the 2,499 ms and 2,500 ms boundary without a second hint; registration repair verifies the automatic empty recheck. The producer-promotion case checks one poll and both existing waits, with no terminal until exact proof. Delivery, admission, and terminal checks remain in place.

The historical qualification workflow copies the current test file onto pre-wait `93f497bf`. Only the three affected historical test families opt into a maintenance fallback when no wait has opened. The copied file produced all four expected baseline failures, with exactly the assertions required by that workflow. The final focused run passed 44/44: all 28 previously failing cases, ten reconnect checks, and six adjacent controls. Ten additional sibling cases affected by the fixture changes also passed. Syntax and diff checks passed. The runtime blob is unchanged from the reviewed late-401 correction. Full caller verification and hosted qualification remain open.

Independent result review cleared the fixture delta and the historical baseline follow-up. It confirmed that the combined `tick()` still drives both triggers, the changed retry cases do not send a second hint, and the original delivery, admission, terminal and no-replay evidence remains required.
