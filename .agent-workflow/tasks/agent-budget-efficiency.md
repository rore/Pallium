# Use the cheapest capable model for Pallium work

<!-- agent-workflow:start -->
**Outcome:** Pallium agents use the cheapest capable model for each task.
**Target:** Repository-wide guidance in AGENTS.md.
**Scope:** Add one standing rule to AGENTS.md and track it in this Work Record.
**Constraints:** Preserve user-selected session settings, permissions, and required review and verification.
**Completion criteria:** AGENTS.md directs agents to use lower-cost models for work they can handle as well or better and reserve expensive reasoning for work that needs it.
**Requirement baseline:**
{"source":"User request for a standing repository rule on budget efficiency","outcome":"Pallium agents use the cheapest capable model for each task.","scope":"Add one standing rule to AGENTS.md and track it in this Work Record.","constraints":"Preserve user-selected session settings, permissions, and required review and verification.","completion_criteria":"AGENTS.md directs agents to use lower-cost models for work they can handle as well or better and reserve expensive reasoning for work that needs it."}
**Relationships:**
{"schema_version":1,"sources":null,"pull_requests":["https://github.com/rore/Pallium/pull/473"]}
**Risk:** Elevated
**Complexity:** Simple
**Reason:** AGENTS.md is shared agent guidance outside the documentation exemption and has no blue-zone rule.
**Discovery:** The manager guide points to Collection for cost and dispatch. AGENTS.md has no repository-wide model cost rule.
**Material assumptions:** This is a rule for choosing and delegating work. It does not set or change any model, effort, permission, or review requirement.
**Plan:** Add one bullet next to the rule about choosing the smallest valuable slice. Use the existing authorized helpers and settings.
**Verification plan:**
- Standing rule and preserved settings → inspect the final wording and diff.
- Repository compliance → run the change selector and its governance checks.
**Plan review:** Agent technical review: independent plan review on the proposed AGENTS.md bullet. Approved the scope, preservation of session settings and required checks, and governance verification plan.
**Approvals:** Not required at this risk level.
**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

Added one repository-wide rule in `AGENTS.md`. The reviewed wording is
unchanged from the original edit based on `cb26876e`.

## Evidence

The change selector chose the governance lane for `AGENTS.md` and this record.
All 140 selected checks passed in `tests/test_test_plan.py`,
`tests/test_ci_workflow.py`, and `tests/test_agent_workflow_ci.py`.
`git diff --check` passed. The local Agent Workflow check was clean
with a fresh Redline verdict for both changed paths.

## Result review

Agent technical review: Independent review approved the final wording and diff
subject to the governance checks above. The rule preserves existing session
settings and required checks.
Reviewed revision: `cb26876e` plus the one-bullet `AGENTS.md` diff.
Verification adequacy: Governance checks and inspection cover this
instruction change. Adoption in future sessions has not been measured.
