# Keep unlocked application CI compatible with FastAPI telemetry

<!-- agent-workflow:start -->
**Outcome:** The Windows ASGI request reaches the application instead of failing at telemetry logger creation.

**Target:** Unlocked Pallium application installs in CI.

**Scope:** One shared pip constraint, consumed by the main application jobs and both native qualification workflows.

**Constraints:** No runtime dependency change, telemetry disablement, fixture bypass, installed-package change or SQLite timeout adjustment.

**Completion criteria:** All unlocked application installs use one constraint. A clean Windows resolution with FastAPI 0.165.1 and OpenTelemetry API 1.45.3 serves an instrumented ASGI request. One ordinary PR gate covers the affected Windows node.

**Requirement baseline:**
{"source":"Windows smoke job 145225667498 and manager assignment","outcome":"The Windows ASGI request reaches the application instead of failing at telemetry logger creation.","scope":"One shared pip constraint, consumed by the main application jobs and both native qualification workflows.","constraints":"No runtime dependency change, telemetry disablement, fixture bypass, installed-package change or SQLite timeout adjustment.","completion_criteria":"All unlocked application installs use one constraint. A clean Windows resolution with FastAPI 0.165.1 and OpenTelemetry API 1.45.3 serves an instrumented ASGI request. One ordinary PR gate covers the affected Windows node."}

**Risk:** Elevated

**Complexity:** Simple

**Reason:** The primary CI workflow is red for architecture review. The change affects resolution, not validation selection or application behavior.

**Discovery:** FastAPI 0.165.1 calls `get_logger` with three positional arguments. OpenTelemetry API 1.46.0 made arguments after the name keyword-only. Linux jobs 145225667622 and 145225667801 resolved 1.45.3 and reached their test assertions. Windows job 145225667498 resolved 1.46.0 and failed before the retained-wake assertion. The checked-in lock is not used by these pip installs. Governance installs the project for static import analysis and policy checks; it does not run the failing HTTP path.

**Material assumptions:** The constraint is a temporary CI compatibility measure, not a fix for existing installations or package consumers. Remove after a released FastAPI and unconstrained telemetry API pass the same logged request and Windows node.

**Plan:** Invoke the `/agent-workflow` skill to create the Work Record and classify risk, before any code edit. Append `-c` with one repository-relative file to the six application pip commands. Keep unrelated installers unchanged.

**Verification plan:** Install coverage → enumerate workflow commands; all six application installs must use the constraint, governance and tool-only installs must not. HTTP compatibility → resolve the pair into disposable Windows paths and serve a telemetry-enabled request. Hosted regression → Windows smoke already runs `tests/test_codex_retained_wake.py::test_session_start_lock_budget_claims_emits_and_acks_once`, whose `session_start-released` setup failed in job 145225667498. Full qualification → the ordinary PR workflow; keep unrelated failures visible.

**Plan review:** Agent technical review: independent architecture reviewer gave GO after verification named the exact existing Windows smoke node and separate telemetry-enabled HTTP control. Six installs, with no governance or runtime change.

**Approvals:** Not required at this risk level.

**Exceptions:** —

**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation and verification

The OS split in this run is consistent with release timing. The two Linux jobs selected 1.45.3 before PyPI uploaded the 1.46.0 wheel at 17:20:17.954 UTC on December 4; Windows selected 1.46.0 afterward. FastAPI 0.165.1 declares `opentelemetry-api>=1.44.0` without an upper bound. The incompatible call is not Windows-specific.

Six unlocked application installs use `.github/ci-constraints.txt`; governance and standalone tooling do not. The constraint pins only `opentelemetry-api==1.45.3`.

On Windows CPython 3.13, a clean target resolution using the candidate constraint selected 1.45.3 with FastAPI 0.165.1. `pip check` found no broken requirements in the isolated HTTP control environment. An in-process TestClient request with logging enabled invoked the supplied logger provider once and returned HTTP 200. No application database or installed service was used. Three affected workflow contract checks passed. A separate command verified the six application pip commands. The whole-change selector requires the full hosted lane; the exact Windows regression and the full lane remain pending.

## Result review

Agent technical review: independent architecture reviewer inspected the six install sites and constraint, and gave GO for the scoped candidate.

Reviewed revision: base `979fa81d`; constraint `fa29ac3b`, primary workflow `1dfacd54`, Hermes `4025c426`, OpenCode `50f8acf8`.

Verification adequacy: the Windows control exercises the real FastAPI logger call; the existing Windows smoke job and full hosted application lane remain necessary. This does not qualify ordinary unconstrained installs.
