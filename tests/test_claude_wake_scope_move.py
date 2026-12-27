"""A Claude session that moves containers stays wakeable through its moved endpoint."""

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
    row = registry._registrations.get(("claude-code", SID, container))
    return row.state if row else None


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
    h.cwd, h.capability, h.transport, h.turns = [A], [True], [], []
    h.turn_statuses = []
    h.registrations = []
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
        data = response.json() if response.content else None
        if path == "/relay/turn" and isinstance(data, dict) and not h.capability[0]:
            data.pop("claude_wake_binding", None)  # an old listener
        return data

    class Opener:
        def open(self, request, timeout):
            path = request.full_url.removeprefix(commons[0]["PALLIUM_BASE_URL"])
            response = http.post(path, content=request.data, headers={"Content-Type": "application/json"})
            if path == "/internal/claude-wake/register":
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
        assert commons[0]["register_claude_wake"](SID, A, idle=False) is True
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


def _saved_move(h, destination=B) -> None:
    """The A -> destination move that earlier hooks saved before asking for it."""
    path = Path(h.common["SESSIONS_DIR"]) / f"{SID}.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    state["relay_turn_intent"] = {
        "runtime": "claude-code", "source_container_ref": A, "destination_container_ref": destination,
        "endpoint_id": state["last_confirmed_endpoint_id"],
        "scope_generation": state["last_confirmed_scope_generation"],
    }
    path.write_text(json.dumps(state), encoding="utf-8")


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


@pytest.mark.parametrize("lost", [None, "before", "after"])
@pytest.mark.parametrize("ordering", ["sent_before_stop", "sent_after_stop"])
def test_move_time_stop_arms_bound_idle_and_wake_delivers_once(harness, ordering, lost) -> None:
    h = harness
    if ordering == "sent_before_stop":
        h.send()                                  # busy in A: not eligible yet
    h.lose = [lost]
    _saved_move(h)
    h.cwd[0] = B
    h.run_stop()
    assert len(h.turns) == (2 if lost else 1), "one frozen request plus at most one exact retry"
    assert all(t["max_chars"] == 1 and "max_messages" not in t for t in h.turns)
    assert all(t == h.turns[0] for t in h.turns)
    assert _state(h.registry) == "idle"
    if ordering == "sent_before_stop":
        assert h.deliveries() == [("pending", 0, A)], "metadata-only move must not claim D"
        _wake_and_emit_once(h)
        return
    h.send(B)
    assert h.woke.wait(timeout=5)
    assert len(h.transport) == 1 and h.deliveries() == [("pending", 0, B)]
    assert h.natural_prompt().count("D-payload") == 1
    assert h.deliveries() == [("delivered", 1, B)]


def test_both_move_responses_lost_arms_nothing_and_natural_turn_delivers(harness) -> None:
    from app.claude_wake import recover_claude_relay_wakes

    h = harness
    h.send()
    h.lose = ["after", "after"]
    _saved_move(h)
    h.cwd[0] = B
    h.run_stop()
    assert len(h.turns) == 2 and h.turns[0] == h.turns[1]
    assert _state(h.registry) is None and _state(h.registry, A) == "busy"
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


def test_slow_move_answer_still_arms_bound_idle(harness) -> None:
    """A moving Stop whose metadata-only move answers after 0.75 s still arms bound idle."""
    h = harness
    h.send()
    h.lose = ["slow"]
    _saved_move(h)
    h.cwd[0] = B
    h.run_stop()
    assert len(h.turns) == 1 and _state(h.registry) == "idle"
    _wake_and_emit_once(h)


def test_stop_finishes_a_saved_move_to_a_third_project(harness) -> None:
    h = harness
    h.send()
    _saved_move(h, C)
    h.cwd[0] = B
    h.run_stop()
    assert [t["container_ref"] for t in h.turns] == [C], "one exact leg, whatever project the session works in"
    assert _state(h.registry) is None and h.registry._registrations[("claude-code", SID, C)].state == "idle"
    _wake_and_emit_once(h)


def test_working_where_another_address_lives_still_wakes_the_mailbox(harness) -> None:
    h = harness
    home, = h.relay.list_sessions(runtime="claude-code", session_ref=SID, container_ref=A)
    h.relay.turn(runtime="claude-code", session_ref=SID, container_ref=B)  # F already holds B
    h.cwd[0] = B
    h.run_stop()
    assert [t["container_ref"] for t in h.turns] == [A]
    assert _state(h.registry, A) == "idle" and _state(h.registry) is None
    h.send(recipient=home["endpoint_id"])
    _wake_and_emit_once(h)


def test_refused_binding_arms_nothing_and_claims_nothing(harness, monkeypatch) -> None:
    h = harness
    h.send()
    monkeypatch.setattr(type(h.relay), "session_view_by_endpoint", lambda *_: None)
    _saved_move(h)
    h.cwd[0] = B
    h.run_stop()
    assert len(h.turns) == 1 and h.deliveries() == [("pending", 0, A)] and h.transport == []
    assert _state(h.registry) is None
    assert [status for _, _, status in h.registrations] == [409]


@pytest.mark.parametrize("failures", [1, 2])
def test_bound_stop_retries_transient_lookup_once_without_replaying_idle(harness, monkeypatch, failures):
    from app.claude_wake import recover_claude_registration_intents

    h = harness
    delivery = h.send()
    original = type(h.relay).session_view_by_endpoint
    observations = []
    intent = h.registry._intent_path("claude-code", SID, B)

    def lookup(relay, endpoint):
        if len(h.registrations) == 1 and not observations:
            observations.append((
                json.loads(intent.read_bytes()), _state(h.registry), h.acks[:], h.transport[:],
                relay.pending_candidate(runtime="claude-code", session_ref=SID, container_ref=B),
            ))
        if failures_left[0]:
            failures_left[0] -= 1
            raise TimeoutError("test lookup unavailable")
        return original(relay, endpoint)

    failures_left = [failures]
    monkeypatch.setattr(type(h.relay), "session_view_by_endpoint", lookup)
    _saved_move(h)
    h.cwd[0] = B
    h.run_stop()

    first, second = h.registrations
    assert first[0] == second[0]
    assert 0 < second[1] <= first[1] <= 1
    assert (first[2], second[2]) == (503, 204 if failures == 1 else 503)
    retained, state, acks, wakes, pending = observations[0]
    assert (retained, state, acks, wakes) == (json.loads(first[0]), None, [], [])
    assert (pending["delivery_id"], pending["state"]) == (delivery, "pending")
    if failures == 1:
        assert not intent.exists()
        _wake_and_emit_once(h)
        assert h.acks == [(delivery, 200)]
    else:
        assert json.loads(intent.read_bytes()) == json.loads(first[0])
        assert _state(h.registry) is None
        recover_claude_registration_intents(h.registry, h.relay)
        assert _state(h.registry) == "busy"
        assert h.deliveries() == [("pending", 0, A)] and h.transport == []


def test_old_listener_runs_the_whole_legacy_stop_path(harness) -> None:
    h = harness
    h.capability[0] = False
    h.send()
    _saved_move(h)
    h.cwd[0] = B
    with pytest.raises(SystemExit) as emitted:
        h.stop.main()
    assert emitted.value.code == 2
    # Base behavior: legacy idle, claiming pickup, busy before emit, one ACK.
    assert h.deliveries() == [("delivered", 1, A)] and h.transport == []
    assert h.registry._registrations[("claude-code", SID, B)].bound_endpoint_id is None
    assert _state(h.registry) == "busy"


@pytest.mark.parametrize("path", ["immediate", "periodic"])
@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_generation_change_between_scope_read_and_final_pending_read_never_wakes(
    harness, path, relay_admission_clock, monkeypatch,
) -> None:
    """E moves B -> C -> B (generation g+2) after the worker read g, before the final pending read."""
    import app.claude_wake as wake
    from app.claude_wake import recover_claude_relay_wakes, schedule_claude_relay_wake
    from storage import sqlite_queue

    h = harness
    storage = h.relay._store
    native_time = sqlite_queue.time
    native_writer = storage._begin_relay_immediate

    _saved_move(h)
    h.cwd[0] = B
    # The metadata-only move and registration's mark_active are separate writes.
    with relay_admission_clock(storage, expected_admissions=2):
        h.run_stop()
        register_statuses = [status for _, _, status in h.registrations]
        assert (h.turn_statuses, register_statuses) == ([200], [204])
        assert _state(h.registry) == "idle"
    assert sqlite_queue.time is native_time
    assert storage._begin_relay_immediate == native_writer
    wake.stop_claude_relay_wake_admission(h.registry)   # keep the send from scheduling its own wake
    h.send(B)
    wake._closing_registries.discard(h.registry)
    endpoint = h.relay.list_sessions(runtime="claude-code", session_ref=SID, container_ref=B,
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
            for src, dst, gen in ((B, C, g), (C, B, g + 1)):
                assert sqlite_queue.time is native_time
                assert storage._begin_relay_immediate == native_writer
                moved = self._inner.turn(
                    runtime="claude-code", session_ref=SID, container_ref=dst, max_chars=1,
                    previous_container_ref=src, previous_endpoint_id=endpoint,
                    previous_scope_generation=gen,
                )
                move_statuses.append((moved["session"]["endpoint_id"], moved["session"]["scope_generation"]))
            return view

    relay = MovesBetweenReads(h.relay)
    if path == "immediate":
        candidate = h.relay.pending_candidate(runtime="claude-code", session_ref=SID, container_ref=B)
        pending_reads.clear()
        worker = schedule_claude_relay_wake({
            "recipient": "claude-code:" + SID,
            "deliveries": [{"delivery_id": candidate["delivery_id"], "state": "pending",
                            "recipient_endpoint_id": endpoint, "recipient_runtime": "claude-code",
                            "recipient_session_ref": SID, "recipient_container_ref": B}],
        }, {"container_ref": B}, registry=h.registry, relay_service=relay)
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
    _saved_move(h)
    h.cwd[0] = B
    h.run_stop()
    monkeypatch.setattr(client.app.state, "claude_wake_registry", h.registry)
    scope = {"runtime": "claude-code", "session_ref": SID, "container_ref": B}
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
    for source, target, expected in ((B, C, generation), (C, B, generation + 1)):
        h.relay.turn(**{**scope, "container_ref": target}, max_chars=1,
                     previous_container_ref=source, previous_endpoint_id=eid,
                     previous_scope_generation=expected)
    assert readiness() == ["unknown", "unknown"]


def test_retargeted_unreachable_wake_leaves_old_scope_endpoint_active(harness, monkeypatch):
    from app.claude_wake import drain_claude_relay_wakes
    from app.dependencies import dispatch_relay_wake

    h = harness
    h.send()
    _saved_move(h)
    h.cwd[0] = B
    h.run_stop()
    endpoint = h.relay.list_sessions(runtime="claude-code", session_ref=SID, container_ref=B)[0]["endpoint_id"]
    h.relay.turn(runtime="claude-code", session_ref=SID, container_ref=A, max_chars=1)
    candidate = h.relay.pending_candidate(runtime="claude-code", session_ref=SID, container_ref=B)
    monkeypatch.setattr("app.claude_wake.claude_wake_transport", lambda *args: h.transport.append(args) or "unreachable")
    dispatch_relay_wake(
        {"deliveries": [{**candidate, "recipient_endpoint_id": endpoint, "recipient_runtime": "claude-code",
                         "recipient_session_ref": SID, "recipient_container_ref": A}]},
        {"container_ref": A}, relay_service=h.relay, registry=h.registry, codex_registry=None,
    )
    drain_claude_relay_wakes(h.registry)
    old_scope, = h.relay.list_sessions(runtime="claude-code", session_ref=SID, container_ref=A)
    assert old_scope["endpoint_id"] != endpoint and old_scope["destination_health"] == "active"
    assert len(h.transport) == 1 and _state(h.registry) == "unreachable"


def test_legacy_pin_is_the_mailbox(harness) -> None:
    h = harness
    path = Path(h.common["SESSIONS_DIR"]) / f"{SID}.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    for key in ("last_confirmed_container_ref", "last_confirmed_endpoint_id", "last_confirmed_scope_generation"):
        state.pop(key, None)
    state["container_ref"] = A                   # older hook state: pin only
    path.write_text(json.dumps(state), encoding="utf-8")
    h.cwd[0] = B
    h.run_stop()
    assert [t["container_ref"] for t in h.turns] == [A]
    assert _state(h.registry, A) == "idle" and _state(h.registry) is None
    h.send()
    _wake_and_emit_once(h)


def test_return_trip_refreshes_binding_and_wake_delivers_once(harness) -> None:
    """Bound at B/g, then ordinary turns work in C and B again: the address and binding stay."""
    h = harness
    _saved_move(h)
    h.cwd[0] = B
    h.run_stop()                                   # move-time Stop binds E at B/g
    g = h.registry._registrations[("claude-code", SID, B)].bound_scope_generation
    for container in (C, B):                       # the mailbox stays in B
        h.cwd[0] = container
        h.natural_prompt()
        h.run_stop()
    row = h.registry._registrations[("claude-code", SID, B)]
    assert (row.state, row.bound_scope_generation) == ("idle", g)
    h.send(B)
    assert h.woke.wait(timeout=5)
    assert len(h.transport) == 1
    assert h.natural_prompt().count("D-payload") == 1
    assert h.deliveries() == [("delivered", 1, B)]


def test_credential_loss_close_removes_a_valid_bound_row(harness) -> None:
    h = harness
    _saved_move(h)
    h.cwd[0] = B
    h.run_stop()                                   # bound idle row at B
    assert h.registry._registrations[("claude-code", SID, B)].bound_endpoint_id is not None
    admitted, _ = h.common["_captured_wake_admission"](SID, B)
    assert admitted is True
    assert h.common["close_claude_wake"](SID, B, credential_loss=True) is True
    assert ("claude-code", SID, B) not in h.registry._registrations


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
           "expires_at": 1e18, "idle": True, "state": "idle", "delivery_id": None, "attempted_at": None}
    path = tmp_path / "capabilities.json"
    path.write_text(json.dumps({"version": 1, "registrations": [{**row, **bound}]}), encoding="utf-8")
    assert common._captured_wake_admission(SID, B) == (False, None)
    path.write_text(json.dumps({"version": 1, "registrations": [
        {**row, "bound_endpoint_id": E, "bound_scope_generation": 1}]}), encoding="utf-8")
    assert common._captured_wake_admission(SID, B) == (True, None)
