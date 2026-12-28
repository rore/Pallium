# Stop the supervisor before the processes it restarts

<!-- agent-workflow:start -->
**Outcome:**
The restart script restarts the installed Windows service also when a process is slow to die.

**Target:**
The stop part of `scripts/restart-service.ps1`.

**Scope:**
The stop part of `scripts/restart-service.ps1`, its tests, and this Work Record.

**Constraints:**
Client-owned `app.run mcp` bridges keep running. The script still fails, and starts nothing, when the port or a managed process survives. The start part stays unchanged.

**Completion criteria:**
The supervisor is stopped first and by itself. The script waits up to 30 seconds for stopped processes to disappear. It never stops a process because of a number in a file. The required checks pass.

**Requirement baseline:**
{"source": "roadmap/features/harden-relay-wake-reliability.md", "outcome": "The restart script restarts the installed Windows service also when a process is slow to die.", "scope": "The stop part of `scripts/restart-service.ps1`, its tests, and this Work Record.", "constraints": "Client-owned `app.run mcp` bridges keep running. The script still fails, and starts nothing, when the port or a managed process survives. The start part stays unchanged.", "completion_criteria": "The supervisor is stopped first and by itself. The script waits up to 30 seconds for stopped processes to disappear. It never stops a process because of a number in a file. The required checks pass."}

**Behavior changes:**
[]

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
- Find the supervisor by its command line and stop it alone, before its children.
- Then stop the listener and the remaining processes as before.
- Check up to 15 times, 2 seconds apart, that everything is gone.
- Remove the PID file step. The supervisor is already found by its command line.

**Verification plan:**
- Respawn → a simulated supervisor that starts a new API for every one killed and survives a tree kill.
- Failure → a supervisor that cannot be stopped is an error, and nothing is started.
- Slow exit → a process that stays for several checks does not fail the restart.
- PID file → a number that belongs to another program is not touched.

**Plan review:**
Not reviewed yet.

**Approvals:**
No High-risk approval required.

**Exceptions:** —

**State:** Blocked
<!-- agent-workflow:end -->

## Evidence

- All 41 restart script tests pass.
- The new cases fail on the old script, see the pull request.

## Not covered

- The script was not run against an installed service for this change.
