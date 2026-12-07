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


def test_untagged_legacy_frame_stays_fenced_through_any_admission(tmp_path):
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    assert _bind(registry, tmp_path, PAYLOAD, "idle-1")
    sent = []
    assert _attempt(registry, lambda s, t: sent.append(_wake_frame()) or "accepted", ANCHOR).outcome == "accepted"
    random_frame = _hook_frame_id(sent[0]["message"]["content"])
    assert _admit(registry, tmp_path, random_frame, "legacy-admission")
    assert _register(registry, tmp_path, PAYLOAD, "stop")
    assert registry._registrations[KEY].state == "wake_inflight"
    assert registry._registrations[KEY].delivery_id == ANCHOR
    # Legacy rows keep today's ACK-authoritative release.
    assert registry.release_delivery(ANCHOR) is True
    assert registry._registrations[KEY].state == "busy"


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


def test_frame_id_is_rejected_on_idle_or_malformed_registration(tmp_path):
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    for idle, frame in ((True, "a" * 32), (False, "A" * 32), (False, "a" * 31), (False, 7)):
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
    """The woken prompt's own Stop: re-admits its frame busy, then (after an empty pickup) idle."""
    if not live:
        _write_intent(root, {**BUSY, **BOUND, "frame_id": frame_id}, intent_id)
        return None
    assert _admit(registry, root, frame_id, intent_id + "-admit")
    return _bind(registry, root, PAYLOAD, intent_id)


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
    # The Stop's admission is lost too: replay settles the fence to busy but never arms a successor.
    _stop(registry, tmp_path, frame, "lost-stop", live=False)
    registry = ClaudeWakeRegistry(state_dir=tmp_path)
    registry.recover_intents(verify_binding=_verified)
    assert registry._registrations[KEY].state == "busy"
    assert _attempt(registry, transport, SUCCESSOR).reason == "not_eligible"
    assert _bind(registry, tmp_path, PAYLOAD, "next-natural-stop")  # any later Stop
    assert _attempt(registry, transport, SUCCESSOR).outcome == "accepted"


def test_only_the_woken_prompts_own_stop_gets_its_frame(tmp_path, monkeypatch):
    import sys

    spec = importlib.util.spec_from_file_location(
        "ups_frame_state", Path("integrations/claude-code/hooks/user_prompt_submit.py"))
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    common = sys.modules[hook.record_wake_frame.__module__]
    monkeypatch.setattr(common, "SESSIONS_DIR", tmp_path / "sessions")
    # A session lock that can never be acquired (the 100 ms cap expiring) must not drop the record.
    monkeypatch.setattr(common, "_acquire_session_lock", lambda _sid: None)
    assert common.record_wake_frame("s1", "a" * 32, "prompt-1") is True
    assert common.wake_frame_for_prompt("s1", "prompt-1") == "a" * 32
    assert common.wake_frame_for_prompt("s1", "prompt-2") is None
    assert common.wake_frame_for_prompt("s1", None) is None
    assert common.wake_frame_for_prompt("s2", "prompt-1") is None


@pytest.mark.parametrize("case", ["empty", "indeterminate", "raises", "delivery", "stop_hook_active", "untagged"])
def test_woken_stop_holds_busy_through_its_own_pickup(monkeypatch, case):
    """No idle (so no concurrent successor dispatch) until this Stop's own pickup is known empty."""
    import sys

    from tests.test_agent_relay_hooks import DELIVERY

    spec = importlib.util.spec_from_file_location("stop_frame_race", Path("integrations/claude-code/hooks/stop.py"))
    hook = importlib.util.module_from_spec(spec)
    sys.modules["stop_frame_race"] = hook
    spec.loader.exec_module(hook)
    registrations, events = [], []
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": ".", "session_id": "target", "prompt_id": "p1",
        **({"stop_hook_active": True} if case == "stop_hook_active" else {}),
    })
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "wake_frame_for_prompt", lambda *_: None if case == "untagged" else "a" * 32)
    monkeypatch.setattr(hook, "register_claude_wake", lambda *_a, **kw: registrations.append(kw) or True)

    def turn(*_args, **kwargs):
        events.append(("turn", kwargs.get("claude_turn_admission")))
        if case == "raises":
            raise OSError("pickup failed")
        return {"empty": {"deliveries": []}, "delivery": {"deliveries": [DELIVERY]}}.get(case)

    monkeypatch.setattr(hook, "relay_turn", turn)
    monkeypatch.setattr(hook, "_emit_relay", lambda _text: events.append(("emit", None)))
    monkeypatch.setattr(hook, "acknowledge_relay", lambda claimed, **_: events.append(("ack", None)) or claimed)
    try:
        hook.main()
    except SystemExit as stopped:
        assert case == "delivery" and stopped.code == 2
    admit, idle = {"idle": False, "frame_id": "a" * 32}, {"idle": True}
    expected = {
        "empty": [admit, idle], "indeterminate": [admit], "raises": [admit],
        "delivery": [admit], "stop_hook_active": [admit, idle], "untagged": [idle, idle],
    }[case]
    assert registrations == expected
    if case == "delivery":
        assert events == [("turn", None), ("emit", None), ("ack", None)]  # server stamps busy; no idle window
    if case == "stop_hook_active":
        assert events == []
