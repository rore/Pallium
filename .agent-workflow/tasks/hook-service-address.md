# Call the local service on its IPv4 address from the hooks

<!-- agent-workflow:start -->
**Outcome:**
Claude and Codex hooks reach the local service at once, however the machine resolves localhost.

**Target:**
The shared HTTP address of the Claude and Codex hooks.

**Scope:**
The service address in integrations/claude-code/hooks/common.py and integrations/codex/hooks/common.py, one regression test in tests/test_hook_deadline_safety.py, the single address the network guard in tests/test_codex_integration.py allows, and this Work Record.

**Constraints:**
No change to ports, time limits, retries, request contents, the service's own address, setup output or other integrations. No assertion or deadline is relaxed.

**Completion criteria:**
Hook requests reach a service on 127.0.0.1 without resolving localhost. The Claude idle registration tests that failed every time on hosted Windows pass there on Python 3.12 and 3.13, and the required checks pass.

**Requirement baseline:**
{"source":"roadmap/features/harden-relay-wake-reliability.md","outcome":"Claude and Codex hooks reach the local service at once, however the machine resolves localhost.","scope":"The service address in integrations/claude-code/hooks/common.py and integrations/codex/hooks/common.py, one regression test in tests/test_hook_deadline_safety.py, the single address the network guard in tests/test_codex_integration.py allows, and this Work Record.","constraints":"No change to ports, time limits, retries, request contents, the service's own address, setup output or other integrations. No assertion or deadline is relaxed.","completion_criteria":"Hook requests reach a service on 127.0.0.1 without resolving localhost. The Claude idle registration tests that failed every time on hosted Windows pass there on Python 3.12 and 3.13, and the required checks pass."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:** Elevated

**Complexity:** Simple

**Reason:**
Redline has no zone for integrations, so the hooks are gray. Every hook request uses this address.

**Discovery:**
The service listens on 127.0.0.1 only. The hooks call http://localhost. Where Windows resolves localhost to ::1 first, the connection to the unused IPv6 address takes about 2 s to be refused before IPv4 is tried. On the hosted Windows runner the connection took 1.02 s with a 1 s limit and 2.02 s with a 4 s limit. A direct connection to 127.0.0.1 there took a few milliseconds. The Claude idle registration for a confirmed mailbox has a total limit of 1 s, so it always gave up before sending.

**Material assumptions:**
The managed service is started with --host 127.0.0.1, which is also the default of the serve command. A service bound by hand to an IPv6 address only would no longer be reached by the hooks. No setup path creates one.

**Plan:**
Replace localhost with 127.0.0.1 in the one address constant of each hook package.

**Verification plan:**
- Address → a real listener on 127.0.0.1 answers a hook request while resolving localhost fails, for both packages.
- Repeatable Windows failures → the Relay hook, hook deadline and Claude hook test files on hosted Windows, Python 3.12 and 3.13.
- Other behavior → the normal hosted checks.

**Plan review:**
Agent technical review: requested together with the result review. The change is one constant in each package.

**Approvals:**
No High-risk approval required.

**Exceptions:** —

**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

- The new test fails for both packages without the change and passes with it.
- [Hosted Windows with timed steps](https://github.com/rore/Pallium/actions/runs/52252206973), before the change: the delay is entirely in opening the connection.
- The network guard for Codex hook subprocesses allowed only the localhost name and refused the new address. It now allows only 127.0.0.1, so it is as strict as before.
- [Hosted Windows with the change](https://github.com/rore/Pallium/actions/runs/52253689388): 473 passed on Python 3.12 and 473 on 3.13. These include the two Claude tests that failed every time before it.
- Local Windows run of the affected Codex and Claude hook files: 672 passed.

## Not changed

The OpenCode plugin and the Codex MCP settings written by setup also use localhost. Their delay was not measured.
