<!-- agent-workflow:start -->
**Requirement baseline:**
{"source":"Maintainer-approved replay-idle slice (approval and review evidence retained privately)","outcome":"A replayed Claude Stop idle intent alone never grants wake eligibility, and after successful processing an unchanged retained intent causes no recurring SQLite call or canonical write.","scope":"core/claude_wake.py (register, recover_intents and the row-removal paths), focused tests in the Claude wake test files, and this Work Record.","constraints":"No new durable schema, worker, polling loop or dispatch fence. No in-place downgrade. Ordinary prompts, natural pull, original durable ACK and exact reservation/successor custody unchanged.","completion_criteria":"Focused regression tests pass on the real registry; the affected Claude wake suites pass; independent plan review before edits and result review after."}

**Outcome:** A replayed Claude Stop idle intent alone never grants wake eligibility, and after successful processing an unchanged retained intent causes no recurring SQLite call or canonical write.

**Target:** `core/claude_wake.py`, plus focused tests.

**Scope:** core/claude_wake.py (register, recover_intents and the row-removal paths), focused tests in the Claude wake test files, and this Work Record.

**Constraints:** No new durable schema, worker, polling loop or dispatch fence. No in-place downgrade. Ordinary prompts, natural pull, original durable ACK and exact reservation/successor custody unchanged.

**Completion criteria:** Focused regression tests pass on the real registry; the affected Claude wake suites pass; independent plan review before edits and result review after.

**Risk:** High

**Complexity:** Moderate

**Reason:** This changes wake eligibility on the incident path. The diff is local to one module and has no caller-visible dispatch change.

**Discovery:**
- Defect:
  1. A Stop's idle intent X is not applied live.
  2. The next prompt's busy publication and its metadata callback both fail.
  3. Startup or reconcile replay then applies X as idle, so a wake can be reserved into a running turn.
- Replay activation is the only endpoint reactivation when both the Stop's register request and its Relay turn were lost, so it is kept but deduplicated.

**Material assumptions:**
- The in-memory map is progress only, never idle proof; disproved if any path reads it to grant idle. Action: stop and return to planning.
- Only replayed idle intents are retained on disk after success; disproved if a busy or close replay is retained. Action: extend the dedup to that path before review.
- Replay activation is the only reactivation path when both the Stop request and its Relay turn were lost; disproved if another path covers it. Action: drop replay activation instead of deduplicating it.

**Plan:**
1. `register(..., replayed=False)`. `recover_intents` passes `replayed=True`.
2. **One in-memory map**, `_handled`: scope key → `(intent_id, stage)`.
   - Stages are `replay-persisted`, `replay-completed`, `live-applied` and `live-completed`.
   - Entries are popped on replacement, close, revocation recovery, pre-scoped cleanup and capacity eviction (after a successful removal only).
   - The map is bounded by registered rows and is never idle proof.
3. **Live idle X:**
   - Write and install idle, then record `live-applied` before activation.
   - Then activate, unlink, and record `live-completed`. The entry advances even if the unlink fails.
   - A `live-applied` retry runs activation and the exact unlink only, never re-applying idle.
   - A `live-completed` duplicate is inert.
4. **Replayed idle X:**
   - Write busy and record `replay-persisted`, then activate and record `replay-completed`. Never unlink.
   - A `replay-persisted` retry activates only.
   - A completed entry is skipped.
   - A failed write keeps that scope busy in memory and retries; there is no registry-wide refusal.
   - A replay-only X still confirms once through its own live request.
   - A replayed idle with no row never evicts: at capacity it is deferred until space exists, so retained intents cannot evict each other forever. Live admission keeps its eviction.
   - Consequence: at capacity, a replay-only endpoint (both its Stop request and its Relay turn lost) is not reactivated until space exists or its next live hook request.

5. **Known residual (accepted):** a failed unlink, then an observed busy turn, then a service restart, then a delayed duplicate Stop request may re-arm idle, so a wake can interrupt that turn.

6. **Outside this fix (pre-existing):** an invisible new prompt, and atomic host admission.

**Verification plan:**
- Replayed idle: one canonical write, then activation retries, then zero writes and calls -> `tests/test_claude_wake_durability.py::test_replayed_idle_one_write_then_activation_retries_then_zero_calls`
- Live activation failure (False and raising), observed busy, reconcile, delayed identical request: inert -> `tests/test_claude_wake_durability.py::test_live_activation_failure_then_busy_then_reconcile_never_reapplies_idle`
- Failed-unlink duplicate after observed busy: inert -> `tests/test_claude_wake_durability.py::test_failed_unlink_duplicate_live_request_is_inert_after_observed_busy`
- Replay write fault-once: scope fenced, other scopes eligible, busy persists across reopen -> `tests/test_claude_wake_durability.py::test_replay_write_fault_once_fences_scope_then_persists_busy`
- Capacity eviction, then the same retained X: deferred while full, recreated once space exists, map bounded -> `tests/test_claude_wake_durability.py::test_capacity_eviction_drops_handled_entry_so_retained_replay_recreates`
- Two retained replayed idles at capacity: no eviction cycle, zero later writes and activations -> `tests/test_claude_wake_durability.py::test_retained_replayed_idles_at_capacity_never_evict_each_other`
- A genuine live request after restart confirms -> `tests/test_claude_wake_durability.py::test_startup_replays_pre_http_idle_intent_as_unconfirmed_until_live_request`
- Affected Claude wake suites pass -> pytest on the five `tests/test_claude_wake_*` files, then whole-change CI

**Plan review:**
Agent technical review: independent agent plan review GO on Work Record blob 3132393420b2. The capacity-deferral delta follows a manager preflight finding; its independent result review is pending.

**Approvals:** Approved by user 2026-12-02: "i approve", given directly for this fix after it was presented with the capacity deferral and the rare restart-interruption residual. Earlier approvals of the slice are retained privately. This does not replace independent review or CI.

**Exceptions:** —

**State:** Ready for review
<!-- agent-workflow:end -->

## Result review

Agent technical review: independent non-implementer GO on the capacity and eviction delta. Exact receipt retained privately.
Reviewed revision: `f97eae13`.
Verification adequacy: both new capacity regressions fail on the prior revision and pass on the fix; `tests/test_claude_wake_durability.py` 128 passed, 2 skipped. Whole-change CI is still required.
