---
id: fix-opencode-plugin-reliability
title: Fix OpenCode plugin lifecycle, wake liveness and responsiveness
status: active
priority: high
commitment: committed
milestone: pallium-relay
lane: integration
---

## Summary

Correct the reproducible OpenCode integration defects found in the 2026-10-07
independent review. Cover wake backlog liveness, stale asynchronous callbacks,
assistant-history ownership and idempotence, optional request latency, shutdown
latency and synchronous host blocking. This is an integration-scoped reliability
feature, not another runtime or installation mechanism.

The human requested a durable feature containing the full findings and manager
coordination to get all of them fixed with proper review. A passing happy-path
wake, aggregate test count, ACK or completed review checklist cannot close this
item. Each finding needs observable regression evidence and independent review.

## Why

The installed plugin at `f31ac14186943cdc60ce10dbb37e26c42a3496bc` passes its
existing tests but has lifecycle and failure-path gaps. Two independent reviewers
reproduced defects in isolated mocks or an in-memory backend. These are separate
from the developer-created pinned OpenCode launcher that caused an update loop.

At the 2026-10-07 review, that deployment mistake had been repaired: the normal
desktop and ordinary unmodified standalone CLI ran official 2.0.24 with default configuration/data
locations, direct native shortcuts, retained settings and 87 user sessions.
The desktop updater reported current/latest 2.0.24. This item must preserve the
native installation and update paths. It does not authorize another installation,
upgrade, database migration, live fault injection or application restart.

Foundation: [Add wake-first Relay delivery](add-wake-first-relay-delivery.md).
Successor for shared reliability: [Harden Relay wake reliability](harden-relay-wake-reliability.md).
Its unfinished Codex recovery and shared native-wake incident remain separately
owned; do not absorb, reopen or claim them fixed here.

## Current disposition (2026-11-16)

OC-3's PR306 subsequently merged as `2ac9e2b66b9cd72ff7af9e7aeda9ecf061360b1f`, qualified head `37fc691380f86db307b2de8932b09948a736db12`, against actual PR297 main. Local full coverage passed 7,531 tests, package coverage passed 139 with seven existing skips, and real-HTTP plus isolated native OpenCode 2.0.24 checks passed. Required hosted checks passed after one independently reviewed Linux 3.12 retry; prior failures remain preserved. Actual logs and merge conditions received independent review. A private verification receipt is retained. No installed deployment occurred; remaining findings keep this item active.

PR297 merged as `178fea16e36946ffed68fb4bdd93da76056d5f73` from exact qualified head `07697ac2b8f74e8503534a6586fb13dbb30bdeb4`. Its final ordinary Linux 3.13 and Windows 3.12 retries passed; passing lanes were reused, actual results and main compatibility received independent review, and all four review threads were resolved. Earlier failures remain recorded. A private verification receipt is retained. This closes PR297's merge gate, not installed deployment or this broader reliability feature.

The findings below preserve the reviewed 2026-10-07 baseline and its reproduction
contracts. Their original line references and behavior descriptions are historical;
re-resolve them before implementing remaining work.

| Finding | Current disposition |
|---|---|
| OC-1 wake-anchor liveness | Hosted-qualified and merged in [PR410](https://github.com/rore/Pallium/pull/410), `9a885914`. Ninth released 2.3.0 journey passed all13 checks and HTTP25 with independent review. All eight earlier failures remain. Installed recovery is not established. |
| OC-2 retired callbacks | Implemented, independently reviewed and merged in [PR302](https://github.com/rore/Pallium/pull/302), merge `e9eb3956ce4990f9dc15d0a24520f40d67246883`. Installed deployment is not established by that merge. |
| OC-3 capture idempotence | Independently reviewed, qualified and merged in [PR306](https://github.com/rore/Pallium/pull/306), merge `2ac9e2b66b9cd72ff7af9e7aeda9ecf061360b1f`. Installed deployment remains separate. |
| OC-4 aggregate optional latency | [PR #454](https://github.com/rore/Pallium/pull/454) merged and installed at `10d1dc59`; loaded plugin revision remains unverified. |
| OC-5 bounded disposal | Implemented, independently reviewed and merged with OC-2 in PR302. Its isolated native 2.0.22/2.0.24 evidence does not establish installed deployment or arbitrary-version support. |
| OC-6 synchronous discovery | Next source fix. Read-only call-graph investigation is complete; asynchronous entry/lifetime plan and implementation remain pending. |
| OC-7 directory ownership | Independently reviewed, qualified and merged in [PR297](https://github.com/rore/Pallium/pull/297), merge `178fea16e36946ffed68fb4bdd93da76056d5f73`. Installed deployment remains separate. |
| OC-8 deletion authority | Native reachability/qualification question remains open; do not promote the mock concern to a confirmed native defect. |

### Current qualification boundary (2026-10-22)

PR404 contribution (2026-11-14): the discovery-only correction is independently
source-reviewed and qualified on exact `3402450b8b2fa21ce129edb80160bc6b76ee5f0d`
by [run 43621847373](https://github.com/rore/Pallium/actions/runs/43621847373).
Expected baseline RED and corrected focused GREEN were observed. Package coverage
is 175 cases / zero failures / seven existing skips, with all nine new cases
individually passed. The released 2.2.7 native witness passed unskipped with all
nine lifecycle checks true, unchanged source/binary bookends and normal/final drain.
The manager independently accepted the actual artifact and combined disposition.
Full Python 3.12, Windows and governance passed; the unrelated Python 3.13
acquisition-deadline failure and all earlier failed attempts remain preserved in
the [owning Work Record](../../.agent-workflow/tasks/opencode-automatic-delivery-recovery.md).
PR404 merged as `479b9aa2db8fdd5ee872fdc9bfadf5c941bdb52e`. Development and
stable installed source were aligned to that commit with a verified paired backup
and the supported service restart. Health, readiness, embedding and queue checks
passed; existing work and configuration were preserved. The active OpenCode host
was not reloaded. [Rollout evidence](https://github.com/rore/Pallium/pull/404#issuecomment-6882031037)
does not establish loaded-host recovery, historical cause or broader reliability.
This item stays active.

### Confirmed OC-1 incident (2026-11-14)

Read-only scheduling and native-history evidence now confirms this failure class
in two active OpenCode sessions. Both retain a delivered, admitted, nonterminal
anchor while their polling ownership remains live. In one session, a newer
ordinary input precedes the first successful idle after the wake. Compaction
later removes the wake from active context. The plugin rejects the intervening
input's idle, then returns when the admitted wake is missing. The backend keeps
the old anchor and cannot select a new automatic wake.

A later request was saved at 20:35 UTC and claimed only with a manual prompt at
20:42 UTC. Native input history contains no automatic wake between those times.
The manager session has the same stuck-fence state. Hermes monitor reports were
saved and subsequently delivered; their receipt does not establish timely wake.
This is not evidence of a short idle timeout, dead polling or message loss.

OC-1 is the immediate functional priority. The existing architect completed the
bounded source investigation against official OpenCode 2.2.7. Native idle covers
coalesced inputs, so an outcome-bearing terminal can settle a visible exact wake
despite intervening input. Bare `wait()` does not prove consumption or success.
The supported plugin API cannot reread old messages outside active context.
That blocks retrospective correlation, but is **not** a blanket recovery blocker.
The existing architect's pinned-source reassessment supports a fresh causal
boundary: the supported adapter records admission only after the exact wake is
promoted into native visible history and its inbox row is consumed. If that
admitted generation is already known before a genuinely new ordinary prompt,
the adapter can witness that new input's native promotion and a later settled
outcome-idle, then revalidate the complete owner/scope/generation binding before
using the existing terminal operation. Queue acceptance or a new steer alone
does not supply this proof.

The root fix uses one ephemeral witness in existing session state,
not another persistent ledger or backend transition. Before the new ordinary
input is observed promoted, its absence means not ready and retains that same
frozen witness. After promotion, missing or changed proof invalidates it.
Another input, shutdown, revert, move, reload or disposal must invalidate it.
It cannot retrospectively bless completed manual turns, clear arbitrary
admission flags or claim downstream task success. This corrects the earlier
overstatement that historical listing is always necessary. It is source/design
evidence, not runtime qualification or observed recovery.

The existing developer owns the root correction in
`.agent-workflow/tasks/opencode-wake-anchor-retirement.md`. Its corrected plan
passed technical review, and the task owner's human approval carries forward.
Root source was independently reviewed and published as
`f7fb80e47a307f9ab41509ec6ab1c11a4de09085` in draft
[PR #410](https://github.com/rore/Pallium/pull/410). Its test source adds 12 named
root cases to the 31 required Node entries and a
mandatory 13th native check. That check requires four distinct sequential new
automatic wakes after recovery, with frozen post-recovery counters; earlier
traffic, manual fallback and batched messages cannot supply acceptance.
The sixth attempt passed the full package but failed the first native delivery
prerequisite. The later root recovery journey remains unreached and unqualified.
The task owner prioritizes
the actual local failure, including already-compacted anchors. Reviewed bounded
diagnostic hunks were integrated without replacing the root inventories or
publishing raw logs. The original diagnostic checkout/evidence remain preserved.
The six earlier execution budgets are closed. The separate staged seventh budget
below releases one reviewed-source publication and conditional qualification,
not an unchanged retry. Its old budget releases no eighth attempt or live change;
the later night continuation below is a separate, conditional authorization.
Full recovery and the local incident remain open.
Preserve the OC-1 outcome and regression matrix below. Activation settlement is
not downstream task completion.
No live rows were cleared, messages replayed, or installed applications restarted
to hide the incident. Private evidence remains local; no fix or recovery is yet
qualified. PR404's discovery-only acceptance remains unchanged.

The first qualification attempt on `b2acf606` is **failed, not qualified**.
Exact baseline RED and focused GREEN passed, as did 205 package cases with zero
failures and seven existing skips. All 31 required cases passed. The 60-second
HTTP/workflow phase timed out without test-level progress; its cause is unknown.
Native validation was skipped and all 12 native checks remain unobserved.
Unchanged source/binary bookends and successful drain do not prove native coverage.
Both ordinary Linux lanes stopped at a new fixture error: four backlog seconds
plus a 12-second jump exceeded the unchanged 15-second owner lease before renewal.
Windows smoke and governance passed, but full-suite coverage is incomplete.

The second campaign failed its expired-state fixture readback after completing
the narrowed HTTP selection: wake operations used synthetic time, but public
status received real UTC. Its native phase was skipped. The third campaign ran
native validation first; that unskipped journey failed and the qualification's
HTTP phase was skipped. Its sanitized diagnostic lost the precise assertion
location, so that native failure's predicate and cause remain unknown. None of
the three campaigns qualifies the contribution, and the first timeout's cause
remains unknown.

Ordinary third-campaign Python 3.13 did complete: 9,140 passed, 106 skipped and
two xfails, including all 46 HTTP-file cases and all 25 workflow-contract cases.
The shared-clock fixture correction therefore has ordinary-CI evidence, distinct
from the failed native qualification. Python 3.12 still failed in unchanged Codex
cases; their causes are unresolved. Windows smoke and governance passed. Preserve
the [first](https://github.com/rore/Pallium/pull/410#issuecomment-6885286594),
[second](https://github.com/rore/Pallium/pull/410#issuecomment-6885852162) and
[third](https://github.com/rore/Pallium/pull/410#issuecomment-6886277488) receipts as
failed campaigns, not new execution authority. No OC-1 merge, installed change
or incident recovery is claimed.

The fourth, corrected-root [qualification](https://github.com/rore/Pallium/actions/runs/43691537059)
failed at package validation. Both exact legacy/root baseline assertions were
observed as expected, and both candidate focused cases passed. Actual extractor
and replay-oracle checks passed before the package ran. Package results were
217 cases, two failures and seven existing skips; 41 of 43 required entries passed.
The failures were `fresh supersession requires observed producer promotion before
admission` (actual 0, expected 1) and `fresh supersession fences lifecycle and
backend changes during settlement` (`final-poll/admitted`, actual 1, expected 0).
No Node file/line was retained. Product-versus-fixture causes are not established;
source investigation continues without weakening either assertion.

Native and qualification HTTP were skipped: zero native 13-check or qualification
HTTP25 evidence. Source/binary bookends and owned drain passed, but do not prove
recovery. In [ordinary CI](https://github.com/rore/Pallium/actions/runs/43691371959),
Python 3.12 passed the full non-slow suite: 9,142 passed, 106 skipped, two xfails,
including all 46 HTTP-file, 27 workflow and 19 protected-contract cases. Python
3.13 stopped at an unchanged dashboard test returning HTTP 503 instead of 200;
its cause, independence and flakiness remain unproved. Windows smoke and governance
passed; aggregate CI failed. The [same result receipt](https://github.com/rore/Pallium/pull/410#issuecomment-6886277488)
preserves all earlier evidence. Independent actual-result review completed with
HOLD / NOT QUALIFIED; the manager accepted that failed-result disposition.
No source retry, merge, live change or incident recovery is accepted.

The fifth [qualification](https://github.com/rore/Pallium/actions/runs/43700268471)
at `55d61d3f` also failed at package validation. Its non-record source is identical
to independently source-reviewed `9ba27e98`. Both exact baseline RED and candidate
focused GREEN gates passed. Both actual extractor/oracle preflights passed before
the package ran. Package results were 217 recorded cases, one failure and seven
existing skips. All 43 required entries passed, including the two fourth-attempt
failures, but the whole package still failed. The unchanged caller test
`replaced scope generation fences an older response inside the same entry`
received unexpected Relay context on an ordinary input expected to stay unchanged.
Its Node runtime locator is missing; a source reference is not a retained runtime
file/line or proof of an exclusive cause. The unchanged test remains mandatory.

Native and qualification HTTP were skipped: zero observed native 13-check journey
or qualification HTTP25 evidence. Compaction/restore, fresh ordinary recovery,
original-payload non-replay and four distinct sequential NEW automatic wakes have
not passed. Official OpenCode 2.2.7 pins, all seven source hashes, unchanged
source/binary bookends and normal/final drain were verified, but cannot substitute
for that journey. The inspected safe qualification artifact is `14155604687`.

Fifth [ordinary CI](https://github.com/rore/Pallium/actions/runs/43700194523)
also failed overall. Python 3.13 passed the full non-slow suite: 9,142 passed,
106 skipped and two xfails. Python 3.12 stopped at 6,750 passed, one failure,
37 skipped and two xfails. Its failure was
`test_modeled_summary_turn_refuses_real_writer_contention[sqlite-semantic]`:
the prerequisite admission audit reported started 0, expected 1. Its later
contention assertions were not established. The files are unchanged and the same
case passed in current Python 3.13; cause, independence and flakiness remain unknown.
Both Linux artifacts passed all 46 HTTP-file cases, the exact 25 required HTTP
names, 27 workflow and 19 protected-contract cases, plus the extractor/oracle checks.
The historical dashboard case passed both current lanes; its earlier 503 cause is
still unresolved. Windows smoke and all three governance runs passed. All owned
jobs completed within their original caps, without cancellation, retry or a
remaining observer. These partial passes do not make aggregate CI green.

Independent fifth actual-result/evidence review completed with HOLD / NOT QUALIFIED.
The manager accepts the evidence as a failed result, not recovery. The
[same receipt](https://github.com/rore/Pallium/pull/410#issuecomment-6886277488)
retains all five histories. A clean result-only successor remains unpushed; draft
PR410 remains at `55d61d3f`. No root fix has merged or reached the installed host.

After the fifth failure, the developer adopted a source-only continuation for the
registration contract. At failed candidate `9ba27e98`, `applyWakeResponse()` rejected
a higher scope before calling the existing `remember()` reset. This trace describes
that candidate, not the older plugin on main. It identified a correction direction,
not a recovered runtime locator
or exclusive campaign diagnosis. Restore valid monotonic registration invalidation
through the existing reset path without accepting an old request's wake body under
the new scope. Preserve the original test's unchanged-context, zero-ACK and
future-poll-scope assertions, cache revisions, stale-response rejection, witness
fences and replacement-flight isolation. The existing architect completed the
bounded read-only compatibility comparison. It confirmed that the omitted reset
also fences ordinary claims, context and assistant captures. Registration freshness
must be checked separately from wake-cache freshness: intervening same-binding
wake/null progress must not hide valid higher-scope invalidation. Discard that old
request's wake body after reset; only a fresh new-scope request can obtain wake
authority. Keep revision protection for all same-scope wake acceptance. The manager
accepted and forwarded these findings for consolidation, not as source or runtime
GO for the evolving correction. At that source checkpoint, the then-unpublished
`f80df956` correction separated those freshness checks and fenced stale rejection
effects as well as wake acceptance. Both-writer caller schedules were authored
but unexecuted. The same independent reviewer completed narrow SOURCE / CONTRACT
GO at exact `f80df956`; its later publication is recorded below.
The manager read and accepted that source disposition. Registration compatibility
and ordering source gates are closed. That source-only disposition did not itself
release another campaign. The local automatic-wake incident remains open.

### Bounded finish continuation (2026-11-16)

This section records a historical manager authorization, not permission created
by the documentation PR. The task owner requested continuation to finish the fix.
The manager released one
new, sixth hosted attempt for exact source-reviewed `f80df956` or a record-only
successor with identical non-record source. The existing developer adopted
that scope. It permitted one normal fast-forward to the existing PR410 branch,
one automatic ordinary-CI round and one existing qualification-label cycle at the
same immutable head. It does not permit another product or workflow edit.

The existing package-first gates and acceptance remain unchanged: whole package
including the original scope-replacement test, all 43 required entries, unskipped
native 13-check compaction/recovery/non-replay/four-NEW-wake journey, and exact
HTTP25. Caps remain 900 seconds for qualification, 120 for package, 120 for native,
60 for HTTP and 12 minutes for ordinary CI observation. The existing owner observes
only that round, stops on failure and cancels owned active jobs at their cap.
No unchanged retry, seventh attempt, cap extension, raw-log download, local
application execution, new runner or worker is released. The same independent
reviewer must review the actual sixth result before manager acceptance and merge.
The actual result below closes this budget; the five earlier failed histories
remain unchanged.

Ordinary coordination found the desktop-managed CLI directory now at 2.3.0.
This is not proof of a loaded plugin version or native recovery. The hosted
campaign stays pinned to reviewed OpenCode 2.2.7. The existing architect completed
the bounded source-applicability comparison against official 2.3.0 commit
`a6b15d33daf6ab7d35569f6d711fdb630b9f04e7` and returned SOURCE APPLICABILITY GO:
no concrete changed premise requiring an `f80df956` adaptation was found.
Promotion, context/compaction and same-session settlement assumptions remain
applicable. Metadata propagation, descendant reporting and incomplete-assistant
replay have changes that still need runtime evidence. The manager accepts this
source-only disposition, not blanket compatibility or installed recovery.
It does not retarget or block the current qualification. Actual 2.3.0 qualification,
loaded runtime/plugin identity and the exact installation/restart/reload scope
remain separate. No live-environment change or cleanup is authorized here.

### Sixth actual result (2026-11-16)

Exact published `f7fb80e4` has the same non-record source as reviewed `f80df956`.
[Qualification](https://github.com/rore/Pallium/actions/runs/43855605873)
failed at native validation, not package validation. Both exact baseline RED and
candidate GREEN gates and both extractor/oracle preflights passed. The full package
recorded 217 cases: 210 passed, zero failed and seven existing skips. All 43 required
entries passed, including the unchanged scope-replacement contract.

The selected native case ran unskipped and failed at
`tests/test_opencode_native_wake_e2e.py:611`, `assert delivered(original)`, through
the wrapper at line 190. The preceding blocked-provider event was observed, but
the immediate public Relay readback was not delivered. Subsequent admission,
ordinary-input coalescing, compaction/restore, non-replay and four NEW sequential
automatic wakes were not reached. Cause, ACK failure, timing and flakiness remain
unestablished. Of the 13 native fields, only host-version verification and owned
drain are true; the other 11 are unestablished, not proven contract violations.
Qualification HTTP25 was skipped.

[Ordinary CI](https://github.com/rore/Pallium/actions/runs/43855585214) passed.
Both Linux versions completed 9,142 passed, 106 skipped and two xfails. Both passed
all 46 HTTP-file cases, exact HTTP25 names, 27 workflow and 19 protected-contract
cases, plus both extractor/oracle checks. Windows smoke and all three governance
runs passed. Previous capacity and dashboard cases passed in both current lanes;
their historical causes remain unknown. All owned runs completed within the
original caps without cancellation, timeout, retry or a remaining observer.

The inspected safe qualification artifact is `14220892839`; source hashes, official
2.2.7 pins, unchanged source/binary bookends and normal/final drain passed.
Package and ordinary passes do not replace the failed native journey.
The [same receipt](https://github.com/rore/Pallium/pull/410#issuecomment-6886277488)
retains all six results. The result-only record remains local and unpushed; PR410
stays draft and unqualified. The same independent reviewer completed the actual-sixth
evidence review with HOLD / NOT QUALIFIED and no material reporting error. The manager
accepts that failed-result disposition; no source or earlier result review is repeated.

Read-only discovery now checks the exact delivery prerequisite: the fixture sets
its provider-entry event for every provider POST, but that alone does not identify
the original Relay model request. The completed source comparison confirms that
title generation can reach the provider before primary context/ACK completion.
It also confirms that 2.2.7 omits stored metadata from primary hook messages while
2.3.0 preserves it; the current internal-wake classifier requires that metadata.
Even a correlated primary request proves callback return, not successful ACK.
The public delivered assertion must remain an independent immediate oracle.
These source findings do not establish which request or ACK outcome caused the
sixth failure.

The task owner clarified the expectation: a minimum supported version and compatible
later releases, not an exact-version lock. Binary pins make qualification repeatable.
The existing developer prepared a narrow plan for an API-based minimum
(2.3.0 for the current internal-wake metadata path, subject to runtime evidence),
clear minimum-versus-tested-version documentation, and a correct primary-request
observation boundary. Historical 2.0.24 and 2.2.7 evidence limits and the passive V1
path remain unchanged; no blanket compatibility with unseen releases is claimed.
The existing architect reviewed record-only `5cc5ce77` and returned PLAN HOLD on
three narrow points: exact one-use completed-context/FIRST-primary pairing,
auxiliary responses bypassing the primary gate, and executable checks of the actual
observer's negative and failure-safe cleanup paths. The API floor, explicit-title
precondition and need for at most one fixture observer are supported.

The owner amended those three points in record-only `a0e9af4b`. The same architect
completed PLAN GO at that exact revision, closing H1–H3. The manager read and
accepted the closure, which unlocks the existing conditional source-only release.
It permits the existing README, qualification workflow, native
fixture, workflow contracts and Work Record changes without another routine
approval stop. Production plugin/helper/backend/API/package caller source stays
exact `f80df956`. Independent patch review still follows. This plan closure grants
no seventh run, publication, timeout increase,
assertion weakening, diagnostic expansion or live change is authorized.
Full recovery remains open.

The authorized five-path source slice is now authored at unpublished `13d7fb1e`,
with test-first controls before fixture/workflow/README changes. Production remains
exact `f80df956`; the empty-work guard and caller test are unchanged. The new fixture
uses one instance-local first-primary slot, explicit auxiliary pass-through and
failure-safe disposal. Its checks exercise the actual embedded observer and provider
gate, but remain unexecuted. The same independent reviewer completed narrow
SOURCE / CONTRACT GO at exact `13d7fb1e`; the manager read and accepted it.
This is source clearance, not a runtime result.

### Staged seventh validation budget (2026-11-16)

After exact source clearance, the manager released one new staged attempt for
`13d7fb1e` or a record-only successor with identical non-record source. It permits
one normal fast-forward to existing PR410 and one automatic ordinary-CI round.
Stage A requires both Linux JUnits to show the two new actual observer/provider
controls passing once without skips, alongside the full required ordinary checks.
Failure, a missing control or the 12-minute cap stops the whole attempt.

Only after Stage A passes may the owner provision the exact `qualify-opencode-2.3.0`
label if absent and admit one qualification at the same head. Stage B retains all
existing gates, the original two extractor/oracle preflights, full package/all43,
native13/HTTP25, immediate delivered/payload/pre-U/four-NEW assertions, 900-second
qualification and 120/120/60-second phase caps, entry guards and owned drain.
No duplicate minimum/current job is needed because both are presently 2.3.0.
The existing owner observes the stages sequentially; only safe JUnits and the
existing sanitized summary may be downloaded. Independent actual-result review
and manager acceptance still precede merge.

This is a separate exact budget, not permission to retry any of the six failed
campaigns. It adds no workflow job or source change, preserves all earlier evidence,
and releases no eighth attempt, extra push/label cycle, local application execution,
paid API, raw logs, live/environment change or local cleanup.

The owner now records candidate `5906044f` as FAILED / NOT QUALIFIED. Stage A
passed both actual fixture controls in both Linux JUnits and the required ordinary
checks. Stage B [43885769807](https://github.com/rore/Pallium/actions/runs/43885769807)
passed package checks but failed the combined singleton-session/no-next-cursor
precondition before Relay registration or send. The failed conjunct and cause are
not established. No delivery or recovery journey was reached; qualification HTTP
was skipped. Owned runs ended within caps. Independent actual-result review and
manager acceptance remain pending. The seventh budget is closed; no eighth retry
is released.

The user's subsequent priority is local service reliability. The manager owns
triage of the recurring context error and intermittent reachability separately
from this fixture failure. Existing monitor evidence reports restored endpoint
health and one successful summary with aged unacknowledged work, not caller
recovery. Preserve the guard, queue and evidence. The user subsequently reaffirmed
standing bug-fix approval; routine bounded diagnostics no longer wait on another
approval request. No installed change is authorized by this diagnostic scope.

### Additional live empty-wake report (2026-11-16)

A downstream session reported `Pallium internal wake has no current Relay work`.
Read-only existing trace/status evidence confirms one delivery attempt and a
durable ACK. The activation receipt was recorded later; that is not proof of
native execution ordering or an exclusive overtaken-wake cause. Exact identifiers,
scope and evidence remain private; no downstream project payload is copied here.

The caller contract already expects this visible refusal for an empty committed
wake and requires newer ordinary work to remain usable. Do not weaken that guard
merely to remove the error. The user reports uncertain message recognition, not
confirmed task interruption. The supplied status excerpt is only the final body
page; it does not establish whether earlier pages were available or read.
Receipt, complete body availability, understanding and task completion remain
separate facts. Error-to-generation correlation, loaded identity and actual task
effect are unresolved. No resend, manual receive/ACK, live change or expansion of
the current fixture-only source scope is authorized by this report.

The user later reported a fresh recurrence and supplied a screenshot of the same
wake marker/error. This is not dismissed as harmless receipt evidence. The guard
also rejects null or nonmatching context responses, so its wording alone does not
distinguish genuine empty work from a rejected or failed lookup. Bounded existing
metadata did not identify the new failing generation; no project conversation or
raw logs were retained. Separate monitor reachability failures do not establish
this occurrence's cause. Keep the recurrence open without weakening the guard or
interrupting the staged qualification. No candidate has been activated by this task.

A further user-supplied recurrence now identifies another message and delivery
(private evidence only). The screenshot shows a successful status-page tool read
followed by the same context error. This supplied page has a non-null next cursor
and is not the full message. Investigate post-tool context restoration, not only
initial delivery. Source confirms that each wake context projection revalidates
the delivery before using restored continuation; null transport results and empty
or mismatched delivery responses share this error. Delivered-content restoration
also requires a nonterminal wake, exact claim-attempt binding, safe rendering and
sufficient current budget. The failing response, generation and loaded source
remain unknown. No payload was retained or published and no live query was made.

Subsequent authorized read-only diagnostics correlate that delivery to its native
wake metadata and a failed native idle after a completed tool call. The server log
records the exact guard at `pallium-v2.mjs:359:21`. This establishes an actual native
execution failure, not merely uncertain reading of an ACKed message. Exact IDs
stay private. Health, readiness and embedding checks passed in 76–110 ms at
14:46 UTC; queue health returned HTTP 200, with no empty-queue inference. A later
bounded log sample contains heavy slow wake/projection activity and three busy
wake operations, all sampled durations below the shared six-second HTTP timeout.
The sample is not a full-window census and does not identify the earlier failing
context response. Its status/body, backend snapshot, loaded hash and root cause
remain open. No replay, queue mutation, restart or installed edit was performed.

### Shared restore-envelope sizing defect (2026-11-16)

Source inspection found a concrete mismatch in both installed source and current
main. Initial `claim_view()` supplies `claim_attempt` and `possible_redelivery`
when `_delivery_text()` sizes the envelope. Restored `_delivery_view()` supplies
`attempts` but not those derived fields. The same renderer therefore substitutes
`unknown` for both fields on restoration. For attempt one, that adds eight
characters relative to `1` and `false`. A truncated prefix that fitted the original
budget can then fail the restoration budget and return empty deliveries.
The plugin rejects that response at its existing guard. This is a source-supported
failure mechanism, not yet an executed regression or the proven exclusive cause
of the live incident.

The existing developer explicitly accepted the distinct shared-rendering fix.
The new branch and Work Record exist. The developer was idle on the architect
prerequisite because the queued review had not started. The manager resumed that
same architect through one normal queued native turn and verified actual review.
The architect returned PLAN / PERSISTENCE GO at `87c17d33`; the manager read its
full disposition. Developer2 resumed and authored 16 HTTP cases plus 29 renderer
controls before the production change. Test-only PR412 at `3b4fa826` ran the
ordinary RED cohort `43897548351`. The manager inspected both actual JUnits:
Python 3.13 failed the new exact-budget reusable-envelope assertion at
`tests/test_opencode_relay_wake_e2e.py:318`. Only the first short, claimed,
first-attempt ASCII case executed; long, ACKed and redelivery RED coverage is
unestablished because of fail-fast. Python 3.12 stopped earlier at the unchanged
Claude durability assertion at `tests/test_claude_wake_durability.py:713`
(claimed rather than delivered). This is not the target regression or a green
lane; its cause and relation remain unknown. Windows and governance passed.

The minimal shared normalization is committed locally at `677a4f80`, with tests
frozen from the test-first checkpoint and all other storage code unchanged.
The existing architect completed PATCH / PERSISTENCE GO at `677a4f80` with no
blocking source finding and no demonstrated blocker from the unchanged 3.12
failure. The manager resumed that review through one normal queued native turn,
read its actual final disposition, and verified Developer2 resumed for the sole
preauthorized GREEN round. No GREEN execution or pass is claimed yet.
The user reaffirmed that out-of-scope failures without demonstrated relevant or
critical risk must not block the fix. Preserve and assess the Claude observation
in the planned GREEN result; do not add a separate repair campaign, extra RED run,
unsupported flakiness claim or report failed required CI as green.
It uses a new isolated branch and Work Record from main; PR410 and its closed
seventh campaign remain frozen. Invoke Agent Workflow before code edits, review
all renderer callers, obtain the existing architect's narrow plan review, then
fix shared normalization rather than weakening the guard or increasing budgets.
Test-first HTTP coverage must prove initial context → ACK → status-page read →
same-budget restoration, repeated restoration without another claim or ACK,
Unicode and tight-budget boundaries, while retaining existing authority, terminal
and stale-state protections.

The new bug-fix scope authorizes at most two existing ordinary hosted CI rounds:
expected RED, then corrected GREEN with affected and full required checks. Each
has a 15-minute cap and one existing owner observing sequentially. It authorizes
no local application execution, workflow changes, native qualification retry,
third round, live installation, restart, database mutation or replay. The user’s
standing bug-fix approval carries forward without another routine approval loop.
Independent review and manager acceptance remain required; no recovery is claimed.

Both rounds are complete. Corrected PR412 head `a2e9b325` passed all 45 new
controls once without skips and the full Python 3.12 suite: 9,165 passed,
106 skipped and two xfails. Whole affected wake/envelope/exact-claim files,
19 protected contracts, Windows smoke and governance passed. The manager parsed
both actual JUnits and verified their hashes and candidate identity. Python 3.13
failed earlier at unchanged `test_idempotent_send_schedules_one_codex_wake`
(`tests/test_codex_wake.py:4438`, HTTP 200 then 503); none of the new cases executed
there. Overall CI remains failed; no full Windows or installed recovery is claimed.

Independent actual-result review returned ADEQUACY GO at exact `a2e9b325`.
The earlier both-Linux/full-aggregate target was not met. Under the user's later
explicit direction not to block disconnected or noncritical failures and to finish
and merge the fix overnight, the manager accepts the bounded renderer correction
on full 3.12, all changed-feature/affected coverage and independent review.
The unchanged duplicate-send failure has no demonstrated relevant or critical
regression from the read-only formatter change; its cause remains unresolved and
stays a separate follow-up. This does not assert causal independence or flakiness.
Fresh GitHub checks found no main protection or applicable branch rules requiring
the failed status. No check is relabeled, test weakened or protection bypassed.
PR412 merged normally as `09951d57e635808ed77971166bc92218af8699d7` at
16:24:57 UTC. The manager independently verified GitHub's merged state, fetched
main and checked that the merged storage fix and both test files are byte-identical
to the reviewed candidate. No extra source push, rerun or administrative override
was used. Installed activation remains separately gated; this merge alone does
not close the user-visible incident or OC-1.

### Night continuation — remaining OC-1 recovery

After PR412 merged, the manager assigned the same developer and architect the
next existing bug under the user's instruction to finish and merge the fix list
without further routine approvals. All seven old native campaigns remain failed.
First settle the exact released 2.3.0 session-list/cursor contract behind the
seventh fixture precondition. Prefer an explicit bounded short-page proof of a
sole fresh session if supported by that source, otherwise the smallest supported
bounded traversal. Do not infer the failed conjunct from the sanitized summary,
drop the fresh-session requirement, add waits or weaken the original native tail.

The same Work Record must capture the new assumption and review before edits.
Preserve the reviewed root plugin and original immediate-delivery-through-EOF,
pre-U non-replay and four-NEW-wake assertions. Main now includes the independently
accepted shared renderer fix; combined-source identity must acknowledge it rather
than claiming every backend file is still the old frozen version.

After actual narrow plan/API and patch/source GO, this separate authority permits
one materially corrected eighth campaign: one normal PR410 publication, one
15-minute ordinary stage, then one existing 2.3.0 label admission at the same head
only after relevant controls, affected coverage, a complete full non-slow lane,
Windows smoke and governance satisfy the reviewed gate. Disconnected noncritical
ordinary failures retain honest dispositions, not blanket holds. Native validation
keeps all original 900/120/120/60-second caps, entry guards, full217/all43,
native13/HTTP25, fail-stop, source/binary bookends and owned drain. Native journey
failures remain directly relevant; no partial result can qualify recovery.
No ninth or unchanged retry, extra source push, new workflow/worker, local
application execution, live installation/restart, queue mutation, replay or cleanup
is released by that eighth budget. Concrete unsupported behavior is a blocker for
that slice, not a reason to stop independent OC-4/OC-6 work.

The exact 2.3 source-contract/plan review completed at `8fe53341`: `cursor.next`
is present on every nonempty page, including a final singleton. The unfiltered
`limit=2` short-page predicate is therefore the supported read-time proof.
Test-first controls preceded correction `96fd976c`; the intended independent
reviewer returned PATCH SOURCE / CONTRACT GO. Workflow, root plugin/common, H3
controls and the original native delivery-through-EOF assertions stayed intact.

Eighth candidate `700fdfa9` passed ordinary
[43915727027](https://github.com/rore/Pallium/actions/runs/43915727027) in both
Linux lanes: 9,190 passed, 106 skipped and two xfails each. Actual pagination,
H3 and extractor/oracle controls, affected HTTP62/exact25, protected19, envelope33,
exact-claim122 and all 45 accepted renderer controls passed without skips.
Windows smoke and governance passed. This is later combined-source evidence,
not a rewrite of PR412's earlier failed 3.13 result or its unknown cause.

Native [43918562841](https://github.com/rore/Pallium/actions/runs/43918562841) then
failed at `tests/test_opencode_native_wake_e2e.py:812`: two successful `admitted`
HTTP rows versus one `terminal` row for the original delivery. Package217/all43
passed. First-primary identity, original delivery, ordered coalesced outcome and
lost-terminal-reply reconciliation were reached. Four backlog delivery readbacks
and the unique-native-prompt-ID assertion also preceded the failure. They are not
the later four-NEW-wake recovery acceptance. The subsequent ACK/payload and
reload/compaction/fresh-input checks were not reached; qualification HTTP skipped.
Only version, ordered coalescing, lost-terminal reconciliation and owned drain
are true in native13. Other default-false fields are unestablished, not proven
violations. Source/binary bookends and normal/final drain passed. The eighth
campaign is FAILED / NOT QUALIFIED and closed.

### Night continuation — admitted-state reentry

The manager traced a concrete shared-path defect: `sameWake()` includes the
`admitted` flag. A trusted poll can advance that flag while a flight retains its
older false snapshot. The correctly fenced old flight then yields; a later valid
flight reenters, but `runWake()` unconditionally sends `admitted` again even when
its validated snapshot already says true. This source schedule matches the
observed request-count failure; its exact hosted interleaving is not retained.
Repeated idempotent HTTP writes are not proof of duplicate native prompts or
payload replay.

Under the existing night authority, the same developer is assigned a minimal
authoritative-admitted-state guard and caller regression, subject to a narrow
recorded plan and independent source review. Preserve observation, scope/lifetime,
flight/cache, false/unknown/lost-response and terminal fences; no new ledger,
scheduler, retry, clock mask or weakened native assertion. The intended independent
reviewer completed eighth-result HOLD / NOT QUALIFIED and narrow PLAN GO at
`afcf375b`. The manager read both full dispositions and accepted the failed-result
classification. The original native tail, including line812's invariant, remains
unchanged.

The developer consumed that GO and committed test-first `3743c7ef` before the
production change. Its first assertion is `known admitted wake must not rewrite
admission`. The single caller test also covers fresh false/new-generation state,
rejected and deferred waits, authoritative flag progress, reload, committed and
uncommitted lost admission replies, and lost terminal reply reconciliation.
Correction `c033692a` changes only the shared admission call to skip an exact
validated `admitted === true` snapshot. Local syntax/source checks are not
execution evidence; the regression remains unexecuted pending hosted validation.
Exact independent patch review must precede publication.

After source-supported plan and patch GO, a separate conditional ninth campaign
permits one corrected publication and ordinary stage, then one same-head 2.3
qualification admission. Keep the original two focused RED/GREEN cases and add
strict RED/GREEN coverage for the new regression in the existing phase if needed;
retain every old required case plus the new one. Native13/HTTP25, original two
extractor/oracle preflights, caps, fail-stop, bookends and drain remain mandatory.
No unchanged retry, tenth campaign, extra job/worker, local application execution
or live-environment change was released by that ninth budget.

### Ninth qualification accepted and PR410 merged

Exact `d9ca9db82c1662ba25d33d4141c3ae4489a14354`, with non-record source
`c033692a`, passed [43929918263](https://github.com/rore/Pallium/actions/runs/43929918263)
on released OpenCode 2.3.0. The strict baseline selected three expected RED
assertions, including admission rewrite actual1/expected0; the corrected three
passed without skips. Package218 had 211 passes, seven existing skips and zero
failures; all44 required entries passed.

The sole native journey executed unskipped and passed all13 checks. The original
line812 assertion and entire native file remain unchanged from `96fd976c`.
The run reached compaction/reload uncertainty holds, exact fresh-input/terminal
proof, the pre-U original-payload non-replay oracle and four distinct NEW
sequential automatic wakes. Required HTTP25 passed individually without skips.
Source/binary bookends and normal/final drain passed. The source-defined checks,
not an ACK or earlier backlog progress, establish this scoped hosted recovery.

Ordinary [43927266769](https://github.com/rore/Pallium/actions/runs/43927266769)
remains FAILED. Python 3.13 completed 9,190 passes, 106 skips and two xfails.
Python 3.12 stopped at 7,252 passes, one failure, 37 skips and two xfails:
`test_cross_container_association_discovery_select_send_and_reply` at
`tests/test_relay_work_ref_associations_e2e.py:754` received initial registration
503 `relay_busy` before discovery/send/reply. Its immediate cause remains unknown;
no cross-container disclosure assertion was reached. The same node passed in
3.13. Both reports passed the relevant controls, protected contracts, affected
HTTP and accepted renderer coverage; Windows smoke and governance passed.
Full-once and changed-feature coverage are met without relabeling failed CI,
claiming flakiness or weakening assertions.

Independent ACTUAL RESULT GO and manager combined acceptance completed at exact
`d9ca9db8`. Both independently parsed the safe summary/ordinary JUnits and verified
candidate identity, seven source hashes and preserved native assertions.
Metadata observation ended on a GitHub 502, not a test failure; bounded final
reads established all five owned runs completed within original caps. No test
retry, replacement observer or deadline extension was used. Node RED frame
locators remain missing; artifact API digests are metadata, not recomputed ZIP
proof.

PR410 merged normally as `9a8859149581822354178f22f0836814aa1c14d1` at
18:57:35 UTC. The manager fetched main and verified the merged product, callers,
workflow, native/HTTP tests and storage match the reviewed candidate. The merge
preserves both parent roadmap commits and all eight failed campaigns.
The ninth budget is closed. This qualifies the disposable hosted 2.3.0 journey,
not installed recovery, downstream task completion or arbitrary runtime versions.
Metadata minimum 2.3.0 and compatible later releases remain the support policy;
the exact qualification pin is not a user-version lock.

The same developer has the separate integration README/record closure, then a
new OC-6 task using the completed architect inventory. No extra PR410 source push
or unchanged native retry is needed for documentation. OC-4, OC-8, acquisition
availability and the broader issue list remain open. Installation/restart and
cancelled cleanup remain outside this night delivery authority.

[PR #340](https://github.com/rore/Pallium/pull/340) remains draft and unqualified
at published `9188720f4f15e3ac918105c6c0efb5392c37927e`. Automatic CI
[39695623972](https://github.com/rore/Pallium/actions/runs/39695623972) and
governance passed, but complete manual
[39695648270](https://github.com/rore/Pallium/actions/runs/39695648270) failed
all four platform/version profiles. All eight changed cases passed once in their
normal selections; those rows cannot qualify failed profiles, and no passing
complete Windows profile is established for this contribution.

A local-only OpenCode clock-origin fixture correction at `7d2340d` (record
`9efe1da`) received independent RED-one/GREEN-two review. It proves the bounded
fixture mechanism, not the historical hosted failure's exclusive cause, product
repair or complete qualification; it is not published or full-qualified.
Shared availability remains unresolved. OC-1, OC-4, OC-6 and OC-8 remain open.

The serial-full proposal was rejected because its estimated five-to-nine-hour
cost and cross-test topology remained uncertain. The explicit test-mechanics
replan retains the actual mandatory local full run and PR checks; broader Windows
reliability and separate PR #325 qualification remain open.

The one corrected-source local full run at `79040c4e` failed after 2,421 passes,
one failure, three skips and one xfail. In
`test_codex_wake::test_relay_transport_timing_is_bounded_and_dashboard_projected[unavailable-30000]`,
the second `record_wake_event` returned false before later assertions. The
missing branch/exception evidence supports no fix or historical-cause claim.
Record-only repair `9c135ecc` received independent GO and checker exit zero; it
does not qualify application behavior, and the original prelaunch checker exit
two remains preserved. Next: resolve the failed mandatory qualification's
evidence-supported disposition before any new execution or supported fix is
proposed. The clean owner checkout/private environment remain retained with no
execution running. Evidence: `build/pr340-test-mechanics-full-20261022` and the
prior `build/opencode-lease-clock-origin-20261022/qualification-reassessment.md`.
No test, internal concurrency, mandatory check or time limit is weakened; this
roadmap amendment authorizes no application execution, diagnostics or CI edits.

PR302's accepted result and evidence are recorded in
[OpenCode disposal reliability](../../.agent-workflow/tasks/opencode-disposal-reliability.md).
Its package, full Python and isolated native results supersede the pending
first-slice verification notes below. They do not close the remaining findings.
The V2 activation foundation is already merged in
[PR292](https://github.com/rore/Pallium/pull/292); its happy-path and isolated
version-specific witnesses are distinct from this feature's reliability closure.

## In Scope

- The V2 adapter, relevant shared helpers and their actual backend callers.
- Correct assistant capture ownership and single-instance idempotence.
- Safe wake-anchor liveness without inventing native completion or duplicate work.
- Cancellation/draining and authority revalidation across awaited callbacks.
- Bounded optional work during ordinary turns, startup and disposal.
- Removing synchronous Git subprocess work from the OpenCode server event loop.
- Focused V1 compatibility verification when shared helpers change.
- Caller-surface E2E regressions for every confirmed finding and related boundary.
- Explicit supported-version/loading guidance and accurate qualification claims.
- Independent plan, implementation and final verification-adequacy reviews.

## Out of Scope

- Changes to the user's everyday OpenCode installation, source, binaries,
  updater, launcher, shortcuts, PATH, global configuration, credentials, data
  locations or databases.
- Starting, stopping, restarting or reloading installed applications,
  integrations, Pallium or Minimap services without exact-scope human approval.
- Promoting an experimental/pinned launcher or isolated profile into everyday use.
- Broad core rewrites, a second delivery ledger, a new scheduler/broker, arbitrary
  callback credentials, speculative runtime support or extra dependencies.
- Treating optional memory/history as a prerequisite for ordinary OpenCode work.
- Repeating unrelated Codex incident work or deploying PR297 as a complete fix.

## Findings and Reproduction Evidence

Line references below are for the reviewed installed revision. Re-resolve them
against each implementation revision; preserve the reproduction contract.

### OC-1 — Delivered wake anchor can block automatic delivery indefinitely (P2)

**Location:** `integrations/opencode/.opencode/plugins/pallium-v2.mjs:72-78,91`;
`storage/sqlite_relay.py:379-389`.

**Trigger:** an admitted wake is ACKed, but its exact native terminal record
cannot be correlated. Compaction can remove the admitted input; a newer natural
user input before idle can also make `terminalAfter()` reject that idle.

**Current behavior:** the plugin correctly avoids guessing completion. However,
the backend only retires the anchor within the `wake.terminal` branch. A
delivered but nonterminal anchor remains selected; subsequent automatic wakes
cannot advance. A manual natural-turn fallback can retrieve the backlog without
repairing automatic activation.

**Evidence:** independent in-memory SQLite reproduction: enroll; send W; poll;
admit; claim context; ACK W; send X; poll 20 times at ten-second increments.
All polls over 200 seconds retain delivered W with terminal=false and never
select X. A newer natural turn receives X; the following poll still retains W.
This proves the backend state behavior, not a live-host incident.

**Required outcome:** distinguish safe activation-anchor retirement from proof
of downstream task completion. Recover subsequent automatic delivery after a
verified supersession/lifecycle boundary while retaining exact scope, owner,
generation, native-input and claim/ACK fences. Missing history, bare idle,
elapsed time or a successful ACK alone must not authorize guessed completion,
blind new IDs or repeated execution of the original payload.

**Regression:** ACKed/unclaimed/claimed original variants; compaction and explicit
newer user input; original plus backlog longer than two; application/plugin/
Pallium restart; delivery expiry; scope move; lost readback; later natural fallback
followed by another automatic wake. Assert original receipt count, selected
native IDs, model-bound payloads and delivery/readback state.

### OC-2 — In-flight callback attaches and ACKs after disposal finishes (P2)

**Location:** `integrations/opencode/.opencode/plugins/pallium-v2.mjs:175-233`,
especially the awaited turn at 201 and attachment/ACK at 223-225.

**Trigger:** pause a natural-context Relay response, complete plugin disposal,
then let the response arrive.

**Evidence:** an isolated mock reproduction awaited disposal and then released
the response. The old callback appended Relay content to the user message and
invoked ACK afterward. An entry-time `disposed` check does not fence resumed
asynchronous work. This was not reproduced against the user's running app.

**Required outcome:** disposal/reload must cancel or drain in-flight work before
reporting completion. Retired callbacks cannot attach, ACK, enroll, close,
ingest or mutate successor state after disposal completes. Revalidate native
location/session and current ownership where an await can cross a move, delete
or reload. Retain uncertainty and normal lease recovery when cancellation occurs
after admission/claim; do not ACK an unattached payload or interrupt newer work.

**Regression:** dispose before request, during headers/body, after claim but
before attachment, after attachment but before ACK, and during native submission/
wait. Cover changed directory, deleted session, successor owner, repeated
dispose and cancellation/response races. Observe state after disposal completes,
not only a successful return from the cleanup function.

### OC-3 — Concurrent assistant callbacks duplicate History writes (P2)

**Location:** `integrations/opencode/.opencode/plugins/pallium-v2.mjs:123-139`;
the existing V1 reservation-before-POST pattern is in `pallium.mjs:253-289`.

**Trigger:** overlapping completion/failed-execution and compaction callbacks
read the same assistant before either HTTP write completes.

**Evidence:** independent isolated mock reproductions emitted two `/items`
requests for one assistant ID. Each uses a newly generated `ocSourceId()`,
so the records have distinct source identities. `lastAssistant` updates only
after the awaited write and cannot exclude the second caller.

**Required outcome:** one successful capture for each intended native assistant
turn even with overlapping callbacks; retry remains possible after failed or
ambiguous capture under an explicitly reviewed idempotence contract. Reuse the
existing reservation pattern or native identity rather than a new capture
framework. PR297's location-ownership guard does not fix this race.

**Regression:** duplicate concurrent completion/compaction, delayed write,
precommit failure, committed response loss, repeated events, plugin reload,
tool-plus-text multi-step turn, identical text with different native IDs,
Unicode, empty/max/over-max content, and same-directory sibling sessions. Verify
stored source receipts and History expansion; search deduplication cannot prove
one underlying write.

### OC-4 — Optional requests stack delays on ordinary turns (P2)

**Disposition:** [PR #454](https://github.com/rore/Pallium/pull/454) shares
one six-second allowance across optional Relay and History HTTP. Seven
focused cases passed; the hung-request comparison measured 12,070 ms
before and 6,059 ms after. The [rollout evidence](https://github.com/rore/Pallium/pull/454#issuecomment-7349090601)
confirms the installed source and service checks. Agent hosts stayed
running, so that evidence does not establish their loaded plugin revision.

**Location:** `pallium-v2.mjs:160-166,201-205`;
`pallium-common.mjs:25,432-485`. V1 has the same aggregate-latency class.

**Trigger:** the local daemon accepts a connection but stalls rather than refusing
it immediately. Multiple awaited optional requests exhaust independent
six-second timers.

**Evidence:** actual production AbortSignal timers with mocked hung HTTP and an
isolated home measured V2 prompt 6,375 ms and prompt plus context 12,740 ms.
V1 ordinary prompt measured 12,761 ms. These are reproduction observations,
not CI timing thresholds. The request timer already covers response-body reads;
a missing body timeout was investigated and is not a finding.

**Required outcome:** ordinary user work remains fail-open under timeout,
partial/stalled body, 4xx/5xx and malformed response. The implementation plan
must name an aggregate optional-work deadline, its start/end surface, and
request/session/global bounds. Spending the budget on one request cannot start
another full timeout on the same turn. Preserve valid pending Relay and history
retry behavior; do not discard or ACK unseen messages to meet the budget.

**Regression:** connection refused, accepted-but-silent, partial headers/body,
invalid JSON, transient errors, budget exhaustion before each request, many
sessions and recovery after outage. Assert observable model dispatch proceeds
within the approved aggregate budget and payload/claim state remains correct.
Use controlled synchronization; avoid flaky wall-clock-only assertions.

### OC-5 — Shutdown waits serially for every registered session (P2)

**Location:** `pallium-v2.mjs:291-292`; detach calls at 63 and wakeRequest at 38-40.

**Trigger:** daemon hangs on detach while multiple sessions are registered.

**Evidence:** isolated two-session disposal measured 12,355 ms. Detach requests
started serially, and none of the three hook registrations was disposed during
either request. Registrations were disposed only after both six-second aborts.

**Required outcome:** local hooks/event streams/timers retire promptly; best-effort
remote detach cannot make shutdown take six seconds per session. Specify and
verify an overall cleanup bound, cancellation/drain ordering, and lease-expiry
fallback. Independent detaches may run together within a bounded operation;
do not add an unbounded retry/shutdown worker.

**Regression:** zero/one/many sessions, hung detach, mixed success/failure,
event-stream termination, active context/capture/wake work, owner-lease expiry,
successor enrollment and repeated disposal. Confirm no later callback and no
resurrection of retired state after cleanup reports completion.

### OC-6 — Synchronous Git subprocesses block the host event loop (P2 operational limitation)

**Location:** `pallium-common.mjs:32-61`, especially `execFileSync` at 46.

**Trigger:** scope/actor discovery runs Git inside the long-lived OpenCode
server. The three-second subprocess timeout is per call, not a whole-hook
deadline; repeated failed discovery can stack calls.

**Evidence:** a bounded isolated mock with synchronous Git failures delayed an
unrelated event-loop heartbeat. Source trace for an unpinned V1 turn includes
remote discovery twice and root discovery once; without an actor override,
actor discovery adds another call. This establishes host blocking and a
potential nine-to-twelve-second cumulative bound for that path, not a measured
live stall. V2 also uses the shared synchronous discovery helpers.

**Required outcome:** no synchronous Git subprocess on the OpenCode server
event loop. Avoid repeating discovery within a callback; preserve exact
repository/scope/actor derivation, explicit pins and fail-closed work-reference
rules. Use existing/native asynchronous mechanisms with explicit bounds.

**Regression:** slow/missing Git, non-repository directory, linked worktree,
missing remote, Unicode paths, cwd changes, dirty/untracked files, cancellation
and simultaneous sessions. Assert unrelated native API/event work remains
responsive while discovery is delayed. Preserve V1 compatibility and caller
identity; do not change the user's Git configuration.

The architect completed a bounded read-only current-main/OC-1 call-graph
investigation on 2026-11-16. Native asynchronous Git is sufficient; no dependency,
cache or process framework is needed. This is not an implementation plan or an
OC-1 gate. Resolve Git at existing async entry points, not by returning promises
from synchronous scope/proof guards. Preserve the final proof-to-action ordering,
original lifetime signals and authoritative pins after awaits. Actor resolution
can write pins, and disposal needs its already-known detach identity.
Preserve nonzero-exit versus spawn/timeout/cancellation semantics and bounded
output. Windows structural work-reference discovery already avoids Git; identity
and repository discovery still use it. Reuse V1/V2 caller fixtures, shared parity
and `tests/test_stable_actor_identity_e2e.py`; add delayed-Git responsiveness and
stale-continuation coverage when implementation is assigned. No code or execution
was performed by the investigation. OC-6 remains open behind the current fix.

### OC-7 — Existing cross-folder assistant ownership defect (PR297 dependency)

**Location:** `pallium-v2.mjs:123`. The installed adapter does not verify
`owned(id)` before assistant capture.

**Trigger/impact:** multiple active native locations can process the same
assistant callback and write duplicate or incorrectly scoped Pallium History
records. Earlier native negative-control evidence produced five records with
the guard removed.

**Existing correction:** [PR297](https://github.com/rore/Pallium/pull/297) adds
the ownership guard and merged as `178fea16e36946ffed68fb4bdd93da76056d5f73`
after qualification and independent review. Installed deployment remains separate
under the human's environment-protection directive.

**Required outcome:** reconcile and reuse that smallest guard without overlapping
ownership or claiming it fixes OC-3. Verify same-repository different folders,
different repositories, exact ownership lookup failure, moves, completion and
compaction through the native caller surface.

### OC-8 — Deletion-event authority concern requiring native qualification

**Location:** `pallium-v2.mjs:250-258`.

A mock `session.deleted` event without `location.directory` can reach
`/relay/sessions/close` and remove a foreign session's pin without recorded
ownership validation. The event-envelope's production reachability is unverified.

First establish the actual supported native event shape and subscription scope.
If reachable, require recorded ownership before destructive lifecycle actions
(getting a session after deletion may legitimately fail) and add native E2E.
If unreachable by contract, retain the native evidence and document why no
production defect is claimed. Do not silently promote this concern to a proven
bug or discard it without evidence.

### OC-9 — Relay tools stay unavailable after Pallium starts (urgent)

Stock OpenCode 2.4.3 attempted to connect during Pallium startup and received
HTTP 503 `service not initialized` from `/mcp`. After Pallium became ready,
two existing workspace locations still reported that failure, and the active
session had no callable Pallium tools. A connected log entry for another
location was insufficient to establish recovery.

An explicit reconnect for each affected location restored all 32 tools. A
current-session Relay address lookup then succeeded in the affected Pallium
session. This restored access without restarting either service.

The approved fix prevents the startup refusal while the MCP listener is
reachable. Stock OpenCode must keep its catalog through startup and call
Relay after initialization in the same location and session. No prompt,
manual reconnect, or host restart is needed for this journey. Existing cached
failures and attempts made before the listener opens are outside this fix.

An isolated stock 2.4.3 probe held an MCP fixture at the exact startup 503
until the location reported failure. After the fixture became available,
`ctx.mcp.reload()` left the failure in place and made no MCP request. A second
probe temporarily disabled only the failed `pallium` entry with a plugin
transform and disposed the transform. OpenCode performed one fresh
initialization and fetched `tools/list` in the same location. Independent
review held the adapter design on configuration and disposal races. The
native status exposes no definition or revision to bind the failed entry to
the current configuration, so the transform is not a release candidate.

The local Pallium fix uses its existing stateless catalog during startup and
refuses tool execution until the runtime is initialized. On stock OpenCode
2.4.3, the old production factory reproduced the startup 503. The fixed
factory let the same isolated location list the catalog during startup, then
an already-created session called Relay after initialization with one
handshake and exact session metadata. Independent result review gave GO.
[#456](https://github.com/rore/Pallium/pull/456) merged as `54c75d1b`.
The reconciled head passed the stock OpenCode 2.4.3 witness, Linux 3.12,
Windows smoke, and workflow checks. The Linux 3.13 run failed in the
unchanged Claude scope-move fixture before the test exercised wake
behavior. Installed at `116e8ffc`; service health and an unattended
post-restart stock OpenCode 2.4.6 Relay witness passed. Catalog access
during initialization was verified in the isolated startup witness.

The first [hosted run](https://github.com/rore/Pallium/actions/runs/47068134307)
passed Linux 3.13, Windows smoke, Redline, and Agent Workflow. Linux 3.12
failed the unchanged Codex retained-wake callback test after its claim
returned HTTP 200 but before the callback observed an ACK response
within one second. The test's error text attributes this to a held lock,
but the trace does not identify which part of ACK execution or response
cleanup was late. The exact node passed serially on both base and PR
head. The first full run remains failed. Requested one retry of the
failed Linux 3.12 job in that same run; the passing lanes were reused.
The [retry](https://github.com/rore/Pallium/actions/runs/47068134307/attempts/2)
failed at a different precondition: Hermes's unobserved-delivery test
`[scheduled]` received `503 relay_busy` on a setup turn, with 2,078 ms
in `session_connection`, 1,952 ms acquisition-and-cleanup thread CPU,
and no native SQLite error. This is a separate phase from the earlier
Codex callback failure. Preserve both attempts; no second retry requested.
The independently reviewed follow-up isolates only sender enrollment in
the host-boundary test. Both variants and a default helper caller passed
(3 tests); [fresh CI](https://github.com/rore/Pallium/actions/runs/47073446383)
is running on the new head.
The next Linux 3.12 result failed the valid-owner readback after a
wrong-owner request had correctly returned 409. The readback refused
before its transaction. The independently reviewed test-only follow-up
keeps the rejection native and audits only the readback writer. All
21 variants passed locally; [CI on `c8cfc8b1`](https://github.com/rore/Pallium/actions/runs/47081846797)
is running.

On `c8cfc8b1` combined with installed `main` at `979fa81d`, Windows smoke
failed the unchanged Codex SessionStart released-lock case. It emitted
the payload, but the test measured 2.029 s against its 2 s wall-clock
assertion and stopped before checking ACK custody. This does not identify
which part of the hook or in-process HTTP fixture ran long. The exact
case passed on both `979fa81d` and `c8cfc8b1`. Keep the timing assertion
and first failure. If both Linux lanes pass, retry only Windows smoke
in the existing run; otherwise inspect the Linux failures first.

The same run's [Linux 3.13 job](https://github.com/rore/Pallium/actions/runs/47081846797/job/144167636728)
failed the exact Codex claim after all four messages were queued. The
claim returned `503 relay_busy` before `BEGIN IMMEDIATE`: 1,933 ms in
`setup_pragma`, 1,923 ms acquisition-and-cleanup thread CPU, and no
native SQLite error. Both the test and its acquisition paths match the
installed base. The exact case passed locally on GitHub's merge
candidate `0b74aa4d` (1.89 s); the lane remains failed. This failure
hit the claim under test, so seed-only isolation does not address it.

The [Linux 3.12 job](https://github.com/rore/Pallium/actions/runs/47081846797/job/144167636764)
also failed, in the Codex committed-response-loss test. Its claim
returned `503 relay_busy` at `pre_attempt_deadline`, with 1,983 ms
acquisition-and-cleanup thread CPU, no recorded acquisition phase,
and no native SQLite error. The fixture never reached its intended
response loss after commit. Keep this distinct from the Linux 3.13
claim's measured setup phase. The exact case also passed locally on
`0b74aa4d` (1.84 s). Neither Linux lane qualified; no Windows-only retry
was dispatched.

Do not spend another full run on a fixture-only guess. The existing
bounded acquisition recorder can split the Linux 3.13 setup phase into
SQLAlchemy execute and driver-call spans, but its current selector does
not arm either failed node. Use the exact-claim case as the candidate
for one reviewed Linux target on a warranted hosted run. Keep its claim
deadline and ordering assertions native. A passing run without a refusal
does not explain the CPU cost.

Separately, the installed service's monitor saw connection failures
at 10:08 UTC. The supervisor logged two failed probes, then restarted
the unresponsive API and reported it ready at 10:09 UTC. Health, status,
and queue health then returned HTTP 200, with embeddings healthy. Slow
and refused OpenCode wake requests preceded the restart, including one
43 s completion. The role of request execution, scheduling, and storage
in the unresponsiveness is unknown. Preserve this as a separate
availability incident; #456 was not installed.

The installed log window around that restart records 14 OpenCode wake
refusals at `local_gate`, eight at `pre_attempt_deadline`, and one at
`late_begin`. The local-gate samples reported a writer in its transaction
eight times, in settlement five times, and unknown once. The 43 s value
includes scheduling and operation time; it does not measure a 43 s lock.
These observations do not explain the hosted Codex setup refusal.

All 13 identified gate holders were OpenCode polls. In the longest
observed sample, the poll had held the writer gate for at least 9,228 ms
and had only just entered settlement. Its completed candidate-execute
span accounted for at least 7,180 ms wall time and measured 15 ms of
thread CPU. The sample narrows the installed investigation to the
candidate-execute path while the writer gate is held. It does not
distinguish SQLite I/O, scheduling, or other waiting inside that span.

An immutable read of the paired backup selected an endpoint index and a
message primary-key lookup for the candidate SQL, with a temporary sort.
The largest endpoint history in the backup had 991 delivery rows. A
SELECT for its busiest scope found no eligible rows and took 0.5 ms.
This is an empty-result backup control, separate from the stalled live
transaction. The poll updates the owner expiry and session last-seen time
before `Session.execute()`, so the measured `candidate_execute` span can
also include SQLAlchemy's automatic flush of those writes. Distinguish
flush from SELECT execution before changing the query or indexes.

A disposable SQLite control confirmed the actual statement order within
`candidate_execute`: `UPDATE relay_opencode_wakes`, `UPDATE relay_sessions`,
then the candidate SELECT. The poll returned the exact queued delivery.
The live log's 7.18 s span cannot be assigned to the SELECT alone.

[#456 run 47085567833](https://github.com/rore/Pallium/actions/runs/47085567833)
on `42ec266c` armed the recorder on the exact Linux 3.13 claim. The claim
passed in 0.697 s, so there is no split refusal sample. Windows smoke
passed; both Linux lanes failed later in Claude tests. The exact-tree
local controls passed. The PR remains blocked on hosted qualification;
see its Work Record for the separate Claude failure stages.

[#456 run 47098695016](https://github.com/rore/Pallium/actions/runs/47098695016)
at `9edef026` passed Linux 3.12, Windows smoke and governance. The
exact tree passed 9,712 local tests and the stock 2.4.3 startup witness.
Linux 3.13 passed the armed claim and corrected Claude batch, then
failed a separate Codex unresolved-owner case before its native check:
`retry_target` returned `setup_deadline` in SQLite setup. The new test
control checks that this exact refusal changes neither delivery nor
custody before one subsequent native-timed recovery. No split timing
sample was captured for the new refusal.

[#456 run 47109548448](https://github.com/rore/Pallium/actions/runs/47109548448)
at `2d180e63` passed Linux 3.13 and Windows smoke. Linux 3.12 failed
in managed-expiry setup: a seed registration returned `503 relay_busy`
before message creation or cleaner execution. The exact test passed
locally. The reviewed fixture correction scopes just its two seed
registrations; all 32 managed-expiry tests passed. SQLite setup CPU
cost remains unexplained.

## Installed OpenCode wake after durable ACK

An installed stock OpenCode 2.4.3 session showed the wake marker and
then failed in `SessionModelRequest.prepare` at the plugin's exact
delivery check. The delivery trace recorded one claim and a durable ACK
76.504 s before the failure. It had no activation events. This is a live
witness of the post-ACK missing-delivery error, consistent with the
obsolete-input reproduction. It does not identify which turn claimed
the delivery or establish payload visibility, action, or first idle.

Keep the pre-model guard. The [plugin cancellation request](https://github.com/anomalyco/opencode/issues/56115)
and [ambiguous cancellation result](https://github.com/anomalyco/opencode/issues/56735)
remain open. OpenCode 2.4.4 is released, but the public plugin context
hook still documents no typed no-model result for an ordinary agent
step. The public inbox cancel endpoint still returns an untyped 204.
This is separate from #456's MCP startup handshake.

The existing two plugin/HTTP controls passed on `979fa81d`. They
preserve delivery custody when the ordinary turn wins and verify later
progress with controlled native events. They do not qualify stock-host
retirement of the promoted input.

A second installed witness on the same OpenCode 2.4.3 host reached
`delivered/1` and was acted on. The queued wake then failed in
`SessionModelRequest.prepare` 68.740 s after that ACK. The Relay trace
had no activation events. This pins the order: the action already
happened before the stale wake errored. Do not resend or treat the
error as a failed delivery.

The temporary two-session overlay reproduced this on installed
OpenCode 2.4.6. Relay durably acknowledged the exact delivery once.
About 48 seconds later, the host recorded one native wake for that
same delivery; its first idle failed with the missing-delivery error.
The delivery stayed `delivered/1`. This is the existing post-ACK
failure class. Include it in the permanent wake fix.

After #466, #468, and the dashboard rollout, the same error recurred
on stock OpenCode 2.4.6 with installed Pallium `cb26876e`. An ordinary
turn was active when Relay ACKed the delivery (`delivered/1`). One
native wake input for that exact delivery appeared 79.676 s after the
ACK, and its first idle failed with the missing-delivery error. The
live trace does not establish when Pallium authorized submission.
#466 skips an already-ACKed wake only before its first authorization;
#468 changes what triggers a wake. Neither fences a previously
authorized input at stock native admission. Keep this incident open
and do not resend the settled delivery.

A separate stock reproduction lost the first grant response before
the plugin called OpenCode. An ordinary turn ACKed the message. The
retry then submitted the exact native input, and its first idle failed.
[#472](https://github.com/rore/Pallium/pull/472) merged as `296ddd51`.
Relay checks the ACK and authorizes or skips the retry in one SQLite
transaction. The plugin provides proof only for an exact wake it
never submitted. On stock OpenCode 2.4.4, this prevented the redundant
model call and failed turn. The next addressed delivery ACKed once
and reached its first successful idle without a nudge. The test also
confirmed that a submitted wake keeps custody on retry. The live
trace does not establish whether it followed the reproduced sequence.
Installed at `36b2c520` after verifying the paired SQLite backup.
The supported restart wrapper stopped on surviving old processes on the
first attempt and completed on retry. All three health checks passed.
After refreshing the installed Pallium plugin in stock OpenCode 2.4.6,
an exact normal Relay send woke the intended idle session. It produced
one native input, one durable ACK, the expected reply, and a successful
first idle without user input. The lost-grant fault itself was tested
only in isolation.

A separate user screenshot shows an OpenCode wake marker followed by
a response saying no Relay body or delivery ID was visible. This
establishes the visible symptom only. There is no exact ID for this
wake, so it cannot be matched to a claim, ACK, or the two post-ACK
errors above. Keep the report open without replaying any delivery.
A later report described the same bare marker while self-address and
read-only status still worked. It likewise supplied no exact delivery
or native input ID. Keep it with the uncorrelated bare-wake reports.

After the `36b2c520` rollout, an installed stock OpenCode 2.4.6 turn
showed the bare marker and produced a model response without visible
Relay content. Native history identifies an exact wake whose delivery
was already `delivered/1` about 87 seconds before the input appeared.
The turn reached `succeeded`. A separate rollout witness reply arrived
on the next ordinary turn; it was a different delivery. This ties the
bare-marker symptom to a stale wake in this case, but does not identify
the grant timing, the loaded plugin revision for that turn, or the
context path that let the marker reach the model.

Read-only follow-up found the exact wake still granted and nonterminal
under the pre-refresh owner. The replacement could not enroll while that
binding was unsettled; later mail arrived on ordinary turns.
[#474](https://github.com/rore/Pallium/pull/474) reproduced the reload
failure and uses proof of the exact native input and its first idle
before handing off custody. The installed candidate recovered the
stranded chat. Its next addressed delivery woke it, ACKed once, and
reached its first successful idle without a nudge. #474 merged and was
installed at `48dfc6d8`. Both SQLite backups verified, all three health
checks passed, and a fresh stock OpenCode 2.4.6 witness delivered once
and reached its first successful idle after the plugin refresh.
The obsolete queued marker still needs separate proof that it can be
cancelled before admission; lease expiry and a same-ID retry do not prove
native settlement.

On stock OpenCode 2.4.6, another idle chat missed a wake and picked up
the message on an ordinary turn about ten minutes later. Its current
owner was still renewing an older, acknowledged wake marked admitted
but nonterminal. That wake predates the `issued` column. Its exact
native input exists and is no longer queued, but its terminal has not
been correlated. The existing same-owner history check accepts only
2.4.3 and reads at most the latest 200 messages; the older input is
outside that page. This is separate from #474's reload handoff.
[#477](https://github.com/rore/Pallium/pull/477) merged as `bdb5a59e`.
The fix proves that the exact old input drained without walking
history. The isolated stock 2.4.6 witness used a plugin-context
fixture to exercise that path and proved the next unattended wake.
The installed host then reported 2.5.0. [#478](https://github.com/rore/Pallium/pull/478)
qualified that release in isolation and proposed adding it to both measured-host sets.
At `320e75ec`, independent review, workflow and Windows smoke passed.
The Linux jobs failed in the Hermes host-state test and in the first
Claude registration of the pending-candidate test. Neither exercised the
OpenCode change. The installed host moved to 2.5.1. #482 now carries
#477 and the qualified 2.5.1 in-page recovery; #478 was closed without
merging after that rollout. Keep its branch and stock 2.5.0 evidence if
support for that release is needed again. #482 adds neither the 2.5.0
allowlist entries nor outside-page recovery on 2.5.1.

CI evidence, 2026-12-12: of the latest 100 pull-request runs of `ci.yml`
sampled across the repository, 47 were cancelled, 47 failed and six
passed. In [#479](https://github.com/rore/Pallium/pull/479), 10 of 37
runs followed only Work Record changes since the previous run. Six
failed and four were cancelled. Batch updates and check the record
locally before pushing. These counts measure churn, not wake failures.

A later report from stock OpenCode 2.5.1 on Windows found a pending
delivery with zero attempts and no activation events. An ordinary turn
about five minutes later acknowledged the original delivery once. The
recipient was absent from the native active-session list when checked;
its readiness and enrollment at send time are unknown. The trace records
observed native admission, so its absence cannot distinguish an unloaded
target, missed enrollment, or a submission that never reached admission.
This report does not establish the mixed-enrollment bug or the older
history-anchor condition. A disposable 2.5.1 check must verify one loaded,
idle, enrolled recipient before sending, then observe the exact delivery
through native admission, hook ACK and first successful idle. Use ordinary
pickup as the fallback control.

A separate 2.5.1 incident now confirms a live custody stall. The
installed service at `48dfc6d8` kept renewing an older wake that Relay
had already ACKed. The exact native input was present in the newest
200-message page. Its first following idle was `succeeded` with no
intervening user input, before the next reply was queued. Relay still
marked the old wake nonterminal (`issued=1`, `admitted=1`) and the
reply remained pending with zero attempts and no new admission. This
rules out missing enrollment for that incident. The installed history
proof excludes 2.5.1, as does #478. The in-page proof needs its own
stock 2.5.1 qualification and installed recovery witness; keep the
outside-page proof closed unless qualified separately. Preserve the
original queued reply and old wake custody.

After one operator-authorized ordinary turn, the original reply was
ACKed once. That recovered the message, not unattended wake. A later
read-only check on the same host found that native history still
contained the exact input and its successful idle, while the effective
context omitted the input and retained the matching typed idle. This
matches the in-page history fallback's evidence shape. Qualify 2.5.1
in a separate in-page-only slice from #477, preserving #478's 2.5.0
evidence. Same-owner qualification does not establish recovery after a
plugin reload: successor enrollment can stop on the old issued wake
before the history fallback runs. Prove that transition separately
before claiming an installed fix.

Production priority: qualify the in-page 2.5.1 path first. Dev2 owns
implementation; the architect owns independent triage. The architect
confirmed that a second chat with pending replies was still running
its admitted wake, without a following idle. That queue is distinct
from the first chat's proven stale custody. Four or five concurrent
chats is the reported setting, not a reproduced cause.

An update loads a new owner. With the old issued wake absent from
effective context, the new owner cannot pass the existing
context-only enrollment proof, so the version allowlist alone
cannot recover the installed stall. The owner approved work on
production recovery. Reuse the bounded exact in-page proof only
after the specific custody refusal, and pass the result through the
existing proof-bearing enrollment and its lease and binding checks.
Verify this on a disposable stock host before rollout. On the
installed host, verify that the candidate is loaded, the exact old
anchor settles without replay, and the next exact delivery gets one
native input, one durable ACK, and a first successful idle unattended.

Production recovery also requires reconciling the pre-rollout backlog
and all unresolved wake anchors in the affected chats. A read-only
inventory found two idle chats matching the in-page proof, one chat
still running, and one whose terminal followed an intervening user
input. The last case is outside the strict proof. Preserve exact IDs
privately, refresh the inventory just before rollout, and check each
original delivery and native anchor after it. Record ordinary pickup
separately from unattended recovery. An empty queue, expiry, or ACK
alone cannot close an unresolved anchor. Keep the incident open for
any item still blocked and record what proof is missing.

[PR #482](https://github.com/rore/Pallium/pull/482) carries the reviewed
2.5.1 same-owner and reload fixes. The stock reload tests recovered
both admitted and admission-lost wakes with a controlled context
omission. After a verified paired backup and restart, both original
held wakes cleared on the installed host. One chat needed an ordinary
turn to trigger enrollment. A subsequent fresh delivery to that exact
idle chat produced one native input, one durable ACK, the expected
reply and its first successful idle without a nudge. The two later
queued wakes each reached one native input, one ACK and their first
successful idle. A subsequent project inventory found no unexpired
pending or claimed OpenCode deliveries and no unresolved wake
anchors. Keep the earlier post-ACK continuation failures separate.
#482 merged at `761c742a`. The final head passed Linux 3.13,
Windows smoke, Redline and Agent Workflow. Linux 3.12 stopped on a
Relay setup deadline in an unchanged Claude test; the prior head
passed that lane with identical production code. The failed aggregate
check remains recorded in the PR. Both clean checkouts now match
`main`, with the same plugin as the installed witness. The final
restart passed all three health checks after a verified paired backup.
A fresh stock 2.5.1 delivery again woke the intended idle chat
unattended, with one native input, one durable ACK, the expected
reply and its first successful idle. The final project inventory
found no pending deliveries or unresolved OpenCode wakes.

On installed stock 2.5.1, a separate wake was ACKed once, ran an
assistant step, then reached its first native idle `failed` with the
wake context lookup error about 12 seconds after ACK. Its generation
no longer held the endpoint when checked. This is a post-ACK turn
failure. The exact context HTTP outcome and cause are unknown;
neither the enrollment fix nor the history settlement fix proves
continuation. Record it with the post-ACK incident and do not replay
the original delivery.

A second 2.5.1 wake also ended at its first failed idle after one
tool call and a durable ACK. A different request encountered a
connection reset and refusal during that interval. This corroborates
listener disruption but does not identify the wake's response or
prove that the plugin had locally confirmed ACK and admission.
The next isolated check should hold admission, observe the real ACK
and local confirmation, then drive the same wake context request
through connection refusal, startup `503`, and exact same-attempt
restoration. Reuse the real-HTTP stock provider fixture and observe
the first idle and provider continuation. This tests a concrete gap
in the narrow #460 retry path without assigning either live failure
that cause.

The isolated stock 2.5.1 run reproduced a narrower retry gap on
`07b87a18`. With the admission report held, the exact wake ACKed once
and ran a tool. Its continuation retried after real connection refusal
but stopped on the service's typed startup 503. Its first idle failed.
A test-side repeat against the ready service restored the same attempt
without a claim token. That control establishes availability, not
plugin recovery. The observed error differs from the installed reports;
their cause is still unknown.

Qualify the existing exact startup-error predicate in the pending-ACK
retry path, including when startup 503 is the first result. Preserve the
current deadline and binding checks; require exact same-attempt restoration
without reenrollment or replay. Test generic and malformed refusals, then
verify provider continuation and the first successful idle on stock
2.5.1. This is separate from outside-page custody and mixed enrollment.

A later screenshot included the exact delivery ID. On stock 2.4.4
before the stagger hotfix restart, the native wake started at
17:18:37.133 UTC and Relay recorded `delivered/1` at 17:18:38.626.
The assistant ran tools within that wake. The API exited at
17:18:57.029; 527 ms later the first native idle was `failed` with
“wake context lookup did not return a usable result.” A replacement
API process started at 17:18:58.457. Ordinary input preceded the next
successful idle, so this is not unattended recovery. The timing ties
the failure to the API exit window, but no exact HTTP response was
captured. This is a continuation failure after an admitted wake and
ACK, distinct from an obsolete wake's missing-delivery response.
Keep custody and the pre-model guard. Reproduce the exact continuation
through an API outage on stock 2.4.4 before changing the recovery rule.
The owner directed production recovery first and a proper PR afterward.
Carry the exact fix, stock regression and independent review into a
separate PR against `main`. The architect accepted the review role.
The OpenCode developer accepted the fix and its separate PR on December 3.
First, run one failing stock 2.4.4 reproduction after a durable ACK
using the existing real-HTTP/native harness. Verify the test-owned
listener, disposable database pair and isolated profile before launch.
Record the context request during transport loss and the first native
idle. Record whether the plugin received the ACK response as well as
whether SQLite committed it. Those are separate: the existing
continuation rule checks local confirmation and the same wake binding.
The native test must observe the lookup in the outage window; swapping
two ready app instances does not exercise it. Review that evidence
before changing recovery code.

The staged Windows x64 OpenCode 2.4.4 archive matches the official
release SHA-256 (`17b89085…a7ffa2d`), and the extracted executable
matches the archive entry (`09325dec…c11db824`). The existing wake
harness inherits Windows application-data paths. Before launch, use
the allowlisted child environment and resolved-path checks from
`tests/test_opencode_mcp_native_e2e.py`. The native run still needs to
identify the launched executable and record the outage and first idle.

The existing real-HTTP control already recovers a short transport loss
with confirmed custody. The stock run may pass that case. If it does,
retain the pass as a control and check whether native admission and ACK
confirmation were both present at the failing lookup. The ACK client
uses a 500 ms timeout and only records local confirmation after parsing
a successful exact response. Durable delivery alone cannot establish
that response arrived. Keep any lost-ACK-response control separate and
leave the current guard in place until an exact failing case is shown.

The first isolated stock 2.4.4 run reproduced a failed native idle in
46.55 s on unchanged `979fa81d`. The source, log and capture hashes
match the run receipt. With the admission report held at the test
listener, the original wake attached before its sole ACK, reached
`delivered/1`, and made one provider call with the payload. The next
lookup for the same delivery and native input got `ECONNRESET`. The
first idle failed and no second provider call carried the payload.
The ACK observer captured dispatch, not response consumption. Accept
this as a controlled reproduction of the admission-held failure,
not attribution of the installed incident. The architect will review
the narrow fix plan. Observe the exact ACK response in the next
necessary stock run; do not rerun just to amend this receipt.

The narrow plan is to let a locally ACK-confirmed wake retry its exact
context lookup within the existing deadline while its admission report
is pending. A retry must restore the same binding and attempt from a
durable delivered row. Pending admission must not authorize enrollment.
The architect cleared the narrow plan. Only a non-aborted fetch
rejection enters this pending-admission path; an unreadable response,
cancellation or request that never started does not qualify. The
implementation is in the isolated checkout. Stock 2.4.4 passed in
19.54 s on the exact reviewed files. The plugin consumed the valid
HTTP 200 ACK body with a non-aborted signal. After `ECONNRESET`, the
same attempt restored while admission was still held. Both provider
steps carried one payload copy, the assistant finished on the original
input, first idle succeeded, and the delivery remained `delivered/1`.
The child exited and the isolated database and host paths were verified.
64 focused V2 and five shared HTTP/ACK checks passed. The architect
cleared the result. [#460](https://github.com/rore/Pallium/pull/460) is
open at `611120ed`. Its first
[hosted run](https://github.com/rore/Pallium/actions/runs/47385730114)
failed. Both Linux jobs found that the native fixture added a
`nonlocal` to the HTTP handler that the existing CI oracle compiles
standalone. A test-only correction moved the fault callback out of
the extracted handler and set `post_ack=False` in the existing oracle.
The exact failing CI test passed in 0.52 s in an isolated checkout.
Both production plugin blobs match the reviewed candidate. The patch is
integrated in local #460 commit `ff220a50`; both fixture blobs match
the passing run. Local Redline and import boundaries found no blocking
issues. The workflow check reports only the original commit-order
advisory. The remote head stays at `611120ed` until the shared blockers
are addressed. Windows smoke
failed before the Codex assertions: FastAPI 0.165.1 called an incompatible
`get_logger` signature with OpenTelemetry API 1.46.0. Both Linux jobs
resolved 1.45.3 before PyPI published 1.46.0 at 17:20:17 UTC. Windows
resolved after publication. The architect checked the upstream API
signature. A separately reviewed CI change pins 1.45.3 for the six
unlocked application installs. The exact pair passed `pip check` and
a telemetry-enabled HTTP request on isolated Windows. The hosted
retained-wake node passed in the first automatic run of
[#461](https://github.com/rore/Pallium/pull/461) at `df5b2297`.
[Windows smoke](https://github.com/rore/Pallium/actions/runs/47397465334/job/145266794591)
resolved FastAPI 0.165.1 and OpenTelemetry API 1.45.3.
`session_start-released` completed setup, call and teardown; all nine
serial tests passed. The remaining Windows tests reported 896 passed
and seven skipped. Both Linux jobs failed. The
[full run](https://github.com/rore/Pallium/actions/runs/47397465334)
finished red and the PR remains open. Linux 3.12 saw only one of the two expected
setup writes in the Claude scope-race test, before the tested race.
Linux 3.13 could not initialize the Codex wake registry before the
idempotent send: `setup_pragma` took 1,812 ms, with 1,811 ms of
acquisition-and-cleanup thread CPU and no native SQLite error. Both
failures use unchanged code. The first logs and Linux test reports are
retained. No retry was dispatched.

Separate Codex failures confirm two more pre-transaction delays in
unchanged code. On Linux 3.12, the post-restart ordinary turn failed
after 1,676 ms in `session_connection` and left the recovery assertion
unmet. On Linux 3.13, send returned HTTP 200 but the wake reservation
did not exist: reserve expired after 1,629 ms in `setup_pragma`, with
1,536 ms acquisition-and-cleanup thread CPU and no native SQLite error.
Treat both as evidence for the shared acquisition investigation. Do not
attribute them to the OpenCode fix or rerun the same hosted tree.

The ownership-offer wake itself failed after one assistant tool step
on the installed hotfix. Relay still recorded `delivered/1`; the first
native idle failed at 17:39:22.124 UTC, 8.69 s after durable ACK, with
the same context-lookup error. There was no API exit in that interval.
The service logged concurrent OpenCode writer refusals, but no exact
request correlation. This shows the error also occurs while the API
process stays up. In the isolated stock test, record the exact context
response and the admission and confirmation state. Include a typed
busy refusal with the API still running alongside the outage case.

An independent installed witness also recorded `delivered/1` at
17:47:22.196 UTC, then one assistant entry and a failed first idle at
17:47:39.020 with the same lookup error for the exact delivery. The
native history and Relay readback agree. No HTTP result ties it to the
fixture's held admission or establishes the production cause.

On Dec 4, a further installed report named the same context lookup
error after a delivery that was claimed at 17:15:12.212 UTC and
ACKed at 17:15:13.467 UTC. Relay readback confirms `delivered/1` and
provided no activation events. Later publication success does not show
that the original wake finished. The exact HTTP outcome is unknown.

The same stock 2.4.4 server started at 17:12:17 UTC and watched the
stable installed plugin. It executed the error at line 1112: that
site is line 1102 on `979fa81d`, line 1112 on `9ddc42dd`, and line
1118 on the independent #460 head. The installed file matches the
reviewed #459 blob. Process start after installation, the source path,
and the executed line support #459 runtime attribution for this host.
Two further exact failures at 17:41:36 and 17:44:53 UTC followed
durable `delivered/1` by 17.174 s and 38.496 s, respectively. The
17:40–17:46 service log shows 56 busy OpenCode wake calls and no API
restart marker. No exact HTTP response or activation event ties either
failure to a busy call or to #460's transport-loss mechanism.
Two additional reports matched earlier stack errors at 17:29:17 and
17:41:56 UTC. Each delivery was already `delivered/1`, about 28 s and
38 s before the error. The traces contain no activation events or
exact failing HTTP result.

A separate field report found that later status reads by message ID
returned all three bodies. Some initial Code Mode calls only returned
a match flag. Keep a missing delivery distinct from a context result
without usable payload. Capture a payload-free failure category before
changing recovery behavior; a later status read cannot identify the
earlier response.

## Installed Relay outage during API recovery

Treat this active installed outage as the top priority. Recovery means
all three installed health/readiness checks pass and a real Relay read
succeeds. That establishes availability; closing the bug also requires
explaining or reproducing the stall and verifying a fix under the same
conditions.

On installed `979fa81d`, the API failed consecutive supervisor probes
and did not exit on the first two kill attempts. The sampled Relay log
shows OpenCode wake operations taking up to 84.5 s. Twenty-three sampled
operations returned `local_gate`; some recorded an OpenCode poll or
enrollment in settlement as the holder. This identifies observed
contention, not the initial cause of the service-wide stall.
The 83.4 s request recorded only 61 ms in PRAGMA setup and 95 ms in
`BEGIN IMMEDIATE`. The 84.5 s request expired before an acquisition
attempt. The route timer starts before it submits work to the runner,
so neither total establishes that SQLite held a lock for that long.
Keep worker admission, worker execution, and SQLite writer ownership
distinct when reproducing this failure.

The old API exited at 14:34 UTC. Two replacement attempts exceeded the
120 s startup verification budget. Direct local probes returned 503
and then connection refusals on all three health paths as the supervisor
began attempt three. This confirms a service outage independently of the
reported sender refusal; no exact sender response or delivery ID was
supplied. Kept the first log excerpt; no manual restart or replay.

During attempt two, the process observed listening completed embedding
initialization and entered vector index loading. The supervisor expired
the attempt without verified readiness. This does not identify what
delayed the first attempt or what caused the original running API to stall.

Attempt three also exhausted the startup window after reaching vector
index loading. The fourth attempt reached supervisor-verified readiness
at 14:41:53 UTC, 85.840 s after launch. It spent 17.212 s initializing
embeddings and 18.873 s loading the index. All three health endpoints
then returned HTTP 200 with full readiness and embeddings healthy, and
an exact current-session Relay address read succeeded. Keep the
running-service stall and startup critical path as separate investigations.

After recovery, sampled 10 s summaries still reported 279–396 slow
OpenCode wake operations, with a peak of 5.8 s and additional local-gate
refusals. A read-only snapshot found 140 live OpenCode owner leases,
four nonterminal delivery anchors, and 331 wake rows in total. The
2.5 s poll cadence implies about 56 requests per second at that live
owner count. Each poll takes the shared writer and refreshes the owner
expiry and session timestamp even with no candidate. This confirms
avoidable writer load. Earlier logs show roughly 45–53 slow completions
per second before throughput collapsed at about 14:17 UTC. The first
supervisor restart began at 14:20 UTC; two starts timed out, attempt
three recovered at 14:26:03 UTC, and the replacement stalled again.
Preserve this first cycle separately. The load predates the collapse
and continued after recovery; the instantaneous trigger is unproved.

The four-worker local full suite started at 14:17:12 UTC on the same
machine. Slow completions fell from 407 per 10 s to 253 at 14:17:32,
then 26 at 14:17:44 as latency rose. The suite remained active across
both recovery cycles and timed out around 14:42. This is a plausible
host-load trigger, not proof: the fourth API start became ready before
the suite ended, and writer contention persisted after it ended.
Keep heavy qualification off the installed host during the incident.
Use bounded disposable checks there and the required hosted lanes for
full qualification.

The first cycle includes a poll holding the writer for at least 8.184 s
in the transaction and another spending at least 5.271 s in binding.
Codex reconciliation also held the writer for at least 4.450 s in the
first cycle and 5.953 s in the second. On the installed database,
read-only `EXPLAIN` showed full scans of both binding join tables;
their planner statistics still described one row. An immutable backup
comparison (1,400 lookups per variant) put stale-plan p95 at 0.038 ms
and indexed p95 at 0.008 ms. Stale statistics add work to every poll,
but those timings cannot account for multi-second stalls on their own.
No live statistics or database were changed.

The task owner designated the architect's wake redesign as the top
priority. The redesign must reduce work that scales with idle sessions
and preserve exact ownership, ordinary pull, and unattended stock
OpenCode wake through first successful idle. The separate vector
startup isolation has its own owner.

The architect accepted design ownership in the existing wake-first
roadmap item for OpenCode V2, Hermes, Claude recovery, and Codex. The
handoff must distinguish saved/pull from activation, identify exact
native authority and restart/disconnect behavior, and propose the
smallest stock-host release slice. The review does not authorize
runtime changes. No competing poll implementation is assigned.

The OpenCode developer compared aligned and staggered polling on `979fa81d`
through the real ASGI route and disposable SQLite. At 140 endpoints,
four cycles produced 560 calls and 560 writer entries in each case.
Staggering reduced route p95 from 1,641.92 ms to 28.01 ms. The exact
delivery and ownership assertions passed in both cases. This isolates
the burst effect. It does not reduce writer volume, reproduce the
installed outage, or qualify a native host change. The developer sent
the evidence to the architect and held overlapping implementation.
The separate stock 2.4.3 probe failed its plugin-activation assertion
before measuring session ownership. It supplies no native ownership
result. The developer accepted the stagger-only assignment while the
stock authority blocker holds the prototype. It remains containment;
the design must still remove recurring per-session writer work.

The installed service still refuses real work. In the Dec 3 17:02–17:12
UTC log window it recorded 162 busy OpenCode wake requests. Of these,
83 named a poll holding the writer in its transaction or settlement.
A separate Relay turn returned busy after 460 ms while a poll was
settling. These counts come from service logs, not delivery counts.
Keep poll containment urgent. This is distinct from #459's hosted
Codex refusal before SQLite began its transaction.

After the hotfix was copied to the installed checkout, a 17:45 UTC
service summary still recorded a 20,997 ms maximum OpenCode wake
request. A separate `/status` request exceeded its six-second caller
deadline and then returned 200 on retry; `/health` and queue health
returned 200. Running OpenCode plugin bytes are unverified, so this
is evidence of ongoing production pressure, not a comparison of
aligned and staggered scheduling.

The Dec 4 pressure sample recorded 178 busy OpenCode wake operations,
124 at `local_gate`, and a maximum request of 27.151 s. Holder records
named 69 polls and 42 enrollments; these are observations, not distinct
owners. One poll's candidate site measured 2,320 ms wall and 31 ms holder
CPU. A state-update site measured 5,066 ms wall and no sampled holder
CPU. Keep worker admission, writer ownership and off-CPU time separate.

Startup discovery enrolls recent Relay rows whose native session is
still present in the directory. It stops after a nonempty result until
discovery is invalidated. Each tracked endpoint then polls under
`BEGIN IMMEDIATE`, refreshing its 15 s owner lease and Relay recency.
This can keep historical directory sessions in the poll set across
restarts. Restricting enrollment to sessions that see a new event or
prompt would break wake for an existing idle session after restart.
The architect was asked to assess whether empty polls can bypass the
writer when an exact binding and adequate renewal margin are proven.
The architect found a contract change: a poll skipped at 2.5 s cannot
keep the owner live for a next poll delayed until 16 s. A successful
poll today renews the full 15 s lease and updates observed recency.
The scratch implementation at `c961a383` confirms those two values do
not change on a successful empty poll. Its binding and candidate
queries also lack a shared explicit read snapshot. Hold the branch
without a PR or load run; a throughput result cannot resolve the
lease and custody concerns.
Keep stock idle-session activation and same-owner custody in the
demand-driven design.

The amended scratch record at `2efcbced` adds a disposable 143-session
comparison. The unchanged path made 1,184 writer entries at 7.3 ms
hold p95; the read-path candidate made 349 at 9.8 ms. Neither reported
busy. A separate candidate run with a deliberately CPU-bound Python
thread reached 464 ms hold p95, 67 busy refusals and 159 lease losses.
This shows that CPU competition can stretch holds without a slow
SQLite write. Sequential HTTP polls consumed 8.2–8.4 ms CPU each; that
does not identify which work caused the installed stalls. The scratch
lease change remains held.

The owner corrected the HTTP CPU estimate: Starlette's test client
creates a loop and socket pair per request. Direct service and storage
measurements were 2.2 ms and 2.7 ms CPU at separate boundaries. The
injected CPU competitor still demonstrates one way holder wall time
can grow. It does not identify live CPU work or rule out I/O.

On Dec 6, installed `9ddc42dd` returned HTTP 200 on `/health` while
`/status` and queue health each timed out after four seconds. The
08:45–08:50 UTC log sample contained 132 busy OpenCode wake requests.
A later check returned HTTP 200 on all three paths, with `/status`
taking 2.056 s. This is intermittent availability, not recovery of
the unattended Relay journey. The task owner directed
the Claude developer to proceed with the emergency fix; the candidate
revision and one rollout operator still need confirmation. A fresh
main/Relay backup pair passed `quick_check`; all 12 configuration
hashes matched before any change.

The emergency branch starts at `1f01b1e3`, directly on installed
`9ddc42dd`. That commit carries the original scratch implementation
unchanged. The owner is revising it to read binding and candidates
in one SQLite snapshot. The current draft grants 22.5 s on a writer
renewal, then skips empty writes only while at least 15 s remain.
That avoids the shortened lease on a successful read, but delays
replacement ownership after a crash by up to 7.5 s and leaves Relay
recency unchanged on a successful empty poll. The previous test
and load receipts do not cover these bytes. Require exact revised
lease and custody evidence, and a decision on that changed behavior,
before switching the installed checkout. A new health sample returned
200 on all three paths in 81–443 ms while busy wake calls continued.

Independent in-process HTTP checks froze the revised storage blob
`eab4e84b`. Four existing cases passed: read threshold, exact ACK
restore, detach, and move. The existing owner expiry test failed at
+16 s: activation still reported `busy_queue` instead of `passive`.
A separate check found rival enrollment refused at +16 and +22.499 s
and accepted at +22.5 s. It rejected the old owner's poll and context,
preserved the exact anchor, and finished the original payload at
`delivered/1`. This confirms changed takeover timing and custody in
that isolated HTTP path. It does not prove first native idle or qualify
the candidate for production. The owner subsequently committed
`fed545f2` with the same runtime blob. Its Work Record reports 221
passes with the takeover test moved from +16 s to +23 s and one
related expiry fixture shifted. Those results cover the proposed
longer lease; retain the independent failure under the current
expectation. The observed custody test does not resolve whether
a delayed read or writer admission can consume lease margin before
reply. Keep `fed545f2` uninstalled. The owner was asked to preserve
the existing 15 s takeover and public recency. A successful poll that
extends either stored value still requires a write under the current
contract. If idle write elision cannot preserve it, measure and reduce
the existing per-poll work instead. Keep the +16 s regression intact
and verify the replacement owner can finish the original delivery.
Production remains on `9ddc42dd`; a later sampled busy request took
2.277 s at `local_gate`.

Later on Dec 6, `/status` again timed out and the logs showed wake
and ACK refusals. The manager used the installed restart wrapper on
the unchanged `9ddc42dd` checkout. The supervisor reached readiness
on its first attempt in 52.885 s. Independent `/health`, `/status`
and queue health checks returned 200 with embeddings healthy. A real
Relay read succeeded, all 12 sampled delivery records were unchanged,
and all 12 configuration hashes still matched. This restores measured
availability; the unattended first-idle witness remains open.

The first post-restart sample still contained busy wake requests even
though all three readiness endpoints returned HTTP 200. One new
ordinary Relay message advanced from `pending/0` to `delivered/1`.
The recipient replied that it was picked up on an ordinary user turn.
This proves normal pickup, durable ACK and return routing. It does not
qualify unattended wake.

The architect correlated an actual ACK refusal at 14:48:13 UTC
with an OpenCode poll settling the shared writer. The ACK attempt
took 579 ms; the same claim was acknowledged about five seconds
later. From 14:51:25 through 14:57:45 UTC the log recorded 25 refused
OpenCode wake operations, 20 at `local_gate`; 19 of those named
another poll as holder. This confirms a cross-request failure
mechanism after restart as well as before it. It does not identify
why the longest individual transactions stalled.

Use the original Relay message on an ordinary turn for an urgent
blocked handoff. Require the recipient's reply before treating it
as accepted. Do not resend an uncertain delivery. The owner
retracted `fed545f2` as an incident fix. The permanent first slice
removes quiet OpenCode V2 mail checks from the writer while preserving
exact authority, claim and ACK. It still needs a supported stock
continuing-owner boundary; see
[the demand-driven design](add-wake-first-relay-delivery.md#permanent-fix-demand-driven-wakes).

The user authorized temporary passive OpenCode delivery. Local
`75bdcf9a` refuses `poll` before worker admission, including proof
polls. It preserves ordinary Relay and does not reload OpenCode.
The isolated HTTP test proved writer exclusion and exact ordinary
`delivered/1`. The installed wrapper reached readiness on attempt
one, with healthy embeddings and all three HTTP checks at 200.
Both fresh database copies passed `quick_check`; all 12 sampled
deliveries and configuration hashes matched after restart. A real
Relay read succeeded. The first 29 seconds showed no OpenCode wake
or ACK busy events. Confirm sustained availability and a normal
handoff on the installed pause. Revert to `9ddc42dd` through the
same wrapper only when safe; the permanent stock wake fix is open.

A Dec 7 Relay report confirms the passive behavior in both
directions: messages stayed unclaimed until an ordinary turn in the
intended recipient. A finished result waited for the manager's next
human turn. Pickup used the original delivery; no payload loss was
established. Show `next_natural_turn` as a manual fallback until
unattended delivery is restored, including for replies.

A Dec 17 Windows report confirms this fallback for two replies to the same
existing OpenCode chat. They waited about four and two minutes, then the
recipient's next ordinary turn picked up both originals and ACKed each once
within about 2.5 seconds. Both routes reported `hook_only` / `passive` with
`next_natural_turn`; neither trace recorded an activation attempt. This is
evidence of passive delivery, not of a failed active wake. The current
projection qualifies OpenCode only with a live owner or unexpired owner lease
for the current scope generation on an active endpoint. The report does not
establish which prerequisite was missing at reply time. Correlate the next
occurrence with the exact recipient's enrollment and route at send or reply
time. When the route is passive, tell the sender to open the intended chat
and start a normal turn for urgent pickup of the original delivery.

The owner prioritized this as a production reliability investigation. The
architect was assigned to check both enrollment and actual reply notification.
Send and atomic reply share a post-commit hint for pending OpenCode endpoints;
the passive projection is separate and does not itself block that hint.
The reporting session correlated the times in its own scope: the sends were at 07:30:12
and 07:32:23 UTC, the ordinary turn claimed both at 07:34:16, and both
ACKed at 07:34:18. Target IDs were withheld. The service log from
07:25–07:45 UTC shows no supervisor, startup, or writer-busy event.
It records slow OpenCode operations but does not identify the affected
endpoint or enrollment result. The active enrollment at send time is
still unknown in that log.

The architect subsequently matched both replies to the same endpoint and
confirmed the cause. An earlier native wake finished successfully, but its
Relay custody was never marked terminal. By the time the owner was replaced
after restart, the old input was already outside the newest 200 native
messages. The expired owner had no replacement binding in the wake hub.
Plain successor enrollment refuses the still-issued wake, and the stock
2.5.1 successor proof only finds anchors inside that page. A post-commit
reply hint and the due-mail sweep cannot wake an endpoint with no owner
binding. This explains the passive route and ordinary pickup of both
originals. It does not establish why the original terminal update was
missed, or whether the plugin attempted enrollment during the send window.
The mixed-enrollment retry repair is independent.

Qualify this case on disposable stock 2.5.1: prove that exact GET returns
only delivered native history, then reproduce an issued, admitted hold
outside the page across owner replacement. Use a healthy sibling waiter
and an actual atomic reply. Compare the existing in-page recovery and
successful re-enrollment after a transient refusal. Review the smallest
safe extension of #477's bounded outside-page proof to #482's successor
path. A later corroborated idle can establish drain only; it cannot prove
the old input's own first idle succeeded. Verify the fresh original reply
with one native input, ACK once, and its own first successful idle. Hold
on changed binding or proof, live rival owner, queued or reverted input,
or incomplete native history. Keep live custody and payloads intact.

The architect owns investigation and technical review. Dev2 accepted
implementation and tests on `fix/opencode-251-outside-page`, tracked in
`.agent-workflow/tasks/opencode-251-outside-page.md`. The developer is
reusing the architect's disposable reproduction. The task owner approved
the independently reviewed custody plan. The outside-page fix takes
priority through verification; keep mixed enrollment separate.

While approval was pending, Dev2 resumed the separate mixed-enrollment
candidate and addressed the missing one-shot repair when the inner
ownership lookup transiently fails. The existing Work Record is
`.agent-workflow/tasks/opencode-missed-enrollment.md` on
`fix/opencode-missed-enrollment`.

The disposable stock 2.5.1 baseline confirmed the failure. Exact native GET
returned 404 for missing, queued, and reverted-away input. It returned the
same delivered input after compaction hid it from context. Repeated full
newest-page reads matched, and a later typed idle was also in native
context. In the incident fixture, the old wake ACKed and reached its own
successful idle, but its terminal update was refused. After owner
replacement, enrollment returned the exact custody refusal. An atomic
reply to the held chat stayed pending with zero claims. A sibling enrolled
under the same replacement and received its own atomic reply, with one
native input, one ACK, and first successful idle. This isolates custody
from a broken reply path or a dead listener. The baseline is complete;
reuse it for the reviewed plan. No production state changed.

### Dec 17 follow-up: stock 2.6.1 in-page custody

Two idle Windows OpenCode chats each missed two unattended wakes. The
originals stayed unclaimed and then ACKed once on ordinary turns. The
architect matched both chats to distinct expired owners with issued,
admitted, nonterminal custody. The current stock 2.6.1 host returned
each old input and its first successful idle within the newest 200
messages; effective context corroborated the idle and omitted the old
input. Why the terminal updates were missed is still unknown.

Installation preflight confirmed stock 2.6.1. The installed revision and
[#484](https://github.com/rore/Pallium/pull/484) both exclude it from
in-page recovery, so installing #484 alone would leave these holds in
place. The rollout was paused before changing the installation. Qualify
the existing same-owner and replacement in-page proof on disposable
stock 2.6.1. Preserve the separate outside-page version guard. Require
recovery of the exact held input without replay, then one fresh reply
through the intended chat, durable ACK, and its first successful idle.
Treat notification retry and the 2.5.1 outside-page fix separately.

The owner's real-HTTP reproduction did not reproduce the production
stall. At 143 simulated pollers, writer hold p95 was 9 ms on empty
data, 10.5 ms on an isolated production-size copy with managed expiry,
and 10.9 ms with added ONNX work. Live holds had reached 177–464 ms.
These results do not support deploying the longer-lease idle-poll
candidate as the emergency fix. Keep it isolated. Investigate what
differs in the running service. A post-restart log sample included
207 slow activation projections (maximum 716 ms) and 17 busy OpenCode
wake completions. These are operation counts, not delivery counts or
proof that projection caused the refusals. The architect was asked
to distinguish runner wait from projection work using existing evidence
before proposing a bounded follow-up. Keep unmanaged-expiry cost separate
from this managed installation.

ONNX startup contacted the model hub before Relay was ready, including
on repeated starts. The provider asks the hub downloader for both assets
without a cache-only probe. Embedding initialization took 34.700 s and
69.804 s during the second and third failed attempts in the later cycle.
These are whole-provider timings, not measurements of network time.

The unchanged production factory reproduced the startup blockage in
isolation with real SQLite, MCP, and a persisted vector index. Holding
the load seam returned 503 for Relay, MCP initialization, and lexical
query. Releasing it let one exact Relay delivery reach `delivered/1`.
The locked and latest released uSearch bindings hold Python's
interpreter lock during native path/buffer load and view, so moving
the same call to a thread cannot guarantee Relay responsiveness.
The startup owner is checking a supported isolation path before
editing runtime code. Keep this separate from the poll redesign.

The manager cancelled the incomplete precautionary backup after
automatic recovery and a Relay read were verified. The restart wrapper
was not invoked. The last verified pair remains the recovery evidence.

A disposable WAL database reproduced backup starvation: a second
connection committed between each eight-page backup step, and the
original unpinned backup hit its 101-callback cap. Pinning a read
transaction before the same backup finished in 45 callbacks. The
copy passed `quick_check` and contained the exact 356 pinned rows
while the writer advanced to 400. This proves a bounded backup method
for concurrent writes on one database, not the cause of the earlier
live backup delay or a completed installed pair. For the next guarded
rollout, bound each backup's elapsed time and retain both validated
copies as one receipt before restart. No live database was touched.

The same control exercised `app.snapshot.create_snapshot` on a
disposable pair. The unchanged path hit the cap and left neither
staged files nor a manifest. Pinning the Relay read transaction
completed in 45 steps; both copies passed `quick_check`, and one
manifest identified the pair. Keep this fix separate from wake
selection. The pinned read must be bounded because a long reader can
delay WAL checkpointing.

## Done When

1. Every OC finding has a reviewed disposition: implemented and verified;
   independently proven non-reachable with retained native evidence; or explicitly
   accepted by the human with exact limitation and consequence. No silent deferral.
2. Each confirmed defect has a regression that fails on the relevant pre-fix
   revision and passes after the fix. Keep bug IDs in this planning document;
   test scenarios/fixtures remain anonymized and domain-generic.
3. Real caller-surface E2E covers the full lifecycle, Unicode, empty/max/over-max,
   errors/permissions/conflicts, idempotence, cross-state combinations, chains
   longer than two, restart/reload/compaction, concurrency and controlled outages.
   Unit mocks alone do not close native-host authority or lifecycle claims.
4. Independent clean-context plan review checks state/authority and simplicity
   before implementation; final result review checks all modified callers and the
   full acceptance matrix. A separate verification-adequacy pass actively looks
   for missing failure/race cases. Resolve every actionable finding.
5. Run the repository's whole-change test selector, affected lanes, required
   full non-slow suite and protected behavior contracts under Agent Workflow.
   Reuse reliable unchanged evidence; passing unrelated test counts are not
   evidence for these new regressions.
6. Qualify each claimed supported OpenCode version/surface in isolated native
   fixtures. Historical 2.0.22 and isolated/live 2.0.24 evidence must remain
   distinguished; do not claim arbitrary multiple-version compatibility.
7. Align the feature, umbrella, integration documentation and actual code.
   Keep source completion, merge, installed deployment and live qualification
   as distinct states.
8. No live environment mutation occurs without explaining exact changes/impact
   and obtaining explicit approval for that scope. Any approved deployment must
   preserve work/data/settings, include rollback and verify native launch/update
   behavior and the actual deployed version.

## Manager Coordination and Review Gates

- The Pallium manager accepted management and owns canonical queue/order,
  cross-task assignments, independent acceptance review and completion.
  @pal-dev1 accepted implementation ownership; no overlapping developers are
  assigned. The human-approved OC-2/OC-5 disposal slice completed independent
  technical and verification-adequacy review and merged in PR302. Final evidence
  records 96 package passes with seven Windows skips, 6,332 Python passes with
  45 skips and two expected failures, and isolated native 2.0.24/2.0.22 checks.
  These results supersede the earlier 93-test/source-only checkpoint; installed
  deployment is not established here. OC-1/4/6/8 remain open; OC-3 and OC-7 are
  qualified and merged in PR306 and PR297, with installed deployment separate.
- Authorize repository fixes and isolated tests under the user's request; use
  Agent Workflow before any implementation edits. Classify the actual combined
  change and trigger architecture/API/persistence review for any wake-authority
  or persisted transition change. This feature document is not an approved
  concrete implementation plan or a substitute for required review.
- Reuse merged PR297's ownership guard and reconcile relaydev's independent Codex CI/registration incident work.
  Do not create competing ownership fixes or restart the shared backend.
- Prefer one accountable implementation owner with bounded helpers where useful.
  Distinct reviewers must assess their actual scopes, and the lead must reconcile
  combined behavior rather than treating individual approvals as acceptance.
- Before implementation, record an acceptance matrix mapping each OC finding to
  the failing baseline, corrective contract, caller-surface E2E, supported native
  version/surface and reviewer. Include adjacent callers and failure boundaries.
- Before merge/result approval, reviewers assess the changed code AND whether
  verification could have missed the same failure classes as the prior review.
  Show unresolved limitations and exact deployment impact to the human.
- Status is active because authorized implementation has begun.
  Do not mark fixed merely because the feature, a patch, a test or a review exists.
- Canonical feature identity: `roadmap/features/fix-opencode-plugin-reliability.md`.
  The manager reviews the combined documentation before publication; temporary
  checkout and branch coordination stays in the private handoff.
- The first bounded slice, OC-2 plus OC-5, is merged; do not reimplement it.
  Reuse the merged OC-3/OC-7 slices and reviewed evidence in PR306/PR297 without duplicating
  their work. OC-1 safe anchor retirement needs its separate contract review;
  no guessed completion or ACK-only retirement. OC-4/OC-6 optional I/O and
  event-loop latency remain open, and OC-8 needs isolated native qualification.
  Remaining slice boundaries are proposed sequencing, not a fixed architecture.

## Notes and Evidence Baseline

Original commands and reviewer outputs are retained privately in the existing
review/PR evidence checkout under `build/opencode-plugin-review-20261007/`.
These ignored artifacts are not part of the public documentation commit. The
implementation owner holds custody; the manager has the exact checkout mapping
in the private handoff. Do not clean up or archive that checkout until the bundle
is copied to retained evidence and the manager verifies the handoff. Public
regressions must use anonymized fixtures, not private transcripts or host paths.

| Findings | Retained runnable command artifact |
|---|---|
| OC-1 | `build/opencode-plugin-review-20261007/wake-anchor.ps1` |
| OC-2, OC-3, OC-8 | `build/opencode-plugin-review-20261007/context-capture-deletion.ps1` |
| OC-3 independent confirmation | `build/opencode-plugin-review-20261007/capture-concurrency.ps1` |
| OC-4 V1 | `build/opencode-plugin-review-20261007/v1-request-latency.ps1` |
| OC-4 V2, OC-5 | `build/opencode-plugin-review-20261007/v2-latency-disposal.ps1` |
| OC-6 | `build/opencode-plugin-review-20261007/git-event-loop.ps1` |

The same directory contains `correctness-review.md`, `failure-review.md`,
`original-repro-outputs.json` and `manifest.json` with source-call provenance and
baseline `f31ac14186943cdc60ce10dbb37e26c42a3496bc`. Commands were recovered from
the original tool calls without execution. To replay, first review each retained
command and replace its baseline checkout/runtime paths with an isolated checkout
at that revision; then run `pwsh -NoProfile -File <artifact>` from that checkout.
The commands use in-memory SQLite or mocked HTTP with temporary profiles; they
are reproduction evidence, not a new test framework or native E2E qualification.

- Review date: 2026-10-07. Reviewers: `opencode_plugin_correctness_review` and
  `opencode_plugin_failure_review`; parent reconciled duplicate reports.
- Reviewed installed commit:
  `f31ac14186943cdc60ce10dbb37e26c42a3496bc`.
- Existing shipped checks during review: 68 package tests passed, 7 platform
  skips; 25 wake API E2E passed. Prior unchanged native 2.0.24 lifecycle:
  1 passed in 41.01 seconds. None of those tests covered all new reproductions.
- All new review reproductions used mocks, temporary profiles or in-memory
  SQLite. No live Pallium/OpenCode request, paid model, installed config,
  application/service restart or repository code change occurred during review.
- User's standing directive: **Do not mess with my working environment.**
  Generic implementation, feature or PR approval does not authorize undescribed
  live changes. Reuse approval only for its exact previously described scope.
- The pinned-launcher incident is a completed deployment correction, not an
  unresolved plugin/updater patch. Preserve native update paths as a requirement.
