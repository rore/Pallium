<!-- agent-workflow:start -->
**Outcome:** Stop creating stale Relay wake prompts behind ordinary OpenCode work that is already running.
**Target:** OpenCode V2 wake submission on the supported plugin surface.
**Scope:** Defer authorization of an exact never-issued wake while the native execution is busy. Keep the existing path for possibly issued, admitted, or terminal inputs.
**Constraints:** Preserve ordinary pickup and exact custody, no replay, no host mutation or new protocol, and no change to the exact pre-model guard. The idle observation and insert cannot be atomic with the current host API.
**Completion criteria:** In a held stock ordinary turn, no prompt is granted or queued. If the turn ACKs the delivery, no stale wake appears after it drains. If it does not, the original delivery wakes once after drain. A later addressed message wakes and reaches its first successful idle without intervention. Cover retirement and lost-grant boundaries.
**Requirement baseline:**
{"source":"work-record-initial","outcome":"Stop creating stale Relay wake prompts behind ordinary OpenCode work that is already running.","scope":"Defer authorization of an exact never-issued wake while the native execution is busy. Keep the existing path for possibly issued, admitted, or terminal inputs.","constraints":"Preserve ordinary pickup and exact custody, no replay, no host mutation or new protocol, and no change to the exact pre-model guard. The idle observation and insert cannot be atomic with the current host API.","completion_criteria":"In a held stock ordinary turn, no prompt is granted or queued. If the turn ACKs the delivery, no stale wake appears after it drains. If it does not, the original delivery wakes once after drain. A later addressed message wakes and reaches its first successful idle without intervention. Cover retirement and lost-grant boundaries."}
**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:fix-opencode-plugin-reliability"}],"pull_requests":[]}
**Risk:** Elevated
**Complexity:** Moderate
**Reason:** Unclassified plugin surface changes wake scheduling and must preserve the existing grant and ownership fences.
**Discovery:** The Relay writer already skips an ordinarily ACKed, never-issued anchor. The current native queue can promote after ACK when grant precedes ACK. On both 2.6.6 stock distributions, public cancellation returns the same 204 before and after promotion; a cancelled ID can be enqueued again. The supported plugin does not expose a conditional idle-only prompt.
**Material assumptions:** Native wait returns immediately for an idle session and only after the current execution drains otherwise. Verify on stock; reject the approach if it delays quiet chats, steers active work, or breaks the original delivery. A new prompt can still start between wait and queue admission; keep this residual race separate from the held-turn prevention.
**Plan:** Reuse the existing per-binding wake flight. After exact native context and ownership checks, wait for the native execution to drain only before a never-issued prompt. Recheck exact ownership and binding, then use the existing issue/skip logic. If the first issue is definitively refused for a missing or stale registration before any grant, a fresh authoritative unissued poll must pass the wait again. Preserve the existing lost-grant proof for ambiguous responses. Do not introduce a cancellation or new proof claim.
**Verification plan:**
- No grant/input during held native work → caller regression and managed 2.6.6 public inbox read.
- Original pending delivery completes once, competing ACK skips exactly, and the next fresh wake succeeds → native E2E readback of issue, provider request, receipt and first idle.
- Rejected wait, retirement, scope replacement and lost grant preserve custody → focused JavaScript and existing stock fault controls.
- Whole-change qualification → selector, import-boundary and workflow checks; full non-slow suite on hosted CI.
**Plan review:** Agent technical review: conditional GO on `6b756d7b`. Gate only an authoritative first issue with no local issue or submit evidence. Hold the existing exact issue fence across the wait; recheck ownership, scope, wake, and flight afterward. Rejected or retired waits grant nothing. Verify original pending and competing-ACK outcomes and a fresh subsequent wake. Preserve lost-grant, legacy, and post-submit paths. Independent delta review on `07e79509` approved resetting only this first issue after the exact decoded registration refusal.
**Approvals:** Not required at this risk level.
**State:** Ready for review
<!-- agent-workflow:end -->

This held-turn mitigation does not settle already-submitted inputs.

The exact managed 2.6.6 report confirms that the current plugin grants and queues while an ordinary turn is held. The forced overlap alone did not cause an error: in that run the wake won the claim. Three focused caller regressions fail on the unchanged runtime: each saw one issue request while the synthetic execution wait was still held.

## Evidence

The managed 2.6.6 pair passed for the pending and competing ordinary ACK cases, including both fresh unattended deliveries. The competing ACK is injected through the normal test HTTP surfaces, not presented as model processing in the held turn. Its generation, input and delivery are matched at request ingress. Forty-four focused caller tests passed on the final runtime, including rejected polls and waits, exact scope replacement, native terminal and lost-grant controls.

Independent result review found that three older stock fault controls relied on the old behavior of authorizing while busy. The first fixture correction failed to preserve their setup. The revised fixture supplies a pre-observed idle only on the first wait to force the remaining race; the original custody and reload assertions are retained. All three passed on the managed 2.6.6 host in 222.18 s. The final runtime additionally marks a dispatched recovery issue as started; the focused lost-grant cases cover that delta. Local workflow check is clean. The whole-change selector requires the full non-slow suite off-machine.

## Result review

Agent technical review: Independent review cleared the runtime and fixture changes after exact ingress tracking, corrected stock custody timing, and the distinct successor scope/generation/input assertions.

Reviewed revision: Base `6b756d7b`; plugin `87e938803cbb837e15ff3f2186f00a40ae22b563`, caller tests `fe1185832cee41dfe43c4b6dd0c0dc8c56fb1a81`, stock fixture `46416a3a5173661a58dc0f49d0d139fc8d40df2c`.

Verification adequacy: The focused and native controlled tests establish deferral for already-active work and preserve existing custody. The host does not provide a conditional idle-only insert, so the remaining race stays open. Hosted non-slow qualification is pending; no installed change or live witness.

## Follow-up to the published revision

The architect identified a lease boundary: after a long wait an exact missing-or-stale registration refusal proves the first grant did not occur. Keeping the attempted flag would bypass the idle guard on the next unissued poll, including when a new ordinary turn is already active. The writer checks registration before the issue mutation (`storage/sqlite_relay.py`). A decoded exact 409 can be distinguished from an unknown grant outcome without expanding protocol scope.

The regression saw two issues before the second idle on `07e79509`; the corrected caller waits and attempts one unmarked issue only after release. A different 409 still uses the marked path. All 46 focused caller tests passed. Eight HTTP cases passed, including exact lease-expiry refusal, unchanged unissued readback, and successful grant after same-owner reacquisition.

Agent technical review: Independent delta review cleared the exact registration-refusal reset and ambiguous-response controls. Reviewed plugin `7787a148088767f931880a88ecc99beec97305d6` and caller tests `1b4e9bffd6d0df978b7bc5b1d46b00e902447f1e` against `07e79509`. The HTTP test independently verifies the writer premise. Full hosted qualification remains open.

## Controlled stock-history fixture correction

The same generated reporter passed on `6b756d7b` and timed out waiting for terminal settlement on `7f60c7d5` on Windows, reproducing the Linux 3.13 failure in [CI](https://github.com/rore/Pallium/actions/runs/50800678241/job/156774081559). The new pre-issue wait reached the test stub before any prompt existed. The stub appended the synthetic continuation and idle before the anchor, then skipped compaction on the post-prompt wait. The unchanged proof correctly held the admitted wake.

The fixture now returns from an idle pre-prompt wait without changing history. On the unchanged candidate runtime, `[success]`, `[r251-o-success]`, and `[r266-first]` all passed in isolated Windows CPython 3.13 (9.83 s). The in-page case still required one terminal write and one public ACK. Both successor cases still required exact reads and one accepted proof; their expected terminal IDs and all existing assertions are unchanged. Other controlled native fixtures with post-prompt wait counters or barriers were flagged for the separate native work. Hosted qualification remains open.

## Controlled native wait fixtures

Two additional fixtures treated every wait as post-submission. They now return idle before the fixture's next wake prompt, then retain their original completion assertions and barriers. Startup waits for the plugin to issue its next authenticated wait after receiving the initial hint, so a startup tick cannot race the consumption of the first hint. The delayed-promotion ordinary pickup and pending-admission journeys both passed on this final fixture in 6.95 s; the earlier candidate failed at the pre-prompt wait or blocked before admission.

The preceding 17-case run had nine passes and eight failures. Three representative failures also occurred on `6b756d7b`: a lost retry hint, a lease projection differing from the assertion, and a competing owner refusing reload enrollment. Five other nodes share the lease-projection symptom and were not run on the base. They remain open. Separately, the hosted `array-url` history control missed an ACK at `cf0b1332`; it passed once each on `6b756d7b` and `cf0b1332` in isolation. The hosted writer setup failure was preserved as well.
