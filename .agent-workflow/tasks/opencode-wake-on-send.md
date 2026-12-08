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
1. `OpenCodeWakeHub`: endpoint to enrolled owner, one held wait per owner (cap 256, else 503 Retry-After), coalesced pending hints (32 per answer), wait token stored as a SHA-256 hash.
2. Relay `send`/`reply`: after commit, hint the owners of pending OpenCode deliveries.
3. `POST /relay/opencode/wake/wait`: token-authenticated, up to 25 s; one service-wide indexed due-mail sweep every 30 s (`idx_relay_deliveries_runtime_due`).
4. Storage: the same owner reacquires its lapsed lease on addressed work; another owner may take over only after the lease expires (manager decision: no indefinite protection for a quiet window).
5. Plugin: the timer polls only chats with a wake in progress or a hint; one wait loop per instance; a 401 (service restart) triggers one enrollment pass.
6. Tests: hub unit, route and storage tests, plugin hint and re-enroll test, existing fixtures adapted, isolated scale check, stock witness phase 3.

**Verification plan:**
- Scale -> `tests/test_opencode_wake_on_send.py::test_scale_1000_quiet_chats_run_no_per_chat_sql_and_a_100_chat_burst_stays_bounded` (`-m slow`).
- Stock -> `tests/test_opencode_issue_native_e2e.py` with `PALLIUM_OPENCODE_STOCK_BINARY` (released 2.4.4).
- Regression -> OpenCode relay wake, issue migration, stock history wake, and the plugin suites.

**Plan review:** Manager decisions 2026-12-08: accept the ownership tradeoff, hint only the enrolled owner, keep the 15 s lease, zero idle SQL, simplify (no takeover protocol).

**Approvals:** Manager scope decisions as above. No install authority.

**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence (2026-12-08, isolated)

- Scale (1,000 chats, 100 instances): quiet round of 100 held waits ran 1 SQL statement (the sweep). Burst of 100 sends: every owner hinted with its exact endpoint in 2.14 s; a foreground `/relay/turn` took 8 ms.
- Stock OpenCode 2.4.4 witness: 3 phases pass (61 s), including 20 s quiet with only wait calls, then exact payload `QUIET_THIRD_ü`, one grant, delivered/1, first idle succeeded, no extra prompt.
- `tests/test_opencode_relay_wake_e2e.py`, `test_opencode_wake_issued_migration.py`, `test_opencode_wake_on_send.py`: 94 passed. `test_opencode_stock_history_wake_e2e.py`: 56 passed.
- Plugin `v2-plugin.test.mjs`: 309 pass; 2 fail identically on the unchanged base ("fresh supersession requires observed producer promotion before admission" and "fences lifecycle and backend changes during settlement").
- Also failing identically on unchanged main locally: `package includes the lazy field-feedback reference` and `test_capacity_limiter_reserves_released_token_for_waiting_borrower`.
- Changed test expectation: `test_first_context_guard_checks_written_state_at_acquisition[owner]` now covers takeover by another owner, since the same owner may reacquire a lapsed lease.
