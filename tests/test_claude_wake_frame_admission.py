"""A tagged wake frame settles its reservation only on exact native admission, then a later Stop."""
from __future__ import annotations

import importlib.util
import json

import pytest
from pathlib import Path

from app.claude_wake_transport import _wake_frame
from core.claude_wake import ClaudeWakeRegistry
from core.relay_activation import ActivationAttemptResult
from tests.test_claude_wake_durability import ENDPOINT_ID, PAYLOAD, _register, _write_intent

ANCHOR = "relay-delivery-" + "c" * 32
SUCCESSOR = "relay-delivery-" + "d" * 32
KEY = (PAYLOAD["runtime"], PAYLOAD["session_ref"], PAYLOAD["container_ref"])
BUSY = {**PAYLOAD, "idle": False}
GENERATION = 3
BOUND = {"bound_endpoint_id": ENDPOINT_ID, "bound_scope_generation": GENERATION}


def _verified(**_binding):
    return True


def _bind(registry, root, payload, intent_id, binding=BOUND):
    """Bound registration through the real intent path (the hook's confirmed binding)."""
    _write_intent(root, {**payload, **binding}, intent_id)
    return registry.register(**payload, **binding, intent_id=intent_id, verify_binding=_verified)


@pytest.fixture
def tags_on(monkeypatch):
    """Stage 2 (tag writing); stage 1 ships with tags off as the rollback floor."""
    import core.claude_wake as wake

    monkeypatch.setattr(wake, "_WRITE_FRAME_TAGS", True)


class TaggedTransport:
    accepts_frame_id = True

    def __init__(self):
        self.frames = []

    def __call__(self, _socket, _token, *, frame_id=None):
        self.frames.append(_wake_frame(frame_id)["message"]["content"])
        return "accepted"


def _hook_frame_id(content: str) -> str:
    spec = importlib.util.spec_from_file_location(
        "ups_under_test", Path("integrations/claude-code/hooks/user_prompt_submit.py"))
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    return hook._WAKE_NOTICE_RE.fullmatch(content).group(1)


def _attempt(registry, transport, delivery_id):
    return registry.attempt(**{k: PAYLOAD[k] for k in ("runtime", "session_ref", "container_ref")},
                            transport=transport, delivery_id=delivery_id, recipient_endpoint_id=ENDPOINT_ID,
                            recipient_scope_generation=GENERATION)


def _admit(registry, root, frame_id, intent_id, binding=BOUND, payload=BUSY):
    _write_intent(root, {**payload, **binding, "frame_id": frame_id}, intent_id)
    return registry.register(**payload, **binding, frame_id=frame_id, intent_id=intent_id, verify_binding=_verified)


def test_exact_admission_then_stop_enables_successor_and_survives_restart(tmp_path, tags_on):
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    assert _bind(registry, tmp_path, PAYLOAD, "idle-1")
    transport = TaggedTransport()
    assert _attempt(registry, transport, ANCHOR).outcome == "accepted"
    frame = _hook_frame_id(transport.frames[0])
    assert frame == registry._registrations[KEY].frame_id  # persisted before the write
    canonical = json.loads(registry._canonical.read_text(encoding="utf-8"))
    assert canonical["frame_ids"] == {ANCHOR: {"frame_id": frame, "socket_path": PAYLOAD["socket_path"],
                                               "endpoint_id": ENDPOINT_ID, "scope_generation": GENERATION}}
    assert all("frame_id" not in row for row in canonical["registrations"])  # rows keep the legacy shape

    # Ordinary-pickup ACK, an unrelated Stop and a wrong frame keep the fence; so does a restart.
    assert registry.release_delivery(ANCHOR) is False
    assert _register(registry, tmp_path, PAYLOAD, "unrelated-stop")
    assert _admit(registry, tmp_path, "f" * 32, "wrong-frame")
    # The right frame from another host socket, an unbound hook, or a new endpoint or
    # scope generation for the same session never settles the original authority.
    assert _admit(registry, tmp_path, frame, "other-host", payload={**BUSY, "socket_path": "/other/claude.sock"})
    _register(registry, tmp_path, BUSY, "same-host-busy")
    assert _admit(registry, tmp_path, frame, "unbound", binding={})
    assert _admit(registry, tmp_path, frame, "new-generation", binding={**BOUND, "bound_scope_generation": GENERATION + 1})
    assert _admit(registry, tmp_path, frame, "new-endpoint", binding={**BOUND, "bound_endpoint_id": "relay-session-" + "9" * 32})
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    assert registry._registrations[KEY].state == "wake_inflight"
    assert registry._registrations[KEY].delivery_id == ANCHOR

    # Exact admission (after restart) settles to busy: no successor before a Stop.
    assert _admit(registry, tmp_path, frame, "admitted")
    current = registry._registrations[KEY]
    assert (current.state, current.idle, current.delivery_id) == ("busy", False, None)
    assert _attempt(registry, transport, SUCCESSOR).reason == "not_eligible"
    restarted = ClaudeWakeRegistry(state_dir=tmp_path)._registrations[KEY]
    assert (restarted.state, restarted.frame_id) == ("busy", None)
    assert "frame_id" not in registry._canonical.read_text(encoding="utf-8")  # untagged rows keep the old format

    # The admitted turn's Stop enables exactly one successor with a fresh frame.
    assert _bind(registry, tmp_path, PAYLOAD, "admitted-stop")
    assert _attempt(registry, transport, SUCCESSOR).outcome == "accepted"
    assert len(transport.frames) == 2 and _hook_frame_id(transport.frames[1]) != frame


def _legacy_anchor(tmp_path):
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    assert _bind(registry, tmp_path, PAYLOAD, "idle-1")
    sent = []
    assert _attempt(registry, lambda s, t: sent.append(_wake_frame()) or "accepted", ANCHOR).outcome == "accepted"
    assert registry._registrations[KEY].frame_id is None
    return registry


def test_untagged_legacy_frame_stays_fenced_through_stop_and_replay(tmp_path):
    registry = _legacy_anchor(tmp_path)
    assert _register(registry, tmp_path, PAYLOAD, "stop")  # a Stop alone is not a new native turn
    _write_intent(tmp_path, BUSY, "replayed-busy")
    registry.recover_intents()  # a replayed busy intent is not live evidence
    restarted = ClaudeWakeRegistry(state_dir=tmp_path)
    restarted.recover_intents()
    assert (restarted._registrations[KEY].state, restarted._registrations[KEY].delivery_id) == ("wake_inflight", ANCHOR)
    # Legacy rows keep today's ACK-authoritative release.
    assert restarted.release_delivery(ANCHOR) is True
    assert restarted._registrations[KEY].state == "busy"


def test_untagged_legacy_anchor_with_an_expired_delivery_recovers_on_the_next_native_turn(tmp_path):
    """No ACK will ever come for an expired delivery: the session's next live prompt settles it."""
    registry = _legacy_anchor(tmp_path)
    assert _register(registry, tmp_path, BUSY, "next-prompt")
    assert (registry._registrations[KEY].state, registry._registrations[KEY].delivery_id) == ("busy", None)
    assert _attempt(registry, TaggedTransport(), SUCCESSOR).reason == "not_eligible"  # busy until its Stop
    assert _bind(registry, tmp_path, PAYLOAD, "its-stop")
    restarted = ClaudeWakeRegistry(state_dir=tmp_path)
    assert restarted._registrations[KEY].state == "idle"
    assert _attempt(restarted, TaggedTransport(), SUCCESSOR).outcome == "accepted"


def test_loader_refuses_a_frame_for_a_delivery_that_is_not_in_flight(tmp_path):
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    assert _bind(registry, tmp_path, PAYLOAD, "idle-1")
    raw = json.loads(registry._canonical.read_text(encoding="utf-8"))
    raw["frame_ids"] = {ANCHOR: "a" * 32}
    registry._canonical.write_text(json.dumps(raw), encoding="utf-8")
    assert ClaudeWakeRegistry(state_dir=tmp_path)._rehydration_refused is True


@pytest.mark.parametrize("raw, state", [
    (ActivationAttemptResult("deferred", "pre_frame_failure", native_retry_safe=True), "idle"),
    ("unreachable", "unreachable"),
])
def test_safe_reset_clears_the_frame_and_survives_restart(tmp_path, tags_on, raw, state):
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    assert _bind(registry, tmp_path, PAYLOAD, "idle-1")

    class Resetting(TaggedTransport):
        def __call__(self, _socket, _token, *, frame_id):
            self.frames.append(frame_id)
            return raw

    _attempt(registry, Resetting(), ANCHOR)
    current = registry._registrations[KEY]
    assert (current.state, current.frame_id, current.delivery_id) == (state, None, None)
    assert "frame_ids" not in json.loads(registry._canonical.read_text(encoding="utf-8"))
    restarted = ClaudeWakeRegistry(state_dir=tmp_path)
    assert restarted._rehydration_refused is False and restarted._registrations[KEY].state == state


def test_malformed_frame_id_is_rejected(tmp_path):
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    for idle, frame in ((True, "A" * 32), (False, "A" * 32), (False, "a" * 31), (False, 7)):
        with pytest.raises(ValueError):
            registry.register(**{**PAYLOAD, "idle": idle}, frame_id=frame, intent_id="x")


def test_rollback_floor_never_creates_tags_but_keeps_loaded_fences(tmp_path, monkeypatch):
    import core.claude_wake as wake

    monkeypatch.setattr(wake, "_WRITE_FRAME_TAGS", False)  # stage 1, the rollback floor
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    assert _bind(registry, tmp_path, PAYLOAD, "idle-1")
    transport = TaggedTransport.__new__(TaggedTransport)
    transport.frames = []
    sent = []
    floor_transport = lambda s, t: sent.append(t) or "accepted"  # noqa: E731
    floor_transport.accepts_frame_id = True
    assert _attempt(registry, floor_transport, ANCHOR).outcome == "accepted"
    assert registry._registrations[KEY].frame_id is None and sent  # stage 1 writes untagged
    assert "frame_ids" not in json.loads(registry._canonical.read_text(encoding="utf-8"))

    # A tag written by a later stage is still enforced by this floor after rollback.
    raw = json.loads(registry._canonical.read_text(encoding="utf-8"))
    raw["frame_ids"] = {ANCHOR: {"frame_id": "e" * 32, "socket_path": PAYLOAD["socket_path"],
                                 "endpoint_id": ENDPOINT_ID, "scope_generation": GENERATION}}
    registry._canonical.write_text(json.dumps(raw), encoding="utf-8")
    floor = ClaudeWakeRegistry(state_dir=tmp_path)
    assert floor.release_delivery(ANCHOR) is False
    assert _register(floor, tmp_path, PAYLOAD, "stop")
    assert floor._registrations[KEY].state == "wake_inflight"
    assert _admit(floor, tmp_path, "e" * 32, "admitted")
    assert floor._registrations[KEY].state == "busy"


def test_unbound_attempt_stays_untagged_legacy(tmp_path, tags_on):
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    assert _register(registry, tmp_path, PAYLOAD, "idle-unbound")
    transport = TaggedTransport()
    result = registry.attempt(**{k: PAYLOAD[k] for k in ("runtime", "session_ref", "container_ref")},
                              transport=transport, delivery_id=ANCHOR, recipient_endpoint_id=ENDPOINT_ID)
    assert result.outcome == "accepted"
    assert registry._registrations[KEY].frame_id is None  # no provable authority: legacy fence


def _stop(registry, root, frame_id, intent_id, *, live=True):
    """The woken prompt's own Stop: bound idle carrying its frame (or only its published intent)."""
    _write_intent(root, {**PAYLOAD, **BOUND, "frame_id": frame_id}, intent_id)
    if live:
        return registry.register(**PAYLOAD, **BOUND, frame_id=frame_id, intent_id=intent_id, verify_binding=_verified)
    return None


@pytest.mark.parametrize("ordering", ["reconcile-first", "stop-overwrites"])
def test_lost_admission_is_recovered_by_the_woken_prompts_stop(tmp_path, tags_on, ordering):
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    assert _bind(registry, tmp_path, PAYLOAD, "idle-1")
    transport = TaggedTransport()
    _attempt(registry, transport, ANCHOR)
    frame = _hook_frame_id(transport.frames[0])
    # The marked admission's intent is published but its HTTP request never applies.
    _write_intent(tmp_path, {**BUSY, **BOUND, "frame_id": frame}, "lost-admission")
    if ordering == "reconcile-first":
        registry.recover_intents(verify_binding=_verified)
        assert registry._registrations[KEY].state == "busy"
    # Otherwise the Stop's intent replaces the admission intent before any reconcile.
    assert _stop(registry, tmp_path, frame, "woken-stop")
    assert registry._registrations[KEY].state == "idle"
    restarted = ClaudeWakeRegistry(state_dir=tmp_path)
    assert restarted._registrations[KEY].state == "idle"
    assert _attempt(restarted, transport, SUCCESSOR).outcome == "accepted" and len(transport.frames) == 2


def test_replayed_stop_frame_is_not_live_evidence_and_wrong_frames_keep_the_fence(tmp_path, tags_on):
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    assert _bind(registry, tmp_path, PAYLOAD, "idle-1")
    transport = TaggedTransport()
    _attempt(registry, transport, ANCHOR)
    frame = _hook_frame_id(transport.frames[0])
    assert _stop(registry, tmp_path, "f" * 32, "wrong-stop")
    assert registry._registrations[KEY].state == "wake_inflight"
    # The Stop's request is lost too: replay settles the fence to busy but never arms a successor.
    _stop(registry, tmp_path, frame, "lost-stop", live=False)
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    registry.recover_intents(verify_binding=_verified)
    assert registry._registrations[KEY].state == "busy"
    assert _attempt(registry, transport, SUCCESSOR).reason == "not_eligible"
    assert _bind(registry, tmp_path, PAYLOAD, "next-natural-stop")  # any later Stop
    assert _attempt(registry, transport, SUCCESSOR).outcome == "accepted"


@pytest.mark.parametrize("pickup", ["empty", "refused", "malformed", "boolean_count", "continuation"])
def test_stop_recovers_exact_admission_before_pickup(client, tmp_path, monkeypatch, tags_on, pickup):
    import sys

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.dependencies import build_router
    from tests.test_claude_code_integration import _load_claude_hook

    storage = client.app.state.pallium_service._storage
    assert Path(storage._engine.url.database).resolve() == tmp_path / "test.db"
    assert Path(storage._relay_engine.url.database).resolve() == tmp_path / "test-relay.db"
    root = tmp_path / "claude-wake"
    registry = ClaudeWakeRegistry(state_dir=root)
    app = FastAPI()
    app.include_router(build_router(
        client.app.state.pallium_service, relay_storage=storage, claude_wake_registry=registry,
    ))
    stop = _load_claude_hook("stop", monkeypatch)
    common = sys.modules["common"]
    identity = dict(zip(("runtime", "session_ref", "container_ref"), KEY, strict=True))
    prompt = "00000000-0000-4000-8000-000000000001"
    other_prompt = "00000000-0000-4000-8000-000000000002"
    transport = TaggedTransport()
    attempts, registrations = [], []

    with TestClient(app, client=("127.0.0.1", 50000)) as http:
        response = http.post("/relay/turn", json=identity)
        assert response.status_code == 200
        session = response.json()["session"]
        binding = {
            "bound_endpoint_id": session["endpoint_id"],
            "bound_scope_generation": session["scope_generation"],
        }
        cfg = {**PAYLOAD, **binding}
        assert _bind(registry, root, PAYLOAD, "bootstrap", binding)
        assert registry.attempt(
            **identity, transport=transport, delivery_id=ANCHOR,
            recipient_endpoint_id=session["endpoint_id"],
            recipient_scope_generation=session["scope_generation"],
        ).outcome == "accepted"
        frame = registry._registrations[KEY].frame_id
        assert isinstance(frame, str)
        stale = {**cfg, "intent_id": "earlier-idle"}
        assert common._write_wake_intent(stale)
        monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", PAYLOAD["socket_path"])
        monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", PAYLOAD["token"])
        monkeypatch.setattr(common, "_confirmed_wake_binding", lambda *_: (
            session["endpoint_id"], session["scope_generation"],
        ))

        def registration(payload, *, bound):
            registrations.append(dict(payload))
            if len(registrations) == 1:
                return False  # Lost before the route. The exact intent remains on disk.
            return http.post("/internal/claude-wake/register", json=payload).status_code == 204

        monkeypatch.setattr(common, "_post_claude_wake_registration", registration)
        assert not common.register_claude_wake(*KEY[1:], frame_id=frame, prompt_id=prompt)
        assert not common.register_claude_wake(*KEY[1:], idle=True)
        assert not common.recover_claude_wake_admission(*KEY[1:], other_prompt)
        assert not common.recover_claude_wake_admission(KEY[1], "git:example/other", prompt)
        with monkeypatch.context() as wrong_host:
            wrong_host.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "/different")
            assert not common.recover_claude_wake_admission(*KEY[1:], prompt)
        assert len(registrations) == 1
        assert http.post("/internal/claude-wake/register", json=stale).status_code == 409
        assert registry.release_delivery(ANCHOR) is False
        monkeypatch.setattr(stop, "read_hook_input", lambda: {
            "session_id": KEY[1], "cwd": str(tmp_path), "prompt_id": prompt,
            "stop_hook_active": pickup == "continuation",
        })
        monkeypatch.setattr(stop, "resolve_container_ref", lambda *_: KEY[2])
        monkeypatch.setattr(stop, "derive_actor_ref", lambda *_: "fixture")
        monkeypatch.setattr(stop, "claude_scope_move_pending", lambda *_: False)

        def contested_pickup(*_args, **_kwargs):
            late = http.post("/internal/claude-wake/register", json=stale)
            registry.recover_intents(verify_binding=_verified)
            result = registry.attempt(
                **identity, transport=transport, delivery_id=SUCCESSOR,
                recipient_endpoint_id=session["endpoint_id"],
                recipient_scope_generation=session["scope_generation"],
            )
            attempts.append((late.status_code, result.outcome, result.reason))
            if pickup == "refused":
                return None
            if pickup == "malformed":
                return {"deliveries": "invalid"}
            if pickup == "boolean_count":
                return {"deliveries": [], "has_more": False, "remaining_count": False}
            return http.post("/relay/turn", json={**identity, "claude_turn_admission": "none"}).json()

        monkeypatch.setattr(stop, "relay_turn", contested_pickup)
        stop.main()
        assert registrations[:2] == [registrations[0]] * 2
        assert attempts == ([] if pickup == "continuation" else [(409, "deferred", "not_eligible")])
        assert len(transport.frames) == 1
        if pickup in {"refused", "malformed", "boolean_count"}:
            assert [item["idle"] for item in registrations] == [False, False]
            assert registry._registrations[KEY].state == "busy"
        else:
            assert [item["idle"] for item in registrations] == [False, False, True]
            assert registry._registrations[KEY].state == "idle"
