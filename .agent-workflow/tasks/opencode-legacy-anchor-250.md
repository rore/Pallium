# OpenCode 2.5.0 legacy anchor compatibility

<!-- agent-workflow:start -->
**Outcome:** An OpenCode chat on stock 2.5.0 recovers an admitted, unsettled wake the same way as on 2.4.4 and 2.4.6, including when the wake input is older than the latest 200-message page.
**Target:** `integrations/opencode/.opencode/plugins/pallium-v2.mjs` (`IN_PAGE_HOSTS`, `OUTSIDE_PAGE_HOSTS`), `tests/test_opencode_stock_history_wake_e2e.py`.
**Scope:** Add 2.5.0 to both measured-host sets in the OpenCode v2 plugin's `settleStockHistory` (in-page and outside-page proofs), with version controls in the controlled-host test. No other behavior change.
**Constraints:** Stock OpenCode only; no host patches, server change or live action. Versions not measured keep holding.
**Completion criteria:** On an isolated stock 2.5.0 copy, the stock history oracle matches 2.4.6 and the old-anchor witness settles by the outside-page proof with the next delivery waking exactly once; controlled-host cases settle on 2.5.0 (outside and in page) and hold on 2.5.1.
**Requirement baseline:**
{"source": "2026-12-09 Pallium manager request after the installed stock runtime moved to 2.5.0", "outcome": "An OpenCode chat on stock 2.5.0 recovers an admitted, unsettled wake the same way as on 2.4.4 and 2.4.6, including when the wake input is older than the latest 200-message page.", "scope": "Add 2.5.0 to both measured-host sets in the OpenCode v2 plugin's `settleStockHistory` (in-page and outside-page proofs), with version controls in the controlled-host test. No other behavior change.", "constraints": "Stock OpenCode only; no host patches, server change or live action. Versions not measured keep holding.", "completion_criteria": "On an isolated stock 2.5.0 copy, the stock history oracle matches 2.4.6 and the old-anchor witness settles by the outside-page proof with the next delivery waking exactly once; controlled-host cases settle on 2.5.0 (outside and in page) and hold on 2.5.1."}
**Relationships:**
{"schema_version": 1, "sources": null, "pull_requests": ["https://github.com/rore/Pallium/pull/478"]}
**Risk:** Elevated
**Complexity:** Simple
**Reason:** It enables an existing, approved wake-custody proof on a newly measured host version; a host whose history contract differed could settle a wake that is still pending.
**Discovery:** The installed stock runtime moved to 2.5.0. The plugin only runs its stock-history proofs on the measured set {2.4.3, 2.4.4, 2.4.6}, so on 2.5.0 an old admitted wake stays held.
**Material assumptions:** Stock 2.5.0 keeps the history contract measured on 2.4.4 and 2.4.6 (exact reads return only delivered history; a full newest page is the newest contiguous slice after compaction and committed reverts; a staged revert is visible). Measured here on an isolated copy; later versions are not proven.
**Plan:** Add "2.5.0" to `IN_PAGE_HOSTS` and `OUTSIDE_PAGE_HOSTS`. Add controlled-host cases: outside-page and in-page success on 2.5.0, and a hold on an unmeasured 2.5.1.
**Verification plan:**
- Stock 2.5.0 history contract → the private stock oracle under the ignored `.local/legacy-anchor-oracle/`, compared with the 2.4.6 results.
- Stock 2.5.0 old-anchor recovery → `tests/test_opencode_queued_stale_wake_e2e.py::test_legacy_admitted_anchor_outside_page_settles` with the 2.5.0 binary.
- Version controls → `tests/test_opencode_stock_history_wake_e2e.py` (`o-250`, `o-250-in-page`, `o-unknown-251`).
**Plan review:** Agent technical review: Pallium manager request over Relay, 2026-12-09, for a focused 2.5.0 compatibility pass and, if it passes, only the explicit version addition with version controls.
**Approvals:** —
**Exceptions:** —
**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

- Stock oracle on an isolated copy of the 2.5.0 CLI (`opencode v2.5.0`; service and `/api/info` report 2.5.0): every recorded fact equals the 2.4.6 run, including exact-read equality with the ordered history after compaction, 404 for unknown and queued items, the full newest page as the newest contiguous slice, staged revert visibility, and committed reverts past and before the input.
- Stock 2.5.0 witness (`test_legacy_admitted_anchor_outside_page_settles`, same test-only context view as on 2.4.6): the input was aged by 50 ordinary turns (203 messages); the new owner settled it about 2.6 s after the refusal was lifted, by the oldest page idle (196 messages from the newest); the next delivery produced one wake input, was ACKed once, and its first idle succeeded.
- Controlled host: the 18 `o-*` cases pass, including `o-250`, `o-250-in-page` (settle) and `o-unknown-251` (holds). `o-250` and `o-250-in-page` fail on the previous plugin.

## Result review

Agent technical review: Pallium manager result review over Relay, 2026-12-09: GO. The runtime change is limited to the two exact version sets; an unmeasured 2.5.1 holds.
Reviewed revision: 87e84c3dc9ddbdfcd3fa5aa0340258bd5d7e793a
Verification adequacy: Adequate. The 18 controlled-host cases and the isolated stock 2.5.0 oracle and witness (with the documented test-only context view) cover the version addition and its holds.
