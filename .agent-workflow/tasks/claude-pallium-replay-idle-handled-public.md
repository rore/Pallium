<!-- agent-workflow:start -->
**Requirement baseline:**
{"source":"Maintainer-approved replay-idle slice (approval and review evidence retained privately)","outcome":"A replayed Claude Stop idle intent alone never grants wake eligibility, and after successful processing an unchanged retained intent causes no recurring SQLite call or canonical write.","scope":"core/claude_wake.py (register, recover_intents and the row-removal paths), focused tests in the Claude wake test files, and this Work Record.","constraints":"No new durable schema, worker, polling loop or dispatch fence. No in-place downgrade. Ordinary prompts, natural pull, original durable ACK and exact reservation/successor custody unchanged.","completion_criteria":"Focused regression tests pass on the real registry; the affected Claude wake suites pass; independent plan review before edits and result review after."}

**Outcome:** A replayed Stop idle intent alone never grants wake eligibility. Once successfully processed, an unchanged retained intent causes no recurring SQLite call or canonical write.

**Target:** `core/claude_wake.py`, plus focused tests.

**Scope:** The replay path in `register()` and `recover_intents()`, and one bounded in-memory map. There is no change to `attempt()`, the hooks, pull, ACK or the live register contract.

**Constraints:** See Requirement baseline.

**Completion criteria:** See Requirement baseline.

**Risk:** High

**Complexity:** Moderate

**Reason:** This changes wake eligibility on the incident path. The diff is local to one module and has no caller-visible dispatch change.

**Discovery:**
- Defect:
  1. A Stop's idle intent X is not applied live.
  2. The next prompt's busy publication and its metadata callback both fail.
  3. Startup or reconcile replay then applies X as idle, so a wake can be reserved into a running turn.
- Replay activation is the only endpoint reactivation when both the Stop's register request and its Relay turn were lost, so it is kept but deduplicated.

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

**Known residual (accepted):** a failed unlink, then an observed busy turn, then a service restart, then a delayed duplicate Stop request may re-arm idle, so a wake can interrupt that turn.

**Outside this fix (pre-existing):** an invisible new prompt, and atomic host admission.

**Verification:**
- Replayed idle: one canonical write, then activation retries, then zero writes and zero calls.
- Live activation failure (returning False, and raising), then observed busy, then reconcile, then a delayed identical request: inert, with no transport and no writes.
- Failed-unlink duplicate after observed busy: inert.
- Replay write fault-once: the scope is fenced, other scopes stay eligible, and busy persists across an actual reopen.
- Capacity eviction, then the same retained X: the row is recreated and activated, not skipped, and the map stays bounded.
- A genuine live request after restart confirms.
- The affected Claude wake suites pass.

**Plan review:** Independent plan review accepted. Result review pending.

**Approvals:** Maintainer approved the slice, its availability cost and the residual above. The exact approval and review records are retained privately.

**Exceptions:** — An earlier proposal was implemented before its plan gate. It is preserved privately and is not part of this change.

**State:** Ready for review
<!-- agent-workflow:end -->
