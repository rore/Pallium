---
id: harden-relay-wake-reliability
title: Harden Relay wake reliability
status: active
priority: high
commitment: committed
milestone: pallium-relay
lane: stabilization-safety
---

## Summary

Give every eligible Relay delivery a path to progress: a live wake path,
a bounded retry tied to pending work, or a visible blocker and next action.
Build on the [shipped wake-first foundation](add-wake-first-relay-delivery.md).

## Why

An unresolved native input can keep a replacement plugin from enrolling.
The existing hints and sweep only reach enrolled owners. This can strand
later mail even after the original turn has finished and its outcome has
fallen out of native history.

## Sequencing

The architect owns the structural plan and is advancing it in parallel
with [the OpenCode 2.5.1 fix](https://github.com/rore/Pallium/pull/484).
Its [stock witness](https://github.com/rore/Pallium/pull/484#issuecomment-7806760514)
is the comparison baseline. Merge and installed verification of that
fix gate redesign rollout. Developers own any implementation.

## First Qualification

The disposable stock Windows 2.5.1 comparison passed with A's terminal
report held and no historical proof used for the decision. A fresh wait
distinguished a finished A from a held post-ACK tool continuation on the
same managed server, including after plugin replacement. After a server
restart, the new server reported A inactive and returned from wait
before resuming A's durable claim. In a separate case, the chat looked
idle with an empty inbox while a former owner's native submission was
still outstanding. That call later inserted the original input. A wait
or active-session check alone cannot establish drain across restart or
while submission remains uncertain.

The architecture review ruled out history-independent settlement even
within one managed server on stock 2.5.1. A matching launch ID confirms
process continuity when observed, and a fresh wait can detect current
activity. Neither guarantees durable drain: the execution coordinator
can finish waiting even if persisting the terminal state fails, and
shutdown can begin after the final host check. Keep #484's settlement
path and existing submission fences. Revisit history-independent
settlement only when the host can establish durable drain and preserve
the relevant authority through handoff.

Proceed independently with a smaller notification and recovery slice.
Reuse the mailbox, post-commit hints, wait and bounded sweep. Verify a
live path, a retry tied to eligible work, or an accurate fallback for
missed or unavailable enrollment. This slice cannot grant native
submission authority or release unresolved custody.

Keep the first rollout to an isolated comparison, then one authorized
same-host canary and the qualified cohort. Preserve pending rows and
native IDs so #484 remains a rollback path.

## In Scope

- Keep SQLite as the mailbox and reuse post-commit hints and the bounded
  sweep. Use the same per-endpoint decision for commit, reconnect, idle,
  and due work. Reconcile at most one unresolved native input per endpoint.
- Prefer bounded at-least-once notification. A lost or uncertain signal
  alone cannot block another safe signal for verified current pending mail.
  Coalesce and back off against pending work. Suppress obsolete triggers
  before model or tool work where the host supports it.
- Separate a repeatable signal from authority to submit a native input.
  A verified successor may reconcile an old input without permission to
  submit a new one. Qualify whether exact observed admission plus durable
  ACK of that wake's own claim and fresh native quiescence can unblock
  scheduling without reading the old turn's history. Preserve any active
  continuation until that boundary. Ordinary pickup ACK does not qualify.
  If admission is ambiguous or quiescence unproven, retain the exact input
  ID and keep the hold on owner or target changes.

## Done When

- A is admitted and delivered, its terminal update is lost, compaction
  makes A's first idle irretrievable, and the owner is replaced. B and C
  each wake the exact chat unattended, reach the provider once, ACK once,
  and reach their own first successful native idle or Stop. A is not
  replayed. Proof of drain does not establish A's turn outcome.
- Cover a lost hint, a native notification accepted with its response lost,
  a late duplicate after ordinary pickup, ACK loss, busy-turn pickup, and
  delayed submit by the former owner. Count native triggers separately
  from admission and ACK. Preserve exact targeting, submission authority,
  and safe busy-turn behavior. Report any host limits explicitly.
- Show that ordinary pickup, reply, and ACK progress under background
  recovery or vector load. Report latency, retryable refusals, CPU,
  memory, backlog age and drain. Bound waits, workers, and recovery work,
  without per-idle-chat mailbox polling. Use disposable listeners,
  paired databases, and stock host profiles. Run heavy qualification
  off the production machine and reuse valid evidence.

## Remaining Reliability Work

Keep the existing assignments and evidence. These are follow-up lanes,
not claims of fresh qualification or authorization to rerun old work.

| Lane | Carry forward |
|---|---|
| OpenCode | Outside-page recovery, older held wakes, and post-ACK continuation stay in [the incident item](fix-opencode-plugin-reliability.md). The separate mixed-enrollment fix passed focused ownership-lookup checks on its isolated baseline. Combining it with current `main` and qualifying the two-chat unattended case remain open. |
| Claude Code | Exact reservation/ACK recovery, claim-response loss, legacy Stop pickup, empty wake notices, and hook/MCP identity after continuation. Retain the [production evidence and remaining gates](add-wake-first-relay-delivery.md#production-reliability-follow-up) and [resume evidence](add-wake-first-relay-delivery.md#exact-self-address-after-resume). macOS UDS qualification stays demand-driven. |
| Codex | Keep hook readiness, MCP tool exposure, and split-identity deliveries separate. Reconcile exact originals or record the supported next action. Preserve [uncertain-wake fences](add-wake-first-relay-delivery.md#wake-dogfood-defect-ledger); unloaded tasks remain passive pending upstream exact owner-routed admission. |
| Shared service and qualification | Writer acquisition, slow receive/expired claims, receiptless reply conflicts, release-test fragility, and the [installed cross-runtime matrix](add-wake-first-relay-delivery.md#reliability-follow-up-investigation-scope-2026-10-21) retain their evidence limits and owners. Startup isolation and vector-load work stay separate. |
| Backlog lifecycle | [Relay session and message lifecycle](add-relay-retention-and-lifecycle-hardening.md) still owns visibility, retention, and reviewed per-delivery disposition. |

The [historical incident ledger](add-wake-first-relay-delivery.md#open-reliability-bugs-updated-2026-10-12)
also leaves two Codex gates open here. For REL-12, keep archived-target
deliveries pending until an authoritative messageability signal or typed
owner refusal supports the existing unreachable fence. Generic refusal,
age, and `notLoaded` are insufficient. For REL-13, require an unattended
witness that the agent continues unfinished work after an empty wake;
guidance and hook tests alone do not prove that outcome.

## Out of Scope

No stock host patches, idle-chat polling, old payload replay, or custody
release based only on ACK, age, or missing history. Scheduling progress
does not declare a past turn successful or authorize move or close.
OpenCode 2.5.1 exact-ID admission cannot fence a former owner at enqueue.
An unconditional guarantee across an ambiguous handoff still depends on
host capability. Live rollout requires separate authorization and an
exact unattended witness.
