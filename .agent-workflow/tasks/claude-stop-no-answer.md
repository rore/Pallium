# Wake a Claude window whose last turn ended while Relay did not answer

<!-- agent-workflow:start -->
**Outcome:**
A Claude Code window that has not enrolled for wakes is still woken after the service did not answer the end of its turn.

**Target:**
`stop.py`, `stop_failure.py`, `user_prompt_submit.py` and the registration helpers of `common.py` in `integrations/claude-code/hooks/`, `ClaudeWakeRegistry.register` in `core/claude_wake.py`, and the wake registration route in `api/routes.py`.

**Scope:**
The Claude hooks in `integrations/claude-code/hooks/` (`stop.py`, `stop_failure.py`, `user_prompt_submit.py`, `common.py`), the ordering check of wake registrations in `core/claude_wake.py`, `app/dependencies.py`, `api/routes.py` and `api/schemas.py`, the reader of waiting registrations in `app/tools/relay_endpoint_repair.py`, their tests, and this Work Record.

**Constraints:**
An idle that names a registration never replaces a newer one. Refusals, unusable answers, saved project moves, enrolled windows, wakes still on their way, output failures and turns continued by Relay mail keep today's behavior. The wake registration route only returns the registration's generation and accepts an optional one for an idle, which is also kept in the waiting registration file. A Relay turn may name that generation in its existing `claude_turn_admission` field. No database change. The saved registrations keep their format, and only the waiting registration file has the new field. No timeout, timer or retry change.

**Completion criteria:**
After a missing answer at the end of a turn, before or after the service handled the request, the next message wakes the window once with nobody typing. A newer prompt or a newer process of the same session that registers while the old Stop waits stays as it is, busy or idle. One exception: when the registration number does not fit into the request (more than 16,384 bytes in total), an unanswered end leaves the window busy. An ordinary empty end, a continued turn and a turn that ended on an API error are then sent without the number, and only if the hook finds its own registration still saved as the current one. Newer work that only the service has seen can be marked idle in that case, as before this change. The required checks pass.

**Requirement baseline:**
{"source": "roadmap/features/harden-relay-wake-reliability.md", "outcome": "A Claude Code window that has not enrolled for wakes is still woken after the service did not answer the end of its turn.", "scope": "The Claude hooks in `integrations/claude-code/hooks/` (`stop.py`, `user_prompt_submit.py`, `common.py`), their tests, and this Work Record.", "constraints": "An old Stop never marks newer work idle. Refusals, unusable answers, saved project moves, enrolled windows, wakes still on their way, output failures and turns continued by Relay mail keep today's behavior. No service, schema, route, timeout, timer or retry change. No change to saved wake files the service or the repair tool reads.", "completion_criteria": "After a missing answer at the end of a turn, before or after the service handled the request, the next message wakes the window once with nobody typing. A newer prompt or a newer process of the same session, in any order around the old Stop, stays busy. The required checks pass."}

**Behavior changes:**
[{"target": "task-context.scope", "classification": "requirement-change", "before": "The Claude hooks in `integrations/claude-code/hooks/` (`stop.py`, `user_prompt_submit.py`, `common.py`), their tests, and this Work Record.", "after": "The Claude hooks in `integrations/claude-code/hooks/` (`stop.py`, `stop_failure.py`, `user_prompt_submit.py`, `common.py`), the ordering check of wake registrations in `core/claude_wake.py`, `app/dependencies.py`, `api/routes.py` and `api/schemas.py`, the reader of waiting registrations in `app/tools/relay_endpoint_repair.py`, their tests, and this Work Record.", "reason": "Only the service sees every busy registration, so it must compare them when it applies the idle.", "impact": "The loopback registration route gets one optional request field and one response header, and one existing Relay turn field accepts a number.", "alternatives": "A note file written by the hooks, and a comparison made in the hook, were rejected: the service can mark newer work busy without the lock the hooks use.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "[Private approval text retained in the local evidence record]", "verbatim": "[Private approval text retained in the local evidence record]"}}, {"target": "task-context.constraints", "classification": "requirement-change", "before": "An old Stop never marks newer work idle. Refusals, unusable answers, saved project moves, enrolled windows, wakes still on their way, output failures and turns continued by Relay mail keep today's behavior. No service, schema, route, timeout, timer or retry change. No change to saved wake files the service or the repair tool reads.", "after": "An idle that names a registration never replaces a newer one. Refusals, unusable answers, saved project moves, enrolled windows, wakes still on their way, output failures and turns continued by Relay mail keep today's behavior. The wake registration route only returns the registration's generation and accepts an optional one for an idle, which is also kept in the waiting registration file. A Relay turn may name that generation in its existing `claude_turn_admission` field. No database change. The saved registrations keep their format, and only the waiting registration file has the new field. No timeout, timer or retry change.", "reason": "Only the service sees every busy registration, so it must compare them when it applies the idle.", "impact": "Hooks and service are installed together. Without the new field the route behaves as before.", "alternatives": "A note file written by the hooks, and a comparison made in the hook, were rejected: the service can mark newer work busy without the lock the hooks use.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "[Private approval text retained in the local evidence record]", "verbatim": "[Private approval text retained in the local evidence record]"}}, {"target": "task-context.completion_criteria", "classification": "requirement-change", "before": "After a missing answer at the end of a turn, before or after the service handled the request, the next message wakes the window once with nobody typing. A newer prompt or a newer process of the same session, in any order around the old Stop, stays busy. The required checks pass.", "after": "After a missing answer at the end of a turn, before or after the service handled the request, the next message wakes the window once with nobody typing. A newer prompt or a newer process of the same session that registers while the old Stop waits stays as it is, busy or idle. One exception: when the registration number does not fit into the request (more than 16,384 bytes in total), an unanswered end leaves the window busy. An ordinary empty end, a continued turn and a turn that ended on an API error are then sent without the number, and only if the hook finds its own registration still saved as the current one. Newer work that only the service has seen can be marked idle in that case, as before this change. The required checks pass.", "reason": "Independent review confirmed an older gap: an old Stop can start late, or ask for mail late, and still pick up mail after newer work.", "impact": "That gap stays as it was and is tracked separately in the roadmap item.", "alternatives": "Refusing every Stop that finds a newer busy registration was rejected: a message during a turn looks the same, and its window would then stay busy after every answered Stop.", "authority": {"scope": "task", "name": "task-owner"}, "approval": {"by": "user", "reference": "[Private approval text retained in the local evidence record]", "verbatim": "[Private approval text retained in the local evidence record]"}}]

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:harden-relay-wake-reliability"}],"pull_requests":[]}

**Risk:** High

**Complexity:** Simple

**Reason:**
A small change that decides whether a window can be woken. A wrong idle would let a wake arrive during active work. It also touches the service's registration route.

**Discovery:**
At the end of a turn the Stop hook registers the window busy, asks Relay for mail, and registers it idle only after an answer without mail. When the request gets no answer the window stays busy, and the service refuses every wake until someone types in it. An observed window lost that answer during a pause of the service of about five seconds. Eight later messages could not wake it.

The rule to stay busy dates from when a late request could still claim mail, and when a Stop could move a mailbox. Since then the service refuses a claim after its caller stopped waiting, and only a prompt moves a mailbox. The hook for turns that end on an API error already registers idle without asking for mail.

Independent review found that an unconditional idle is unsafe. A newer prompt can register busy while the old Stop still waits. A test confirmed it, with the same and with a new inbox. The same test also fails on the code before this change when the old Stop gets an ordinary empty answer.

**Material assumptions:**
- Claude gives a prompt and its Stop the same prompt identifier. Without one an unanswered Stop stays busy, as before.
- Every busy registration, also the one a Relay turn sets by itself, gets a new generation under the service's registration lock.

**Plan:**
- The service returns the generation of the registration it just applied, in a response header.
- A prompt saves its own generation and names it in its Relay turn. The service then marks the window busy again only if something replaced that registration, so the generation stays valid otherwise.
- An idle at the end of that turn names this generation. The service applies the idle only while the window is still busy with exactly that registration: the same generation, inbox, token and mailbox binding. It compares and applies in one step under its own lock.
- When the service finds the waiting idle first, it leaves a matching registration busy and unchanged, so the idle request itself can still confirm it.
- Each registration raises the number by a random step, so a newer one is still higher than every registration that is still saved, as before. After a restart, or with an earlier version that counts on from the saved rows, getting the number of an ended registration again is improbable (about 1 in 2^64), but not impossible. The new comparison is for equality only. An existing test relies on the order.
- The final size of an idle is checked before it replaces anything. Without room for the number, an unanswered end registers nothing, and an ordinary empty end is sent without it, as before this change. The hook then needs its own registration as the saved current one.
- A hook's idle replaces a waiting request only while its own registration is still the current one. It then replaces its own earlier idle or an idle that names an ended registration. It leaves newer work, that work's idle, a close and a confirmed wake alone. This is checked under the file lock, which is not held during the request.
- A Stop that got no answer registers idle only with that generation. A Stop with an ordinary empty answer, a continued Stop and a turn that ended on an API error use the same check.
- The saved generation is only a claim that the service verifies. A stale one, or one that could not be written, only prevents the idle.
- Only a timeout, a connection error or a 5xx counts as no answer. The hook signals it with one internal object, which no answer from the service can imitate. A refusal, an unusable answer, a local failure or a skipped request does not.
- The repair tool accepts the new field in a waiting registration.
- An enrolled window, a saved project move and a waiting wake are left as they are.

**Verification plan:**
- Missing answer → lost before or after the service handled it, timeout, refused connection, 503, in the same and another project, message sent before or after the Stop. Each wakes once.
- Claimed mail with a lost answer → left alone during its lease, a sibling wakes first, and after the lease the recovery pass wakes the window with nobody typing.
- Newer work → same inbox, new inbox, unanswered registration, start without a prompt, missing or invalid prompt identifier, note not saved, registration not saved. Each during a lost answer, during an empty answer, and before an unanswered old Stop starts. The window stays busy and nothing is sent.
- Unchanged → 404, 409, 422, unreadable, null, list, number, text and empty-object answers, a local failure, a saved move, a wake on its way, and the existing Stop, consumer and move tests without edits.
- A recovery pass before the idle request, with and without a restart → busy until the request arrives, then idle and one wake.
- A newer window that already finished, idle or with a wake on its way → keeps its inbox, and the wake goes there.
- An old Stop finishes, with an empty or missing answer, while a newer window's idle request is on its way → the newer window becomes idle and is woken once. A waiting close still closes.
- Every order of the steps of an old and a newer turn, with the same or another inbox, with each request of them lost once, and with recovery passes in between → newer work is never idle. The finished newer window can be woken, except that this is not checked when its own idle request is the lost one.
- Size limit → at the limit an idle names its registration. One byte over, an unanswered end registers nothing, and the other ends (empty, continued, API error) are sent without the number only if their own registration is saved as the current one.
- Restart after the registration ended, then newer work with the same inbox, token and mailbox, also with the number an earlier version gives after a rollback → a different generation, so the old Stop has no proof. The test uses fixed steps and must fail when registrations are counted by one. It simulates the earlier version's number and does not run that version.
- Newer work that only the service sees, between saving the idle and applying it → stays busy, for a delivered and for a recovered idle request.
- A turn that ended on an API error → idle, but not over any of the same kinds of newer work.
- Newer work whose registration the service could not save → stays busy, also after a restart.
- A prompt whose registration was replaced before its Relay turn → that turn marks the window busy.
- Mutation → without the comparison in the service the newer-work cases must fail.

**Plan review:**
Agent technical review: pending with the independent architect.

**Approvals:**
The task owner approved the fixes needed for the open reliability problems on 2026-12-28, and this fix is one of them. The verbatim approval is retained privately. This does not replace independent review.

**Exceptions:**
- rule: approval.high_risk_approval_recorded
  reason: The verbatim approval is part of a private conversation, which stays out of public files.
  scope: Public approval quote for this fix only.
  approver: project manager, applying the documented pattern for private approvals
  expiry: 2027-01-05
  compensating_validation: Retain the private approval and keep the independent review and CI requirements.

**State:** Blocked
<!-- agent-workflow:end -->

## Not covered

- When the prompt's own registration got no answer there is no proof, so a later unanswered Stop stays busy.
- A message that arrives during a turn runs the prompt hook without a prompt identifier. It registers the window again, so an unanswered Stop of that turn has no proof and stays busy. An answered Stop works as before.
- When the idle registration is lost as well and the service never receives it, the window stays busy until its next turn.
- A turn already running when the change is installed keeps today's behavior.
- An old Stop can still pick up mail after newer work, when it starts late or when its request for mail arrives late. When it starts late it can also still mark that work idle. Both are as before this change. The roadmap item tracks it. Refusing every Stop that finds a newer busy registration is not an option: a message during a turn looks the same, and its window would then stay busy after every answered Stop.
