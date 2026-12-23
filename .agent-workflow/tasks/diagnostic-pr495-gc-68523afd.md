# Correlate Relay acquisition stalls with GC

<!-- agent-workflow:start -->
**Outcome:** Determine whether GC overlaps Relay writer acquisition failures in the full hosted Linux selection.
**Target:** One disposable diagnostic branch testing candidate `77b547a96ea9f2a4c8e01a724fdccc6627f76057`, tree `68523afd672f404bf22df8503a8eee9d63a5dfbb`.
**Scope:** A supplemental hosted workflow, a test-only observer, and this record.
**Constraints:** Preserve both Linux lanes, four workers, full manual selection, assertions, and deadlines. No forced GC in hosted tests, required CI change, release publication, or live operation. Capture timings, not message bodies or configuration.
**Completion criteria:** Both jobs report exact candidate and observer identities, dependencies, pytest status, JUnit and console output. Failed tests report bounded acquisition and GC evidence, or an explicit coverage gap.
**Requirement baseline:** {"source":"roadmap/features/harden-relay-wake-reliability.md","outcome":"Determine whether GC overlaps Relay writer acquisition failures in the full hosted Linux selection.","scope":"A supplemental hosted workflow, a test-only observer, and this record.","constraints":"Preserve both Linux lanes, four workers, full manual selection, assertions, and deadlines. No forced GC in hosted tests, required CI change, release publication, or live operation. Capture timings, not message bodies or configuration.","completion_criteria":"Both jobs report exact candidate and observer identities, dependencies, pytest status, JUnit and console output. Failed tests report bounded acquisition and GC evidence, or an explicit coverage gap."}
**Risk:** Elevated
**Complexity:** Simple
**Reason:** Temporary GitHub-hosted workflow and timing instrumentation, outside the required workflow and application code.
**Discovery:** Manual run 51396062367 failed on both Linux lanes. Retained logs show setup deadline failures in multiple acquisition phases. The client fixture already arms the application observer in GitHub Actions.
**Material assumptions:** The hosted image and dependency resolution can drift. Log actual versions; do not infer causation from overlap or infer absence from an incomplete trace.
**Plan:** Reuse the archived first-failure reporter. Wrap the installed acquisition callable after the client fixture starts. Retain recent refusals, the first refusal and slowest acquisition, and bounded completed or in-progress GC intervals. Restore wrappers and remove the GC callback before client teardown. Check cleanup, partial GC, and failure preservation offline before dispatch.
**Verification plan:** Validate the workflow and clean source identity. Exercise complete and partial GC, overlap, eviction, setup failure, exception propagation, and teardown with synthetic controls. Compare hosted refusal phases and retain coverage limitations.
**Plan review:** Agent technical review: independent reviewer approved the isolated diagnostic subject to preserving existing instrumentation, keeping partial and evicted GC data explicit, and recording fixture, attempt, runner and exit provenance.
**Approvals:** Not required at this risk level.
**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation and verification

The supplemental workflow uses separate candidate and diagnostic checkouts. It runs the exact manual Linux pytest command with one additional observer plugin. The plugin uses the archived failure reporter and wraps the existing acquisition callable without replacing the candidate's own observer. Fixture finalizers remove the GC callback and restore the wrapper before client teardown.

Workflow scoping and YAML, Bash and Python syntax checks passed. A disposable offline smoke test preserved the original acquisition refusal and verified same-thread and partial other-thread GC intervals, ring eviction, cleanup order, attempt limits, and failure reports for a client setup failure, an unobserved test, and an attached test. The three deliberate failures retained their original status and produced distinct artifacts.

## Result review

Agent technical review: Independent diagnostic reviewer gave GO after stage extraction was guarded and restricted to the existing plain-string acquisition stages.

Reviewed revision: Observer SHA-256 `3e50b154e457ef66d6002111d4595521d3954a7dfb83227d35913988b47617a5`; workflow SHA-256 `5630149b3e08359774c10d6431da8b9a073863a825c669b0b47fc69495dfe7fb`.

Verification adequacy: Offline smoke also preserved the original exception when its stage accessor failed, and excluded untrusted stage text. Diagnostic-scoped Redline found gray paths, no boundary violations and no additional checkpoint. This supports dispatch only. The hosted result can correlate overlap; it cannot establish causation or qualify the release.
