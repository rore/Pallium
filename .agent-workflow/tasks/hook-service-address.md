# Call the local service on its IPv4 address from the hooks

<!-- agent-workflow:start -->
**Outcome:**
Claude and Codex hooks reach the local service at once, however the machine resolves localhost.

**Target:**
The shared HTTP address of the Claude and Codex hooks.

**Scope:**
The service address and proxy use of ordinary requests in integrations/claude-code/hooks/common.py and integrations/codex/hooks/common.py, one regression test in tests/test_hook_deadline_safety.py, the single address the network guard in tests/test_codex_integration.py allows, one troubleshooting line in each integration guide, and this Work Record.

**Constraints:**
No change to ports, time limits, retries, request contents, the service's own address, setup output or other integrations. No assertion or deadline is relaxed.

**Completion criteria:**
Hook requests reach a service on 127.0.0.1 without resolving localhost. The Claude idle registration tests that failed every time on hosted Windows pass there on Python 3.12 and 3.13, and the required checks pass.

**Requirement baseline:**
{"source":"roadmap/features/harden-relay-wake-reliability.md","outcome":"Claude and Codex hooks reach the local service at once, however the machine resolves localhost.","scope":"The service address in integrations/claude-code/hooks/common.py and integrations/codex/hooks/common.py, one regression test in tests/test_hook_deadline_safety.py, the single address the network guard in tests/test_codex_integration.py allows, and this Work Record.","constraints":"No change to ports, time limits, retries, request contents, the service's own address, setup output or other integrations. No assertion or deadline is relaxed.","completion_criteria":"Hook requests reach a service on 127.0.0.1 without resolving localhost. The Claude idle registration tests that failed every time on hosted Windows pass there on Python 3.12 and 3.13, and the required checks pass."}

**Behavior changes:**
[{"target": "task-context.scope", "classification": "equivalent", "before": "The service address in integrations/claude-code/hooks/common.py and integrations/codex/hooks/common.py, one regression test in tests/test_hook_deadline_safety.py, the single address the network guard in tests/test_codex_integration.py allows, and this Work Record.", "after": "The service address and proxy use of ordinary requests in integrations/claude-code/hooks/common.py and integrations/codex/hooks/common.py, one regression test in tests/test_hook_deadline_safety.py, the single address the network guard in tests/test_codex_integration.py allows, one troubleshooting line in each integration guide, and this Work Record.", "reason": "The required behavior is the same: hooks reach the local service directly. Review showed that the new address alone would send requests to a proxy that exempts only the name localhost. The scope now names that part of the fix and the guide line stating the IPv4 address the managed service already uses."}]

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:** Elevated

**Complexity:** Simple

**Reason:**
Redline has no zone for integrations, so the hooks are gray. Every hook request uses this address.

**Discovery:**
The service listens on 127.0.0.1 only. The hooks call http://localhost. Where Windows resolves localhost to ::1 first, the connection to the unused IPv6 address takes about 2 s to be refused before IPv4 is tried. On the hosted Windows runner the connection took 1.02 s with a 1 s limit and 2.02 s with a 4 s limit. A direct connection to 127.0.0.1 there took a few milliseconds. The Claude idle registration for a confirmed mailbox has a total limit of 1 s, so it always gave up before sending.

**Material assumptions:**
The managed service is started with --host 127.0.0.1, which is also the default of the serve command. A service bound by hand to an IPv6 address only would no longer be reached by the hooks. No setup path creates one, and both integration guides now state the IPv4 requirement.

**Plan:**
Replace localhost with 127.0.0.1 in the one address constant of each hook package. Send ordinary hook requests without any configured proxy, as the Claude registration requests already are. A proxy setup can exempt only the name localhost, so the new address alone could send private local requests to the proxy.

**Verification plan:**
- Address and proxy → a real listener on 127.0.0.1 gets both kinds of hook request directly, while resolving localhost fails and a configured proxy exempts only localhost, for both packages.
- Repeatable Windows failures → the Relay hook, hook deadline and Claude hook test files on hosted Windows, Python 3.12 and 3.13.
- Other behavior → the normal hosted checks.

**Plan review:**
Agent technical review: Independent architect approved the managed IPv4 plan and the hook-only scope on 2026-12-28.

**Approvals:**
No High-risk approval required.

**Exceptions:** —

**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

- The new test fails for both packages if either the address or the proxy change is missing, and passes with both.
- The first version changed only the address. Review found that a proxy exempting only localhost would then receive these requests. The proxy change corrects that.
- [Hosted Windows with timed steps](https://github.com/rore/Pallium/actions/runs/52252206973), before the change: the delay is entirely in opening the connection.
- The network guard for Codex hook subprocesses allowed only the localhost name and refused the new address. It now allows only 127.0.0.1, so it is as strict as before.
- [Hosted Windows with the change](https://github.com/rore/Pallium/actions/runs/52253689388): 473 passed on Python 3.12 and 473 on 3.13. These include the two Claude tests that failed every time before it. This run predates the proxy change.
- Local Windows run of the affected Codex and Claude hook files: 1,354 passed, with the proxy change.

## Not changed

The OpenCode plugin and the Codex MCP settings written by setup also use localhost. Their delay was not measured.

## Result review

Agent technical review: Independent architect, review of the hook address change on 2026-12-28. The first result was held because a configured proxy could receive local requests. The recheck of the proxy change passed.
Reviewed revision: 60ed179ed362a234a16dc5a2d3539275f89531ae
Verification adequacy: The reviewer's 7 isolated checks passed: the reproduced proxy cases now connect directly for both packages and both request helpers, and the localhost controls, the real IPv4 listener tests and Claude's registration guard still hold. The scope entry above was agreed to be equivalent. The hosted Windows results predate the proxy change, so the normal checks on the final revision are still needed.
