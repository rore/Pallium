<!-- agent-workflow:start -->
**Outcome:** Each Claude Code wake frame Pallium writes carries content distinct from every other written frame, so the native peer-message duplicate filter cannot drop a second consecutive wake; the Claude UserPromptSubmit hook recognizes the new marked notice strictly and still recognizes the legacy notice.
**Target:** Claude Code wake transport (`app/claude_wake_transport.py`) and Claude UserPromptSubmit hook (`integrations/claude-code/hooks/user_prompt_submit.py`), base origin/main 567d9d39.
**Scope:** Wake frame content in both transports (POSIX and Windows); strict internal-wake recognition in the Claude UserPromptSubmit hook; focused tests in `tests/test_claude_wake_dispatch.py` and `tests/test_agent_relay_hooks.py`; this record.
**Constraints:** No change to frame shape other than `message.content`, to `msg_id`, auth, outcome/evidence classification, retry policy, claim/ACK ownership, or the Codex hook. Marker carries no credentials, payloads, delivery content or machine-local metadata. No change to or restart of the installed service or active Claude host; no live probes. No commit/push/publication without authorization.
**Completion criteria:** Both transports write `Pallium Relay wake notice: new messages available. [pallium-wake:v1:<32 lowercase hex>]` with a fresh marker per written frame; two consecutive frames differ in content. The hook treats the exact legacy notice and a strictly well-formed v1 marked notice as internal wake, and treats malformed or extended variants as ordinary prompts. Existing wake, dedup and resume tests stay green. Live qualification on a released Claude host is reported as done or as the first missing boundary.
**Requirement baseline:**
{"source":"manager assignment via Relay","outcome":"Each Claude Code wake frame Pallium writes carries content distinct from every other written frame, so the native peer-message duplicate filter cannot drop a second consecutive wake; the Claude UserPromptSubmit hook recognizes the new marked notice strictly and still recognizes the legacy notice.","scope":"Wake frame content in both transports (POSIX and Windows); strict internal-wake recognition in the Claude UserPromptSubmit hook; focused tests in `tests/test_claude_wake_dispatch.py` and `tests/test_agent_relay_hooks.py`; this record.","constraints":"No change to frame shape other than `message.content`, to `msg_id`, auth, outcome/evidence classification, retry policy, claim/ACK ownership, or the Codex hook. Marker carries no credentials, payloads, delivery content or machine-local metadata. No change to or restart of the installed service or active Claude host; no live probes. No commit/push/publication without authorization.","completion_criteria":"Both transports write `Pallium Relay wake notice: new messages available. [pallium-wake:v1:<32 lowercase hex>]` with a fresh marker per written frame; two consecutive frames differ in content. The hook treats the exact legacy notice and a strictly well-formed v1 marked notice as internal wake, and treats malformed or extended variants as ordinary prompts. Existing wake, dedup and resume tests stay green. Live qualification on a released Claude host is reported as done or as the first missing boundary."}
**Relationships:**
{"schema_version":1,"sources":[],"pull_requests":[]}
**Risk:** Elevated
**Complexity:** Simple
**Reason:** Watched `app/**` runtime path and an installed hook on the Relay wake path; a wrong match would either inject prompts as wakes or turn wakes into ordinary prompts. Small two-file change, no schema, storage or API change.
**Discovery:** Incident 2026-11-30: a Claude wake delivery recorded accepted/peer_frame_written; the native client printed "Dropped a peer message from pallium-relay: identical to the previous message from this sender."; no turn, hook, or claim followed; later attempts stayed `prepared` (accepted frames are not native-retry-safe); delivered only on the next owner prompt. Both transports send constant `message.content`; only `msg_id` varies. The Claude hook uses exact equality on that constant to set `internal_wake`, which skips prompt dedup and source-turn handling. The Codex hook already uses a strict `fullmatch` regex for its own wake format (separate, unchanged).
**Material assumptions:** (A1) The native duplicate filter compares sender plus `message.content`, not `msg_id`. Evidence against: a drop with distinct content. Action: re-investigate the native key. (A2) The hook receives the frame content verbatim as `prompt`. Evidence against: hook sees a transformed string. Action: match on what the hook actually receives. (A3) The random `msg_id` hex is safe to show in the transcript (no credential, no machine data). It is reused as the marker so the marker is unique per written frame.
**Plan:** Add one module constant per side: transport writes `f"{WAKE_NOTICE} [pallium-wake:v1:{msg_id}]"` using the frame's existing `uuid4().hex` msg_id, via one helper shared by both transports. Hook: `internal_wake = prompt == LEGACY or _WAKE_RE.fullmatch(prompt)` with `_WAKE_RE = ^Pallium Relay wake notice: new messages available\. \[pallium-wake:v1:[0-9a-f]{32}\]$`. Tests: both transports emit matching, distinct content on consecutive calls; hook classification table (legacy, marked, uppercase hex, short hex, wrong version, trailing text, leading text, missing space); a cross-check that the transport output fullmatches the hook regex; existing wake/dedup/resume tests unchanged. Then attempt live qualification only in an isolated released-Claude fixture if one exists; otherwise report the first missing boundary. Stop if A1/A2 is disproved.
**Verification plan:**
- Distinct content per frame, both transports → unit tests in `tests/test_claude_wake_dispatch.py` (POSIX listener where supported; Windows fake writes), red on base.
- Strict hook matching, legacy and malformed inputs → parametrized test in `tests/test_agent_relay_hooks.py`, marked variant red on base.
- Transport output accepted by hook → cross-check test.
- No regression to wake, dedup and resume → existing `tests/test_claude_wake_dispatch.py` and `tests/test_agent_relay_hooks.py` files.
- Live consecutive-wake behavior → manual: isolated released-Claude fixture if available; else report first missing boundary.
**Plan review:** Agent technical review: clean-context read-only subagent on blob eb1a480c, GO with required changes: one shared frame helper with a single msg_id reused as marker, built before `frame_started`; hook uses compiled `re.fullmatch` without anchors, rejects trailing newline and carriage return; update the five legacy-literal test sites; add fresh-marker-per-call and unchanged-frame-keys tests. No other consumer of the literal outside the two files and tests.
**Approvals:** Manager assignment via Relay; isolated worktree only, no live changes. Publication as a PR authorized by the manager after the two-wake gate; no merge or installed-service change.
**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

Branch `claude-pallium/unique-wake-marker`, base `567d9d39`, worktree isolated.
Plan review GO with required changes folded into implementation.

- Transport: one `_wake_frame()` helper builds the frame before `frame_started`; one `uuid4().hex` is both `msg_id` and the marker; outcome/evidence paths unchanged.
- Hook: `_LEGACY_WAKE_NOTICE` exact match or compiled `_WAKE_NOTICE_RE.fullmatch` (no anchors); all three `internal_wake` uses unchanged.
- Tests: Windows transport three calls (first frame write fails) give three distinct marked frames with unchanged keys and `msg_id` equal to the marker; POSIX listener test asserts the marker suffix; main-level near-match test adds `marked` (wake) and `marked_upper`, `marked_v2`, `marked_suffix` (ordinary); strict-matching table covers legacy, marked, trailing newline, carriage return, leading/trailing space, uppercase and non-hex marker, 31/33 hex, wrong version, missing space, trailing note, empty marker, prefixed prompt, and uses the transport output as the cross-check. Legacy literal sites kept as legacy coverage.

## Verification

- RED on base: base transport fails all 8 new/extended transport and near-match cases (no marked frames); base hook fails `near_match[marked]` and the strict-matching test.
- GREEN on candidate: `tests/test_claude_wake_dispatch.py`, `tests/test_agent_relay_hooks.py`, `tests/test_claude_code_integration.py` full files: 383 passed, 2 skipped (POSIX-only), 0 failed, at below-normal priority.
- Live qualification (manual, isolated): released Claude Code 2.1.332 in a sandbox, with process-local HOME, USERPROFILE, APPDATA, LOCALAPPDATA and CLAUDE_CONFIG_DIR. It ran against an isolated Pallium service on a non-default port with its own SQLite and Relay databases and wake binding, plus a local fixture model provider with a dummy key. The harness fails closed before launch if the home, service marker or binding, hook port or state dir, or port resolves to the everyday installation.
- Each run: one initial turn, then two real Relay sends about 4s after each Stop, with no manual prompt and no replay. Hooks are the checkout's own.
- Candidate: both wakes were accepted and each started a native turn whose prompt carried a distinct `[pallium-wake:v1:…]` marker. Each payload was first visible to the model in its own wake turn's request. Each delivery ended delivered with one claim (attempts 1), followed by model output and Stop (3 Stops in total).
- Legacy control (base `567d9d39`): wake 1 behaved the same. Wake 2's frame was accepted but no native turn followed. The delivery stayed pending with attempts 0, and later attempts were deferred (2 Stops in total). This reproduces the incident.
- A1 is confirmed on the released host: the native duplicate key is sender plus content, and the marker avoids the drop.
- The native "Dropped a peer message" line is UI-only (not in stream output or the transcript), so the control shows the drop as "frame accepted, then no turn and no claim". The manager accepted the gate. The harness and outputs are retained privately outside the repository.
- Rollout: update hooks with the service. An old hook treats a marked wake as an ordinary prompt: it still delivers, but adds a source-turn and memory-query entry. A new hook with an old service sees the legacy notice, so nothing changes.

## Result review

Agent technical review: clean-context read-only subagent on code diff `d7b91c81` (`git diff -- app integrations tests`), base `567d9d39`. Code: GO.
Reviewed revision: code diff `d7b91c81`; the reviewed blobs are unchanged (transport `1d106222`, hook `49366be5`, dispatch tests `3069fb70`, hook tests `cb93ced6`).
Verification adequacy: Adequate. The reviewer re-ran the focused marker tests (9 passed, 0 failed) and confirmed:
- the drift cross-check feeds real transport output to the hook regex;
- the malformed-input table is thorough;
- each frame keeps a unique marker across a failed write and later retries.

Record findings, corrected:
- The live two-wake qualification evidence had not been written into Verification. It is now recorded there.
- Broken escaped newline text in Plan review and Implementation is fixed.
- A rollout note (update hooks with the service) is added.

Nits not applied, to keep the reviewed bytes:
- the `import re` ordering in `tests/test_claude_wake_dispatch.py`;
- keeping the legacy literal test sites as legacy coverage (explained in Implementation).
