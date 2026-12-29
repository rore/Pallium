# Stop retrying every unread message while a Claude window is busy

<!-- agent-workflow:start -->
**Outcome:**
Unread messages for a busy Claude Code window that has not enrolled for wakes cause no repeated wake attempts.

**Target:**
`recover_expired_relay_wakes` in `app/dependencies.py`.

**Scope:**
The periodic recovery of pending wakes in `app/dependencies.py`, one read-only check in `core/claude_wake.py`, its test, and this Work Record.

**Constraints:**
Every message that can wake a window today still wakes it, in the same order. Enrolled windows, OpenCode and Codex keep today's behavior. No schema, timer, timeout, lease or retry-interval change.

**Completion criteria:**
A recovery pass makes no attempt per unread message while the window is busy, and wakes it once for the oldest message after it is idle. The required checks pass.

**Requirement baseline:**
{"source": "roadmap/features/harden-relay-wake-reliability.md", "outcome": "Unread messages for a busy Claude Code window that has not enrolled for wakes cause no repeated wake attempts.", "scope": "The periodic recovery of pending wakes in `app/dependencies.py`, one read-only check in `core/claude_wake.py`, its test, and this Work Record.", "constraints": "Every message that can wake a window today still wakes it, in the same order. Enrolled windows, OpenCode and Codex keep today's behavior. No schema, timer, timeout, lease or retry-interval change.", "completion_criteria": "A recovery pass makes no attempt per unread message while the window is busy, and wakes it once for the oldest message after it is idle. The required checks pass."}

**Behavior changes:**
[]

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:** Elevated

**Complexity:** Simple

**Reason:**
A wrong skip in the recovery of pending wakes would leave a message waiting.

**Discovery:**
The recovery pass checks pending messages again every 30 seconds. For each message it reads the database and asks for a wake. An unenrolled Claude window that is busy refuses every one of them before it looks at the message. The number of useless attempts therefore grows with unread messages and with time. One busy window with several unread messages caused about 11,400 of them in under 14 hours.

**Material assumptions:**
- The wake decision refuses an unenrolled window that is not idle, whatever the message is.
- A window that registers idle triggers a recovery pass itself.

**Plan:**
Before the per-message work, skip a Claude message whose window refuses every wake. The check reads the registration in memory with the same conditions as the wake decision.

**Verification plan:**
- Busy window with eight unread messages → a recovery pass makes no attempt. The same test must fail without the skip.
- The same window after it registers idle → one wake, for the oldest message.
- Everything else → the existing wake dispatch, consumer and move tests pass without edits.

**Plan review:**
Agent technical review: pending with the independent architect.

**Approvals:**
No High-risk approval required.

**Exceptions:** —

**State:** Blocked
<!-- agent-workflow:end -->
