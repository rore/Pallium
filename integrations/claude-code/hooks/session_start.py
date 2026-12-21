"""SessionStart hook — issues an orientation /query at session start.

The query is built from STRUCTURAL signals available at the hook (current
git branch + recently changed/committed file paths), not a fixed English
string. A generic phrase like "recent decisions, progress, and open tasks"
shares no vocabulary with topical memory subjects, so its candidates score
lexical≈0 and are correctly filtered by the retrieval grounding gates
(BM25 floor, set-level and content-overlap gates) — session-start injection
was effectively always empty as a result.

Grounding the query on branch/file signals produces real lexical overlap
with memories about the same work, so relevant proactive memories
(decision, constraint_memory) clear the gates on merit. When there is no
signal (detached/clean tree on a generic branch), the query falls back to
the generic phrase and the container simply abstains — which is the correct
behaviour, not a gap. This deliberately does NOT bypass any grounding gate
or re-admit demoted types; see the injection-policy-abstention spec.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import (
    RELAY_OUTPUT_BUDGET,
    RELAY_TURN_BUDGET,
    SUBPROCESS_TIMEOUT,
    derive_actor_ref,
    relay_turn,
    resolve_container_ref,
    emit_utf8,
    format_injection,
    pallium_request,
    pin_container,
    read_hook_input,
    redact_sensitive,
    register_claude_wake,
    register_claude_wake_bound,
    remaining_safe_time,
    start_hook_deadline,
    relay_request,
    format_relay,
    acknowledge_relay,
)

# Fallback when no structural signal is available. Kept for graceful
# degradation only — it is not expected to inject much (by design).
RETRIEVAL_FALLBACK_QUERY = "recent decisions, progress, and open tasks"

# Bound the number of changed-file basenames folded into the query so it
# stays a focused signal, not a dump of the whole tree.
_MAX_CHANGED_FILES = 8

# Generic branch names carry no work signal — treat as "no branch signal".
_GENERIC_BRANCHES = frozenset({"main", "master", "develop", "trunk", "head"})


def _git(cwd: str, *args: str, strip: bool = True) -> str:
    """Run a git command, returning stdout or "" on any failure.

    `strip=True` trims surrounding whitespace (safe for single-value output
    like a branch name). Porcelain/line-oriented output must pass
    `strip=False` — `git status --porcelain` encodes state in a leading
    2-column prefix whose first column can be a space, and a global strip
    would corrupt the first line's path offset.
    """
    timeout = min(SUBPROCESS_TIMEOUT, remaining_safe_time())
    if timeout <= 0:
        return ""
    try:
        result = subprocess.run(
            ["git", *args],
            capture_output=True, text=True, cwd=cwd, timeout=timeout,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout.strip() if strip else result.stdout


def _branch_tokens(cwd: str) -> list[str]:
    """Tokens from the current branch name, minus generic base branches."""
    branch = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    if not branch or branch.lower() in _GENERIC_BRANCHES:
        return []
    # Split on the usual branch separators; drop empties.
    raw = branch.replace("/", " ").replace("-", " ").replace("_", " ").split()
    return [t for t in raw if t]


def _changed_file_tokens(cwd: str) -> list[str]:
    """File-name stems from the working tree + recent commits.

    Combines `git status --porcelain` (uncommitted work) with the files
    touched in the last few commits, so a clean tree on an active branch
    still yields a signal. Returns de-duplicated basename stems.
    """
    paths: list[str] = []

    # strip=False: porcelain encodes state in the leading "XY " prefix; a
    # global strip would shift the first line and corrupt line[3:].
    status = _git(cwd, "status", "--porcelain", strip=False)
    for line in status.splitlines():
        # Porcelain format: "XY <path>" (path starts at column 3).
        path = line[3:].strip() if len(line) > 3 else ""
        if path:
            # Handle rename arrows "old -> new".
            path = path.split("->")[-1].strip()
            # Git C-quotes paths with special chars: "dir/odd name.py".
            path = path.strip('"')
            paths.append(path)

    recent = _git(cwd, "log", "-3", "--name-only", "--pretty=format:", strip=False)
    for line in recent.splitlines():
        line = line.strip()
        if line:
            paths.append(line)

    stems: list[str] = []
    seen: set[str] = set()
    for path in paths:
        stem = Path(path).stem  # basename without extension
        if stem and stem not in seen:
            seen.add(stem)
            stems.append(stem)
        if len(stems) >= _MAX_CHANGED_FILES:
            break
    return stems


def _derive_orientation_query(cwd: str) -> str:
    """Build a grounded orientation query from structural git signals.

    Falls back to the generic phrase when no branch/file signal exists.
    Redacted defensively in case a path or branch carries a secret.
    """
    tokens = _branch_tokens(cwd) + _changed_file_tokens(cwd)
    if not tokens:
        return RETRIEVAL_FALLBACK_QUERY
    query = " ".join(tokens)
    return redact_sensitive(query)


def _fetch_orientation(query_text: str, container_ref: str, actor_ref: str) -> list[dict]:
    response = pallium_request("POST", "/query", {
        "text": query_text,
        "container_ref": container_ref,
        "actor_ref": actor_ref,
        "visibility": "private",
        "limit": 5,
        # Tag the orientation query so it's distinguishable in audit-log
        # analysis (Phase 6 measurement) from per-message and Phase 4 triggers.
        "trigger_origin": "session_start_orientation",
    })
    if not response:
        return []
    return response.get("injectable_blocks", []) or []


def _arm_idle(session_id: str, container_ref: str, reply: dict) -> None:
    """Idle for the reply's accepted endpoint/generation; a legacy listener stays unbound.

    The guard skips it once a prompt of this process began; the service vetoes a wake
    while that prompt's mark stands.
    """
    if reply.get("claude_wake_binding") == 1:
        register_claude_wake_bound(
            session_id, container_ref, reply["session"].get("endpoint_id"),
            reply["session"].get("scope_generation"), origin="session_start",
        )
    else:
        register_claude_wake(session_id, container_ref, idle=True, origin="session_start")


def main() -> None:
    try:
        start_hook_deadline(8, host_reserve=1)
        payload = read_hook_input()
        cwd = payload.get("cwd", ".")
        session_id = payload.get("session_id")
        source = payload.get("source", "")
        container_ref = resolve_container_ref(cwd, session_id, True, False)
        actor_ref = derive_actor_ref(cwd, session_id)
        # Idle compaction has no later Stop to restore idle; keep the existing
        # registration and its state instead of re-registering busy.
        if source != "compact":
            register_claude_wake(session_id, container_ref, idle=False)

        relay_scope = format_injection(
            [], container_ref, budget_chars=RELAY_OUTPUT_BUDGET,
            thread_ref=session_id, actor_ref=actor_ref,
            agent_ref="claude-code", visibility="private",
        )
        # Compaction can run while idle with no model turn to read claimed
        # Relay context. Interactive startup/clear run in the background where a
        # later /clear or switch can discard their output, so they only register
        # the endpoint: one character fits no rendered delivery, leaving pending
        # work to the first eligible prompt. A tuple keeps non-string sources on
        # today's path.
        reply = relay_turn(
            "claude-code", session_id, container_ref,
            max_chars=1 if source in ("startup", "clear") else RELAY_TURN_BUDGET,
            timeout=0.75, request=relay_request,
        ) if relay_scope and source != "compact" else None
        relay_response = reply if isinstance(reply, dict) else {}
        # A started or resumed session waits for input with no Stop to come, so it
        # arms idle itself, but only on this turn's confirmed reply: a lost reply may
        # hide a committed scope move, and the next natural turn then decides.
        confirmed = (
            source in ("startup", "resume", "clear")
            and isinstance(relay_response.get("session"), dict) and "error" not in relay_response
        )
        relay_output, rendered = format_relay(
            relay_response.get("deliveries") or [],
            budget_chars=RELAY_OUTPUT_BUDGET,
            remaining_count=(
                relay_response.get("remaining_count")
                if relay_response.get("has_more") is True else 0
            ),
        )
        if rendered:
            if not emit_utf8("\n\n".join((relay_output, relay_scope))):
                return
            acked = acknowledge_relay(rendered, container_ref=container_ref)
            if confirmed and len(acked) == len(rendered):
                _arm_idle(session_id, container_ref, relay_response)
            sys.exit(0)
        if confirmed:
            _arm_idle(session_id, container_ref, relay_response)

        query_text = _derive_orientation_query(cwd)
        blocks = _fetch_orientation(query_text, container_ref, actor_ref)

        output = format_injection(blocks, container_ref, budget_chars=1200, thread_ref=session_id, actor_ref=actor_ref, agent_ref="claude-code", visibility="private")
        if output:
            emit_utf8(output)

    except Exception:
        print("pallium session_start hook error", file=sys.stderr)

    sys.exit(0)


if __name__ == "__main__":
    main()
