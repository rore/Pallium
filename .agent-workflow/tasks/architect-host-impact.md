# Keep Pallium lightweight

<!-- agent-workflow:start -->
**Outcome:** The architect considers host responsiveness and realistic growth in every design and review.
**Target:** Pallium architect guidance
**Scope:** Update roles/architect.md.
**Constraints:** Preserve the simplest correct solution rule and existing responsibilities.
**Completion criteria:** The guide calls for fast operation at realistic loads, minimal host impact and evidence before adding complexity.
**Requirement baseline:**
{"source":"work-record-initial","outcome":"The architect considers host responsiveness and realistic growth in every design and review.","scope":"Update roles/architect.md.","constraints":"Preserve the simplest correct solution rule and existing responsibilities.","completion_criteria":"The guide calls for fast operation at realistic loads, minimal host impact and evidence before adding complexity."}
**Relationships:**
{"schema_version":1,"sources":[],"pull_requests":["https://github.com/rore/Pallium/pull/480"]}
**Risk:** Routine
**Complexity:** Simple
**Reason:** Both paths are blue. This edits guidance only.
**Approach:** Add one review principle beside the existing simplicity rule.
**Verification:** Check the mapped guide against the requested principles, run the governance lane and verify workflow compliance.
**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

Only `roles/architect.md` and this record are in scope.

## Evidence and review

The mapped architect guide now pairs simplicity with realistic growth and low host impact, including idle resource use. The one-bullet diff preserves existing responsibilities. The governance lane passed all 140 tests. Import boundaries, Redline and `git diff --check` passed.
