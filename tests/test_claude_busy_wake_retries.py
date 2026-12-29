"""Unread mail for a busy Claude window costs nothing until the window is idle."""

from __future__ import annotations

import pytest

import app.dependencies as dependencies
from app.claude_wake import drain_claude_relay_wakes
from tests.test_claude_wake_scope_move import A, SID, _state, harness  # noqa: F401


@pytest.mark.parametrize("unread", [1, 8])
def test_a_busy_window_is_asked_once_a_pass_however_much_mail_waits(harness, monkeypatch, unread):  # noqa: F811
    h, asked, reads = harness, [], []
    refuses, read = h.registry.refuses_every_wake, h.relay.wake_candidates
    for _ in range(unread):
        h.send()
    monkeypatch.setattr(h.registry, "refuses_every_wake", lambda *a: asked.append(a) or refuses(*a))
    monkeypatch.setattr(h.relay, "wake_candidates", lambda **kw: reads.append(kw) or read(**kw))
    dependencies.recover_expired_relay_wakes(h.relay, h.registry)
    assert len(asked) == 1 and len(reads) == 1


def test_a_stale_first_message_does_not_hold_back_the_next_one(harness, monkeypatch):  # noqa: F811
    h = harness
    monkeypatch.setattr(h.registry, "signal_reconcile", lambda: None)
    first, second = h.send(), h.send()
    assert h.common["register_claude_wake"](SID, idle=True) is True
    read = h.relay.wake_candidates
    monkeypatch.setattr(h.relay, "wake_candidates", lambda **kw: (
        [] if kw.get("delivery_id") == first else read(**kw)))  # Taken since the pass listed it.
    dependencies.recover_expired_relay_wakes(h.relay, h.registry)
    drain_claude_relay_wakes(h.registry)
    assert len(h.transport) == 1
    assert [row.delivery_id for row in h.registry._registrations.values()] == [second]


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
