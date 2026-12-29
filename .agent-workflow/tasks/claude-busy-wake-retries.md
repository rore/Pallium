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
Before the per-message work, ask once per window and pass whether it refuses every wake, and skip its other messages if so. The check reads the registration in memory with the same conditions as the wake decision. A window that can be woken still gets the exact check of each message.

**Verification plan:**
- Busy window with one and with eight unread messages → one question and one database read per pass, and no attempt. The same tests must fail without the skip.
- The same window after it registers idle → one wake, for the oldest message.
- First message taken since the pass listed it → the next one wakes the window.
- Everything else → the existing wake dispatch, consumer and move tests pass without edits.

**Plan review:**
Agent technical review: independent architect, 2026-12-29. The first version asked once per message. The review asked for one decision per window and pass, with the exact check of a message kept before any action. This version does that, and passed.

**Approvals:**
No High-risk approval required.

**Exceptions:** —

**State:** Ready for review
<!-- agent-workflow:end -->

## Result review

Agent technical review: independent architect, PASS on 2026-12-29 with 4 separate checks: one and eight messages for a busy window beside a healthy one.

Reviewed revision: 7d90116fb0da109a206edd697cd23af2ceff4588. After that only this record changed, and the check beside a healthy window was added to the tests.

Verification adequacy: the tests drive the real recovery pass, wake registry and Relay store. Only the connection to the window is simulated.

## Evidence

- A busy window with one or with eight unread messages costs one decision and one database read per pass, and no wake attempt. The healthy window beside it is still woken.
- The no-attempt test fails without the change, with one attempt for each of the eight messages.
- After the window is idle, its oldest message wakes it once. A first message that was taken meanwhile does not hold back the next one.
- The wake dispatch, consumer and move tests pass without edits.
