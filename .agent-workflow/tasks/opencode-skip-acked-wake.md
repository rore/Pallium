# Skip an OpenCode wake whose delivery an ordinary turn already ACKed

<!-- agent-workflow:start -->
**Outcome:** An OpenCode wake that was never submitted is skipped when an ordinary turn already ACKed its delivery, and the next pending delivery gets its own wake.

**Target:** Pallium Relay OpenCode wake (`storage/sqlite_relay.py`, `api/schemas.py`, `core/relay.py`) and the V2 OpenCode plugin, on stock OpenCode only.

**Scope:** One pre-submit `issue` operation in the Relay writer, a nullable `issued` column on `relay_opencode_wakes`, the plugin's grant check before `session.prompt`, and tests.

**Constraints:** Stock OpenCode only, no host patches. Keep main's stable-ID submit for any possibly issued or pre-column flight. Add no new permanent hold and no new polling. The plugin and service ship together.

**Completion criteria:** An ordinary ACK committed before the grant yields `skipped` and no native wake input. The next unattended delivery is granted once, ACKed once and reaches a successful first idle on released stock OpenCode. Possibly issued and legacy flights keep main's behavior.

**Requirement baseline:**
{"source": "Pallium Relay manager brief and user decision (option A), 2026-12-08", "outcome": "An OpenCode wake that was never submitted is skipped when an ordinary turn already ACKed its delivery, and the next pending delivery gets its own wake.", "scope": "One pre-submit `issue` operation in the Relay writer, a nullable `issued` column on `relay_opencode_wakes`, the plugin's grant check before `session.prompt`, and tests.", "constraints": "Stock OpenCode only, no host patches. Keep main's stable-ID submit for any possibly issued or pre-column flight. Add no new permanent hold and no new polling. The plugin and service ship together.", "completion_criteria": "An ordinary ACK committed before the grant yields `skipped` and no native wake input. The next unattended delivery is granted once, ACKed once and reaches a successful first idle on released stock OpenCode. Possibly issued and legacy flights keep main's behavior."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:fix-opencode-plugin-reliability"}],"pull_requests":["https://github.com/rore/Pallium/pull/466"]}

**Risk:** High

**Complexity:** Moderate

**Reason:** Redline reports red zones core/relay.py, storage/sqlite_schema.py and api/schemas.py (SCHEMA_CHANGE: architecture, persistence and API review). High because persistence and the API are contract surfaces. Moderate complexity: one writer operation, one column, one plugin check, tests.

**Discovery:** On main, poll keeps `wake.delivery_id` on a delivery after an ordinary turn ACKs it; only a terminal wake clears it. Each later poll returns the same unadmitted wake and the plugin submits a stale prompt, which ends in a failed first idle. The endpoint cannot wake for the next delivery until that turn terminates. Stock `Session.prompt` with an explicit ID reconciles to an existing inbox or message item, so same-ID resubmission is usually, not unconditionally, deduplicated.

**Material assumptions:** The plugin and service are installed together. Disproved if a released plugin runs against a Relay without `issue`; then the plugin sends no wake and needs the paired service update.

**Plan:**
1. Add `issued` (nullable integer). NULL marks a row from before the column. New, rotated and invalidated flights start at 0.
2. `issue` in the writer, with the full snapshot: admitted or terminal returns 409. `issued` 0 with an anchor that is delivered or gone clears the flight (`skipped`). `issued` 0 otherwise sets 1 (`granted`). Any other value returns `legacy`, which is main's stable-ID submit.
3. The plugin calls `issue` immediately before `session.prompt` and submits only on `granted` or `legacy`. A lost grant retries on the next poll.
4. Document the boundary: this orders an ACK against authorization, not against stock inbox insertion.

**Verification plan:**
- Relay HTTP -> ACK before issue is skipped and the next delivery is granted with one claim and one ACK; a possibly issued flight and a NULL row return `legacy` and keep the flight.
- Migration -> the column is added as NULL to an existing in-flight row, idempotently.
- Plugin -> a grant matrix: granted and legacy prompt once; skipped, lost and 422 prompt zero.
- Stock -> released OpenCode 2.4.4, issue held while an ordinary turn ACKs, then `skipped`, no wake input, `delivered/1`. The next unattended delivery is granted, has one wake input, first idle `succeeded`, `delivered/1`, terminal 200.

**Plan review:** Agent technical review: Pallium manager (non-implementer) via Relay, 2026-12-08, replies relay-reply-6b5942f7, relay-reply-6bf88685, relay-reply-eae5a37e and relay-reply-91190385: required a single atomic pre-submit operation in the writer, keeping ambiguous rows unchanged and no new holds. The user chose option A on the same day: ambiguous issuance keeps main's best-effort same-ID resubmission. The manager then required removing the generic-422 fallback in favour of a paired rollout.

**Approvals:** Approved by user 2026-12-08: "a is better" then "if we're good with it, let's get it done alreaqdy"

**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

- Rejected a plugin-only skip (stale `acked` snapshot, assignment not provable after takeover) in favour of the writer operation.
- A first writer version refused re-issue with 409. That stranded an endpoint after a lost grant, so it was replaced by `legacy`, main's path.
- Removed the 422 fallback: a generic validation 422 is not proof of an older Relay.

## Evidence

- `tests/test_opencode_relay_wake_e2e.py` and `tests/test_opencode_wake_issued_migration.py`: 85 passed.
- Plugin suite (`v2-plugin.test.mjs`, `package.test.mjs`): 307 passed. The 4 failures also fail on main: context recovery final-get/generation, both fresh supersession cases, and package field-feedback. The 5 grant-matrix cases pass after removing the 422 fallback.
- `tests/test_opencode_issue_native_e2e.py` on released OpenCode 2.4.4: 1 passed in 13 s. The CLI SHA-256 prefix `09325decbff4915a` matches the release archive. Ran isolated, with no installed host involved. Skipped unless `PALLIUM_OPENCODE_STOCK_BINARY` is set.

Limitations: same-ID resubmission is best effort on stock (reconciliation can re-wake; removed history can allow re-admission). An ACK between grant and inbox insertion still yields one wake turn whose exact context finds the delivery done.

## Result review

Agent technical review: clean-context non-implementer subagent, 2026-12-08, GO with no blocking findings.

Reviewed revision: `5c2cee0f` on `fix/opencode-skip-acked-wake` against `origin/main`.

Verification adequacy: Adequate. The reviewer reran the focused Python tests (85 passed). It confirmed that the writer serializes ACK and grant in the immediate transaction, `issued` resets at all three flight-creation and rotation sites, and the migration is idempotent. It also confirmed that `issue` costs one writer operation per submitted wake and nothing per poll. It found no new stuck path: a lost grant or a failed post-grant ownership check retries as `legacy`, and only a never-granted, already-ACKed flight is skipped. Nonblocking: the plugin test file grants `issue` by default, so only the explicit matrix exercises the grant path. The reviewer did not rerun the native stock OpenCode outcome; it rests on the implementer's recorded run.

Human result review: approved by user 2026-12-08 on PR #466 at `f584ddd2`: "i approve"
