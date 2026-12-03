# Give a marked Claude wake turn's claim a 3 s timeout

<!-- agent-workflow:start -->
**Outcome:** When a marked Claude wake turn's claim is answered late, but within 3 s, the model still receives the exact payload, the delivery is acknowledged once, and the wake reservation is released, with no human input.
**Target:** Claude UserPromptSubmit hook (`integrations/claude-code/hooks/user_prompt_submit.py`).
**Scope:** Use a 3 s per-request timeout for the UserPromptSubmit relay turn only when the prompt is the marked wake notice. Add regression tests.
**Constraints:** Typed prompts keep 0.75 s. No blind retry and no new claim protocol. A lost answer, or one slower than 3 s, still waits for a natural turn. Keep exact ACK custody, busy-only replay, and no repeated wake. Stay within the UserPromptSubmit deadline. Moving-Stop timeout (#457), legacy Stop pickup, and #450 are out of scope.
**Completion criteria:** With claim turns answered after 1.2 s, stock Claude's marked wake turn shows the exact payload to the model, which acts on it; the delivery ends delivered/1 with one ACK; the row returns to idle; and the wake turn's first native Stop succeeds. Before the fix, the same setup commits the claim without emitting the payload. A typed prompt's late claim still uses 0.75 s.
**Requirement baseline:**
{"source":"Manager assignment: Claude wake reliability, marked-turn claim slice (split from the moving-Stop timeout)","outcome":"When a marked Claude wake turn's claim is answered late, but within 3 s, the model still receives the exact payload, the delivery is acknowledged once, and the wake reservation is released, with no human input.","scope":"Use a 3 s per-request timeout for the UserPromptSubmit relay turn only when the prompt is the marked wake notice. Add regression tests.","constraints":"Typed prompts keep 0.75 s. No blind retry and no new claim protocol. A lost answer, or one slower than 3 s, still waits for a natural turn. Keep exact ACK custody, busy-only replay, and no repeated wake. Stay within the UserPromptSubmit deadline. Moving-Stop timeout (#457), legacy Stop pickup, and #450 are out of scope.","completion_criteria":"With claim turns answered after 1.2 s, stock Claude's marked wake turn shows the exact payload to the model, which acts on it; the delivery ends delivered/1 with one ACK; the row returns to idle; and the wake turn's first native Stop succeeds. Before the fix, the same setup commits the claim without emitting the payload. A typed prompt's late claim still uses 0.75 s."}
**Relationships:**
{"schema_version":1,"sources":null,"pull_requests":["https://github.com/rore/Pallium/pull/458"]}
**Risk:** Elevated
**Complexity:** Simple
**Reason:** The changed hook path is gray under Redline, as on #457, so the floor is Elevated. Simple: one conditional timeout and two tests.
**Discovery:** Installed `979fa81d` incident: a wake was accepted and reserved one delivery (`wake_inflight`). The marked turn's UserPromptSubmit `/relay/turn` took 913 ms on the service, under writer contention; the hook gives up at 0.75 s. The delivery later ended `delivered/2`, and no other turn in between could claim. Together with the 913 ms service time, this supports an inferred client timeout on a committed claim. It does not prove why the response was not received, because UserPromptSubmit stderr is not kept when stdout is empty. It also does not prove that a 3 s cap would have saved that particular turn. Only the exact ACK releases the reservation (`reservation_exists`), and elapsed time does not, so no further wake came until a typed prompt about two hours later. There is no existing unattended recovery. A blind retry cannot re-claim the leased delivery and could claim other messages. The later Stop exit 2 was an unrelated normal pickup, not part of this bug.
**Material assumptions:** No person waits on a marked wake turn, so a longer wait there costs nothing visible; if marked prompts can carry user input, return to planning. For one delivery and its ACK with no other pending work, the estimate is about 4.5 s of the 7 s usable UserPromptSubmit budget: 1 s registration, 3 s claim, 0.5 s ACK. This is an estimate, not a hook-wide guarantee. With an intermediate move intent, one extra metadata POST shares the same deadline and can squeeze the ACK; every request stays capped. If late answers above 3 s become common, weigh an exact claim-replay protocol (overlaps #450) instead of retries.
**Plan:** In `user_prompt_submit.py`, pass `timeout=3 if internal_wake else 0.75` to `relay_turn`. Add `test_slow_claim_on_a_marked_wake_turn_still_emits_the_payload`, and `test_late_claim_on_a_typed_prompt_keeps_the_short_budget`, which shows a typed prompt's late answer leaves the delivery claimed after 1 attempt without emitting it. Qualify on stock Claude, before and after, on `979fa81d` without #457.
**Verification plan:**
- Late marked claim emits once → new marked-turn test (fails at 0.75 s).
- Typed prompts unchanged, and late means committed claim → typed-prompt test (fails if typed prompts get 3 s).
- No regression → all `tests/test_claude_*.py`; required hosted CI.
- Unattended native delivery, one ACK, first Stop → isolated stock Claude before and after with claim turns answered after 1.2 s.
**Plan review:** Agent technical review: independent Pallium architecture review gave GO on plan and result at `fb14754d` on `979fa81d` without #457. The existing internal_wake match (legacy notice or exact v1 marker) selects the 3 s cap; ordinary prompts keep 0.75 s. There is no new claim retry or reservation release, and emission still precedes the exact ACK.
**Approvals:** Not required at this risk level.
**Exceptions:** —
**State:** Ready for review
<!-- agent-workflow:end -->

## Implementation

- `fb14754d`: conditional timeout, two tests, and a `slow` mode in the test harness. Built directly on `979fa81d`, independent of #457.
- The first evidence text was appended to #455's Work Record by mistake. This commit restores that record and moves the evidence here. The Work Record was written after the code commit.

## Evidence

- Mutation checks: the marked-turn test fails with 0.75 s; the typed-prompt test fails if typed prompts get 3 s. All `tests/test_claude_*.py`: 365 passed, 4 skipped.
- Isolated stock Claude on `979fa81d` without #457, claim turns answered after 1.2 s:
  - before: UserPromptSubmit timed out at 765 ms, the wake turn had no payload, the delivery stayed claimed after 1 attempt, and the row stayed `wake_inflight`.
  - after: the payload reached the model 2.0 s after send and it acted, delivered/1 with one ACK, the row went back to bound idle, and the wake turn's first native Stop completed.
- Known residual, outside the fix (same stock Claude setup on the candidate at `b9241690`):
  - lost answer (the claim reaches the service, then the connection drops): UserPromptSubmit failed after 44 ms with RemoteDisconnected. The wake turn had no payload, the delivery stayed claimed after 1 attempt, and the row stayed `wake_inflight` with no repeated wake for 100 s.
  - over budget (the claim answered after 3.6 s): UserPromptSubmit timed out at 3024 ms, with the same outcome.
  - Both still wait for a natural turn, as before the change. The fix only turns late answers within 3 s into delivery.

## Result review

Agent technical review: independent Pallium architecture review, GO for plan and result.
Reviewed revision: `fb14754d`; the later commit only adds this Work Record and a test docstring.
Verification adequacy: the isolated 1.2 s comparison supports the fix. The focused positive test uses the legacy notice, and the native run covers the v1 marked path. The 365-pass result was reused with no rerun. Lost responses and an exhausted hook budget remain outside the fix. Hosted CI on the PR head remains required.

## Tracked separately

Legacy Stop pickup also uses 0.75 s; 36 single Stop timeouts showed up in recent transcripts. Acceptance case: a Stop pickup answered after 1.2 s while the row is idle emits the exact payload once, with one ACK, and causes no wake for it.
