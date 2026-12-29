"""Unread mail for a busy Claude window causes no database read or wake attempt per message."""

from __future__ import annotations

import pytest

import app.dependencies as dependencies
from app.claude_wake import drain_claude_relay_wakes
from tests.test_claude_wake_scope_move import A, CRED, SID, _state, harness  # noqa: F401


@pytest.mark.parametrize("unread", [1, 8])
def test_a_busy_window_costs_no_mail_read_however_much_mail_waits(harness, monkeypatch, unread):  # noqa: F811
    h, reads, read = harness, [], harness.relay.wake_candidates
    for _ in range(unread):
        h.send()
    monkeypatch.setattr(h.relay, "wake_candidates", lambda **kw: reads.append(kw) or read(**kw))
    dependencies.recover_expired_relay_wakes(h.relay, h.registry)
    assert len(reads) == 1  # Only the pass's own list.


@pytest.mark.parametrize("unread", [1, 8])
def test_a_healthy_window_is_woken_beside_a_busy_one(harness, monkeypatch, unread):  # noqa: F811
    h, other, healthy = harness, "healthy-session", CRED["socket_path"] + "-healthy"
    monkeypatch.setattr(h.registry, "signal_reconcile", lambda: None)
    for _ in range(unread):
        h.send()
    assert h.common["relay_turn"]("claude-code", other, A, request=h.common["relay_request"])["session"]
    with monkeypatch.context() as window:
        window.setenv("CLAUDE_CODE_MESSAGING_SOCKET", healthy)
        assert h.common["register_claude_wake"](other, idle=False) is True
        h.send(recipient="claude-code:" + other)
        drain_claude_relay_wakes(h.registry)  # The sends' own attempts end while both are busy.
        assert h.common["register_claude_wake"](other, idle=True) is True
    assert h.transport == []
    dependencies.recover_expired_relay_wakes(h.relay, h.registry)
    drain_claude_relay_wakes(h.registry)
    assert [sent[0] for sent in h.transport] == [healthy] and _state(h.registry, A) == "busy"


def test_a_stale_first_message_does_not_hold_back_the_next_one(harness, monkeypatch):  # noqa: F811
    h = harness
    monkeypatch.setattr(h.registry, "signal_reconcile", lambda: None)
    first, second = h.send(), h.send()
    drain_claude_relay_wakes(h.registry)  # The sends' own attempts end while it is busy.
    assert h.common["register_claude_wake"](SID, idle=True) is True
    read = h.relay.wake_candidates
    monkeypatch.setattr(h.relay, "wake_candidates", lambda **kw: (
        [] if kw.get("delivery_id") == first else read(**kw)))  # Taken since the pass listed it.
    dependencies.recover_expired_relay_wakes(h.relay, h.registry)
    drain_claude_relay_wakes(h.registry)
    assert len(h.transport) == 1
    assert [row.delivery_id for row in h.registry._registrations.values()] == [second]


def test_a_window_that_turns_idle_during_the_pass_is_woken_for_its_next_message(harness, monkeypatch):  # noqa: F811
    h, answers, ask = harness, [], harness.registry.consumer_enrolled
    monkeypatch.setattr(h.registry, "signal_reconcile", lambda: None)
    _, second = h.send(), h.send()
    drain_claude_relay_wakes(h.registry)

    def idle_after_the_first(*window):
        answers.append(ask(*window))
        if len(answers) == 1:
            assert h.common["register_claude_wake"](SID, idle=True) is True
        return answers[-1]

    monkeypatch.setattr(h.registry, "consumer_enrolled", idle_after_the_first)
    dependencies.recover_expired_relay_wakes(h.relay, h.registry)
    drain_claude_relay_wakes(h.registry)
    assert answers[:2] == [None, False] and len(h.transport) == 1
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
