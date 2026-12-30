"""A Claude session stays wakeable at its one mailbox, whatever project it works in."""

from __future__ import annotations

import io
import json
import threading
import urllib.error
from pathlib import Path

import pytest

from core.claude_wake import ClaudeWakeRegistry

A, B, C = "git:example/repo-a", "git:example/repo-b", "git:example/repo-c"
SID = "session-move"
CRED = {"socket_path": r"\\.\pipe\claude-move", "token": "move-token"}
E = "relay-session-" + "e" * 32
F = "relay-session-" + "f" * 32


# --- registry level -------------------------------------------------------

def _intent(registry: ClaudeWakeRegistry, container: str, intent_id: str, idle: bool, bound=None) -> None:
    path = registry._intent_path("claude-code", SID, container)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {"runtime": "claude-code", "session_ref": SID, "container_ref": container,
            **CRED, "idle": idle, "intent_id": intent_id}
    if bound:
        body["bound_endpoint_id"], body["bound_scope_generation"] = bound
    path.write_text(json.dumps(body), encoding="utf-8")


def _state(registry, container=B):
    row = _row(registry, container)
    return row.state if row else None


def _row(registry, container=A):
    """This session's row, whether or not it records a profile."""
    rows = [row for row in registry._registrations.values() if (row.session_ref, row.container_ref) == (SID, container)]
    assert len(rows) <= 1
    return rows[0] if rows else None


def _register(registry, container, intent_id, idle, bound=None, verify=lambda **_: True):
    extra = {"bound_endpoint_id": bound[0], "bound_scope_generation": bound[1]} if bound else {}
    return registry.register(runtime="claude-code", session_ref=SID, container_ref=container, **CRED,
                             idle=idle, intent_id=intent_id, verify_binding=verify, **extra)


def _attempt(registry, endpoint, generation, sent):
    return registry.attempt(runtime="claude-code", session_ref=SID, container_ref=B,
                            transport=lambda *_: sent.append(1) or True, delivery_id="d-1",
                            recipient_endpoint_id=endpoint, recipient_scope_generation=generation).reason


def test_bound_idle_wakes_only_its_exact_endpoint_and_generation(tmp_path: Path) -> None:
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    _intent(registry, B, "i1", True, (E, 3))
    assert _register(registry, B, "i1", True, (E, 3)) is True
    sent: list[int] = []
    assert _attempt(registry, F, 3, sent) == "not_eligible"
    assert _attempt(registry, E, 2, sent) == "not_eligible"
    assert sent == []
    # Reopen: the binding survives the durable round trip and still fences.
    reopened = ClaudeWakeRegistry(state_dir=tmp_path)
    assert _attempt(reopened, F, 3, sent) == "not_eligible" and sent == []
    from app.tools.relay_endpoint_repair import _valid_claude_registration
    rows = json.loads((tmp_path / "capabilities.json").read_text(encoding="utf-8"))["registrations"]
    assert rows[0]["bound_endpoint_id"] == E and _valid_claude_registration(rows[0])


def test_newer_busy_supersedes_delayed_bound_idle_in_the_single_slot(tmp_path: Path) -> None:
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    _intent(registry, B, "I", True, (E, 3))       # bound idle I published, POST delayed
    _intent(registry, B, "J", False)              # legacy busy J takes the same slot
    assert _register(registry, B, "J", False) is True
    assert _register(registry, B, "I", True, (E, 3)) is False  # delayed I is inert
    assert _state(registry) == "busy"
    for reopened in (registry, ClaudeWakeRegistry(state_dir=tmp_path)):
        reopened.recover_intents(verify_binding=lambda **_: True)
        assert _state(reopened) == "busy"
    _intent(registry, B, "K", True, (E, 3))       # a genuinely newer bound idle still confirms
    assert _register(registry, B, "K", True, (E, 3)) is True
    assert _state(registry) == "idle"


def test_refused_binding_retires_only_its_own_intent_and_arms_nothing(tmp_path: Path) -> None:
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    _intent(registry, B, "I", True, (E, 3))
    assert _register(registry, B, "I", True, (E, 3), verify=lambda **_: False) is False
    assert not registry._intent_path("claude-code", SID, B).exists()
    assert _state(registry) is None
    _intent(registry, B, "J", False)              # a superseding intent is never retired
    assert _register(registry, B, "I", True, (E, 3), verify=lambda **_: False) is False
    assert json.loads(registry._intent_path("claude-code", SID, B).read_text())["intent_id"] == "J"


def test_unbound_writer_keeps_the_binding(tmp_path: Path) -> None:
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    _intent(registry, B, "I", True, (E, 3))
    assert _register(registry, B, "I", True, (E, 3))
    for intent_id, idle in (("J", False), ("K", True)):
        _intent(registry, B, intent_id, idle)
        assert _register(registry, B, intent_id, idle)
    sent: list[int] = []
    assert _state(registry) == "idle"           # contract: idle, binding retained
    assert _attempt(registry, F, 3, sent) == "not_eligible" and sent == []
    assert _attempt(registry, E, 4, sent) == "not_eligible" and sent == []
    assert _attempt(registry, E, 3, sent) == "transport_accepted" and sent == [1]   # still-current E/g only


NS = "a" * 64


def _publish(registry, container, intent_id, generation, *, idle=False, **extra):
    """One registration of the mailbox E as the hook of a profile writes and posts it."""
    binding = {"bound_endpoint_id": E, "bound_scope_generation": generation, "session_namespace": NS}
    path = registry._intent_path("claude-code", SID, container, NS)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"runtime": "claude-code", "session_ref": SID, "container_ref": container, **CRED,
                                "idle": idle, "intent_id": intent_id, **binding, **extra}), encoding="utf-8")
    return registry.register(runtime="claude-code", session_ref=SID, container_ref=container, **CRED, idle=idle,
                             intent_id=intent_id, verify_binding=lambda **_: True, **binding, **extra)


class _Tagged:
    accepts_frame_id = True

    def __init__(self):
        self.frames = []

    def __call__(self, _socket, _token, *, frame_id=None):
        self.frames.append(frame_id)
        return True


def _wake(registry, container, generation, transport):
    return registry.attempt(runtime="claude-code", session_ref=SID, container_ref=container, transport=transport,
                            delivery_id="d-1", recipient_endpoint_id=E, recipient_scope_generation=generation).reason


@pytest.mark.parametrize("project, generation", [(B, 1), (A, 2)], ids=["moved", "moved and back"])
def test_a_wake_still_on_its_way_follows_the_mailbox(tmp_path: Path, monkeypatch, project, generation) -> None:
    """No second wake is sent beside it, and its own arrival still settles it."""
    monkeypatch.setattr("core.claude_wake._WRITE_FRAME_TAGS", True)
    registry, transport = ClaudeWakeRegistry(state_dir=tmp_path), _Tagged()
    assert _publish(registry, A, "i1", 0, idle=True) is True
    assert _wake(registry, A, 0, transport) == "transport_accepted"
    assert _publish(registry, project, "i2", generation) is True
    assert _publish(registry, project, "i3", generation, idle=True) is True
    for current in (registry, ClaudeWakeRegistry(state_dir=tmp_path)):
        assert [(row.container_ref, row.state) for row in current._registrations.values()] == [(project, "wake_inflight")]
        assert _wake(current, project, generation, transport) != "transport_accepted" and len(transport.frames) == 1
    assert _publish(registry, project, "i4", generation, frame_id="0" * 32) is True
    assert _state(registry, project) == "wake_inflight", "another frame settles nothing"
    assert _publish(registry, project, "i5", generation, frame_id=transport.frames[0]) is True
    assert _state(registry, project) == "busy"
    assert _publish(registry, project, "i6", generation, idle=True) is True
    assert _wake(registry, project, generation, transport) == "transport_accepted" and len(transport.frames) == 2


def test_an_enrolled_window_stays_enrolled_when_its_mailbox_moves(tmp_path: Path) -> None:
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    assert _publish(registry, A, "i1", 0, consumer_key="c" * 64) is True
    assert registry.consumer_enrolled(SID, A, E)
    signals = set((tmp_path / "signals").rglob("wake"))
    assert len(signals) == 1
    assert _publish(registry, B, "i2", 1) is True
    assert registry.consumer_enrolled(SID, B, E)
    assert ClaudeWakeRegistry(state_dir=tmp_path).consumer_enrolled(SID, B, E)
    assert set((tmp_path / "signals").rglob("wake")) == signals


@pytest.mark.parametrize("start, generation", [(B, 3), (A, 4)], ids=["profile recorded", "and moved"])
def test_a_failed_second_write_leaves_wake_records_that_still_load(tmp_path: Path, start, generation) -> None:
    """The row from before profiles is unbound, with a wake on its way."""
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    _intent(registry, start, "i1", True)
    assert _register(registry, start, "i1", True) is True
    assert _wake(registry, start, 3, lambda *_: True) == "transport_accepted"
    write, writes = registry._write_canonical_locked, []

    def fail_second(*args):
        writes.append(1)
        return write(*args) if len(writes) == 1 else False

    registry._write_canonical_locked = fail_second
    assert _publish(registry, B, "i2", generation) is False and len(writes) == 2
    after = ClaudeWakeRegistry(state_dir=tmp_path)
    assert after._rehydration_refused is False
    after.recover_intents(verify_binding=lambda **_: True)
    assert [(row.container_ref, row.state, row.session_namespace) for row in after._registrations.values()] == [
        (B, "wake_inflight", NS)]


# --- real hooks, real registration POST, real SQLite ----------------------

@pytest.fixture
def harness(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys,
    claude_setup_session_lock, relay_admission_clock,
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import app.claude_wake as wake
    from app.dependencies import build_router
    from core.relay import RelayService
    from tests.test_claude_code_integration import _load_claude_hook

    stop = _load_claude_hook("stop", monkeypatch)
    prompt = _load_claude_hook("user_prompt_submit", monkeypatch)
    commons = [stop.relay_turn.__globals__, prompt.relay_turn.__globals__]
    storage = client.app.state.pallium_service._storage
    registry = ClaudeWakeRegistry(state_dir=Path(commons[0]["CLAUDE_WAKE_DIR"]))
    app = FastAPI()
    app.include_router(build_router(
        client.app.state.pallium_service,
        relay_storage=storage,
        claude_wake_registry=registry,
    ))
    http = TestClient(app, client=("127.0.0.1", 50000))
    relay = RelayService(storage)
    h = type("H", (), {})()
    h.stop, h.prompt, h.common, h.registry, h.http, h.relay = stop, prompt, commons[0], registry, http, relay
    h.cwd, h.transport, h.turns = [A], [], []
    h.turn_statuses = []
    h.registrations = []
    h.registration_attempts = []
    h.acks = []
    h.lose = []      # per /relay/turn POST: None, "before" (never reaches), "after" (response lost)
    #                  or "slow" (answered after 1.2 s, as under service load)
    h.woke = threading.Event()

    def relay_request(method, path, body, **kwargs):
        if method == "POST" and path == "/relay/turn" and body.get("session_ref") == SID:
            h.turns.append(dict(body))
            lose = h.lose.pop(0) if h.lose else None
            if lose == "before":
                return None
            response = http.request(method, path, json=body)
            h.turn_statuses.append(response.status_code)
            if lose == "after" or (lose == "slow" and kwargs["timeout"] < 1.2):
                return None
        elif method == "GET":
            response = http.get(path, params=body)
        else:
            response = http.request(method, path, json=body)
        if path == "/relay/deliveries/ack":
            h.acks.append((body["delivery_id"], response.status_code))
        if response.status_code != 200:
            return None
        return response.json() if response.content else None

    class Opener:
        def open(self, request, timeout):
            path = request.full_url.removeprefix(commons[0]["PALLIUM_BASE_URL"])
            registration = path == "/internal/claude-wake/register"
            if registration:
                attempt = {"container_ref": json.loads(request.data)["container_ref"], "status": None}
                h.registration_attempts.append(attempt)
            response = http.post(path, content=request.data, headers={"Content-Type": "application/json"})
            if registration:
                attempt["status"] = response.status_code
                h.registrations.append((request.data, timeout, response.status_code))
            if response.status_code >= 400:
                raise urllib.error.HTTPError(
                    request.full_url, response.status_code, "fixture response", response.headers,
                    io.BytesIO(response.content),
                )
            return io.BytesIO(b"")

    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", CRED["socket_path"])
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", CRED["token"])
    for common in commons:
        monkeypatch.setitem(common, "_build_opener", lambda *_: Opener())
        monkeypatch.setitem(common, "relay_request", relay_request)
    for hook in (stop, prompt):
        monkeypatch.setattr(hook, "relay_request", relay_request)
        monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: h.cwd[0])
        monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "local")
        monkeypatch.setattr(hook, "pallium_request", lambda *_a, **_k: None)
    monkeypatch.setattr(stop, "read_hook_input", lambda: {"session_id": SID, "cwd": str(tmp_path), "transcript_path": ""})
    monkeypatch.setattr(prompt, "read_hook_input", lambda: {
        "session_id": SID, "cwd": str(tmp_path), "prompt": "Pallium Relay wake notice: new messages available."})
    monkeypatch.setattr("app.claude_wake.claude_wake_transport",
                        lambda *args: h.transport.append(args) or h.woke.set() or True)

    def deliveries():
        from storage.sqlite_schema import RelayDeliveryRecord
        with relay._store._relay_session_factory() as db:
            return [(row.state, row.attempts, row.recipient_container_ref) for row in db.query(RelayDeliveryRecord)
                    .filter(RelayDeliveryRecord.recipient_session_ref == SID)]

    def send(container=A, recipient="claude-code:" + SID):
        assert http.post("/relay/turn", json={"runtime": "codex", "session_ref": "sender",
                                              "container_ref": container}).status_code == 200
        response = http.post("/relay/messages", json={
            "sender_runtime": "codex", "sender_session_ref": "sender",
            "recipient": recipient, "payload": "D-payload", "container_ref": container,
        })
        assert response.status_code == 200
        return response.json()["deliveries"][0]["delivery_id"]

    def natural_prompt() -> str:
        try:
            prompt.main()
        except SystemExit as exited:
            assert exited.code == 0
        captured = capsys.readouterr()
        return captured.out + captured.err

    def run_stop() -> None:
        try:
            stop.main()
        except SystemExit as exited:
            assert exited.code == 0

    h.deliveries, h.send, h.natural_prompt, h.run_stop = deliveries, send, natural_prompt, run_stop
    try:
        # Session is busy in A with endpoint E at a confirmed generation.
        commons[0]["start_hook_deadline"](15, host_reserve=1)
        with relay_admission_clock(storage, expected_admissions=1), claude_setup_session_lock(stop, SID):
            enrolled = commons[0]["relay_turn"]("claude-code", SID, A, request=relay_request)
            assert h.turn_statuses == [200]
            assert enrolled and enrolled["session"]["scope_generation"] == 0
        intent_lock = commons[0]["_wake_intent_path"]("claude-code", SID, A).with_suffix(".lock")
        with claude_setup_session_lock(stop, SID, path=intent_lock):
            assert commons[0]["register_claude_wake"](SID, idle=False) is True
        h.turns.clear()
        h.turn_statuses.clear()
        h.registrations.clear()
        yield h
    finally:
        try:
            wake.stop_claude_relay_wake_admission(registry)
        finally:
            wake.drain_claude_relay_wakes(registry)
            http.close()


def _KEY(h) -> tuple:
    return "claude-code", SID, A, h.common["SESSION_NAMESPACE"]


def _older_address(h, container=B) -> str:
    """Another address of this same session, from before a session had one mailbox."""
    from storage.sqlite_schema import RelaySessionRecord

    _, home, generation = h.common["session_mailbox"](SID)
    with h.relay._store._relay_session_factory.begin() as db:
        db.get(RelaySessionRecord, home).session_namespace = None
    other = h.relay.turn(runtime="claude-code", session_ref=SID, container_ref=container, max_chars=1)
    h.relay._store.relay_bind_sessions([{
        "endpoint_id": home, "runtime": "claude-code", "session_ref": SID,
        "scope_generation": generation, "session_namespace": h.common["SESSION_NAMESPACE"]}])
    return other["session"]["endpoint_id"]


def _wake_and_emit_once(h) -> None:
    from app.claude_wake import recover_claude_relay_wakes

    recover_claude_relay_wakes(h.registry, h.relay)
    assert h.woke.wait(timeout=5)
    assert len(h.transport) == 1 and h.deliveries() == [("pending", 0, A)]
    output = h.natural_prompt()                  # the woken turn: real UserPromptSubmit
    assert output.count("D-payload") == 1
    assert h.deliveries() == [("delivered", 1, A)], "one durable ACK; historical scope kept"
    recover_claude_relay_wakes(h.registry, h.relay)
    assert len(h.transport) == 1


@pytest.mark.parametrize("ordering", ["sent_before_stop", "sent_after_stop"])
def test_stop_in_another_project_uses_the_same_mailbox(harness, ordering) -> None:
    h = harness
    h.cwd[0] = B
    if ordering == "sent_before_stop":
        h.send()
        with pytest.raises(SystemExit) as emitted:
            h.stop.main()                         # the first Stop delivers it
        assert emitted.value.code == 2 and h.deliveries() == [("delivered", 1, A)]
        assert _state(h.registry, A) == "busy" and h.transport == []
        return
    h.run_stop()
    (turn,) = h.turns
    assert turn["register_session"] is False and turn["container_ref"] == B
    assert not [name for name in turn if name.startswith("previous_")]
    assert _state(h.registry, A) == "idle" and _state(h.registry, B) is None
    h.send()
    _wake_and_emit_once(h)


def test_an_unanswered_stop_arms_nothing_and_the_next_turn_delivers(harness) -> None:
    from app.claude_wake import recover_claude_relay_wakes

    h = harness
    h.send()
    h.lose = ["before"]
    h.cwd[0] = B
    h.run_stop()
    assert len(h.turns) == 1 and _state(h.registry, A) == "busy"
    recover_claude_relay_wakes(h.registry, h.relay)
    assert h.transport == [] and h.deliveries() == [("pending", 0, A)]
    assert h.natural_prompt().count("D-payload") == 1
    assert h.deliveries() == [("delivered", 1, A)]


def test_slow_claim_on_a_marked_wake_turn_still_emits_the_payload(harness) -> None:
    """A marked wake turn whose claim answers after 0.75 s still emits the exact payload."""
    h = harness
    h.send()
    h.lose = ["slow"]
    assert h.natural_prompt().count("D-payload") == 1
    assert h.deliveries() == [("delivered", 1, A)]


def test_late_claim_on_a_typed_prompt_keeps_the_short_budget(harness, monkeypatch) -> None:
    h = harness
    monkeypatch.setattr(h.prompt, "read_hook_input", lambda: {
        "session_id": SID, "cwd": ".", "prompt": "an ordinary typed prompt"})
    h.send()
    h.lose = ["slow"]
    assert "D-payload" not in h.natural_prompt()
    assert h.deliveries()[0][:2] == ("claimed", 1), "late answer: committed claim, payload not emitted"


def test_refused_binding_arms_nothing(harness, monkeypatch) -> None:
    h = harness
    monkeypatch.setattr(type(h.relay), "session_view_by_endpoint", lambda *_: None)
    h.cwd[0] = B
    h.run_stop()
    assert _state(h.registry, A) == "busy" and h.transport == []
    assert {status for _, _, status in h.registrations} == {409}


@pytest.mark.parametrize("failures", [1, 2])
def test_stop_retries_a_failed_lookup_once(harness, monkeypatch, failures):
    from app.claude_wake import recover_claude_registration_intents

    h = harness
    original = type(h.relay).session_view_by_endpoint
    failures_left = [failures]

    def lookup(relay, endpoint):
        if failures_left[0] and json.loads(h.registry._intent_path(*_KEY(h)).read_bytes())["idle"]:
            failures_left[0] -= 1
            raise TimeoutError("test lookup unavailable")
        return original(relay, endpoint)

    monkeypatch.setattr(type(h.relay), "session_view_by_endpoint", lookup)
    h.cwd[0] = B
    h.run_stop()

    _busy, first, second = h.registrations
    assert first[0] == second[0]
    assert 0 < second[1] <= first[1] <= 1
    assert (first[2], second[2]) == (503, 204 if failures == 1 else 503)
    intent = h.registry._intent_path(*_KEY(h))
    if failures == 1:
        assert not intent.exists()
        h.send()
        _wake_and_emit_once(h)
    else:
        assert json.loads(intent.read_bytes()) == json.loads(first[0])
        recover_claude_registration_intents(h.registry, h.relay)
        assert _state(h.registry, A) == "busy" and h.transport == []


@pytest.mark.parametrize("path", ["immediate", "periodic"])
@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_generation_change_between_scope_read_and_final_pending_read_never_wakes(
    harness, path, relay_admission_clock, monkeypatch,
) -> None:
    """E moves A -> C -> A (generation g+2) after the worker read g, before the final pending read."""
    import app.claude_wake as wake
    from app.claude_wake import recover_claude_relay_wakes, schedule_claude_relay_wake
    from storage import sqlite_queue

    h = harness
    storage = h.relay._store
    native_time = sqlite_queue.time
    native_writer = storage._begin_relay_immediate

    # Busy, the read and idle are separate writes.
    with relay_admission_clock(storage, expected_admissions=3):
        h.run_stop()
        register_statuses = [status for _, _, status in h.registrations]
        assert (h.turn_statuses, register_statuses) == ([200], [204, 204])
        assert _state(h.registry, A) == "idle"
    assert sqlite_queue.time is native_time
    assert storage._begin_relay_immediate == native_writer
    wake.stop_claude_relay_wake_admission(h.registry)   # keep the send from scheduling its own wake
    h.send()
    wake._closing_registries.discard(h.registry)
    endpoint = h.relay.list_sessions(runtime="claude-code", session_ref=SID, container_ref=A,
                                     include_inactive=True)[0]["endpoint_id"]
    move_statuses, pending_reads = [], []
    pending_candidate = storage.relay_pending_candidate

    def observe_pending_candidate(*args, **kwargs):
        pending_reads.append(sqlite_queue.time is native_time and storage._begin_relay_immediate == native_writer)
        return pending_candidate(*args, **kwargs)

    monkeypatch.setattr(storage, "relay_pending_candidate", observe_pending_candidate)

    class MovesBetweenReads:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def session_view_by_endpoint(self, endpoint_id):
            view = self._inner.session_view_by_endpoint(endpoint_id)
            g = view["scope_generation"]
            for src, dst, gen in ((A, C, g), (C, A, g + 1)):
                assert sqlite_queue.time is native_time
                assert storage._begin_relay_immediate == native_writer
                moved = self._inner.turn(
                    runtime="claude-code", session_ref=SID, session_namespace=h.common["SESSION_NAMESPACE"],
                    container_ref=dst, max_chars=1,
                    previous_container_ref=src, previous_endpoint_id=endpoint,
                    previous_scope_generation=gen,
                )
                move_statuses.append((moved["session"]["endpoint_id"], moved["session"]["scope_generation"]))
            return view

    relay = MovesBetweenReads(h.relay)
    if path == "immediate":
        candidate = h.relay.pending_candidate(runtime="claude-code", session_ref=SID, container_ref=A,
                                              session_namespace=h.common["SESSION_NAMESPACE"])
        pending_reads.clear()
        worker = schedule_claude_relay_wake({
            "recipient": "claude-code:" + SID,
            "deliveries": [{"delivery_id": candidate["delivery_id"], "state": "pending",
                            "recipient_endpoint_id": endpoint, "recipient_runtime": "claude-code",
                            "recipient_session_ref": SID, "recipient_container_ref": A}],
        }, {"container_ref": A}, registry=h.registry, relay_service=relay)
        assert worker is not None
        worker.join(timeout=5)
    else:
        recover_claude_relay_wakes(h.registry, relay)
        wake.drain_claude_relay_wakes(h.registry)
    assert len(move_statuses) == 2
    assert all(moved_endpoint == endpoint for moved_endpoint, _ in move_statuses)
    assert move_statuses[1][1] == move_statuses[0][1] + 1
    assert pending_reads and all(pending_reads)
    assert h.transport == [], "old idle at generation g must not dispatch at g+2"
    assert h.deliveries()[0][:2] == ("pending", 0)


def test_bound_readiness_tracks_scope_generation_in_api_and_dashboard(harness, client, monkeypatch):
    h = harness
    h.cwd[0] = B
    h.run_stop()
    monkeypatch.setattr(client.app.state, "claude_wake_registry", h.registry)
    scope = {"runtime": "claude-code", "session_ref": SID, "container_ref": A}
    endpoint, = h.relay.list_sessions(**scope)
    eid, generation = endpoint["endpoint_id"], endpoint["scope_generation"]

    def readiness():
        api = h.http.get("/relay/sessions", params=scope)
        dashboard = client.get("/dashboard/api/relay/sessions", params=scope)
        assert api.status_code == dashboard.status_code == 200
        return [response["activation"]["availability"] for response in (
            api.json()[0], dashboard.json()["sessions"][0],
        )]

    assert readiness() == ["ready", "ready"]
    for source, target, expected in ((A, C, generation), (C, A, generation + 1)):
        h.relay.turn(**{**scope, "container_ref": target}, session_namespace=h.common["SESSION_NAMESPACE"], max_chars=1,
                     previous_container_ref=source, previous_endpoint_id=eid,
                     previous_scope_generation=expected)
    assert readiness() == ["unknown", "unknown"]


def test_an_unreachable_wake_leaves_another_address_active(harness, monkeypatch):
    from app.claude_wake import drain_claude_relay_wakes
    from app.dependencies import dispatch_relay_wake

    h = harness
    h.run_stop()
    other = _older_address(h)
    monkeypatch.setattr("app.claude_wake.claude_wake_transport", lambda *args: h.transport.append(args) or "unreachable")
    h.send(recipient=h.common["session_mailbox"](SID)[1])
    drain_claude_relay_wakes(h.registry)
    states = {row["endpoint_id"]: row["destination_health"] for project in (A, B) for row in h.relay.list_sessions(
        runtime="claude-code", session_ref=SID, container_ref=project, include_inactive=True)}
    assert states[other] == "active" and len(states) == 2
    assert len(h.transport) == 1 and _state(h.registry, A) == "unreachable"


def test_older_hook_state_without_a_mailbox_learns_it_on_the_next_prompt(harness) -> None:
    h = harness
    path = Path(h.common["SESSIONS_DIR"]) / f"{SID}.json"
    path.write_text(json.dumps({"container_ref": A}), encoding="utf-8")
    h.cwd[0] = B
    h.natural_prompt()
    assert h.common["session_mailbox"](SID)[0] == A
    h.run_stop()
    assert _state(h.registry, A) == "idle" and _state(h.registry, B) is None
    h.send()
    _wake_and_emit_once(h)


def test_work_across_projects_keeps_one_wakeable_mailbox(harness) -> None:
    h = harness
    mailbox = h.common["session_mailbox"](SID)
    for container in (B, C, A, C):
        h.cwd[0] = container
        h.natural_prompt()
        h.run_stop()
        assert h.common["session_mailbox"](SID) == mailbox
    row = _row(h.registry)
    assert (row.state, row.container_ref, row.bound_endpoint_id, row.bound_scope_generation) == ("idle", *mailbox)
    h.send()
    _wake_and_emit_once(h)


def test_credential_loss_close_removes_a_valid_bound_row(harness) -> None:
    h = harness
    h.cwd[0] = B
    h.run_stop()
    assert _row(h.registry).bound_endpoint_id is not None
    admitted, _ = h.common["_captured_wake_admission"](SID, A)
    assert admitted is True
    assert h.common["close_claude_wake"](SID, credential_loss=True) is True
    assert _row(h.registry) is None


@pytest.mark.parametrize("bound", [
    {"bound_endpoint_id": E},                                        # pair split
    {"bound_scope_generation": 1},
    {"bound_endpoint_id": "relay-session-XYZ", "bound_scope_generation": 1},
    {"bound_endpoint_id": E, "bound_scope_generation": -1},
    {"bound_endpoint_id": E, "bound_scope_generation": True},
])
def test_hook_admission_reader_rejects_malformed_bound_rows(tmp_path, monkeypatch, bound) -> None:
    from tests.test_claude_code_integration import _load_claude_hook

    common = _load_claude_hook("common", monkeypatch)
    monkeypatch.setattr(common, "CLAUDE_WAKE_DIR", tmp_path)
    row = {"runtime": "claude-code", "session_ref": SID, "container_ref": B, **CRED, "generation": 1,
           "session_namespace": common.SESSION_NAMESPACE, "expires_at": 1e18, "idle": True, "state": "idle", "delivery_id": None, "attempted_at": None}
    path = tmp_path / "capabilities.json"
    path.write_text(json.dumps({"version": 1, "registrations": [{**row, **bound}]}), encoding="utf-8")
    assert common._captured_wake_admission(SID, B) == (False, None)
    path.write_text(json.dumps({"version": 1, "registrations": [
        {**row, "bound_endpoint_id": E, "bound_scope_generation": 1}]}), encoding="utf-8")
    assert common._captured_wake_admission(SID, B) == (True, None)


def test_a_wake_sent_to_the_inbox_leaves_a_file_that_the_repair_tool_reads(tmp_path: Path) -> None:
    from app.tools.relay_endpoint_repair import _claude_store

    def transport(*_args, frame_id):
        return bool(frame_id)

    transport.accepts_frame_id = True
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    _intent(registry, A, "i1", True)
    assert _register(registry, A, "i1", True) is True
    assert _wake(registry, A, 0, transport) == "transport_accepted"
    assert set(json.loads(registry._canonical.read_text(encoding="utf-8"))) == {"version", "registrations", "frame_ids"}
    _summary, rows = _claude_store(registry._canonical)
    assert [row["state"] for row in rows] == ["wake_inflight"]
