# Settle Claude wake admission before Stop pickup

<!-- agent-workflow:start -->
**Outcome:** A Claude Stop cannot start a competing native wake while it is picking up Relay. If the marked registration and local marker record both fail, the same native Stop can recover from the retained exact intent.

**Target:** Claude Code hooks on the tagged qualification candidate `0e704a3d`.

**Scope:** Claude hook ordering, exact marked-intent recovery, and focused regressions. Use the existing isolated stock-host witness.

**Constraints:** Preserve exact native custody, move and continuation behavior, ordinary pickup, and existing hook time budgets. No new durable format, installed changes, or host reload in this qualification. Publish the corrected branch for one hosted run. Keep the installed untagged reservation fenced and retain the production OpenCode pause.

**Completion criteria:** During Stop pickup, send and recovery cannot admit a competing wake. Only a confirmed empty pickup or the native continuation Stop rearms idle. On stock Claude, a refused marker write and refused marked registration still allow the next exact payload, one durable ACK, and the first successful Stop without input.

**Requirement baseline:**
{"source":"Dec 7 user direction on Claude Stop and lost-marker repair","outcome":"A Claude Stop cannot start a competing native wake while it is picking up Relay. If the marked registration and local marker record both fail, the same native Stop can recover from the retained exact intent.","scope":"Claude hook ordering, exact marked-intent recovery, and focused regressions. Use the existing isolated stock-host witness.","constraints":"Preserve exact native custody, move and continuation behavior, ordinary pickup, and existing hook time budgets. No new durable format, installed changes, host reload, or publication. Keep the installed untagged reservation fenced.","completion_criteria":"During Stop pickup, send and recovery cannot admit a competing wake. Only a confirmed empty pickup or the native continuation Stop rearms idle. On stock Claude, a refused marker write and refused marked registration still allow the next exact payload, one durable ACK, and the first successful Stop without input."}

**Behavior changes:**
[{"classification":"equivalent","target":"task-context.constraints","before":"Preserve exact native custody, move and continuation behavior, ordinary pickup, and existing hook time budgets. No new durable format, installed changes, host reload, or publication. Keep the installed untagged reservation fenced.","after":"Preserve exact native custody, move and continuation behavior, ordinary pickup, and existing hook time budgets. No new durable format, installed changes, or host reload in this qualification. Publish the corrected branch for one hosted run. Keep the installed untagged reservation fenced and retain the production OpenCode pause.","reason":"User approved publication and qualification. This changes delivery of verification, not runtime behavior."}]

**Risk:** High

**Complexity:** Moderate

**Reason:** The hook correction alone is Elevated. The whole qualification branch inherits red-zone API and CI changes from the reviewed composition at `0e704a3d`.

**Discovery:** On `0e704a3d`, a real Stop and a recording transport admitted a second wake before pickup; a refused pickup still published idle. Stock Claude Code 2.1.337 with a refused local frame write and refused marked HTTP registration left the successor `pending/0` after the original was `delivered/1` and finished its first Stop.

**Material assumptions:** Recovery requires the original marked busy intent to have reached disk. Without it, the reservation stays fenced. Hosted CI tests the normal product poll contract; isolated evidence verifies the exact local pause overlay separately.

**Plan:** Invoke the Agent Workflow skill and establish this Work Record before code edits. Remove preliminary idle. Reuse the durable marked busy intent for exact-prompt recovery, correlating it through its existing intent ID without new fields. Apply the exact saved busy request without rewriting it; no mismatched intent is proof of this Stop. Keep saved marked busy evidence on refusal or conflict. Permit idle only at a confirmed final boundary. Retain the separate frozen-move continuation path. Publish this reviewed composition and dispatch existing full CI once at the exact head; preserve first results.

**Verification plan:**
- Stop ordering → exercise send and reconcile during pickup, confirmed empty, malformed or refused pickup, continuation Stop, and frozen move.
- Exact marker recovery → exercise local write refusal plus lost marked registration, wrong prompt/scope/binding, and stale or replaced intent.
- Stock Claude delivery → run the isolated dual-loss witness with one initial input; assert exact model-bound payloads, one ACK each and each first successful Stop.
- Full qualification → run Linux and Windows CI once on the corrected publication tree; retain exact-overlay stock and pickup evidence for the local poll pause.

**Plan review:** Agent technical review: pre-edit GO after constraining recovery to the retained exact body and confirming the existing server-side scoped intent comparison rejects a delayed idle POST. The independent publication review gave GO for the staged correction on `0e704a3d` and one hosted dispatch.

**Approvals:** Approved by user 2026-12-07: "i approve everything needed for fixing reliability, no need to ask again and again"

**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation and evidence

- Follow-up on published `f21eda24`: keep the stock-tested hooks unchanged. Eleven assertions in `tests/test_agent_relay_hooks.py` expect the superseded Stop registration sequence. Update their fixtures and oracles to require busy before pickup, no idle on failed rendering or pickup, no ACK on output failure, and preserved ordinary pickup when native credentials are absent. Preserve the first hosted failures from [run 47817631300](https://github.com/rore/Pallium/actions/runs/47817631300); Linux 3.12 also failed a separate Codex retained-wake test.
- The corrected Stop selection passed all 15 cases. Runtime bytes are unchanged from `f21eda24`. Windows smoke passed on the first hosted run; both Windows full lanes are still being collected before selecting any follow-up run.
- Stop keeps the endpoint busy through pickup and publishes idle only after a confirmed empty result or on the existing continuation boundary. The marked busy intent carries the prompt correlation in `intent_id`, so there is no separate marker write or file. Stop retries only the unchanged retained registration, and the server's existing exact-intent comparison fences stale POSTs.
- Stock Claude Code 2.1.337, exact hook patch `ff59a1b20388f9edbc30298d955a68a5b04b238526e959b720b82e93a7cc7a1a` on `0e704a3d`: refused the first marked registration before the route, with reconciliation held. Both the original and successor reached the fixture provider once, each with one HTTP 200 ACK, durable `delivered/1`, and first successful Stop. Only bootstrap used stdin. The old separate frame write is absent. This pass predates an additional guard against emitting when Stop cannot confirm busy.
- First pytest invocation did not reach tests because the parent of its disposable `--basetemp` did not exist. After correcting the harness, 16 passed and three existing assertions exposed the former pre-pickup idle sequence or an ambiguous busy emission. Updated sequence assertions and preserved unacknowledged lease custody under ambiguous busy. Affected tests and independent result review are in progress.
- A four-file run recorded 200 passes, two skips and seven failures: six fixtures assumed idle after a missing pickup response, and one valid credential-revocation prerequisite was refused at registration. The six fixtures now supply a confirmed empty response and assert busy then idle. The valid prerequisite uses the test's existing scoped fixture clock; native refusal assertions remain unchanged. The affected focused selection, including all credential variants and the new malformed-count regression, passed all 31 cases.
- Final hook diff `4654fb49d0976a331c0b058b2273d993c5fbc83e08a2f372aa046a910d108742` passed the same isolated stock witness after the ambiguity and response-validation fixes. The original and successor each reached the provider once, got one HTTP 200 ACK with `delivered/1`, and completed their first Stop without input after bootstrap.
- The older hosted run `47796960254` is complete, with Linux 3.13 and Windows smoke passing, Linux 3.12 failing three Relay cases, and Windows 3.12/3.13 failing four and three cases respectively. The Windows failures were direct hook registration assertions, separate from the finished native witness. First logs and JUnit were retained. This patch has not been published or qualified off-machine.
- Composed the exact three corrected hooks with the installed three-line OpenCode poll guard. In an isolated stock Claude Code 2.1.337 run, exact runtime diff `6d635a1b39db9c5281c5f6c1dc4057d250cf5ee99e20e6f06608701060642c1e` again delivered both payloads once with one HTTP 200 ACK each, durable `delivered/1`, and first successful Stops without input after bootstrap. The contained focus passed 21 cases, including the poll refusal/ordinary pickup and all four distinct Windows registration cases from the prior hosted run. The first focus invocation hit an incomplete node name before running tests; its report is retained.
- Verified the contained reader and writer differ only at the tag-writing switch. With a disposable writer registry, the reader kept an unresolved tag fenced through ACK and unrelated Stop. The matching busy admission kept successors blocked; final idle allowed one successor without writing a new tag. The precheck initially compared unlike checkout line endings; it passed with newline normalization. This does not release the installed untagged anchor.
- Full CI covers the normal product poll contract, so an unconditional incident pause would intentionally fail those cases. Run full CI on the corrected publication tree and retain the separate exact-overlay native, pickup and rollback evidence. Installed changes require an exact qualified rollout candidate.
- Reconciled the Claude owner's late alternative (`dee04fc8` reader, `4f555d0e` writer). It changes tagged Stop ordering but keeps a separate per-session wake-frame file and lacks the send/recovery race witness. The owner stopped work and published nothing. Continue only with the already-tested existing-intent implementation; leave the alternate branches intact. No repeat witness or CI for the alternate.

## Result review

Agent technical review: independent review found that a boolean count could be mistaken for integer zero. Stop now requires an actual integer zero; the new negative case confirms no idle registration. No other finding was reported for exact-intent comparison, credentials or continuation.

Reviewed revision: hook diff `4654fb49d0976a331c0b058b2273d993c5fbc83e08a2f372aa046a910d108742` on `0e704a3d`, including the integer-zero correction.

Verification adequacy: focused regressions and the exact stock witness cover the scoped correction. The retained contained witness verifies the OpenCode pause overlay; full hosted qualification is pending.

Agent technical review: independent follow-up review gave GO for the test-only delta against `f21eda24`. It preserves lease custody and no-ACK checks and adds explicit busy-before-pickup and no-idle-after-failure assertions. All 15 selected Stop cases passed.
