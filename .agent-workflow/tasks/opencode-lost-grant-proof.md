# OpenCode stale wake after a lost issue grant

<!-- agent-workflow:start -->
**Outcome:** A wake whose issue grant response was lost no longer re-submits after an ordinary turn ACKs its delivery, so no stale native wake input, failed idle or duplicate action occurs, and the next addressed delivery wakes once.
**Target:** `storage/sqlite_relay.py` (`relay_opencode_wake` issue verb, `_opencode_wake_view`), `api/schemas.py`, `core/relay.py`, `integrations/opencode/.opencode/plugins/pallium-v2.mjs` (`runWake`).
**Scope:** Relay wake view `unissued`; an issue-only strict `unsubmitted: true` marker honored only under the exact binding with issued == 1, no wake claim and a delivered anchor, which releases the anchor through the skipped path; plugin runWake proof seeded only from an authoritative unissued snapshot on the live item, a sticky attempted flag set before the native prompt, and one exclusive item fence from issue through prompt invocation.
**Constraints:** No OpenCode patch, timer, polling, scan, schema column or live change. Unproven, attempted, restarted, NULL-issued or stale cases keep the existing legacy custody path. No terminal marking without native evidence.
**Completion criteria:** The stock lost-grant reproduction answers the retry with skipped and shows no wake native input, wake model request, failed idle or second ACK; the next addressed delivery wakes once and reaches a succeeded first idle; the prompt-invoked control keeps legacy; Relay and plugin negatives pass.
**Requirement baseline:**
{"source": "2026-12-09 recurring installed OpenCode wake failures; owner assignment through the Pallium manager", "outcome": "A wake whose issue grant response was lost no longer re-submits after an ordinary turn ACKs its delivery, so no stale native wake input, failed idle or duplicate action occurs, and the next addressed delivery wakes once.", "scope": "Relay wake view `unissued`; an issue-only strict `unsubmitted: true` marker honored only under the exact binding with issued == 1, no wake claim and a delivered anchor, which releases the anchor through the skipped path; plugin runWake proof seeded only from an authoritative unissued snapshot on the live item, a sticky attempted flag set before the native prompt, and one exclusive item fence from issue through prompt invocation.", "constraints": "No OpenCode patch, timer, polling, scan, schema column or live change. Unproven, attempted, restarted, NULL-issued or stale cases keep the existing legacy custody path. No terminal marking without native evidence.", "completion_criteria": "The stock lost-grant reproduction answers the retry with skipped and shows no wake native input, wake model request, failed idle or second ACK; the next addressed delivery wakes once and reaches a succeeded first idle; the prompt-invoked control keeps legacy; Relay and plugin negatives pass."}
**Relationships:**
{"schema_version": 1, "sources": null, "pull_requests": ["https://github.com/rore/Pallium/pull/470"]}
**Risk:** High
**Complexity:** Moderate
**Reason:** It changes when Relay releases a wake anchor (SQLite wake custody) and the plugin's concurrency around native submission.
**Discovery:** See "Investigation" below: a stock lost-response reproduction shows grant, no native input, ordinary ACK, `legacy` re-submit and the incident's failed idle. Relay already defers owner change, detach and close while a granted wake is unsettled. A rejected poll response can reset `wakeBusy` while a flight runs, so `wakeBusy` is not an issue-through-prompt fence.
**Material assumptions:** Only `runWake` invokes the native wake prompt, and it checks `current()` synchronously before that call, so a retired item cannot enter it. Wake generations only increase. If either stops holding, the proof is unsound.
**Plan:** Server: view `unissued`; honor the strict marker only in the exact state and release like skipped. Plugin: live-item proof record for strictly newer generations, seeded from `unissued === true` of the exact identity, sticky `attempted` before the prompt, exclusive `issueFence` held across issue and prompt, reset on scope change.
**Verification plan:**
- Relay positive and negatives, schema strictness, view, stale generation → `tests/test_opencode_relay_wake_e2e.py`, `tests/test_opencode_wake_on_send.py`.
- Plugin seed, already-issued first observation, sticky attempted, stale generation, rejected-poll overlap, restart → `integrations/opencode/tests/v2-plugin.test.mjs`.
- Stock 2.4.4 acceptance and controls → `tests/test_opencode_queued_stale_wake_e2e.py`.
**Plan review:** Agent technical review: @pallium-manager, relay-reply-11f4f81b (2026-12-09). Technical GO on the proof plan with one exclusive per-item fence from issue through prompt; earlier rounds rejected a timed grace and an instance-level ledger.
**Approvals:** Approved by user 2026-12-09 10:12 UTC: "approved both"
**Exceptions:** —
**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

- Relay and wake-on-send: 122 passed, 20 new.
- Plugin: 335 tests, 333 passed. The 2 failures ("fresh supersession requires observed producer promotion before admission", "fresh supersession fences lifecycle and backend changes during settlement") fail identically on the parent revision. Run with the live port blocked.
- Stock 2.4.4, all 3 passed:
  - Lost grant: the retry is answered `skipped`; no wake native input or inbox row, no wake model request, no failed idle; one ACK by the ordinary turn. The next message wakes once and reaches a succeeded first idle.
  - Control: after the prompt is invoked, the retry carries no marker and is answered `legacy`.
  - Queued admission: unchanged.

## Investigation
Symptom: an idle OpenCode wake turn failed with `Pallium wake context response
has no matching delivery`. An ordinary turn had already ACKed the delivery.
Seen twice on the installed host on 2026-12-09, with no duplicate action.

Evidence (reporting-only stock 2.4.4 witnesses in
`tests/test_opencode_queued_stale_wake_e2e.py`):

- Queued-admission control: a wake queued during a busy turn was admitted at
  the next model step (about 0.27 s after enqueue). It delivered once, and the
  first idle succeeded. Live timing shows the incident wake was not a
  long-queued first submission. This does not bound queue delay under every
  condition or on 2.4.6.
- Lost-grant reproduction: the test proxy forwards the first `issue` (Relay
  commits `granted`), then returns 503 to the plugin. The plugin never invokes
  the native prompt; read-only inbox and message polling confirmed no native
  input before the ACK. A new ordinary turn ACKs the delivery. The plugin's
  next poll re-issues: Relay answers `legacy` for the same generation and
  native input ID, the plugin submits the wake, and its first idle fails with
  the incident error.
- Relay forbids an owner change, detach or close while a granted wake is
  unsettled (`issued == 1`, not terminal). So only the granted plugin instance
  can submit that generation.

Status: technical GO from the Pallium manager on the plan below (relay-reply-11f4f81b). Runtime edits are held for the required human plan approval (SQLite custody).

## Plan notes

- Relay wake view: `unissued = (issued == 0)`. NULL never qualifies.
- `issue` accepts a strict, issue-only optional `unsubmitted: true`, carried through the HTTP entry
  point. It is honored only under the exact binding, with `issued == 1`, the wake neither admitted
  nor terminal, a delivered anchor and no wake claim. Relay then releases the anchor (the skipped
  path) without marking the wake terminal. Every other case keeps today's `legacy` behavior.
- Plugin, on the live item only (discarded on retirement or restart):
  - The proof record exists only for a strictly newer generation.
  - It is seeded only from an authoritative `unissued: true` snapshot for the exact identity.
  - The sticky `attempted` flag is set synchronously before the native prompt.
  - One exclusive item lock covers issue through prompt invocation. A second flight returns while
    the lock is held, regardless of `wakeBusy` resets.
- Negative coverage:
  - first observation already issued;
  - a stale lower-generation snapshot;
  - proof in flight, then a rejected poll, then a second flight;
  - retirement and restart;
  - server negatives for each condition.
- Stock acceptance (lost-response repro): no stale native input, no wake model call, no second ACK.
  The next addressed delivery wakes once and reaches first idle successfully. The accepted control
  keeps custody.

## Result review

Agent technical review: pending, independent Pallium manager.
