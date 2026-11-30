<!-- agent-workflow:start -->
**Outcome:** Unblock a compacted admitted OpenCode wake using Pallium-owned code on unmodified released 2.4.3.
**Target:** Pallium V2 plugin and isolated stock-host tests.
**Scope:** Exact managed-host authenticated read-only message-page proof, existing wake fences and focused tests. Separate clean checkout; preserve the superseded bridge prototype.
**Constraints:** No custom/forked/upstream host changes, installed reconfiguration, publication, push, installation, ordinary recovery prompt, replay, credential output, redirect, service autostart, auth/profile changes or unrelated promotion work.
**Completion criteria:** Stock 2.4.3 passes the original compaction-before-idle successor gate: exactly one ACK each, original and distinct successor output plus succeeded idle, no manual input or replay; unsupported/ambiguous evidence holds.
**Requirement baseline:**
{"source":"work-record-initial","outcome":"Unblock a compacted admitted OpenCode wake using Pallium-owned code on unmodified released 2.4.3.","scope":"Exact managed-host authenticated read-only message-page proof, existing wake fences and focused tests. Separate clean checkout; preserve the superseded bridge prototype.","constraints":"No custom/forked/upstream host changes, installed reconfiguration, publication, push, installation, ordinary recovery prompt, replay, credential output, redirect, service autostart, auth/profile changes or unrelated promotion work.","completion_criteria":"Stock 2.4.3 passes the original compaction-before-idle successor gate: exactly one ACK each, original and distinct successor output plus succeeded idle, no manual input or replay; unsupported/ambiguous evidence holds."}
**Relationships:**
{"schema_version":1,"sources":null,"pull_requests":[]}
**Risk:** Elevated
**Complexity:** Moderate
**Reason:** Gray integration path; credentials and historical evidence require explicit fail-closed binding. No auth authority, backend, schema or installed changes.
**Discovery:** Small actual-stock probe passed managed registration PID == launched child PID == plugin process.pid, authenticated /api/info PID/version agreement and bounded GET message page. Probe found empty response cursor fields explicitly null. Released command rejects --service with --stdio; use --service alone in isolated fixtures and own-process cleanup. See evidence below.
**Material assumptions:** Existing managed registration uses the supported client fallback path and belongs to this actual plugin process. If absent, replaced, malformed, non-loopback, wrong PID/version or unauthenticated, hold; never discover/start another server. One no-cursor unfiltered ordered page containing both anchor and terminal establishes their contiguous range under the pinned released API; missing anchor or idle holds.
**Plan:**
- Read supported managed registration `${XDG_STATE_HOME || homedir()+"/.local/state"}/opencode/service.json` directly, without importing a client ensure/autostart path or invoking a CLI. Validate bounded JSON, nonempty registration identity/password, literal loopback-only HTTP URL with no credentials/query/hash/path, integer pid===process.pid and version exactly 2.4.3. Preserve identity and auth only in memory; never log them.
- For an admitted/nonterminal wake missing from plugin-visible context, retain exact native session/location/no-revert and Pallium owner/endpoint/container/scope/wake-generation/delivery/input/flight/pin guards. Freeze the managed binding. GET authenticated /api/info with timeout and redirect:error; require pid===process.pid and same exact version. Re-read identical registration around host reads; replacement fails closed.
- GET only `/api/session/{validated-id}/message?limit=200&order=desc`, without cursor or type filter, using that exact frozen server/auth. Require successful bounded JSON page, <=200 unique valid records, present well-formed cursor envelope matching released nonempty-page shape; never follow cursors or infer exhaustion from shortness.
- Reverse the whole native-descending page without dropping any record types. Require exact unique marked wake user (id, text, flag, generation, delivery), then first subsequent idle, distinct valid idle ID and outcome exactly succeeded/failed/interrupted, and no intervening user. Missing, malformed, repeated, over-limit or first-invalid evidence holds; never replay.
- After native wait, select that proof and corroborate its idle ID/outcome in freshly read native plugin context. Fresh backend poll must return identical binding and admitted/nonterminal wake. Revalidate native get/context, registration and the same single-page proof immediately before the existing fenced terminal write. Compare exact anchor and ordered prefix through selected idle; do not select replacement evidence after a failed proof. This is not an atomic cross-service snapshot.
- Only integrations/opencode/.opencode/plugins/pallium-v2.mjs plus tests and focused adapter documentation need application changes. No SQLite adapter unless actual managed-route proof fails; current probe proves it viable. Older or non-managed inputs hold on this new route; existing supported context correlation remains unchanged.
**Verification plan:**
- Actual stock binding/route -> completed small isolated probe, exact 2.4.3 binary hash and managed child/plugin/registration/info PID agreement; no installed host requests.
- Stock compaction unblock -> verbatim copied RED fixture with test-only managed --service launcher/cleanup, same compaction-before-idle successor assertions, actual stock 2.4.3 executable.
- Bound host safety -> controlled HTTP/production-plugin cases for absent/replaced registration, wrong PID/version/server, non-loopback URL, credentials in URL, missing auth, redirects, timeouts/errors, malformed/over-limit page/cursors and no CLI/autostart.
- Correlated proof -> exact marker mismatches, missing anchor/idle, first-invalid idle, intervening user, 199/200/201 boundaries, changed proof/native context, native move/revert/delete, reload and unsupported host; no replay/no duplicate ACK.
- Backend fences -> reuse affected exact owner/scope/generation/delivery terminal tests; backend unchanged. Run affected tests, change-selected lane once with existing dependency evidence, Redline and workflow checks. Full-lane missing-pyte limitation from the previous prototype is not a code success claim.
**Plan review:** Agent technical review: parent relayed independent clean-context GO on 2026-11-30. Verified conditions: same-PID managed registration and authenticated info; one unfiltered page only when exact anchor and first idle are visible; no cursor walk or inferred completeness; frozen native/backend binding and terminal fence. Implement within that scope; no further plan loop.
**Approvals:** The task owner authorized the Pallium-only fix, pull request, merge after validation, and guarded rollout. The implementing checkout was scoped to local qualification; the coordinator publishes this separate checkout.
**Exceptions:** —
**State:** Blocked
<!-- agent-workflow:end -->

## Implementation and recovery

- Qualified on `567d9d39`; publication branch `slice/opencode-stock-history-wake` starts at `3c132274`. The intervening supervisor change touched none of the four reviewed files. The publication copies match their frozen SHA-256 hashes.
- Prior frozen bridge prototype and evidence remain untouched. It is not this release candidate.
- Independent parent-level narrow GO received and recorded before application edits.
- Implemented Pallium-only managed stock-history proof. No host code, integration API, schema or backend changes. The superseded bridge checkout remains untouched.
- Application source is frozen after the final strict URL/type validation and native ownership check. Later edits are test controls and this record only.
- Updated integration README to distinguish context-only correlation, the exact stock 2.4.3 route, and pre-existing optional fresh-witness recovery.
- Managed fixture launcher uses --service alone and reads existing isolated registration auth in memory. The first attempt's fixed stdio-fixture password produced 401; no auth was changed to fix it.
- Isolated stock-host acceptance and independent technical review passed. Hosted validation on the publication branch remains open.

## Evidence

Private task root stock-history-wake:

- probe.py and probe-v2/result.json: actual stock 2.4.3 managed probe passed.
- Stock executable SHA256 d8161e79507438637d27443acf5dba06b7e2256627356a38f3ff6d036c253672 matches original RED reproduction receipt.
- Native managed registration, launched child, plugin process.pid and authenticated info PID agreed. One authenticated unfiltered `limit=200&order=asc` empty-page GET returned `{data:[],cursor:{previous:null,next:null}}`; the production proof will use descending one-page selection to bound newest evidence.
- First probe refusal was only its expected empty-cursor shape assertion (`{}` versus explicit nulls); no product or host change was made.
- Upstream source references are read-only evidence: packages/client/src/service-probe.ts:38-60,80-83; packages/cli/src/commands/handlers/serve.ts:9; packages/server/src/handlers/message.ts:12-78.
- Both probe-owned stock processes terminated and joined. No installed host was queried or changed.

### Application validation

- Exact stock 2.4.3 compaction-before-idle successor gate: **1 passed in 49.12s**; final frozen application source: **1 passed in 51.74s**.
- Final native evidence after test-helper compatibility repair: **1 passed in 51.88s**, native-receipt.xml, native-receipt-summary.json, native-receipt-tests/. The exact case asserts original and distinct successor assistant output, first succeeded idle for each, one ACK/admission each, no ordinary input/replay, exact original generation/delivery/input and unchanged backend binding.
- Stock executable SHA256 remains d8161e79507438637d27443acf5dba06b7e2256627356a38f3ff6d036c253672. It was not rebuilt, forked or modified.
- Controlled stock-page/Pallium HTTP plus affected wake subsystem: **125 passed, 34 deselected** in 121.09s. These include 44 initial managed-reader controls and the existing 81 affected wake checks.
- Additional final native ownership/type/URL-array controls: **3 passed** in 6.75s.
- Additional bounded-reader controls (actual timeout, malformed/oversize registration, empty/malformed page/cursor, invalid record ID, missing idle): **8 passed** in 18.32s.
- Explicit no-CLI/autostart and no-redirect test controls: **2 passed** in 4.21s. All control cases still require one delivered ACK and zero replay.
- Node syntax and git diff whitespace checks passed. Import boundary report has zero violations; Redline verdict generated from the actual changed paths.
- Whole-change selector requires the full non-slow lane. First run reached **906 passed, 1 skipped, 1 xfailed** before our managed fixture's api() globals broke tests/test_ci_workflow.py::test_opencode_session_list_actual_short_page_contract. Restored the original standalone helper contract and moved managed auth into a test-only wrapper; the exact CI test passed in 0.11s. No CI test or assertion was weakened.
- Full-lane continuation stopped after **2,884 passed, 2 skipped, 752 deselected** in 673.09s at tests/test_hermes_bridge.py::test_bridge_stdio_call_on_supported_sdk[False-sdk1]. Its subprocess failed `ModuleNotFoundError: No module named 'pydantic'`, followed by `ValueError: Pallium MCP could not initialize; check the explicit interpreter and service configuration`. This is an unrelated child-interpreter dependency gate; the Hermes test/bridge and app/mcp/hermes.py/server.py are unchanged from the task baseline. No environment repair, weakening, skip, installation or further broad rerun was attempted.
- Exact evidence split from full.xml and full-resume.xml: first run 906 passes; 879 are reused-only passes across 27 completed files; 27 passing tests were repeated in the retried CI file; continuation adds 2,884 passes; combined **3,763 unique passed tests**, with the Hermes failure unresolved and unread tests still unvalidated. This is not a full-suite success.
- Private resume_full.py derives exclusions from JUnit; full-resume-exclusions.txt lists them. Existing pyte/wcwidth wheels and PyWin32 search paths were process-local; nothing was installed or persistently configured.
- The coordinator used the existing isolated full interpreter, which keeps
  its dependencies visible to the Hermes child after it drops
  `PYTHONPATH`. The exact Hermes failure and standalone fixture case
  both passed in 3.44 seconds. The full non-slow run with that
  interpreter stopped after 2,389 passes on a Windows access error
  reading the readiness file in the unchanged Claude lock test
  `test_crashed_intent_lock_owner_allows_hook_publication_and_http_recovery[normal-portal]`.
  The exact failing node passed in isolation. Preserve the failed
  aggregate and the isolated result; the hosted suite is the next
  whole-change check.
- Final source/stock-binary and evidence hashes are frozen in private receipt-final.json, candidate-final.patch and frozen-source-final/. These supersede receipt.json for the final test-helper source. Work Record updates do not change application identity.
- The original qualification checkout is retained. The publication checkout uses the current main base for Redline and Agent Workflow validation.
- PR #448's first hosted run passed Windows smoke and governance. Linux 3.12 stopped in the unchanged Hermes Unicode boundary case with `relay_busy` at connection setup. That exact case passed on clean main in isolation; retain the aggregate failure. Linux 3.13 exposed a candidate defect: a subsequent poll could adopt a replacement managed registration after the previous proof rejected it.
- The correction pins the first authenticated registration for the plugin instance and checks it again before the terminal write. It also uses Node 18-compatible cancellation and waits for actual provider observation before compaction in the native fixture. The complete controlled file plus standalone fixture contract passed (57 tests); the unmodified 2.4.3 native case passed again in 50.61 seconds with two successful unattended wakes.

## Result review

Agent technical review: Independent OpenCode scout, stock-host result review, 2026-11-30.
Reviewed revision: source hashes in private receipt-final.json, base 567d9d39210b51dffb4e3ef1016c93b693034b98, stock binary d8161e79507438637d27443acf5dba06b7e2256627356a38f3ff6d036c253672 and candidate patch 01d6f929a719259fe94b414cc930dd87d4ae9997f483fdd26658d422d40b1a79.
Verification adequacy: Technical GO. The reviewer verified the unchanged host, same-process loopback binding, bounded ordered read, native ownership and backend terminal fences, no replay, and the exact unattended native pass. Local aggregate failures and their exact passing reruns are recorded above. Hosted validation remains open. Production plugin SHA-256 is `219af35acf62edc0bc4fb0eef751ecfdb2ab9f20fd78baab06194ddc9813724e`.

Independent delta review against `69577682`: GO for the registration pin, cancellation and fixture barriers. Corrected plugin SHA-256 is `e9a3c71f931a33739234c67e177e3ec22451097e2e5452bc75fc07d8c8ce66d3`. Hosted checks must validate the corrected head.
