# Dashboard

The local dashboard presents **Operations** (the default) for service and capability health and **Relay** for recorded sessions and exchanges. An optional **Evaluation** view exposes private product-effectiveness diagnostics only when `[features].dashboard_roi` is enabled. The dashboard does not create agents, send messages, assign work, or define workflows.

## Access

- Service mode: http://localhost:19836/dashboard
- Dev mode: http://localhost:8000/dashboard

The default service binds locally and the dashboard has no authentication. If a deployment exposes the service beyond localhost, protect the whole API and dashboard at the network boundary. Session History scope fields constrain reads but are not authentication.

## Operations

Start with the health summary. Select a warning to see the affected service, processing failures or Relay deliveries. A failed read, interrupted check or unavailable Codex scheduling evidence makes the check incomplete. Previously loaded figures may be stale.

**Operations** checks health once when first opened. Check the timestamp before acting. Choose **Refresh health** for a new reading, or **Check health** from another view.

**Uptime at check** is the service's last reported running time. While the Operations countdown runs, **Est. uptime** advances locally each second. The next status reading corrects the estimate, including after a restart. A failed status request or missing uptime shows **—**.

**Auto-refresh** is opt-in separately for Operations and Relay. Only the active view refreshes. Switching browser tabs, minimizing the window or moving focus to another application pauses automatic checks. When the dashboard is visible and focused again, it checks immediately, then waits 15 seconds in Operations or 30 seconds in Relay. Switching dashboard views starts a fresh wait. Missed checks are skipped. An in-flight request can finish without starting a second check. Relay also pauses while you inspect older activity or a selection.

Relay warnings show how many deliveries are affected. The Codex wake count includes both failed and deferred attempts. A delivery can appear in several warnings. Check its trace before acting. A paused retry protects against duplicate work. Open the recipient task normally and avoid resending.

When **Auto-refresh** is enabled, the countdown changes to **Refreshing…** during a check or **Paused** when automatic checks stop. **Last attempt** records when an incomplete check ended. Previously displayed values can still be stale. Relay refreshes the latest messages. An Operations health check updates **Maintenance and recent failure detail** and **Delivery diagnostics & Codex scheduling**, even when they are open. The Derived Memory panels keep their data until reopened or reloaded.

**Inventory** links to **Search Session History** for original messages and **Browse stored memories** for saved facts and decisions. **System Health** shows search readiness, storage sizes and processing counts.

**Relay health** counts both pending and claimed deliveries as waiting. Waiting alone is normal. Select a warning to open **Delivery diagnostics & Codex scheduling**. Start with the suggested actions. **Inspect affected sessions** links to recipients when their addresses are available. The list may be partial. To check a specific delivery, open pending or claimed messages, select a message and open **Delivery trace & addresses**. Expand **Delivery counts, hook checks and scheduler details** for the underlying evidence.

### Session History

In **Browse or search recorded history**, choose from up to eight workspaces, based on the most recent prompts and days with prompt activity over the last two weeks. To find older workspaces, type part of a name or choose **Show all workspaces**. Enter a phrase or leave it blank for recent records. Use the additional filters to narrow by owner, role, thread, source type or agent. Press Enter or choose **Search history**. Editing a filter clears stale results. **Clear filters** keeps the workspace.

Each result shows an excerpt around the first text match. A result can also match metadata. Select a result to read it, then choose **Show surrounding messages** for up to four messages on each side in chronological order. **Results** returns to the selected row without repeating the search. Expand **Record details** for exact IDs, timestamps and scope.

History works with semantic packages disabled. Drag the divider or use its arrow keys to resize the panes. Narrow screens stack them.

The governed projection requires exact `container_ref` and typed `query_visibility`; `actor_ref` is optional metadata filtering. When omitted, Session History searches all otherwise-visible owners in that workspace; when supplied, it is an exact filter. Visibility, forgotten state, filters, and pagination are applied before counts and ordering, with per-record defense and redaction afterward. Detail is read-only and telemetry-free. An explicit surrounding-context action reuses `/source/{id}/context` with the selected item's recorded scope; refresh does not manufacture lookup events.
### Derived Memory

Derived Memory opens automatically when enabled. Saved memories remain browsable when derivation is off. In **Memory Browser**, search across workspaces or select one. Open a summary to read the saved text and inspect its source material, feedback and flags. Expand **Query Activity** or **Query Debug** separately for diagnostics. Reopen Query Activity for updated figures. Its breakdown by skip reason covers the newest 1,000 skips over seven days. The 24-hour and all-time totals come from separate aggregate counts.
### Evaluation

Evaluation is hidden and its report endpoint returns 404 by default. Set `[features].dashboard_roi = true` or `PALLIUM_FEATURES_DASHBOARD_ROI=true` only on the private installation used for product measurement. The view contains lookup/reuse, candidate-recovery, and fidelity evidence with explicit denominators, timestamps, uncertainty, and “not measured” states; none is presented as proof of downstream benefit.

## Relay

Relay shows a **snapshot** of up to 25 messages per page. Switching between loaded Operations and Relay views preserves the snapshots. Use **Refresh activity** for new messages.

Enable **Auto-refresh** to check the latest message page every 30 seconds with the current filters. It pauses when you select a message, conversation or session, scroll down the timeline, browse the directory with messages loaded, expand the map or load older messages. A note explains how to resume. Automatic checks leave the previous snapshot visible if a read fails.

1. Open **Filters** to choose a workspace, sender runtime or delivery status. Searching the workspace list narrows its options; select one to apply it. **Reset filters** returns to all activity.
2. Select a session or choose a pair in **Conversations** to narrow the loaded messages. **Clear selection** keeps your filters. **Load older messages** extends the same snapshot.
3. Select a message to read the full text and delivery state. **Show conversation** shows loaded exchanges between the two sessions in either direction. **Open parent message** follows a reply when its parent is loaded. **Delivered** confirms receipt. It says nothing about whether the recipient finished the work. Expand **Delivery trace & addresses** for timing and activation evidence.
4. To find someone outside the message list, use **Browse session directory** or **Find sessions by work reference**. Search applies to loaded sessions. Changing the directory filter refreshes only the session list. Your selected exchange and older messages stay in place.

Relay opens directly into service-global recorded activity without an actor/owner picker. Relay sessions, messages, and names have no actor scope. Ordinary recipient discovery remains container-local, while an exact endpoint ID or global `@name` can address a known session across containers; sends remain targeted and there is no broadcast.

Named and unnamed sessions appear across containers with endpoint ID, name, runtime/native reference, container/repository metadata, lifecycle, last-seen, and persisted destination health when available. Containers come from Relay session check-ins, are ranked by active sessions, show active/total counts, and can be searched beyond the first page. The default list shows current-window participants; full recent-session discovery is explicit.

The work-reference participant panel accepts either readable Scope and Reference fields or one collapsed advanced exact key, and intersects results with the visible container filter. Results can open the authoritative session detail even when that session was outside the initially loaded activity window, or copy its canonical selector. A selected session's readable references rerun the same exact lookup; raw hashes stay under Advanced exact key. Explicit correction retains the three-reference limit, and closed participants require Include closed.

For an isolated acceptance journey, run `python examples/relay_session_work_associations_demo.py --serve --port 19839`, then open `http://127.0.0.1:19839/dashboard#relay`. The temporary database is deleted on exit. The command prints the exact readable lookup; two active participants are staged, ClosedReviewer appears only with Include closed, and RelayDev is staged at 3/3 explicit references so a fourth Apply visibly exercises the capacity error. A malformed advanced exact key exercises the read error without changing associations.
A canonical session can be opened directly with `/dashboard#relay?session=<percent-encoded relay-session endpoint_id>`; only one canonical `session` parameter is accepted, and malformed or unknown targets leave the current selection unchanged.

With more than two participants, Relay starts with a conversation list. The snapshot shows how many matching messages are loaded. **Map** and **Expand** use those messages only.

On small screens or busy maps, **Connections by session** starts with the selected session or the one with the most connections. Pick a session to see outgoing and incoming counts for each peer. These include all delivery states. Choose a peer to read the exchange and check receipt. **List** shows every loaded pair. Switching views uses the messages already in the browser.

**Full map** shows the network. Drag the background to pan or a session to move it. **Fit** zooms out to the entire network. Small maps show total deliveries on each line. Busy maps hide these labels to prevent overlap. Hover over or focus a line for counts and delivery states in each direction. Choose **By session** when lines cross.

On narrow screens, **Find a session**, **Connections** and **Back to messages** jump between sections. The expired count in Operations covers 24 hours and opens expired deliveries across all dates.

The graph and list use the same bounded, redacted projection, fixed `until` boundary, and deterministic `(created_at, id)` ordering. Legacy null endpoint IDs remain unresolved. Delivery admission never implies recipient action, and claim tokens or receipts are never exposed.

### Metadata-only operational preview

`GET /dashboard/api/relay/operational-preview` provides operational evidence without
selecting message bodies, claim tokens, receipts, titles, native references, or
free-text trace reasons. It has the same service-global dashboard access boundary;
filters are not authentication. It does not cancel, claim, acknowledge, move, or
delete deliveries and does not clear old durable pending messages.

Delivery rows are selected before reply counts and trace maxima are grouped for
only the returned IDs, in the same read transaction. Unindexed aggregation and
page ordering may still scan beyond the page; the output cap is not a SQLite
work bound.

The default page contains at most 50 deliveries; `limit` accepts 1–200. Each row
includes opaque message/delivery/endpoint IDs, creation and expiry, stored and
effective delivery state, lease classification, recipient state/check-in recency,
persisted Codex reservation outcome, reply-link facts, and bounded trace metadata.
Missing entities or evidence remain unknown. A dormant or unreachable recipient
does not establish abandonment; recorded check-in and reservation state do not
prove current runtime liveness. A prepared/associated trace without completion
does not prove an attempt is still running. The latest event and latest completed
outcome are separate, and pruned/truncated flags never prove complete evidence.

For another page, carry `until`, `trace_through_sequence`,
`next_before_created_at` as `before_created_at`, and `next_before_id` as `before_id`.
Pages use descending `(message.created_at, delivery.id)` ordering. Keep the exact
optional `runtime` (recipient runtime) and `container_ref` (message admission
container) filters unchanged. The cursor does not bind the filters. Unknown exact
filters return an empty page; malformed bounds or cursor combinations return 422.

Each response uses one SQLite read snapshot. `until` bounds creation time and the
trace high-water bounds visible trace events; mutable delivery/recipient/reservation
state and effective expiry/leases are observed at that page's `observed_at`.
This is not a frozen snapshot across requests. Backdated inserts, deletions,
pruning, or database restoration can change membership or make continuity unknown.
The 200-row limit bounds the response and materialization, not SQLite scan/sort
work. Existing summary/status endpoints remain the aggregate health view.

Save complete scans on the caller side with their filters, IDs, states, and trace
boundary. Compare unchanged old pending identities as historical backlog, newly
observed IDs as new deliveries, and later completed failure evidence as a separate
evidence change. A deferred outcome alone does not establish a current incident.
An observed transition to delivered/expired/suppressed is a terminal-state change;
delivery does not promise a reply or task completion. A later accepted outcome or
delivered state prevents an older failure from being treated as a current new
failure. Missing identities, changed filters, partial scans, or pruned evidence
are unknown, never automatic resolution. Reset the baseline when filters change.
The endpoint does not store baselines, classify incidents, or schedule monitoring.

This preview supports retention planning without selecting deletion candidates.
Cleanup windows, post-retention send/reply idempotence, late replies, cancellation,
reply-graph and wake-fence protection, backup/rollback, and live rollout approval
remain separate decisions. Future cleanup should use the existing cleaner.

### Codex scheduling health

`/status` and `/dashboard/api/relay/summary` expose the same additive `relay_wake` projection. The existing Relay Health panel refreshes it through summary only; browser status polling uses `include_relay_wake=false` to avoid a second wake snapshot. Other status callers receive it by default. Reads do not schedule, claim, ACK, retry or change authority.

`usable` means validated durable Codex authority and an observed live service recovery thread with its recovery callback configured and stop unset. `degraded` identifies known uninitialized authority or a non-running recovery task; `unknown` identifies unreadable authority or missing running evidence. None establishes recipient reachability, successful native admission, unloaded-session support or completed work. Recovery progress timestamps and trace-loss counters are null/`not_recorded`, not invented zeroes.

Eligible pending counts measure Codex deliveries, not coalesced endpoints: active exact recipients, valid unexpired payloads and pending or expired-claim state. At most 256+1 candidate rows are materialized before render-safety checks. Overflow or incomplete correlation produces null count/age with explicit evidence. This bounds materialization, not SQLite ordering work or its existing busy timeout. Aggregate retained reservation outcomes are separate from unresolved uncertain deliveries. Delivered, expired and suppressed deliveries remove obsolete uncertainty guidance even while a reservation awaits cleanup. Missing correlation stays unknown. Pending uncertain delivery holds automatic retry to avoid duplicate native turns; an ordinary recipient turn is the safe manual processing path, not a reason to resend. Accepted busy wakes alone remain neutral. If a refresh fails, the last result stays visible with its update time and suggested actions are hidden until a successful refresh. The assessment is Codex-only; Claude readiness remains separate.

### Relay identity diagnostics

Relay Health may flag a possible identity collision when claimable backlog exists on one of multiple scoped endpoints sharing a runtime/session identity. This is diagnostic uncertainty: matching identity does not prove the endpoints have the same consumer, and the dashboard never recommends retargeting or repair. The display candidate is only the unique latest active endpoint seen within 24 hours; ties and closed, unreachable, or dormant latest endpoints have no candidate. Diagnostic claimability is read-only and differs from guarded repair eligibility, which rejects every stored claimed source delivery, including claims whose lease has elapsed.
## Read behavior and states

By default an idle dashboard makes no periodic API requests. Operations reads service status, queue health and Relay health one at a time. A populated Relay timeline gets its participants from the message page. The directory loads when requested, when opening a session link or when there are no messages. Workspace counts, delivery traces and work references load on demand. A request already in progress can finish after the tab is hidden.

**Refresh postponed** means the dashboard gave way to Relay or reached its read budget. **Refresh health** and **Check health** retry a postponed Relay summary once after one second while Operations remains visible. An incomplete health check keeps the last available stats, marks them as potentially stale, and shows when the last complete check ran. **Search history** retries once if the History browser is still open with the same filters. Opening Relay or choosing **Refresh activity** also allows one retry for a deferred message or directory read while the same view and filters remain visible. Automatic checks follow the normal schedule; automatic Relay refresh keeps the previous snapshot.

The page sends `X-Pallium-Dashboard: background` on status, queue health and dashboard database reads. Before starting status, queue health, Relay summary, messages, sessions or workspace counts, the server looks for a 15 ms break in local Relay write and wake work. It waits up to one second per request, then proceeds through normal checks. This can add up to three seconds across the three Operations checks. No diagnostic worker is held during this wait. The page shows that a check is in progress and keeps existing warnings visible.

Each app instance runs one background dashboard database read at a time. It allows one second to wait for that slot. Status and queue health use their usual diagnostic workers separately. Direct dashboard queries on ordinary file-backed SQLite stores use separate read-only connections with a 25 ms lock timeout. They check for a local Relay writer, cancellation and a shared three-second budget every 1,000 SQLite instructions. Deferred requests return `503` with `Retry-After: 1`. The workspace selector requests `include_summary=false` on `/dashboard/api/relay/overview` to skip global counts. The default still includes the summary.

These checks are cooperative. They cannot guarantee a response deadline or zero impact. Counts and searches can scan whole tables. Readers still share CPU, disk and SQLite WAL files with Relay. The writer signal covers only the local storage instance. Other clients without the header, in-memory or URI databases, shared status and queue checks, and service calls such as wake health and trace do not get the same SQL interruption. Work-reference reads, memory expansion, context and Query Debug use existing service routes.

Dashboard projections read existing records and allowlisted report files. They do not claim deliveries or expose pre-redaction content. Opening surrounding context or running Query Debug can record a lookup event. Session name changes and work-reference edits require separate, explicit actions. After changing a history search, submit it again to load results.

## When to use it

- Scan Operations for service and capability health.
- Browse governed Session History, resize list/detail as needed, and deliberately open bounded context.
- Use Relay to follow a session, pair, reply chain, or expired delivery.
- Use Derived Memory for optional memory/search diagnostics; use the private Evaluation view for ROI research, never as automatic proof of downstream benefit.
