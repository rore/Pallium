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
{"schema_version": 1, "sources": null, "pull_requests": ["https://github.com/rore/Pallium/pull/472", "https://github.com/rore/Pallium/pull/470"]}
**Risk:** High
**Complexity:** Moderate
**Reason:** It changes when Relay releases a wake anchor (SQLite wake custody) and the plugin's concurrency around native submission.
**Discovery:** See "Investigation" below: a stock lost-response reproduction shows grant, no native input, ordinary ACK, `legacy` re-submit and the incident's failed idle. Relay already defers owner change, detach and close while a granted wake is unsettled. A rejected poll response can reset `wakeBusy` while a flight runs, so `wakeBusy` is not an issue-through-prompt fence.
**Material assumptions:** Only `runWake` invokes the native wake prompt, and it checks `current()` synchronously before that call, so a retired item cannot enter it. Wake generations only increase. If either stops holding, the proof is unsound.
**Plan:** Server: the view adds `unissued`. A marked issue never authorizes a prompt: it releases a settled anchor (issued 1 with no wake claim, or issued 0 because no grant committed) like skipped, or, while the anchor is unsettled and unclaimed, authorizes in the same writer transaction (`granted` at issued 0, `legacy` at issued 1), so no ordinary ACK can commit between the check and the authorization. Other cases (NULL issued, wake-claimed) answer `unreleased` with no change. The anchor is looked up only for marked issues. Plugin, on the live item only:
- The proof record exists only for strictly newer generations and is seeded from `unissued === true` of the exact identity.
- The first issue is unmarked. A marked retry is sent only after an unmarked issue got no response.
  - A marked authorization never falls through to another issue. It authorizes the prompt only as the sole open marker for the binding.
  - On `unreleased`, the flight continues unmarked only with no open marker.
  - At the prompt boundary, after `owned` and `current`, the open marker is rechecked synchronously before `attempted` is set.
- While a marked issue may still commit, an owner-lifetime `openMarks` entry for the exact binding blocks unmarked issues and prompts, across item recreation under the same owner. Marked retries stay allowed. The entry clears on a definitive `unreleased` with no other open marker, on `skipped` (exact release), or when a newer scope or generation of the endpoint proves the binding can no longer match.
- `attempted` is sticky and set before the prompt.
- An exclusive `issueFence` covers issue through prompt.
- The record resets on scope change.
**Verification plan:**
- Relay positive and negatives, schema strictness, view, stale generation → `tests/test_opencode_relay_wake_e2e.py`, `tests/test_opencode_wake_on_send.py`.
- Plugin seed, already-issued first observation, sticky attempted, stale generation, rejected-poll overlap, restart → `integrations/opencode/tests/v2-plugin.test.mjs`.
- Stock 2.4.4 acceptance and controls → `tests/test_opencode_queued_stale_wake_e2e.py`.
**Plan review:** Agent technical review: independent Pallium manager, technical plan review of 2026-12-09. Technical GO on the proof plan with one exclusive per-item fence from issue through prompt; earlier rounds rejected a timed grace and an instance-level ledger.
**Approvals:** Approved by user 2026-12-09 10:12 UTC: "approved both"
**Exceptions:** —
**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

- Result review round 1, NO-GO on `2f71289a`: a marked issue that timed out locally could commit after a later flight prompted. Corrected in `2078fc2e` and `6f179cd7` (the response schema admits `unreleased`).
- Relay wake e2e: 107 passed. Covered: strict-True schema, `unreleased` over HTTP, a marked issue at issued 0 that neither grants nor skips, the ordering where the server cannot tell a stale marker, and the claimed-then-ACKed anchor never released.
- Plugin (at `7aa372b6`): 337 tests, 335 passed with the live port blocked. The final-head counts are below. The 2 failures are the "fresh supersession" pair, which also fail on the parent revision. New tests: the counterexample (the unknown marked outcome retires the generation; exactly one unmarked issue; no prompt), a single loss where the genuine wake prompts once, and a first issue that is unmarked. Mutation: without `retiring`, the counterexample test fails.
- Result review round 2, hold on `58297c84`: the per-item flag did not survive item recreation after a refused or aborted detach. Corrected in `cf03b9e0` with an owner-lifetime fence. Tests `e4392735` and `c5b0eb3a` cover:
  - recreation after detach refused or aborted, with the recreated retry answered `unreleased` and no unmarked issue or prompt;
  - definitive clearing, a still-open second marker, and pruning by a newer generation.
  Mutation: with an item-scoped fence, both `unreleased` recreation variants fail. Plugin on the final head: 344 tests, 340 passed. The failures are the known "fresh supersession" pair plus 2 load flakes, which pass 3/3 alone.
- Result review round 3, liveness gap on `e8034e9f`. If the first unmarked issue never commits and the marker's response is lost, the open fence blocks unmarked issues, while Relay answered every marked retry `unreleased` against a settled anchor with issued=0. Corrected at the writer: a marked issue on issued=0 with a delivered or missing anchor now takes the existing never-issued skip. A pending issued=0 anchor stays `unreleased`, and NULL or claimed custody is unchanged. `test_marked_issue_skips_a_never_granted_settled_anchor_and_fences_a_late_unmarked_issue` covers it: ordinary ACK, marked retry skipped, delayed unmarked issue 409 stale, next generation granted. It fails with the branch disabled. Relay wake e2e plus wake-on-send: 125 passed.
- Merge-readiness review round 4 (original PR #470): an ordinary ACK could commit between a marked `unreleased` answer and the following unmarked issue, whose `legacy` then authorized a prompt for an ACKed delivery. Corrected by authorizing an unsettled marked issue atomically at the writer. The plugin prompts on it only as the sole open marker and never sends a further issue.
  - Relay: `test_marked_issue_authorizes_atomically_so_a_later_ack_cannot_reopen_legacy` (unmarked granted, marked legacy, ACK, marked skipped, unmarked 409 stale). Relay wake e2e plus wake-on-send: 126 passed.
  - Plugin: sole-marker authorization prompts once with issues [unmarked, marked]; a marked authorization while an earlier marker is unknown does not prompt; the `unreleased` fallback continues unmarked only with no open marker. The 25 grant, marker, recreation, counterexample and pruning tests pass. Full file: 347 tests. The failures are the known "fresh supersession" tests and one load flake.
  - The prompt-boundary recheck is defensive: a same-key marker can only come from a new item, whose creation already fails the old flight's `current()`.
  - Stock custody control made non-vacuous: it asserts the exact native wake input exists and requires a same-generation unmarked `legacy` retry before checking markers. Stock 2.4.4: 3 passed on the final tests.
- Hosted CI on the original PR's last head: a Linux 3.12 failure of `test_compacted_admitted_wake_uses_exact_stock_page[remote-url]` (no public ACK observed). That family fails intermittently on main with other parameters, it covers the admitted path rather than `issue`, and all 56 cases pass locally on this branch. A 3.13 `relay_busy` 503 in the setup of `test_http_enroll_settlement_distinguishes_held_calls` is a known pre-existing flake on main and other branches.
- Initial stock proof (separate from the final plugin results): stock 2.4.4, 3 passed on `7aa372b6`. The stock paths are unchanged since:
  - Lost grant: issue #1 unmarked, the marked retry answered `skipped`. No wake native input, model call or failed idle; one ACK. The next message wakes once and reaches a succeeded first idle.
  - Control: unmarked `granted` then `legacy`, and never `skipped`.
  - Queued admission: unchanged.

## Investigation
Symptom: an idle OpenCode wake turn failed with `Pallium wake context response
has no matching delivery`. An ordinary turn had already ACKed the delivery.
Seen twice on the installed host on 2026-12-09, with no duplicate action.

Evidence (reporting-only stock 2.4.4 witnesses in
`tests/test_opencode_queued_stale_wake_e2e.py`):

- Queued-admission control: a wake queued during a busy turn was admitted at
  the next model step (about 0.27 s after enqueue). It delivered once, and the
  first idle succeeded. This shows that stock can admit at the next model step.
  It does not rule out a long-queued first submission in the incident, and it
  does not bound queue delay under every condition or on 2.4.6.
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

Status: plan review history. Round 1 rejected a timed grace, round 2 rejected an instance-level ledger, and round 3 gave a technical GO with an exclusive per-item fence (2026-12-09). Result review rounds then added the marked-never-authorizes rule, the owner-lifetime open-marker fence and the never-granted settled skip. The current design is the **Plan** field above.

## Result review

Agent technical review: independent Pallium manager, technical result review of 2026-12-09 on the reviewed revision below. GO:
- The runtime and tests match the tested tree.
- The writer orders the marked issue's settlement check and its authorization atomically.
- A prompt requires no unresolved marker, even after the ownership await.
- The final stock control asserts the native wake input plus a same-generation unmarked `legacy` retry.
Reviewed revision: `e9ee1beaf871415a66aeb46ef512406e9013d5f0`
Verification adequacy: The focused Relay suites (126 passed) and stock 2.4.4 (3 of 3 on the final tests) are adequate.
- Existing window, not closed: after any authorization (first grant or marked), an ordinary ACK can still commit before stock admits the native prompt. This PR does not add global ACK fencing.
- Accepted or ambiguous native admission keeps the existing custody path.
- Hosted run on the reviewed revision: Python 3.13, Windows smoke, select and redline passed. Python 3.12 had 4623 passed and 1 failed: `tests/test_hermes_mcp.py::test_hook_mcp_reply_message_contract_e2e[mcp-2401]`, a `relay_busy` 503. That test is off the OpenCode wake path and belongs to the pre-existing `relay_busy` flake class; it was not rerun.
- Human result review and the PR review checkpoints still apply.

### Earlier result review (original PR, superseded by round 4)

Earlier technical review: independent Pallium manager, technical result review of 2026-12-09 on the reviewed revision below. Technical result GO:
- For an exact issued=0 binding, a settled anchor can be released because no grant committed, and a delayed issue against that released identity is stale.
- The pending, NULL and wake-claimed controls keep custody.
- The owner-lifetime fence stops a timed-out marked request from racing a later unmarked prompt after item recreation.
Earlier reviewed revision: `0e94e5c2ec36cf22a2f7d467845889513e545709`
Earlier verification adequacy: adequate for the delta, with the limits below.
- The 125 focused Relay passes, the final plugin ordering controls and the earlier stock witness (`7aa372b6`) together cover the delta. Stock was not rerun on the final head.
- Remaining limitation: an accepted or ambiguous native admission (the prompt was invoked, or a marker outcome is unknown) keeps the existing custody path. It can still fail once visibly, or wait for a natural turn.
- Human result review and the required PR checkpoints still apply.
