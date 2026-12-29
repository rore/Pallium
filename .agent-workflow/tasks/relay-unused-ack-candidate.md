<!-- agent-workflow:start -->
**Outcome:** OpenCode and Hermes settlement avoids an unused candidate read and preserves successor delivery.

**Target:** Pallium Relay ACK completion.

**Scope:** Add one runtime guard in `app/dependencies.py` and E2E coverage through the HTTP settlement routes.

**Constraints:** Preserve live scope resolution, missing-scope and legacy cleanup, active-runtime rearm, callback timing, atomic reply signaling, and durable claim and ACK behavior. Keep publication serialized behind #495.

**Completion criteria:** HTTP ACK, receipt ACK and atomic reply make zero unused candidate reads for OpenCode and Hermes, with or without backlog. Exact successors remain claimable once and the reply still signals its recipient. Existing Claude and Codex wake and fallback checks pass.

**Requirement baseline:**
{"source":"roadmap/features/harden-relay-wake-reliability.md","outcome":"OpenCode and Hermes settlement avoids an unused candidate read and preserves successor delivery.","scope":"Add one runtime guard in `app/dependencies.py` and E2E coverage through the HTTP settlement routes.","constraints":"Preserve live scope resolution, missing-scope and legacy cleanup, active-runtime rearm, callback timing, atomic reply signaling, and durable claim and ACK behavior. Keep publication serialized behind #495.","completion_criteria":"HTTP ACK, receipt ACK and atomic reply make zero unused candidate reads for OpenCode and Hermes, with or without backlog. Exact successors remain claimable once and the reply still signals its recipient. Existing Claude and Codex wake and fallback checks pass."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:** Elevated

**Complexity:** Simple

**Reason:** Runtime wiring in `app/dependencies.py` is a Redline watch path with a gray floor. The change is one post-cleanup guard.

**Discovery:** On `6b756d7b`, HTTP ACK performed one `pending_candidate` read in each of four real SQLite controls. `dispatch_relay_wake` only handles Claude and Codex. HTTP ACK, receipt ACK and atomic reply call the same release callback.

**Material assumptions:** Neither OpenCode nor Hermes consumes the candidate from ACK completion. Any missed successor, returned reply signal, or cleanup would invalidate the change and return it to planning.

**Plan:** After current cleanup and the missing-scope check, skip the candidate read for exactly OpenCode and Hermes using the resolved runtime. Keep every other branch and callback unchanged.

**Verification plan:**
- Zero reads and exact successor pickup → `test_settlement_skips_unused_wake_candidate`, including empty and backlogged inboxes, reply notification and retry identity.
- Cleanup, active rearm and stale proof → existing durable-runtime fallback, atomic-reply rearm, scope transition and concurrent lease recovery E2E tests.
- Whole-change verification → Redline and Agent Workflow checks, full non-slow suite off-machine, then independent result review.

**Plan review:** Agent technical review: Pallium architect's GO for the ACK candidate read removal, recorded in the canonical roadmap's Shared Relay work section.

**Approvals:** Not required at this risk level.

**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

The baseline and three settlement routes were traced before implementation. The callback must keep the existing Hermes fallback cleanup before the guard.

The new 12-case suite failed on the unchanged runtime at the read-count assertion in every case. Added the exact runtime guard after release handling.

## Evidence

- Baseline `6b756d7b`: all 12 new cases observed exactly one unused read.
- Candidate: 54 passed across the MCP lifecycle file and the focused cleanup, active rearm, scope move and stale-proof controls. Both active reply runtimes still wake the next delivery.
- Eight more active-wake controls passed: failed token/receipt ACK callback recovery through the Codex native fence, exact Claude frame admission across restart, and Stop recovery of an existing frame intent before pickup. These use simulated native transport and do not cover an intent that could not be published.
- Local Redline: gray/watch, with no boundary or protected-contract change. Agent Workflow check: clean.
- The pull-only restart controls for both runtimes also passed. Losing the receipt ACK response and retrying after expiry preserved the settlement time. A late reply produced one return delivery on attempt one.
- Fast-forwarded `fix/relay-unused-ack-candidate` from `6b756d7b` to `dd1c6480`. Only role guidance and its record changed upstream. Reviewed blobs: `app/dependencies.py` `6f63e628`, capacity tests `15c586b8`, lifecycle tests `707dd4ce`. Import boundaries passed, Redline reported GRAY and the workflow check passed with that verdict.
- #495 has merged. The reviewed patch applied cleanly on `f0fa5b4d`; the new base has callback and test changes around it. The refreshed MCP lifecycle and durable runtime fallback checks passed 50 cases in 71.4 seconds. Full validation remains off-machine.

## Result review

Agent technical review: independent architect, PASS on 2026-12-29.

Reviewed revision: `f0fa5b4d` plus callback blob `e13366a5b62cce483a4b506b93fc15d0411527a7`.

Verification adequacy: two independent HTTP/SQLite controls disabled the due sweep. Atomic replies from OpenCode and Hermes produced no unused candidate read, signaled the exact OpenCode recipient through its wait, and left the exact sibling claimable once. Existing active-runtime cleanup and wake rearm remain reachable.
