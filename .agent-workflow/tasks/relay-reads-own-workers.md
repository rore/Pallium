# Keep Relay reads apart from waiting writes

<!-- agent-workflow:start -->
**Outcome:**
Relay requests that only read are answered at once while a Relay write is stuck.

**Target:**
The worker threads that serve Relay requests.

**Scope:**
The worker limits in app/main.py, one parameter in app/dependencies.py, the read-only Relay routes in api/routes.py, a read-only option for message status in core/relay.py and storage/sqlite_relay.py, tests in tests/test_relay_capacity_isolation.py, and this Work Record.

**Constraints:**
No change to the write lock, its time limits, claims, acknowledgements, wake admission, stored data or response contents. Work that follows a write keeps its current workers. No existing assertion is relaxed.

**Completion criteria:**
All seven read-only Relay routes answer while every ordinary Relay worker waits for the write lock, and the required checks pass.

**Requirement baseline:**
{"source": "roadmap/features/harden-relay-wake-reliability.md", "outcome": "Relay requests that only read are answered at once while a Relay write is stuck.", "scope": "The worker limits in app/main.py, one parameter in app/dependencies.py, the read-only Relay routes in api/routes.py, tests in tests/test_relay_capacity_isolation.py, and this Work Record.", "constraints": "No change to the write lock, its time limits, claims, acknowledgements, wake admission, storage or response contents. Work that follows a write keeps its current workers. No existing assertion is relaxed.", "completion_criteria": "All seven read-only Relay routes answer while every ordinary Relay worker waits for the write lock, and the required checks pass."}

**Behavior changes:**
[{"target": "task-context.scope", "classification": "requirement-change", "before": "The worker limits in app/main.py, one parameter in app/dependencies.py, the read-only Relay routes in api/routes.py, tests in tests/test_relay_capacity_isolation.py, and this Work Record.", "after": "The worker limits in app/main.py, one parameter in app/dependencies.py, the read-only Relay routes in api/routes.py, a read-only option for message status in core/relay.py and storage/sqlite_relay.py, tests in tests/test_relay_capacity_isolation.py, and this Work Record.", "reason": "The review found that a status request for an expired message must also settle it, which is a write. The read worker needs an option that only finds this out.", "impact": "Message status gains an internal option. Responses stay the same.", "alternatives": "Keep settling on the read workers. Two expired status requests could then hold both of them while a write is stuck.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "Standing approval for bug fixes, given on 2026-12-26, before this change was found.", "verbatim": "i always approve bug fixes!"}}, {"target": "task-context.constraints", "classification": "requirement-change", "before": "No change to the write lock, its time limits, claims, acknowledgements, wake admission, storage or response contents. Work that follows a write keeps its current workers. No existing assertion is relaxed.", "after": "No change to the write lock, its time limits, claims, acknowledgements, wake admission, stored data or response contents. Work that follows a write keeps its current workers. No existing assertion is relaxed.", "reason": "Message status code in storage changes, so 'no change to storage' was too broad. What is stored does not change.", "impact": "None for stored data or responses.", "alternatives": "Leave message status on the ordinary workers. It would then still wait behind a stuck write.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "Standing approval for bug fixes, given on 2026-12-26, before this change was found.", "verbatim": "i always approve bug fixes!"}}]

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:** High

**Complexity:** Simple

**Reason:**
A small change, but it decides which worker serves each Relay read, and it touches `core/relay.py`, which the repository treats as high risk.

**Discovery:**
Relay reads and writes share four workers. Reads use a database snapshot and do not need the write lock. When one write is stuck, up to four other writes wait for the lock, and each keeps its worker while it waits. A read then waits for a free worker, although nothing blocks the read itself.

**Material assumptions:**
Two workers are enough for reads. In the measurement below a read took about 5 ms. Together with the four ordinary workers, up to six Relay operations can now run at once.

**Plan:**
Give read-only Relay routes, and the activation lookup that completes their answer, a separate limit of two workers. Leave all other work where it is. A status request for an expired message must also settle that message, which needs the write lock. The read worker only finds that out. The settling then runs on the ordinary workers, as before.

**Verification plan:**
- Reads during a stuck write → a test holds the lock, fills the ordinary workers with waiting writes, and calls all seven routes. A second case does the same while two status requests for an expired message wait to settle it.
- Effect under load → compare read times with and without the change on a private service with one stuck write.
- Other behavior → the Relay and worker tests, then the normal hosted checks.

**Plan review:**
Agent technical review: independent architect passed the code at `3891c90d` and the record at `0169875a` on 2026-12-28, including the case where two expired status requests could take both read workers. The correction after that review is covered by the result review below.

**Approvals:** Approved by user 2026-12-28: "yes to 6"

The user was told that the live service handles 4 Relay requests at once today, and that the change adds 2 places used only for lookups, 6 in total. See "Proposed requirement change" below.

**Exceptions:** —

**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

A private service with six sessions that send, take and acknowledge messages, and one write that holds the lock for 1 s, four times in 12 s:

| Reads while a write is stuck | Median | Slowest |
|---|---|---|
| Before | 467 ms | 984 ms |
| After | 5 ms | 13 ms |

The new test fails without the route change. Its second case also fails on the first version of this change, where two expired status requests could take both read workers. An existing status test failed on the reviewed version: settling an expired message looked the message up a second time before it took the write lock. The settling step now goes straight to the write lock, and that test passes unchanged.

One existing test counts the operations given to each worker group. It now also counts the new group, and its expected numbers are unchanged.

## Proposed requirement change

The user approved this; see Approvals.

- **Before:** At most four Relay storage operations run at once (`docs/context/operations.md`).
- **After:** At most four ordinary Relay operations and two read-only ones run at once. At most three of the ordinary ones are wake work, as before.
- **Impact:** Up to six Relay operations can run at once. The two extra ones never wait for the write lock.
- **Alternative:** Keep four in total and reserve one or two of them for reads. That leaves fewer workers for writes and wake work.

## Result review

Agent technical review: independent architect, technical PASS on 2026-12-28.
Reviewed revision: c646bb6f
Verification adequacy: The reviewer ran 24 independent checks with the locked AnyIO 4.14.2, and all passed. They cover the whole status test file, both tests with held workers, the limiter, and an expired message that was paged and claimed. The hosted checks still have to run on the pull request.

## Not covered

- The number of read requests that can queue for a worker is not limited.

- Other writes are still refused after 0.45 s while a write is stuck. This change does not affect that.
- Why a write or the whole service gets stuck is a separate question.
