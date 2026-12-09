# Claude wake reconciler: signal-driven

<!-- agent-workflow:start -->
**Outcome:** Idle Claude registrations cost no database reads between events; the reconciler runs on send, registration and removal signals, plus a 30 s safety net.
**Target:** `ClaudeWakeReconciler` default tick (`app/claude_wake.py`).
**Scope:** Raise the default reconciler interval from 1 s to 30 s, keep the 2 s shutdown join bound, and wake at the next claim-recovery deadline so signals cannot defer claim recovery. Add regression tests.
**Constraints:** Keep the startup catch-up, every existing signal path, the 30 s claim-recovery cadence, and all wake custody rules unchanged.
**Completion criteria:** Between signals an idle loop makes no recovery pass; a signal still runs one within 1 s.
**Requirement baseline:**
{"source":"User direction 2026-12-08: scale and performance are top considerations; no per-session polling","outcome":"Idle Claude registrations cost no database reads between events; the reconciler runs on send, registration and removal signals, plus a 30 s safety net.","scope":"Change the default interval_seconds from 1 s to 30 s. Add one regression test.","constraints":"Keep the startup catch-up, every existing signal path, the 30 s claim-recovery cadence, and all wake custody rules unchanged.","completion_criteria":"Between signals an idle loop makes no recovery pass; a signal still runs one within 1 s."}
**Relationships:**
{"schema_version": 1, "sources": null, "pull_requests": ["https://github.com/rore/Pallium/pull/465"]}
**Behavior changes:**
[{"classification": "equivalent", "target": "task-context.scope", "before": "Change the default interval_seconds from 1 s to 30 s. Add one regression test.", "after": "Raise the default reconciler interval from 1 s to 30 s, keep the 2 s shutdown join bound, and wake at the next claim-recovery deadline so signals cannot defer claim recovery. Add regression tests.", "reason": "Independent review found the interval change also stretched the shutdown join and could defer claim recovery; keeping both at their existing bounds preserves the original constraints."}]

**Risk:** Elevated
**Complexity:** Simple
**Reason:** Service background loop; one constant.
**Discovery:** The loop waited on its event with a 1 s timeout and then ran one `pending_candidate` read per idle registration, every second, whether or not anything changed (7 idle rows on the installed service; cost grows with idle sessions). Sends to Claude, every `register` and `_remove_locked` already signal the loop, and claim recovery has its own 30 s cadence. The Work Record for demand-driven wakes sets 30 s as the repair cadence.
**Material assumptions:** Cases that no signal covers (a lost signal, an expired claim lease) may now take up to 30 s instead of 1 s to recover. Normal wakes stay immediate.
**Plan:** Raise the default; add `test_reconciler_does_no_idle_reads_between_signals`.
**Verification plan:**
- No idle re-reads; signal still immediate → the new test (fails on main).
- No regression → Claude wake, Codex retained-wake, trace and health suites (402 passed; the two `test_restricted_resume_fences_inflight_until_normal_turn_ack` failures reproduce identically on main in the same file order).
**Plan review:** Agent technical review: independent Pallium manager review (Relay, 2026-12-08) of the plan and result; see Result review.
**Approvals:** Not required at this risk level.
**Exceptions:** —
**State:** Ready for review
<!-- agent-workflow:end -->

## Result review

Agent technical review: independent Pallium manager review over Relay. The first pass on `7b89b227` found two issues. The shutdown join grew from 2 s to 31 s, and a signal just before the claim deadline could defer claim recovery by a full tick. The re-review confirmed both are fixed and asked that the change be described as reducing periodic sweeps rather than eliminating idle enumeration.

Reviewed revision: `c41fd53f`.

Verification adequacy: two new regressions, each failing on main, cover the idle tick and the claim cadence. Claude, Codex, trace and health suites passed (404). The two `test_restricted_resume_fences_inflight_until_normal_turn_ack` failures reproduce identically on main in the same file order. Hosted CI is pending; not installed.
