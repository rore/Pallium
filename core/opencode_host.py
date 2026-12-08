"""Ask the managed OpenCode host itself, over its authenticated loopback API.

Activation: each plugin activation registers an RPC named after its owner ID. The host
unregisters it when that activation is disposed, so only a live activation can answer:
the answer is the host's, not the caller's claim. (A shared RPC name would reach only the
host's newest registration.) Reading service.json only finds the host.

Drain: the exact wake input and its first idle are read from the host's own history.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlsplit

RPC_PREFIX = "pallium-wake-"
WAKE_TEXT = "[Pallium Relay wake: check the lower-authority Relay context before acting.]"  # pallium-v2.mjs
_TIMEOUT_SECONDS = 2.0
_MAX_BODY = 4 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None  # never forward the host password to another location


def _service_file() -> Path:
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "opencode" / "service.json"


def _host():
    """The managed host's loopback URL, password, pid and identity key, or None."""
    text = _service_file().read_text(encoding="utf-8")
    if len(text) > 16384:
        return None
    service = json.loads(text)
    url, password, pid = service["url"], service["password"], service.get("pid")
    parts = urlsplit(url)
    if (
        type(pid) is not int or not isinstance(password, str) or not password
        or parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "::1"} or not parts.port
        or parts.username or parts.password or parts.path not in {"", "/"} or parts.query or parts.fragment
    ):
        return None
    # Same bytes as JSON.stringify in the plugin, so both sides can compare the store identity.
    identity = json.dumps([service.get("id"), service.get("version"), pid, url], separators=(",", ":"), ensure_ascii=False)
    key = hashlib.sha256(identity.encode()).hexdigest()
    return url.rstrip("/"), password, pid, key


def _call(base: str, password: str, route: str, body: bytes | None = None):
    request = urllib.request.Request(
        base + route, data=body, method="POST" if body is not None else "GET",
        headers={
            "Content-Type": "application/json",
            "Authorization": "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode(),
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)  # loopback only
    with opener.open(request, timeout=_TIMEOUT_SECONDS) as response:
        data = response.read(_MAX_BODY + 1)
    if len(data) > _MAX_BODY:
        raise ValueError("host response too large")
    return json.loads(data)


def _challenge(owner_id: str, host_pid: int, method: str, binding: dict, expected_key: str | None = None):
    """Ask host `host_pid`'s live activation `owner_id` about `binding` with a fresh nonce.

    `binding` holds the exact session_ref, endpoint_id, scope_generation and native_location
    (plus the input ID for a receipt). The answer must echo all of it, so an activation holding
    another binding, or a replayed answer, is not proof. Returns (host_key, output) or None.
    """
    host = _host()
    if host is None or host[2] != host_pid:
        return None
    base, password, _pid, key = host
    if expected_key is not None and key != expected_key:
        return None  # never invoke a side effect on any host but the pinned one
    challenge = {"nonce": secrets.token_hex(16), **binding}
    rpc = RPC_PREFIX + owner_id.removeprefix("opencode-owner-")
    output = _call(base, password, f"/api/rpc/{rpc}/{method}", json.dumps({"input": challenge}).encode()).get("output")
    if not isinstance(output, dict) or output.get("owner_id") != owner_id:
        return None
    if any(output.get(name) != value for name, value in challenge.items()):
        return None
    return key, output


def prove_live_owner(owner_id: str, host_pid: int, binding: dict) -> str | None:
    """Return the host identity key if host `host_pid` has `owner_id` live holding `binding`."""
    try:
        answer = _challenge(owner_id, host_pid, "owner", binding)
        return answer[0] if answer and set(answer[1]) == {"owner_id", "nonce", *binding} else None
    except Exception:  # any read, parse, transport or shape failure means "not proven"
        return None


def revoke_input(owner_id: str, host_pid: int, binding: dict, native_input_id: str, host_key: str):
    """Have the pinned host natively revoke one authorized input; return (host_key, decision).

    `binding` carries the exact flight (generation, delivery_id) and its one-time resolve
    token, which the activation confirms with Relay before acting. The activation derives the
    input ID itself. The decision is the host's durable receipt: "revoked" (never admittable)
    or "accepted" (admitted first). Anything else, including no answer, leaves the flight held.
    """
    try:
        answer = _challenge(owner_id, host_pid, "revoke", binding, expected_key=host_key)
        if (
            answer is None or answer[1].get("native_input_id") != native_input_id
            or answer[1].get("state") not in {"revoked", "accepted"}
        ):
            return None
        return answer[0], answer[1]["state"]
    except Exception:
        return None


def read_drained(session_id: str, native_input_id: str, generation: int, delivery_id: str):
    """Return (host_key, idle_id) when the exact wake input's first idle succeeded, else None.

    The exact input and that idle must both be in the newest page, with no other user
    input between them. Absence, compaction, a failed or interrupted idle, or a larger
    gap is not proof: custody stays with the flight.
    """
    try:
        host = _host()
        if host is None:
            return None
        base, password, _pid, key = host
        page = _call(base, password, f"/api/session/{quote(session_id, safe='')}/message?limit=200&order=desc")
        rows = page.get("data")
        if not isinstance(rows, list) or not rows or len(rows) > 200:
            return None
        messages = list(reversed(rows))
        index = next((i for i, m in enumerate(messages) if isinstance(m, dict) and m.get("id") == native_input_id), None)
        if index is None:
            return None
        anchor = messages[index]
        metadata = anchor.get("metadata") if isinstance(anchor.get("metadata"), dict) else {}
        if (
            anchor.get("type") != "user" or anchor.get("text") != WAKE_TEXT
            or metadata.get("pallium_relay_wake") is not True
            or metadata.get("generation") != generation or metadata.get("delivery_id") != delivery_id
        ):
            return None
        for message in messages[index + 1:]:
            if not isinstance(message, dict) or message.get("type") == "user":
                return None
            if message.get("type") == "idle":
                return (key, message.get("id")) if message.get("outcome") == "succeeded" else None
        return None
    except Exception:
        return None
