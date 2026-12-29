# Preserve exact OpenCode claim proof across admission

<!-- agent-workflow:start -->
**Outcome:**
An OpenCode wake can continue after a tool when an admission poll overtakes its first claim response.

**Target:**
The OpenCode V2 model-context hook.

**Scope:**
Initial claim attachment and ACK bookkeeping in the V2 plugin, plus caller regression tests.

**Constraints:**
Keep exact owner, binding, input, delivery and attempt fences. Preserve the response's admission flag, and leave claim, ACK, retry and restore policy unchanged.

**Completion criteria:**
The exact claimed attempt keeps its attachment and positive ACK proof when admission advances during first context. Already-admitted, changed-identity and unconfirmed-continuation cases retain their existing fences.

**Requirement baseline:**
{"source":"roadmap/features/fix-opencode-plugin-reliability.md","outcome":"An OpenCode wake can continue after a tool when an admission poll overtakes its first claim response.","scope":"Initial claim attachment and ACK bookkeeping in the V2 plugin, plus caller regression tests.","constraints":"Keep exact owner, binding, input, delivery and attempt fences. Preserve the response's admission flag, and leave claim, ACK, retry and restore policy unchanged.","completion_criteria":"The exact claimed attempt keeps its attachment and positive ACK proof when admission advances during first context. Already-admitted, changed-identity and unconfirmed-continuation cases retain their existing fences."}

**Relationships:**
{"schema_version":1,"sources":[{"provider":"minimap","scope_ref":"roadmap:v1:git:github.com/rore/pallium#roadmap","local_ref":"item:v1:fix-opencode-plugin-reliability"}],"pull_requests":[]}

**Risk:**
Elevated

**Complexity:**
Moderate

**Reason:**
The plugin is unclassified by Redline. The race affects retained proof of delivery across several hook and poll steps.

**Discovery:**
On `f0fa5b4d`, the architect held a non-restored claim response with admission false and let the same wake become admitted through poll. The hook attached the payload and ACKed it but discarded attachment and confirmation evidence, so the next post-tool lookup could not recover from a transient refusal.

**Material assumptions:**
Both snapshots describe the same nonterminal input, delivery, scope and native location. If an existing guard fails or the response is a restore, its authority stays unchanged.

**Plan:**
Remember whether the exact primary context request started unadmitted. Reuse the existing exact matcher for a claimed response that overlaps admission. Preserve the response snapshot and require a positive matching ACK before confirming. Keep the existing first-context retry predicate and continuation checks.

**Verification plan:**
- Attachment and ACK orderings → V2 caller fixture with admission before attachment, during ACK, after ACK, and without overlap.
- Exact authority and unchanged refusals → admitted-at-send, mismatched and unsettled claim controls in caller tests.
- Integration compatibility → OpenCode package suite and full required hosted CI.

**Plan review:**
Agent technical review: architect's deterministic reproducer and narrow plan at `f0fa5b4d` (see Discovery).

**Approvals:**
Not required at this risk level.

**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

Two of the five new caller cases failed before the fix: admission
before attachment and during ACK. The final focused run passed all
16 cases in 34.5 seconds, including the five orderings and the
existing exact-ACK controls. An earlier full run timed out and used
a draft that did not preserve the unadmitted compatibility path.
The current full package run is pending.

The independent review passed 14 isolated cases on plugin
`182c28497aa03f3528618a20fd66d1d6eba27aba`. At the reviewer's
suggestion, the repo now also covers a refused ACK followed by a
still-claimed continuation: it fails closed with no second attach or
ACK. All six repo cases passed in 11.2 seconds after that test-only
change.

## Result review

Agent technical review: independent architect, PASS.

Reviewed revision: `f0fa5b4d` plus plugin blob
`182c28497aa03f3528618a20fd66d1d6eba27aba` and test blob
`e3f532e2f14be28535a0a160b84ee3c13ecec083`. The only later source
change adds the requested caller test; runtime bytes are unchanged.

Verification adequacy: the review exercised admission before
attachment and during ACK; positive and lost ACKs; claimed and
mismatched restores; retirement and the pre-existing first-retry
fence. This covers proof bookkeeping. It does not demonstrate a
native turn or the recovery of an unsettled initial ACK.
