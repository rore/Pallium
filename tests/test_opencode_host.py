import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from core.opencode_host import WAKE_TEXT, prove_live_owner, read_drained, revoke_input

OWNER = "opencode-owner-0123456789abcdef0123456789abcdef"
BINDING = {"session_ref": "ses_1", "endpoint_id": "relay-session-" + "b" * 32,
           "scope_generation": 0, "native_location": "C:/work"}


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A loopback stand-in for the managed OpenCode host and its service.json."""
    calls = []
    state = {"owner": OWNER, "redirect": None, "history": [], "held": dict(BINDING), "stale_nonce": False,
             "decision": "revoked"}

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
            challenge = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["input"]
            held = {key: challenge.get(key) for key in BINDING}
            output = {} if held != state["held"] else {
                "owner_id": state["owner"], **held, "nonce": "0" * 32 if state["stale_nonce"] else challenge["nonce"]}
            if output and self.path.endswith("/revoke"):
                output.update({k: challenge[k] for k in ("generation", "delivery_id", "resolve_token")},
                              native_input_id="msg_wake", state=state["decision"])
            body = json.dumps({"output": output}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            calls.append((self.path, self.headers.get("Authorization")))
            if self.headers.get("Authorization") != "Basic b3BlbmNvZGU6c2VjcmV0":
                self.send_response(401)
                self.end_headers()
                return
            body = json.dumps({"data": list(reversed(state["history"])), "cursor": {}}).encode()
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
    key = prove_live_owner(OWNER, 4242, BINDING)
    assert key and len(key) == 64
    assert calls == [("/api/rpc/pallium-wake-0123456789abcdef0123456789abcdef/owner", "Basic b3BlbmNvZGU6c2VjcmV0")]


def test_a_different_live_owner_is_not_proof(host):
    state, _calls, _write = host
    state["owner"] = "opencode-owner-fedcba9876543210fedcba9876543210"
    assert prove_live_owner(OWNER, 4242, BINDING) is None


@pytest.mark.parametrize("overrides", [
    {"pid": 1},  # another host process
    {"password": "wrong"},
    {"url": "http://example.test:80/"},  # never send the password off loopback
    {"url": "http://user:pw@127.0.0.1:1/"},
])
def test_unpinned_or_unauthenticated_hosts_are_not_proof(host, overrides):
    _state, _calls, write = host
    write(**overrides)
    assert prove_live_owner(OWNER, 4242, BINDING) is None


def test_redirects_are_never_followed(host):
    state, calls, _write = host
    state["redirect"] = "http://127.0.0.1:1/elsewhere"
    assert prove_live_owner(OWNER, 4242, BINDING) is None
    assert len(calls) == 1


def test_missing_service_file_is_not_proof(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert prove_live_owner(OWNER, os.getpid(), BINDING) is None


DELIVERY = "relay-delivery-" + "a" * 32
WAKE = {"type": "user", "id": "msg_wake", "text": WAKE_TEXT,
        "metadata": {"pallium_relay_wake": True, "generation": 3, "delivery_id": DELIVERY}}


def _drained(host, *history):
    state, _calls, _write = host
    state["history"] = list(history)
    return read_drained("ses_1", "msg_wake", 3, DELIVERY)


def test_first_successful_idle_after_the_exact_wake_input_is_drain(host):
    key = prove_live_owner(OWNER, 4242, BINDING)
    assert _drained(host, {"type": "user", "id": "msg_before"}, WAKE, {"type": "assistant", "id": "msg_a"},
                    {"type": "idle", "id": "msg_idle", "outcome": "succeeded"}) == (key, "msg_idle")


@pytest.mark.parametrize("history", [
    [{"type": "user", "id": "msg_other"}],  # absent or compacted away
    [WAKE, {"type": "idle", "id": "msg_idle", "outcome": "failed"}],
    [WAKE, {"type": "idle", "id": "msg_idle", "outcome": "interrupted"}],
    [WAKE, {"type": "user", "id": "msg_u"}, {"type": "idle", "id": "msg_idle", "outcome": "succeeded"}],
    [WAKE, {"type": "assistant", "id": "msg_a"}],  # not finished yet
    [{**WAKE, "metadata": {**WAKE["metadata"], "generation": 2}}, {"type": "idle", "id": "msg_idle", "outcome": "succeeded"}],
    [{**WAKE, "text": "user typed this"}, {"type": "idle", "id": "msg_idle", "outcome": "succeeded"}],
])
def test_anything_short_of_exact_successful_drain_is_not_proof(host, history):
    assert _drained(host, *history) is None


def test_a_restarted_host_has_a_different_identity(host):
    _state, _calls, write = host
    before = prove_live_owner(OWNER, 4242, BINDING)
    write(pid=4343)
    assert _drained(host, WAKE, {"type": "idle", "id": "msg_idle", "outcome": "succeeded"})[0] != before


def test_a_live_activation_holding_another_binding_is_not_proof(host):
    state, _calls, _write = host
    state["held"] = {**BINDING, "native_location": "C:/elsewhere"}
    assert prove_live_owner(OWNER, 4242, BINDING) is None
    state["held"] = {**BINDING, "scope_generation": 1}
    assert prove_live_owner(OWNER, 4242, BINDING) is None


def test_a_replayed_answer_is_not_proof(host):
    state, _calls, _write = host
    state["stale_nonce"] = True
    assert prove_live_owner(OWNER, 4242, BINDING) is None


FLIGHT = {**BINDING, "generation": 3, "delivery_id": "relay-delivery-" + "a" * 32, "resolve_token": "t" * 32}


@pytest.mark.parametrize("decision", ["revoked", "accepted"])
def test_the_hosts_native_decision_is_returned_with_its_identity(host, decision):
    state, calls, _write = host
    state["decision"] = decision
    key = prove_live_owner(OWNER, 4242, BINDING)
    assert revoke_input(OWNER, 4242, FLIGHT, "msg_wake", key) == (key, decision)
    assert calls[-1][0] == "/api/rpc/pallium-wake-0123456789abcdef0123456789abcdef/revoke"


@pytest.mark.parametrize("change", ["reserved", None, "stale_nonce", "other_binding", "other_pid", "other_input"])
def test_an_undecided_unbound_or_replayed_receipt_is_not_proof(host, change):
    state, _calls, write = host
    key = prove_live_owner(OWNER, 4242, BINDING)
    if change == "stale_nonce":
        state["stale_nonce"] = True
    elif change == "other_binding":
        state["held"] = {**BINDING, "endpoint_id": "relay-session-" + "c" * 32}
    elif change == "other_pid":
        write(pid=4343)
    elif change != "other_input":
        state["decision"] = change
    expected_input = "msg_other" if change == "other_input" else "msg_wake"
    assert revoke_input(OWNER, 4242, FLIGHT, expected_input, key) is None


def test_no_native_call_reaches_any_host_but_the_pinned_one(host):
    _state, calls, _write = host
    assert revoke_input(OWNER, 4242, FLIGHT, "msg_wake", "another-store") is None
    assert calls == []


def test_store_identity_matches_the_plugins_computation(tmp_path, monkeypatch):
    """pallium-v2.mjs storeKey(): sha256(JSON.stringify([id, version, pid, url])); value computed with Node."""
    from core.opencode_host import _host

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    (tmp_path / "opencode").mkdir()
    (tmp_path / "opencode" / "service.json").write_text(json.dumps({
        "id": "svc", "version": "2.4.6", "pid": 4242, "password": "p", "url": "http://127.0.0.1:4096/"}), encoding="utf-8")
    assert _host()[3] == "c6a11b4e138a212d67c71bbc2de0cdd3ea9443df08cab8e91a66ed6d46722c48"
