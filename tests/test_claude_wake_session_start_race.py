"""SessionStart idle vs. the first prompt, Stop cleanup, and confirmed-reply arming.

Real hooks in-process, real registration POSTs, real registry and SQLite Relay; only the
native wake transport is stubbed.
"""

from __future__ import annotations

import threading
import uuid

import pytest

from app.claude_wake import recover_claude_relay_wakes
from tests.test_claude_wake_scope_move import A, B, SID, _state, harness  # noqa: F401  (fixture)

P1, P2 = str(uuid.uuid4()), str(uuid.uuid4())


def _session_start(h, monkeypatch, tmp_path, source):
    from tests.test_claude_code_integration import _load_claude_hook

    ss = _load_claude_hook("session_start", monkeypatch)
    common = ss.relay_turn.__globals__
    monkeypatch.setitem(common, "_build_opener", h.common["_build_opener"])
    monkeypatch.setitem(common, "relay_request", h.common["relay_request"])
    monkeypatch.setattr(ss, "relay_request", h.common["relay_request"])
    monkeypatch.setattr(ss, "resolve_container_ref", lambda *_: h.cwd[0])
    monkeypatch.setattr(ss, "derive_actor_ref", lambda *_: "local")
    monkeypatch.setattr(ss, "_fetch_orientation", lambda *_: [])
    monkeypatch.setattr(ss, "read_hook_input", lambda: {"session_id": SID, "cwd": str(tmp_path), "source": source})
    return ss


def _run(fn):
    try:
        fn()
    except SystemExit:
        pass


def _start(h, monkeypatch, tmp_path, source):
    _run(_session_start(h, monkeypatch, tmp_path, source).main)


def _prompt(h, monkeypatch, prompt_id=None):
    monkeypatch.setattr(h.prompt, "read_hook_input", lambda: {
        "session_id": SID, "cwd": ".", "prompt": "an ordinary typed prompt", "prompt_id": prompt_id})


def _stop(h, monkeypatch, tmp_path, prompt_id=None):
    monkeypatch.setattr(h.stop, "read_hook_input", lambda: {
        "session_id": SID, "cwd": str(tmp_path), "transcript_path": "", "prompt_id": prompt_id})
    h.run_stop()


def _mark(h):
    return h.prompt.relay_turn.__globals__["_prompt_mark_path"](SID)


def _settle(h):
    h.woke.wait(timeout=1)
    recover_claude_relay_wakes(h.registry, h.relay)
    h.woke.wait(timeout=1)


@pytest.mark.parametrize("source", ["startup", "resume", "clear"])
def test_prompt_held_after_its_mark_gets_no_wake_and_its_delivery_once(harness, monkeypatch, tmp_path, source):
    """SessionStart's idle is applied with no mark; the first prompt publishes its mark and
    a real barrier holds it before its busy intent. No transport; the delivery stays pending
    and the released prompt takes it exactly once, with no resend."""
    h = harness
    _start(h, monkeypatch, tmp_path, source)
    assert _state(h.registry, A) == "idle"
    _prompt(h, monkeypatch, P1)
    common = h.prompt.relay_turn.__globals__
    real_lock = common["_acquire_file_lock"]
    reached, release = threading.Event(), threading.Event()

    def held(path, timeout):
        # The intent lock is taken after the mark is published.
        if path.suffix == ".lock" and _mark(h).exists() and not reached.is_set():
            reached.set()
            assert release.wait(10)
        return real_lock(path, max(timeout, 0.5))
    monkeypatch.setitem(common, "_acquire_file_lock", held)
    worker = threading.Thread(target=lambda: _run(h.prompt.main), daemon=True)
    worker.start()
    try:
        assert reached.wait(10)
        h.send()
        _settle(h)
        assert h.transport == []
        assert h.deliveries() == [("pending", 0, A)]
        assert _state(h.registry, A) == "idle", "the veto changes no registration"
    finally:
        release.set()
        worker.join(10)
    assert h.deliveries() == [("delivered", 1, A)]
    recover_claude_relay_wakes(h.registry, h.relay)
    assert h.transport == []


def test_veto_is_retryable_and_wakes_the_same_delivery_once_after_stop_clears(harness, monkeypatch, tmp_path):
    h = harness
    _start(h, monkeypatch, tmp_path, "startup")
    h.prompt.relay_turn.__globals__["mark_prompt_began"](SID, P1)
    h.send()
    _settle(h)
    assert h.transport == [] and h.deliveries() == [("pending", 0, A)]
    assert _state(h.registry, A) == "idle"
    h.stop.relay_turn.__globals__["clear_prompt_mark"](SID, P1)
    recover_claude_relay_wakes(h.registry, h.relay)
    assert h.woke.wait(timeout=5) and len(h.transport) == 1
    assert h.natural_prompt().count("D-payload") == 1
    assert h.deliveries() == [("delivered", 1, A)]


def test_same_credential_resume_after_a_completed_prompt_is_wakeable(harness, monkeypatch, tmp_path):
    h = harness
    _prompt(h, monkeypatch, P1)
    _run(h.prompt.main)
    _stop(h, monkeypatch, tmp_path, P1)
    assert not _mark(h).exists()
    _start(h, monkeypatch, tmp_path, "resume")
    assert _state(h.registry, A) == "idle"
    h.send()
    assert h.woke.wait(timeout=5) and len(h.transport) == 1


def test_delayed_stop_never_clears_a_newer_prompts_mark(harness, monkeypatch, tmp_path):
    h = harness
    common = h.prompt.relay_turn.__globals__
    common["mark_prompt_began"](SID, P1)
    common["mark_prompt_began"](SID, P2)
    h.stop.relay_turn.__globals__["clear_prompt_mark"](SID, P1)     # P1's late Stop
    assert _mark(h).exists()
    h.stop.relay_turn.__globals__["clear_prompt_mark"](SID, P2)
    assert not _mark(h).exists()


def test_stop_after_a_scope_move_leaves_no_stranded_mark(harness, monkeypatch, tmp_path):
    h = harness
    _prompt(h, monkeypatch, P1)
    _run(h.prompt.main)                          # prompt in A publishes its mark
    assert _mark(h).exists()
    h.cwd[0] = B
    _stop(h, monkeypatch, tmp_path, P1)          # moving Stop: bound idle in B
    assert not _mark(h).exists()
    assert _state(h.registry, B) == "idle"
    h.send(B)
    assert h.woke.wait(timeout=5) and len(h.transport) == 1


@pytest.mark.parametrize("lost", [None, "after"])
def test_session_start_arms_only_on_a_confirmed_reply(harness, monkeypatch, tmp_path, lost):
    """A committed A->B move whose reply is lost arms nothing; a confirmed reply arms an
    idle bound to the reply's endpoint and generation."""
    h = harness
    h.cwd[0] = B
    h.lose = [lost]
    _start(h, monkeypatch, tmp_path, "startup")
    assert h.turn_statuses == [200], "the move committed"
    idle_posts = [body for body, _timeout, _status in h.registrations if b'"idle":true' in body.replace(b" ", b"")]
    h.send(B)
    _settle(h)
    if lost:
        assert idle_posts == [] and h.transport == []
        assert h.deliveries() == [("pending", 0, B)]
    else:
        assert len(idle_posts) == 1 and b"bound_endpoint_id" in idle_posts[0]
        assert len(h.transport) == 1


@pytest.mark.parametrize("ack", ["confirmed", "lost"])
def test_resume_arms_idle_only_after_a_confirmed_ack(harness, monkeypatch, tmp_path, ack):
    h = harness
    h.send()
    ss = _session_start(h, monkeypatch, tmp_path, "resume")
    if ack == "lost":
        monkeypatch.setattr(ss, "acknowledge_relay", lambda *_a, **_k: [])
    _run(ss.main)
    if ack == "confirmed":
        assert h.deliveries() == [("delivered", 1, A)]
        assert _state(h.registry, A) == "idle"
    else:
        assert h.deliveries()[0][0] == "claimed"
        assert _state(h.registry, A) == "busy"
