# No Claude wake for a closed Relay endpoint

<!-- agent-workflow:start -->
**Outcome:**
A Claude session whose Relay endpoint is closed is never granted a wake.

**Target:**
`storage/sqlite_relay.py`, `core/relay.py`, `app/claude_wake.py`.

**Scope:**
The last pending check before a wake is granted to the wake mod, for a new request and for a repeated one, and its tests.

**Constraints:**
Only the grant changes. No schema, route, hook, mod or setup change. Existing reservations and frames with an unknown outcome stay as they are. Other callers of the pending check keep today's result. Leave, cancellation and reload are not part of this. Nothing is published, installed or run against live data.

**Completion criteria:**
A close committed before the final check refuses the grant, for a new and a repeated request, and saves no reservation. A close committed after that check may overlap saving or returning a wake that was already authorized. The check matches the runtime, session, project, scope generation, endpoint and delivery in one SELECT under the registry lock. Tests pause at each boundary and show both orders.

**Requirement baseline:**
{"source": "work-record-initial", "outcome": "A Claude session whose Relay endpoint is closed is never granted a wake.", "scope": "The last pending check before a wake is granted to the wake mod, for a new request and for a repeated one, and its tests.", "constraints": "Only the grant changes. No schema, route, hook, mod or setup change. Existing reservations and frames with an unknown outcome stay as they are. Other callers of the pending check keep today's result. Leave, cancellation and reload are not part of this. Nothing is published, installed or run against live data.", "completion_criteria": "A close committed before the final check refuses the grant, for a new and a repeated request, and saves no reservation. A close committed after that check may overlap saving or returning a wake that was already authorized. The check matches the runtime, session, project, scope generation, endpoint and delivery in one SELECT under the registry lock. Tests pause at each boundary and show both orders."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:**
High

**Complexity:**
Simple

**Reason:**
It decides whether an agent is woken, in the storage and service layers. The change itself is one extra condition and one exact comparison.

**Discovery:**
Baseline `090eaa93`. Earlier offline probes with the real hooks, routes and database showed a wake granted when the endpoint closed before the request, after the endpoint lookup, or just before the final check. `relay_pending_candidate` reads the session in one query and the delivery in a second. With a scope generation, the second query already joins the session and its generation, but not the closed state. It returns the endpoint of the first query. The registry already calls this check under its lock, before a new reservation is saved and before a repeated grant is answered.

**Material assumptions:**
(A1) Reopening a session changes its stored state away from closed before new mail is due; disproved if the reopen test is refused, then stop. (A2) No other caller passes a scope generation and needs a closed endpoint accepted; the only other one is the native wake worker, which must not wake a closed endpoint either; disproved if its tests fail, then stop.

**Plan:**
1. In `relay_pending_candidate`, when a scope generation is given, the final SELECT also requires that the session is not closed, and the returned endpoint comes from that same row. Calls without a generation are unchanged.
2. In `take_claude_consumer_wake`, the final check also requires that the returned delivery and endpoint are exactly those first looked up, as the native wake worker already does. A missing scope generation refuses the grant.
3. That SELECT decides the order. A close committed before its snapshot wins. A close committed after it may overlap the save, the signature or the answer. The close and the answer are not atomic.
Stop and report if a step needs a schema, route, hook or mod change.

**Verification plan:**
Close first -> closed before the request, after the endpoint lookup and just before the SELECT, for a new and a repeated request: no grant, no new reservation, an existing one unchanged
Close after -> a pause after the SELECT, before the save and before the signature, with the close committed there: the authorized wake completes, and the next request is refused
Exact match -> another delivery, another endpoint, and a move away and back: refused
Reopen -> the same session opened again gets its waiting mail
Other callers -> a call without a generation returns the same as before for a closed endpoint
Existing behavior -> the Claude wake test files

**Plan review:**
Agent technical review: @pallium-manager, clean-context review "Review Claude close-only plan" of a171bf17 steps 1 and 2, 2026-12-24
Result: conditional GO for those two steps only. Its one open decision was the order set by the final SELECT, which the task owner then approved. This record splits those steps out unchanged in meaning; the rest of a171bf17 stays blocked.
Conditions: one final SELECT that sees every close committed before it; the original endpoint and delivery, and a valid generation including zero; a new grant is saved before it is signed, and a failed save leaves no grant or reservation, also after the state is loaded again; a repeated grant returns only its original delivery without a new save; a refused repeat keeps its reservation and frame; the native wake path with a generation gets the same check; calls without a generation stay as they are.

**Approvals:**
Approved by user 2026-12-24T09:05:21.222Z: "Approve final check (Recommended)"
The question named steps 1 and 2 of a171bf17 only, the exact match, the one final database check under the registry lock, both close orders and the pauses in the tests. It was asked and answered in the architect's session.

**State:** Ready to implement
<!-- agent-workflow:end -->

## Result review

Implemented; the independent result review is pending.

What changed:
- With a scope generation, `relay_pending_candidate` now makes one read, which also requires that the session is not closed. Before, it read the session first and the delivery second.
- The grant's final check requires the original delivery and endpoint. A missing generation was already refused by the registry, so that needed no code.
- The native wake path uses the same check, so it no longer wakes a closed session either.

Checks, offline on Windows with Python 3.13:
- New tests against the old code: 11 of the first 12 failed. The one that passed covers a failed save, which already worked and is kept as a condition of the plan review. For the native wake path, the closed case also failed on the old code and the open case passed.
- Claude wake test files with the fix: 606 passed, 4 skipped. In the parallel run, one scope-move case hit a time limit during its setup. That file passed alone afterwards (33).
- Codex, Hermes, repair and end-to-end tests that use this check, limited to names with candidate, pending or wake: 323 passed, 1 skipped.
- Not run: the full suite, Linux, and a native Claude session.
