# Recover OpenCode Relay tools after Pallium startup

<!-- agent-workflow:start -->
**Outcome:** An existing stock OpenCode V2 location keeps access to the Pallium MCP catalog through startup and can execute tools after initialization.
**Target:** Pallium's production MCP startup and its stock OpenCode acceptance test.
**Scope:** Prevent the cached startup refusal by exposing the existing catalog before tool execution becomes available.
**Constraints:** Preserve manual disable, other MCP entries, configuration changes, ordinary prompts and hooks. Refuse tool execution before runtime initialization and after shutdown starts. No session interruption, saved config changes, credentials, upstream patch, or new loop.
**Completion criteria:** Stock OpenCode 2.4.3 negotiates the real catalog while Pallium starts and can call Relay with exact metadata in the same session after initialization. No prompt or intervention is needed to keep the catalog. No tool body executes before initialization.
**Requirement baseline:**
{"source":"OpenCode Relay outage; roadmap finding OC-9","outcome":"An existing stock OpenCode V2 location recovers its Pallium MCP tools automatically after a failed connection during Pallium startup.","scope":"Reconnect only the enabled local Pallium MCP entry after the exact startup 503 clears.","constraints":"Preserve manual disable, other MCP entries, configuration changes, ordinary prompts and hooks, and partial-startup refusal. No session interruption, saved config changes, credentials, upstream patch, or new loop.","completion_criteria":"Stock OpenCode 2.4.3 sees the startup failure, then the same location regains the catalog without manual intervention or a prompt. An existing session can call Relay with exact request metadata. Healthy, unrelated and manually disabled entries are untouched."}
**Behavior changes:**
[{"target":"task-context.outcome","classification":"requirement-change","before":"An existing stock OpenCode V2 location recovers its Pallium MCP tools automatically after a failed connection during Pallium startup.","after":"An existing stock OpenCode V2 location keeps access to the Pallium MCP catalog through startup and can execute tools after initialization.","reason":"Native status could not safely tie a cached failure to the current configuration. Prevent the startup refusal while the listener is reachable.","impact":"Does not recover a cached refusal or an attempt made before a listener exists.","alternatives":"Reconnect only a provably unchanged failed location; manual reconnect remains available.","authority":{"scope":"task","name":"task-owner"},"approval":{"by":"user","reference":"2026-12-03 task-owner reply quoting the exact proposed startup contract","verbatim":"i told you i approve what needs for fixing"}},{"target":"task-context.scope","classification":"requirement-change","before":"Reconnect only the enabled local Pallium MCP entry after the exact startup 503 clears.","after":"Prevent the cached startup refusal by exposing the existing catalog before tool execution becomes available.","reason":"Keep one production catalog and avoid changes to client configuration or reconnect handling.","impact":"The listener accepts catalog negotiation during initialization.","alternatives":"Leave negotiation gated and reconnect each failed location manually.","authority":{"scope":"task","name":"task-owner"},"approval":{"by":"user","reference":"2026-12-03 task-owner reply quoting the exact proposed startup contract","verbatim":"i told you i approve what needs for fixing"}},{"target":"task-context.constraints","classification":"requirement-change","before":"Preserve manual disable, other MCP entries, configuration changes, ordinary prompts and hooks, and partial-startup refusal. No session interruption, saved config changes, credentials, upstream patch, or new loop.","after":"Preserve manual disable, other MCP entries, configuration changes, ordinary prompts and hooks. Refuse tool execution before runtime initialization and after shutdown starts. No session interruption, saved config changes, credentials, upstream patch, or new loop.","reason":"Distinguish schema negotiation from executable operations.","impact":"Clients can read the existing schemas before handoff, while ordinary HTTP and all MCP tool bodies retain readiness gating.","alternatives":"Keep both negotiation and execution unavailable until startup completes.","authority":{"scope":"task","name":"task-owner"},"approval":{"by":"user","reference":"2026-12-03 task-owner reply quoting the exact proposed startup contract","verbatim":"i told you i approve what needs for fixing"}},{"target":"task-context.completion_criteria","classification":"requirement-change","before":"Stock OpenCode 2.4.3 sees the startup failure, then the same location regains the catalog without manual intervention or a prompt. An existing session can call Relay with exact request metadata. Healthy, unrelated and manually disabled entries are untouched.","after":"Stock OpenCode 2.4.3 negotiates the real catalog while Pallium starts and can call Relay with exact metadata in the same session after initialization. No prompt or intervention is needed to keep the catalog. No tool body executes before initialization.","reason":"Verify prevention, unchanged tool identity, and the execution boundary through the native caller.","impact":"The acceptance test proves one successful handshake across startup instead of reconnecting a failed location.","alternatives":"Verify a configuration-bound reconnect if OpenCode exposes a supported mechanism.","authority":{"scope":"task","name":"task-owner"},"approval":{"by":"user","reference":"2026-12-03 task-owner reply quoting the exact proposed startup contract","verbatim":"i told you i approve what needs for fixing"}}]
**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:fix-opencode-plugin-reliability"}],"pull_requests":[]}
**Risk:** Elevated
**Complexity:** Moderate
**Reason:** Redline classifies production startup as gray/watch. Risk is elevated because listener lifecycle and negotiation behavior change; executable tool authority does not.
**Discovery:** The startup gate correctly refuses access to partial resources. Stock OpenCode retains the failed location even after readiness. In isolation, `ctx.mcp.reload()` did nothing. An ephemeral transform that disabled only the configured entry and was then disposed caused one fresh MCP initialize and tools/list.
**Material assumptions:** The real stateless catalog can be built and entered independently of storage and runtime initialization. The same catalog can serve before and after startup with all executable tools guarded by the exact application handoff. Stop if this requires duplicate catalogs or weakens startup, shutdown or transport validation.
**Plan:** See Revised plan for review below. Reuse the existing catalog and refuse tool execution until the current application handoff. The isolated native probe establishes the mechanism; qualify the production contract before rollout.
**Verification plan:**
- Catalog continuity, execution refusal, and ordinary HTTP access → production startup and shutdown fixtures in `tests/test_health.py`, including terminal failure and missing-MCP cases.
- Same existing session and exact tool identity → stock 2.4.3 case in `tests/test_opencode_mcp_native_e2e.py`, compared against the old production factory.
- Repository-wide compatibility and governance → selected whole-change tests, import boundaries, Agent Workflow, and independent result review before publication.
- Claude compaction fixture correction → all five registry states, unchanged native compact hook and byte/request assertions; both Linux lanes and Windows smoke remain required on the combined revision.
- Ordinary Claude batch → preserve the native end-to-end ACK deadline and all capture, flush, ACK, and persisted-delivery assertions; verify the separate lock-expiry tests are unchanged and pass.
- MCP annotation compatibility → production startup and catalogue/metadata controls on `mcp==1.20.0` and the locked SDK; preserve Annotated validators and hidden request Context.
**Plan review:** Agent technical review: clean-context review of the revised plan on `10d1dc59` gave GO on one outer-lifespan MCP manager, exact readiness gating, unchanged embedded ownership, and the native and lifecycle verification plan.
**Approvals:** Approved by user 2026-12-03: “i told you i approve what needs for fixing”, in reply to the quoted proposal to expose the existing catalog during startup and refuse all tool execution until initialization.
**Exceptions:** —
**State:** Ready for review
<!-- agent-workflow:end -->

The first independent plan review withheld GO pending exact configuration ownership and retirement of an in-flight transform. A follow-up stock 2.4.3 probe confirmed that `ctx.mcp.list()` exposes only the name and connection status, not the remote definition or its revision. The documented read cannot prove the status-to-definition binding required by the plan. Do not ship a transform based on that status alone. Next, verify whether the native location-scoped reconnect is callable from the adapter through a supported interface or whether startup negotiation can be made resilient without exposing partially initialized tools. Application source is unchanged at `10d1dc59`. See [OC-9](../../roadmap/features/fix-opencode-plugin-reliability.md#oc-9--relay-tools-stay-unavailable-after-pallium-starts-urgent) in the manager's roadmap checkout for the incident and stock probes.

The published plugin API documents transforms and reload, not the location-scoped connect operation. A disposable stock probe instead accepted initialization and listed a static MCP catalog before startup completed. The same location remained connected after readiness, with no second handshake. Pallium already registers its stateless catalog before building storage. Evaluate reusing that one catalog with the existing readiness gate on all executable tool calls in a revised plan. The alternate project paths and caller-visible startup contract require their own classification and review. The static probe did not run Pallium tools or exercise their access controls.

A second disposable probe used Pallium's real `create_server` and its existing tool-adapter seam. The guarded stateless listener advertised the same 32 schemas. An exact address call while uninitialized produced MCP `isError` before any backend call. The same request after readiness reached the backend stub exactly once with the original OpenCode session metadata. The first probe invocation was rejected by FastMCP's Host check; using the fixture's full loopback origin corrected the fixture without weakening the check.

## Revised plan for review

Remove the startup refusal from **catalog negotiation** rather than trying to
repair OpenCode's cached failure. This prevents the observed failure on future
restarts. It does not reconnect a location that has already cached a refusal
or claim recovery from connection refusal while there is no listener. In the
observed incident, explicit per-location reconnect already restored service.

The task owner approved the revised contract. The independently reviewed
isolated candidate is unchanged. The full local run remains failed as
recorded below; publish for exact-head hosted qualification before merge.

In `app/main.py`, reuse the existing stateless FastMCP construction for
production startup, with one manager owned by the outer lifespan. Have it
accept MCP negotiation before the outer app starts accepting HTTP. Its tool
adapter must refuse every tool body before the existing `_initialized_app`
handoff and after closing starts. Use the same ordinary MCP construction and
bind-host settings; share the instance across the startup boundary. Leave the
embedded `create_app` contract and ownership intact. Preserve `_StartupGate`
for ordinary operational HTTP and WebSocket requests, the initialized/ready
signals, the owner's non-abandoning construction, and missing-MCP behavior.
Do not add a second catalog, middleware that parses MCP JSON, or an OpenCode
plugin side channel. Make no changes outside the selected paths unless the
review shows they are required.

Verify in `tests/test_health.py` that the complete catalog is available before
runtime initialization, its tool bodies have no side effects before handoff
or after closing, and it stays available with the same identity after
handoff. Preserve the existing query, health, diagnostics, WebSocket and
shutdown assertions. Cover terminal failed initialization, lifespan cleanup,
missing MCP support, malformed requests and unchanged transport validation.
In the stock native test, open the exact location while a disposable production
app is starting, observe its identical MCP catalog, release initialization
without a prompt or reconnect, and later run a real Relay address call in the
already-created session with exact request metadata. No live changes are part
of this plan.

Pre-edit Redline on `app/main.py`, the two test files and this record reports
gray/watch on `app/main.py`, no red checkpoint or boundary findings. Risk is
Elevated because the listener lifecycle and negotiation response change.

## Implementation

The outer lifespan starts one stateless manager before the worker starts
building the runtime. The production builder skips the embedded MCP mount.
Only MCP HTTP goes through the early mount; handlers reuse their original
signatures and metadata, and the adapter rejects execution before handoff
and on shutdown. Embedded app callers keep their own manager. The launch
token stays owned by the outer lifespan if the MCP manager fails before any
storage is acquired.

The existing launch and trace tests reflect the explicit production MCP
ownership argument. The shared native MCP test listener now accepts an app
factory, avoiding a separate server harness. The operations guide matches the
new negotiation and tool-execution boundary.

## Evidence

- Stock OpenCode 2.4.3 with the old production factory reproduced the live
  startup 503 and failed before any model request. With the new factory the
  same native journey passed: one handshake, catalog while health still
  reported uninitialized, then exact address and work-reference calls from
  the pre-existing session after initialization. No external model was used.
  The initial fixture setup failures are retained: provider preflight had to
  await the isolated custom provider, and the held build needed its own app
  config binding.
- The affected health, MCP, launch, and trace files passed 170 tests (29
  deselected) before the final missing-MCP control was added. Both final
  startup-control cases passed, covering pre-handoff denial, unchanged
  catalog, metadata, malformed and unacceptable requests, and post-shutdown
  refusal. The final native run passed again after the outer lifespan
  construction change.
- The full Windows non-slow run stopped with 7,676 passes, five skips, two
  expected failures, and two failures. The participant lookup fixture got
  `503 relay_busy` during initial enrollment (640 ms in `setup_pragma`) before
  its detach race. The restart-script fixture required a sibling `pythonw.exe`
  that was absent from the isolated interpreter copy. Both exact tests passed
  unchanged in a serial rerun with the complete CPython installation. The
  full run remains failed. Import boundaries and local Agent Workflow passed.

## Result review

Agent technical review: Independent clean-context review gave GO on the
complete implementation, callers, tests, and guide. It found no bypass of
the execution guard or change to bind-host handling.

Reviewed revision: Uncommitted OC-9 change against `10d1dc59`, including the
outer-lifespan MCP construction and missing-MCP control.

Verification adequacy: The review checked lifecycle ownership, startup
failure, shutdown, transport handling, and fixture isolation. It assessed
the recorded baseline failure and native success; it did not rerun tests.

## Hosted qualification at `27dda030`

[Attempt 1](https://github.com/rore/Pallium/actions/runs/47068134307/attempts/1)
passed Linux 3.13, Windows smoke, Redline, and Agent Workflow. Linux 3.12
failed the Codex retained-wake callback after its claim returned HTTP 200
but before the test observed an ACK response within one second. The exact
case passed serially on both base and PR head; the failed hosted result
does not locate a held lock.

This is the first CI run for [PR #456](https://github.com/rore/Pallium/pull/456).

[Attempt 2](https://github.com/rore/Pallium/actions/runs/47068134307/attempts/2)
failed Linux 3.12 before Hermes's `[scheduled]` host-boundary test reached
its subject. The sender enrollment inside `send()` returned `503 relay_busy`;
the recorder measured 2,078 ms in `session_connection`, 1,952 ms thread CPU,
and no native SQLite error. The unchanged exact case passed serially
(1.41 s). Retain both hosted failures.

Proposed test-only amendment: let this test pass the existing audited
one-writer admission context to `send()` for its sender enrollment only.
Restore native timing before each message write; keep both real sends
and all unchanged scheduling, claim and ACK assertions. Leave other
callers unchanged. Verify the scheduled/refused variants and a caller
using the default helper. Review before editing and publish once.

Independent plan review gave GO for one audited sender enrollment per
send, with native timing restored before message persistence and polling.
Both host-boundary variants and a default `send()` caller passed
(3 tests, 2.14 s). Independent result review confirmed both sends use
separate one-writer scopes, each ending before message persistence,
with the scheduling, claim, and ACK assertions unchanged. Local
Agent Workflow passed. Publish for fresh hosted qualification.

## Hosted qualification at `09822d45`

[Linux 3.12](https://github.com/rore/Pallium/actions/runs/47073446383/job/144138542059)
stopped after 6,817 passes, 48 skips, and two xfails. The OpenCode
wrong-owner `admitted` request returned its expected 409. The subsequent
correct-owner poll, which verifies that the rejection left the wake
unchanged, returned `503 relay_busy` before the writer entered its
transaction. The recorder showed 2,280 ms in `session_connection`,
2,247 ms acquisition-and-cleanup thread CPU, and no native SQLite error.
The unchanged exact node passed serially (1.36 s). Linux 3.13, Windows
smoke, Redline, and Agent Workflow passed on this head.

Proposed test-only amendment: use the existing one-writer admission
fixture for the correct-owner readback poll after the rejected mutation.
Check HTTP 200 before reading the response, and keep the exact full-wake
comparison. Keep the rejected operation and its existing 404/409 checks
under native timing. Run all wrong-binding variants; no production or
deadline change and no retry of the old head.
Independent plan review gave GO for the one-writer readback scope
and unchanged native rejection and exact wake comparison.
All 21 variants passed in 10.07 s. Independent result review confirmed
that only the final readback uses the audited scope, requires HTTP 200,
and compares the full wake. All rejection assertions use native timing.

## Acquisition diagnostic for the next hosted qualification

[Linux 3.13 at `c8cfc8b1`](https://github.com/rore/Pallium/actions/runs/47081846797/job/144167636728)
ran the merge candidate `0b74aa4d` against `979fa81d`. The exact Codex
claim after four successful sends returned `503 relay_busy` before
`BEGIN IMMEDIATE`: 1,933 ms in `setup_pragma`, 1,923 ms thread CPU
across acquisition and cleanup, and no native SQLite error. The
unchanged test passed on the exact merge candidate in isolation. The
Linux 3.12 response-loss case failed at a different acquisition phase,
and Windows smoke failed an elapsed-time assertion. Preserve all three
failures; do not retry this run.

Proposed test-only diagnostic: retarget the existing split recorder to
`tests/test_codex_wake.py::test_delivery_specific_turn_claims_exact_message_beyond_normal_limit`
for GitHub Actions on Linux Python 3.13 only. Keep the real claim, native
deadlines, assertion order, fixture binding, and four-report cap. Update
only the selector and its gate control. Reuse the existing tests for
SQLAlchemy and driver spans, refusal propagation, and cleanup. An armed
pass means the failure did not recur; it does not explain the cost.

Independent plan review gave GO on the exact selector, existing
recorder and unchanged claim. Keep the Python 3.13 restriction so the
same node does not arm a second hosted lane.

The exact claim and full SQLite write-retry control file passed locally
(86 tests, 13.94 s). Selector controls cover the exact Linux 3.13 CI
node, Linux 3.12, a near match, the former node, Windows CI, and local
Linux. The claim test and production code are byte-identical. Local
Agent Workflow passed. The Windows claim run did not arm the recorder;
the gate and split-output controls exercise selection and reporting
separately.

Independent result review gave GO on the exact Linux 3.13 gate and
confirmed the fixture binding, refusal propagation, and four-report cap
remain unchanged. The task owner directed publication with the next
qualification. Use the ordinary PR-triggered run so the same run qualifies
the combined tree and, on a matching refusal, splits the measured setup
cost. Do not dispatch a duplicate or rerun the old head.

Verify the exact Linux 3.13 JUnit testcase has
`relay_acquisition_split=armed`. If the fail-fast job stops before reaching
the case, record the missing observation. On a matching refusal, compare
the paired wall and thread CPU spans for session connection, pool checkout,
setup execute, and the nested driver call. Preserve incomplete samples and
the first failure. Keep the installed API stall separate; this is test-only
evidence and does not instrument the installed service.

## Hosted result and Claude fixture follow-up

[Run 47085567833](https://github.com/rore/Pallium/actions/runs/47085567833)
tested `42ec266c` merged with `979fa81d` (`786bdd59`). Windows smoke,
Redline, Agent Workflow, and CodeRabbit passed. The Linux 3.13 JUnit
artifact shows one exact Codex claim, `relay_acquisition_split=armed`,
passed in 0.697 s. The targeted refusal did not recur.

- [Linux 3.13](https://github.com/rore/Pallium/actions/runs/47085567833/job/144180746931):
  the ordinary Claude batch did not capture the prompt. Its hook logged
  `session_state_write_failed phase=pre_attempt_deadline` before an OS
  lock attempt. Preserve the native batch test and its output/ACK ordering.
- [Linux 3.12](https://github.com/rore/Pallium/actions/runs/47085567833/job/144180746953):
  the compact state test failed while registering its initial idle fixture,
  before launching the compact hook. The fixture proxy hit a broken pipe
  writing the response. That does not establish a compact regression or
  identify which server-side operation outlasted the request.

Both unchanged failing nodes passed on `786bdd59` on Windows in isolation
(2 passed, 5.71 s). The exact-tree control is not hosted qualification.
The first logs and Linux 3.13 JUnit artifact are retained locally.

Proposed test-only change: seed the compact fixture through its existing
loopback ASGI client and assert the real registry route returns 204. Drop
the one-second subprocess registration transport from setup. Keep the native
compact subprocess, the real HTTP bridge for its requests, and every
negative request and state assertion. Real hook registration has separate
positive and refusal coverage. This correction does not address the
ordinary batch lock failure. No rerun or rollout on this evidence alone.

The clean-context plan reviewer gave GO on this test-only correction.
Keep the exact scope resolved by the subprocess, the real compact
subprocess and bridge, and the independent native registration tests.
The first focused attempt returned HTTP 400 in all five variants because
the durable registry requires an intent ID and matching on-disk intent.
The fixture now writes that exact intent before calling the real route,
as the existing registration tests do. No registry validation is bypassed.
All five corrected cases passed locally (11.91 s). The unchanged native
registration control passed in the first focused run. Independent result
review gave GO on the durable seed and unchanged compact oracles.

For the ordinary batch, the hook uses a fresh private sessions directory
and never sets up a competing writer. `pre_attempt_deadline` identifies
the initial lock-file setup, before native locking, rather than a
contended lock or ACK deadline. Proposed test-only change: reuse
`claude_setup_session_lock` for the one target lock. It keeps the real
nonblocking acquisition and fails if that acquisition refuses, but
isolates only the setup clock. Restore native timing before the HTTP
claim; preserve all real HTTP requests, the ordering and delivery
assertions, and the measured `<7 s` ACK deadline. Keep the separate
Claude/Codex pre-attempt and native lock failure controls unchanged.
This does not establish why initial filesystem setup was slow.

Independent plan review gave GO on that narrow clock boundary and
flagged that the fixture is absent from the PR head. It already exists
on current `main` (`979fa81d`) and in GitHub's tested combined tree
(`786bdd59`). Merge the verified base locally before using the fixture;
do not copy it into the PR.

Integrated `979fa81d` and reused the existing one-lock fixture. The
combined change passed 15 focused tests in 14.26 s, including all five
compact cases, the ordinary batch, eight native-lock boundary controls,
and the separate native registration case. Local Agent Workflow passed.
Independent combined result review gave GO. Against `786bdd59`, only
the two fixture sites and this record differ.

The first whole-change local run stopped during collection because the
MCP extra's Windows dependency could not import from the test process.
The existing dependencies import with the test process's Win32 module
directories supplied. The corrected full run keeps its default workers,
all tests and a separate result artifact. It does not replace hosted CI.

## Supported MCP release compatibility

[Review finding](https://github.com/rore/Pallium/pull/456#discussion_r4783319226)
reproduced on stock `mcp==1.20.0` in an isolated dependency target.
The ordinary MCP builder registered successfully; the production
startup test failed before runtime construction with `InvalidSignature`
on `Annotated[str, BeforeValidator(_mask_invalid_work_ref)]`.
That SDK reads postponed annotations using the registered wrapper's
module globals, where the tool's annotation names are absent.

Proposed fix: keep the startup adapter and assign its wrapper the
original tool's resolved `inspect.signature(tool, eval_str=True)`.
Python resolves annotations from the unwrapped callable, keeps
`Annotated` extras and concrete `Context`, and preserves defaults and
parameter kinds. Keep API readiness, transport, validators and tools
unchanged. Do not raise the SDK floor. Add catalogue comparison with
the ordinary builder to the existing startup control, then run the
same caller-surface test against 1.20.0 and the locked SDK. Scope
remains Elevated/Moderate: `app/main.py` is gray; the test is blue.

Before editing, an isolated adapter probe compared every public tool
definition against the ordinary builder. All 32 matched on MCP 1.20.0
and 1.29.1, and injected request Context remained hidden. The independent
plan reviewer gave GO after this check.

The production adapter now exposes the originally resolved signature.
The caller-surface regression passed on both supported MCP 1.20.0 and
locked 1.29.1 (two tests each). The HTTP test compares the complete
catalogue with ordinary registration and retains the readiness, request
metadata, and shutdown checks. Independent result review gave GO.

Local qualification also found a missing dev test dependency after
fixing the MCP import. Both collection failures are retained; use
the existing isolated dev-extras directory and verify imports before
the next full run.

The stock OpenCode 2.4.3 startup case passed with MCP 1.29.1
(1 passed, 38.25 s) using the digest-verified official Windows archive.
It retained the catalogue through startup and called Relay from the
existing location. The installed service was not part of the test.

With the dev extras available, the full Windows lane ran 4,521 passes,
three skips and one expected failure before a Hermes bridge child
failed importing `pydantic`. That child intentionally drops inherited
`PYTHONPATH`; the harness needs a disposable interpreter whose packages
are visible via its own site-packages. Keep the failed run and use a
complete isolated interpreter, including its `pythonw.exe` sibling,
for the next local qualification. No product or test workaround.
The unchanged Hermes case passed with that interpreter (3.98 s).
The next hosted run is warranted by the two reviewed fixture
corrections and the supported-SDK startup fix. Use the ordinary PR
trigger once; retain the full Linux and Windows smoke gates and the
stock OpenCode witness.

## Hosted qualification at `9edef026`

The complete isolated interpreter passed the selected non-slow suite:
9,712 passed, 37 skipped, two expected failures (791.27 s). GitHub's
candidate `9639eaa` has the identical tree. Windows smoke, Linux 3.12,
Redline, and Agent Workflow passed on
[run 47098695016](https://github.com/rore/Pallium/actions/runs/47098695016).
The Linux 3.13 artifact shows the corrected Claude batch passed. The
exact Codex claim passed in 0.563 s with `relay_acquisition_split=armed`;
there is no split refusal sample.

[Linux 3.13](https://github.com/rore/Pallium/actions/runs/47098695016/job/144226537245)
failed `test_expired_claim_retry_still_obeys_target_claim_ack_and_custody_guards[unresolved]`.
The real `retry_target` acquisition returned `setup_deadline` before
`BEGIN IMMEDIATE`, with 1,236 ms in `setup_pragma`, 1,230 ms thread CPU
across acquisition and cleanup, and no native SQLite error. The dispatch
returned before its native `read_thread` call. The retained registration
therefore stayed intact, and the test never exercised the unresolved
native owner path. The subject test and the retry code are unchanged
from `979fa81d`. Preserve this failure; it is not evidence of a failed
native owner cleanup or the cause of the earlier installed API stall.

Independent review confirmed this is a prerequisite but withheld GO on
the admission clock: `retry_target` runs on the dispatch worker and the
fixture must be entered on its owner thread. Do not widen its timing scope.
The unchanged case passed in the full local suite (0.514 s).

Revised test-only plan: observe the real `retry_target` transition for
the `unresolved` case. After one exact typed `setup_deadline` refusal,
require unchanged reservation, claimed delivery and attempt count, and
no native calls or custody change. Then run one ordinary recovery sweep
under native timing. Require the exact retry target to succeed and keep
the original native owner cleanup and delivery assertions. Do not retry
other errors or any successful acquisition, or change any other case.
Use the existing transition observer and add a forced-refusal control
for this exact pre-transaction stage. No retry of the old hosted run.
Independent plan review gave GO on those conditions. The change stays
test-only, with native timing and the other refusal cases unchanged.
All 35 retry-edge tests passed locally (23.09 s), including the forced
`setup_deadline` case and the existing late-begin refusal control.
The whole-change selector requires the full lane. Local Agent Workflow
passed. The production tree is identical to the previous hosted run.
Independent result review gave GO. The Linux 3.12 artifact also
confirmed all five corrected Claude compact cases passed. Publish
this exact test delta once for the required combined hosted gates.

## Hosted qualification at `04afe34d`

[Run 47104769740](https://github.com/rore/Pallium/actions/runs/47104769740)
tested `2dca9eb` against `979fa81d`. Windows smoke, Redline, and Agent
Workflow passed. CodeRabbit was rate-limited; its existing finding remains
resolved. The unresolved-owner case and forced `setup_deadline` control
passed in both Linux artifacts. The exact Codex claim passed, armed on
Linux 3.13 (0.471 s), with no matching refusal.

- [Linux 3.12](https://github.com/rore/Pallium/actions/runs/47104769740/job/144247680327):
  the JSON append-budget test `[11]` hit `503 relay_busy` while sending
  seed messages. `setup_pragma` accounted for 2,290 ms. It never reached
  the claim, so it did not test escaping, paging, or ACKs.
- [Linux 3.13](https://github.com/rore/Pallium/actions/runs/47104769740/job/144247680322):
  the Codex capture `emit-failure-5.6` case persisted the prompt but
  observed its request unfinished at hook exit. Captured stderr reports
  both the forced stdout error and `hook deadline expired`. The test uses
  a logical hook clock and real waits across the hook, waiter, and HTTP
  handler. Retain its completion, persistence, and host-budget assertions
  while determining what kept the request unfinished.

No merge, restart, or hosted retry. For the Linux 3.12 setup only,
reuse the audited admission-clock fixture for each real seed send in
the append-budget test. End each one-writer scope before the tested
claim. Keep message ordering, escaping, claim, and ACK oracles intact
and all other callers native. This does not address the separate
capture failure. Independent plan review gave GO on one audited real
admission per seed.

Both exact failing tests passed locally on the identical `04afe34d`
tree (2 passed, 2.38 s). In the capture case the fixture holds the
server before `/item-and-query` runs, advances the logical clock from
5.6 to 6.1 at emit failure, then asks the controller to release the
request. The real HTTP waiter may have up to 1.4 s from its initial
sample, while the hook's final join has at most 0.9 s from its later
sample. The test places route work and thread scheduling between the
release and the stricter join. This explains how the two waiters can
finish in different orders; the hosted logs cannot identify the
scheduler or route cost. Do not change either production timeout.

Proposed capture fixture correction: in `emit-failure` only, let the
real route persist the prompt before holding the HTTP response. The
faulting emit callback observes that the request is still in flight
and releases the response itself. This removes the controller-thread
handoff and the route's persistence work from the final join window.
Keep the real client, logical cutoff, original production joins, the
completion-at-exit check, one persisted capture, empty stdout and no
ACK. The retained-server-body case keeps its original held route and
expects the hook to exit while capture is still pending.
Independent plan review gave GO on that ordering and required the
cleanup path to release the response even on assertion failure.

The full exact-claim test file passed (122 tests, 42.13 s). The capture
matrix and separate HTTP deadline controls passed (17 tests, 11.79 s).
Agent Workflow passed and the selector requires full qualification.
Production files are identical to the previous hosted candidate.
Result review required the controller to wait for the hook's exit
after the emit fault. The synchronized exact case passed (2.03 s);
independent review then gave GO on both changes. Publish the two
fixture corrections together for one normal PR-triggered run.

## Hosted qualification at `2d180e63`

[Run 47109548448](https://github.com/rore/Pallium/actions/runs/47109548448)
tested `feef4fd` on `979fa81d`. Linux 3.13, Windows smoke, Redline and
Agent Workflow passed; the existing review thread remains resolved.
[Linux 3.12](https://github.com/rore/Pallium/actions/runs/47109548448/job/144264406687)
failed before the managed-expiry test's first message was seeded. A
prerequisite sender or target registration in `_messages` received
`503 relay_busy`. It spent 2,468 ms in `setup_pragma`, with 1,846 ms of
thread CPU across acquisition and cleanup. No native SQLite error was
recorded. The failed test and storage source match `979fa81d`; the exact
case passed locally on the candidate (1.74 s). No merge or restart.

Proposed test-only correction: let this one caller pass the existing
audited admission scope to `_messages` for each of the two registration
requests. Use one real writer per scope. Restore native timing before
all sends, claims, ACKs, and cleaner work. Leave other callers unchanged.
This isolates the failed prerequisite only. The repeated pre-transaction
CPU cost across different operations remains unexplained; avoid another
qualification run until the delta and diagnostic value are reviewed.

Independent plan review gave GO for the exact failing test only.
The Linux 3.13 JUnit artifact confirms both earlier fixture cases
passed and the armed exact claim passed in 0.599 s. The Linux 3.12
capture case passed; fail-fast stopped before the JSON budget case.

All 32 managed-expiry tests passed locally (11.22 s). Independent
result review confirmed the opt-in matches the exact hosted failure,
and local Agent Workflow passed. This change warrants one fresh
PR-triggered qualification because both old fixture fixes passed on
Linux 3.13 and the remaining failure was an isolated prerequisite.
Do not retarget the recorder or retry the failed head for this result.
