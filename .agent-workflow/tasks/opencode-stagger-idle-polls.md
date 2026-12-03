# Stagger OpenCode V2 endpoint polls

<!-- agent-workflow:start -->
**Outcome:** Disperse OpenCode V2 endpoint polling across its existing 2.5-second cycle to reduce synchronized Relay writer queues.

**Target:** The OpenCode V2 plugin on main `979fa81de4ded770bc2bc42460cd7c4755f80a13`.

**Scope:** Periodic V2 poll scheduling and its direct tests. Keep discovery, enrollment and recovery, receipt maintenance, and proof-time polls on their existing paths.

**Constraints:** Preserve the 2.5-second per-endpoint cadence, one in-flight poll, owner and 15-second lease semantics, last-seen writes, generation and location guards, exact native admission, claim and ACK. No backend, protocol, config, install or rollout change.

**Completion criteria:** The actual scheduler spreads 140 endpoints over each cycle, does not overlap slow polls or start work after retirement or disposal, and passes the existing isolated stock-host exact payload, assistant action, one ACK and first successful idle acceptance.

**Requirement baseline:**
{"source":"Pallium Relay: stagger-only containment, 2026-12-03","outcome":"Disperse OpenCode V2 endpoint polling across its existing 2.5-second cycle to reduce synchronized Relay writer queues.","scope":"Periodic V2 poll scheduling and its direct tests. Keep discovery, enrollment and recovery, receipt maintenance, and proof-time polls on their existing paths.","constraints":"Preserve the 2.5-second per-endpoint cadence, one in-flight poll, owner and 15-second lease semantics, last-seen writes, generation and location guards, exact native admission, claim and ACK. No backend, protocol, config, install or rollout change.","completion_criteria":"The actual scheduler spreads 140 endpoints over each cycle, does not overlap slow polls or start work after retirement or disposal, and passes the existing isolated stock-host exact payload, assistant action, one ACK and first successful idle acceptance."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:fix-opencode-plugin-reliability"}],"pull_requests":[]}

**Risk:** Elevated

**Complexity:** Moderate

**Reason:** Periodic scheduling changes a native owner renewal path and introduces delayed work across retirement and disposal. The API, persistence, lease duration and protected contracts are unchanged.

**Discovery:** `pallium-v2.mjs` runs one 2.5-second interval for discovery, receipts and a burst of polls. `poll` already excludes concurrent attempts and rechecks native ownership, scope and registration. The retained scratch comparison on the same base lowered 140-endpoint route p95 from 1,641.92 to 28.01 ms at the same 560 writer entries; it modeled phases rather than running the plugin scheduler. Installed multi-second writer holds remain unclassified.

**Material assumptions:** Cadence means periodic opportunities at the same phase, with missed work skipped rather than replayed. The first periodic call can shift by less than one interval after a regular tick; enroll still renews immediately. This addresses queue bursts and does not reduce the number of writer transactions.

**Plan:**
1. Invoke the `/agent-workflow` skill to create the Work Record and classify risk, before any code edit.
2. Keep the shared 2.5-second interval and its immediate discovery and receipt calls. For periodic polling only, schedule each bound endpoint once per tick, at a stable millisecond offset in `[0, 2500)` from the monotonic tick start, derived once per item from the plugin owner and session ID using the existing hash utility. The shared interval alone rearms the timers; neither the one-shot callback nor poll completion can rearm. If a slow poll still owns the slot at the next phase, the existing `poll` guard skips that opportunity; a subsequent tick resumes at the same offset. Cancel any pending timer from an earlier tick before scheduling its replacement. Skip a callback if its cycle is over, even if the next interval callback has not run. Never run missed polls to catch up.
3. Keep at most one pending timer per bound item. Its callback must still own the stored handle before clearing it, and must match the captured item and abort signal before calling `poll`. Clear the handle on retirement and generation/scope replacement; disposal retires all items and stops the shared interval. A cancelled callback must do nothing even if a new item with the same ID now has its own timer. Leave the separate stock settlement-proof poll immediate and preserve the existing `poll` checks, request, and renewal behavior.
4. Run exact old assertions at their original logical boundaries by draining only the periodic offsets in controlled fixtures. Use fixed fixture identities and a virtual monotonic clock to observe the production scheduler through the fetch boundary. Assert each cycle’s exact set, count and offsets, broad distribution over the 2.5-second window, and no early requests, overlap or catch-up. Cover a response held across the next phase, a callback delivered after its cycle, retirement and recreation of the same session ID with a stale callback invoked explicitly, generation/scope replacement, and disposal before dispatch.

**Verification plan:**
- Same cadence and actual dispersal -> production setup and fetch regression over four virtual ticks with 140 enrolled endpoints. Assert exactly 140 distinct poll requests in each complete unblocked cycle, one per endpoint at a stable offset inside that cycle, and occupancy across the cycle. A held request skips its next opportunity and resumes at the following scheduled phase with no extra request between ticks.
- Existing immediate paths and shutdown -> affected V2 discovery, receipt, recovery and disposal cases plus retained late retirement assertions and focused Python host-boundary fixtures using manual clock steps.
- Exact native delivery -> `tests/test_opencode_native_wake_e2e.py::test_native_compacted_wake_retires_without_ordinary_prompt` with `PALLIUM_OPENCODE_UNATTENDED_HOST_VERSION=2.4.3` and the verified isolated stock binary. Preserve the fixture’s exact original and distinct successor input, provider payload, assistant output, attachment-before-one-ACK, first successful idle, no ordinary prompt/replay and owned shutdown assertions. The fixture’s control-only scheduler tests do not substitute for this run.
- Whole change -> selector, boundary and Work Record checks locally; manager owns the required whole-change and hosted disposition. No broad local suite, duplicate hosted run or scratch benchmark rerun. Preserve failed evidence and reconcile against exact source and binary hashes.

**Plan review:** Agent technical review: prior HOLD on `7195653683d2ae62158b9a7865ad422f7563c773` resolved. GO on exact clarified plan `82c4ba86715ed8719f8939d4d61c3338accc27ac` at base `979fa81d` (SHA-256 `3189AFC57336991C07C163B2E30707F2B908BBBFC13D4AA4B11BEDE33000CF7F`). Independent rereview accepted interval-only rearming, lifetime guards, exact scheduler counts, and isolated stock 2.4.3 acceptance.

**Approvals:** Not required at this risk level. Manager assigned the exact stagger-only scope; rollout remains manager-owned.

**State:** Ready for review
<!-- agent-workflow:end -->

## Disposition

The manager initially paused this lane in favor of the demand-driven design. On December 3 the manager resumed stagger-only containment while stock authority for the same-owner slice remained held. The same-owner Work Record and both stock receipts remain preserved. Independent plan rereview cleared implementation on `979fa81d`.

## Implementation

The shared tick now schedules only periodic polls at a per-endpoint offset. The existing poll path still owns its in-flight fence, and timer handles are cancelled on lifetime changes. Controlled fixtures drain the scheduled callbacks when they manually drive a tick; existing business assertions are unchanged.

## Evidence

- Baseline RED observed all 140 polls at the shared tick. The candidate's two scheduler regressions passed: exact phase and count checks across cycles, a skipped slow-request opportunity, no catch-up, and stale callbacks after replacement, retirement and disposal.
- Import boundary and Agent Workflow checks passed. The selector requires the full lane. Manager owns full and hosted disposition.
- Released OpenCode 2.4.3 passed the unattended compaction/successor test in 76.65 seconds. The product plugin matches the stock run. The later Python edits are confined to embedded controlled fixtures outside that native journey. The original combined receipt returned a source-mismatch exit because test files changed during validation; retain its stock and controlled results separately.
- The earlier focused JS run reported failures before fixture correction. The exact singleton and batch fixtures now drive one scheduled phase and wait for the existing terminal assertion. Controlled timer wrappers capture only poll offsets below 2.5 seconds, preserving the 3-second Git and 6-second Relay HTTP deadlines.
- Final focused JS: 39 passed. Final controlled HTTP/host fixtures: six passed, including both previously deselected stock-history controls. Both final receipts match the files under test. Baseline, earlier runs, and final receipts are retained separately.

The initial reviewed candidate was based on `979fa81d`. Git content hashes: plugin `483fbf6681257255c0a05a340d99b8a8d837cefa`, JS tests `e7a254518ed21492355cd82c00f033492d2a465d`, native E2E `cc8a26d0dbb39ee35f863fb03f236216c19b1b43`, and stock-history E2E `fd3a33418e8debe5e85ce7ba090d01c9ce5a6200`.

## Result review

Agent technical review: Independent scout GO on the initial stagger-only candidate and on the timer-tail follow-up, December 3. No blocking findings.

Reviewed revision: `979fa81de4ded770bc2bc42460cd7c4755f80a13` plus the revised plugin and JS hashes below and the two unchanged Python test hashes above.

Verification adequacy: The initial review covered phase scheduling, in-flight exclusion, cancellation and lifetime fences. The follow-up verified the 2.5-second cadence and strict cutoff, the timer-tail regression, and the exact-source receipts for nine focused JS cases and the isolated stock 2.4.3 journey. The earlier combined stock and controlled receipt remains a separate, nonmatching result. Full qualification, publication and rollout are outside this result review.

## Timer-tail follow-up

The manager accepted the original result and held publication. With a 2,499 ms phase and callbacks delivered 2 ms late, the old cutoff skips all six opportunities in a nominal 15-second lease. A separate local timer check showed 1 ms is not reliable headroom on this host; that check did not measure production timing.

Keep the 2,500 ms interval and hard cycle cutoff. Spread phases across the first 2,400 ms, leaving at least 101 ms between the latest nominal phase and cycle end. At nominal cadence a bound item gets its first phase less than 4.9 seconds after enrollment and subsequent phases every 2.5 seconds. These are scheduled opportunities; event-loop stalls, in-flight requests and backend acquisition can still prevent renewal. Exercise the old tail over repeated cycles with 2 ms callback delay and reject a callback at cycle end. Run focused scheduler and affected-path checks plus one isolated OpenCode 2.4.3 unattended native witness against the revised plugin, then obtain independent delta review.

The new regression observed zero of six polls on the prior plugin and all six after the fix. The same test verifies no poll at the exact cutoff. Nine focused JS cases passed on the revised plugin, including the 140-endpoint schedule, singleton and batch wakes, discovery, and disposal. The isolated stock OpenCode 2.4.3 unattended compaction/successor test passed in 77.98 seconds, with matching source and artifact hashes. Its witness covers attachment before ACK, exact provider payloads, automatic backlog over two, unique native inputs, lost terminal response reconciliation and owned shutdown. Current Git content hashes: plugin `704bdae77c90da83b593f651acbd1fd4dd242a9c`, JS tests `3fb42855ab7057ce9e17a7b5f7469a6b2d629cb1`; both Python test files are unchanged from the first result review.

The revised candidate remains uncommitted on `fix/opencode-stagger-idle-polls`. Retain the worktree for the manager's full qualification and publication decision. `roadmap/features/fix-opencode-plugin-reliability.md` remains open; this candidate addresses synchronized polling.
