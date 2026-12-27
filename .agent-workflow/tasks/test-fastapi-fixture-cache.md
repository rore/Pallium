# Release closed fixture apps from FastAPI classifier caches

<!-- agent-workflow:start -->
**Outcome:** Closed apps created by the shared pytest client fixture are no longer retained by FastAPI's callable-classification caches.

**Target:** `tests/conftest.py` client teardown.

**Scope:** Clear the three known FastAPI classifier caches after the client and app resources close.

**Constraints:** No change to production, dependencies, GC, worker count, test selection, assertions, or deadlines. Older FastAPI versions without those caches still work.

**Completion criteria:** The closed-app retention control passes on the changed fixture, the missing-cache path remains safe, and the required hosted checks run unchanged.

**Requirement baseline:**
{"source":"roadmap/features/harden-relay-wake-reliability.md","outcome":"Closed apps created by the shared pytest client fixture are no longer retained by FastAPI's callable-classification caches.","scope":"Clear the three known FastAPI classifier caches after the client and app resources close.","constraints":"No change to production, dependencies, GC, worker count, test selection, assertions, or deadlines. Older FastAPI versions without those caches still work.","completion_criteria":"The closed-app retention control passes on the changed fixture, the missing-cache path remains safe, and the required hosted checks run unchanged."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:** Routine

**Complexity:** Simple

**Reason:** One test fixture teardown change. Redline classifies test fixtures as blue.

**Approach:** Add available cache clear methods as the first callbacks on the fixture's existing LIFO teardown stack, so they run after resource cleanup. Do nothing for caches absent on older versions.

**Verification:** Run the disposable weak-reference control through `test_atomic_reply_from_claimed_state` on the unmodified and changed fixture. Run the journey with older FastAPI through the same changed fixture. Run the normal full hosted checks.

**State:** Blocked
<!-- agent-workflow:end -->

## Evidence

On `dd1c6480`, the architect's isolated FastAPI 0.168.4 control passed ten atomic-reply journeys per arm. Nine closed app graphs survived a full collection without cache cleanup; none survived with cleanup. That experiment used a teardown observer, so verification of the fixture itself is separate.

The actual fixture change (`tests/conftest.py` blob `0cae43a3`) passed the same isolated comparison on Python 3.13.14. All three arms completed ten atomic-reply journeys. With FastAPI 0.168.4, the unchanged fixture retained nine closed app graphs and the changed fixture retained zero. With FastAPI 0.138.1, all three caches were absent and the changed fixture retained zero. Forced collection was used only by the disposable measurement. Local import boundaries, Redline and Agent Workflow passed. The selector requires the full non-slow suite; hosted validation is pending.

The architect reviewed exact fixture blob `0cae43a37ba7d62fdbcf74082b37b914d57d019d` and cleared it for hosted validation. The comparison removed the observer's cache-clearing callback so only the fixture performed cleanup. Reuse that result.

[PR #504's first hosted run](https://github.com/rore/Pallium/actions/runs/52082245958) passed Windows smoke and failed both Linux jobs. Python 3.12 stopped in a Codex MCP idle recovery test; Python 3.13 stopped in a Claude close-setup assertion and a Codex partial-ACK setup send returning `relay_busy`. The two Codex tests do not use the changed fixture. The Claude test uses that fixture, but its failed assertion occurs before that test's teardown. All three nodes passed on both Python versions in the archived #502 PR and subsequent `main` reports. This does not prove that earlier fixture teardowns had no effect. The isolated Windows comparison did not reproduce the hosted failures: two Python 3.13 nodes passed on both inputs, the third was invalidated by the diagnostic process guard, and the Python 3.12 probe skipped during collection.

The test fixture is unchanged in the conflict-free composition with `main` at `b3feba53`. Run the normal required checks on the current composition. Keep GC, assertions, workers and deadlines unchanged.
