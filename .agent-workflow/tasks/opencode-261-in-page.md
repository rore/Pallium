# Qualify in-page OpenCode 2.6.1 wake recovery

<!-- agent-workflow:start -->
**Outcome:** Qualify the existing in-page recovery on released OpenCode 2.6.1 for held same-owner and replacement wakes.
**Target:** `fix/opencode-261-in-page` at `1d6b5c51`; the wake plugin and Relay writer match `07b87a18`.
**Scope:** Verify the 2.6.1 stock evidence contract, then qualify only the existing exact in-page proof for this release.
**Constraints:** Do not expand outside-page support, change the proof or writer checks, patch the host, modify installed state, resend, restart, publish, or run a broad local suite. Product edits require review and task-owner approval.
**Completion criteria:** The stock baseline holds an issued nonterminal wake and an exact queued successor at pending/0. A qualified candidate settles the exact old anchor using its own first typed idle. The original successor reaches the provider once, with one marked input, durable delivered/1, and its first successful idle without replay or a nudge. Cover same-owner and replacement paths, including lost admission. Outside-page and invalid evidence remain held.
**Requirement baseline:** {"source":"December 17 urgent stock 2.6.1 in-page qualification handoff","outcome":"Qualify the existing in-page recovery on released OpenCode 2.6.1 for held same-owner and replacement wakes.","scope":"Verify the 2.6.1 stock evidence contract, then qualify only the existing exact in-page proof for this release.","constraints":"Do not expand outside-page support, change the proof or writer checks, patch the host, modify installed state, resend, restart, publish, or run a broad local suite. Product edits require review and task-owner approval.","completion_criteria":"The stock baseline holds an issued nonterminal wake and an exact queued successor at pending/0. A qualified candidate settles the exact old anchor using its own first typed idle. The original successor reaches the provider once, with one marked input, durable delivered/1, and its first successful idle without replay or a nudge. Cover same-owner and replacement paths, including lost admission. Outside-page and invalid evidence remain held."}
**Relationships:** {"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:fix-opencode-plugin-reliability"}],"pull_requests":[]}
**Risk:** High
**Complexity:** Moderate
**Reason:** Extending native proof eligibility can transfer existing issued custody. A qualitative change to history ordering or context behavior could make it unsafe.
**Discovery:** Managed installed 2.6.1 is confirmed by the owner. The recorded incident had separate expired owners, issued/admitted nonterminal wakes and their exact first idles inside the newest 200; effective context omitted each old marker and corroborated its idle. Both original wakes had already ACKed through ordinary use. `IN_PAGE_HOSTS` gates same-owner proof and a separate exact 2.5.1 check gates successor proof. #484 remains separate.
**Material assumptions:** Stock 2.6.1 exposes the expected bounded ordered page, exact wake marker and first typed idle, and corroborating usable native context. If the host differs, hold custody and report the precise incompatibility. Test with a verified released binary, isolated profile and databases, and loopback-only disposable listeners.
**Plan:**
- Reuse the #482 real-HTTP harness. Run the replacement baseline on stock 2.6.1 using unchanged runtime bytes. Check admitted pending custody, exact ordered history and idle, controlled context omission, and exact custody refusal. Record any API difference rather than synthesizing data.
- If the evidence contract holds, add exact 2.6.1 eligibility at the two in-page entry points. Preserve 2.5.1-only successor outside-page eligibility when integrated with #484. Keep the binding, revocation, lease and proof fields unchanged.
- Review the measured plan independently and obtain scoped approval before product edits. Rerun only affected qualification nodes. The manager owns source integration and any installed test.
**Verification plan:**
- Exact baseline and native proof shape → stock PID/version and release digest, fresh real history reads, exact custody 409 and pending/0 with no replay.
- Same-owner and replacement recovery → #482 stock provider/ACK/first-idle oracles and admission-lost case with separate test stores.
- Invalid or outside-page evidence → focused negative control and inspect exact gating against #484 without modifying that branch.
**Plan review:** Agent technical review: December 17 independent architecture GO to human approval after the stock baseline passed. The standalone successor gate may admit exactly 2.5.1 and 2.6.1. The same-owner in-page set may add exactly 2.6.1. Preserve the separate outside-page version fence and all current custody checks. No #484 edits are in scope.
**Approvals:** Approved by user 2026-12-20: "Approve in-page fix (Recommended)". The task owner accepted the exact reviewed standalone result on December 21: "Accept and publish (Recommended)". This second decision covers normal PR publication and hosted checks. Merge, installation and restart require a separate decision.
**State:** Ready for review
<!-- agent-workflow:end -->

## Qualification

Read-only rollout evidence supplied by the manager identifies the installed failure. Reuse prior #482 and #484 receipts for their own versions. The first local comparison uses only the stock harness and unchanged product bytes on the separate branch.

The Windows x64 2.6.1 release package matched its published SHA-512. The executable SHA-256 was `721a50a74930e6a51b15b149e53d610bf3e6f85bad5f7db87ad357852f30a463`. The isolated baseline used the same OpenCode plugin blob (`006db926653e44b4c633d20dbc87a81c87a5cb94`) as the installed revision and passed in 54.50 s (one test, zero skips). The original wake ACKed at `delivered/1`; two authenticated newest-page reads agreed through its exact first successful idle. Context corroborated that idle, and the fixture hid only the old marker from the plugin's context view. The replacement received the exact custody 409 and left the original queued successor at `pending/0`, with no proof enrollment or replay. This establishes the hold and ordered-history contract under controlled omission; it does not qualify the candidate or demonstrate organic compaction.

Composition note for #484: the successor outside-page branch accepts a hint after a full page omits the marker. Extending its registration gate alone would also authorize that branch on 2.6.1. Any later integration must separately require the already measured host version before successor exact reads, even if Relay supplies a syntactically valid hint. Do not edit #484 here.

The standalone branch has no successor outside-page branch. Its current exact successor version gate must admit 2.6.1 for the reviewed in-page replacement scenario to run. Keep that gate exact to 2.5.1 and 2.6.1; do not substitute the broader same-owner set. In a future #484 integration, keep the separate successor outside-page gate exact to 2.5.1.

## Implementation

The scoped approval is recorded before the product edit. Change only the two version checks in `integrations/opencode/.opencode/plugins/pallium-v2.mjs`. Reuse the stock fixture for three positive 2.6.1 cases and the controlled HTTP fixture for invalid and outside-page evidence under both ownership paths.

The four controlled 2.6.1 cases passed in 12.84 s. Both ownership paths read real-time fixture evidence and held custody on a changed prefix or a missing in-page anchor. They recorded no exact history lookup or accepted settlement, retained the exact old wake, and left the successor at `pending/0`. `node --check` and `git diff --check` passed. The full lane is selected for later hosted integration; only focused local checks are authorized.

All three isolated stock positives passed (174.31 s, zero skips): same owner, admitted replacement, and replacement after lost admission. Each settled the exact old anchor at its first successful idle and woke for the original queued successor: one marked input, exact provider payload once, one durable ACK (`delivered/1`), and first successful idle, with no replay or nudge. The fixture controls omission of the old context marker. All three fixture copies match plugin blob `05f0e5dd8ef6d342aff8ef2b90ebd0d1678afdeb`; stock test blob `b57a9a9c5a9ebc4c538f008f017fd61c6772ab12`. The controlled evidence uses test blob `768ec75e38202af798409d06b995457777d911fb`. No disposable OpenCode process remained.

Two controlled 2.5.1 compatibility cases passed (same-owner and replacement while a sibling enrolls). Import-linter passed; Redline classified the whole change GRAY with no boundary violations. The existing High-risk classification still applies because the new version can participate in custody transfer.

## Result review

Agent technical review: December 21 independent conditional GO for the exact candidate. The reviewer found no code or coverage blockers; the three passing stock cases meet the condition.

Reviewed revision: base `1d6b5c51746f9256fc733e28a2eb8089927b80b5` and the three exact blobs above.

Verification adequacy: The passing controlled checks reach both history paths and preserve exact held custody for invalid and outside-page evidence. The baseline and stock positives establish ordered-history recovery under controlled omission. The task owner accepted the exact reviewed snapshot for publication; required hosted checks and installed acceptance remain outstanding.
