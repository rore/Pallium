# Restart a service that accepts connections but never answers

<!-- agent-workflow:start -->
**Outcome:**
A frozen API is replaced without a person, and one that is only slow is never killed.

**Target:**
The API health probe in `app/supervisor.py`.

**Scope:**
The API health probe in `app/supervisor.py`, its tests, and this Work Record.

**Constraints:**
The existing rule of two failed connections, the startup proof, process priority, Relay deadlines and workers stay unchanged.

**Completion criteria:**
An API that accepts connections but sends no HTTP answer for at least 90 seconds is replaced once, and the replacement gets the full time again. Any HTTP answer within the final request's 30 seconds prevents that. A slowly sent answer cannot hold the supervisor past its deadline. The required checks pass.

**Requirement baseline:**
{"source": "roadmap/features/harden-relay-wake-reliability.md", "outcome": "A frozen API is replaced without a person, and one that is only slow is never killed.", "scope": "The API health probe in `app/supervisor.py`, its tests, and this Work Record.", "constraints": "The existing rule of two failed connections, the startup proof, process priority, Relay deadlines and workers stay unchanged.", "completion_criteria": "An API that accepts connections but sends no HTTP answer for at least 90 seconds is replaced once, and the replacement gets the full time again. Any HTTP answer within the final request's 30 seconds prevents that. A slowly sent answer cannot hold the supervisor past its deadline. The required checks pass."}

**Behavior changes:**
[]

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:** Elevated

**Complexity:** Simple

**Reason:**
A small change that decides when the API is killed.

**Discovery:**
The supervisor only checked that the port accepts a connection. Windows completes the connection for a frozen process too, so an API that had stopped answering for minutes looked healthy. A restart takes 30 to 150 seconds, and answers of 11 seconds were seen on a busy machine, so killing a slow API makes things worse.

**Material assumptions:**
A local HTTP answer of any status proves that the process runs.

**Plan:**
After a successful connection, also ask `/health` for any answer, with 5 seconds to reply. After 60 seconds without one, a request gets 30 seconds to reply. The API is replaced only when the measured silence reaches 90 seconds. A stop or an exit during the request leads to the normal path instead of a kill. The existing startup check already enforces an overall deadline, so it gets one option instead of a second implementation.

**Verification plan:**
- Time rules → run the supervisor over virtual time: silence, slow answers of 6, 11.3 and 29 seconds, one answer in between, refused connections in between, requests that fail at once, a stop or an exit during the last request, a second freeze.
- Replacement → exactly one new API, which stays.
- Real sockets → a frozen listener looks open but does not answer; 200, 503 and an invalid reply; slowly sent headers stop at the deadline.

**Plan review:**
Agent technical review: independent architect, 2026-12-28. The first version restarted a slow service too early and was split and corrected. A synchronous final request of 30 seconds is accepted for this rare case, with its delay for other work written down.

**Approvals:**
No High-risk approval required.

**Exceptions:** —

**State:** Ready for review
<!-- agent-workflow:end -->

## Result review

Agent technical review: independent architect, Technical PASS on 2026-12-28. The reviewer ran five separate cases: a full timeout, requests that end at once, an answer after 29 seconds, a stop and an exit during the request.

Reviewed revision: 1003954b857261d41f61f5c5d2318f7be251eed2. After it, only this record and a test helper changed, as the review asked: the helper now counts every forced stop.

Verification adequacy: the time rules run over virtual time through the real supervisor loop, and the answer check runs against real sockets.

## Evidence

- The supervisor tests pass (117).

## Not covered

- Why the service froze. This change limits the length of an outage, it does not prevent one.
- The supervisor itself. When it is frozen too, nothing restarts the service.
- While a request waits, for at most 30 seconds, the supervisor does not restart other processes, and it handles a stop only afterwards.
