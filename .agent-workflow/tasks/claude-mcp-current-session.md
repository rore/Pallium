# RW-045: Follow the open Claude session in MCP

Source: [Relay roadmap, RW-045](../../roadmap/features/add-wake-first-relay-delivery.md).
This record was created on 2026-12-27 after both implementation commits and
their technical reviews. It records the reviewed scope retrospectively.

<!-- agent-workflow:start -->
**Outcome:**
Claude's current-session MCP tools follow the open session through /clear and /resume.

**Target:**
Pallium MCP session identity resolution.

**Scope:**
app/mcp/context.py, tests/test_mcp_context.py, tests/test_claude_mcp_stdio.py and this Work Record.

**Constraints:**
Preserve explicit thread overrides, legacy callers without a messaging socket and other runtimes. Keep Relay routing, project moves, storage and hooks unchanged.

**Completion criteria:**
Address and receive follow the current session without registering or claiming under the previous one. With a messaging socket and no explicit override, uncertain host identity refuses both calls before Relay access. A later valid record restores access.

**Requirement baseline:**
{"source":"roadmap/features/add-wake-first-relay-delivery.md#RW-045","outcome":"Claude's current-session MCP tools follow the open session through /clear and /resume.","scope":"app/mcp/context.py, tests/test_mcp_context.py, tests/test_claude_mcp_stdio.py and this Work Record.","constraints":"Preserve explicit thread overrides, legacy callers without a messaging socket and other runtimes. Keep Relay routing, project moves, storage and hooks unchanged.","completion_criteria":"Address and receive follow the current session without registering or claiming under the previous one. With a messaging socket and no explicit override, uncertain host identity refuses both calls before Relay access. A later valid record restores access."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:add-wake-first-relay-delivery"}],"pull_requests":[]}

**Risk:** Elevated

**Complexity:** Moderate

**Reason:**
Redline marks the shared runtime resolver gray and watched. A stale identity can claim another session's mail. Host discovery varies by launcher and platform.

**Discovery:**
On 040a10a0, a long-lived Claude MCP child retained the launch session ID across /clear. In an isolated native run, address returned the old session and receive claimed its mail. The active profile's host record tracked the new session. A launcher can sit between Claude and MCP.

**Material assumptions:**
The host maintains a readable PID record with the matching socket in the active profile. If discovery fails or the pinned record is missing or invalid, refuse the operation and retry resolution on the next call. Restricted Linux /proc access and indirect macOS launchers can prevent resolution.

**Plan:**
For socket-bearing Claude calls without an override, find one matching ancestor record at first successful resolution. Pin its PID and reread its session ID on every call. Never switch to another PID or fall back to the inherited ID on failure. Stop local preparation if the reviewed files differ.

**Verification plan:**
- Session changes and recovery → tests/test_claude_mcp_stdio.py and disposable native address and receive calls.
- Uncertain identity and isolation → tests/test_mcp_context.py and five independent FastMCP cases with separate messages for both sessions.
- Compatibility → explicit override, no-socket and other-runtime controls, then hosted Linux and full non-slow tests.

**Plan review:**
Agent technical review: RW-045 design and corrective review of 24201a67, summarized below.

**Approvals:**
No High-risk approval required. The owner directed proceeding with draft publication and hosted validation.

**Exceptions:** —

**State:** Ready for review
<!-- agent-workflow:end -->

## Plan review

The independent architect reviewed the host-record approach and required
current host evidence even on the first call. Review of `24201a67` exposed
three wrong claims: the file was absent on first use, two ancestors matched,
or the confirmed host disappeared and another ancestor matched. The
correction required unique discovery, a stable host PID and fresh session
reads. The review preceded the correction. No pre-implementation Work
Record or formal sign-off on the original commit is claimed.

## Implementation

Branch `fix/claude-mcp-current-session`, base `040a10a0`.
`24201a67` added profile and launcher lookup. `2d05832a` removed the
socket-path fallback to the launch ID and pinned the verified host.
The Work Record follows both commits. No protected behavior contract changed.

## Evidence

- Developer on `2d05832a`: 616 related tests passed. One Linux-only case
  was skipped on Windows. Real stdio behind a launcher refused calls before
  the file appeared and after removal.
- Developer's isolated Windows Claude Code 2.1.358 runs used a real Pallium
  service and a simulated model API. Start, /clear, in-app /resume and
  one-shot calls with and without session persistence passed. The one-shot
  runs did not identify which resolution path was used.
- The architect reran the five FastMCP → HTTP → SQLite cases with simulated
  ancestry on the corrected resolver. The three failures above and file
  loss without a replacement all refused both tools. Both messages remained
  pending with zero attempts. The valid case claimed the current message
  once and left the old one pending with zero attempts.

## Result review

Agent technical review: Independent architect, RW-045 correction review and five-case rerun on 2026-12-27.
Reviewed revision: 2d05832aab72db848c387f460499e6605c4f4464
Verification adequacy: The three reproduced failures are resolved. The native evidence and independent controls support hosted CI. Linux and the full suite remain unverified. No installed qualification was performed.

## Handoff

The draft carries the three reviewed files unchanged and adds this Work
Record. Hosted checks remain pending. Link the PR to RW-045 through the
roadmap owner.
Cross-project mailbox behavior and restart recovery remain separate.
