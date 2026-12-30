# Read a waiting Claude registration once before replacing it

<!-- agent-workflow:start -->
**Outcome:**
Saving a Claude Code window's wake registration decides whether another registration is waiting with one read of that file. Only a file that is certainly missing counts as absent.

**Target:**
`_write_wake_intent` in `integrations/claude-code/hooks/common.py`.

**Scope:**
`_write_wake_intent` and its reader `_read_wake_intent` in `integrations/claude-code/hooks/common.py`, one test module, and this Work Record.

**Constraints:**
The caller guards, wake frame, admission, reconciliation, atomic replacement and retry behavior stay the same. A close that is not tied to an admission still writes without looking. A waiting registration that is an empty object is present, not absent. No new wake route, SessionEnd change, timing or recovery mechanism.

**Completion criteria:**
Each write that has to respect a waiting registration reads it once under the existing lock. An unreadable or malformed file stops the write and stays unchanged. A missing file lets the registration be written. In real hook runs with a failing file check, a newer window's registration and a pending wake confirmation survive, and the waiting message is then delivered once. The required checks pass.

**Requirement baseline:**
{"source": "work-record-initial", "outcome": "Saving a Claude Code window's wake registration decides whether another registration is waiting with one read of that file. Only a file that is certainly missing counts as absent.", "scope": "`_write_wake_intent` and its reader `_read_wake_intent` in `integrations/claude-code/hooks/common.py`, one test module, and this Work Record.", "constraints": "The caller guards, wake frame, admission, reconciliation, atomic replacement and retry behavior stay the same. A close that is not tied to an admission still writes without looking. A waiting registration that is an empty object is present, not absent. No new wake route, SessionEnd change, timing or recovery mechanism.", "completion_criteria": "Each write that has to respect a waiting registration reads it once under the existing lock. An unreadable or malformed file stops the write and stays unchanged. A missing file lets the registration be written. In real hook runs with a failing file check, a newer window's registration and a pending wake confirmation survive, and the waiting message is then delivered once. The required checks pass."}

**Behavior changes:**
[]

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:verify-relay-mailbox-continuity"}],"pull_requests":[]}

**Risk:** Elevated

**Complexity:** Simple

**Reason:**
A wrong answer here replaces a registration that another window or a pending wake still needs. That window is then not woken.

**Discovery:**
The hook saves a registration file before it tells the service. Before it replaces a waiting file it asks `Path.exists()`. On Windows that call reports some file errors, such as a device that is not ready, as a missing file. The hook then replaces the waiting registration. An ordinary registration also looks at the file twice: once to see whether it exists and once to read it.

**Material assumptions:**
- `_open_atomic_state_file` raises `FileNotFoundError` only when the file is missing, and another `OSError` for every other failure.
- The service applies and removes a waiting registration under the same file lock.

**Plan:**
1. `_read_wake_intent` gets an optional value to return for a missing file. Every other failure still returns None.
2. `_write_wake_intent` reads once and drops both `Path.exists()` calls. It compares the missing value by identity, so a file that holds an empty object is present.
3. The same payloads are checked as today: a close tied to an admission, with or without a caller guard, and a registration without a guard.

**Verification plan:**
- Read count and result for a missing, empty, malformed, non-object and unreadable file → one test per kind of write, against the real function and files.
- A newer window's waiting registration when an older window has lost its credentials and the file check fails → the real Stop hook, then the service pass, one wake and one delivery. Must fail before the change.
- A waiting wake confirmation when the next prompt registers and the file check fails → the real prompt hook, then the service pass, one further wake and one delivery. Must fail before the change.
- Everything else → the existing Claude wake tests pass without edits.

**Plan review:** —

**Approvals:**
No High-risk approval required.

**Exceptions:** —

**State:** Ready to implement
<!-- agent-workflow:end -->
