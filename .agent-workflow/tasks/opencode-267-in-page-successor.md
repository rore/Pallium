# Settle held OpenCode 2.6.7 wakes after compaction

<!-- agent-workflow:start -->
**Outcome:** An issued, admitted and delivered OpenCode 2.6.7 wake settles after compaction hides its marker, so the next queued message wakes the session.
**Target:** `fix/opencode-267-in-page-successor` from `9907b045`; the V2 OpenCode plugin.
**Scope:** Admit exactly 2.6.7 to the existing same-owner and replacement in-page history proofs. Require the replacement's proof to name the exact input the Relay writer holds.
**Constraints:** Keep outside-page gates, ownership, binding, rechecks, revert and conflict handling unchanged. No release by ACK alone, blanket version support, steering, new timer or idle scan. No host launch, full suite, commit, push or live change. Do not edit the #495 worktree.
**Completion criteria:** Unchanged code leaves the wake nonterminal and its successor pending/0. The candidate settles the exact old wake for the same owner and for a replacement, then delivers the original successor once. Changed, missing, outside-page and reverted evidence, and a missing or mismatched held input, keep custody.
**Requirement baseline:** {"source":"December 23 architect assignment for the permanent OpenCode 2.6.7 fix","outcome":"An issued, admitted and delivered OpenCode 2.6.7 wake settles after compaction hides its marker, so the next queued message wakes the session.","scope":"Admit exactly 2.6.7 to the existing same-owner and replacement in-page history proofs. Require the replacement's proof to name the exact input the Relay writer holds.","constraints":"Keep outside-page gates, ownership, binding, rechecks, revert and conflict handling unchanged. No release by ACK alone, blanket version support, steering, new timer or idle scan. No host launch, full suite, commit, push or live change. Do not edit the #495 worktree.","completion_criteria":"Unchanged code leaves the wake nonterminal and its successor pending/0. The candidate settles the exact old wake for the same owner and for a replacement, then delivers the original successor once. Changed, missing, outside-page and reverted evidence, and a missing or mismatched held input, keep custody."}
**Relationships:** {"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:fix-opencode-plugin-reliability"}],"pull_requests":[]}
**Risk:** High
**Complexity:** Simple
**Reason:** The change lets one more host version transfer existing issued custody. Wrong evidence could release a wake that is still queued.
**Discovery:** `IN_PAGE_HOSTS` gates the same-owner proof and a separate version check gates the replacement proof. Both refuse 2.6.7. The architect's read-only 2.6.7 history showed the marker, a compaction, then the first succeeded idle with no other user input; effective context kept that idle but not the marker. The host reports only a version, with no history capability or contract number, so a version-free check cannot be demonstrated.
**Material assumptions:** Stock 2.6.7 keeps a newest-first contiguous page. The evidence is the architect's read-only host observation and local installed result, not a new native run. If the page differs, the existing shape checks hold custody.
**Plan:**
- Add 2.6.7 to the in-page set and to the replacement gate that already requires a held input.
- On 2.6.7, refuse a replacement candidate that is absent or is not the held input. This also closes the outside-page branch for that version.
- Reuse the controlled HTTP fixture. Run it on unchanged code first, and extend its two positives through delivery of the successor.
**Verification plan:**
- Stall and recovery → the same two cases fail on unchanged code and pass on the candidate, through real plugin, HTTP and database state.
- Held custody → 2.6.7 negatives for both ownership paths, asserting the old wake is nonterminal and the successor is pending/0.
- Other versions → the complete existing stock-history file; the unknown-version control moves to 2.6.8.
**Plan review:** Agent technical review: independent retrospective §9.4 GO on the permanent stock 2.6.7 in-page component of `e4b032f5`, reported December 26, 2026, after implementation. Hold custody if the stock page contract or exact in-page proof cannot be established. See the [release review](../../roadmap/features/harden-relay-wake-reliability.md).
**Approvals:** Approved by user 2026-12-27T11:20:05.149895Z: "i approve all that is needed for fixing and closing these prs". The owner reaffirmed that authorization after this exact component was presented. The current disposition covers OpenCode 2.6.7 in-page recovery only when the proof matches the held input exactly; missing, mismatched or outside-page proof retains custody. This records a post-implementation disposition. No pre-implementation approval was found.
**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

Three plugin conditions changed: the in-page version set, the replacement version gate, and one refusal when the page's settled wake is not the held input. The fixture now adds a compaction row for 2.6.7 and follows both positives through delivery of the successor.

## Evidence

- Unchanged plugin: `267-in-page` and `r267-peer` fail with "admitted wake held" and "custody held". At this base the replacement control `r266-unknown` used 2.6.7 and asserted a nonterminal wake with its successor pending/0; that control now uses 2.6.8.
- Candidate: all 13 new cases pass. Both positives settle the exact old wake, then deliver the original successor once: two distinct prompts, one ACK each, delivered/1 and the successor's own idle.
- Eleven negatives keep custody: changed prefix and outside page for the same owner; changed, stale, intervening input, missing idle, changed idle, revert, outside page, missing hint and bad hint for a replacement.
- Removing the held-input refusal makes `r267-stale` and `r267-outside` fail.
- The complete stock-history file passes (133) and the wake-on-send file passes (19, one slow test deselected). A later fixture edit affects only 2.6.7 cases; those 13 were rerun.
- `node --check` and `git diff --check` pass.

## Remaining gaps

- No native 2.6.7 host was launched for this change. The queued-stale file contains only slow native tests and was not run.
- Full non-slow validation and exact-head checks are tracked in the integration Work Record. The component result review below does not qualify the combined release.
- Support stays version-listed. An unlisted later release holds custody again until it is measured or the host publishes a history contract.
- Outside-page wakes on 2.6.7 remain held.

## Result review

Agent technical review: [Independent technical GO](../../roadmap/features/fix-opencode-plugin-reliability.md) confirmed the exact held-input check and preserved refusals for outside-page proof and unknown host versions.

Reviewed revision: Permanent component diff on `9907b045`, SHA-256 `b1d7db5394a4b5818b393ef9feaadc8f173e48878743e168e01d9e91fd491d42`.

Verification adequacy: The 13 focused, 133 stock-history and 19 wake-on-send passes apply to the reviewed component inputs. The final integrated runtime and its combined witness are tracked in the [integration Work Record](opencode-495-integration.md).
