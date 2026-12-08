# OpenCode wake on send, without per-chat polling

<!-- agent-workflow:start -->
**Outcome:** OpenCode chats wake when a message is sent to them, without per-chat timer polling, so idle chats put no recurring per-chat load on the Relay writer.

**Target:** Pallium Relay OpenCode wake (`core/opencode_wake_hub.py`, `core/relay.py`, `api/routes.py`, `api/schemas.py`, `storage/sqlite_relay.py`, `storage/sqlite_schema.py`) and the V2 OpenCode plugin. Stock OpenCode only.

**Scope:** An in-process notifier fed by Relay send and reply after commit, one authenticated held wait per OpenCode plugin instance, one bounded due-mail sweep for lost hints, same-owner reacquire of a lapsed 15 s lease on addressed work, removal of the per-chat timer poll for idle chats, and tests including an isolated load check and a stock witness.

**Constraints:** No OpenCode changes. Keep the 15 s lease and the existing wake flow (poll selection, #466 issue gate, context, terminal, same native input ID). Zero recurring per-chat SQL while idle; no bulk lease renewal, no fleet polling fallback. A waiting request holds no worker thread, connection or lock. Hints go only to the enrolled owner and grant no authority. No installed change; the manager owns rollout.

**Completion criteria:** Isolated: 1,000 enrolled quiet chats across 100 instances run only the one due-mail sweep while waiting; a 100-chat burst wakes every owner with its exact endpoint while a foreground turn stays fast. Stock OpenCode 2.4.4: after a quiet interval longer than the lease, a send wakes the chat with the exact payload, delivered/1, first idle succeeded, no extra prompt.

**Requirement baseline:**
{"source": "Manager decisions relay-reply-ddeea4bb and relay-msg-957478ac/06f62c06, 2026-12-08", "outcome": "OpenCode chats wake when a message is sent to them, without per-chat timer polling, so idle chats put no recurring per-chat load on the Relay writer.", "scope": "An in-process notifier fed by Relay send and reply after commit, one authenticated held wait per OpenCode plugin instance, one bounded due-mail sweep for lost hints, same-owner reacquire of a lapsed 15 s lease on addressed work, removal of the per-chat timer poll for idle chats, and tests including an isolated load check and a stock witness.", "constraints": "No OpenCode changes. Keep the 15 s lease and the existing wake flow (poll selection, #466 issue gate, context, terminal, same native input ID). Zero recurring per-chat SQL while idle; no bulk lease renewal, no fleet polling fallback. A waiting request holds no worker thread, connection or lock. Hints go only to the enrolled owner and grant no authority. No installed change; the manager owns rollout.", "completion_criteria": "Isolated: 1,000 enrolled quiet chats across 100 instances run only the one due-mail sweep while waiting; a 100-chat burst wakes every owner with its exact endpoint while a foreground turn stays fast. Stock OpenCode 2.4.4: after a quiet interval longer than the lease, a send wakes the chat with the exact payload, delivered/1, first idle succeeded, no extra prompt."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:fix-opencode-plugin-reliability"}],"pull_requests":[]}

**Risk:** High

**Complexity:** Moderate

**Reason:** Red zones api/routes.py and storage/sqlite_relay.py; changes when OpenCode wakes and who may reacquire a lapsed owner lease (a contract surface). Moderate: one notifier, one route, one indexed query, one plugin loop.

**Discovery:** The plugin's 2.5 s timer polled every chat; each poll is a writer transaction renewing a 15 s owner lease (about 56 writes/s at about 140 chats). Relay `send` and `reply` return the committed deliveries, so the recipients' owners can be hinted in memory with no extra SQL and for every sender path (HTTP and MCP). `poll` returns `wake: null` when nothing is assigned, so a non-null `item.wake` in the plugin is durable outstanding work that still needs timer polls. The only lease check that blocked a quiet owner was `_opencode_binding` for non-enroll operations; enroll takeover by another owner still requires an expired lease.

**Material assumptions:** One API process serves Relay, so the in-memory hub reaches every waiter; if not, the 30 s due-mail sweep still delivers, later. The owner ID is a per-instance random value that Relay never returns; the wait token is issued only to a writer-verified enroll by that owner.

**Plan:**
1. `OpenCodeWakeHub`: endpoint to enrolled owner, one held wait per owner (cap 256, else 503 Retry-After), coalesced pending hints (32 per answer, 4,096 resident, overflow left to the sweep). Wait tokens are HMAC-derived from a per-process secret (nothing stored). Owners with no wait for 120 s are purged with their bindings and re-enroll on 401.
2. Relay `send`/`reply`: after commit, hint the owners of pending OpenCode deliveries.
3. `POST /relay/opencode/wake/wait`: token-authenticated, up to 25 s; a second wait by the same owner is 409. Every 30 s a background task in the wake-admission lane sweeps one bounded keyset page (256 index rows) each of pending and expired-claim OpenCode deliveries (`idx_relay_deliveries_runtime_due` on runtime, state, endpoint, id), with cursors that continue and wrap.
4. Storage: legacy lease expiry holds for every operation except `poll`, which reacquires the lapsed 15 s lease for the same exact binding under the writer. Another owner may enroll only after the lease expires; at the same location it inherits the exact delivery and native input ID (existing native-history reconciliation, #466 `legacy` resubmit). One shared predicate (issued == 1, not terminal; pre-column rows keep legacy behavior) defers, with 409 and no mutation, the two boundaries that would invalidate a possibly issued input: a moved enrollment (location or scope generation) and a cross-container scope move via `/relay/turn`. Detach (explicit release, keeps IDs) and close (ends the chat; invalidation fences late effects) keep legacy behavior.
5. Plugin: the timer polls only chats with a wake in progress or a hint; one wait loop per instance; a 401 (service restart or purge) triggers one enrollment pass. Discovery passes `native_location`, so chats still bound to this directory are listed even when quiet past the 24 h recent window. Enrollments refused at discovery or in the 401 pass (for example, an old instance's live lease) get one shared retry after 30 s. Only one due-mail sweep runs at a time.
6. Tests: hub unit, route and storage tests, plugin hint and re-enroll test, existing fixtures adapted, isolated scale check, stock witness phase 3.

**Verification plan:**
- Scale -> `tests/test_opencode_wake_on_send.py::test_scale_1000_quiet_chats_run_no_per_chat_sql_and_a_100_chat_burst_stays_bounded` (`-m slow`).
- Stock -> `tests/test_opencode_issue_native_e2e.py` with `PALLIUM_OPENCODE_STOCK_BINARY` (released 2.4.4).
- Regression -> OpenCode relay wake, issue migration, stock history wake, and the plugin suites.

**Plan review:** Manager decisions 2026-12-08: accept the ownership tradeoff, hint only the enrolled owner, keep the 15 s lease, zero idle SQL, simplify (no takeover protocol). Manager technical review of a6527387 (relay-reply-34b2ffe0): HOLD with three fixes (legacy expiry and unsettled-custody refusal; bounded keyset sweep in the wake lane; bounded hub state, single credential, no wait replacement, bounded reconnect) and a load check with real wake work; all addressed in ca8838c7. Re-review (relay-reply-411108ac): load and cursor evidence accepted; two blockers (fresh-restart enrollment refusal and quiet bindings; custody guard at public boundaries) plus a single-sweep guard, addressed in the next revision. Deviation for the manager: guarding detach, close, and same-location takeover broke existing exact-reconciliation and close-fencing tests, and the stock restart witness showed a host stopped before `terminal` would leave the chat deferred forever, so those keep legacy behavior (IDs preserved).

**Approvals:** Manager scope decisions as above. No install authority.

**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence (2026-12-08, isolated)

- Scale (1,000 chats, 100 instances, one event loop as in the service): a quiet round of 100 held waits ran 4 SQL statements (one sweep: two bounded pages). Burst: 100 sends, every owner hinted with its exact endpoint, then real wakes (poll, issue, context, ACK, admitted, terminal; 16 concurrent) drained in 4.91 s, all delivered/1. Meanwhile 44 foreground cycles (send, turn, ACK, reply): median 55 ms, max 553 ms.
- Review fixes: `test_unsettled_native_wake_defers_takeover_and_moves_without_mutation[rival|moved]`, `test_a_quiet_chat_can_pass_to_another_window_and_the_old_owner_is_then_refused`, `test_sweep_pages_past_ineligible_endpoints_and_recovers_after_restart` (one-row pages), `test_hub_refuses_a_second_wait_bounds_hints_and_purges_idle_owners`, plugin `idle chats cost Relay nothing until a hint; a lost wait token re-enrolls once`. The due page plans as `SEARCH relay_deliveries USING COVERING INDEX idx_relay_deliveries_runtime_due` (no sort).
- The original `test_first_context_guard_checks_written_state_at_acquisition[owner]` is restored unchanged (legacy expiry).
- Second review fixes: `test_public_scope_move_defers_while_a_granted_wake_is_unsettled`, `test_unsettled_native_wake_is_inherited_exactly_or_defers_a_move[successor|moved]`, `test_discovery_lists_a_quiet_chat_still_bound_to_this_location`. Stock witness phase 4 (fresh host right after phase 3, before its `terminal`): enrollments [409, 200] via the one retry, then the exact chat woke with no prompt, delivered/1, first idle succeeded (96 s total). Python affected suites 157 passed; plugin 309 pass (only the 2 base failures).
- Stock OpenCode 2.4.4 witness: 3 phases pass (61 s), including 20 s quiet with only wait calls, then exact payload `QUIET_THIRD_ü`, one grant, delivered/1, first idle succeeded, no extra prompt.
- OpenCode relay wake, issued migration, wake-on-send and stock history suites: 155 passed after the review fixes. Stock witness rerun after the fixes: pass (61 s).
- Plugin `v2-plugin.test.mjs`: 309 pass; 2 fail identically on the unchanged base ("fresh supersession requires observed producer promotion before admission" and "fences lifecycle and backend changes during settlement").
- Also failing identically on unchanged main locally: `package includes the lazy field-feedback reference` and `test_capacity_limiter_reserves_released_token_for_waiting_borrower`.
