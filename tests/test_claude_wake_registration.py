from __future__ import annotations

import asyncio
from contextlib import nullcontext
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from api.routes import create_router
from app.config import AppConfig
from app.main import create_app
from storage.vector_index import VectorIndexConfig
from tests.config_helpers import DEMO_SEMANTIC_PACKAGES
from core.claude_wake import (
    ClaudeWakeRegistry,
    MAX_CONTAINER_CHARS,
    MAX_REGISTRATIONS,
    MAX_RUNTIME_CHARS,
    MAX_SESSION_CHARS,
    MAX_SOCKET_CHARS,
    MAX_TOKEN_CHARS,
    TTL_SECONDS,
    _safe_session_file,
)
from tests.test_claude_code_integration import _load_claude_hook


PAYLOAD = {
    "runtime": "claude-code",
    "session_ref": "session-α",
    "container_ref": "git:example/repo",
    "socket_path": r"\\.\pipe\claude",
    "token": "test-token",
    "idle": True,
}


def _client(registry: ClaudeWakeRegistry, peer: tuple[str, int] = ("127.0.0.1", 50000)) -> TestClient:
    app = FastAPI()
    app.include_router(create_router(object(), claude_wake_registry=registry))
    return TestClient(app, client=peer)


def test_direct_router_refuses_bound_registration_without_verifier() -> None:
    registry = ClaudeWakeRegistry()
    with _client(registry) as client:
        response = client.post("/internal/claude-wake/register", json={
            **PAYLOAD,
            "intent_id": "bound-stop",
            "bound_endpoint_id": "relay-session-" + "e" * 32,
            "bound_scope_generation": 0,
        })
        assert response.status_code == 409
        assert registry.recovery_candidates() == []
        assert client.post("/internal/claude-wake/register", json=PAYLOAD).status_code == 204


def test_registration_keeps_intent_when_store_unusable_marker_cannot_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "wake"
    marker = state_dir / "store-unusable"
    marker.parent.mkdir()
    marker.write_text('{"unusable":true}', encoding="utf-8")
    payload = {**PAYLOAD, "intent_id": "marker-recovery"}
    intent = state_dir / "intents" / _safe_session_file(PAYLOAD["runtime"], PAYLOAD["session_ref"], PAYLOAD["container_ref"])
    intent.parent.mkdir()
    intent.write_text(json.dumps(payload), encoding="utf-8")
    registry = ClaudeWakeRegistry(state_dir=state_dir)
    original_unlink = Path.unlink

    def fail_marker_unlink(path: Path, *args: object, **kwargs: object) -> None:
        if path == marker:
            raise OSError("marker remains")
        original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_marker_unlink)
    response = _client(registry).post("/internal/claude-wake/register", json=payload)
    assert response.status_code == 409
    assert json.loads(intent.read_text(encoding="utf-8")) == payload
    assert registry.recovery_candidates() == []
    assert not (state_dir / "capabilities.json").exists()
    assert ClaudeWakeRegistry(state_dir=state_dir).recovery_candidates() == []

    monkeypatch.setattr(Path, "unlink", original_unlink)
    registry.recover_intents()
    assert marker.exists() and intent.exists()
    assert registry.recovery_candidates() == []
    assert ClaudeWakeRegistry(state_dir=state_dir).recovery_candidates() == []

@pytest.mark.parametrize("held", [False, True], ids=["slow-open-still-attempts", "held-lock-refuses"])
def test_registration_lock_budget_bounds_contention_not_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: bool,
) -> None:
    """A slow lock-file open never refuses an uncontended registration; a lock held past
    the budget still refuses with the exact intent and canonical state untouched."""
    import builtins
    import time
    import core.claude_wake as wake

    state_dir = tmp_path / "wake"
    registry = ClaudeWakeRegistry(state_dir=state_dir)
    opened = {**PAYLOAD, "intent_id": "open"}
    intent = state_dir / "intents" / _safe_session_file(PAYLOAD["runtime"], PAYLOAD["session_ref"], PAYLOAD["container_ref"])
    intent.parent.mkdir(parents=True)
    intent.write_text(json.dumps(opened), encoding="utf-8")
    before = intent.read_bytes()
    http = _client(registry)
    now, opened_locks, native_calls = [0.0], [], []
    private_time = SimpleNamespace(**vars(time))
    private_time.monotonic = lambda: now[0]

    def open_then_expire(path, *args, **kwargs):
        result = builtins.open(path, *args, **kwargs)
        if Path(path) == intent.with_suffix(".lock") and not opened_locks:
            opened_locks.append(Path(path))
            now[0] += .101
        return result

    if sys.platform == "win32":
        import msvcrt as native
        native_name = "locking"
    else:
        import fcntl as native
        native_name = "flock"
    original_native = getattr(native, native_name)

    def observe_native(*args, **kwargs):
        native_calls.append(args)
        if held and len(native_calls) == 1:
            now[0] += .101  # the competing holder outlasts the contention budget
            raise OSError("lock held")
        return original_native(*args, **kwargs)

    with monkeypatch.context() as expiry:
        expiry.setattr(wake, "time", private_time)
        expiry.setattr(wake, "open", open_then_expire, raising=False)
        expiry.setattr(native, native_name, observe_native)
        response = http.post("/internal/claude-wake/register", json=opened)
        assert opened_locks == [intent.with_suffix(".lock")]
        assert native_calls  # the slow open never skips the first native attempt
        if held:
            assert response.status_code == 409
            assert response.json()["detail"] == "registration rejected"
            assert len(native_calls) == 1
            assert registry._registrations == {} and not registry._canonical.exists()
            assert intent.read_bytes() == before
    assert wake.time is time
    if held:
        assert http.post("/internal/claude-wake/register", json=opened).status_code == 204
    else:
        assert response.status_code == 204
    assert registry._registrations and not intent.exists()
    assert not intent.exists()
    assert ClaudeWakeRegistry(state_dir=state_dir).recovery_candidates()[0]["state"] == "idle"


@pytest.mark.parametrize("replace_closed_intent", (False, True))
def test_close_endpoint_write_failure_preserves_exact_intent_for_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replace_closed_intent: bool,
) -> None:
    import time
    from itertools import count
    import core.claude_wake as wake

    private_time = SimpleNamespace(**vars(time))
    private_time.monotonic = count(step=.001).__next__
    monkeypatch.setattr(wake, "time", private_time)
    state_dir = tmp_path / "wake"
    intent = state_dir / "intents" / _safe_session_file(PAYLOAD["runtime"], PAYLOAD["session_ref"], PAYLOAD["container_ref"])

    def write_intent(payload: dict[str, object]) -> None:
        intent.parent.mkdir(parents=True, exist_ok=True)
        intent.write_text(json.dumps(payload), encoding="utf-8")

    registry = ClaudeWakeRegistry(state_dir=state_dir)
    opened = {**PAYLOAD, "intent_id": "open"}
    write_intent(opened)
    client = _client(registry)
    assert client.post("/internal/claude-wake/register", json=opened).status_code == 204
    closed = {key: PAYLOAD[key] for key in ("runtime", "session_ref", "container_ref")}
    closed.update(intent_id="closed", closed=True)
    write_intent(closed)
    original_write = registry._write_canonical_locked
    writes = []

    def fail_write(registrations):
        writes.append(dict(registrations))
        return False

    monkeypatch.setattr(registry, "_write_canonical_locked", fail_write)

    close_request = {key: closed[key] for key in ("runtime", "session_ref", "container_ref", "intent_id")}
    assert client.post("/internal/claude-wake/close", json=close_request).status_code == 400
    assert writes == [{}]
    assert json.loads(intent.read_text(encoding="utf-8")) == closed
    assert [candidate["state"] for candidate in registry.recovery_candidates()] == ["idle"]
    assert [candidate["state"] for candidate in ClaudeWakeRegistry(state_dir=state_dir).recovery_candidates()] == ["idle"]

    monkeypatch.setattr(registry, "_write_canonical_locked", original_write)
    if replace_closed_intent:
        newer = {**PAYLOAD, "token": "new-token", "intent_id": "new"}
        write_intent(newer)
    registry.recover_intents()
    if replace_closed_intent:
        # The replayed newer idle stays unconfirmed until its own live request confirms it.
        assert registry.recovery_candidates() == []
        assert client.post("/internal/claude-wake/register", json=newer).status_code == 204
    restarted = ClaudeWakeRegistry(state_dir=state_dir)
    if not replace_closed_intent:
        assert not intent.exists() and restarted.recovery_candidates() == []
        return
    observed: list[str] = []
    assert restarted.probe(
        runtime=PAYLOAD["runtime"], session_ref=PAYLOAD["session_ref"],
        container_ref=PAYLOAD["container_ref"],
        transport=lambda _socket_path, token: observed.append(token) or "accepted",
    )
    assert observed == ["new-token"]

def test_loopback_registration_is_secret_free_and_scope_bound() -> None:
    registry = ClaudeWakeRegistry()
    secret = "never-in-response"
    payload = {**PAYLOAD, "token": secret}
    response = _client(registry).post("/internal/claude-wake/register", json=payload)
    assert response.status_code == 204
    assert response.content == b""

    observed: list[tuple[str, str]] = []
    assert registry.probe(
        runtime=PAYLOAD["runtime"],
        session_ref=PAYLOAD["session_ref"],
        container_ref=PAYLOAD["container_ref"],
        transport=lambda socket_path, token: observed.append((socket_path, token)) or True,
    )
    assert observed == [(PAYLOAD["socket_path"], secret)]
    assert not registry.probe(
        runtime=PAYLOAD["runtime"],
        session_ref=PAYLOAD["session_ref"],
        container_ref="git:other/repo",
        transport=lambda *_: pytest.fail("scope mismatch must not transport"),
    )


@pytest.mark.parametrize(
    "peer,payload,status",
    [
        (("203.0.113.10", 50000), PAYLOAD, 403),
        (("127.0.0.1", 50000), {**PAYLOAD, "session_ref": "bad\nvalue"}, 400),
        (("127.0.0.1", 50000), {**PAYLOAD, "token": "x" * 8193}, 400),
    ],
)
def test_registration_rejects_untrusted_or_invalid_input_without_echoing_secret(
    peer: tuple[str, int], payload: dict[str, str], status: int,
) -> None:
    secret = payload["token"]
    response = _client(ClaudeWakeRegistry(), peer).post("/internal/claude-wake/register", json=payload)
    assert response.status_code == status
    assert secret not in response.text


def test_registration_accepts_ipv6_loopback() -> None:
    response = _client(ClaudeWakeRegistry(), ("::1", 50000)).post(
        "/internal/claude-wake/register", json=PAYLOAD,
    )
    assert response.status_code == 204


def test_replace_expiry_and_callback_reentry_are_generation_safe() -> None:
    now = [0.0]
    registry = ClaudeWakeRegistry(clock=lambda: now[0])
    registry.register(**PAYLOAD)
    now[0] += TTL_SECONDS - 1
    registry.register(**{**PAYLOAD, "token": "replacement"})
    now[0] += 2

    completed = threading.Event()
    workers = []

    def transport(_socket_path: str, _token: str) -> str:
        worker = threading.Thread(
            target=lambda: (
                registry.register(**{**PAYLOAD, "token": "third"}),
                completed.set(),
            ),
        )
        workers.append(worker)
        worker.start()
        return "accepted"

    assert registry.probe(
        runtime=PAYLOAD["runtime"],
        session_ref=PAYLOAD["session_ref"],
        container_ref=PAYLOAD["container_ref"],
        transport=transport,
    )
    workers[0].join(timeout=1)
    assert not workers[0].is_alive() and completed.is_set()
    assert not registry.probe(
        runtime=PAYLOAD["runtime"],
        session_ref=PAYLOAD["session_ref"],
        container_ref=PAYLOAD["container_ref"],
        transport=None,
    )
    now[0] += TTL_SECONDS + 1
    assert not registry.probe(
        runtime=PAYLOAD["runtime"],
        session_ref=PAYLOAD["session_ref"],
        container_ref=PAYLOAD["container_ref"],
        transport=lambda *_: pytest.fail("expired credentials must not transport"),
    )


def test_session_start_and_stop_refresh_before_early_return(monkeypatch: pytest.MonkeyPatch) -> None:
    start = _load_claude_hook("session_start", monkeypatch)
    start_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    monkeypatch.setattr(start, "read_hook_input", lambda: {"cwd": ".", "session_id": "session-1"})
    monkeypatch.setattr(start, "resolve_container_ref", lambda *_args: "git:example/repo")
    monkeypatch.setattr(start, "derive_actor_ref", lambda *_: "local")
    monkeypatch.setattr(start, "pin_container", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(start, "register_claude_wake", lambda *args, **kwargs: start_calls.append((args, kwargs)))
    monkeypatch.setattr(start, "relay_request", lambda *_args, **_kwargs: {"deliveries": []})
    monkeypatch.setattr(start, "_fetch_orientation", lambda *_args: [])
    with pytest.raises(SystemExit) as exit_info:
        start.main()
    assert exit_info.value.code == 0
    assert start_calls == [(('session-1', 'git:example/repo'), {'idle': False})]  # no source: busy only

    stop = _load_claude_hook("stop", monkeypatch)
    stop_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    monkeypatch.setattr(stop, "read_hook_input", lambda: {"cwd": ".", "session_id": "session-1", "transcript_path": ""})
    monkeypatch.setattr(stop, "resolve_container_ref", lambda *_args: "git:example/repo")
    monkeypatch.setattr(stop, "derive_actor_ref", lambda *_: "local")
    monkeypatch.setattr(stop, "register_claude_wake", lambda *args, **kwargs: stop_calls.append((args, kwargs)))
    monkeypatch.setattr(stop, "relay_turn", lambda *_args, **_kwargs: {
        "deliveries": [], "has_more": False, "remaining_count": 0,
    })
    stop.main()
    assert stop_calls == [(('session-1', 'git:example/repo'), {'idle': idle}) for idle in (False, True)]


def test_hook_registration_suppresses_credential_on_transport_failure(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    common = _load_claude_hook("common", monkeypatch)
    secret = "never-print-this"
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", r"\\.\pipe\claude")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", secret)
    monkeypatch.setattr(common.urllib.request, "build_opener", lambda *_args: SimpleNamespace(open=lambda *_a, **_k: (_ for _ in ()).throw(OSError(secret))))
    assert not common.register_claude_wake("session", "git:example/repo")
    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err

def test_session_start_subprocess_registers_through_loopback_without_secret_output(tmp_path: Path) -> None:
    registry = ClaudeWakeRegistry()
    received: list[dict[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            if self.path == "/internal/claude-wake/register":
                registry.register(**payload)
                received.append(payload)
                self.send_response(204)
            else:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
            self.end_headers()
            if self.path == "/query":
                self.wfile.write(b'{"injectable_blocks": []}')

        def log_message(self, _format: str, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    wake_dir = tmp_path / "subprocess-wake"
    wake_dir.mkdir()
    relay_id = "a" * 64
    (wake_dir / "relay-owner.json").write_text(json.dumps({"relay_id": relay_id}), encoding="utf-8")
    binding_path = tmp_path / ".pallium" / "hooks" / "claude-wake-binding.json"
    binding_path.parent.mkdir(parents=True)
    secret = "subprocess-secret"
    try:
        payload = json.dumps({"cwd": str(tmp_path), "session_id": "subprocess-session", "source": "startup"})
        binding_path.write_text(json.dumps({"port": server.server_port, "relay_id": relay_id, "wake_dir": str(wake_dir)}), encoding="utf-8")
        env = {
            **os.environ,
            "USERPROFILE": str(tmp_path),
            "HOME": str(tmp_path),
            "PALLIUM_CLAUDE_WAKE_DIR": str(wake_dir),
            "PALLIUM_PORT": str(server.server_port),
            "CLAUDE_CODE_MESSAGING_SOCKET": r"\\.\pipe\claude",
            "CLAUDE_CODE_MESSAGING_TOKEN": secret,
        }
        result = subprocess.run(
            [sys.executable, "integrations/claude-code/hooks/session_start.py"],
            input=payload,
            text=True,
            capture_output=True,
            env=env,
            check=False,
            timeout=10,
        )
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()
    assert result.returncode == 0
    assert secret not in result.stdout
    assert secret not in result.stderr
    # No Relay listener confirms the startup turn here, so only busy is refreshed;
    # arming on a confirmed reply is covered against the real Relay elsewhere.
    assert [payload["idle"] for payload in received] == [False]
    assert not registry.probe(
        runtime="claude-code",
        session_ref="subprocess-session",
        container_ref=received[0]["container_ref"],
        transport=lambda socket_path, token: socket_path == r"\\.\pipe\claude" and token == secret,
    )


def test_app_instances_have_separate_memory_only_registries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PALLIUM_CLAUDE_WAKE_DIR", raising=False)
    def config(name: str) -> AppConfig:
        return AppConfig(
            storage_backend="sqlite",
            sqlite_url=f"sqlite:///{tmp_path / name}",
            default_use_case="demo_agent_memory",
            semantic_packages=DEMO_SEMANTIC_PACKAGES,
            vector_index=VectorIndexConfig(enabled=False),
        )

    first = create_app(config("first.db"))
    second = create_app(config("second.db"))
    assert first.state.claude_wake_registry is not second.state.claude_wake_registry

def _claude_wake_endpoint(registry: ClaudeWakeRegistry, path: str):
    router = create_router(object(), claude_wake_registry=registry)
    return next(route.endpoint for route in router.routes if route.path == path)


def _registration_endpoint(registry: ClaudeWakeRegistry):
    return _claude_wake_endpoint(registry, "/internal/claude-wake/register")


def _close_endpoint(registry: ClaudeWakeRegistry):
    return _claude_wake_endpoint(registry, "/internal/claude-wake/close")


def test_streaming_registration_rejects_missing_length_overflow_negative_length_and_client_none() -> None:
    endpoint = _registration_endpoint(ClaudeWakeRegistry())

    async def invoke(chunks: list[bytes], *, client, content_length: str | None = None):
        remaining = list(chunks)

        async def receive():
            body = remaining.pop(0)
            return {"type": "http.request", "body": body, "more_body": bool(remaining)}

        headers = [] if content_length is None else [(b"content-length", content_length.encode())]
        request = Request({"type": "http", "method": "POST", "path": "/internal/claude-wake/register", "headers": headers, "client": client}, receive)
        return await endpoint(request)

    with pytest.raises(HTTPException) as overflow:
        asyncio.run(invoke([b"x" * 16_000, b"x" * 1_000], client=("127.0.0.1", 1)))
    assert overflow.value.status_code == 400
    with pytest.raises(HTTPException) as negative:
        asyncio.run(invoke([b"{}"], client=("127.0.0.1", 1), content_length="-1"))
    assert negative.value.status_code == 400
    with pytest.raises(HTTPException) as absent_client:
        asyncio.run(invoke([b"{}"], client=None))
    assert absent_client.value.status_code == 403


def test_streaming_close_rejects_declared_or_streamed_oversize_and_accepts_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = ClaudeWakeRegistry()
    monkeypatch.setattr(registry, "close", lambda **_kwargs: True)
    endpoint = _close_endpoint(registry)
    payload = {key: PAYLOAD[key] for key in ("runtime", "session_ref", "container_ref")}
    payload["intent_id"] = "close"

    async def invoke(chunks: list[bytes], *, content_length: str | None = None):
        remaining = list(chunks)

        async def receive():
            body = remaining.pop(0)
            return {"type": "http.request", "body": body, "more_body": bool(remaining)}

        headers = [] if content_length is None else [(b"content-length", content_length.encode())]
        request = Request({"type": "http", "method": "POST", "path": "/internal/claude-wake/close", "headers": headers, "client": ("127.0.0.1", 1)}, receive)
        return await endpoint(request)

    assert asyncio.run(invoke([json.dumps(payload).encode("utf-8")])).status_code == 204
    for content_length in ("-1", "16385"):
        with pytest.raises(HTTPException) as rejected:
            asyncio.run(invoke([b"{}"], content_length=content_length))
        assert rejected.value.status_code == 400
    with pytest.raises(HTTPException) as streamed:
        asyncio.run(invoke([b"x" * 16_000, b"x" * 1_000]))
    assert streamed.value.status_code == 400

def test_registration_rejects_legacy_actor_field() -> None:
    response = _client(ClaudeWakeRegistry()).post(
        "/internal/claude-wake/register", json={**PAYLOAD, "actor_ref": "legacy"},
    )
    assert response.status_code == 400


def test_recovery_ignores_legacy_actor_bearing_intent(tmp_path: Path) -> None:
    state_dir = tmp_path / "wake"
    intent_dir = state_dir / "intents"
    intent_dir.mkdir(parents=True)
    intent = intent_dir / "legacy.json"
    intent.write_text(json.dumps({**PAYLOAD, "intent_id": "legacy", "actor_ref": "legacy"}), encoding="utf-8")
    registry = ClaudeWakeRegistry(state_dir=state_dir)
    registry.recover_intents()
    assert registry.recovery_candidates() == []
    assert intent.exists()


def test_restart_rejects_actor_bearing_canonical_state_without_mutation(tmp_path: Path) -> None:
    state_dir = tmp_path / "wake"
    state_dir.mkdir()
    canonical = state_dir / "capabilities.json"
    legacy = {
        "version": 1,
        "registrations": [{
            **PAYLOAD,
            "actor_ref": "legacy",
            "generation": 1,
            "expires_at": float("inf"),
            "state": "idle",
            "delivery_id": None,
            "attempted_at": None,
        }],
    }
    canonical.write_text(json.dumps(legacy), encoding="utf-8")
    before = canonical.read_bytes()

    assert ClaudeWakeRegistry(state_dir=state_dir).recovery_candidates() == []
    assert canonical.read_bytes() == before

@pytest.mark.parametrize("body", [b"{", b"[]", b'{"runtime":"claude-code"}', b'{"extra":true}'])
def test_registration_malformed_wrong_shape_missing_or_extra_is_secret_free(body: bytes) -> None:
    secret = "shape-secret"
    response = _client(ClaudeWakeRegistry()).post("/internal/claude-wake/register", content=body + secret.encode() if body == b"{" else body)
    assert response.status_code == 400
    assert secret not in response.text


@pytest.mark.parametrize(
    "field,maximum",
    [
        ("runtime", MAX_RUNTIME_CHARS),
        ("session_ref", MAX_SESSION_CHARS),
        ("container_ref", MAX_CONTAINER_CHARS),
        ("socket_path", MAX_SOCKET_CHARS),
        ("token", MAX_TOKEN_CHARS),
    ],
)
def test_registration_validates_every_field_boundary(field: str, maximum: int) -> None:
    client = _client(ClaudeWakeRegistry())
    for value in ("", "x" * (maximum + 1), "safe\x00value"):
        response = client.post("/internal/claude-wake/register", json={**PAYLOAD, field: value})
        assert response.status_code == 400
        if value:
            assert value not in response.text


@pytest.mark.parametrize("value", [None, 1, [], {}])
def test_registration_rejects_wrong_typed_secret_fields(value: object) -> None:
    response = _client(ClaudeWakeRegistry()).post(
        "/internal/claude-wake/register", json={**PAYLOAD, "token": value},
    )
    assert response.status_code == 400
    assert response.json() == {"detail": "invalid registration"}


def test_concurrent_expiry_is_safe() -> None:
    now = [0.0]
    registry = ClaudeWakeRegistry(clock=lambda: now[0])
    registry.register(**PAYLOAD)
    now[0] = TTL_SECONDS + 1
    barrier = threading.Barrier(3)
    results: list[bool] = []

    def probe() -> None:
        barrier.wait()
        results.append(registry.probe(
            runtime=PAYLOAD["runtime"],
            session_ref=PAYLOAD["session_ref"],
            container_ref=PAYLOAD["container_ref"],
            transport=lambda *_: pytest.fail("expired credentials must not transport"),
        ))

    workers = [threading.Thread(target=probe) for _ in range(2)]
    for worker in workers:
        worker.start()
    barrier.wait()
    for worker in workers:
        worker.join(timeout=1)
        assert not worker.is_alive()
    assert results == [False, False]


def test_registry_capacity_prunes_expired_and_preserves_existing_updates() -> None:
    now = [0.0]
    registry = ClaudeWakeRegistry(clock=lambda: now[0])
    for index in range(MAX_REGISTRATIONS):
        registry.register(**{**PAYLOAD, "session_ref": f"session-{index}"})
    registry.register(**{**PAYLOAD, "session_ref": "session-0", "token": "replacement"})
    with pytest.raises(ValueError, match="capacity"):
        registry.register(**{**PAYLOAD, "session_ref": "overflow"})
    now[0] = TTL_SECONDS + 1
    registry.register(**{**PAYLOAD, "session_ref": "after-expiry"})
    assert registry.probe(
        runtime=PAYLOAD["runtime"],
        session_ref="after-expiry",
        container_ref=PAYLOAD["container_ref"],
        transport=lambda *_: True,
    )


def test_hook_helpers_use_persistent_loopback_register_and_close_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    common = _load_claude_hook("common", monkeypatch)
    wake_dir = tmp_path / "wake"
    registry = ClaudeWakeRegistry(state_dir=wake_dir)
    http = _client(registry)
    session_ref = "session-✓"
    scope = {"container_ref": "git:répo/π"}
    socket_path = r"\\.\pipe\claude-✓"
    token = "transport-secret-✓"
    monkeypatch.setattr(common, "CLAUDE_WAKE_DIR", wake_dir)
    monkeypatch.setattr(common, "CLAUDE_WAKE_INTENTS_DIR", wake_dir / "intents")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", socket_path)
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", token)
    responses = []

    def open_request(request, **_kwargs):
        path = urlsplit(request.full_url).path
        body = json.loads(request.data.decode("utf-8"))
        intent = json.loads(common._wake_intent_path("claude-code", session_ref, scope["container_ref"]).read_text(encoding="utf-8"))
        assert intent == (body if path.endswith("/register") else {**body, "closed": True})
        response = http.request(request.get_method(), path, content=request.data)
        responses.append(response)
        assert response.status_code == 204
        return nullcontext(response)

    monkeypatch.setattr(common.urllib.request, "build_opener", lambda *_args: SimpleNamespace(open=open_request))
    assert common.register_claude_wake(session_ref, **scope, idle=True)
    assert not common._wake_intent_path("claude-code", session_ref, scope["container_ref"]).exists()
    reloaded = ClaudeWakeRegistry(state_dir=wake_dir)
    candidate = next(iter(reloaded.recovery_candidates()))
    assert {key: candidate[key] for key in ("session_ref", "container_ref", "state")} == {
        "session_ref": session_ref, **scope, "state": "idle",
    }

    assert common.close_claude_wake(session_ref, **scope)
    assert not common._wake_intent_path("claude-code", session_ref, scope["container_ref"]).exists()
    assert ClaudeWakeRegistry(state_dir=wake_dir).recovery_candidates() == []
    captured = capsys.readouterr()
    assert token not in captured.out + captured.err
    assert all(response.content == b"" and token not in response.text for response in responses)


@pytest.mark.parametrize(
    "unusable",
    ["missing_socket", "missing_token", "empty_socket", "empty_token", "control_socket", "control_token", "long_socket", "long_token", "encoded_overflow"],
)
def test_unusable_claude_credentials_revoke_exact_wake(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, unusable: str, tmp_path: Path,
) -> None:
    import time
    import core.claude_wake as wake

    common = _load_claude_hook("common", monkeypatch)
    registry = client.app.state.claude_wake_registry
    wake_dir = registry._state_dir
    assert wake_dir is not None
    monkeypatch.setattr(common, "CLAUDE_WAKE_DIR", wake_dir)
    monkeypatch.setattr(common, "CLAUDE_WAKE_INTENTS_DIR", wake_dir / "intents")
    monkeypatch.setattr(common, "_wake_binding_matches_service", lambda: True)
    monkeypatch.setattr(common, "PALLIUM_BASE_URL", "http://testserver")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", r"\\.\pipe\claude")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "token")

    wake_http = TestClient(client.app, client=("127.0.0.1", 50000))
    statuses = []
    stages = []

    def observe_lock(original, stage):
        def acquire(*args, **kwargs):
            started = time.perf_counter()
            result = original(*args, **kwargs)
            stages.append({"stage": stage, "acquired": result is not None,
                           "elapsed_ms": (time.perf_counter() - started) * 1000})
            return result
        return acquire

    monkeypatch.setattr(common, "_acquire_file_lock", observe_lock(common._acquire_file_lock, "publisher_lock"))
    monkeypatch.setattr(wake, "_acquire_intent_lock", observe_lock(wake._acquire_intent_lock, "registry_lock"))
    original_publish = common._write_wake_intent

    def publish(payload):
        started = time.perf_counter()
        result = original_publish(payload)
        stages.append({"stage": "publish", "closed": payload.get("closed") is True,
                       "written": result, "elapsed_ms": (time.perf_counter() - started) * 1000})
        return result

    monkeypatch.setattr(common, "_write_wake_intent", publish)

    def open_request(request, **_kwargs):
        response = wake_http.request(request.get_method(), urlsplit(request.full_url).path, content=request.data)
        statuses.append((urlsplit(request.full_url).path, response.status_code))
        return nullcontext(response)

    monkeypatch.setattr(common.urllib.request, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    session_ref, container_ref = "restricted-✓", "git:example/π"
    other_container = "git:example/other"
    assert client.post("/relay/turn", json={"runtime": "claude-code", "session_ref": session_ref, "container_ref": container_ref}).status_code == 200
    # This valid prerequisite prepares exact revocation; native admission has separate coverage.
    from itertools import count
    native_hook_time, native_registry_time = common.time, wake.time
    with monkeypatch.context() as registration:
        hook_time = SimpleNamespace(**vars(native_hook_time))
        hook_time.monotonic = count(step=.001).__next__
        registry_time = SimpleNamespace(**vars(native_registry_time))
        registry_time.monotonic = count(step=.001).__next__
        registration.setattr(common, "time", hook_time)
        registration.setattr(wake, "time", registry_time)
        assert common.register_claude_wake(session_ref, container_ref, idle=True), (statuses, stages)
        assert statuses[-1][1] == 204, (statuses, stages)
        assert common.register_claude_wake(session_ref, other_container, idle=True)
    assert common.time is native_hook_time and wake.time is native_registry_time
    assert statuses[-1][1] == 204, statuses

    def activation() -> dict:
        rows = client.get("/relay/sessions", params={"container_ref": container_ref, "include_inactive": "true"}).json()
        return next(row for row in rows if row["session_ref"] == session_ref)

    row = activation()
    assert registry.state_for(recipient_endpoint_id=row["endpoint_id"], session_ref=session_ref, container_ref=container_ref) == "idle", row
    assert row["activation"]["availability"] == "ready", row
    if unusable == "missing_socket":
        monkeypatch.delenv("CLAUDE_CODE_MESSAGING_SOCKET")
    elif unusable == "missing_token":
        monkeypatch.delenv("CLAUDE_CODE_MESSAGING_TOKEN")
    elif unusable == "empty_socket":
        monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "")
    elif unusable == "empty_token":
        monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "")
    elif unusable == "control_socket":
        monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "bad\nvalue")
    elif unusable == "control_token":
        monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "bad\nvalue")
    elif unusable == "long_socket":
        monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "s" * (MAX_SOCKET_CHARS + 1))
    elif unusable == "long_token":
        monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "t" * (MAX_TOKEN_CHARS + 1))
    else:
        monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "é" * MAX_TOKEN_CHARS)

    try:
        native_hook_time, native_registry_time = common.time, wake.time
        with monkeypatch.context() as revocation:
            hook_time = SimpleNamespace(**vars(native_hook_time))
            hook_time.monotonic = count(step=.001).__next__
            registry_time = SimpleNamespace(**vars(native_registry_time))
            registry_time.monotonic = count(step=.001).__next__
            revocation.setattr(common, "time", hook_time)
            revocation.setattr(wake, "time", registry_time)
            assert not common.register_claude_wake(session_ref, container_ref, idle=False), (statuses, stages)
        assert common.time is native_hook_time and wake.time is native_registry_time
        final = activation()
        assert final["activation"]["availability"] == "unknown", (final, statuses, stages)
        assert registry.state_for(recipient_endpoint_id="relay-session-" + "a" * 32, session_ref=session_ref, container_ref=other_container) == "idle"
        assert not registry.probe(runtime="claude-code", session_ref=session_ref, container_ref=container_ref, transport=lambda *_: pytest.fail("stale native wake"))
    finally:
        (tmp_path / "credential-revocation-stages.json").write_text(
            json.dumps({"case": unusable, "http_statuses": statuses, "stages": stages}), encoding="utf-8",
        )


@pytest.mark.parametrize("session_ref,container_ref", [
    (None, "git:example/repo"), ("", "git:example/repo"), ("bad\nsession", "git:example/repo"),
    ("s" * (MAX_SESSION_CHARS + 1), "git:example/repo"),
    ("session", None), ("session", "bad\ncontainer"),
    ("session", "c" * (MAX_CONTAINER_CHARS + 1)),
])
def test_unusable_identity_never_publishes_wake_close(
    monkeypatch: pytest.MonkeyPatch, session_ref: object, container_ref: object,
) -> None:
    common = _load_claude_hook("common", monkeypatch)
    monkeypatch.delenv("CLAUDE_CODE_MESSAGING_TOKEN", raising=False)
    monkeypatch.setattr(common, "close_claude_wake", lambda *_: pytest.fail("invalid identity must not close"))
    assert not common.register_claude_wake(session_ref, container_ref)


def test_missing_credentials_leave_exact_close_intent_for_recovery_after_http_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    common = _load_claude_hook("common", monkeypatch)
    wake_dir = tmp_path / "wake"
    registry = ClaudeWakeRegistry(state_dir=wake_dir)
    http = _client(registry)
    monkeypatch.setattr(common, "CLAUDE_WAKE_DIR", wake_dir)
    monkeypatch.setattr(common, "CLAUDE_WAKE_INTENTS_DIR", wake_dir / "intents")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "socket")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "token")

    def open_request(request, **_kwargs):
        response = http.request(request.get_method(), urlsplit(request.full_url).path, content=request.data)
        assert response.status_code == 204
        return nullcontext(response)

    monkeypatch.setattr(common.urllib.request, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    session_ref, container_ref, other_container = "session-✓", "git:example/π", "git:example/other"
    assert common.register_claude_wake(session_ref, container_ref, idle=True)
    assert common.register_claude_wake(session_ref, other_container, idle=True)
    monkeypatch.delenv("CLAUDE_CODE_MESSAGING_TOKEN")

    def unavailable_open(*_args, **_kwargs):
        raise OSError("offline")

    monkeypatch.setattr(common.urllib.request, "build_opener", lambda *_: SimpleNamespace(open=unavailable_open))
    assert not common.register_claude_wake(session_ref, container_ref)
    intent = common._wake_intent_path("claude-code", session_ref, container_ref)
    assert json.loads(intent.read_text(encoding="utf-8"))["closed"] is True
    assert registry.state_for(recipient_endpoint_id="relay-session-" + "a" * 32, session_ref=session_ref, container_ref=container_ref) == "idle"

    registry.recover_intents()
    assert not intent.exists()
    assert registry.state_for(recipient_endpoint_id="relay-session-" + "a" * 32, session_ref=session_ref, container_ref=container_ref) is None
    assert registry.state_for(recipient_endpoint_id="relay-session-" + "a" * 32, session_ref=session_ref, container_ref=other_container) == "idle"


def test_missing_credentials_retry_close_after_intent_publication_failure(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    common = _load_claude_hook("common", monkeypatch)
    registry = client.app.state.claude_wake_registry
    wake_dir = registry._state_dir
    assert wake_dir is not None
    monkeypatch.setattr(common, "CLAUDE_WAKE_DIR", wake_dir)
    monkeypatch.setattr(common, "CLAUDE_WAKE_INTENTS_DIR", wake_dir / "intents")
    monkeypatch.setattr(common, "_wake_binding_matches_service", lambda: True)
    monkeypatch.setattr(common, "PALLIUM_BASE_URL", "http://testserver")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "socket")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "token")
    wake_http = TestClient(client.app, client=("127.0.0.1", 50000))
    requests = []

    def open_request(request, **_kwargs):
        path = urlsplit(request.full_url).path
        requests.append(path)
        response = wake_http.request(request.get_method(), path, content=request.data)
        assert response.status_code == 204
        return nullcontext(response)

    monkeypatch.setattr(common.urllib.request, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    session_ref, container_ref, other_container = "session", "git:example/repo", "git:example/other"
    assert client.post("/relay/turn", json={"runtime": "claude-code", "session_ref": session_ref, "container_ref": container_ref}).status_code == 200
    assert common.register_claude_wake(session_ref, container_ref, idle=True)
    assert common.register_claude_wake(session_ref, other_container, idle=True)
    monkeypatch.delenv("CLAUDE_CODE_MESSAGING_TOKEN")

    def availability() -> str:
        rows = client.get("/relay/sessions", params={"container_ref": container_ref, "include_inactive": "true"}).json()
        return next(row["activation"]["availability"] for row in rows if row["session_ref"] == session_ref)

    assert availability() == "ready"
    before = len(requests)
    with monkeypatch.context() as failure:
        failure.setattr(common, "_write_wake_intent", lambda *_: False)
        assert not common.register_claude_wake(session_ref, container_ref)
    assert len(requests) == before
    assert availability() == "ready"

    assert not common.register_claude_wake(session_ref, container_ref)
    assert requests[-1] == "/internal/claude-wake/close"
    assert availability() == "unknown"
    assert registry.state_for(recipient_endpoint_id="relay-session-" + "a" * 32, session_ref=session_ref, container_ref=other_container) == "idle"


def test_restricted_claude_prompt_still_delivers_and_acks_pending_relay(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
    tmp_path: Path, request: pytest.FixtureRequest, claude_setup_session_lock,
) -> None:
    import time
    from contextlib import contextmanager

    stages: list[dict[str, object]] = []

    def save_stages():
        metadata = json.dumps({"stages": stages[:128], "truncated": max(0, len(stages) - 128)})
        (tmp_path / "restricted-relay-admission.json").write_text(metadata, encoding="utf-8")
        print("restricted relay admission: " + metadata, file=sys.stderr)

    request.addfinalizer(save_stages)
    provider = client.app.state.pallium_service._storage
    original_writer = provider._begin_relay_immediate
    original_native = provider._begin_immediate_for

    @contextmanager
    def measured_context(delegate, stage, *args, **kwargs):
        row = {"stage": stage, "thread": threading.get_ident(), "entered": time.perf_counter()}
        stages.append(row)
        try:
            with delegate(*args, **kwargs) as db:
                row["acquired"] = time.perf_counter()
                try:
                    yield db
                finally:
                    row["body_finished"] = time.perf_counter()
        except BaseException as exc:
            row["error_type"] = type(exc).__name__
            cause = exc
            for _ in range(4):
                original = getattr(cause, "orig", cause)
                if getattr(original, "sqlite_errorcode", None) is not None:
                    row.update(sqlite_code=original.sqlite_errorcode,
                               sqlite_name=getattr(original, "sqlite_errorname", None))
                    break
                if cause.__cause__ is None:
                    break
                cause = cause.__cause__
            raise
        finally:
            row["settled"] = time.perf_counter()

    monkeypatch.setattr(provider, "_begin_relay_immediate",
                        lambda: measured_context(original_writer, "writer_admission"))
    monkeypatch.setattr(provider, "_begin_immediate_for",
                        lambda *args, **kwargs: measured_context(original_native, "native_and_setup", *args, **kwargs))
    prompt = _load_claude_hook("user_prompt_submit", monkeypatch)
    common = sys.modules[prompt.register_claude_wake.__module__]
    wake_dir = client.app.state.claude_wake_registry._state_dir
    assert wake_dir is not None
    monkeypatch.setattr(common, "CLAUDE_WAKE_DIR", wake_dir)
    monkeypatch.setattr(common, "CLAUDE_WAKE_INTENTS_DIR", wake_dir / "intents")
    monkeypatch.setattr(common, "PALLIUM_BASE_URL", "http://testserver")
    wake_http = TestClient(client.app, client=("127.0.0.1", 50000))

    def open_wake(request, **_kwargs):
        response = wake_http.request(request.get_method(), urlsplit(request.full_url).path, content=request.data)
        assert response.status_code == 204
        return nullcontext(response)

    monkeypatch.setattr(common.urllib.request, "build_opener", lambda *_: SimpleNamespace(open=open_wake))
    scope = {"container_ref": "git:example/repo"}
    session_ref = "restricted-target"
    assert client.post("/relay/turn", json={"runtime": "codex", "session_ref": "sender", **scope}).status_code == 200
    assert client.post("/relay/turn", json={"runtime": "claude-code", "session_ref": session_ref, **scope}).status_code == 200
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "socket")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "token")
    assert common.register_claude_wake(session_ref, scope["container_ref"], idle=True)
    monkeypatch.delenv("CLAUDE_CODE_MESSAGING_SOCKET")
    assert not common.register_claude_wake(session_ref, scope["container_ref"])
    sent = client.post("/relay/messages", json={
        "sender_runtime": "codex", "sender_session_ref": "sender",
        "recipient": "claude-code:" + session_ref, "payload": "A pending peer task.", **scope,
    })
    assert sent.status_code == 200

    from sqlalchemy import select
    from storage.sqlite_schema import (RelayDeliveryRecord, RelaySessionRecord,
                                       RelayEndpointGenerationRecord, RelaySessionWorkRefRecord)
    from storage.sqlite_queue import ImmediateTransactionBusyError

    def authority():
        delivery_columns = [column for column in RelayDeliveryRecord.__table__.columns
                            if column.name not in {"trace_version", "trace_truncated", "trace_pruned"}]
        with provider._relay_engine.connect() as db:
            return tuple(db.execute(select(*columns).order_by(*keys)).all() for columns, keys in (
                (delivery_columns, (RelayDeliveryRecord.id,)),
                (tuple(RelaySessionRecord.__table__.columns), (RelaySessionRecord.id,)),
                (tuple(RelayEndpointGenerationRecord.__table__.columns), (RelayEndpointGenerationRecord.endpoint_id,)),
                (tuple(RelaySessionWorkRefRecord.__table__.columns),
                 (RelaySessionWorkRefRecord.endpoint_id, RelaySessionWorkRefRecord.work_ref, RelaySessionWorkRefRecord.origin)),
            ))

    turn = provider.relay_turn
    begin = provider._begin_relay_immediate
    local = threading.local()

    def observe_turn(*args, **kwargs):
        local.active = True
        try:
            return turn(*args, **kwargs)
        finally:
            local.active = False

    @contextmanager
    def observe_begin():
        if not getattr(local, "active", False):
            with begin() as db:
                yield db
            return
        attempt = {"acquired": False}
        local.attempts.append(attempt)
        try:
            with begin() as db:
                attempt["acquired"] = True
                yield db
        except BaseException as error:
            attempt["error"] = error
            raise

    def relay(method, path, body, **_kwargs):
        if path == "/relay/turn":
            before = authority()
            # Only a proved pre-transaction refusal can replay this claiming request.
            attempts = []

            def request_turn(*args, **kwargs):
                local.attempts = attempts
                return observe_turn(*args, **kwargs)

            with monkeypatch.context() as admission:
                admission.setattr(provider, "relay_turn", request_turn)
                admission.setattr(provider, "_begin_relay_immediate", observe_begin)
                deadline = time.monotonic() + 5
                response = client.request(method, path, json=body)
                if response.status_code == 503:
                    assert len(attempts) == 1 and attempts[0]["acquired"] is False
                    assert type(attempts[0].get("error")) is ImmediateTransactionBusyError
                    assert response.json() == {"detail": {"code": "relay_busy", "retryable": True}}
                    assert authority() == before
                    assert len(before[0]) == 1
                    delivery = before[0][0]
                    assert (delivery.message_id, delivery.state, delivery.attempts,
                            delivery.claim_token, delivery.lease_expires_at) == (
                        sent.json()["message_id"], "pending", 0, None, None)
                    delay = response.headers.get("Retry-After", "")
                    assert delay.isascii() and delay.isdecimal()
                    assert 0 < int(delay) < deadline - time.monotonic()
                    time.sleep(int(delay))
                    assert time.monotonic() < deadline
                    assert authority() == before
                    response = client.request(method, path, json=body)
                assert len(attempts) in (1, 2)
                assert attempts[-1]["acquired"] is True and "error" not in attempts[-1]
        else:
            response = client.request(method, path, json=body)
        stages.append({"stage": "relay_http", "path": path, "status": response.status_code,
                       "finished": time.perf_counter()})
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setattr(prompt, "relay_request", relay)
    monkeypatch.setattr(common, "relay_request", relay)
    monkeypatch.setattr(prompt, "read_hook_input", lambda: {"session_id": session_ref, "cwd": ".", "prompt": "hi"})
    monkeypatch.setattr(prompt, "resolve_container_ref", lambda *_: scope["container_ref"])
    monkeypatch.setattr(prompt, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(prompt, "check_dedup", lambda *_: False)
    monkeypatch.setattr(prompt, "get_pending_relay_close_batch", lambda *_: ([], 0))
    monkeypatch.setattr(prompt, "pallium_request", lambda *_a, **_k: pytest.fail("short prompt should not query memory"))
    with claude_setup_session_lock(prompt, session_ref), pytest.raises(SystemExit) as exit_info:
        prompt.main()
    assert exit_info.value.code == 0
    assert "A pending peer task." in capsys.readouterr().out
    status = client.get(f"/relay/messages/{sent.json()['message_id']}", params=scope).json()
    assert status["deliveries"][0]["state"] == "delivered"


def test_hook_enforces_encoded_body_limit_before_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import closing
    from itertools import count
    import core.claude_wake as wake

    common = _load_claude_hook("common", monkeypatch)
    wake_dir = tmp_path / "wake"
    monkeypatch.setattr(common, "CLAUDE_WAKE_DIR", wake_dir)
    monkeypatch.setattr(common, "CLAUDE_WAKE_INTENTS_DIR", wake_dir / "intents")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "socket")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "é" * MAX_TOKEN_CHARS)
    opened = {**PAYLOAD, "session_ref": "session", "socket_path": "socket", "intent_id": "before-overflow"}
    intent = common._wake_intent_path("claude-code", opened["session_ref"], opened["container_ref"])
    intent.parent.mkdir(parents=True)
    intent.write_text(json.dumps(opened), encoding="utf-8")
    registry = ClaudeWakeRegistry(state_dir=wake_dir)
    native_time = wake.time
    with monkeypatch.context() as setup:
        setup_time = SimpleNamespace(**vars(native_time))
        setup_time.monotonic = count(step=.001).__next__
        setup.setattr(wake, "time", setup_time)
        with closing(_client(registry)) as admitted:
            assert admitted.post("/internal/claude-wake/register", json=opened).status_code == 204
    assert wake.time is native_time
    requested_paths: list[str] = []

    def unavailable_open(request, **_kwargs):
        requested_paths.append(urlsplit(request.full_url).path)
        raise OSError("offline")

    monkeypatch.setattr(
        common.urllib.request,
        "build_opener",
        lambda *_args: SimpleNamespace(open=unavailable_open),
    )
    assert not common.register_claude_wake("session", "git:example/repo")
    assert requested_paths == ["/internal/claude-wake/close"]
    close_intent = common._wake_intent_path("claude-code", "session", "git:example/repo")
    assert json.loads(close_intent.read_text(encoding="utf-8"))["closed"] is True
    assert json.loads(close_intent.read_text(encoding="utf-8"))["expected_admission_id"] is None
    assert list((wake_dir / "intents").glob("*.tmp")) == []
    restarted = ClaudeWakeRegistry(state_dir=wake_dir)
    restarted.recover_intents()
    assert restarted.recovery_candidates() == []

    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "socket-✓")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "token-✓")

    def open_request(request, **_kwargs):
        body = json.loads(request.data.decode("utf-8"))
        assert common._wake_intent_path("claude-code", "session-✓", "git:é/repo").exists()
        assert body["session_ref"] == "session-✓" and body["container_ref"] == "git:é/repo"
        return nullcontext()

    monkeypatch.setattr(common.urllib.request, "build_opener", lambda *_args: SimpleNamespace(open=open_request))
    assert common.register_claude_wake("session-✓", "git:é/repo")

def test_hook_disables_proxies_and_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    common = _load_claude_hook("common", monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", r"\\.\pipe\claude")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "token")
    handlers: list[object] = []

    def build_opener(*configured: object):
        handlers.extend(configured)
        return SimpleNamespace(open=lambda *_args, **_kwargs: nullcontext())

    monkeypatch.setattr(common.urllib.request, "build_opener", build_opener)
    assert common.register_claude_wake("session", "git:example/repo")
    assert any(isinstance(handler, common.urllib.request.ProxyHandler) and handler.proxies == {} for handler in handlers)
    redirect_handler = next(handler for handler in handlers if isinstance(handler, common._RejectCredentialRedirects))
    assert redirect_handler.redirect_request(None, None, 307, None, {}, "https://example.invalid") is None


@pytest.mark.parametrize("case", ["missing", "none", "empty", "oversized"])
def test_stop_refreshes_before_every_early_return(case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    stop = _load_claude_hook("stop", monkeypatch)
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    payload = {"cwd": ".", "session_id": "session-1", "transcript_path": "" if case == "missing" else "turn.jsonl"}
    monkeypatch.setattr(stop, "read_hook_input", lambda: payload)
    monkeypatch.setattr(stop, "resolve_container_ref", lambda *_args: "git:example/repo")
    monkeypatch.setattr(stop, "derive_actor_ref", lambda *_: "local")
    monkeypatch.setattr(stop, "register_claude_wake", lambda *args, **kwargs: calls.append((args, kwargs)))
    monkeypatch.setattr(stop, "relay_turn", lambda *_args, **_kwargs: {
        "deliveries": [], "has_more": False, "remaining_count": 0,
    })
    if case == "none":
        monkeypatch.setattr(stop, "read_turn", lambda _path: None)
    elif case == "empty":
        monkeypatch.setattr(stop, "read_turn", lambda _path: SimpleNamespace(assistant_text="", tool_calls=[]))
    elif case == "oversized":
        monkeypatch.setattr(stop, "read_turn", lambda _path: SimpleNamespace(assistant_text="x" * 20_001, tool_calls=[]))
    stop.main()
    assert calls == [(('session-1', 'git:example/repo'), {'idle': idle}) for idle in (False, True)]



@pytest.mark.parametrize(
    "field,maximum",
    [
        ("session_ref", MAX_SESSION_CHARS),
        ("container_ref", MAX_CONTAINER_CHARS),
        ("socket_path", MAX_SOCKET_CHARS),
        ("token", MAX_TOKEN_CHARS),
    ],
)
def test_registration_accepts_each_non_runtime_maximum(field: str, maximum: int) -> None:
    response = _client(ClaudeWakeRegistry()).post(
        "/internal/claude-wake/register", json={**PAYLOAD, field: "x" * maximum},
    )
    assert response.status_code == 204


@pytest.mark.parametrize("failure", [TimeoutError("timeout-secret"), OSError("http-secret")])
def test_hook_timeout_or_http_failure_is_silent(failure: Exception, monkeypatch: pytest.MonkeyPatch, caplog, capsys) -> None:
    common = _load_claude_hook("common", monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", r"\\.\pipe\claude")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "transport-secret")
    monkeypatch.setattr(common.urllib.request, "build_opener", lambda *_args: SimpleNamespace(open=lambda *_a, **_k: (_ for _ in ()).throw(failure)))
    assert not common.register_claude_wake("session", "git:example/repo")
    captured = capsys.readouterr()
    assert "transport-secret" not in captured.out + captured.err
    assert not caplog.records

def test_prompt_cleanup_retries_real_wake_and_relay_transition(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    hook = _load_claude_hook("user_prompt_submit", monkeypatch)
    common = sys.modules[hook.close_claude_wake.__module__]
    session_id = "session-transition"
    old_container, new_container = "git:old/repo", "git:new/repo"
    wake_dir = tmp_path / "wake"
    monkeypatch.setattr(common, "CLAUDE_WAKE_DIR", wake_dir)
    monkeypatch.setattr(common, "CLAUDE_WAKE_INTENTS_DIR", wake_dir / "intents")
    monkeypatch.setattr(common, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(common, "PALLIUM_BASE_URL", "http://testserver")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", r"\\.\pipe\claude")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "token")
    registry = ClaudeWakeRegistry(state_dir=wake_dir)
    wake_http = _client(registry)
    http = client
    monkeypatch.setattr(common.urllib.request, "build_opener", lambda *_: SimpleNamespace(
        open=lambda request, **_: nullcontext(wake_http.request(request.get_method(), urlsplit(request.full_url).path, content=request.data)),
    ))
    assert common.register_claude_wake(session_id, old_container, idle=True)
    assert common.register_claude_wake(session_id, new_container, idle=False)
    common.pin_container(session_id, old_container)
    assert http.post("/relay/turn", json={
        "runtime": "claude-code", "session_ref": session_id, "container_ref": old_container,
    }).status_code == 200
    common.pin_container(session_id, new_container)
    assert common.get_pending_relay_closes(session_id) == [old_container]

    def relay(method, path, body, **_):
        response = http.request(method, path, json=body)
        return response.json() if response.status_code < 400 and response.content else None
    monkeypatch.setattr(hook, "relay_request", relay)
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "session_id": session_id, "cwd": str(tmp_path), "prompt": "normal prompt",
    })
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: new_container)
    monkeypatch.setattr(hook, "register_claude_wake", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(hook, "check_dedup", lambda *_: False)
    monkeypatch.setattr(hook, "pallium_request", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(hook, "emit_utf8", lambda *_args, **_kwargs: True)
    close_attempts = [0]
    actual_close = hook.close_claude_wake
    def fail_first_wake_close(*args):
        close_attempts[0] += 1
        return close_attempts[0] > 1 and actual_close(*args)
    monkeypatch.setattr(hook, "close_claude_wake", fail_first_wake_close)
    assert {row.container_ref for row in registry._registrations.values()} == {old_container, new_container}

    with pytest.raises(SystemExit):
        hook.main()
    assert http.get("/relay/sessions", params={"container_ref": old_container, "include_inactive": "true"}).json()[0]["state"] == "recent"
    assert any(row.container_ref == old_container for row in registry._registrations.values())
    assert any(row.container_ref == new_container for row in registry._registrations.values())
    assert common.get_pending_relay_closes(session_id) == [old_container]

    with pytest.raises(SystemExit):
        hook.main()
    assert not any(row.container_ref == old_container for row in registry._registrations.values())
    assert any(row.container_ref == new_container for row in registry._registrations.values())
    assert common.get_pending_relay_closes(session_id) == []
    assert http.get("/relay/sessions", params={"container_ref": new_container, "include_inactive": "true"}).json()[0]["state"] == "recent"

def test_claude_hook_lifecycle_surfaces_registration_turn_and_stop(
    monkeypatch, tmp_path,
) -> None:
    calls = []
    session_id = f"session-{tmp_path.name}"
    start = _load_claude_hook("session_start", monkeypatch)
    prompt = _load_claude_hook("user_prompt_submit", monkeypatch)
    stop = _load_claude_hook("stop", monkeypatch)
    payload = {"session_id": session_id, "cwd": ".", "prompt": "a sufficiently long prompt for relay"}
    monkeypatch.setattr(start, "read_hook_input", lambda: {"session_id": session_id, "cwd": ".", "source": "startup"})
    monkeypatch.setattr(start, "register_claude_wake", lambda *args, **kwargs: calls.append(("start", args)) or True)
    monkeypatch.setattr(start, "_fetch_orientation", lambda *_: [])
    with pytest.raises(SystemExit):
        start.main()
    monkeypatch.setattr(prompt, "read_hook_input", lambda: payload)
    monkeypatch.setattr(prompt, "check_dedup", lambda *_: False)
    monkeypatch.setattr(prompt, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(prompt, "relay_request", lambda method, path, body, timeout: calls.append(("prompt", method, path)) or {"deliveries": []})
    monkeypatch.setattr(prompt, "pallium_request", lambda *args, **kwargs: None)
    with pytest.raises(SystemExit):
        prompt.main()
    monkeypatch.setattr(stop, "read_hook_input", lambda: {"session_id": session_id, "cwd": "."})
    monkeypatch.setattr(stop, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(stop, "register_claude_wake", lambda *args, **kwargs: calls.append(("stop", kwargs["idle"])) or True)
    monkeypatch.setattr(stop, "relay_turn", lambda *_args, **_kwargs: {
        "deliveries": [], "has_more": False, "remaining_count": 0,
    })
    monkeypatch.setattr(stop, "read_turn", lambda *_: None)
    stop.main()
    # No Relay listener answers SessionStart's turn here, so it arms no idle.
    assert [entry[0] for entry in calls] == ["start", "prompt", "stop", "stop"]
    assert calls[1][2] == "/relay/turn"
    assert calls[2:] == [("stop", False), ("stop", True)]
def test_explicit_idle_state_is_one_shot_and_scope_bound() -> None:
    registry = ClaudeWakeRegistry()
    registry.register(**{**PAYLOAD, "idle": False})

    def transport(*_: object) -> str:
        return "accepted"

    assert not registry.probe(runtime="claude-code", session_ref=PAYLOAD["session_ref"], container_ref=PAYLOAD["container_ref"], transport=transport)
    registry.register(**{**PAYLOAD, "idle": True})
    assert registry.probe(runtime="claude-code", session_ref=PAYLOAD["session_ref"], container_ref=PAYLOAD["container_ref"], transport=transport)
    assert not registry.probe(runtime="claude-code", session_ref=PAYLOAD["session_ref"], container_ref=PAYLOAD["container_ref"], transport=transport)

@pytest.mark.parametrize("idle, expected", [(None, 204), ("false", 400), (1, 400)])
def test_registration_idle_boundary_is_fail_closed(idle, expected) -> None:
    registry = ClaudeWakeRegistry()
    payload = {key: value for key, value in PAYLOAD.items() if key != "idle"}
    if idle is not None:
        payload["idle"] = idle
    response = _client(registry).post("/internal/claude-wake/register", json=payload)
    assert response.status_code == expected
    if idle is None:
        assert not registry.probe(
            runtime=PAYLOAD["runtime"], session_ref=PAYLOAD["session_ref"],
            container_ref=PAYLOAD["container_ref"],
            transport=lambda *_: True,
        )


def test_session_start_resume_delivers_and_acks_relay_before_orientation(
    monkeypatch: pytest.MonkeyPatch, capsys, tmp_path: Path,
) -> None:
    from itertools import count

    start = _load_claude_hook("session_start", monkeypatch)
    real_time = start.relay_turn.__globals__["time"]
    native_monotonic = real_time.monotonic
    relay_time = SimpleNamespace(**vars(real_time))
    relay_time.monotonic = count(step=.001).__next__
    monkeypatch.setitem(start.relay_turn.__globals__, "time", relay_time)
    monkeypatch.setitem(
        start.relay_turn.__globals__, "SESSIONS_DIR", tmp_path / "sessions"
    )
    delivery = {
        "delivery_id": "delivery-start",
        "claim_token": "claim-start",
        "message_id": "message-start",
        "sender_runtime": "codex",
        "sender_session_ref": "sender",
        "recipient": "claude-code:session-1",
        "payload": "resume work →",
        "redacted": False,
        "in_reply_to": None,
        "created_at": "2026-09-02T10:00:00+00:00",
        "expires_at": "2026-09-03T10:00:00+00:00",
    }
    acknowledgements = []
    relay_calls = []
    monkeypatch.setattr(
        start, "read_hook_input",
        lambda: {"cwd": ".", "session_id": "session-1", "source": "resume"},
    )
    monkeypatch.setattr(start, "resolve_container_ref", lambda *_args: "git:example/repo")
    monkeypatch.setattr(start, "derive_actor_ref", lambda *_: "local")
    monkeypatch.setattr(start, "pin_container", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(start, "register_claude_wake", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        start, "relay_request",
        lambda method, path, body, **_kwargs: relay_calls.append((method, path, body))
        or {"session": {"endpoint_id": "relay-session-start", "runtime": "claude-code", "session_ref": "session-1", "container_ref": "git:example/repo", "scope_generation": 0}, "deliveries": [delivery], "has_more": True, "remaining_count": 2},
    )
    monkeypatch.setattr(
        start, "acknowledge_relay",
        lambda deliveries, **scope: acknowledgements.append((deliveries, scope)),
    )
    monkeypatch.setattr(
        start, "_fetch_orientation",
        lambda *_args: pytest.fail("Relay delivery must skip orientation memory"),
    )

    with pytest.raises(SystemExit):
        start.main()

    output = capsys.readouterr().out
    relay_text, scope_line = output.rstrip().rsplit("\n\n", 1)
    assert "resume work →" in relay_text
    assert relay_text.endswith("[Relay: 2 more; Pallium continues.]")
    assert len(relay_text) <= 2400
    assert json.loads(
        scope_line.removeprefix("[Pallium scope — ").removesuffix("]")
    ) == {
        "container_ref": "git:example/repo", "thread_ref": "session-1",
        "actor_ref": "local", "agent_ref": "claude-code", "visibility": "private",
    }
    assert relay_calls == [("POST", "/relay/turn", {
        "runtime": "claude-code", "session_ref": "session-1",
        "container_ref": "git:example/repo",
        "max_chars": 2360,
    })]
    assert acknowledgements == [([delivery], {
        "container_ref": "git:example/repo",
    })]
    assert relay_time.sleep is real_time.sleep
    assert start.relay_turn.__globals__["HookDeadline"](0).clock is native_monotonic
    active_deadline = start.relay_turn.__globals__["hook_deadline"]()
    if active_deadline is not None:
        assert active_deadline.clock is native_monotonic
    assert real_time.monotonic is native_monotonic


def test_claude_reconciler_is_lifespan_owned_and_stops_on_repeated_apps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PALLIUM_CLAUDE_WAKE_DIR", raising=False)
    def config(name: str) -> AppConfig:
        return AppConfig(storage_backend="sqlite", sqlite_url=f"sqlite:///{tmp_path / name}", default_use_case="demo_agent_memory", semantic_packages=DEMO_SEMANTIC_PACKAGES, vector_index=VectorIndexConfig(enabled=False))

    for name in ("first.db", "second.db"):
        app = create_app(config(name))
        with TestClient(app):
            reconciler = app.state._claude_wake_reconciler
            assert reconciler is not None and reconciler._thread is not None and reconciler._thread.is_alive()
        assert not reconciler._thread.is_alive()

def _seed_cached_actor(hook, monkeypatch: pytest.MonkeyPatch, cwd: Path, session_id: str) -> object:
    symbol = next(getattr(hook, name) for name in ("pallium_request", "resolve_container_ref", "close_claude_wake", "derive_actor_ref") if hasattr(hook, name))
    common = sys.modules[symbol.__module__]
    monkeypatch.setattr(common, "SESSIONS_DIR", cwd / "hook-state" / "sessions")
    monkeypatch.setattr(common, "_HOOK_DEADLINE", None)
    context = common._identity_context(str(cwd))
    assert context is not None
    from itertools import count
    import time

    native_time, native_monotonic = common.time, time.monotonic
    # Seed this identity contract without charging host scheduling to the lock budget.
    with monkeypatch.context() as setup:
        setup_time = SimpleNamespace(**vars(native_time))
        setup_time.monotonic = count(step=.001).__next__
        setup.setattr(common, "time", setup_time)
        assert common._cache_identity_context(session_id, context, actor_ref="old-pinned-actor")
    assert common.time is native_time
    assert time.monotonic is native_monotonic
    state = common._read_session_state(session_id)
    assert state is not None and state["actor_ref"] == "old-pinned-actor"
    assert all(state[key] == value for key, value in context.items())
    return common


def test_cached_actor_seed_restores_clock_after_lock_setup_delay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import builtins
    import time

    hook = _load_claude_hook("pre_compact", monkeypatch)
    common = sys.modules["common"]
    native_monotonic = time.monotonic
    now, acquired = [0.0], []
    setup_clock = SimpleNamespace(**vars(time))
    setup_clock.monotonic = lambda: now[0]
    monkeypatch.setattr(common, "time", setup_clock)
    acquire = common._acquire_file_lock

    def observe_acquire(path, budget):
        result = acquire(path, budget)
        acquired.append(result is not None)
        return result

    def open_after_delay(path, *args, **kwargs):
        result = builtins.open(path, *args, **kwargs)
        if Path(path) == tmp_path / "hook-state" / "sessions" / "seed-clock.lock":
            now[0] += .101
        return result

    monkeypatch.setattr(common, "_acquire_file_lock", observe_acquire)
    monkeypatch.setattr(common, "open", open_after_delay, raising=False)
    assert _seed_cached_actor(hook, monkeypatch, tmp_path, "seed-clock") is common
    assert now[0] == pytest.approx(.101)
    assert acquired == [True]
    assert common.time is setup_clock
    assert time.monotonic is native_monotonic
    assert "session_state_write_failed" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("hook_name", "payload"),
    [
        ("pre_compact", {"session_id": "stable-pre", "cwd": "", "trigger": "manual"}),
        (
            "post_tool_use",
            {
                "session_id": "stable-post",
                "cwd": "",
                "tool_name": "Bash",
                "tool_input": {"command": "false"},
                "tool_response": {"stdout": "command failed", "stderr": ""},
            },
        ),
    ],
)
def test_lifecycle_queries_keep_cached_actor_over_new_configuration(
    hook_name: str, payload: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook = _load_claude_hook(hook_name, monkeypatch)
    session_id = str(payload["session_id"])
    common = _seed_cached_actor(hook, monkeypatch, tmp_path, session_id)
    monkeypatch.setenv("PALLIUM_HOOK_ACTOR_REF", "new-stable-actor")
    captured: list[dict[str, object]] = []
    payload["cwd"] = str(tmp_path)
    monkeypatch.setattr(hook, "read_hook_input", lambda: payload)
    monkeypatch.setattr(hook, "pallium_request", lambda _method, _path, body: captured.append(body) or {"injectable_blocks": []})
    monkeypatch.setattr(hook, "emit_utf8", lambda *_args, **_kwargs: True)
    if hook_name == "post_tool_use":
        monkeypatch.setattr(hook, "_TRIGGERS_ENABLED", True)
        monkeypatch.setattr(hook, "RETRY_COUNTERS_DIR", tmp_path / "retry-counters")
    with pytest.raises(SystemExit):
        hook.main()
    assert captured and {body["actor_ref"] for body in captured} == {"old-pinned-actor"}
    assert common.derive_actor_ref(str(tmp_path), session_id) == "old-pinned-actor"


def test_session_end_closes_old_cached_actor_capability_over_new_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook = _load_claude_hook("session_end", monkeypatch)
    session_id = "stable-end"
    common = _seed_cached_actor(hook, monkeypatch, tmp_path, session_id)
    wake_dir = tmp_path / "wake"
    monkeypatch.setattr(common, "CLAUDE_WAKE_DIR", wake_dir)
    monkeypatch.setattr(common, "CLAUDE_WAKE_INTENTS_DIR", wake_dir / "intents")
    container_ref = common.resolve_container_ref(str(tmp_path), session_id)
    registry = ClaudeWakeRegistry(state_dir=wake_dir)
    registry.register(**{
        **PAYLOAD,
        "session_ref": session_id,
        "container_ref": container_ref,
        "intent_id": "stable-end-register",
    })
    http = _client(registry)

    def open_request(request, **_kwargs):
        response = http.request(
            request.get_method(), urlsplit(request.full_url).path, content=request.data,
        )
        assert response.status_code == 204
        return nullcontext(response)

    monkeypatch.setattr(
        common.urllib.request,
        "build_opener",
        lambda *_args: SimpleNamespace(open=open_request),
    )
    monkeypatch.setenv("PALLIUM_HOOK_ACTOR_REF", "new-stable-actor")
    monkeypatch.setattr(
        hook,
        "read_hook_input",
        lambda: {"cwd": str(tmp_path), "session_id": session_id},
    )
    hook.main()
    assert common.derive_actor_ref(str(tmp_path), session_id) == "old-pinned-actor"
    assert ClaudeWakeRegistry(state_dir=wake_dir).recovery_candidates() == []
