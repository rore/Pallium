# Restore OpenCode enrollment when a wake wait's token is replaced

Parent: [Harden Relay wake reliability](../../roadmap/features/harden-relay-wake-reliability.md).

<!-- agent-workflow:start -->
**Outcome:** A quiet OpenCode session whose enrollment vanished during a service restart can receive addressed wake hints again when a sibling obtains a replacement wait token.
**Target:** `fix/opencode-wait-reconnect` from `9907b04500c12cd113d0f14d61c7c5e72ce04323`.
**Scope:** V2 OpenCode wait response handling and focused caller tests.
**Constraints:** Keep the existing coalescing, backoff, disposal, and custody checks. No periodic re-enrollment, server or purge changes, native or live activity, full suite, commits or publication. Keep #495 and the separate 2.6.7 candidate frozen.
**Completion criteria:** When a parked old wait completes after a replacement token arrives, one bounded enrollment pass restores the missing quiet route and its next addressed poll. A valid old hint for a previously enrolled chat is dispatched once. No extra pass follows an unchanged token, no repair starts after disposal, and unresolved custody remains held.
**Requirement baseline:** {"source":"Architect's changed-token implementation assignment, 2026-12-23","outcome":"A quiet OpenCode session whose enrollment vanished during a service restart can receive addressed wake hints again when a sibling obtains a replacement wait token.","scope":"V2 OpenCode wait response handling and focused caller tests.","constraints":"Keep the existing coalescing, backoff, disposal, and custody checks. No periodic re-enrollment, server or purge changes, native or live activity, full suite, commits or publication. Keep #495 and the separate 2.6.7 candidate frozen.","completion_criteria":"When a parked old wait completes after a replacement token arrives, one bounded enrollment pass restores the missing quiet route and its next addressed poll. A valid old hint for a previously enrolled chat is dispatched once. No extra pass follows an unchanged token, no repair starts after disposal, and unresolved custody remains held."}
**Relationships:** {"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}
**Risk:** Elevated
**Complexity:** Simple
**Reason:** Unclassified integration paths; the wait loop coordinates concurrent enrollment and addressed dispatch, with no custody or server changes.
**Discovery:** A sibling can publish a fresh token while the previous wait completes. Only a decoded 401 currently requests recovery, so an otherwise successful wait can leave the quiet route unmapped.
**Material assumptions:** A different token marks a different hub lifetime. Same-token purge and the December 23 incident are separate.
**Plan:** Reuse the reviewed runtime. At the common completion point, request the existing enrollment pass for a decoded 401 or a replacement token. Keep all eight targeted cases with explicit scenario options. Model the valid hint as one selected by the prior hub for an enrolled chat and delivered after restart; keep the quiet original separate.
**Verification plan:**
- Replacement token restores the quiet route and preserves usable old hints → isolated caller baseline and candidate comparisons.
- Wait backoff, coalescing, disposal, and held custody → focused controls and the affected Node caller file.
- Exact scope and review readiness → runtime hash, syntax, diff, and local Agent Workflow checks.
**Plan review:** Agent technical review: architect GO on scratch runtime SHA-256 `eca16d9ad5669197579a3709b1e799766a92d0b2b77c4f89fb6f2a066ef617ca` and frozen diff `ed87b629ccb1ddfff9796e9c3c09b14b71760a93e6c062bf0cd3846c4a19174b`, with one explicit fixture realism correction. Independent result review remains required.
**Approvals:** Not required at this risk level.
**State:** Blocked
<!-- agent-workflow:end -->

## Implementation

The wait loop requests the existing coalesced enrollment pass after handling the completed wait. Valid hints are queued before recovery; invalid responses keep their backoff. The current token is checked after that backoff, and disposal prevents a follow-up pass.

The valid-hint fixture now enrolls a separate chat in the old hub and selects its hint before the second restart. It delays that response until a sibling publishes the replacement token. The original quiet chat is not named in the response and needs the enrollment pass to receive its own later hint.

## Evidence

- The runtime matches the architect-reviewed scratch runtime byte-for-byte as LF Git content (`eca16d9ad5669197579a3709b1e799766a92d0b2b77c4f89fb6f2a066ef617ca`).
- With the same test file and unchanged `9907b045` runtime, five replacement-token cases failed at the missing quiet route; eight controls passed. The candidate passed all 13 selected tests. This includes all eight new cases, both existing late-401 cases, and adjacent discovery/reconnect controls.
- Node syntax and Git diff checks passed. The checks use the real caller with synthetic transport and host responses. They do not qualify the native host or identify the December 23 incident cause.
- The guarded affected-file runs did not finish within their watchdogs. The candidate had no reported test failures before cutoff; the baseline reported the five expected reconnect failures. The isolated `first exact context fails closed: prior-ambiguous` case reports `ok` but its process does not exit on either revision. The teardown cause is unverified. Full caller verification remains open; no unrelated fixture change was made.
- Import-linter reported no violations; Redline classified the change Elevated with no additional checkpoints. Local implementation-readiness checks passed. The PR-history baseline check requires a base and committed head; neither a commit nor a PR was part of this task. Independent result review remains open.

The isolated `fix/opencode-wait-reconnect` worktree retains the uncommitted candidate for review and resuming the caller-file check. The shared #495 and 2.6.7 checkouts were not edited.
