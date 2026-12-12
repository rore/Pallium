# Reduce repeated reviews and CI runs

<!-- agent-workflow:start -->
**Outcome:** Pallium teams avoid duplicate requests, status traffic and unnecessary CI runs.
**Target:** Pallium role guidance
**Scope:** Revise the manager, developer and architect guides.
**Constraints:** Keep ownership, approvals, review independence, required checks and incident priority intact.
**Completion criteria:** One requester per review, concise handoffs, reuse of valid evidence and local preflight before batched pushes are explicit.
**Requirement baseline:**
{"source":"work-record-initial","outcome":"Pallium teams avoid duplicate requests, status traffic and unnecessary CI runs.","scope":"Revise the manager, developer and architect guides.","constraints":"Keep ownership, approvals, review independence, required checks and incident priority intact.","completion_criteria":"One requester per review, concise handoffs, reuse of valid evidence and local preflight before batched pushes are explicit."}
**Relationships:**
{"schema_version":1,"sources":[],"pull_requests":["https://github.com/rore/Pallium/pull/481"]}
**Risk:** Routine
**Complexity:** Simple
**Reason:** Blue guidance and record paths only. No change in authority.
**Approach:** Replace overlapping instructions with defaults for dispatch, review and publication.
**Verification:** Walk through duplicate review, follow-up and record-only push cases. Run the governance lane, workflow check and diff check.
**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

`roles/manager.md`, `roles/developer.md` and `roles/architect.md` share the work. Specialist developers already inherit the developer guide.

The manager accepted the coordination defaults. The developer requests each review unless the manager takes it on. Repeat requests use the existing verdict and revisit affected risks. Local record updates still happen at transitions; publication batches them with the work.

## Evidence and review

Governance lane: 140 passed. Redline: blue, no import violations. Diff check passed. Role guidance only; required checks and approvals still apply.

Assignments link the shared developer guide even when a developer has no mapping. No role mappings or permissions change.
