# Pause OpenCode wake polls during local Relay recovery

<!-- agent-workflow:start -->
**Outcome:** Remove OpenCode's background polls from the local writer so ordinary Relay operations can proceed during the incident.
**Target:** Installed `9ddc42dd`, the OpenCode wake HTTP route.
**Scope:** A reversible local-only pause of the `poll` verb before worker admission and an isolated HTTP regression. No plugin reload, data migration, or change to other verbs.
**Constraints:** The user authorized temporary passive operation. Keep ordinary turn, send, ACK and reply paths. Automatic OpenCode wakes and any poll-based proof stop during containment. Preserve data and configuration; roll back by returning to `9ddc42dd` and restarting by the wrapper.
**Completion criteria:** A poll returns explicit unavailability without entering the writer. Ordinary pickup completes the exact delivery once. The installed service returns all three health checks and existing custody is preserved.
**Requirement baseline:** {"source":"User authorized temporary passive containment during the production incident","outcome":"Remove OpenCode's background polls from the local writer so ordinary Relay operations can proceed during the incident.","scope":"A reversible local-only pause of the `poll` verb before worker admission and an isolated HTTP regression. No plugin reload, data migration, or change to other verbs.","constraints":"The user authorized temporary passive operation. Keep ordinary turn, send, ACK and reply paths. Automatic OpenCode wakes and any poll-based proof stop during containment. Preserve data and configuration; roll back by returning to `9ddc42dd` and restarting by the wrapper.","completion_criteria":"A poll returns explicit unavailability without entering the writer. Ordinary pickup completes the exact delivery once. The installed service returns all three health checks and existing custody is preserved."}
**Risk:** High
**Complexity:** Simple
**Reason:** The guarded HTTP route changes the response for one established verb and suppresses native wake.
**Discovery:** Stock V2 config has no passive mode. Its poll calls share one verb with proof polls, while ordinary pickup uses `/relay/turn`. Refuse only poll before its runner; never represent the refusal as stale registration or a successful empty read.
**Material assumptions:** Temporary loss of automatic OpenCode wake is authorized; this containment is not the permanent fix.
**Plan:** Invoke Agent Workflow before edits. Add the one HTTP guard, prove no admission for poll and exact ordinary pull/ACK in a disposable in-process service, and place the reviewed commit in the clean installed clone. Restart with the supported wrapper after a fresh paired backup and check availability and custody.
**Verification plan:** Poll refusal before writer and ordinary pickup/ACK → isolated exact HTTP test. Production availability and custody → all three health paths, configuration hashes, and retained Relay readback.
**Plan review:** Independent scout found no blocker to a 503 before `_relay_call`. Proof polls also stop; do not infer completion from missing proof. Tests run only on the disposable app; installed health and custody reads are operational verification.
**Approvals:** User approved the proposed temporary pause of unattended OpenCode wakes to protect local service.
**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

Isolated HTTP regression passed in 2.42 s. Both poll variants were refused
before the writer and ordinary pull returned the exact payload with one
durable ACK. Both fresh production backup copies passed `quick_check`;
all 12 configuration hashes matched. This incident branch intentionally
pauses polling and is not suitable for publication as the permanent fix.

## Result review

Agent technical review: independent scout verified the actual route guard
and the unchanged ordinary Relay path.

Reviewed revision: `9ddc42dd` plus the local guard and focused HTTP regression.

Verification adequacy: the focused test covers both request variants, writer
exclusion and exact ordinary pull and ACK. No production test was run.
