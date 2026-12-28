# Claude Code Integration

This guide connects Claude Code to the local Pallium service. The integration
registers each session, records governed turns for Session History, delivers
Relay messages, and supports Pallium's optional derived-memory behavior.

<a id="what-you-get"></a>

## Capabilities

### Relay

- send messages to another connected session; current integrations are Claude
  Code, Codex, OpenCode, and Hermes
- receive attributed messages and reply to the sender
- wake an existing Claude Code session on qualified Windows and Linux paths
- keep undelivered messages for the next normal turn

### Session History

- record user and assistant turns from Claude Code sessions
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

To manage the service:

| Command | Effect |
|---------|--------|
| `pallium service stop` | Stop the running service |
| `pallium service restart` | Restart the installed service on Linux |
| `scripts/restart-service.ps1` | Restart the installed service for local Windows development and clear stale child processes |
| `pallium service uninstall` | Remove OS registration (data preserved) |
| `pallium service uninstall --remove-data` | Remove registration and the managed default service home; custom homes are refused |

For debugging, run in the foreground:

```bash
pallium service run --port 19836
```

### 2. Register with Claude Code

```bash
pallium setup claude-code
```

This command:

1. Registers Pallium's session-bound stdio MCP server at Claude's user scope
2. Registers 4 hook scripts (SessionStart, UserPromptSubmit, Stop, PreCompact)
3. Appends Pallium agent instructions to `~/.claude/CLAUDE.md`
4. Deploys the managed `pallium-memory` skill to `~/.claude/skills/pallium-memory`
5. Creates the hook state directory for dedup tracking
6. Verifies the Pallium service is reachable

If skill replacement and restoring the old skill both fail, setup reports both
errors and the retained previous-tree path. Keep that recovery directory until
the old skill has been recovered. Successful replacement or restoration removes
the staging files.

<a id="verify-its-working"></a>

## Verify the connection

After setup, open two Claude Code sessions in the same Git repository.

### Verify Relay

1. In the second session, ask: “Use Pallium Relay to name this session `review`.”
2. In the first session, ask it to list Relay recipients and send a short message
   to the verified `@review` name.
3. Confirm that the second session receives the attributed message and can reply.

Qualified Windows and Linux installations can start a new Claude Code turn. On
macOS and other unqualified paths, make a normal turn in the recipient session
to collect the pending message.

### Verify Session History

1. In one session, record a clear decision or investigation finding.
2. In the other, ask it to search Session History for that earlier work.
3. Expand the relevant result and confirm that the nearby messages provide the
   expected context.

This uses `pallium_search_history` followed by `pallium_expand_source`. It does
not depend on automatic derived-memory injection.

History retry: keep a delivered-page ledger across query repair; retry the same failed page at most twice, continue unread pages, and keep page-specific lookup lineage. Revalidate completed sources by content revision; use bounded retries. A historical recap is not live state; verify current state live. See [procedure](../integrations/claude-code/skills/pallium-memory/references/history-replay.md).

### Optional: verify derived memory

If derived memory is configured, use `pallium_query` for the earlier decision or
inspect an automatically injected memory block. No injection is also a valid
outcome when Pallium abstains; use `pallium_query_debug` to inspect why.

<a id="how-it-works"></a>

## Delivery and recovery

Claude Code wake is qualified on Windows and on the installed Linux UDS path
tested on Ubuntu 24.04 with Claude Code 2.1.250. macOS wake remains
qualification work and retains next-turn delivery.

### Opt-in wake mod

A session that was resumed and left alone has not run a turn, so Pallium cannot
tell that it is idle. It does not wake until someone types. The Pallium mod
removes that limit, because Claude Code itself holds a mod's prompt until the
session is idle. It applies to interactive terminal sessions; `-p` runs and
sessions without it keep the usual wake path.

`pallium setup claude-code` does not install the mod. You install it once for each
Claude profile. Before you start:

- Pallium's hooks must already work in that profile, and the hooks, the running
  service and the mod must come from the same Pallium version. Without them the mod
  does nothing useful.
- Setup writes hooks, instructions and the skill to `~/.claude`, even when
  `CLAUDE_CONFIG_DIR` selects another profile. The commands below follow
  `CLAUDE_CONFIG_DIR`, so check that both use the same profile.
- Use the stable checkout that Pallium is installed from, not a temporary worktree.
  Claude Code runs the mod directly from that folder.

Install, with the full path to that checkout:

```bash
claude plugin marketplace add /path/to/pallium/integrations/claude-code
claude plugin install pallium-wake@pallium
```

This uses Claude Code's user scope, so it covers every project in the profile. New
sessions then load the mod with plain `claude`, `claude --resume` and
`claude --continue`. A session that is already open does not change automatically.

- **Trust:** this was tested with an ordinary interactive start in a folder that was
  already trusted. Accept Claude Code's trust prompt for a new folder, then start a
  new session there.
- **Limits:** `--bare`, `--safe-mode`, `disableAllHooks` or an organization's plugin
  policy can keep the mod from loading.
- **Updates:** the next new session runs the mod that is in the checkout, with no
  update command. Claude Code also keeps a copy in its plugin cache. That copy and
  the version it reports can be out of date, and are not what runs.

Remove it before you move or delete the checkout:

```bash
claude plugin uninstall pallium-wake@pallium
claude plugin marketplace remove pallium
```

This does not touch Pallium's hooks or MCP server. `pallium setup claude-code
--uninstall` does not remove the mod.

To try the mod in one session without installing it:

```bash
claude --plugin-dir /path/to/pallium/integrations/claude-code/mod
```

Install, plain, resumed and continued starts, updates between sessions and removal
were checked on Windows with Claude Code 2.1.357.

How it works:

- Pallium touches one small file for each due session and Claude Code reports the
  change to the mod. There is no polling.
- The file is only a hint. It holds no address, credential or prompt text.
- The mod never sends Claude's credentials. It makes a key for the session, and the
  SessionStart hook registers that key with the pinned local service. The mod and the
  service then sign every request and answer with it. The mod writes the wake prompt
  itself.
- Each wake is submitted once. If the outcome is unknown, Pallium does not submit it
  again and does not wake that session for later messages either. They stay pending
  until the session's next prompt, or until they expire. A typed prompt reads the
  mail, but does not always clear the unfinished wake, so the session may still not
  wake by itself afterwards.
- At startup the mod waits until Claude Code says whether a person is at the prompt, for
  one second at most. If the answer does not come in time, the session keeps the usual
  wake path. A `-p` run started from inside another Claude session may start up to a
  second later for this reason.
- If the service's answer is unclear when a session resumes, nothing is claimed. The
  mail waits for a wake or for the next prompt.

### Hooks (Automatic)

Four hooks run automatically during Claude Code sessions:

| Hook | What it does |
|---|---|
| **SessionStart** | Registers or resumes the session and can provide orientation from earlier work. |
| **UserPromptSubmit** | Records the user turn, handles normal next-turn Relay delivery, and runs optional derived-memory lookup. |
| **Stop** | Records the assistant turn, marks the session idle, and participates in qualified wake/continuation delivery. |
| **PreCompact** | Preserves the latest session evidence and can re-query optional derived memory before compaction. |

Hooks are fail-safe and budget-capped. If Pallium is unavailable, they do not
block Claude Code.

Wake intents are published before their loopback request. The hook and service
serialize each exact scoped intent through the same persistent `.lock` sidecar;
the lock file contains no credentials and is left in place so process exit can
release ownership safely. A hook can still return a bounded failure if it
cannot acquire the lock. Mixed hook/service versions do not share this protocol,
so coordinated installation is required for the race protection.

## History and memory

Session History works without derived memory. Derived memory is optional and
disabled by default; provider-backed packages require a configured provider and
model.

### Scoping

Each repo gets its own container for Session History and configured derived
memory, derived from the git remote URL:

| Scenario | Container |
|----------|-----------|
| Git repo with remote | `git:github.com/user/repo` |
| Git repo, no remote | `repo:<root-commit-hash>` |
| Not a git repo | `path:<hash-of-cwd>` |

Multiple Claude Code sessions in the same repo share the container but keep
distinct threads. History and configured derived memory follow that scope.
Relay requires trusted sender scope, but exact endpoint IDs and service-global
`@name` addresses route across containers on the same service. Ordinary recipient
discovery remains container-local.

### Optional derived-memory capture

When enabled, Pallium can extract structured memory from ingested conversation turns:

- **Decisions** — "We chose X because Y"
- **Investigation outcomes** — "Root cause: stale cache after deploy"
- **Task checkpoints** — "Blocked on X, next step: Y"
- **Atomic facts** — names, dates, preferences, events
- **Interests and constraints** — expressed preferences and stated limits

Not everything is remembered. Short prompts (<20 chars), slash commands, and
duplicate prompts (within 5 minutes) are filtered. Assistant responses over
20K chars are skipped (avoids ingesting large tool dumps).

### Correcting derived memory

When an injected memory is incorrect, outdated, or nonsensical, Claude can
flag it using the `pallium_flag_memory` MCP tool. Each injected memory block
includes a `ref:<id>` that identifies it.

The `source_ref` parameter is optional — in local mode it auto-resolves to
the git user identity or `"local"`.

After 2 independent flags from different sessions, the memory is suppressed
and stops appearing in results. For details on the flagging mechanism, see
[agent-integration.md — Flagging Wrong Memories](agent-integration.md#flagging-wrong-memories).

### Optional derived-memory policy

The optional `[injection.policy]` configuration controls whether each derived
memory type may appear proactively, only after an event, only on demand, or not
at all. It does not control Relay or deliberate Session History search.

See [Configuration — Injection Policy](configuration.md#injection-policy-abstention),
[Derived Memory](derived-memory.md#when-pallium-returns-nothing), and the
[detailed policy specification](specs/2026-06-27-injection-policy-abstention.md).

## Update and removal

Re-run `pallium setup claude-code` from the checkout you intend to keep after
updating Pallium. Restart Claude Code to load the updated integration. Re-run
setup with `--port <port>` when retargeting the service.

Back up your host configuration and close affected sessions before removing the
integration:

```bash
pallium setup claude-code --uninstall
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
| Pallium tools are unavailable | Run `pallium service status`, then re-run `pallium setup claude-code`. |
| Relay recipient is missing | Make a normal turn in both sessions and confirm they use the same local service. Ordinary discovery is container-local; use an exact endpoint or service-global `@name` for cross-container routing. |
| Relay message remains pending | Make a normal recipient turn or inspect `pallium_relay_status`; active wake is not qualified on every platform. |
| Session History search is empty | Confirm the hooks are present in `~/.claude/settings.json` and search for a distinctive phrase from the earlier turn. |
| Hook errors or slow responses | Check `http://localhost:19836/debug/queue/health` and the configured embedding provider. |
| Derived memory is absent or irrelevant | Derived memory is optional. Use `pallium_query_debug` before changing prompts or policy. |
| A manually started service gets no hook requests | Bind it to IPv4. The hooks call `127.0.0.1` directly, without a proxy, and do not try IPv6. The managed service already does this. |
| MCP reports “Pallium not configured” | Re-run setup; it supplies `PALLIUM_BASE_URL` automatically. |

## Reference

### Architecture

```
┌────────────────────────┐
│     Claude Code        │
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

Pallium runs as an always-on local service independent of Claude Code's
lifecycle. Multiple Claude Code sessions (same or different repos) share one
Pallium instance. Session History and configured derived memory are scoped by
`container_ref` (derived from the git remote URL). Relay routes exact endpoint
IDs and service-global `@name` addresses across containers on that service.

### MCP Tools (Explicit)

The main operations are:

| Need | Tools |
|---|---|
| Get this session's Relay address | `pallium_relay_address` (identity is resolved by the integration) |
| Find a recipient when its container is unknown | `pallium_relay_discover_recipients` (read-only candidates; verify before sending) |
| Send or reply through Relay | `pallium_relay_recipients`, `pallium_relay_name`, `pallium_relay_send`, `pallium_relay_reply`, `pallium_relay_status` |
| Search earlier sessions | `pallium_search_history`, then `pallium_expand_source` for surrounding turns |
| Use optional derived memory | `pallium_query`, `pallium_expand`, `pallium_flag_memory`, `pallium_ingest`, and the explicit memory-write tools |
| Check the service | `pallium_status` |

`pallium_relay_receive` and `pallium_relay_ack` are recovery or non-hook
integration tools. Do not use them in a session receiving Relay automatically
through hooks.

### Configuration

| Setting | Default | Override |
|---------|---------|----------|
| Service port | 19836 | `--port` on setup/install commands; re-run setup to retarget hooks (`PALLIUM_PORT` must match the pinned port) |
| HTTP timeout | 6s | Hardcoded (Claude Code allows 8s) |
| Session dedup window | 5 minutes | Hardcoded |
| Injection budget (SessionStart) | 1200 chars (~300 tokens) | Hardcoded |
| Injection budget (other hooks) | 2400 chars (~600 tokens) | Hardcoded |
| Prompt min length | 20 chars | Hardcoded |
| Content-length gate (Stop) | 20K chars | Hardcoded |

Claude setup pins the hook port and Relay wake directory to one service instance.
Re-run `pallium setup claude-code --port <port>` after upgrading existing hooks or changing
the target instance. If the service is offline, default-port setup can pin the
installed database; custom offline setup needs an explicit `PALLIUM_RELAY_SQLITE_URL`.
A missing or mismatched binding stops wake intent writes instead of risking replay
by a different instance. An outage after setup keeps the pinned write-ahead path.

### Concurrent Sessions

Multiple Claude Code sessions on the same local Pallium service can coexist:

- Each session has its own thread (from `session_id`)
- Sessions in the same repo share Session History
- Exact endpoints and service-global `@name` addresses route Relay across containers
- Configured derived memory follows the same container scope
- Thread-level state doesn't leak between sessions
- SQLite WAL mode handles concurrent reads safely
- Per-session dedup state files eliminate race conditions
