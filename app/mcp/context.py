"""Environment-based context resolution for Pallium MCP server."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterator

from core.container_ref import canonicalize_container_ref


@dataclass(frozen=True)
class PalliumContext:
    """Resolved Pallium connection and scope context."""

    base_url: str | None = None
    container_ref: str | None = None
    thread_ref: str | None = None
    actor_ref: str | None = None
    agent_ref: str | None = None
    visibility: str | None = None
    # The calling session's own endpoint and generation, when a Relay write must check them.
    relay_endpoint: tuple[str, int] | None = None

    @property
    def is_configured(self) -> bool:
        return self.base_url is not None


@dataclass(frozen=True)
class HermesMcpIdentity:
    """Trusted host identity and optional admitted reply data for one MCP request."""

    session_id: str
    turn_id: str
    reply_delivery_id: str | None = None
    reply_receipt: str | None = None


@dataclass(frozen=True)
class HermesMcpRequest:
    """Immutable per-request Hermes scope; never stored in process environment."""

    context: PalliumContext
    identity: HermesMcpIdentity


_hermes_request: ContextVar[HermesMcpRequest | None] = ContextVar("pallium_hermes_mcp_request", default=None)


def current_hermes_request() -> HermesMcpRequest | None:
    return _hermes_request.get()


@contextmanager
def bind_hermes_request(request: HermesMcpRequest) -> Iterator[None]:
    token: Token[HermesMcpRequest | None] = _hermes_request.set(request)
    try:
        yield
    finally:
        _hermes_request.reset(token)


def _canonicalize_container_ref(value: str | None) -> str | None:
    # Thin alias — the authoritative rule now lives in core.container_ref so the
    # server and this MCP boundary share one definition. Kept for existing
    # imports/tests that reference this name.
    return canonicalize_container_ref(value)


def _ancestor_pids() -> list[int]:
    """This process's parents. A launcher may sit between Claude and this server. Raises if unknown."""
    if sys.platform == "win32":
        from app.codex_bridge_pipe import _parent_pids

        parent_of = _parent_pids().get
    elif Path("/proc/self/stat").exists():
        def parent_of(pid: int) -> int:
            return int(Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[1])
    else:
        return [os.getppid()]
    pids: list[int] = []
    pid: int | None = os.getppid()
    while pid and pid not in pids:
        pids.append(pid)
        pid = parent_of(pid)
    return pids


def _claude_file_session(path: Path, pid: int, socket: str) -> str | None:
    """The session a Claude process says it has open; None if it has no file or is another Claude."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(record, dict):
        raise ValueError("unreadable Claude session file")
    if record.get("messagingSocketPath") != socket:
        return None
    session_id = record.get("sessionId")
    if (
        record.get("pid") != pid
        or not isinstance(session_id, str)
        or session_id != session_id.strip()
        or not 0 < len(session_id) <= 255
    ):
        raise ValueError("conflicting Claude session file")
    return session_id


_claude_host_pid: dict[str, int] = {}


def _host_claude_session(socket: str) -> str | None:
    """The open session of the Claude process that owns this server, or None when that is not certain.

    The session ID inherited at launch goes stale: /clear and /resume change it in a running process.
    So the process is remembered, never its session.
    """
    sessions = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "sessions"
    for attempt in range(3):
        if attempt:
            time.sleep(0.02)  # Claude may be replacing the file right now.
        try:
            pids = [_claude_host_pid[socket]] if socket in _claude_host_pid else _ancestor_pids()
            found = [(pid, session) for pid in pids
                     if (session := _claude_file_session(sessions / f"{pid}.json", pid, socket))]
        except Exception:
            continue
        if len(found) == 1:
            _claude_host_pid[socket], session = found[0]
            return session
    return None


def _hook_state_dir() -> Path:
    return Path.home() / ".pallium" / "hooks" / "state"


def _follows_mailbox(agent_ref: str | None) -> bool:
    """Whether hooks, not a configured scope or session, say where this Claude session is addressed."""
    return agent_ref == "claude-code" and not any(
        os.environ.get(name) is not None for name in ("PALLIUM_CONTAINER_REF", "PALLIUM_THREAD_REF")
    )


def claude_mailbox_context(
    ctx: PalliumContext, runtime: str | None, session_ref: str | None,
) -> tuple[PalliumContext, str | None]:
    """The scope of this Claude session's one mailbox, with the exact endpoint every write must still find.

    Hooks save it when a turn is confirmed. The project the session works in does not matter.
    """
    if not _follows_mailbox(ctx.agent_ref) or not (ctx.thread_ref or os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET")):
        return ctx, None
    if runtime != "claude-code" or not session_ref or session_ref != ctx.thread_ref:
        return ctx, (
            "Error: the runtime and session must be this session's own. Copy agent_ref and thread_ref "
            "from the injected Pallium scope. Nothing was sent or changed."
        )
    if not re.fullmatch(r"[A-Za-z0-9_-]+", session_ref):
        return ctx, None  # Hooks keep no state for it.
    from core.claude_wake import _open_atomic_state_file

    state = None
    for attempt in range(3):
        if attempt:
            time.sleep(0.02)
        try:
            with _open_atomic_state_file(_hook_state_dir() / "sessions" / f"{session_ref}.json") as stream:
                state = json.loads(stream.read())
            break
        except FileNotFoundError:
            return ctx, None  # No hooks: this call may be what creates the address.
        except (OSError, ValueError):
            continue
    unsure = (
        "Error: this session's Relay mailbox is not confirmed. Nothing was sent or claimed. "
        "Retry after the next prompt."
    )
    if not isinstance(state, dict) or state.get("mailbox_lost"):
        return ctx, unsure
    container_ref = state.get("last_confirmed_container_ref")
    endpoint_id = state.get("last_confirmed_endpoint_id")
    generation = state.get("last_confirmed_scope_generation")
    # Where hooks run, only their first answered turn creates the address.
    if not (
        isinstance(container_ref, str) and container_ref and isinstance(endpoint_id, str)
        and re.fullmatch(r"relay-session-[0-9a-f]{32}", endpoint_id)
        and type(generation) is int and generation >= 0
    ):
        return ctx, unsure
    return replace(ctx, container_ref=container_ref, relay_endpoint=(endpoint_id, generation)), None


def _runtime_thread_ref(agent_ref: str | None) -> str | None:
    """Resolve a session ID supplied by the owning runtime, never by the model."""
    if agent_ref == "codex":
        return None
    if agent_ref != "claude-code":
        return None
    if socket := os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET"):
        return _host_claude_session(socket)
    inherited = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if inherited:
        return inherited
    parent_pid = os.getppid()
    registry = Path.home() / ".claude" / "sessions" / f"{parent_pid}.json"
    try:
        record = json.loads(registry.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    session_id = record.get("sessionId")
    if record.get("pid") != parent_pid or not isinstance(session_id, str):
        return None
    session_id = session_id.strip()
    return session_id if 0 < len(session_id) <= 255 else None


def resolve_codex_thread_ref(meta: object) -> tuple[str | None, str | None]:
    """Resolve Codex task identity from one MCP request's transport metadata."""
    if meta is None:
        values: dict[str, object] = {}
    elif isinstance(meta, Mapping):
        values = dict(meta)
    elif callable(model_dump := getattr(meta, "model_dump", None)):
        dumped = model_dump()
        if not isinstance(dumped, Mapping):
            return None, "invalid Codex request metadata"
        values = dict(dumped)
    else:
        return None, "invalid Codex request metadata"
    supplied: list[object] = []
    if "threadId" in values:
        supplied.append(values["threadId"])
    nested = values.get("x-codex-turn-metadata")
    if nested is not None:
        if not isinstance(nested, Mapping):
            return None, "metadata x-codex-turn-metadata must be an object"
        for key in ("thread_id", "session_id"):
            if key in nested:
                supplied.append(nested[key])
    if not supplied:
        return None, "missing Codex task identity metadata"
    if any(
        not isinstance(value, str)
        or value != value.strip()
        or not 0 < len(value) <= 255
        or not value.isprintable()
        for value in supplied
    ):
        return None, "invalid Codex task identity metadata"
    if len(set(supplied)) != 1:
        return None, "conflicting Codex task identity metadata"
    return supplied[0], None


def resolve_opencode_thread_ref(meta: object) -> tuple[str | None, str | None]:
    """Read OpenCode's request-local correlation ID, not an authorization grant."""
    if isinstance(meta, Mapping):
        values = meta
    elif callable(model_dump := getattr(meta, "model_dump", None)):
        values = model_dump()
    else:
        return None, None
    if not isinstance(values, Mapping) or "ai.opencode/sessionID" not in values:
        return None, None
    if any(key in values for key in ("threadId", "turnId", "x-codex-turn-metadata", "pallium_hermes")):
        return None, "conflicting OpenCode runtime metadata"
    session_id = values["ai.opencode/sessionID"]
    if (
        not isinstance(session_id, str)
        or session_id != session_id.strip()
        or not 0 < len(session_id) <= 255
        or not session_id.isprintable()
    ):
        return None, "invalid OpenCode session identity metadata"
    return session_id, None


def resolve_context(
    *,
    container_ref: str | None = None,
    thread_ref: str | None = None,
    actor_ref: str | None = None,
    agent_ref: str | None = None,
    visibility: str | None = None,
) -> PalliumContext:
    """Merge explicit parameters with environment variable defaults.

    Resolution order: explicit parameter > environment variable > None.
    """
    hermes_request = current_hermes_request()
    if hermes_request is not None:
        return PalliumContext(
            base_url=hermes_request.context.base_url,
            container_ref=hermes_request.context.container_ref,
            thread_ref=hermes_request.identity.session_id,
            actor_ref=hermes_request.context.actor_ref,
            agent_ref="hermes",
            visibility=hermes_request.context.visibility,
        )

    resolved_agent = agent_ref if agent_ref is not None else os.environ.get("PALLIUM_AGENT_REF")
    resolved_thread = thread_ref if thread_ref is not None else os.environ.get("PALLIUM_THREAD_REF")
    return PalliumContext(
        base_url=os.environ.get("PALLIUM_BASE_URL"),
        container_ref=_canonicalize_container_ref(container_ref if container_ref is not None else os.environ.get("PALLIUM_CONTAINER_REF")),
        thread_ref=resolved_thread or _runtime_thread_ref(resolved_agent),
        actor_ref=actor_ref if actor_ref is not None else os.environ.get("PALLIUM_ACTOR_REF"),
        agent_ref=resolved_agent,
        visibility=visibility if visibility is not None else os.environ.get("PALLIUM_VISIBILITY"),
    )

_RELAY_CONTAINER_REF_MAX_CHARS = 512


def _valid_relay_scope_value(value: object, *, max_chars: int) -> str | None:
    if not isinstance(value, str) or value != value.strip():
        return None
    return value if 0 < len(value) <= max_chars and value.isprintable() else None


def resolve_relay_context(
    *, container_ref: str | None = None
) -> tuple[PalliumContext | None, str | None]:
    """Resolve the trusted Relay container scope."""
    hermes_request = current_hermes_request()
    if hermes_request is not None:
        supplied = _valid_relay_scope_value(container_ref, max_chars=_RELAY_CONTAINER_REF_MAX_CHARS)
        if container_ref is not None and supplied is None:
            return None, "Error: Relay scope requires a non-blank container_ref."
        requested = _canonicalize_container_ref(supplied) if supplied is not None else None
        if requested is not None and requested != hermes_request.context.container_ref:
            return None, "Error: Relay scope conflicts with configured Hermes scope."
        return resolve_context(), None

    supplied_container = _valid_relay_scope_value(
        container_ref, max_chars=_RELAY_CONTAINER_REF_MAX_CHARS
    )
    if container_ref is not None and supplied_container is None:
        return None, "Error: Relay scope requires a non-blank container_ref."

    configured_container = os.environ.get("PALLIUM_CONTAINER_REF")
    if configured_container is not None:
        configured_container = _valid_relay_scope_value(
            configured_container, max_chars=_RELAY_CONTAINER_REF_MAX_CHARS
        )
        if configured_container is None:
            return None, "Error: Configured Relay scope is invalid."
        configured_container = _canonicalize_container_ref(configured_container)

    if container_ref is None:
        if configured_container is None:
            return None, (
                "Error: Relay scope requires container_ref. Copy the injected "
                "container_ref exactly. If none was injected, check that Pallium "
                "hooks are enabled and trusted, or configure PALLIUM_CONTAINER_REF "
                "for an intentional hookless MCP integration. Do not infer Relay "
                "scope from the working directory or session IDs."
            )
        return resolve_context(container_ref=configured_container), None

    requested_container = _canonicalize_container_ref(supplied_container)
    if configured_container is not None and requested_container != configured_container:
        return None, "Error: Relay scope conflicts with configured trusted scope."
    return resolve_context(container_ref=requested_container), None
