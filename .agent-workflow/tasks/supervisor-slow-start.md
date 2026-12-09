# Supervisor slow cold start

<!-- agent-workflow:start -->
**Outcome:** On a cold or loaded Windows host, a live API launch that needs up to 240 s to become ready is accepted instead of being killed and restarted from zero.
**Target:** Supervisor API startup budget (`app/supervisor.py`) and the restart wrapper's readiness wait (`scripts/restart-service.ps1`).
**Scope:** Raise _API_START_TIMEOUT_SECONDS from 120 to 240 s and the wrapper's default ReadinessTimeoutSeconds from 180 to 300 s. Update the tests that pin those values and add one regression test.
**Constraints:** Keep the retry structure, the one kill per unverified launch, the attempt count, and every readiness fence (nonce, stop, child exit) unchanged.
**Completion criteria:** The supervisor and wrapper tests pass with the new budgets, and the regression test fails at 120 s.
**Requirement baseline:**
{"source":"User request after the 2026-12-08 installed outage: check why the service does not start","outcome":"On a cold or loaded Windows host, a live API launch that needs up to 240 s to become ready is accepted instead of being killed and restarted from zero.","scope":"Raise _API_START_TIMEOUT_SECONDS from 120 to 240 s and the wrapper's default ReadinessTimeoutSeconds from 180 to 300 s. Update the tests that pin those values and add one regression test.","constraints":"Keep the retry structure, the one kill per unverified launch, the attempt count, and every readiness fence (nonce, stop, child exit) unchanged.","completion_criteria":"The supervisor and wrapper tests pass with the new budgets, and the regression test fails at 120 s."}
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
**Plan review:** Pending, independent Pallium manager. No Agent technical review has happened yet.
**Approvals:** Not required at this risk level.
**Exceptions:** —
**State:** Ready for review
<!-- agent-workflow:end -->
