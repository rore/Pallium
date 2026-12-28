# Codex Integration

This guide connects Codex to the local Pallium service. The integration
registers each task, records governed turns for Session History, delivers Relay
messages, and supports Pallium's optional derived-memory behavior.

<a id="what-you-get"></a>

## Capabilities

### Relay

- send messages to another connected session; current integrations are Codex,
  Claude Code, OpenCode, and Hermes
- receive attributed messages and reply to the sender
- wake exact Codex tasks on qualified Windows and Linux paths
- keep undelivered messages for the next normal turn

### Session History

- record user and assistant turns from Codex tasks
- search earlier sessions broadly with `pallium_search_history`
- search one known exact work reference with `pallium_search_history_by_work_ref`
- open bounded surrounding turns with `pallium_expand_source`

### Optional derived memory

- extract compact decisions, findings, facts, constraints, and checkpoints
- retrieve or inject selected memory on later turns
- inspect, flag, and write memory through MCP tools

## Prerequisites

- Python 3.12+ with Pallium installed from source
  (`pip install -e ".[vector,mcp]"`)
- An LLM provider API key in `.env.local` only if you enable optional derived
  memory
- Git (for container derivation from repos)

## Setup

### 1. Start Pallium

Install and start the service (one-time):

```bash
pallium service install
```

This creates `~/.pallium/`, seeds config from your dev setup, downloads the
embedding model, starts the service on port 19836, and registers it for
auto-start at login.

Verify it's running:

```bash
pallium service status
```

For debugging, run in the foreground:

```bash
pallium service run --port 19836
```

### 2. Register with Codex

```bash
pallium setup codex
```

This command:

1. Enables the `hooks` feature flag in `~/.codex/config.toml`
2. Registers Pallium's MCP server in `~/.codex/config.toml`
3. Registers 3 hook scripts (SessionStart, UserPromptSubmit, Stop) in `~/.codex/hooks.json`
4. Appends Pallium agent instructions to `~/.codex/AGENTS.md`
5. Deploys the managed `pallium-memory` skill to `~/.codex/skills/pallium-memory`
6. Creates the hook state directory for dedup tracking
7. Verifies the Pallium service is reachable

The managed stdio server defaults to the resolved configuration directory as
its working directory, so launching it does not depend on a saved chat directory
still existing. An explicit supported `cwd`, startup policy, timeout and tool
approval setting is preserved. New servers retain required startup and the
existing startup/tool timeout defaults. This directory does not supply session
identity or repository scope.

Setup validates both the base configuration and dedicated Relay overlay before
writing either. Unsupported custom executors, transports or settings stop setup
before configuration writes. The overlay keeps its eight-tool default subset
and preserves explicit narrower restrictions. This safeguard does not establish
that an unavailable server permits chat resume; complete healthy tool exposure
and unavailable-startup behavior still require verification in Codex.

If skill replacement and restoring the old skill both fail, setup reports both
errors and the retained previous-tree path. Keep that recovery directory until
the old skill has been recovered. Successful replacement or restoration removes
the staging files.

Setup preserves unrelated hooks and repairs recognized registrations whose old
executable or script is gone. If recognized hooks still point at another live
checkout, setup stops before changing any Codex/Pallium configuration. For an
intentional checkout move, run:

```bash
pallium setup codex --replace-existing-checkout
```

That flag reconciles Pallium-managed hooks across checkout paths and repoints
the MCP server. A changed absolute hook command is still new to Codex and
requires review; repeated setup from the same checkout keeps an already-current
definition in place and reports that no new review should be required.

Setup also records a bounded readiness marker outside per-session hook state. It
separates installed configuration and service reachability from
execution-observed hook evidence; missing or unreadable evidence is unknown.
Codex-owned hook trust and MCP tool exposure remain unknown to Pallium. A
changed definition requires Codex review and restart; an unchanged reinstall
preserves verified evidence. The Relay dashboard shows an
`awaiting_recipient_checkin` observation only for an unexpired, pending Codex
delivery with zero receiver attempts and unpruned trace evidence whose latest
`prepared` or `completed` trace is newer than the exact recipient endpoint
check-in. Absent or pruned trace evidence is `unknown`. This is neutral until
current `review_required` or an explicit persisted failure corroborates it;
claim, delivery, or expiry remains authoritative.

Restart Codex after setup. On the first start, or whenever a hook command changes,
Codex asks you to review the new or changed hooks. Approve the Pallium hooks if
prompted. Until that review, the configuration is installed but automatic Relay
wake is not ready because Codex will not run the hooks.

Do not use `--dangerously-bypass-hook-trust` as an installation shortcut. Hook
review and its persisted hashes are owned by Codex.

Standard setup registers one user-level MCP server for tasks across projects, so
it deliberately does not set a global `PALLIUM_CONTAINER_REF`. Hooks inject the
current task's trusted `container_ref` into each turn for Relay callers to copy.
An intentional hookless MCP integration may configure a trusted
`PALLIUM_CONTAINER_REF`; never infer one from the working directory or session
identifiers.

To use a non-default port:

```bash
pallium setup codex --port 9999
```

<a id="verify-its-working"></a>

## Verify the connection

After setup, open two Codex tasks connected to the same local Pallium service.
They may use different Git repositories.

### Verify Relay

1. In the second task, ask: “Use Pallium Relay to name this session `review`.”
2. In the first task, ask it to list Relay recipients and send a short message
   to `@review`.
3. Confirm that the second task receives the attributed message and can reply.

Qualified Windows and Linux paths can start a new turn in the exact Codex task.
On macOS and other unqualified paths, make a normal turn in the recipient task
to collect the pending message.

### Verify Session History

Use two tasks in the same repository container for this check.

1. In one task, record a clear decision or investigation finding.
2. In the other, ask it to search Session History for that earlier work.
3. Expand the relevant result and confirm that the nearby messages provide the
   expected context.

This uses `pallium_search_history` followed by `pallium_expand_source`. It does
not depend on automatic derived-memory injection.

History retry: keep a delivered-page ledger across query repair; retry the same failed page at most twice, continue unread pages, and keep page-specific lookup lineage. Revalidate completed sources by content revision; use bounded retries. A historical recap is not live state; verify current state live. See [procedure](../integrations/codex/skills/pallium-memory/references/history-replay.md).

### Optional: verify derived memory

If derived memory is configured, use `pallium_query` for the earlier decision or
inspect an automatically injected memory block. No injection is also a valid
outcome when Pallium abstains; use `pallium_query_debug` to inspect why.

<a id="how-it-works"></a>

## Delivery and recovery

### Explicit native queue mode for VS Code

For a Codex runtime with a native queue watcher, Pallium can use the existing
queue transport without Desktop MCP custody. In the service's `config/pallium.toml`,
set `[relay].codex_wake_transport = "queue"` and `[relay].codex_cli_path` to the
absolute path of the CLI bundled with that runtime. The CLI must support
`queue --profile pallium-relay --thread ... --message ...`. An explicit missing
or invalid executable fails closed; Pallium does not substitute another CLI.
Keep the runtime and service on the same Codex home and retain the normal
Pallium hook and Relay profile setup.

The equivalent service environment-file values are
`PALLIUM_CODEX_WAKE_TRANSPORT=queue` and `CODEX_CLI_PATH`; process environment
values override that file, which overrides TOML. These settings are local to
the configured service. Applying them requires the normal approved service
restart; setting variables only in a caller shell does not configure a
scheduled service. The default `auto` mode preserves existing Desktop routing.

In `auto` mode, the legacy `CODEX_CLI_PATH` hint becomes an explicit override
only when it names an absolute existing file. Other hints preserve an explicit
TOML pin, or leave normal CLI discovery in control when no pin exists. Relative
process hints still use the legacy resolver; service-file hints are not exported
to the process environment. In `queue` mode the environment value is an explicit
pin, so invalid or missing paths fail closed. Direct configuration and TOML pins
remain strict in both modes. An eligible override reaches both native queue
callers; it does not change which transport is selected.

Queue mode is explicit for all Codex recipients of that service. It does not
detect each session's host or use Desktop's unloaded-session wake. The native
watcher starts an eligible loaded session when idle; an unloaded session needs
an ordinary resume. A successful queue command establishes admission only,
not hook execution or receipt. Delivery is confirmed only after the real hook
emits the payload and ACKs it. Unknown submission results keep their existing
no-replay fence and never fall back to another transport.

The prompt hook requests up to eight deliveries and a 12,000-character Relay
budget. Its complete Relay context, including scope and omission notices, is
also capped at 10,000 UTF-8 bytes. It may shorten an existing paged payload view
and provide the exact continuation offset, or leave additional deliveries
unacknowledged for a later hook. Only emitted original claims are ACKed, after
output flush. An exact wake emits no sibling batch if its trigger cannot fit.
These local bounds do not establish native-provider execution or receipt.

### Default delivery behavior

Windows and Linux exact-session wake are qualified for tasks already loaded by
their Codex runtime. Supported Windows Desktop also wakes unloaded tasks through
the retained MCP path described below. Without that capability, a persisted
delivery stays pending for the next supported turn; native unloaded-queue
persistence is not claimed. Windows
additionally proves overtaken-wake suppression,
delivery-derived reply wake of an idle loaded sender, and a bounded remediation
round trip without manual turns. Remaining interrupted/restart lifecycle and
macOS qualification work retains next-turn delivery where active wake is not
qualified. Correlation telemetry is deferred until existing evidence cannot
diagnose a concrete failure.

Automatic wake is enabled by default on supported Windows Desktop. Normal
service-owned delivery has live payload/ACK witnesses for both idle and unloaded
tasks, each with one claim and a payload-only marker response. These checks used
ordinary authenticated MCP activity, without trial policy files or manual target
wakes. Normal setup forwards the host capability name
`CODEX_APP_TOOLS_PIPE_PATH` without copying its value. A real host capability and
authenticated source connection remain required; HTTP MCP and other platforms
retain their existing behavior. The approved policy checks fresh Desktop state: use the existing queue for
loaded-idle tasks and retained MCP for unloaded tasks. These trigger the prompt
and SessionStart payload hooks respectively. Working, unknown or disconnected
tasks remain pending. One scheduler selects one path, with no fallback after an
attempt or uncertain result. Non-interruption is
best-effort because the task can start working between the check and the wake.

A conclusively cancelled native connection failure does not require another
manual source turn: the next scheduled wake can reopen the same authenticated
source's Desktop connection and revalidate its process identity and tool catalog.
Source disconnect, identity or schema changes, and unresolved I/O stop this
recovery. A wake that may already have been submitted stays fenced; reconnecting
does not resend it. Legacy abandoned reservations still require their existing
receipt or expiry reconciliation and can delay later messages.

After a confirmed service exit, a previously accepted worker can re-register the
same authenticated source. Explicit busy rejection during readiness or
registration uses the existing bounded reconnect backoff, after resolved disposal;
uncertain responses and changed identity or capability do not. This retries
admission, not a message or tool call. First enrollment still requires an actual
runtime request. Installed restart-recovery qualification remains open.

A previously accepted worker also attempts bounded fresh authentication after a
resolved idle source-channel deadline or transport failure. It retains the old
service exit witness until the attempt settles, requires unchanged capability
and continuity, and never restores the cleared service registration. Exhausted
or uncertain recovery stops automatic attempts; a later runtime request follows
the existing admission rules.

New wake reservations start as `prepared`. Recovery can resume that exact
generation after a restart, but either wake path must atomically change it to
`uncertain` before submitting anything. Competing workers cannot submit the same
generation twice. An expired correlated hook claim can create a new prepared
generation under the existing claim-recovery policy; an active claim cannot.
Existing `reserved` rows are never reclassified as unattempted, and a submitted
or uncertain generation is never resumed merely because time has passed.

Retained Codex recovery can issue a new notification for the same still-pending,
unclaimed delivery after its persisted 60-second cooldown. Before rearming, the
retained service reads the current server-owned endpoint target through its
authenticated Desktop connection and requires exact idle or notLoaded state;
the SQLite generation compare-and-swap then rechecks the active target, pending
state, and zero attempts. This is a new notification after fresh eligibility,
not a retry of native transport I/O. Busy, unavailable, stale, or claimed
targets remain fenced for a later sweep. A large backward wall-clock correction
clamps the persisted deadline once to one new cooldown. A delayed original
notification can cause an extra empty wake; ACKed payloads are not re-emitted,
and crash-before-ACK behavior still follows the existing claim lease rather
than promising exactly-once execution.

### Hooks (Automatic)

Three hooks run automatically during Codex tasks:

UserPromptSubmit collects a bounded Relay batch before optional memory work on
ordinary prompts and exact wakes: up to eight blocks in a 12,000-character Relay
packet, plus the separately bounded scope block. An exact wake requires its
eligible trigger first, then eligible siblings for that endpoint; a missing or
unrenderable trigger, or one held by an unexpired claim, cannot be replaced by
other pending work. Expired claim leases remain recoverable.
Long messages use attributed prefixes and existing status-page continuations.
SessionStart and other integrations retain their existing budgets.

Emission and flush precede per-message ACKs under the shared hook deadline. A lost
or partial ACK can cause emitted messages to return after lease expiry; receipt
does not prove task execution. The backlog notice is a selection-time count, and
remaining messages need later eligible hook turns. Batching does not force a busy
task to accept a native wake or bypass its generation and no-replay fences.

| Hook | What it does |
|---|---|
| **SessionStart** | Registers or resumes the task and can provide orientation from earlier work. |
| **UserPromptSubmit** | Records the user turn, claims automatic Relay deliveries after turn admission, and runs optional derived-memory lookup. |
| **Stop** | Records the assistant turn and updates the task lifecycle used by Relay and history capture. |

Hooks are fail-safe and budget-capped. If Pallium is unavailable, they do not
block Codex. On a fresh start (`source: "clear"`), SessionStart skips optional
memory orientation.

## History and memory

Session History works without derived memory. Derived memory is optional and
disabled by default; provider-backed packages require a configured provider and
model.

### Scoping

Each repo gets its own Pallium container for Session History and configured
derived memory, derived from the git remote URL:

| Scenario | Container |
|----------|-----------|
| Git repo with remote | `git:github.com/user/repo` |
| Git repo, no remote | `repo:<root-commit-hash>` |
| Not a git repo | `path:<hash-of-cwd>` |

Relay also requires the sender's trusted container scope, but exact endpoint IDs
and service-global `@name` addresses route across containers connected to the
same local service. Ordinary recipient discovery remains container-local.

Multiple Codex tasks in the same repo share the History and memory container but
keep distinct threads.

### Shared Session History

If you also use Claude Code with Pallium, both integrations record Session
History in the same repository container. A turn recorded in Claude Code is
searchable from Codex and vice versa. Configured derived memory follows the
same scope.

The `source_type` field (`"codex"` or `"claude-code"`) records where each item
came from; it does not change retrieval.

### Optional derived-memory capture

When enabled, Pallium can extract structured memory from ingested conversation turns:

- **Decisions** — "We chose X because Y"
- **Investigation outcomes** — "Root cause: stale cache after deploy"
- **Task checkpoints** — "Blocked on X, next step: Y"
- **Atomic facts** — names, dates, preferences, events
- **Interests and constraints** — expressed preferences and stated limits

Not everything is remembered. Short prompts (<20 chars), slash commands, and
duplicate prompts (within 5 minutes) are filtered. Assistant responses over
20K chars are skipped.

## Update and removal

Re-run `pallium setup codex` from the checkout you intend to keep after
updating Pallium. Restart Codex to load the updated integration. Review changed
hooks when prompted; use `--replace-existing-checkout` only for an intentional
checkout move.

Back up your host configuration and close affected sessions before removing the
integration:

```bash
pallium setup codex --uninstall
```

Uninstall removes this host's managed MCP registration, hooks, instructions and
skill. It also deletes the shared `~/.pallium/hooks/state` directory, which can
affect other active Claude Code or Codex sessions using that state. It preserves
the service and stored History and memory.

To remove the service registration separately, use `pallium service uninstall`.
Data is preserved unless `--remove-data` is requested. That option only deletes
the marked default `~/.pallium` service home; custom homes are refused and must
be inspected and removed manually.

<a id="troubleshooting"></a>

## Compatibility and troubleshooting

| Symptom | Check |
|---|---|
| Pallium tools are unavailable and the `pallium` server is missing or invalid | Run `pallium service status`, re-run `pallium setup codex`, then restart Codex. |
| Relay recipient is missing | Make a normal turn in both tasks and confirm they use the same local Pallium service. Ordinary discovery is container-local; use a known exact endpoint ID or service-global `@name` for cross-container routing. |
| Relay message remains pending | Make a normal recipient turn or inspect `pallium_relay_status`; active wake is not qualified on every path. |
| A `Pallium Relay wake for relay-delivery-...` turn has no accompanying `[Pallium Relay message ...]` block | Inspect that exact delivery with `pallium_relay_trace`. Do not call receive or resend based only on the missing block. A wake accompanied by the message block is normal. |
| Session History search is empty | Confirm hooks exist in `~/.codex/hooks.json` and search for a distinctive phrase from the earlier turn. |
| The `pallium` server is enabled, but a long-running task has no Pallium MCP tools | In Codex Desktop, open **Settings → MCP servers → Pallium → Restart**. If the current task remains stale, restart Codex; create a new task only as a last resort because it loses task continuity. Hook delivery is independent of MCP tool exposure. This matches the host-side symptom tracked in [openai/codex#26196](https://github.com/openai/codex/issues/26196). |
| Hooks do not run | Ensure `hooks = true` under `[features]` in `~/.codex/config.toml`, and approve the Pallium hooks if Codex asks you to review new or changed hook commands. If setup reports another live checkout, rerun it from the intended installation with `--replace-existing-checkout`, then review and restart Codex. |
| MCP reports “Relay scope requires container_ref” | Copy the injected `container_ref` exactly. If none was injected, check that hooks are enabled and trusted; an intentional hookless MCP integration may configure a trusted `PALLIUM_CONTAINER_REF`. Never infer scope from the working directory or session IDs. |
| Derived memory is absent or irrelevant | Derived memory is optional. Use `pallium_query_debug` before changing prompts or policy. |
| A manually started service gets no hook requests | Bind it to IPv4. The hooks call `127.0.0.1` directly, without a proxy, and do not try IPv6. The managed service already does this. |
| MCP reports “Pallium not configured” | Re-run setup; it supplies `PALLIUM_BASE_URL` automatically. |

Relay recovery receive uses current Codex request metadata: top-level `threadId`
and/or nested `x-codex-turn-metadata`, with every supplied task ID agreeing.
Missing or conflicting metadata fails closed before a delivery is claimed.
Normal hook delivery is independent of this recovery path.

### Plugin Installation (Experimental)

The integration is also structured as a Codex plugin at `integrations/codex/`.
Plugin-local hooks may not execute reliably in current Codex CLI versions.
Use `pallium setup codex` as the primary installation method.

For testing the plugin path:

```json
{
  "plugins": [{
    "name": "pallium-memory",
    "source": { "type": "path", "path": "/path/to/pallium/integrations/codex" }
  }]
}
```

## Reference

### Architecture

```
┌────────────────────────┐
│     Codex CLI          │
│                        │
│  hooks ──────────────────── HTTP ──┐
│  MCP tools (stdio) ─────── HTTP ──┤
└────────────────────────┘           │
                                     ▼
                              ┌─────────────┐
                              │   Pallium   │
                              │local service│
                              │             │
                              │ port 19836  │
                              └──────┬──────┘
                                     │
                              ┌──────▼──────┐
                              │ ~/.pallium/ │
                              │   data/     │
                              └─────────────┘
```

Pallium runs as an always-on local service independent of Codex's lifecycle.
Multiple Codex sessions (same or different repos) share one Pallium instance.
Relay routes exact endpoint IDs and service-global `@name` addresses across
containers on that service. Session History and configured derived memory stay
scoped by `container_ref` (derived from the git remote URL).

### MCP Tools (Explicit)

The main operations are:

| Need | Tools |
|---|---|
| Get this session's Relay address | `pallium_relay_address` (identity is resolved by the integration) |
| Find a recipient when its container is unknown | `pallium_relay_discover_recipients` (read-only candidates; verify before sending) |
| Send or reply through Relay | `pallium_relay_recipients`, `pallium_relay_name`, `pallium_relay_send`, `pallium_relay_reply`, `pallium_relay_status` |
| Search earlier sessions | `pallium_search_history`, then `pallium_expand_source` for surrounding turns |
| Use optional derived memory | `pallium_query`, `pallium_expand`, `pallium_flag_memory`, `pallium_rate_memory`, `pallium_ingest`, and the explicit memory-write tools |
| Check the service | `pallium_status` |

`pallium_relay_receive` and `pallium_relay_ack` are recovery or non-hook
integration tools. Do not use them in a task receiving Relay automatically
through hooks.

### Configuration

#### Optional Windows shadow observation (under review)

This is a diagnostic development mode, not unloaded-session wake delivery.
Ordinary setup leaves it off. An approved operator policy can be provisioned
separately with:

```text
pallium setup codex --bridge-shadow-provision approved-policy.json --expected-policy-revision 0
```

This command changes only the protected shadow policy, not hooks, MCP configuration,
model, effort or delivery behavior. A subsequent revision requires the exact previous
revision. The [bridge design](designs/codex-mcp-desktop-bridge.md#shadow-only-implementation-contract)
defines the one-pair authority and lifecycle. Do not enable it globally or interpret
an enrolled/eligible status as delivered. Live activation remains separately gated.

| Setting | Default | Override |
|---------|---------|----------|
| Service port | 19836 | `--port` on setup/install commands, or `PALLIUM_PORT` env var |
| HTTP timeout | 6s | Hardcoded (Codex allows 8s for hooks) |
| Session dedup window | 5 minutes | Hardcoded |
| Injection budget (SessionStart) | 1200 chars (~300 tokens) | Hardcoded |
| Injection budget (UserPromptSubmit) | 2400 chars (~600 tokens) | Hardcoded |
| Prompt min length | 20 chars | Hardcoded |
| Content-length gate (Stop) | 20K chars | Hardcoded |

### Differences from Claude Code Integration

| Aspect | Claude Code | Codex |
|--------|-------------|-------|
| Hook events | SessionStart, UserPromptSubmit, Stop, PreCompact | SessionStart, UserPromptSubmit, Stop |
| PreCompact | Re-injects before context compaction | Not available (no equivalent event) |
| Config files | `~/.claude/settings.json`, `~/.claude/CLAUDE.md` | `~/.codex/config.toml`, `~/.codex/hooks.json`, `~/.codex/AGENTS.md` |
| MCP transport | stdio (local process) | stdio (local process) |
| Setup command | `pallium setup claude-code` | `pallium setup codex` |

### Concurrent Sessions

Multiple Codex sessions on the same local Pallium service work correctly:

- Each task has its own thread (from `session_id`)
- Exact endpoint IDs and service-global `@name` addresses route Relay across
  containers; ordinary recipient discovery remains container-local
- Tasks in the same repo share Session History
- Configured derived memory follows the same container scope
- Thread-level state doesn't leak between tasks
- SQLite WAL mode handles concurrent reads safely
- Per-session dedup state files eliminate race conditions
