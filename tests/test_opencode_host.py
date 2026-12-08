import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from core.opencode_host import prove_live_owner

OWNER = "opencode-owner-0123456789abcdef0123456789abcdef"


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A loopback stand-in for the managed OpenCode host and its service.json."""
    calls = []
    state = {"owner": OWNER, "redirect": None}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append((self.path, self.headers.get("Authorization")))
            if state["redirect"]:
                self.send_response(307)
                self.send_header("Location", state["redirect"])
                self.end_headers()
                return
            if self.headers.get("Authorization") != "Basic b3BlbmNvZGU6c2VjcmV0":  # opencode:secret
                self.send_response(401)
                self.end_headers()
                return
            body = json.dumps({"output": {"owner_id": state["owner"]}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    (tmp_path / "opencode").mkdir()

    def write(**overrides):
        service = {"id": "svc", "version": "2.4.6", "pid": 4242, "password": "secret",
                   "url": f"http://127.0.0.1:{server.server_port}/", **overrides}
        (tmp_path / "opencode" / "service.json").write_text(json.dumps(service), encoding="utf-8")

    write()
    yield state, calls, write
    server.shutdown()
    server.server_close()


def test_host_confirms_its_live_owner(host):
    _state, calls, _write = host
    key = prove_live_owner(OWNER, 4242)
    assert key and len(key) == 64
    assert calls == [("/api/rpc/pallium-wake-0123456789abcdef0123456789abcdef/owner", "Basic b3BlbmNvZGU6c2VjcmV0")]


def test_a_different_live_owner_is_not_proof(host):
    state, _calls, _write = host
    state["owner"] = "opencode-owner-fedcba9876543210fedcba9876543210"
    assert prove_live_owner(OWNER, 4242) is None


@pytest.mark.parametrize("overrides", [
    {"pid": 1},  # another host process
    {"password": "wrong"},
    {"url": "http://example.test:80/"},  # never send the password off loopback
    {"url": "http://user:pw@127.0.0.1:1/"},
])
def test_unpinned_or_unauthenticated_hosts_are_not_proof(host, overrides):
    _state, _calls, write = host
    write(**overrides)
    assert prove_live_owner(OWNER, 4242) is None


def test_redirects_are_never_followed(host):
    state, calls, _write = host
    state["redirect"] = "http://127.0.0.1:1/elsewhere"
    assert prove_live_owner(OWNER, 4242) is None
    assert len(calls) == 1


def test_missing_service_file_is_not_proof(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert prove_live_owner(OWNER, os.getpid()) is None
