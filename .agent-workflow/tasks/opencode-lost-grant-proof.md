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

Status: revised proof plan under manager review; no runtime change yet.
