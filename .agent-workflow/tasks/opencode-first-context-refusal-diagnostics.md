# Diagnose OpenCode first wake context retry refusals

<!-- agent-workflow:start -->
**Outcome:** An OpenCode operator can distinguish where a first wake context retry was refused.

**Target:** OpenCode V2 context hook at origin/main `6b756d7b2b8070a9e2aced302aadf8ce9991a9b7`.

**Scope:** First-context refusal logging in the plugin and coverage through the existing isolated JS caller fixture.

**Constraints:** Preserve the exact visible error, one-retry budget, deadlines, request arguments and custody checks. Log no payloads, identifiers, tokens, or raw HTTP data. Do not change the service, installed system, or stale queued-wake handling. No replay, commit, push, or deployment.

**Completion criteria:** Every existing first-context retry refusal emits one fixed-field warning that identifies the reason, whether the guarded request was sent, and the response class when available. The isolated fixture verifies the diagnostics and unchanged request, attachment and ACK behavior on success and refusal.

**Requirement baseline:**
{"source":"work-record-initial","outcome":"An OpenCode operator can distinguish where a first wake context retry was refused.","scope":"First-context refusal logging in the plugin and coverage through the existing isolated JS caller fixture.","constraints":"Preserve the exact visible error, one-retry budget, deadlines, request arguments and custody checks. Log no payloads, identifiers, tokens, or raw HTTP data. Do not change the service, installed system, or stale queued-wake handling. No replay, commit, push, or deployment.","completion_criteria":"Every existing first-context retry refusal emits one fixed-field warning that identifies the reason, whether the guarded request was sent, and the response class when available. The isolated fixture verifies the diagnostics and unchanged request, attachment and ACK behavior on success and refusal."}

**Relationships:**
{"schema_version":1,"sources":null,"pull_requests":[]}

**Risk:** Elevated

**Complexity:** Simple

**Reason:** The V2 plugin and package test are unclassified paths under the effective Redline policy. One localized diagnostic change; no API or persistence surface.

**Discovery:** The four identical errors in `integrations/opencode/.opencode/plugins/pallium-v2.mjs` require the initial typed `relay_busy` response. The last error collapses a failed guarded request and a rejected success response. The existing Relay HTTP observer can capture guarded response headers and transport failure without changing the request body. The SQLite guarded claim intentionally refuses a previously claimed or ACKed anchor. Preserve those checks and all existing behavior contracts; no protected contract path is edited.

**Material assumptions:** The existing hook logger and Relay request observer suffice. If either requires a shared request, server, logging infrastructure, or retry-policy change, stop and revise this plan.

**Plan:**
1. Invoke the `/agent-workflow` skill to create the Work Record and classify risk, before any code edit.
2. At the existing explicit refusal throws in the V2 context callback, log one warning via the plugin's best-effort logger. Use fixed reasons for backoff header, budget, local fence, native ownership, unusable response and failed response validation; distinguish admission regression from other response mismatches at the existing check. Wire a separate observer into the guarded call itself, replacing its bare `guard.request()` with equivalent request options plus header and transport callbacks. Classify only numeric status (including distinguishing `409` from `422`), observed transport failure, or no result. Leave the order and conditions of guard checks, request dispatch, attachment and ACK intact. Errors from outside the explicit refusal checks retain their own behavior.
3. Extend `integrations/opencode/tests/v2-plugin.test.mjs` using `contextOutageFixture`. Assert the exact visible error, exact safe warning fields, and request/attachment/ACK counts. Cover guarded HTTP errors, transport failure, invalid success, and a guarded response that snapshots unadmitted before a real fixture poll advances local admission.

**Verification plan:**
- Safe reason, dispatch and response status on refusal → focused first-context tests in `v2-plugin.test.mjs`.
- Unchanged retry, attachment, and ACK behavior → focused first-context tests and affected package test file in an isolated home with fixture-owned network behavior.
- Whole-change qualification → whole-change selector, import boundaries, workflow and diff checks, and the full application lane off the production machine before review or PR.

**Plan review:** Agent technical review: independent clean-context scout GO on Work Record blob `e2d24eb39a3dad2de426973c15df321f71de37c0` against `6b756d7b`. The revised plan observes the guarded call itself and covers a held response across admission advancement. The review found the request, logging, custody and caller error constraints intact.

**Approvals:** Not required at this risk level.

**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

Branch `fix/opencode-first-context-refusal-diagnostics` from exact origin/main `6b756d7b2b8070a9e2aced302aadf8ce9991a9b7`. Independent plan review cleared edits to `integrations/opencode/.opencode/plugins/pallium-v2.mjs` and `integrations/opencode/tests/v2-plugin.test.mjs`. The owning OpenCode reliability roadmap remains with the coordinating session.

The plugin now observes guarded response headers and transport failure without parsing error bodies or changing the guarded request. The first-context tests cover one warning per refusal, exact error and custody counts, plus admission advancement while a guarded response is held.

## Evidence

- Focused offline Windows caller run (Node 24.14.1): 23 passed. Every HTTP call was fixture-owned, with an offline fallback and disposable profile. An earlier attempt used an invalid port and stopped at fixture setup (`new URL()` rejected the port); it supplied no regression evidence.
- Tested plugin blob `8d47388f1d76b2e7330b2a61f019bc328a407704`; caller-test blob `57c42d6c0494706b9bb3fb9d3e2f038a65f26383`, both based on `6b756d7b`.
- Whole-change selection requires the full non-slow application lane. That lane must run off this production machine. Import boundaries found no violations; Redline classified the JS paths gray without specialist checkpoints. The local workflow check passed.
- The six-minute V2 file run terminated before printing named results. The already-started named run completed: 316 passed, 37 failed, one cancelled. The focused success case passed in the 23-case run, but in the broader run it observed three context calls instead of two at an existing assertion. The guarded request body assertion passed first. That discrepancy has no matching baseline evidence and remains unresolved; the other first-context cases passed.
- Three named failures match recorded history: the two fresh-supersession cases for producer promotion and lifecycle/backend fencing also failed on a recorded earlier main (`opencode-wake-on-send.md`, `opencode-legacy-admitted-anchor.md`); uncertain-terminal stale follow-up also appears in prior verification (`opencode-wake-context-continuity.md`, `opencode-legacy-admitted-anchor.md`). These are historical matches, not a clean-base result on this revision. The 34 remaining named failures outside those three and the first-context success case are unclassified. The old coalesced test's intentional pre-feature RED is not evidence of a failure on this base.

## Handoff

The worktree retains the reviewed implementation for hosted qualification. Five representative failure cases, including the exact guarded retry count, passed on both exact main and the candidate in isolation. This did not explain the broader file failure. The draft may start hosted checks; acceptance remains open.

## Result review

Agent technical review: Independent review cleared the diagnostics diff. Fixed reasons and bounded status values omit identifiers and bodies. `dispatched=true` means the plugin attempted the request. Retry, deadline, custody, attachment, and error behavior are unchanged.

Reviewed revision: Base `6b756d7b`; plugin `8d47388f1d76b2e7330b2a61f019bc328a407704`; caller tests `57c42d6c0494706b9bb3fb9d3e2f038a65f26383`.

Verification adequacy: 23 focused tests and the five-case base/head comparison passed. The full non-slow hosted lane and disposition of the broader V2 failure remain pending.
