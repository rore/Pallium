# Stop the supervisor before the processes it restarts

<!-- agent-workflow:start -->
**Outcome:**
The restart script restarts the installed Windows service also when a process is slow to die.

**Target:**
The stop part of `scripts/restart-service.ps1`.

**Scope:**
The stop part of `scripts/restart-service.ps1`, its tests, and this Work Record. One expectation in tests/test_codex_integration.py about how the script finds the launcher.

**Constraints:**
Client-owned `app.run mcp` bridges keep running. The script still fails, and starts nothing, when the port or a managed process survives. The start part stays unchanged.

**Completion criteria:**
The supervisor is stopped first and by itself. The script waits up to 30 seconds for stopped processes to disappear. It never stops a process because of a number in a file. The required checks pass.

**Requirement baseline:**
{"source": "roadmap/features/harden-relay-wake-reliability.md", "outcome": "The restart script restarts the installed Windows service also when a process is slow to die.", "scope": "The stop part of `scripts/restart-service.ps1`, its tests, and this Work Record.", "constraints": "Client-owned `app.run mcp` bridges keep running. The script still fails, and starts nothing, when the port or a managed process survives. The start part stays unchanged.", "completion_criteria": "The supervisor is stopped first and by itself. The script waits up to 30 seconds for stopped processes to disappear. It never stops a process because of a number in a file. The required checks pass."}

**Behavior changes:**
[{"target": "task-context.scope", "classification": "coverage-only", "before": "The stop part of `scripts/restart-service.ps1`, its tests, and this Work Record.", "after": "The stop part of `scripts/restart-service.ps1`, its tests, and this Work Record. One expectation in tests/test_codex_integration.py about how the script finds the launcher.", "reason": "The hosted checks found a test that reads the script's list of process names and still expected the launcher there. The script now matches the launcher exactly instead. The check that the Codex bridge is never stopped is unchanged."}]

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:** Elevated

**Complexity:** Simple

**Reason:**
A small change to a script that force-stops processes.

**Discovery:**
In an outage the script failed and left the service half stopped. It killed the API first. The supervisor then started a new one. `taskkill /T` refuses to stop a parent when one of its children is already dying, so the supervisor survived every attempt. The script also killed whatever process had the number in the PID file, which can be another program after a restart of the machine.

**Material assumptions:**
The supervisor of an installed service can be found by its Python path, port and service home, as the script already did.

**Plan:**
- Find the supervisor by its Python and by what it runs: the service with the exact port and home, or the exact launcher file. A program that only names them is left alone. Stop it alone and wait until it is gone. If it stays or the processes cannot be listed, stop nothing else and fail.
- Then stop the listener and the remaining processes as before.
- In both steps, check up to 15 times, 2 seconds apart, that everything is gone. That is up to 30 seconds for the supervisor and again for the rest. A check that cannot be made counts as not stopped.
- Remove the PID file step. The supervisor is already found by its command line.

**Verification plan:**
- Respawn → a simulated supervisor that starts a new API for every one killed and survives a tree kill.
- Failure → a supervisor that cannot be stopped, a port that cannot be checked or processes that cannot be listed are errors, and nothing is started. One failed check in between is not.
- Identity → a service with a similar home or port, and another launcher file, are left alone. Older launchers are found by their path.
- Slow exit → a process that stays for several checks does not fail the restart.
- PID file → a number that belongs to another program is not touched.

**Plan review:**
Agent technical review: independent architect, 2026-12-28. Two versions were held. The first could stop another service, missed older launchers, went on after a supervisor that did not stop, and took a failed port check for a free port. The second still accepted programs that only name the service in an argument. This version passed.

**Approvals:**
No High-risk approval required.

**Exceptions:** —

**State:** Ready for review
<!-- agent-workflow:end -->

## Result review

Agent technical review: independent architect, PASS on 2026-12-28. The reviewer ran nine simulated Windows cases, including two unrelated programs that must be left alone, both supervisor forms, a supervisor that does not stop, and a failed port check at the end.

Reviewed revision: f7c361f3cdb144a9a9c5f7f8bf636e556f6dc43a. After it, only this record changed.

Verification adequacy: the tests run the real script with simulated processes. Nothing was restarted for this change.

## Evidence

- The restart script tests pass (62, one combination does not apply).
- Checked read-only against the processes of one installation: the rule matches the supervisor and its launcher process, and none of the other 18 Pallium processes.
- The respawn, slow exit and PID file cases fail on the script before this change.

## Not covered

- The script was not run against an installed service for this change.
