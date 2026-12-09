# OpenCode stale wake after a lost issue grant

Investigation notes. The Work Record block is added at implementation, after plan review.


Symptom: an idle OpenCode wake turn failed with `Pallium wake context response
has no matching delivery`. An ordinary turn had already ACKed the delivery.
Seen twice on the installed host on 2026-12-09, with no duplicate action.

Evidence (reporting-only stock 2.4.4 witnesses in
`tests/test_opencode_queued_stale_wake_e2e.py`):

- Queued-admission control: a wake queued during a busy turn was admitted at
  the next model step (about 0.27 s after enqueue). It delivered once, and the
  first idle succeeded. Live timing shows the incident wake was not a
  long-queued first submission. This does not bound queue delay under every
  condition or on 2.4.6.
- Lost-grant reproduction: the test proxy forwards the first `issue` (Relay
  commits `granted`), then returns 503 to the plugin. The plugin never invokes
  the native prompt; read-only inbox and message polling confirmed no native
  input before the ACK. A new ordinary turn ACKs the delivery. The plugin's
  next poll re-issues: Relay answers `legacy` for the same generation and
  native input ID, the plugin submits the wake, and its first idle fails with
  the incident error.
- Relay forbids an owner change, detach or close while a granted wake is
  unsettled (`issued == 1`, not terminal). So only the granted plugin instance
  can submit that generation.

Status: technical GO from the Pallium manager on the plan below (relay-reply-11f4f81b). Runtime edits are held for the required human plan approval (SQLite custody).

## Plan (technical GO, awaiting human approval)

- Relay wake view: `unissued = (issued == 0)`. NULL never qualifies.
- `issue` accepts a strict, issue-only optional `unsubmitted: true`, carried through the HTTP entry
  point. It is honored only under the exact binding, with `issued == 1`, the wake neither admitted
  nor terminal, a delivered anchor and no wake claim. Relay then releases the anchor (the skipped
  path) without marking the wake terminal. Every other case keeps today's `legacy` behavior.
- Plugin, on the live item only (discarded on retirement or restart):
  - The proof record exists only for a strictly newer generation.
  - It is seeded only from an authoritative `unissued: true` snapshot for the exact identity.
  - The sticky `attempted` flag is set synchronously before the native prompt.
  - One exclusive item lock covers issue through prompt invocation. A second flight returns while
    the lock is held, regardless of `wakeBusy` resets.
- Negative coverage:
  - first observation already issued;
  - a stale lower-generation snapshot;
  - proof in flight, then a rejected poll, then a second flight;
  - retirement and restart;
  - server negatives for each condition.
- Stock acceptance (lost-response repro): no stale native input, no wake model call, no second ACK.
  The next addressed delivery wakes once and reaches first idle successfully. The accepted control
  keeps custody.
