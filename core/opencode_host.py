"""Ask the managed OpenCode host which plugin activation is live.

Each plugin activation registers an RPC named after its owner ID. The host unregisters
it when that activation is disposed, so only a live activation can answer: the answer is
the host's, not the caller's claim. Reading service.json only finds the host.
(A shared RPC name would reach only the host's newest registration.)
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

RPC_PREFIX = "pallium-wake-"
_TIMEOUT_SECONDS = 2.0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None  # never forward the host password to another location


def _service_file() -> Path:
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "opencode" / "service.json"


def prove_live_owner(owner_id: str, host_pid: int) -> str | None:
    """Return a host identity key if the host's live activation is `owner_id`, else None."""
    try:
        text = _service_file().read_text(encoding="utf-8")
        if len(text) > 16384:
            return None
        service = json.loads(text)
        url = urlsplit(service["url"])
        password = service["password"]
        if (
            service.get("pid") != host_pid or not isinstance(password, str) or not password
            or url.scheme != "http" or url.hostname not in {"127.0.0.1", "::1"} or not url.port
            or url.username or url.password or url.path not in {"", "/"} or url.query or url.fragment
        ):
            return None
        request = urllib.request.Request(
            f"{service['url'].rstrip('/')}/api/rpc/{RPC_PREFIX}{owner_id.removeprefix('opencode-owner-')}/owner",
            data=b'{"input":{}}', method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode(),
            },
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)  # loopback only, never a proxy
        with opener.open(request, timeout=_TIMEOUT_SECONDS) as response:
            body = response.read(4097)
        if len(body) > 4096:
            return None
        output = json.loads(body).get("output")
        if not isinstance(output, dict) or output.get("owner_id") != owner_id:
            return None
    except Exception:  # any read, parse, transport or shape failure means "not proven"
        return None
    identity = json.dumps([service.get("id"), service.get("version"), host_pid, service["url"]])
    return hashlib.sha256(identity.encode()).hexdigest()
