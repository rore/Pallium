"""Unread mail for a busy Claude window costs nothing until the window is idle."""

from __future__ import annotations

import app.dependencies as dependencies
from app.claude_wake import drain_claude_relay_wakes
from tests.test_claude_wake_scope_move import A, SID, _state, harness  # noqa: F401


def test_a_busy_window_gets_no_attempt_per_message_and_wakes_once_idle(harness, monkeypatch):  # noqa: F811
    h, attempts = harness, []
    dispatch = dependencies.dispatch_relay_wake
    monkeypatch.setattr(dependencies, "dispatch_relay_wake", lambda result, *args, **kwargs: (
        attempts.append(result["deliveries"][0]["delivery_id"]) or dispatch(result, *args, **kwargs)))
    monkeypatch.setattr(h.registry, "signal_reconcile", lambda: None)
    mail = [h.send() for _ in range(8)]
    drain_claude_relay_wakes(h.registry)
    assert _state(h.registry, A) == "busy" and h.transport == []
    attempts.clear()

    dependencies.recover_expired_relay_wakes(h.relay, h.registry)
    drain_claude_relay_wakes(h.registry)
    assert attempts == [] and h.transport == []

    # The next Stop finds the mail itself. A Stop that hands over nothing leaves the window idle.
    assert h.common["register_claude_wake"](SID, idle=True) is True
    dependencies.recover_expired_relay_wakes(h.relay, h.registry)
    drain_claude_relay_wakes(h.registry)
    assert attempts[:1] == mail[:1], "the oldest message goes first"
    assert len(h.transport) == 1 and _state(h.registry, A) == "wake_inflight"
