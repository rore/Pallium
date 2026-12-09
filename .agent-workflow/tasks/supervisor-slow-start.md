# Supervisor slow cold start

<!-- agent-workflow:start -->
**Outcome:** On a cold or loaded Windows host, a live API launch that needs up to 240 s to become ready is accepted instead of being killed and restarted from zero.
**Target:** Supervisor API startup budget (`app/supervisor.py`) and the restart wrapper's readiness wait (`scripts/restart-service.ps1`).
**Scope:** Raise _API_START_TIMEOUT_SECONDS from 120 to 240 s and the wrapper's default ReadinessTimeoutSeconds from 180 to 300 s. Update the tests that pin those values and add one regression test. Also raise the CLI readiness wait (install/start/restart, `_SERVICE_READINESS_TIMEOUT_SECONDS`) to 300 s and derive the install timeout message from it.
**Constraints:** Keep the retry structure, the one kill per unverified launch, the attempt count, and every readiness fence (nonce, stop, child exit) unchanged.
**Completion criteria:** The supervisor and wrapper tests pass with the new budgets, and the regression test fails at 120 s.
**Requirement baseline:**
{"source":"User request after the 2026-12-08 installed outage: check why the service does not start","outcome":"On a cold or loaded Windows host, a live API launch that needs up to 240 s to become ready is accepted instead of being killed and restarted from zero.","scope":"Raise _API_START_TIMEOUT_SECONDS from 120 to 240 s and the wrapper's default ReadinessTimeoutSeconds from 180 to 300 s. Update the tests that pin those values and add one regression test.","constraints":"Keep the retry structure, the one kill per unverified launch, the attempt count, and every readiness fence (nonce, stop, child exit) unchanged.","completion_criteria":"The supervisor and wrapper tests pass with the new budgets, and the regression test fails at 120 s."}
**Behavior changes:**
[{"target": "task-context.scope", "classification": "requirement-change", "before": "Raise _API_START_TIMEOUT_SECONDS from 120 to 240 s and the wrapper's default ReadinessTimeoutSeconds from 180 to 300 s. Update the tests that pin those values and add one regression test.", "after": "Raise _API_START_TIMEOUT_SECONDS from 120 to 240 s and the wrapper's default ReadinessTimeoutSeconds from 180 to 300 s. Update the tests that pin those values and add one regression test. Also raise the CLI readiness wait (install/start/restart, `_SERVICE_READINESS_TIMEOUT_SECONDS`) to 300 s and derive the install timeout message from it.", "reason": "The CLI readiness wait (120 s) was shorter than the supervisor's 240 s cold-start budget, so install/start/restart could report failure while the service was still starting.", "impact": "CLI install/start/restart wait up to 300 s for readiness; the install timeout message now shows the constant.", "alternatives": "Leave the CLI wait at 120 s; rejected because it gives up before a permitted cold start can finish.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "Approved by user 2026-12-09 09:19 UTC", "verbatim": "ok"}}]
**Relationships:**
{"schema_version":1,"sources":null,"pull_requests":["https://github.com/rore/Pallium/pull/463"]}
**Risk:** Elevated
**Complexity:** Simple
**Reason:** Service startup path; two constants and their tests.
**Discovery:** Installed service, 2026-12-08 08:17 UTC after host start. Attempts 1–3 were each alive and advancing through startup stages (interpreter load 35–75 s, early_storage up to 37 s, embedding_provider 16–42 s, vector_index_load 11–40 s) when the 120 s budget killed them; each restart repeated all of that work. Attempt 4 became ready at 114.8 s on a warmer cache. A fifth failure would have left the service down. Earlier normal starts took 44–71 s. An alternative that grants a live launch a second window without killing it changed ten existing supervisor contracts, so it was dropped.
**Material assumptions:** A hung launch is rarer than a slow one; it now takes up to 240 s to recycle. If startups above 240 s appear, replace the fixed budget with a progress-based one.
**Plan:** Change the two constants, update the pinned test values, add `test_api_start_budget_covers_a_cold_host_startup`.
**Verification plan:**
- Budget and fences → `tests/test_supervisor.py` (100 passed).
- Wrapper default → `tests/test_restart_service.py`.
- CLI readiness default → `tests/test_service.py` (`test_wait_for_service_default_budget_covers_a_cold_start`, fake clock, fails at 120 s).
**Plan review:** Agent technical review: independent Pallium manager, two technical plan reviews of 2026-12-09: a retrospective clean-context review of the two-budget change, plus a GO on the CLI extension plan. The evidence proves fencing and budgets, not readiness within 240 s on every host.
**Approvals:** Not required at this risk level.
**Exceptions:** —
**State:** Ready for review
<!-- agent-workflow:end -->

## Result review

Agent technical review: independent Pallium manager, technical result review of 2026-12-09 on the reviewed revision below. GO: the CLI default and the derived install message are the only new runtime changes, all three callers share the default, explicit overrides still work, and the fake-clock test distinguishes both budgets.
Reviewed revision: `967e6f7b`
Verification adequacy: `tests/test_service.py`, `tests/test_supervisor.py` and `tests/test_restart_service.py`: 179 passed, 18 skipped. This is adequate focused evidence. It does not guarantee readiness within the budget on every cold host.
