"""A window that is marked busy, rightly or by a lost request, is woken like any other."""

from __future__ import annotations

import pytest

import app.dependencies as dependencies
from app.claude_wake import drain_claude_relay_wakes, recover_claude_relay_wakes
from tests.test_claude_wake_scope_move import A, SID, _state, _wake_and_emit_once, harness  # noqa: F401


def _recover(h) -> None:
    recover_claude_relay_wakes(h.registry, h.relay)
    dependencies.recover_expired_relay_wakes(h.relay, h.registry)
    drain_claude_relay_wakes(h.registry)


@pytest.mark.parametrize("lost", ["the turn", "the idle"])
def test_a_window_whose_stop_got_no_answer_is_still_woken(harness, monkeypatch, lost):  # noqa: F811
    h = harness
    if lost == "the turn":
        h.lose = ["before"]
    else:
        register = h.stop.register_claude_wake
        monkeypatch.setattr(h.stop, "register_claude_wake", lambda *a, idle=False, **kw: (
            False if idle else register(*a, idle=idle, **kw)))
    h.run_stop()
    assert _state(h.registry, A) == "busy"
    h.send()
    _wake_and_emit_once(h)


@pytest.mark.parametrize("unread", [1, 8])
def test_a_working_window_gets_one_wake_however_much_mail_waits(harness, unread):  # noqa: F811
    h = harness
    for _ in range(unread):
        h.send()
    _recover(h)
    _recover(h)
    assert len(h.transport) == 1 and _state(h.registry, A) == "wake_inflight"


@pytest.mark.parametrize("numbered", [False, True])
def test_mail_that_the_stop_took_first_leaves_the_window_wakeable(harness, monkeypatch, numbered):  # noqa: F811
    """The wake is still queued in Claude when the Stop hands over the mail. Its prompt then runs empty."""
    h, frames = harness, []
    if numbered:  # As Claude's inbox gets it: only the prompt with this number ends this wake.
        def transport(*args, frame_id):
            frames.append(frame_id)
            return h.transport.append(args) or True

        transport.accepts_frame_id = True
        monkeypatch.setattr("app.claude_wake.claude_wake_transport", transport)
    h.send()
    _recover(h)
    assert len(h.transport) == 1 and len(frames) == numbered
    with pytest.raises(SystemExit) as emitted:
        h.stop.main()
    assert emitted.value.code == 2 and h.deliveries() == [("delivered", 1, A)]
    if numbered:
        assert _state(h.registry, A) == "wake_inflight"
        given = h.prompt.read_hook_input()
        monkeypatch.setattr(h.prompt, "read_hook_input", lambda: {
            **given, "prompt": f"Pallium Relay wake notice: new messages available. [pallium-wake:v1:{frames[0]}]"})
    h.natural_prompt()
    assert h.deliveries() == [("delivered", 1, A)], "handed over once"
    assert _state(h.registry, A) == "busy"
    h.send()
    _recover(h)
    assert len(h.transport) == 2
