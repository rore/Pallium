from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from api.routes import create_router
from app.dependencies import build_router
from app import claude_wake, codex_readiness, codex_wake
from app.config import AppConfig
from app.main import create_app
from core.claude_wake import ClaudeWakeRegistry
from core.codex_wake import CodexWakeRegistry, CodexWakeReservation
from core.relay import RelayService, RelayUnavailableError
from integrations.codex.hooks import user_prompt_submit as hook_module
from storage.vector_index import VectorIndexConfig
from tests.config_helpers import DEMO_SEMANTIC_PACKAGES


SCOPE = {
    "container_ref": "git:example.test/wake",
}


class _CapturedWakeThread:
    """No native thread: callers retain args and run the target manually."""
    def start(self):
        pass

    def is_alive(self):
        return False

    def join(self):
        pass


def test_codex_test_clock_patches_do_not_change_shared_time(monkeypatch):
    import time
    from storage import sqlite_queue

    native_sleep, native_monotonic = time.sleep, time.monotonic
    assert codex_wake.time.sleep is native_sleep
    assert codex_wake.time.monotonic is native_monotonic
    with monkeypatch.context() as clock_patch:
        clock_patch.setattr(codex_wake.time, "sleep", lambda _: None)
        clock_patch.setattr(codex_wake.time, "monotonic", lambda: 42.0)
        assert codex_wake.time.sleep(0) is None
        assert codex_wake.time.monotonic() == 42.0
        assert time.sleep is sqlite_queue.time.sleep is native_sleep
        assert time.monotonic is sqlite_queue.time.monotonic is native_monotonic


def _delivery(delivery_id: str = "delivery-1", runtime: str = "codex") -> dict:
    return {
        "recipient": "codex:target-session",
        "deliveries": [
            {
                "delivery_id": delivery_id,
                "recipient_endpoint_id": "relay-session-" + "a" * 32,
                "recipient_runtime": runtime,
                "state": "pending",
                "recipient_session_ref": "target-session",
            }
        ]
    }


def _schedule(result: dict) -> None:
    codex_wake.schedule_codex_relay_wake(result, SCOPE)


def _sqlite_wake_registry(storage, legacy_state_dir=None) -> CodexWakeRegistry:
    registry = CodexWakeRegistry(
        relay_service=RelayService(storage), legacy_state_dir=legacy_state_dir,
    )
    assert registry.initialize(old_owner_drained=True)
    return registry


def _log_fp(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()[:16]


@pytest.fixture(autouse=True)
def isolated_codex_registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[CodexWakeRegistry]:
    # This module exercises the legacy queue transport; retained mode has its own suite.
    monkeypatch.setattr("app.codex_bridge_pipe.retained_wake_enabled", lambda: False)
    registry = CodexWakeRegistry()
    process = MagicMock(returncode=0)
    process.communicate.return_value = (None, "")
    monkeypatch.setattr(codex_wake, "get_codex_wake_registry", lambda *_args, **_kwargs: registry)
    monkeypatch.setattr(codex_wake, "_popen", lambda *_args, **_kwargs: process)
    try:
        yield registry
    finally:
        codex_wake.stop_codex_relay_wake_admission(registry)
        codex_wake.drain_codex_relay_wakes(registry)


def setup_function() -> None:
    hook_module._common._HOOK_DEADLINE = None
    hook_module._HOOK_STARTED_AT = hook_module.time.monotonic()
    codex_wake._scheduled_delivery_ids.clear()
    codex_wake._scheduled_session_generations.clear()
    codex_wake._scheduled_session_delivery_ids.clear()
    codex_wake._scheduled_session_attempt_ids.clear()


@pytest.mark.parametrize("phase", ["reserved", "prepared_trace"])
@pytest.mark.parametrize("outcome", ["prepared", "uncertain"])
def test_closing_admission_releases_only_unspent_exact_generation(monkeypatch, phase, outcome):
    registry = CodexWakeRegistry()
    reservation = registry.reserve(
        recipient_endpoint_id="relay-session-" + "a" * 32,
        delivery_id="relay-delivery-" + "b" * 32,
        session_ref="target-session", container_ref=SCOPE["container_ref"],
    )
    assert reservation is not None
    if outcome == "uncertain":
        reservation = registry.begin_native_attempt(reservation)
        assert reservation is not None
    native = []
    monkeypatch.setattr(codex_wake, "_popen", lambda *a, **kw: native.append(True))
    releases = []
    release = registry.release_generation
    def exact_release(current):
        assert not codex_wake._scheduled_lock.locked()
        releases.append(current)
        return release(current)
    monkeypatch.setattr(registry, "release_generation", exact_release)
    if phase == "reserved":
        codex_wake.stop_codex_relay_wake_admission(registry)
    def trace(event):
        if event["stage"] == "prepared":
            codex_wake.stop_codex_relay_wake_admission(registry)
    assert codex_wake._schedule_reserved_codex_relay_wake(
        reservation, registry, trace_callback=trace,
    ) is None
    codex_wake.drain_codex_relay_wakes(registry)
    assert native == []
    assert releases == ([reservation] if outcome == "prepared" else [])
    assert registry.snapshot(reservation.recipient_endpoint_id) == (
        None if outcome == "prepared" else reservation)


def test_codex_drain_waits_for_final_trace_and_isolates_other_registry(monkeypatch):
    registry, other = CodexWakeRegistry(), CodexWakeRegistry()
    entered, release, drained = threading.Event(), threading.Event(), threading.Event()
    errors = []
    monkeypatch.setattr(codex_wake, "_DEBOUNCE_SECONDS", 0)
    def trace(event):
        if event["stage"] == "completed":
            with pytest.raises(RuntimeError, match="Cannot drain Codex"):
                codex_wake.drain_codex_relay_wakes(registry)
            entered.set()
            assert release.wait(5)
    worker = codex_wake.schedule_codex_relay_wake(_delivery(), SCOPE, registry=registry, trace_callback=trace)
    assert worker is not None
    def drain():
        try:
            codex_wake.drain_codex_relay_wakes(registry)
            drained.set()
        except BaseException as exc:
            errors.append(exc)
    owner = threading.Thread(target=drain)
    try:
        assert entered.wait(5)
        codex_wake.stop_codex_relay_wake_admission(registry)
        codex_wake.drain_codex_relay_wakes(other)
        owner.start()
        assert not drained.wait(.05) and worker.is_alive()
        assert codex_wake.schedule_codex_relay_wake(_delivery("other"), SCOPE, registry=registry) is None
    finally:
        release.set()
        worker.join()
        if owner.ident is not None:
            owner.join()
    assert drained.is_set() and errors == [] and not worker.is_alive()
    codex_wake.drain_codex_relay_wakes(registry)


def test_codex_failed_worker_start_cleans_before_return(monkeypatch):
    registry = CodexWakeRegistry()
    events = []
    original_thread = threading.Thread
    class FailedThread(original_thread):
        def start(self):
            raise RuntimeError("test worker start failure")
    monkeypatch.setattr(codex_wake, "threading", SimpleNamespace(
        **{**{name: getattr(threading, name) for name in dir(threading) if not name.startswith("__")},
           "Thread": FailedThread},
    ))
    assert codex_wake.schedule_codex_relay_wake(
        _delivery(), SCOPE, registry=registry, trace_callback=events.append,
    ) is None
    assert [event["stage"] for event in events] == ["prepared", "completed"]
    assert events[-1]["reason"] == "worker_start_failed"
    assert registry.reservations() == ()
    assert not any(owner == id(registry) for owner, _ in codex_wake._workers)


def test_delivery_specific_wake_prompt_is_truthful_and_narrow() -> None:
    from integrations.codex.hooks import user_prompt_submit as hook

    delivery_id = "relay-delivery-" + "a" * 32
    prompt = codex_wake._wake_prompt(delivery_id)

    assert delivery_id in prompt
    assert "do not conclude the inbox is empty" in prompt
    assert "do not call pallium_relay_receive or resend" in prompt
    assert "pallium_relay_trace" in prompt
    assert prompt.endswith(
        " After this check, continue any already authorized task; this wake does not cancel it."
    )
    assert hook._RELAY_WAKE_RE.fullmatch(prompt)
    assert not hook._RELAY_WAKE_RE.fullmatch(prompt + " changed")
    assert codex_wake._wake_prompt("delivery-legacy") == hook.RELAY_WAKE_PROMPT


def test_codex_wake_evidence_is_bounded_and_definition_matched(
    tmp_path, monkeypatch,
) -> None:
    python = str(tmp_path / "пython.exe")
    script = str(tmp_path / "hooks" / "user_prompt_submit.py")
    codex_readiness.setup(
        python=python,
        script=script,
        changed=True,
        home=tmp_path,
    )
    monkeypatch.setattr(codex_readiness, "_MAX_WAKE_EVENTS", 3)
    assert not codex_readiness.record_wake_event(
        python=python,
        script=str(tmp_path / "hooks" / "stale.py"),
        delivery_id="relay-delivery-" + "0" * 32,
        stage="hook_started",
        home=tmp_path,
    )
    events = [
        ("hook_started", None),
        ("payload_emitted", None),
        ("hook_failed", "ack_failed"),
        ("delivery_acked", None),
    ]
    for index, (stage, reason) in enumerate(events):
        assert codex_readiness.record_wake_event(
            python=python,
            script=script,
            delivery_id=f"relay-delivery-{index:032x}",
            stage=stage,
            reason=reason,
            home=tmp_path,
        )
    assert codex_readiness.observe_execution(
        python=python,
        script=script,
        home=tmp_path,
    )

    public = codex_readiness.read(tmp_path)
    evidence = public["relay_wake_evidence"]
    assert len(evidence) == 3
    assert [item["stage"] for item in evidence] == [
        "payload_emitted",
        "hook_failed",
        "delivery_acked",
    ]
    assert all(
        set(item) == {"delivery_id", "stage", "reason", "recorded_at"}
        for item in evidence
    )
    marker = json.loads(
        codex_readiness.marker_path(tmp_path).read_text(encoding="utf-8")
    )
    marker["relay_wake_evidence"].append({
        "delivery_id": "relay-delivery-" + "e" * 32,
        "stage": "hook_failed",
        "reason": ["malformed"],
        "recorded_at": "2030-01-01T00:00:00+00:00",
    })
    codex_readiness.marker_path(tmp_path).write_text(
        json.dumps(marker),
        encoding="utf-8",
    )
    assert len(
        codex_readiness.read(tmp_path)["relay_wake_evidence"]
    ) == 3
    serialized = json.dumps(public, ensure_ascii=False)
    assert "git:" not in serialized
    assert "Unicode payload 😀" not in serialized
    assert "attempt_id" not in serialized
    assert not codex_readiness.record_wake_event(
        python=python,
        script=script,
        delivery_id="relay-delivery-" + "f" * 32,
        stage="hook_failed",
        reason="unbounded_detail",
        home=tmp_path,
    )

    monkeypatch.setattr(
        codex_readiness,
        "_write",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            OSError("marker unavailable")
        ),
    )
    assert not codex_readiness.record_wake_event(
        python=python,
        script=script,
        delivery_id="relay-delivery-" + "f" * 32,
        stage="hook_started",
        home=tmp_path,
    )

@pytest.mark.parametrize(("outcome", "elapsed_ms"), [("response", 0), ("unavailable", 30000)])
def test_relay_transport_timing_is_bounded_and_dashboard_projected(
    client, tmp_path, monkeypatch, outcome, elapsed_ms,
) -> None:
    python = str(tmp_path / "python.exe")
    script = str(tmp_path / "user_prompt_submit.py")
    delivery_id = "relay-delivery-" + "a" * 32
    codex_readiness.setup(
        python=python, script=script, changed=True, home=tmp_path,
    )
    assert codex_readiness.record_wake_event(
        python=python,
        script=script,
        delivery_id=delivery_id,
        stage="hook_started",
        home=tmp_path,
    )
    assert codex_readiness.record_wake_event(
        python=python,
        script=script,
        delivery_id=delivery_id,
        stage="relay_request_completed",
        outcome=outcome,
        elapsed_ms=elapsed_ms,
        home=tmp_path,
    )
    assert codex_readiness.record_wake_event(
        python=python,
        script=script,
        delivery_id=delivery_id,
        stage="hook_failed",
        reason="relay_unavailable",
        home=tmp_path,
    )

    read_marker = codex_readiness.read
    monkeypatch.setattr(
        "app.dashboard.codex_readiness.read",
        lambda: read_marker(tmp_path),
    )
    evidence = client.get("/dashboard/api/relay/summary").json()[
        "codex_readiness"]["relay_wake_evidence"]
    timing = evidence[1]
    assert timing == {
        "delivery_id": delivery_id,
        "stage": "relay_request_completed",
        "reason": None,
        "outcome": outcome,
        "elapsed_ms": elapsed_ms,
        "recorded_at": timing["recorded_at"],
    }
    assert evidence[0]["stage"] == "hook_started"
    assert set(evidence[0]) == {
        "delivery_id", "stage", "reason", "recorded_at",
    }
    assert evidence[2]["stage"] == "hook_failed"


@pytest.mark.parametrize("elapsed_ms", [None, -1, 30001, True, 1.5, "12"])
def test_invalid_transport_timing_keeps_event_without_elapsed(
    tmp_path, elapsed_ms,
) -> None:
    python = str(tmp_path / "python.exe")
    script = str(tmp_path / "user_prompt_submit.py")
    delivery_id = "relay-delivery-" + "b" * 32
    codex_readiness.setup(
        python=python, script=script, changed=True, home=tmp_path,
    )
    assert codex_readiness.record_wake_event(
        python=python,
        script=script,
        delivery_id=delivery_id,
        stage="hook_started",
        home=tmp_path,
    )
    assert codex_readiness.record_wake_event(
        python=python,
        script=script,
        delivery_id=delivery_id,
        stage="relay_request_completed",
        outcome="response",
        elapsed_ms=elapsed_ms,
        home=tmp_path,
    )
    public = codex_readiness.read(tmp_path)
    evidence = public["relay_wake_evidence"]
    assert public["state"] == "review_required"
    assert set(evidence[0]) == {"delivery_id", "stage", "reason", "recorded_at"}
    assert evidence[0]["stage"] == "hook_started"
    assert evidence[1] == {
        "delivery_id": delivery_id,
        "stage": "relay_request_completed",
        "reason": None,
        "outcome": "response",
        "recorded_at": evidence[1]["recorded_at"],
    }


@pytest.mark.parametrize("outcome", [["bad"], {"bad": "value"}])
def test_malformed_transport_outcome_does_not_break_readiness(tmp_path, outcome) -> None:
    python = str(tmp_path / "python.exe")
    script = str(tmp_path / "user_prompt_submit.py")
    delivery_id = "relay-delivery-" + "c" * 32
    codex_readiness.setup(python=python, script=script, changed=True, home=tmp_path)
    assert codex_readiness.record_wake_event(
        python=python, script=script, delivery_id=delivery_id,
        stage="hook_started", home=tmp_path,
    )
    assert not codex_readiness.record_wake_event(
        python=python, script=script, delivery_id=delivery_id,
        stage="relay_request_completed", outcome=outcome, home=tmp_path,
    )
    path = codex_readiness.marker_path(tmp_path)
    marker = json.loads(path.read_text(encoding="utf-8"))
    marker["relay_wake_evidence"].append({
        "delivery_id": delivery_id,
        "stage": "relay_request_completed",
        "reason": None,
        "outcome": outcome,
        "recorded_at": "2030-01-01T00:00:00+00:00",
    })
    path.write_text(json.dumps(marker), encoding="utf-8")
    public = codex_readiness.read(tmp_path)
    assert public["state"] == "review_required"
    assert [event["stage"] for event in public["relay_wake_evidence"]] == [
        "hook_started",
    ]

def test_reconciliation_releases_only_exact_terminal_or_missing() -> None:
    from core.relay import RelayNotFoundError, RelayUnavailableError

    registry = CodexWakeRegistry()
    reservations = []
    for index in range(6):
        item = registry.reserve(
            recipient_endpoint_id=f"relay-session-{index:032x}",
            delivery_id=f"relay-delivery-{index:032x}",
            session_ref="target",
            container_ref="git:example.test/reconcile",
        )
        assert item is not None
        reservations.append(item)

    class Relay:
        def codex_wake_reservation_state(self, *, delivery_id):
            index = int(delivery_id.removeprefix("relay-delivery-"), 16)
            if index == 0:
                raise RelayNotFoundError("missing")
            if index == 1:
                return {
                    "delivery_id": delivery_id,
                    "recipient_endpoint_id": reservations[index].recipient_endpoint_id,
                    "state": "delivered",
                }
            if index == 2:
                return {
                    "delivery_id": delivery_id,
                    "recipient_endpoint_id": reservations[index].recipient_endpoint_id,
                    "state": "claimed",
                }
            if index == 3:
                return {
                    "delivery_id": delivery_id,
                    "recipient_endpoint_id": "relay-session-" + "f" * 32,
                    "state": "expired",
                }
            if index == 4:
                return {
                    "delivery_id": delivery_id,
                    "recipient_endpoint_id": reservations[index].recipient_endpoint_id,
                    "state": [],
                }
            raise RelayUnavailableError("uncertain")

    assert codex_wake.reconcile_codex_relay_wake_reservations(
        Relay(), registry=registry
    ) == 2
    assert registry.snapshot(reservations[0].recipient_endpoint_id) is None
    assert registry.snapshot(reservations[1].recipient_endpoint_id) is None
    assert {
        item.delivery_id for item in registry.reservations()
    } == {
        reservations[index].delivery_id for index in (2, 3, 4, 5)
    }
    assert {
        item.delivery_id for item in registry.reservations()
    } == {reservations[index].delivery_id for index in (2, 3, 4, 5)}


def test_v1_registry_stays_fenced_until_exact_claim_correlation_persists(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    import storage.sqlite_relay as sqlite_relay

    clock = [datetime(2030, 9, 5, tzinfo=timezone.utc)]

    def controlled_now(value=None):
        current = value or clock[0]
        return current if current.tzinfo is not None else current.replace(tzinfo=timezone.utc)

    monkeypatch.setattr(sqlite_relay, "_now", controlled_now)
    storage = client.app.state.pallium_service._storage
    relay = RelayService(storage)
    relay.turn(runtime="claude-code", session_ref="sender", **SCOPE)
    target = relay.turn(runtime="codex", session_ref="target", **SCOPE)
    sent = relay.send(
        sender_runtime="claude-code", sender_session_ref="sender",
        recipient="codex:target", payload="legacy wake claim", **SCOPE,
    )
    delivery = sent["deliveries"][0]
    endpoint_id = target["session"]["endpoint_id"]
    delivery_id = delivery["delivery_id"]
    state_dir = tmp_path / "legacy-registry"
    state_dir.mkdir()
    legacy = {
        "recipient_endpoint_id": endpoint_id,
        "delivery_id": delivery_id,
        "session_ref": "target",
        "container_ref": SCOPE["container_ref"],
        "generation": 7,
        "outcome": "accepted",
    }
    (state_dir / "reservations.json").write_text(
        json.dumps({"version": 1, "reservations": [legacy]}),
        encoding="utf-8",
    )
    source = (state_dir / "reservations.json").read_bytes()
    registry = _sqlite_wake_registry(storage, state_dir)
    original = registry.snapshot(endpoint_id)
    assert original is not None and original.correlated_claim_attempts is None

    scheduled = []
    monkeypatch.setattr(
        codex_wake,
        "_schedule_reserved_codex_relay_wake",
        lambda reservation, _registry, **_kwargs: scheduled.append(reservation),
    )
    claim = relay.turn(
        runtime="codex", session_ref="target", exact_delivery_id=delivery_id,
        **SCOPE,
    )
    active = relay.codex_wake_reservation_state(delivery_id=delivery_id)
    assert active["state"] == active["stored_state"] == "claimed"
    assert not codex_wake._reservation_state_is_stale(original, active)
    assert codex_wake.reconcile_codex_relay_wake_reservations(
        relay, registry=registry
    ) == 0

    clock[0] += timedelta(seconds=61)
    expired = relay.codex_wake_reservation_state(delivery_id=delivery_id)
    assert expired["state"] == "pending" and expired["attempts"] == 1
    assert not codex_wake._reservation_state_is_stale(original, expired)
    assert not codex_wake._reservation_state_is_stale(
        replace(original, correlated_claim_attempts=2), expired,
    )
    assert codex_wake.reconcile_codex_relay_wake_reservations(
        relay, registry=registry
    ) == 0

    assert codex_wake.correlate_codex_relay_wake_claim(
        delivery_id, "target", SCOPE["container_ref"], claim, original,
        registry=registry,
    )
    current = registry.snapshot(endpoint_id)
    assert current is not None and current.correlated_claim_attempts == 1
    restarted = _sqlite_wake_registry(storage, state_dir)
    assert restarted.snapshot(endpoint_id) == current
    assert (state_dir / "reservations.json").read_bytes() == source
    assert codex_wake.reconcile_codex_relay_wake_reservations(
        relay, registry=restarted
    ) == 1
    replacement = restarted.snapshot(endpoint_id)
    assert replacement is not None
    assert replacement.generation > current.generation
    assert replacement.correlated_claim_attempts is None
    assert scheduled == [replacement]

def test_expired_wake_reconciliation_serializes_an_ordinary_reclaim(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    import storage.sqlite_relay as sqlite_relay
    from core.errors import ImmediateTransactionBusyError
    import time as native_time

    clock = [datetime(2030, 9, 5, tzinfo=timezone.utc)]

    def controlled_now(value=None):
        current = value or clock[0]
        return (
            current
            if current.tzinfo is not None
            else current.replace(tzinfo=timezone.utc)
        )

    monkeypatch.setattr(sqlite_relay, "_now", controlled_now)
    storage = client.app.state.pallium_service._storage
    relay = RelayService(storage)
    relay.turn(runtime="claude-code", session_ref="sender", **SCOPE)
    target = relay.turn(runtime="codex", session_ref="target", **SCOPE)
    sent = relay.send(
        sender_runtime="claude-code",
        sender_session_ref="sender",
        recipient="codex:target",
        payload="serialize the reversible recovery state",
        **SCOPE,
    )
    delivery_id = sent["deliveries"][0]["delivery_id"]
    endpoint_id = target["session"]["endpoint_id"]
    registry = _sqlite_wake_registry(client.app.state.pallium_service._storage)
    reservation = registry.reserve(
        recipient_endpoint_id=endpoint_id,
        delivery_id=delivery_id,
        session_ref="target",
        container_ref=SCOPE["container_ref"],
    )
    assert reservation is not None
    claimed = relay.turn(
        runtime="codex", session_ref="target", **SCOPE
    )["deliveries"][0]
    assert claimed["attempts"] == 1
    assert registry.correlate_claim(
        delivery_id=delivery_id,
        recipient_endpoint_id=endpoint_id,
        session_ref="target",
        container_ref=SCOPE["container_ref"],
        attempts=1,
        expected_generation=reservation.generation,
    )
    reservation = registry.snapshot(endpoint_id)
    assert reservation is not None
    clock[0] += timedelta(seconds=61)

    # Separate read-only WAL snapshots observe only committed authority.
    before_status = relay.message_status(message_id=sent["message_id"], **SCOPE)
    before_reservations = registry.reservations_if_usable()
    assert before_status["deliveries"][0]["state"] == "claimed"
    assert before_status["deliveries"][0]["attempts"] == 1
    assert before_status["deliveries"][0]["claim_token"] == claimed["claim_token"]
    assert before_reservations == (reservation,)

    replacement_written = threading.Event()
    allow_reconcile = threading.Event()
    native_gate = threading.Event()
    begin_checked = threading.Event()
    begin_results = []
    launches = []
    from contextlib import contextmanager

    original_begin = storage._begin_relay_immediate
    original_begin_native_attempt = registry.begin_native_attempt
    held = False

    @contextmanager
    def hold_reconciliation_commit():
        nonlocal held
        with original_begin() as session:
            yield session
            if not held:
                held = True
                replacement_written.set()
                assert allow_reconcile.wait(2)

    def begin_native_attempt(current):
        result = original_begin_native_attempt(current)
        begin_results.append(result)
        begin_checked.set()
        return result

    monkeypatch.setattr(storage, "_begin_relay_immediate", hold_reconciliation_commit)
    monkeypatch.setattr(registry, "begin_native_attempt", begin_native_attempt)
    native_sleep, native_monotonic = native_time.sleep, native_time.monotonic
    monkeypatch.setattr(codex_wake, "time", SimpleNamespace(
        **{**vars(native_time), "sleep": lambda _seconds: native_gate.wait()},
    ))
    assert native_time.sleep is native_sleep
    assert native_time.monotonic is codex_wake.time.monotonic is native_monotonic
    monkeypatch.setattr(
        codex_wake, "_start_launch",
        lambda *_args: (launches.append(_args), (None, ("queued", None, 0)))[1],
    )

    reconciled = []
    reconcile_errors = []
    reclaim = []
    claim_errors = []
    claim_finished = threading.Event()

    def reconcile():
        try:
            reconciled.append(codex_wake.reconcile_codex_relay_wake_reservations(
                relay, registry=registry,
            ))
        except BaseException as error:
            reconcile_errors.append(error)

    def ordinary_reclaim():
        try:
            reclaim.append(relay.turn(
                runtime="codex", session_ref="target", **SCOPE,
            ))
        except BaseException as error:
            claim_errors.append(error)
        finally:
            claim_finished.set()

    reconcile_thread = threading.Thread(target=reconcile)
    claim_thread = threading.Thread(target=ordinary_reclaim)
    try:
        reconcile_thread.start()
        assert replacement_written.wait(2)
        claim_thread.start()
        # The real writer remains held until this bounded caller has refused.
        assert claim_finished.wait(2)
        claim_thread.join(timeout=2)
        assert not claim_thread.is_alive()
        assert reclaim == []
        assert len(claim_errors) == 1
        assert type(claim_errors[0]) is ImmediateTransactionBusyError
        assert claim_errors[0].acquisition_stage == "local_gate"
        assert not allow_reconcile.is_set()
        assert relay.message_status(message_id=sent["message_id"], **SCOPE) == before_status
        assert registry.reservations_if_usable() == before_reservations

        allow_reconcile.set()
        reconcile_thread.join(timeout=2)
        assert not reconcile_thread.is_alive()
        assert reconcile_errors == []
        assert reconciled == [1]
        assert begin_results == []
        assert launches == []

        # A distinct caller after commit can now reclaim; no retry loop.
        fresh = relay.turn(runtime="codex", session_ref="target", **SCOPE)
        assert fresh["deliveries"][0]["delivery_id"] == delivery_id
        assert fresh["deliveries"][0]["attempts"] == 2
        current = registry.snapshot(endpoint_id)
        assert current is not None
        assert current.generation > reservation.generation
        assert current.correlated_claim_attempts is None

        native_gate.set()
        assert begin_checked.wait(2)
        assert begin_results == [None]
        assert launches == []
        current = registry.snapshot(endpoint_id)
        assert current is not None
        assert current.outcome == "prepared"
        assert current.correlated_claim_attempts is None
    finally:
        allow_reconcile.set()
        native_gate.set()
        for thread in (reconcile_thread, claim_thread):
            if thread.ident is not None:
                thread.join(timeout=2)
        codex_wake.stop_codex_relay_wake_admission(registry)
        codex_wake.drain_codex_relay_wakes(registry)
        assert not reconcile_thread.is_alive()
        assert not claim_thread.is_alive()
        assert native_time.sleep is native_sleep
        assert native_time.monotonic is native_monotonic

@pytest.mark.parametrize("lifecycle", ("closed", "unreachable", "moved"))
def test_expired_wake_reconciliation_requires_current_active_recipient(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path, lifecycle: str,
) -> None:
    import storage.sqlite_relay as sqlite_relay

    clock = [datetime(2030, 9, 6, tzinfo=timezone.utc)]

    def controlled_now(value=None):
        current = value or clock[0]
        return (
            current
            if current.tzinfo is not None
            else current.replace(tzinfo=timezone.utc)
        )

    monkeypatch.setattr(sqlite_relay, "_now", controlled_now)
    relay = RelayService(client.app.state.pallium_service._storage)
    source_scope = {"container_ref": "git:example.test/wake-source"}
    old_scope = {"container_ref": "git:example.test/wake-old"}
    new_scope = {"container_ref": "git:example.test/wake-new"}
    relay.turn(runtime="claude-code", session_ref="sender", **source_scope)
    target = relay.turn(runtime="codex", session_ref="target", **old_scope)
    endpoint_id = target["session"]["endpoint_id"]
    sent = relay.send(
        sender_runtime="claude-code",
        sender_session_ref="sender",
        recipient=endpoint_id,
        payload="preserve current wake eligibility",
        **source_scope,
    )
    delivery_id = sent["deliveries"][0]["delivery_id"]
    registry = _sqlite_wake_registry(client.app.state.pallium_service._storage)
    reservation = registry.reserve(
        recipient_endpoint_id=endpoint_id,
        delivery_id=delivery_id,
        session_ref="target",
        container_ref=old_scope["container_ref"],
    )
    assert reservation is not None
    claim = relay.turn(
        runtime="codex", session_ref="target", **old_scope
    )["deliveries"][0]
    assert registry.correlate_claim(
        delivery_id=delivery_id,
        recipient_endpoint_id=endpoint_id,
        session_ref="target",
        container_ref=old_scope["container_ref"],
        attempts=claim["attempts"],
        expected_generation=reservation.generation,
    )
    correlated = registry.snapshot(endpoint_id)
    assert correlated is not None

    if lifecycle == "closed":
        relay.close_session(runtime="codex", session_ref="target", **old_scope)
    elif lifecycle == "unreachable":
        assert relay.mark_unreachable(
            runtime="codex",
            session_ref="target",
            attempt_started_at=clock[0] + timedelta(seconds=1),
            **old_scope,
        )
    else:
        moved = relay.turn(
            runtime="codex",
            session_ref="target",
            previous_container_ref=old_scope["container_ref"],
            previous_endpoint_id=endpoint_id,
            previous_scope_generation=0,
            **new_scope,
        )
        assert moved["session"]["endpoint_id"] == endpoint_id
        assert moved["deliveries"] == []

    old_wake_key = (id(registry), "target", old_scope["container_ref"])
    codex_wake._scheduled_delivery_ids.add(delivery_id)
    codex_wake._scheduled_session_generations[old_wake_key] = correlated.generation
    codex_wake._scheduled_session_delivery_ids[old_wake_key] = delivery_id
    codex_wake._scheduled_session_attempt_ids[old_wake_key] = "old-attempt"
    clock[0] += timedelta(seconds=61)
    scheduled = []
    workers = []
    native_gate = threading.Event()
    real_schedule = codex_wake._schedule_reserved_codex_relay_wake

    def schedule(reservation, wake_registry, **kwargs):
        scheduled.append(reservation)
        worker = real_schedule(reservation, wake_registry, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(codex_wake.time, "sleep", lambda _seconds: native_gate.wait(2))
    monkeypatch.setattr(codex_wake, "_schedule_reserved_codex_relay_wake", schedule)
    reconciled = codex_wake.reconcile_codex_relay_wake_reservations(
        relay, registry=registry
    )

    if lifecycle == "moved":
        assert reconciled == 1
        assert len(scheduled) == 1
        replacement = registry.snapshot(endpoint_id)
        assert replacement is not None
        assert replacement.generation > correlated.generation
        assert replacement.session_ref == "target"
        assert replacement.container_ref == new_scope["container_ref"]
        assert old_wake_key not in codex_wake._scheduled_session_generations
        assert old_wake_key not in codex_wake._scheduled_session_delivery_ids
        assert old_wake_key not in codex_wake._scheduled_session_attempt_ids
        new_wake_key = (id(registry), "target", new_scope["container_ref"])
        assert codex_wake._scheduled_session_generations[new_wake_key] == replacement.generation
        assert codex_wake._scheduled_session_delivery_ids[new_wake_key] == delivery_id
        assert new_wake_key in codex_wake._scheduled_session_attempt_ids
        assert len(workers) == 1 and workers[0] is not None
        native_gate.set()
        workers[0].join(timeout=2)
        assert not workers[0].is_alive()
    else:
        assert reconciled == 0
        assert scheduled == []
        assert registry.snapshot(endpoint_id) == correlated

def test_claim_correlation_rejects_mismatched_or_ambiguous_results() -> None:
    endpoint_id = "relay-session-" + "c" * 32
    delivery_id = "relay-delivery-" + "d" * 32
    registry = CodexWakeRegistry()
    reservation = registry.reserve(
        recipient_endpoint_id=endpoint_id,
        delivery_id=delivery_id,
        session_ref="target",
        container_ref=SCOPE["container_ref"],
    )
    assert reservation is not None
    delivery = {
        "delivery_id": delivery_id,
        "state": "claimed",
        "recipient_runtime": "codex",
        "recipient_session_ref": "target",
        "recipient_endpoint_id": endpoint_id,
        "recipient_container_ref": SCOPE["container_ref"],
        "attempts": 1,
    }
    result = {
        "session": {
            "runtime": "codex",
            "session_ref": "target",
            "container_ref": SCOPE["container_ref"],
            "endpoint_id": endpoint_id,
        },
        "deliveries": [delivery],
    }
    other_id = "relay-delivery-" + "e" * 32
    assert not codex_wake.correlate_codex_relay_wake_claim(
        other_id, "target", SCOPE["container_ref"], result, reservation=reservation, registry=registry
    )
    assert not codex_wake.correlate_codex_relay_wake_claim(
        delivery_id, "other", SCOPE["container_ref"], result, reservation=reservation, registry=registry
    )
    mismatched = json.loads(json.dumps(result))
    mismatched["deliveries"][0]["recipient_endpoint_id"] = (
        "relay-session-" + "f" * 32
    )
    assert not codex_wake.correlate_codex_relay_wake_claim(
        delivery_id, "target", SCOPE["container_ref"], mismatched,
        reservation=reservation, registry=registry,
    )
    invalid_attempt = json.loads(json.dumps(result))
    invalid_attempt["deliveries"][0]["attempts"] = True
    assert not codex_wake.correlate_codex_relay_wake_claim(
        delivery_id, "target", SCOPE["container_ref"], invalid_attempt,
        reservation=reservation, registry=registry,
    )
    ambiguous = {**result, "deliveries": [delivery, dict(delivery)]}
    assert not codex_wake.correlate_codex_relay_wake_claim(
        delivery_id, "target", SCOPE["container_ref"], ambiguous,
        reservation=reservation, registry=registry,
    )
    assert codex_wake.correlate_codex_relay_wake_claim(
        delivery_id, "target", SCOPE["container_ref"], result,
        reservation=reservation, registry=registry,
    )
    assert registry.snapshot(endpoint_id).correlated_claim_attempts == 1
    assert not registry.correlate_claim(
        delivery_id=delivery_id,
        recipient_endpoint_id=endpoint_id,
        session_ref="target",
        container_ref=SCOPE["container_ref"],
        attempts=2,
        expected_generation=reservation.generation,
    )

@pytest.mark.parametrize("force_initial_refusal", [False, True], ids=["unforced", "forced-late-begin"])
def test_http_reconciliation_prunes_full_registry_and_wakes_replacement_once(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path, force_initial_refusal, record_property,
) -> None:
    import time
    from contextlib import contextmanager
    from sqlalchemy import select
    import storage.sqlite_relay as sqlite_relay
    from dataclasses import asdict
    from core.codex_wake import MAX_RESERVATIONS
    from core.errors import ImmediateTransactionBusyError
    from storage.sqlite_schema import (
        RelayMessageRecord, RelayDeliveryRecord, RelaySessionRecord,
        RelaySessionWorkRefRecord, RelayEndpointGenerationRecord,
        RelayCodexWakeStateRecord, RelayCodexWakeReservationRecord,
    )

    native_sleep = time.sleep
    clock = [datetime(2030, 1, 1, tzinfo=timezone.utc)]

    def controlled_now(value=None):
        current = value or clock[0]
        return (
            current
            if current.tzinfo is not None
            else current.replace(tzinfo=timezone.utc)
        )

    monkeypatch.setattr(sqlite_relay, "_now", controlled_now)
    storage = client.app.state.pallium_service._storage
    relay = RelayService(storage)
    registry = CodexWakeRegistry()
    app = FastAPI()
    app.include_router(build_router(
        client.app.state.pallium_service,
        relay_storage=storage,
        codex_wake_registry=registry,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route = TestClient(app)
    scope = {"container_ref": "git:example.test/real-reconcile"}
    assert route.post(
        "/relay/turn",
        json={"runtime": "claude-code", "session_ref": "sender", **scope},
    ).status_code == 200
    endpoints = {}
    for name in ("delivered", "expired", "pending", "claimed", "lease"):
        response = route.post(
            "/relay/turn",
            json={"runtime": "codex", "session_ref": name, **scope},
        )
        assert response.status_code == 200
        endpoints[name] = response.json()["session"]["endpoint_id"]

    def authority():
        values = []
        with storage._relay_engine.connect() as db:
            for model in (RelayMessageRecord, RelayDeliveryRecord, RelaySessionRecord,
                          RelaySessionWorkRefRecord, RelayEndpointGenerationRecord,
                          RelayCodexWakeStateRecord, RelayCodexWakeReservationRecord):
                columns = [column for column in model.__table__.columns
                           if column.name not in {"trace_version", "trace_truncated", "trace_pruned"}]
                values.append(tuple(db.execute(select(*columns).order_by(
                    *model.__table__.primary_key.columns)).all()))
        return tuple(values), tuple(native_prompts)

    def send(name: str, *, expiry=None, retry_busy=False, retry_deadline=None) -> dict:
        body = {
            "sender_runtime": "claude-code",
            "sender_session_ref": "sender",
            "recipient": f"codex:{name}",
            "payload": name,
            **scope,
        }
        if expiry is not None:
            body["expires_in_seconds"] = expiry
        else:
            body["expires_in_seconds"] = None
        if not retry_busy:
            response = route.post("/relay/messages", json=body)
            assert response.status_code == 200, response.text
            return response.json()

        begin, original_send = storage._begin_relay_immediate, storage.relay_send
        local, attempts = threading.local(), []

        def observe_send(*args, **kwargs):
            local.active = True
            try:
                return original_send(*args, **kwargs)
            finally:
                local.active = False

        @contextmanager
        def observe_begin():
            if not getattr(local, "active", False):
                with begin() as db:
                    yield db
                return
            attempt = {"acquired": False}
            attempts.append(attempt)
            try:
                with begin() as db:
                    attempt["acquired"] = True
                    yield db
            except BaseException as error:
                attempt["error"] = error
                raise

        before = authority()
        with monkeypatch.context() as admission:
            admission.setattr(storage, "relay_send", observe_send)
            admission.setattr(storage, "_begin_relay_immediate", observe_begin)
            deadline = retry_deadline if retry_deadline is not None else time.monotonic() + 5
            response = route.post("/relay/messages", json=body)
            expected_attempts = 1
            if response.status_code == 503:
                assert len(attempts) == 1 and attempts[0]["acquired"] is False
                assert type(attempts[0].get("error")) is ImmediateTransactionBusyError
                assert response.json() == {"detail": {"code": "relay_busy", "retryable": True}}
                assert authority() == before
                delay = response.headers.get("Retry-After", "")
                assert delay.isascii() and delay.isdecimal()
                assert 0 < int(delay) < deadline - time.monotonic()
                native_sleep(int(delay))
                assert time.monotonic() < deadline
                assert authority() == before
                response = route.post("/relay/messages", json=body)
                expected_attempts = 2
            assert len(attempts) == expected_attempts
            assert attempts[-1]["acquired"] is True and "error" not in attempts[-1]
        assert response.status_code == 200, response.text
        return response.json()

    old = clock[0] - timedelta(seconds=120)
    clock[0] = old
    messages = {"expired": send("expired", expiry=60), "lease": send("lease")}
    lease_claim = route.post(
        "/relay/turn",
        json={"runtime": "codex", "session_ref": "lease", **scope},
    )
    assert lease_claim.status_code == 200
    clock[0] = old + timedelta(seconds=120)
    messages.update({name: send(name) for name in ("delivered", "pending", "claimed")})
    delivered_claim = route.post(
        "/relay/turn",
        json={"runtime": "codex", "session_ref": "delivered", **scope},
    ).json()["deliveries"][0]
    assert route.post(
        "/relay/deliveries/ack",
        json={
            "delivery_id": delivered_claim["delivery_id"],
            "claim_token": delivered_claim["claim_token"],
            **scope,
        },
    ).status_code == 200
    assert route.post(
        "/relay/turn",
        json={"runtime": "codex", "session_ref": "claimed", **scope},
    ).status_code == 200

    for name, message in messages.items():
        assert registry.reserve(
            recipient_endpoint_id=endpoints[name],
            delivery_id=message["deliveries"][0]["delivery_id"],
            session_ref=name,
            container_ref=scope["container_ref"],
        ) is not None
    orphan_index = 0
    while len(registry.reservations()) < MAX_RESERVATIONS:
        assert registry.reserve(
            recipient_endpoint_id=f"relay-session-{orphan_index:032x}",
            delivery_id=f"relay-delivery-{orphan_index:032x}",
            session_ref=f"orphan-{orphan_index}",
            container_ref=scope["container_ref"],
        ) is not None
        orphan_index += 1
    assert registry.reserve(
        recipient_endpoint_id="relay-session-" + "f" * 32,
        delivery_id="relay-delivery-" + "f" * 32,
        session_ref="over-capacity",
        container_ref=scope["container_ref"],
    ) is None

    state_dir = tmp_path / "persisted-capacity"
    state_dir.mkdir()
    def legacy_row(item):
        row = asdict(replace(item, outcome="reserved") if item.outcome == "prepared" else item)
        row.pop("retry_not_before", None)
        return row
    (state_dir / "reservations.json").write_text(
        json.dumps(
            {
                "version": 2,
                "reservations": [
                    legacy_row(item) for item in registry.reservations()
                ],
            },
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    registry = _sqlite_wake_registry(storage, state_dir)
    assert registry.usable and len(registry.reservations()) == MAX_RESERVATIONS
    recovered_app = FastAPI()
    recovered_app.include_router(build_router(
        client.app.state.pallium_service,
        relay_storage=storage,
        codex_wake_registry=registry,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route = TestClient(recovered_app)
    workers = []
    native_prompts = []
    resumed = None
    launch_fences = []
    replacement_delivery_id = None

    def schedule(result, wake_scope, **kwargs):
        nonlocal replacement_delivery_id
        if force_initial_refusal and replacement_delivery_id is None:
            delivery = result["deliveries"][0]
            if delivery["recipient_endpoint_id"] == endpoints["delivered"]:
                replacement_delivery_id = delivery["delivery_id"]
        worker = codex_wake.schedule_codex_relay_wake(
            result, wake_scope, **kwargs
        )
        workers.append(worker)
        return worker

    def launch(session_ref, prompt):
        if resumed is not None:
            launch_fences.append(registry.snapshot(resumed.recipient_endpoint_id))
        native_prompts.append((session_ref, prompt))
        return None, ("queued", None, 0)

    monkeypatch.setattr("app.dependencies.schedule_codex_relay_wake", schedule)
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    monkeypatch.setattr(codex_wake, "_start_launch", launch)
    from app.dependencies import recover_expired_relay_wakes

    recover_expired_relay_wakes(
        relay, ClaudeWakeRegistry(), codex_registry=registry
    )
    assert native_prompts == []
    assert {item.delivery_id for item in registry.reservations()} == {
        messages[name]["deliveries"][0]["delivery_id"]
        for name in ("pending", "claimed", "lease")
    }
    assert len(_sqlite_wake_registry(storage, state_dir).reservations()) == 3
    expected_states = {"pending": "pending", "claimed": "claimed", "lease": "claimed"}
    for name, expected in expected_states.items():
        status = route.get(
            f"/relay/messages/{messages[name]['message_id']}", params=scope
        )
        assert status.status_code == 200
        assert status.json()["deliveries"][0]["state"] == expected

    transition = storage.relay_codex_wake_transition
    begin = storage._begin_relay_immediate
    observed = threading.local()
    native_attempts = []
    forced_refusal = None
    schedule_reserved = codex_wake._schedule_reserved_codex_relay_wake
    scheduled_workers = []

    def observe_schedule(reservation, wake_registry, **kwargs):
        worker = schedule_reserved(reservation, wake_registry, **kwargs)
        scheduled_workers.append((reservation, worker))
        return worker

    def settle_scheduled_workers():
        for _, worker in scheduled_workers:
            if worker is not None:
                worker.join(timeout=max(0, deadline - time.monotonic()))
        assert all(worker is None or not worker.is_alive() for _, worker in scheduled_workers)

    def observe_transition(*, operation, **kwargs):
        if operation != "begin_native_attempt":
            return transition(operation=operation, **kwargs)
        attempt = {"reservation": kwargs["reservation"], "entered": False}
        if force_initial_refusal:
            attempt["worker"] = threading.current_thread()
        native_attempts.append(attempt)
        observed.attempt = attempt
        try:
            return transition(operation=operation, **kwargs)
        finally:
            del observed.attempt

    @contextmanager
    def observe_begin():
        nonlocal forced_refusal
        attempt = getattr(observed, "attempt", None)
        try:
            if force_initial_refusal and forced_refusal is None and attempt is not None:
                reservation = attempt["reservation"]
                if (reservation.recipient_endpoint_id, reservation.delivery_id,
                        reservation.session_ref, reservation.container_ref) == (
                    endpoints["delivered"], replacement_delivery_id, "delivered", scope["container_ref"],
                ):
                    forced_refusal = ImmediateTransactionBusyError(
                        "controlled replacement admission refusal", acquisition_stage="late_begin",
                    )
                    raise forced_refusal
            with begin() as db:
                if attempt is not None:
                    attempt["entered"] = True
                yield db
        except ImmediateTransactionBusyError as error:
            if attempt is not None:
                attempt["error"] = error
            raise

    if force_initial_refusal:
        deadline = time.monotonic() + 5
        monkeypatch.setattr(codex_wake, "_schedule_reserved_codex_relay_wake", observe_schedule)
        monkeypatch.setattr(storage, "relay_codex_wake_transition", observe_transition)
        monkeypatch.setattr(storage, "_begin_relay_immediate", observe_begin)

    try:
        with monkeypatch.context() as admission:
            if not force_initial_refusal:
                admission.setattr(storage, "relay_codex_wake_transition", observe_transition)
                admission.setattr(storage, "_begin_relay_immediate", observe_begin)
            replacement = send("delivered")
            if force_initial_refusal:
                settle_scheduled_workers()
            else:
                queued_behind_it = send("delivered", retry_busy=True)
                deadline = time.monotonic() + 2
                for worker in workers:
                    if worker is not None:
                        worker.join(timeout=max(0, deadline - time.monotonic()))
                        assert not worker.is_alive()
        if force_initial_refusal:
            assert forced_refusal is not None and not native_prompts
        wake_path = "direct"
        if not native_prompts:
            attempt, = native_attempts
            error = attempt.get("error")
            assert not attempt["entered"]
            assert type(error) is ImmediateTransactionBusyError and error.acquisition_stage == "late_begin"
            assert not force_initial_refusal or error is forced_refusal
            prepared = attempt["reservation"]
            assert (prepared.recipient_endpoint_id, prepared.delivery_id) == (
                endpoints["delivered"], replacement["deliveries"][0]["delivery_id"],
            )
            assert (prepared.session_ref, prepared.container_ref) == ("delivered", scope["container_ref"])
            assert prepared.outcome == "prepared"
            assert prepared.correlated_claim_attempts is None and prepared.retry_not_before is None
            assert registry.snapshot(endpoints["delivered"]) == prepared
            if force_initial_refusal:
                (initial_reservation, initial_worker), = scheduled_workers
                assert initial_reservation == prepared and initial_worker is not None
                assert attempt["worker"] is initial_worker
            pending = route.get(f"/relay/messages/{replacement['message_id']}", params=scope)
            assert pending.status_code == 200, pending.text
            delivery, = pending.json()["deliveries"]
            assert (delivery["delivery_id"], delivery["state"], delivery["attempts"]) == (
                prepared.delivery_id, "pending", 0,
            )

            recovery_index = len(scheduled_workers)
            resumed = prepared
            assert time.monotonic() < deadline
            try:
                with monkeypatch.context() as recovery:
                    if not force_initial_refusal:
                        recovery.setattr(codex_wake, "_schedule_reserved_codex_relay_wake", observe_schedule)
                    assert codex_wake.reconcile_codex_relay_wake_reservations(
                        relay, registry=registry, reservations=(prepared,),
                    ) == 1
            finally:
                settle_scheduled_workers()
            (scheduled, worker), = scheduled_workers[recovery_index:]
            assert scheduled == prepared and worker is not None
            assert not worker.is_alive() and time.monotonic() < deadline
            spent, = launch_fences
            assert spent is not None and spent.retry_not_before is not None
            assert spent == replace(prepared, outcome="uncertain", retry_not_before=spent.retry_not_before)
            if force_initial_refusal:
                assert worker is not initial_worker
                _, recovered_attempt = native_attempts
                assert recovered_attempt == {"reservation": prepared, "entered": True, "worker": worker}
            wake_path = "forced-recovery" if force_initial_refusal else "natural-recovery"
        assert len(native_prompts) == 1
        assert native_prompts[0] == (
            "delivered",
            codex_wake._wake_prompt(replacement["deliveries"][0]["delivery_id"]),
        )
        assert registry.snapshot(endpoints["delivered"]).delivery_id == (
            replacement["deliveries"][0]["delivery_id"]
        )
        if force_initial_refusal:
            settled_fence = registry.snapshot(endpoints["delivered"])
            assert settled_fence in (spent, replace(spent, outcome="accepted"))
            queued_behind_it = send("delivered", retry_busy=True, retry_deadline=deadline)
            settle_scheduled_workers()
            assert time.monotonic() < deadline
            assert len(scheduled_workers) == len(native_attempts) == 2
            assert len(native_prompts) == 1
            assert registry.snapshot(endpoints["delivered"]) == settled_fence
        queued_status = route.get(
            f"/relay/messages/{queued_behind_it['message_id']}", params=scope
        )
        assert queued_status.status_code == 200
        assert queued_status.json()["deliveries"][0]["state"] == "pending"
        record_property("replacement_wake_path", wake_path)
    finally:
        if force_initial_refusal:
            settle_scheduled_workers()
        else:
            for worker in workers:
                if worker is not None:
                    worker.join()

def test_reconciliation_generation_cas_preserves_newer_fence(tmp_path) -> None:
    registry = CodexWakeRegistry()
    endpoint_id = "relay-session-" + "a" * 32
    old = registry.reserve(
        recipient_endpoint_id=endpoint_id,
        delivery_id="relay-delivery-" + "1" * 32,
        session_ref="target",
        container_ref=SCOPE["container_ref"],
    )
    assert old is not None
    replacement = []

    class Relay:
        def codex_wake_reservation_state(self, *, delivery_id):
            assert registry.release_generation(old)
            replacement.append(registry.reserve(
                recipient_endpoint_id=endpoint_id,
                delivery_id="relay-delivery-" + "2" * 32,
                session_ref="target",
                container_ref=SCOPE["container_ref"],
            ))
            return {
                "delivery_id": delivery_id,
                "recipient_endpoint_id": endpoint_id,
                "state": "delivered",
            }

    assert codex_wake.reconcile_codex_relay_wake_reservations(
        Relay(), registry=registry, reservations=(old,)
    ) == 0
    assert replacement[0] is not None
    assert registry.snapshot(endpoint_id) == replacement[0]

def test_reconciliation_sqlite_failure_retains_fences_and_schedule(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    from contextlib import contextmanager
    from sqlalchemy.exc import OperationalError

    storage = client.app.state.pallium_service._storage
    relay = RelayService(storage)
    registry = _sqlite_wake_registry(storage, tmp_path / "legacy")
    reservations = []
    for index in range(2):
        sender, target = f"sender-{index}", f"target-{index}"
        relay.turn(runtime="claude-code", session_ref=sender, **SCOPE)
        endpoint = relay.turn(runtime="codex", session_ref=target, **SCOPE)
        sent = relay.send(
            sender_runtime="claude-code", sender_session_ref=sender,
            recipient=f"codex:{target}", payload=f"delivered-{index}", **SCOPE,
        )
        delivery = sent["deliveries"][0]
        item = registry.reserve(
            recipient_endpoint_id=endpoint["session"]["endpoint_id"],
            delivery_id=delivery["delivery_id"], session_ref=target,
            container_ref=SCOPE["container_ref"],
        )
        assert item is not None
        claim = relay.turn(runtime="codex", session_ref=target, **SCOPE)["deliveries"][0]
        relay.acknowledge(
            delivery_id=claim["delivery_id"], claim_token=claim["claim_token"],
            container_ref=SCOPE["container_ref"],
        )
        reservations.append(item)

    first = reservations[0]
    wake_key = (id(registry), first.session_ref, first.container_ref)
    codex_wake._scheduled_delivery_ids.add(first.delivery_id)
    codex_wake._scheduled_session_delivery_ids[wake_key] = first.delivery_id
    codex_wake._scheduled_session_generations[wake_key] = first.generation
    codex_wake._scheduled_session_attempt_ids[wake_key] = (
        "relay-activation-" + "a" * 32
    )
    original = storage._begin_relay_immediate

    @contextmanager
    def fail_before_commit():
        with original() as session:
            yield session
            raise OperationalError(
                "COMMIT", {}, Exception("injected rollback"),
            )

    monkeypatch.setattr(storage, "_begin_relay_immediate", fail_before_commit)
    monkeypatch.setattr(
        codex_wake, "_schedule_reserved_codex_relay_wake",
        lambda *_args, **_kwargs: pytest.fail("failed reconciliation scheduled a wake"),
    )
    assert codex_wake.reconcile_codex_relay_wake_reservations(
        relay, registry=registry,
    ) == 0
    monkeypatch.setattr(storage, "_begin_relay_immediate", original)

    assert registry.usable
    assert registry.reservations() == tuple(reservations)
    assert _sqlite_wake_registry(storage).reservations() == tuple(reservations)
    assert codex_wake._scheduled_delivery_ids == {first.delivery_id}
    assert codex_wake._scheduled_session_delivery_ids[wake_key] == first.delivery_id
    assert codex_wake._scheduled_session_generations[wake_key] == first.generation

@pytest.mark.parametrize("terminal_state", ["delivered", "suppressed"])
def test_schedule_replaces_only_definitively_stale_endpoint_fence(
    monkeypatch, terminal_state: str,
) -> None:
    registry = CodexWakeRegistry()
    endpoint_id = "relay-session-" + "a" * 32
    old = registry.reserve(
        recipient_endpoint_id=endpoint_id,
        delivery_id="relay-delivery-" + "0" * 32,
        session_ref="target-session",
        container_ref=SCOPE["container_ref"],
    )
    assert old is not None
    new = _delivery("relay-delivery-" + "1" * 32)

    class Relay:
        def codex_wake_reservation_state(self, *, delivery_id):
            assert delivery_id == old.delivery_id
            return {
                "delivery_id": delivery_id,
                "recipient_endpoint_id": endpoint_id,
                "state": terminal_state,
            }

        def pending_candidate(self, **kwargs):
            return {
                "delivery_id": kwargs["delivery_id"],
                "recipient_endpoint_id": endpoint_id,
                "state": "pending",
            }

    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    with patch(
        "app.codex_wake._start_launch", return_value=(None, ("queued", None, 0))
    ) as wake:
        worker = codex_wake.schedule_codex_relay_wake(
            new, SCOPE, relay_service=Relay(), registry=registry
        )
        assert worker is not None
        worker.join(timeout=2)
        assert not worker.is_alive()
    wake.assert_called_once_with(
        "target-session", codex_wake._wake_prompt(new["deliveries"][0]["delivery_id"])
    )
    current = registry.snapshot(endpoint_id)
    assert current is not None
    assert current.delivery_id == new["deliveries"][0]["delivery_id"]
    assert current.outcome == "accepted"


def test_schedule_retains_active_claim_fence_without_second_wake() -> None:
    registry = CodexWakeRegistry()
    endpoint_id = "relay-session-" + "a" * 32
    old = registry.reserve(
        recipient_endpoint_id=endpoint_id,
        delivery_id="relay-delivery-" + "0" * 32,
        session_ref="target-session",
        container_ref=SCOPE["container_ref"],
    )
    assert old is not None

    class Relay:
        def codex_wake_reservation_state(self, *, delivery_id):
            return {
                "delivery_id": delivery_id,
                "recipient_endpoint_id": endpoint_id,
                "state": "claimed",
            }

    with patch("app.codex_wake.threading.Thread") as thread:
        assert codex_wake.schedule_codex_relay_wake(
            _delivery("relay-delivery-" + "1" * 32),
            SCOPE,
            relay_service=Relay(),
            registry=registry,
        ) is None
    thread.assert_not_called()
    assert registry.snapshot(endpoint_id) == old


def test_queue_writes_once_from_neutral_codex_home(tmp_path) -> None:
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    process = MagicMock(returncode=0)
    process.communicate.return_value = (None, "")
    prompt = codex_wake._wake_prompt() + " →"
    with patch("app.codex_wake._codex_home", return_value=codex_home), patch(
        "app.codex_wake._popen", return_value=process,
    ) as popen:
        assert codex_wake._launch("target-session", prompt) == "queued"
    assert popen.call_args.args[0] == [
        codex_wake._codex_executable(), "queue", "--profile", "pallium-relay",
        "--thread", "target-session", "--message", prompt,
    ]
    assert popen.call_args.kwargs["cwd"] == str(codex_home)
    assert popen.call_args.kwargs["stdin"] is subprocess.DEVNULL
    assert popen.call_args.kwargs["stdout"] is subprocess.DEVNULL
    assert popen.call_args.kwargs["stderr"] is subprocess.PIPE
    assert popen.call_args.kwargs["encoding"] == "utf-8"
    assert popen.call_args.kwargs["errors"] == "replace"
    process.communicate.assert_called_once_with(timeout=30)


def test_queue_failure(tmp_path) -> None:
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    process = MagicMock(returncode=1)
    process.communicate.return_value = (None, "queue rejected")
    with patch("app.codex_wake._codex_home", return_value=codex_home), patch(
        "app.codex_wake._popen", return_value=process,
    ):
        assert codex_wake._launch("target-session", "wake") == "failed"


def test_queue_timeout_is_ambiguous(tmp_path) -> None:
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    process = MagicMock()
    process.communicate.side_effect = [
        subprocess.TimeoutExpired([], 30),
        subprocess.TimeoutExpired([], 30),
    ]
    with patch("app.codex_wake._codex_home", return_value=codex_home), patch(
        "app.codex_wake._popen", return_value=process,
    ):
        assert codex_wake._launch("target-session", "wake") == "ambiguous"
    process.kill.assert_called_once_with()
    assert [item.kwargs for item in process.communicate.call_args_list] == [
        {"timeout": 30}, {"timeout": 30},
    ]
    process.wait.assert_called_once_with(timeout=30)


_DIAGNOSTIC_FIXTURE_PATH = "fixtures/glyph"


@pytest.mark.parametrize(
    ("exit_code", "stderr", "category", "private_text"),
    (
        (None, None, "empty", ()),
        (0, "", "empty", ()),
        (None, b"usage: codex " + b"x" * 3000, "cli_usage", ("x" * 100,)),
        (7, b"x" * 2048 + b" usage: codex", "other", ("x" * 100,)),
        (
            0, b"\xffSAMPLE " + _DIAGNOSTIC_FIXTURE_PATH.encode("ascii") + "/秘密".encode(), "other",
            ("SAMPLE", _DIAGNOSTIC_FIXTURE_PATH, "秘密"),
        ),
        (7, "connection refused SAMPLE", "transport", ("connection refused", "SAMPLE")),
    ),
)
def test_timeout_logs_pre_cleanup_exit_and_safe_partial_stderr(
    caplog: pytest.LogCaptureFixture,
    exit_code: int | None,
    stderr: str | bytes,
    category: str,
    private_text: tuple[str, ...],
) -> None:
    process = MagicMock()
    process.poll.return_value = exit_code
    process.communicate.side_effect = [
        subprocess.TimeoutExpired([], 30, stderr=stderr),
        subprocess.TimeoutExpired([], 30),
    ]

    with caplog.at_level(logging.INFO, logger="app.codex_wake"):
        result = codex_wake._finish_launch(
            (process, None), delivery_id="relay-delivery-" + "a" * 32,
        )

    assert result == ("ambiguous", "timeout", None)
    process.poll.assert_called_once_with()
    process.kill.assert_called_once_with()
    assert [item.kwargs for item in process.communicate.call_args_list] == [
        {"timeout": 30}, {"timeout": 30},
    ]
    assert process.wait.call_count == 1
    assert process.mock_calls.index(call.poll()) < process.mock_calls.index(call.kill())
    message = next(
        record.getMessage() for record in caplog.records
        if record.getMessage().startswith("codex_relay_wake_stderr delivery_ref=")
    )
    expected_exit = exit_code if exit_code is not None else "none"
    assert (
        f"codex_relay_wake_stderr delivery_ref=relay-delivery-{'a' * 32} "
        f"reason=timeout exit_code={expected_exit} category={category}"
    ) == message.split(" structure=", 1)[0]
    assert " structure=" in message
    assert all(text not in message for text in private_text)


@pytest.mark.parametrize("failure", ("poll", "category", "logger"))
def test_timeout_diagnostic_failure_keeps_cleanup_and_ambiguous_result(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    process = MagicMock()
    process.communicate.side_effect = [
        subprocess.TimeoutExpired([], 30, stderr=b"partial"),
        subprocess.TimeoutExpired([], 30),
    ]
    if failure == "poll":
        process.poll.side_effect = RuntimeError("poll failed")
    if failure == "category":
        monkeypatch.setattr(codex_wake, "_stderr_category", lambda _: 1 / 0)
    if failure == "logger":
        monkeypatch.setattr(codex_wake.logger, "info", lambda *_: 1 / 0)

    assert codex_wake._finish_launch(
        (process, None), delivery_id="relay-delivery-" + "b" * 32,
    ) == ("ambiguous", "timeout", None)
    process.kill.assert_called_once_with()
    assert process.communicate.call_count == 2
    process.wait.assert_called_once_with(timeout=30)


def test_timeout_fingerprints_unvalidated_delivery_reference(
    caplog: pytest.LogCaptureFixture,
) -> None:
    process = MagicMock()
    process.poll.return_value = None
    process.communicate.side_effect = [
        subprocess.TimeoutExpired([], 30), subprocess.TimeoutExpired([], 30),
    ]
    delivery_id = f"sample-delivery/{_DIAGNOSTIC_FIXTURE_PATH}"

    with caplog.at_level(logging.INFO, logger="app.codex_wake"):
        codex_wake._finish_launch((process, None), delivery_id=delivery_id)

    message = next(
        record.getMessage() for record in caplog.records
        if record.getMessage().startswith("codex_relay_wake_stderr delivery_ref=")
    )
    assert f"delivery_ref={codex_wake._log_fingerprint(delivery_id)}" in message
    assert delivery_id not in message
    assert "exit_code=none" in message


@pytest.mark.parametrize("error_type", (OSError, ValueError))
def test_post_start_wait_failure_kills_and_reaps_bounded(error_type) -> None:
    process = MagicMock()
    process.communicate.side_effect = [
        error_type("wait failed"), error_type("cleanup failed"),
    ]

    assert codex_wake._finish_launch((process, None)) == (
        "ambiguous", "post_start_error", None,
    )
    process.kill.assert_called_once()
    assert [item.kwargs for item in process.communicate.call_args_list] == [
        {"timeout": 30}, {"timeout": 30},
    ]
    process.wait.assert_called_once_with(timeout=30)


@pytest.mark.parametrize(
    "wait_error_type", (subprocess.TimeoutExpired, OSError, ValueError),
)
def test_post_start_cleanup_exceptions_preserve_uncertain_reservation(
    monkeypatch, wait_error_type,
) -> None:
    registry = CodexWakeRegistry()
    endpoint_id = "relay-session-" + "b" * 32
    reservation = registry.reserve(
        recipient_endpoint_id=endpoint_id,
        delivery_id="delivery-post-start-cleanup",
        session_ref="target-session",
        container_ref=SCOPE["container_ref"],
    )
    assert reservation is not None
    process = MagicMock()
    process.kill.side_effect = ValueError("kill failed")
    process.communicate.side_effect = [
        OSError("wait failed"), subprocess.TimeoutExpired([], 30),
    ]
    process.wait.side_effect = (
        subprocess.TimeoutExpired([], 30)
        if wait_error_type is subprocess.TimeoutExpired
        else wait_error_type("reap failed")
    )
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    with patch("app.codex_wake._start_launch", return_value=(process, None)):
        codex_wake._wake_after_debounce(reservation, registry)

    process.kill.assert_called_once()
    assert process.communicate.call_count == 2
    process.wait.assert_called_once_with(timeout=30)
    retained = registry.snapshot(endpoint_id)
    assert retained is not None
    assert retained.delivery_id == reservation.delivery_id
    assert retained.outcome == "uncertain"


def test_launch_result_classifies_without_exposing_process_details(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    cases = (
        (("queued", None, 0), "accepted", True),
        (("failed", "nonzero_exit", 7), "uncertain", True),
        (("ambiguous", "timeout", None), "uncertain", True),
        (("failed", "os_error", None), "deferred", False),
        (("failed", "value_error", None), "deferred", False),
        (("failed", "invalid_codex_home", None), "deferred", False),
    )
    for index, (native, outcome, retained) in enumerate(cases):
        caplog.clear()
        registry = CodexWakeRegistry()
        endpoint_id = f"relay-session-{index:032x}"
        reservation = registry.reserve(
            recipient_endpoint_id=endpoint_id,
            delivery_id=f"relay-delivery-{index:032x}",
            session_ref=f"session-{index}",
            container_ref="container-秘密",
        )
        assert reservation is not None
        with caplog.at_level(logging.INFO, logger="app.codex_wake"), patch(
            "app.codex_wake._start_launch", return_value=(None, native),
        ):
            codex_wake._wake_after_debounce(reservation, registry)
        message = next(
            record.getMessage() for record in caplog.records
            if record.getMessage().startswith("codex_relay_wake delivery_ref=")
        )
        assert f"outcome={outcome}" in message
        assert "秘密" not in message
        assert registry.reserved(endpoint_id) is retained


@pytest.mark.parametrize(
    ("stderr", "category", "private_text"),
    (
        ("", "empty", ()),
        ("usage: codex queue", "cli_usage", ("usage:",)),
        ("thread not found", "thread_unavailable", ("thread not found",)),
        ("connection refused", "transport", ("connection refused",)),
        (
            f"SAMPLE raw stderr {_DIAGNOSTIC_FIXTURE_PATH}/秘密/" + "x" * 4096,
            "other",
            ("SAMPLE", "raw stderr", _DIAGNOSTIC_FIXTURE_PATH, "秘密", "x" * 2048),
        ),
        (f"�SAMPLE {_DIAGNOSTIC_FIXTURE_PATH}/秘密", "other", ("�", "SAMPLE", _DIAGNOSTIC_FIXTURE_PATH, "秘密")),
    ),
)
def test_nonzero_exit_logs_safe_stderr_category_and_retains_fence(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stderr: str,
    category: str,
    private_text: tuple[str, ...],
) -> None:
    registry = CodexWakeRegistry()
    endpoint_id = "relay-session-" + "7" * 32
    reservation = registry.reserve(
        recipient_endpoint_id=endpoint_id,
        delivery_id="relay-delivery-" + "7" * 32,
        session_ref="target-session",
        container_ref=SCOPE["container_ref"],
    )
    assert reservation is not None
    process = MagicMock(returncode=7)
    process.communicate.return_value = (None, stderr)
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)

    with caplog.at_level(logging.INFO, logger="app.codex_wake"), patch(
        "app.codex_wake._start_launch", return_value=(process, None),
    ) as start_launch:
        codex_wake._wake_after_debounce(reservation, registry)

    messages = [record.getMessage() for record in caplog.records]
    message = next(
        item for item in messages
        if item.startswith("codex_relay_wake delivery_ref=")
    )
    assert "outcome=uncertain reason=nonzero_exit exit_code=7" in message
    stderr_message = next(
        item for item in messages
        if item.startswith("codex_relay_wake_stderr delivery_ref=")
    )
    assert (
        f"delivery_ref={reservation.delivery_id} exit_code=7 category={category}"
        in stderr_message
    )
    assert all(text not in "\n".join(messages) for text in private_text)
    assert registry.reserved(endpoint_id) is True
    assert registry.snapshot(endpoint_id).outcome == "uncertain"
    start_launch.assert_called_once()
    process.communicate.assert_called_once_with(timeout=30)

@pytest.mark.parametrize(
    ("stderr", "category"),
    (
        ("Error: failed to queue session message: thread/queue/add failed: SAMPLE (code -32600)", "queue_rpc_-32600"),
        ("failed to queue session message: thread/queue/add failed: SAMPLE (code 0)", "queue_rpc_0"),
        ("failed to queue session message: thread/queue/add failed: SAMPLE (code -2147483648)", "queue_rpc_-2147483648"),
        ("failed to queue session message: thread/queue/add failed: SAMPLE (code 2147483647)", "queue_rpc_2147483647"),
        (b"Error: failed to queue session message\n\nCaused by:\n    thread/queue/add failed: SAMPLE \xff (code -32000)\n", "queue_rpc_-32000"),
        (f"failed to queue session message: thread/queue/add transport error: SAMPLE {_DIAGNOSTIC_FIXTURE_PATH}/秘密 (code -1)", "queue_transport"),
        (f"failed to queue session message: thread/queue/add response decode error: SAMPLE {_DIAGNOSTIC_FIXTURE_PATH}/秘密", "queue_decode"),
        ("failed to queue session message: thread/queue/add failed: SAMPLE (code -1), data: {\"example\": \"SAMPLE\"}", "queue_rpc_unknown"),
        ("failed to queue session message: thread/queue/add failed: SAMPLE (code -1), data: \"forged (code -2)\"", "queue_rpc_unknown"),
        ("failed to queue session message: thread/queue/add failed: SAMPLE", "queue_rpc_unknown"),
        ("failed to queue session message: thread/queue/add failed: SAMPLE (code 2147483648)", "queue_rpc_unknown"),
        ("failed to queue session message: thread/queue/add failed: SAMPLE (code -2147483649)", "queue_rpc_unknown"),
        ("failed to queue session message: thread/queue/add failed: SAMPLE (code 10000000000)", "queue_rpc_unknown"),
        ("failed to queue session message: thread/queue/add failed: SAMPLE (code +1)", "queue_rpc_unknown"),
        ("failed to queue session message: thread/queue/add failed: SAMPLE (code 01)", "queue_rpc_unknown"),
        ("failed to queue session message: thread/queue/add failed: SAMPLE (code -0)", "queue_rpc_unknown"),
        ("failed to queue session message: thread/queue/add failed: SAMPLE (code 1.5)", "queue_rpc_unknown"),
        ("failed to queue session message: thread/queue/add failed: SAMPLE\n(code -1)", "queue_rpc_unknown"),
        ("failed to queue session message: thread/queue/add failed: SAMPLE " + "x" * 2048 + " (code -1)", "queue_rpc_unknown"),
        ("failed to queue session message: thread/queue/add failed: SAMPLE ".ljust(2048 - len(" (code -7)"), "x") + " (code -7), data: SAMPLE", "queue_rpc_unknown"),
        (("failed to queue session message: thread/queue/add failed: SAMPLE ".ljust(2048 - len(" (code -7)"), "x") + " (code -7) actual (code -9)").encode(), "queue_rpc_unknown"),
        ("failed to queue session message: thread/read failed: SAMPLE (code -1)", "other"),
        ("unrelated SAMPLE: thread/queue/add failed: SAMPLE (code -1)", "other"),
        ("unrelated SAMPLE\nfailed to queue session message: thread/queue/add failed: SAMPLE (code -1)", "other"),
        ("failed to queue session message: thread/queue/add failed: SAMPLE thread/queue/add transport error: SAMPLE (code -7)", "queue_rpc_-7"),
        (f"failed to queue session message: thread/queue/add failed: usage: SAMPLE {_DIAGNOSTIC_FIXTURE_PATH}/秘密 (code -9)", "queue_rpc_-9"),
    ),
)
def test_queue_error_chain_logs_only_fixed_stage_and_bounded_code(
    tmp_path, monkeypatch, caplog, stderr, category,
) -> None:
    test_nonzero_exit_logs_safe_stderr_category_and_retains_fence(
        tmp_path, monkeypatch, caplog, stderr, category,
        ("SAMPLE", _DIAGNOSTIC_FIXTURE_PATH, "秘密", "thread/queue/add", "failed to queue", "data:", "x" * 100),
    )


@pytest.mark.parametrize(
    ("stderr", "category"),
    (
        (b"failed to queue session message: thread/queue/add failed: SAMPLE (code -32000)", "queue_rpc_-32000"),
        (b"failed to queue session message: thread/queue/add transport error: SAMPLE", "queue_transport"),
        (b"failed to queue session message: thread/queue/add response decode error: SAMPLE", "queue_decode"),
    ),
)
def test_queue_error_chain_timeout_preserves_cleanup_and_ambiguous_result(caplog, stderr, category) -> None:
    test_timeout_logs_pre_cleanup_exit_and_safe_partial_stderr(
        caplog, 1, stderr, category, ("SAMPLE", "thread/queue/add", "failed to queue"),
    )


@pytest.mark.parametrize(
    ("stderr", "category", "outer", "wrapper", "method", "sample", "lines", "prefix"),
    (
        ("Error: failed to find Codex home: SAMPLE", "other", "home", "absent", "absent", "complete", "single", "plain"),
        (f"Error: failed to load config.toml: SAMPLE {_DIAGNOSTIC_FIXTURE_PATH}/".encode("ascii") + b"\xff", "other", "config", "absent", "absent", "complete", "single", "plain"),
        ("Error: cannot queue through an embedded app server while a local app-server daemon is running; remove configuration overrides or use --remote: SAMPLE", "other", "embedded_conflict", "absent", "absent", "complete", "single", "plain"),
        ("Error: the local app-server daemon does not support thread/queue/add; update or restart the local app-server daemon: failed to queue session message: thread/queue/add failed: SAMPLE (code -32601)", "queue_rpc_-32601", "unsupported_local", "present", "present", "complete", "single", "plain"),
        ("Error: the remote app server does not support thread/queue/add; update or restart the remote app server: failed to queue session message: thread/queue/add failed: SAMPLE (code -32600)", "queue_rpc_-32600", "unsupported_remote", "present", "present", "complete", "single", "plain"),
        ("the local app-server daemon does not support thread/queue/add; update or restart the local app-server daemon: unrelated SAMPLE", "other", "unsupported_local", "absent", "present", "complete", "single", "plain"),
        ("the local app-server daemon does not support thread/queue/add; update or restart the local app-server daemon: failed to queue session message: thread/read failed: SAMPLE (code -1)", "other", "unsupported_local", "present", "present", "complete", "single", "plain"),
        ("the local app-server daemon does not support thread/queue/add; update or restart the remote app server: failed to queue session message: thread/queue/add failed: SAMPLE (code -1)", "other", "unknown", "present", "present", "complete", "single", "plain"),
        ("failed to queue session message: thread/queue/add failed: SAMPLE the remote app server does not support thread/queue/add; update or restart the remote app server: forged (code -7)", "queue_rpc_-7", "unknown", "present", "present", "complete", "single", "plain"),
        ("SAMPLE warning\nError: failed to queue session message: thread/queue/add failed: SAMPLE (code -7)\n", "other", "unknown", "present", "present", "complete", "multiple", "plain"),
        ("\x1b[31mError: failed to queue session message: thread/queue/add failed: SAMPLE (code -7)\x1b[0m", "other", "unknown", "present", "present", "complete", "single", "ansi"),
        (b"Error: failed to queue session message\n\nCaused by:\n    thread/queue/add failed: SAMPLE (code -7)\n", "queue_rpc_-7", "unknown", "present", "present", "complete", "multiple", "plain"),
        ("SAMPLE" + "x" * 2048 + "failed to queue session message thread/queue/add", "other", "unknown", "absent", "absent", "truncated", "single", "plain"),
        ("failed to queue session message: thread/queue/add failed: SAMPLE " + "x" * 2048, "queue_rpc_unknown", "unknown", "present", "present", "truncated", "single", "plain"),
        ("Error: failed to queue session message: thread/read failed: SAMPLE (code -1)", "other", "unknown", "present", "absent", "complete", "single", "plain"),
        (f"SAMPLE {_DIAGNOSTIC_FIXTURE_PATH}/秘密", "other", "unknown", "absent", "absent", "complete", "single", "plain"),
    ),
)
def test_queue_stderr_structure_keeps_full_nonzero_fence_and_privacy(
    tmp_path, monkeypatch, caplog, stderr, category, outer, wrapper, method, sample, lines, prefix,
) -> None:
    test_nonzero_exit_logs_safe_stderr_category_and_retains_fence(
        tmp_path, monkeypatch, caplog, stderr, category,
        ("SAMPLE", _DIAGNOSTIC_FIXTURE_PATH, "秘密", "thread/queue/add", "failed to queue", "x" * 100),
    )
    message = next(record.getMessage() for record in caplog.records
                   if record.getMessage().startswith("codex_relay_wake_stderr delivery_ref="))
    assert message.endswith(
        f"structure=outer={outer} wrapper={wrapper} method={method} "
        f"sample={sample} lines={lines} prefix={prefix}"
    )


@pytest.mark.parametrize("stderr", (None, "", b""))
def test_queue_stderr_structure_empty_preserves_timeout_cleanup(caplog, stderr) -> None:
    test_timeout_logs_pre_cleanup_exit_and_safe_partial_stderr(caplog, None, stderr, "empty", ())
    assert any(record.getMessage().endswith("structure=empty") for record in caplog.records)


def test_queue_stderr_structure_hostile_extraction_keeps_full_nonzero_fence(
    tmp_path, monkeypatch, caplog,
) -> None:
    fixture_path = tmp_path / "glyph"
    tail = "秘密"

    class Hostile(str):
        slices = 0

        def __getitem__(self, _):
            self.slices += 1
            if self.slices > 1:
                raise RuntimeError(f"SAMPLE {fixture_path / tail}")
            return "SAMPLE"

    stderr = Hostile("SAMPLE")
    test_nonzero_exit_logs_safe_stderr_category_and_retains_fence(
        tmp_path, monkeypatch, caplog, stderr, "other", ("SAMPLE", str(fixture_path), tail),
    )
    assert stderr.slices == 2
    assert any(record.getMessage().endswith("structure=unknown") for record in caplog.records)


def test_interleaved_wake_logs_correlate_without_free_form_identifiers(
    isolated_codex_registry: CodexWakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session = f"session-sample-{_DIAGNOSTIC_FIXTURE_PATH}-é-" + "x" * 200
    containers = (
        "git:example.test/fixture-one-秘密-SAMPLE_ONE",
        f"{_DIAGNOSTIC_FIXTURE_PATH}/two/秘密/SAMPLE_TWO",
    )
    deliveries = (
        "relay-delivery-" + "a" * 32,
        "relay-delivery-" + "b" * 32,
    )
    workers = []
    unreachable = []
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)

    with patch("app.codex_wake.threading.Thread") as thread:
        thread.side_effect = lambda **kwargs: (
            workers.append(kwargs["args"]),
            _CapturedWakeThread(),
        )[1]
        for delivery_id, container_ref in zip(deliveries, containers):
            result = _delivery(delivery_id)
            result["recipient"] = f"codex:{session}"
            result["deliveries"][0]["recipient_session_ref"] = session
            result["deliveries"][0]["recipient_endpoint_id"] = (
                "relay-session-" + ("a" if delivery_id == deliveries[0] else "b") * 32
            )
            codex_wake.schedule_codex_relay_wake(
                result,
                {"container_ref": container_ref},
                on_unreachable=unreachable.append,
            )

    with caplog.at_level(logging.INFO, logger="app.codex_wake"), patch(
        "app.codex_wake._start_launch",
        side_effect=(
            (None, ("failed", "nonzero_exit", 7)),
            (None, ("ambiguous", "timeout", None)),
        ),
    ):
        for worker in workers:
            codex_wake._wake_after_debounce(*worker)

    messages = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("codex_relay_wake delivery_ref=")
    ]
    assert len(messages) == 2
    assert f"delivery_ref={deliveries[0]}" in messages[0]
    assert f"delivery_ref={deliveries[1]}" in messages[1]
    assert f"session_fp={_log_fp(session)}" in messages[0]
    assert f"session_fp={_log_fp(session)}" in messages[1]
    assert f"container_fp={_log_fp(containers[0])}" in messages[0]
    assert f"container_fp={_log_fp(containers[1])}" in messages[1]
    assert "outcome=uncertain reason=nonzero_exit" in messages[0]
    assert "outcome=uncertain reason=timeout" in messages[1]
    combined = "\n".join(messages)
    assert session not in combined
    assert containers[0] not in combined
    assert containers[1] not in combined
    assert "SAMPLE" not in combined
    assert unreachable == []
    assert codex_wake._scheduled_delivery_ids == set(deliveries)
    assert isolated_codex_registry.reserved("relay-session-" + "a" * 32)
    assert isolated_codex_registry.reserved("relay-session-" + "b" * 32)

@pytest.mark.parametrize("kind", ["missing", "file"])
def test_missing_or_non_directory_neutral_cwd_does_not_spawn(monkeypatch, tmp_path, kind) -> None:
    home = tmp_path / "home"
    home.mkdir()
    codex_home = home / ".codex"
    if kind == "file":
        codex_home.write_text("x", encoding="utf-8")
    monkeypatch.setattr(codex_wake.Path, "home", classmethod(lambda cls: home))
    with patch("app.codex_wake.subprocess.run") as run:
        assert codex_wake._launch("target-session", "wake") == "failed"
    run.assert_not_called()

# Only the synthetic roots carry Windows path grammar.
@pytest.mark.parametrize("root", ["//fixture.invalid/share", "//?/Z:/", "//./Z:/"], ids=["unc", "extended", "device"])
def test_windows_unsafe_neutral_cwd_does_not_spawn(monkeypatch, root) -> None:
    import ntpath
    from pathlib import PureWindowsPath

    home = PureWindowsPath("Z:/fixture-home")
    candidate = home / ".codex"
    service_cwd = PureWindowsPath("Z:/service-checkout")
    target = PureWindowsPath(root) / home.name / ".codex"
    monkeypatch.setattr(codex_wake, "os", SimpleNamespace(name="nt", path=ntpath))
    monkeypatch.setattr(codex_wake, "_windows_drive_is_local", lambda _: True)
    monkeypatch.setattr(codex_wake.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(codex_wake.Path, "cwd", classmethod(lambda cls: service_cwd))
    monkeypatch.setattr(
        PureWindowsPath, "resolve", lambda path: target if path == candidate else path,
        raising=False,
    )

    is_local = codex_wake._is_local_absolute_path
    checks = []

    def check_local(path):
        accepted = is_local(path)
        checks.append((path, accepted))
        return accepted

    monkeypatch.setattr(codex_wake, "_is_local_absolute_path", check_local)
    with patch.object(codex_wake, "_popen") as popen:
        assert codex_wake._start_launch("target-session", "wake") == (
            None, ("failed", "invalid_codex_home", None),
        )

    assert target.is_absolute()
    assert checks == [(candidate, True), (target, False)]
    assert checks[1][0] is target
    popen.assert_not_called()


def test_windows_remote_drive_neutral_cwd_does_not_spawn(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(codex_wake.os, "name", "nt")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(codex_wake.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(codex_wake.Path, "resolve", lambda self: self)
    monkeypatch.setattr(codex_wake.os.path, "splitdrive", lambda _: ("Z:", "\\.codex"))
    monkeypatch.setattr(codex_wake, "_windows_drive_is_local", lambda _: False)
    with patch("app.codex_wake.subprocess.run") as run:
        assert codex_wake._launch("target-session", "wake") == "failed"
    run.assert_not_called()

@pytest.mark.parametrize("home", [codex_wake.Path("relative-home")])
def test_relative_neutral_cwd_does_not_spawn(monkeypatch, home) -> None:
    monkeypatch.setattr(codex_wake.Path, "home", classmethod(lambda cls: home))
    with patch("app.codex_wake.subprocess.run") as run:
        assert codex_wake._launch("target-session", "wake") == "failed"
    run.assert_not_called()


def test_neutral_cwd_redirected_into_service_checkout_does_not_spawn(
    monkeypatch, tmp_path,
) -> None:
    home = tmp_path / "home"
    codex_home = home / ".codex"
    service_cwd = tmp_path / "service-checkout"
    codex_home.mkdir(parents=True)
    service_cwd.mkdir()
    monkeypatch.setattr(codex_wake.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(
        codex_wake.Path, "cwd", classmethod(lambda cls: service_cwd),
    )
    monkeypatch.setattr(
        codex_wake.Path,
        "resolve",
        lambda self: service_cwd if self.name == ".codex" else self,
    )
    with patch("app.codex_wake.subprocess.run") as run:
        assert codex_wake._launch("target-session", "wake") == "failed"
    run.assert_not_called()


def test_neutral_cwd_resolution_error_does_not_spawn() -> None:
    with patch("app.codex_wake.Path.home", side_effect=OSError("unavailable")), patch(
        "app.codex_wake.subprocess.run",
    ) as run:
        assert codex_wake._launch("target-session", "wake") == "failed"
    run.assert_not_called()


def test_wake_defers_claim_until_turn_execution() -> None:
    with patch(
        "app.codex_wake._launch_result", return_value=("queued", None, 0)
    ) as launch:
        codex_wake._wake("target-session")
    launch.assert_called_once_with("target-session", codex_wake._wake_prompt())

def test_windows_resolver_survives_service_path_without_codex(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(codex_wake.os, "name", "nt")
    monkeypatch.setattr(codex_wake, "Path", type(tmp_path))
    monkeypatch.setattr(codex_wake.shutil, "which", lambda _: None)
    monkeypatch.delenv("CODEX_CLI_PATH", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    install_root = tmp_path / "OpenAI" / "Codex" / "bin"
    old = install_root / "old" / "codex.exe"
    current = install_root / "current" / "codex.exe"
    old.parent.mkdir(parents=True)
    current.parent.mkdir(parents=True)
    old.write_text("old", encoding="utf-8")
    current.write_text("current", encoding="utf-8")
    os.utime(old, (100, 100))
    os.utime(current, (200, 200))

    assert codex_wake._codex_executable() == str(current)
    monkeypatch.setenv("CODEX_CLI_PATH", str(old))
    assert codex_wake._codex_executable() == str(old)
    old.unlink()
    current.unlink()
    assert codex_wake._codex_executable() == "codex.exe"


def test_thread_start_failure_releases_reservation(
    isolated_codex_registry: CodexWakeRegistry,
) -> None:
    endpoint_id = _delivery()["deliveries"][0]["recipient_endpoint_id"]
    with patch("app.codex_wake.threading.Thread") as thread:
        thread.return_value.start.side_effect = RuntimeError("thread unavailable")
        assert codex_wake.schedule_codex_relay_wake(
            _delivery(), SCOPE, registry=isolated_codex_registry,
        ) is None
    assert not isolated_codex_registry.reserved(endpoint_id)


def test_alias_and_exact_selectors_start_one_child() -> None:
    with patch("app.codex_wake.threading.Thread") as thread:
        _schedule(_delivery())
        _schedule({**_delivery("delivery-2"), "recipient": "codex:@fixture-peer"})
    assert thread.call_count == 1


def test_broadcast_and_malformed_selectors_do_not_start_child() -> None:
    with patch("app.codex_wake.threading.Thread") as thread:
        _schedule({**_delivery(), "recipient": "codex"})
        _schedule({**_delivery("delivery-2"), "recipient": "codex:"})
        _schedule({**_delivery("delivery-3"), "recipient": "codex:@"})
    thread.assert_not_called()


def test_duplicate_and_non_codex_do_not_start_child() -> None:
    with patch("app.codex_wake.threading.Thread") as thread:
        _schedule(_delivery())
        _schedule(_delivery())
        _schedule(_delivery("delivery-2", "claude-code"))
        _schedule({**_delivery("delivery-3"), "recipient": "codex"})
    thread.assert_called_once()


def test_same_session_in_two_scopes_has_independent_ownership() -> None:
    other_scope = {"container_ref": "git:example.test/other-wake"}
    other = _delivery("delivery-2")
    other["deliveries"][0]["recipient_endpoint_id"] = "relay-session-" + "b" * 32
    with patch("app.codex_wake.threading.Thread") as thread:
        _schedule(_delivery())
        codex_wake.schedule_codex_relay_wake(other, other_scope)
    assert thread.call_count == 2
    assert codex_wake._scheduled_delivery_ids == {"delivery-1", "delivery-2"}

    codex_wake.mark_codex_relay_wake_admitted("target-session", **SCOPE)

    # Turn observation is not proof that either payload was admitted.
    assert codex_wake._scheduled_delivery_ids == {"delivery-1", "delivery-2"}

@pytest.mark.parametrize("outcome", ["queued", "ambiguous"])
def test_busy_wakes_coalesce_and_turn_observation_does_not_rearm(monkeypatch, outcome: str) -> None:
    workers = []
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    native = ("queued", None, 0) if outcome == "queued" else ("ambiguous", "timeout", None)
    with patch("app.codex_wake.threading.Thread") as thread, patch("app.codex_wake._start_launch", return_value=(None, native)) as wake:
        thread.side_effect = lambda **kwargs: (workers.append(kwargs["args"]), _CapturedWakeThread())[1]
        _schedule(_delivery())
        _schedule(_delivery("delivery-2"))
        assert len(workers) == 1
        codex_wake._wake_after_debounce(*workers[0])
        _schedule(_delivery("delivery-3"))
        assert len(workers) == 1
        codex_wake.mark_codex_relay_wake_admitted("target-session", **SCOPE)
        _schedule(_delivery("delivery-4"))
    wake.assert_called_once_with("target-session", codex_wake._wake_prompt())
    assert len(workers) == 1


@pytest.mark.parametrize("outcome", ["queued", "ambiguous"])
def test_busy_wake_holds_earliest_trigger_without_blind_retry(
    monkeypatch, outcome: str,
) -> None:
    workers = []
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    with patch("app.codex_wake.threading.Thread") as thread, patch(
        "app.codex_wake._start_launch", return_value=(None, ("queued", None, 0) if outcome == "queued" else ("ambiguous", "timeout", None))
    ):
        thread.side_effect = lambda **kwargs: (
            workers.append(kwargs["args"]),
            _CapturedWakeThread(),
        )[1]
        _schedule(_delivery())
        codex_wake._wake_after_debounce(*workers[0])
        _schedule(_delivery("delivery-after-wake"))

    assert len(workers) == 1
    assert codex_wake._scheduled_delivery_ids == {"delivery-1"}


def test_recovery_log_correlates_without_free_form_identifiers(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app import dependencies
    from core.claude_wake import ClaudeWakeRegistry

    delivery_id = "relay-delivery-" + "c" * 32
    session_ref = f"session-{_DIAGNOSTIC_FIXTURE_PATH}/SAMPLE-é-" + "x" * 2048
    container_ref = "git:example.test/fixture\r\nSAMPLE\ud800"
    candidate = {
        "delivery_id": delivery_id,
        "recipient_endpoint_id": "relay-session-" + "d" * 32,
        "recipient_runtime": "codex",
        "recipient_session_ref": session_ref,
        "state": "pending",
        "container_ref": container_ref,
    }
    scheduled = []

    class Relay:
        def codex_trial_native_suppressed(self, endpoint_id):
            assert endpoint_id == candidate["recipient_endpoint_id"]
            return False

        def wake_candidates(self, delivery_id=None, include_coalesced=False):
            if delivery_id is None:
                assert include_coalesced is True
            return [candidate] if delivery_id in (None, candidate["delivery_id"]) else []

        def mark_unreachable(self, **_kwargs):
            return None

    monkeypatch.setattr(
        "app.dependencies.schedule_codex_relay_wake",
        lambda result, scope, **_kwargs: scheduled.append((result, scope)),
    )
    with caplog.at_level(logging.INFO, logger="app.dependencies"):
        dependencies.recover_expired_relay_wakes(
            Relay(), ClaudeWakeRegistry()
        )

    message = next(
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("relay wake_recovery runtime=codex")
    )
    assert f"delivery_ref={delivery_id}" in message
    assert f"session_fp={_log_fp(session_ref)}" in message
    assert f"container_fp={_log_fp(container_ref)}" in message
    assert session_ref not in message
    assert container_ref not in message
    assert "SAMPLE" not in message
    assert len(scheduled) == 1


def test_recovery_sweep_skips_snapshotted_fence_and_dispatches_new_candidate(monkeypatch):
    from app import dependencies

    reserved = {
        "delivery_id": "reserved-delivery",
        "recipient_endpoint_id": "relay-session-" + "a" * 32,
        "recipient_runtime": "codex",
        "recipient_session_ref": "reserved-session",
        "state": "pending",
        **SCOPE,
    }
    unreserved = {
        **reserved,
        "delivery_id": "new-delivery",
        "recipient_endpoint_id": "relay-session-" + "b" * 32,
        "recipient_session_ref": "new-session",
    }

    class Relay:
        def codex_trial_native_suppressed(self, _endpoint_id):
            return False

        def wake_candidates(self, delivery_id=None, include_coalesced=False):
            if delivery_id is None:
                assert include_coalesced
            return [item for item in (reserved, unreserved)
                    if delivery_id in (None, item["delivery_id"])]

    registry = CodexWakeRegistry()
    reservation = registry.reserve(
        recipient_endpoint_id=reserved["recipient_endpoint_id"],
        delivery_id=reserved["delivery_id"],
        session_ref=reserved["recipient_session_ref"],
        container_ref=SCOPE["container_ref"],
    )
    assert reservation is not None
    reconciled = []
    scheduled = []
    monkeypatch.setattr(
        dependencies,
        "reconcile_codex_relay_wake_reservations",
        lambda _relay, *, registry, reservations, trace_callback: reconciled.append(
            (registry, reservations)
        ),
    )
    monkeypatch.setattr(
        dependencies,
        "schedule_codex_relay_wake",
        lambda result, _scope, **_kwargs: scheduled.append(
            result["deliveries"][0]["delivery_id"]
        ),
    )

    dependencies.recover_expired_relay_wakes(
        Relay(), ClaudeWakeRegistry(), codex_registry=registry
    )

    assert reconciled == [(registry, (reservation,))]
    assert scheduled == ["new-delivery"]


def test_concurrent_recovery_sweep_does_not_duplicate_busy_wake(monkeypatch) -> None:
    from app import dependencies
    from core.claude_wake import ClaudeWakeRegistry

    workers = []
    real_thread = threading.Thread
    start = threading.Barrier(3)
    candidate = {
        "delivery_id": "delivery-1",
        "recipient_endpoint_id": "relay-session-" + "a" * 32,
        "recipient_runtime": "codex",
        "recipient_session_ref": "target-session",
        "state": "pending",
        **SCOPE,
    }

    class Relay:
        def wake_candidates(self, delivery_id=None, include_coalesced=False):
            if delivery_id is None:
                assert include_coalesced is True
            return [candidate] if delivery_id in (None, "delivery-1") else []

        def mark_unreachable(self, **_kwargs):
            return None

    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    with patch("app.codex_wake.threading.Thread") as thread, patch(
        "app.codex_wake._start_launch", return_value=(None, ("queued", None, 0))
    ):
        thread.side_effect = lambda **kwargs: (
            workers.append(kwargs["args"]),
            _CapturedWakeThread(),
        )[1]
        _schedule(_delivery())
        codex_wake._wake_after_debounce(*workers[0])

        def recover():
            start.wait()
            dependencies.recover_expired_relay_wakes(
                Relay(), ClaudeWakeRegistry()
            )

        recovery_threads = [real_thread(target=recover) for _ in range(2)]
        for recovery_thread in recovery_threads:
            recovery_thread.start()
        start.wait()
        for recovery_thread in recovery_threads:
            recovery_thread.join(timeout=1)
            assert not recovery_thread.is_alive()

    assert len(workers) == 1
    assert codex_wake._scheduled_delivery_ids == {"delivery-1"}

def test_turn_observation_during_queued_submission_does_not_release(
    monkeypatch, tmp_path, isolated_codex_registry: CodexWakeRegistry,
) -> None:
    workers = []
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    delivery_id = "delivery-turn-observation"
    delivery = _delivery(delivery_id)
    endpoint_id = delivery["deliveries"][0]["recipient_endpoint_id"]
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    with patch("app.codex_wake.threading.Thread") as thread:
        thread.side_effect = lambda **kwargs: (
            workers.append(kwargs["args"]),
            _CapturedWakeThread(),
        )[1]
        _schedule(delivery)

    process = MagicMock(returncode=0)
    def turn_observed(*, timeout: float):
        assert timeout == 30
        codex_wake.mark_codex_relay_wake_admitted("target-session", **SCOPE)
        return None, ""

    process.communicate.side_effect = turn_observed
    with patch("app.codex_wake._codex_home", return_value=codex_home), patch(
        "app.codex_wake._popen", return_value=process,
    ) as popen:
        codex_wake._wake_after_debounce(*workers[0])

    popen.assert_called_once()
    reservation = isolated_codex_registry.snapshot(endpoint_id)
    assert reservation is not None
    assert reservation.delivery_id == delivery_id
    assert reservation.outcome == "accepted"
    assert codex_wake._scheduled_delivery_ids == {delivery_id}

def test_pre_submit_failure_releases_without_marking_unreachable(monkeypatch) -> None:
    workers = []
    unreachable = []
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    with patch("app.codex_wake.threading.Thread") as thread:
        thread.side_effect = lambda **kwargs: (
            workers.append(kwargs["args"]),
            _CapturedWakeThread(),
        )[1]
        codex_wake.schedule_codex_relay_wake(
            _delivery(), SCOPE, on_unreachable=unreachable.append
        )
    with patch("app.codex_wake._start_launch", return_value=(None, ("failed", "os_error", None))):
        codex_wake._wake_after_debounce(*workers[0])

    assert unreachable == []
    assert not codex_wake._scheduled_delivery_ids


def test_unexpected_native_exception_retains_owner(monkeypatch) -> None:
    workers = []
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    with patch("app.codex_wake.threading.Thread") as thread, patch(
        "app.codex_wake._start_launch", side_effect=RuntimeError("launch failed")
    ) as wake:
        thread.side_effect = lambda **kwargs: (
            workers.append(kwargs["args"]),
            _CapturedWakeThread(),
        )[1]
        _schedule(_delivery())
        codex_wake._wake_after_debounce(*workers[0])
        _schedule(_delivery("delivery-2"))
    assert wake.call_count == 1
    assert codex_wake._scheduled_delivery_ids == {"delivery-1"}

def test_schedule_returns_before_child_exits(
    monkeypatch, tmp_path, isolated_codex_registry: CodexWakeRegistry,
) -> None:
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    started = threading.Event()
    release = threading.Event()

    process = MagicMock(returncode=0)
    def slow_wait(*, timeout: float):
        assert timeout == 30
        started.set()
        assert release.wait(10)
        return None, ""

    process.communicate.side_effect = slow_wait
    with patch("app.codex_wake._codex_home", return_value=codex_home), patch(
        "app.codex_wake._popen", return_value=process,
    ) as popen:
        worker = codex_wake.schedule_codex_relay_wake(
            _delivery("delivery-schedule-returns"), SCOPE,
            registry=isolated_codex_registry,
        )
        assert worker is not None
        try:
            assert started.wait(5)
            assert worker.is_alive()
        finally:
            release.set()
            worker.join(timeout=5)

    popen.assert_called_once()
    assert not worker.is_alive()

def test_http_route_persists_before_one_callback(client) -> None:
    seen: list[tuple[dict, dict[str, str]]] = []
    app = FastAPI()
    app.include_router(
        create_router(
            client.app.state.pallium_service,
            relay_service=RelayService(client.app.state.pallium_service._storage),
            relay_send_callback=lambda result, scope: seen.append((result, scope)),
        )
    )
    route_client = TestClient(app)
    assert route_client.post(
        "/relay/turn",
        json={
            "runtime": "codex",
            "session_ref": "target-session",
            "container_ref": "git:example.test/wake",
        },
    ).status_code == 200
    assert route_client.post(
        "/relay/turn",
        json={
            "runtime": "claude-code",
            "session_ref": "sender",
            "container_ref": "git:example.test/wake",
        },
    ).status_code == 200
    sent = route_client.post(
        "/relay/messages",
        json={
            "sender_runtime": "claude-code",
            "sender_session_ref": "sender",
            "recipient": "codex:target-session",
            "payload": "wake",
            "container_ref": "git:example.test/wake",
        },
    )
    assert sent.status_code == 200
    assert len(seen) == 1
    assert seen[0][0]["message_id"] == sent.json()["message_id"]
    assert seen[0][1] == SCOPE
    assert seen[0][0]["deliveries"][0]["delivery_id"] == sent.json()["deliveries"][0]["delivery_id"]
    assert route_client.get(
        f"/relay/messages/{sent.json()['message_id']}",
        params={"container_ref": "git:example.test/wake"},
    ).json()["deliveries"][0]["delivery_id"] == seen[0][0]["deliveries"][0]["delivery_id"]


def test_callback_failure_does_not_undo_persisted_send(client) -> None:
    app = FastAPI()

    def fail_after_persistence(_: dict, __: dict[str, str]) -> None:
        raise RuntimeError("wake unavailable")

    app.include_router(
        create_router(
            client.app.state.pallium_service,
            relay_service=RelayService(client.app.state.pallium_service._storage),
            relay_send_callback=fail_after_persistence,
        )
    )
    route_client = TestClient(app)
    for runtime, session in (("codex", "target-session"), ("claude-code", "sender")):
        assert route_client.post(
            "/relay/turn", json={"runtime": runtime, "session_ref": session, **SCOPE}
        ).status_code == 200
    sent = route_client.post(
        "/relay/messages",
        json={
            "sender_runtime": "claude-code",
            "sender_session_ref": "sender",
            "recipient": "codex:target-session",
            "payload": "still persisted",
            **SCOPE,
        },
    )
    assert sent.status_code == 200
    status = route_client.get(
        f"/relay/messages/{sent.json()['message_id']}", params=SCOPE
    ).json()
    assert status["deliveries"][0]["state"] == "pending"


def test_wake_claim_does_not_reopen_or_claim_for_closed_session(client) -> None:
    service = RelayService(client.app.state.pallium_service._storage)
    service.turn(runtime="codex", session_ref="closed-target", **SCOPE)
    service.turn(runtime="claude-code", session_ref="sender", **SCOPE)
    sent = service.send(
        sender_runtime="claude-code",
        sender_session_ref="sender",
        recipient="codex:closed-target",
        payload="wait for a natural turn",
        in_reply_to=None,
        **SCOPE,
    )
    service.close_session(runtime="codex", session_ref="closed-target", **SCOPE)

    result = service.turn(
        runtime="codex", session_ref="closed-target", register_session=False, **SCOPE
    )

    assert result["session"]["state"] == "closed"
    assert result["deliveries"] == []
    assert service.message_status(message_id=sent["message_id"], **SCOPE)["deliveries"][0]["state"] == "pending"

@pytest.mark.parametrize("configuration_source", ["constructor", "legacy-environment"])
def test_create_app_queue_transport_and_cli_are_isolated(monkeypatch, tmp_path, request, configuration_source):
    monkeypatch.setattr("app.codex_bridge_pipe.retained_wake_enabled", lambda: True)
    monkeypatch.setattr("app.dependencies.schedule_codex_relay_wake", codex_wake.schedule_codex_relay_wake)
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    monkeypatch.setattr(codex_wake, "_codex_home", lambda: tmp_path)
    monkeypatch.setattr(codex_wake, "_codex_executable", lambda: pytest.fail("explicit CLI pin fell back"))
    executable = tmp_path / "native-cli-東京.exe"
    executable.touch()
    apps = []
    for transport in ("queue", "auto"):
        config = AppConfig(
            sqlite_url=f"sqlite:///{tmp_path / (transport + '.db')}", default_use_case="demo_agent_memory",
            semantic_packages=DEMO_SEMANTIC_PACKAGES, vector_index=VectorIndexConfig(enabled=False),
            codex_wake_transport=transport, codex_cli_path=str(executable) if transport == "queue" else None,
        )
        if configuration_source == "legacy-environment":
            monkeypatch.setenv("PALLIUM_CONFIG_FILE", str(tmp_path / "absent.toml"))
            monkeypatch.setenv("PALLIUM_ENV_FILE", str(tmp_path / "absent.env"))
            monkeypatch.setenv("PALLIUM_CODEX_WAKE_TRANSPORT", transport)
            monkeypatch.setenv("CODEX_CLI_PATH", str(executable) if transport == "queue" else "")
            selected = AppConfig.from_env()
            config = replace(config, codex_wake_transport=selected.codex_wake_transport,
                             codex_cli_path=selected.codex_cli_path)
        app = create_app(config)
        apps.append(app)
        request.addfinalizer(app.state._close_constructed)
        request.addfinalizer(lambda registry=app.state.codex_wake_registry: codex_wake.drain_codex_relay_wakes(registry))
        assert app.state.codex_wake_registry.initialize(old_owner_drained=True)
    queue_registry, desktop_registry = (app.state.codex_wake_registry for app in apps)
    assert queue_registry is not desktop_registry
    assert (queue_registry.wake_transport, queue_registry.queue_executable) == ("queue", str(executable))
    assert (desktop_registry.wake_transport, desktop_registry.queue_executable) == ("auto", None)
    desktop_calls, workers, messages = [], [], []
    desktop_registry.retained_service = SimpleNamespace(dispatch=lambda reservation, registry: (
        desktop_calls.append((reservation.session_ref, registry)) or
        (codex_wake.ActivationAttemptResult("deferred", "native_unavailable", native_retry_safe=True), reservation)
    ))
    queue_registry.retained_service = SimpleNamespace(dispatch=lambda *_: pytest.fail("queue used Desktop"))
    clients = [TestClient(app) for app in apps]
    for http in clients:
        request.addfinalizer(http.close)
    with patch("app.codex_wake.threading.Thread") as thread:
        thread.side_effect = lambda **kwargs: (workers.append(kwargs["args"]), _CapturedWakeThread())[1]
        for http in clients:
            for runtime, session in (("claude-code", "sender"), ("codex", "target-session")):
                assert http.post("/relay/turn", json={"runtime": runtime, "session_ref": session, **SCOPE}).status_code == 200
            response = http.post("/relay/messages", json={
                "sender_runtime": "claude-code", "sender_session_ref": "sender",
                "recipient": "codex:target-session", "payload": "queue selection ✓", **SCOPE,
            })
            assert response.status_code == 200
            messages.append(response.json())
    assert len(workers) == 2
    process = MagicMock(returncode=0)
    process.communicate.return_value = (None, "")
    with patch.object(codex_wake, "_popen", return_value=process) as popen:
        for args in workers:
            codex_wake._wake_after_debounce(*args)
    assert len(desktop_calls) == 1 and desktop_calls[0] == ("target-session", desktop_registry)
    popen.assert_called_once()
    assert popen.call_args.args[0] == [
        str(executable), "queue", "--profile", "pallium-relay", "--thread", "target-session",
        "--message", codex_wake._wake_prompt(messages[0]["deliveries"][0]["delivery_id"]),
    ]
    assert popen.call_args.kwargs["cwd"] == str(tmp_path)
    for http, message in zip(clients, messages):
        delivery, = http.get(f"/relay/messages/{message['message_id']}", params=SCOPE).json()["deliveries"]
        assert (delivery["state"], delivery["attempts"]) == ("pending", 0)
    assert queue_registry.reservations()[0].outcome == "accepted"
    assert desktop_registry.reservations() == ()


@pytest.mark.parametrize("kind", ["relative-file", "relative-missing", "empty", "absolute-missing"])
def test_auto_legacy_cli_hint_preserves_launch_discovery(monkeypatch, tmp_path, kind):
    monkeypatch.chdir(tmp_path)
    relative = tmp_path / "relative-cli"
    relative.touch()
    hint = {"relative-file": relative.name, "relative-missing": "absent-cli",
            "empty": "", "absolute-missing": str(tmp_path / "absent-cli")}[kind]
    monkeypatch.setenv("CODEX_CLI_PATH", hint)
    monkeypatch.setenv("PALLIUM_CODEX_WAKE_TRANSPORT", "auto")
    monkeypatch.setenv("PALLIUM_CONFIG_FILE", str(tmp_path / "absent.toml"))
    monkeypatch.setenv("PALLIUM_ENV_FILE", str(tmp_path / "absent.env"))
    config = AppConfig.from_env()
    assert config.codex_cli_path is None
    monkeypatch.setattr(codex_wake, "_codex_home", lambda: tmp_path)
    monkeypatch.setattr(codex_wake.shutil, "which", lambda _: "discovered-cli")
    process = MagicMock()
    with patch.object(codex_wake, "_popen", return_value=process) as popen:
        assert codex_wake._start_launch("target-session", "wake", executable=config.codex_cli_path) == (process, None)
    assert popen.call_args.args[0] == [
        relative.name if kind == "relative-file" else "discovered-cli",
        "queue", "--profile", "pallium-relay", "--thread", "target-session", "--message", "wake",
    ]


@pytest.mark.parametrize("kind", ["missing", "directory", "relative"])
def test_explicit_queue_cli_never_falls_back(monkeypatch, tmp_path, kind):
    monkeypatch.setattr(codex_wake, "_codex_home", lambda: tmp_path)
    monkeypatch.setattr(codex_wake, "_codex_executable", lambda: pytest.fail("invalid CLI pin fell back"))
    monkeypatch.setattr(codex_wake, "_popen", lambda *_a, **_k: pytest.fail("invalid CLI launched"))
    executable = {"missing": str(tmp_path / "missing-cli"), "directory": str(tmp_path), "relative": "relative-cli"}[kind]
    assert codex_wake._start_launch("target-session", "wake", executable=executable) == (
        None, ("failed", "os_error", None),
    )


def test_queue_mode_does_not_rearm_retained_retry(monkeypatch):
    monkeypatch.setattr("app.codex_bridge_pipe.retained_wake_enabled", lambda: True)
    class Registry:
        persistent = True
        wake_transport = "queue"
        retained_service = object()
        def reservations(self):
            return (object(),)
        def reconcile(self, reservation):
            return "retry", reservation
    monkeypatch.setattr(codex_wake, "_schedule_reserved_codex_relay_wake", lambda *_a, **_k: pytest.fail("queue replayed retained retry"))
    assert codex_wake.reconcile_codex_relay_wake_reservations(None, registry=Registry()) == 0


def test_create_app_keeps_real_wake_wiring(test_db_url: str) -> None:
    app = create_app(
        AppConfig(
            storage_backend="sqlite",
            sqlite_url=test_db_url,
            default_use_case="demo_agent_memory",
            semantic_packages=DEMO_SEMANTIC_PACKAGES,
            vector_index=VectorIndexConfig(enabled=False),
        )
    )
    assert app.state.codex_wake_registry.initialize(old_owner_drained=True)
    route_client = TestClient(app)
    scope = {"container_ref": "git:example.test/real-wake"}
    for runtime, session in (("codex", "target"), ("claude-code", "sender")):
        assert route_client.post(
            "/relay/turn", json={"runtime": runtime, "session_ref": session, **scope}
        ).status_code == 200
    with patch("app.codex_wake.threading.Thread") as thread:
        sent = route_client.post(
            "/relay/messages",
            json={
                "sender_runtime": "claude-code",
                "sender_session_ref": "sender",
                "recipient": "codex:target",
                "payload": "wake",
                **scope,
            },
        )
    assert sent.status_code == 200
    thread.assert_called_once()


@pytest.mark.parametrize("transport", ["auto", "queue"])
def test_no_hook_completion_preserves_delivery_until_real_hook_recovery(
    client, monkeypatch, tmp_path, transport,
) -> None:
    from integrations.codex.hooks import user_prompt_submit as hook

    scope = {
        "container_ref": "git:example.test/no-hook",
    }
    monkeypatch.setattr(
        "app.dependencies.schedule_codex_relay_wake",
        codex_wake.schedule_codex_relay_wake,
    )
    registry = _sqlite_wake_registry(client.app.state.pallium_service._storage)
    registry.wake_transport = transport
    if transport == "queue":
        monkeypatch.setattr("app.codex_bridge_pipe.retained_wake_enabled", lambda: True)
        registry.retained_service = SimpleNamespace(
            dispatch=lambda *_: pytest.fail("explicit queue mode must not require Desktop custody"),
        )
    app = FastAPI()
    app.include_router(build_router(
        client.app.state.pallium_service,
        relay_storage=client.app.state.pallium_service._storage,
        codex_wake_registry=registry,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route = TestClient(app)
    workers = []
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    with patch("app.codex_wake.threading.Thread") as thread:
        thread.side_effect = lambda **kwargs: (
            workers.append(kwargs["args"]),
            _CapturedWakeThread(),
        )[1]
        for runtime, session in (("claude-code", "sender"), ("codex", "target")):
            assert route.post("/relay/turn", json={
                "runtime": runtime,
                "session_ref": session,
                **scope,
            }).status_code == 200
        sent = route.post("/relay/messages", json={
            "sender_runtime": "claude-code",
            "sender_session_ref": "sender",
            "recipient": "codex:target",
            "payload": "preserve until hook →",
            **scope,
        }).json()
    assert len(workers) == 1

    with patch("app.codex_wake._start_launch", return_value=(None, ("queued", None, 0))):
        codex_wake._wake_after_debounce(*workers[0])

    status = route.get(
        f"/relay/messages/{sent['message_id']}", params=scope
    ).json()["deliveries"][0]
    assert status["state"] == "pending"
    assert status["destination_health"] == "active"
    assert status["attempts"] == 0

    state_dir = tmp_path / "no-hook-state"
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    monkeypatch.setattr(codex_wake, "_codex_home", lambda: codex_home)
    monkeypatch.setattr(hook._common, "STATE_DIR", state_dir)
    monkeypatch.setattr(hook._common, "SESSIONS_DIR", state_dir / "sessions")
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda _: ([], 0))
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: scope["container_ref"])
    monkeypatch.setattr(
        hook,
        "pallium_request",
        lambda *_args, **_kwargs: pytest.fail("Relay wake must not become memory"),
    )
    contexts = []
    monkeypatch.setattr(hook, "emit_context", lambda output, _event: contexts.append(output))

    def relay_request(method: str, path: str, payload: dict, *, timeout: float):
        response = route.request(method, path, json=payload)
        assert response.status_code == 200, response.text
        return response.json() if response.content else None

    monkeypatch.setattr(hook, "relay_request", relay_request)
    monkeypatch.setattr(hook._common, "relay_request", relay_request)
    hook._common.pin_container("target", scope["container_ref"])
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": str(tmp_path),
        "session_id": "target",
        "prompt": codex_wake._wake_prompt(),
    })

    with pytest.raises(SystemExit) as exited:
        hook._HOOK_STARTED_AT = hook.time.monotonic()
        hook.main()
    assert exited.value.code == 0
    assert len(contexts) == 1 and "preserve until hook →" in contexts[0]
    delivered = route.get(
        f"/relay/messages/{sent['message_id']}", params=scope
    ).json()["deliveries"][0]
    assert delivered["state"] == "delivered"
    assert delivered["destination_health"] == "active"
    assert delivered["attempts"] == 1
    final_turn = route.post("/relay/turn", json={
        "runtime": "codex", "session_ref": "target", **scope,
    })
    assert final_turn.status_code == 200, final_turn.text
    assert final_turn.json()["deliveries"] == []

    # The authoritative ACK performed by the hook releases the exact reservation.
    assert not codex_wake._scheduled_session_generations

def test_profile_is_idempotent_and_narrow(monkeypatch, tmp_path) -> None:
    from app.cli import setup_codex

    monkeypatch.setattr(setup_codex.Path, "home", lambda: tmp_path)
    setup_codex._install_relay_profile()
    setup_codex._install_relay_profile()
    profile = (tmp_path / ".codex" / "pallium-relay.config.toml").read_text(encoding="utf-8")
    assert "required = true" in profile
    assert 'pallium_expand_source' in profile
    assert 'default_tools_approval_mode = "prompt"' in profile
    assert profile.count('approval_mode = "approve"') == 8
    setup_codex._remove_relay_profile()
    assert not (tmp_path / ".codex" / "pallium-relay.config.toml").exists()

@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_http_reply_uses_the_same_post_persistence_callback(client, relay_admission_clock) -> None:
    seen: list[tuple[dict, dict[str, str]]] = []
    app = FastAPI()
    app.include_router(
        create_router(
            client.app.state.pallium_service,
            relay_service=RelayService(client.app.state.pallium_service._storage),
            relay_send_callback=lambda result, scope: seen.append((result, scope)),
        )
    )
    route_client = TestClient(app)
    scope = {"container_ref": "git:example.test/reply-wake"}
    with relay_admission_clock(client.app.state.pallium_service._storage, expected_admissions=2):
        for runtime, session in (("codex", "original"), ("claude-code", "responder")):
            assert route_client.post(
                "/relay/turn", json={"runtime": runtime, "session_ref": session, **scope}
            ).status_code == 200
    parent = route_client.post(
        "/relay/messages",
        json={
            "sender_runtime": "codex",
            "sender_session_ref": "original",
            "recipient": "claude-code:responder",
            "payload": "question",
            **scope,
        },
    ).json()
    claim = route_client.post(
        "/relay/turn", json={"runtime": "claude-code", "session_ref": "responder", **scope}
    ).json()["deliveries"][0]
    reply = route_client.post(
        "/relay/replies",
        json={"delivery_id": claim["delivery_id"], "receipt": claim["receipt"], "payload": "answer", **scope},
    )
    assert reply.status_code == 200
    assert len(seen) == 2
    assert seen[1][0]["in_reply_to"] == parent["message_id"]
    assert seen[1][0]["recipient"] == parent["sender_endpoint_id"]

def test_busy_queue_claims_at_hook_execution_without_stale_receipt_or_duplicate_action(
    client, monkeypatch, tmp_path
) -> None:
    from integrations.codex.hooks import user_prompt_submit as hook

    scope = {
        "container_ref": "git:example.test/wake",
    }
    state_dir = tmp_path / "hook-state"
    monkeypatch.setattr(hook._common, "STATE_DIR", state_dir)
    monkeypatch.setattr(hook._common, "SESSIONS_DIR", state_dir / "sessions")
    for runtime, session in (("claude-code", "sender"), ("codex", "target-session")):
        assert client.post(
            "/relay/turn", json={"runtime": runtime, "session_ref": session, **scope}
        ).status_code == 200
    sent = client.post(
        "/relay/messages",
        json={
            "sender_runtime": "claude-code",
            "sender_session_ref": "sender",
            "recipient": "codex:target-session",
            "payload": "delayed busy delivery",
            **scope,
        },
    ).json()
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    monkeypatch.setattr(codex_wake, "_codex_home", lambda: codex_home)
    process = MagicMock(returncode=0)
    process.communicate.return_value = (None, "")
    with patch("app.codex_wake._popen", return_value=process) as popen:
        codex_wake._wake("target-session")
    assert popen.call_args.kwargs["cwd"] == str(codex_home)

    before_execution = client.get(
        f"/relay/messages/{sent['message_id']}", params=scope
    ).json()["deliveries"][0]
    # No lease exists while queued, so any queue delay cannot stale a receipt.
    assert before_execution["state"] == "pending"
    assert before_execution["lease_expires_at"] is None
    # Simulate queue execution after the normal 60-second claim lease window.
    with client.app.state.pallium_service._storage._relay_engine.begin() as connection:
        connection.execute(
            text("UPDATE relay_messages SET created_at=:past WHERE id=:id"),
            {
                "past": datetime.now(timezone.utc) - timedelta(seconds=61),
                "id": sent["message_id"],
            },
        )
    contexts: list[str] = []
    turns: list[dict] = []

    def relay_request(method: str, path: str, payload: dict, *, timeout: float) -> dict | None:
        response = client.request(method, path, json=payload)
        if response.status_code != 200:
            return None
        body = response.json()
        if path == "/relay/turn":
            turns.append(body)
        return body

    def run_hook(session_id: str, prompt: str) -> None:
        monkeypatch.setattr(
            hook, "read_hook_input",
            lambda: {"cwd": str(tmp_path), "session_id": session_id, "prompt": prompt},
        )
        with pytest.raises(SystemExit) as exited:
            hook._HOOK_STARTED_AT = hook.time.monotonic()
            hook.main()
        assert exited.value.code == 0

    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda _: ([], 0))
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: scope["container_ref"])
    monkeypatch.setattr(hook, "relay_request", relay_request)
    monkeypatch.setattr(hook._common, "relay_request", relay_request)

    def pallium_request(method: str, path: str, payload: dict | None = None, *, quiet: bool = False, deadline=None) -> dict | None:
        response = client.request(method, path, json=payload)
        if response.status_code != 200:
            return None
        return response.json()

    monkeypatch.setattr(hook, "pallium_request", pallium_request)
    monkeypatch.setattr(hook._common, "pallium_request", pallium_request)
    monkeypatch.setattr(
        hook._common,
        "_urlopen",
        lambda *_args, **_kwargs: pytest.fail("caller-surface test escaped to live HTTP"),
    )
    monkeypatch.setattr(hook, "emit_context", lambda text, _: contexts.append(text))

    # The production resolver's no-pin and wrong-pin paths fail closed.
    run_hook("probe-missing", codex_wake._wake_prompt() + " missing scope")
    hook._common.pin_container("probe-wrong", "git:example.test/other")
    run_hook("probe-wrong", codex_wake._wake_prompt() + " wrong scope")
    with client.app.state.pallium_service._storage._engine.begin() as connection:
        wrong_scope_items = connection.execute(
            text("SELECT id, content FROM source_items WHERE content LIKE :needle"),
            {"needle": "%wrong scope"},
        ).mappings().all()
    assert wrong_scope_items, "wrong-scope ingestion must stay in the isolated client DB"
    assert all("delayed busy delivery" not in context for context in contexts)
    assert all(not turn["deliveries"] for turn in turns)
    assert client.get(
        f"/relay/messages/{sent['message_id']}", params=scope
    ).json()["deliveries"][0]["state"] == "pending"

    hook._common.pin_container("target-session", scope["container_ref"])
    run_hook("target-session", codex_wake._wake_prompt())

    assert len(turns) == 3
    delivery = turns[-1]["deliveries"][0]
    assert delivery["receipt"]
    assert sent["deliveries"][0]["delivery_id"] == delivery["delivery_id"]
    assert "delayed busy delivery" in contexts[-1]
    scope_line = next(
        line for line in contexts[-1].splitlines()
        if line.startswith("[Pallium scope — ")
    )
    injected_scope = json.loads(
        scope_line.removeprefix("[Pallium scope — ").removesuffix("]")
    )
    assert injected_scope == {
        **scope,
        "thread_ref": "target-session",
        "agent_ref": "codex",
        "visibility": "private",
        "actor_ref": scope["container_ref"],
    }
    reply_body = {
        "delivery_id": delivery["delivery_id"],
        "payload": "handled once",
        "container_ref": injected_scope["container_ref"],
    }
    # Settle diagnostics before checking reply idempotence, without skipping real writes.
    from app import dependencies

    service = client.app.state.pallium_service
    workers = []
    original_schedule = dependencies.schedule_claude_relay_wake

    def capture_schedule(*args, **kwargs):
        worker = original_schedule(*args, **kwargs)
        if worker is not None:
            workers.append(worker)
        return worker

    def settle_reply_writers():
        for worker in workers:
            worker.join(2)
            assert not worker.is_alive(), "reply wake worker did not finish"
        client.app.state.relay_trace_writer._executor.submit(lambda: None).result(timeout=2)

    monkeypatch.setattr(dependencies, "schedule_claude_relay_wake", capture_schedule)
    assert client.post(
        "/relay/replies", json={**reply_body, "container_ref": "git:example.test/other"}
    ).status_code == 200
    settle_reply_writers()
    first = client.post("/relay/replies", json=reply_body)
    settle_reply_writers()
    assert first.status_code == 200, first.text
    retained_reply = client.get(
        f"/relay/messages/{first.json()['message_id']}", params=scope,
    )
    assert retained_reply.status_code == 200, retained_reply.text
    assert retained_reply.json()["deliveries"] == first.json()["deliveries"]
    assert retained_reply.json()["deliveries"][0]["state"] == "pending"
    duplicate = client.post("/relay/replies", json=reply_body)
    assert first.status_code == duplicate.status_code == 200
    assert first.json()["message_id"] == duplicate.json()["message_id"]
    assert first.json()["deliveries"] == duplicate.json()["deliveries"]
    settle_reply_writers()
    assert client.get(
        f"/relay/messages/{sent['message_id']}", params=scope
    ).json()["deliveries"][0]["state"] == "delivered"


def test_busy_queue_recovery_stays_single_flight_and_competing_hook_blocks_overtaken_wake(
    client, monkeypatch, tmp_path, capsys,
) -> None:
    from itertools import count
    from app.dependencies import recover_expired_relay_wakes
    from core.claude_wake import ClaudeWakeRegistry
    from integrations.codex.hooks import user_prompt_submit as hook
    from storage import sqlite_queue

    scope = {
        "container_ref": "git:example.test/overtaken-wake",
    }
    state_dir = tmp_path / "overtaken-hook-state"
    monkeypatch.setattr(hook._common, "STATE_DIR", state_dir)
    monkeypatch.setattr(hook._common, "SESSIONS_DIR", state_dir / "sessions")
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda _: ([], 0))
    monkeypatch.setattr(
        "app.dependencies.schedule_codex_relay_wake",
        codex_wake.schedule_codex_relay_wake,
    )
    registry = _sqlite_wake_registry(client.app.state.pallium_service._storage)
    app = FastAPI()
    app.include_router(build_router(
        client.app.state.pallium_service,
        relay_storage=client.app.state.pallium_service._storage,
        codex_wake_registry=registry,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route = TestClient(app)
    storage = client.app.state.pallium_service._storage
    native_turn, native_time = storage.relay_turn, sqlite_queue.time
    native_monotonic = native_time.monotonic

    def initial_session(**kwargs):
        provider_thread = threading.get_ident()
        setup_time = SimpleNamespace(**vars(native_time))
        logical_monotonic = count(step=.001).__next__
        setup_time.monotonic = lambda: (logical_monotonic()
            if threading.get_ident() == provider_thread else native_monotonic())
        with monkeypatch.context() as admission:
            admission.setattr(sqlite_queue, "time", setup_time)
            return native_turn(**kwargs)

    with monkeypatch.context() as setup:
        setup.setattr(storage, "relay_turn", initial_session)
        for runtime, session in (("claude-code", "sender"), ("codex", "target")):
            assert route.post("/relay/turn", json={
                "runtime": runtime, "session_ref": session, **scope,
            }).status_code == 200
    assert storage.relay_turn == native_turn and sqlite_queue.time is native_time
    assert native_time.monotonic is native_monotonic

    workers = []
    clock = [10.0]
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    monkeypatch.setattr(codex_wake.time, "monotonic", lambda: clock[0])
    with patch("app.codex_wake.threading.Thread") as thread:
        thread.side_effect = lambda **kwargs: (
            workers.append(kwargs["args"]),
            _CapturedWakeThread(),
        )[1]
        sent = route.post("/relay/messages", json={
            "sender_runtime": "claude-code",
            "sender_session_ref": "sender",
            "recipient": "codex:target",
            "payload": "consume before queued wake executes →",
            **scope,
        }).json()
        assert len(workers) == 1

        codex_home = tmp_path / "codex-home"
        codex_home.mkdir()
        monkeypatch.setattr(codex_wake, "_codex_home", lambda: codex_home)
        queued = subprocess.CompletedProcess([], 0, stderr="")
        native_calls = []

        def native_run(command, **kwargs):
            native_calls.append((command, kwargs))
            process = MagicMock(returncode=0)
            process.communicate.return_value = (None, "")
            return process

        processed = 0
        relay = RelayService(client.app.state.pallium_service._storage)
        with patch("app.codex_wake._popen", side_effect=native_run):
            for _ in range(6):
                while processed < len(workers):
                    codex_wake._wake_after_debounce(*workers[processed])
                    processed += 1
                clock[0] += 31
                recover_expired_relay_wakes(relay, ClaudeWakeRegistry(), codex_registry=registry)

    queue_calls = [call for call in native_calls if call[0][1] == "queue"]
    assert len(queue_calls) == 1
    queue_command, queue_kwargs = queue_calls[0]
    assert queue_kwargs["cwd"] == str(codex_home)
    queued_prompt = queue_command[queue_command.index("--message") + 1]
    assert queued_prompt == codex_wake._wake_prompt(
        sent["deliveries"][0]["delivery_id"]
    )
    assert route.get(
        f"/relay/messages/{sent['message_id']}", params=scope
    ).json()["deliveries"][0]["state"] == "pending"

    hook._common.pin_container("target", scope["container_ref"])
    prompts = iter(("a competing natural turn", queued_prompt))
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": str(tmp_path), "session_id": "target", "prompt": next(prompts),
    })
    contexts = []
    monkeypatch.setattr(hook, "emit_context", lambda text, _event: contexts.append(text))
    monkeypatch.setattr(
        hook,
        "pallium_request",
        lambda *_args, **_kwargs: pytest.fail("empty wake must not query memory"),
    )

    def relay_request(method: str, path: str, payload: dict, *, timeout: float, deadline=None):
        response = route.request(method, path, json=payload)
        assert response.status_code == 200, response.text
        return response.json() if response.content else None

    monkeypatch.setattr(hook, "relay_request", relay_request)
    monkeypatch.setattr(hook._common, "relay_request", relay_request)

    with pytest.raises(SystemExit) as competing:
        hook._HOOK_STARTED_AT = hook.time.monotonic()
        hook.main()
    assert competing.value.code == 0
    assert len(contexts) == 1
    assert "consume before queued wake executes →" in contexts[0]
    delivered = route.get(
        f"/relay/messages/{sent['message_id']}", params=scope
    ).json()["deliveries"][0]
    assert delivered["state"] == "delivered" and delivered["attempts"] == 1
    assert not codex_wake._scheduled_session_generations

    contexts.clear()
    capsys.readouterr()
    with pytest.raises(SystemExit) as overtaken:
        hook._HOOK_STARTED_AT = hook.time.monotonic()
        hook.main()
    assert overtaken.value.code == 0
    assert contexts == []
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "decision": "block",
        "reason": "Pallium Relay wake suppressed: no verified pending delivery.",
    }
    assert captured.err == ""
    assert route.get(
        f"/relay/messages/{sent['message_id']}", params=scope
    ).json()["deliveries"][0] == delivered
    assert route.post("/relay/turn", json={
        "runtime": "codex", "session_ref": "target", **scope,
    }).json()["deliveries"] == []


def test_redaction_expansion_is_compacted_and_internal_wake_delivers_once(
    client, monkeypatch, tmp_path, capsys,
) -> None:
    from integrations.codex.hooks import user_prompt_submit as hook

    scope = {
        "container_ref": "git:example.test/oversized-wake",
    }
    sender = "s" * 255
    target = "oversized-target"
    state_dir = tmp_path / "oversized-hook-state"
    monkeypatch.setattr(hook._common, "STATE_DIR", state_dir)
    monkeypatch.setattr(hook._common, "SESSIONS_DIR", state_dir / "sessions")
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda _: ([], 0))
    monkeypatch.setattr(
        "app.dependencies.schedule_codex_relay_wake",
        lambda *_args, **_kwargs: None,
    )
    for runtime, session in (("claude-code", sender), ("codex", target)):
        assert client.post("/relay/turn", json={
            "runtime": runtime, "session_ref": session, **scope,
        }).status_code == 200

    payload = "pwd:a\n" * 2600
    assert len(payload) == 15600
    sent = client.post("/relay/messages", json={
        "sender_runtime": "claude-code",
        "sender_session_ref": sender,
        "recipient": f"codex:{target}",
        "message_id": "m" * 128,
        "payload": payload,
        **scope,
    })
    assert sent.status_code == 200, sent.text
    assert sent.json()["redacted"] is True
    hook._common.pin_container(target, scope["container_ref"])
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": str(tmp_path), "session_id": target, "prompt": hook.RELAY_WAKE_PROMPT,
    })
    monkeypatch.setattr(hook, "check_dedup", lambda *_: False)
    monkeypatch.setattr(
        hook,
        "pallium_request",
        lambda *_a, **_k: pytest.fail("Relay wake must not query memory"),
    )
    contexts: list[str] = []
    monkeypatch.setattr(hook, "emit_context", lambda output, _event: contexts.append(output))
    turns = []

    def relay_request(method: str, path: str, payload: dict, *, timeout: float):
        response = client.request(method, path, json=payload)
        assert response.status_code == 200, response.text
        body = response.json() if response.content else None
        if path == "/relay/turn":
            turns.append(body)
        return body

    monkeypatch.setattr(hook, "relay_request", relay_request)
    monkeypatch.setattr(hook._common, "relay_request", relay_request)
    with pytest.raises(SystemExit) as exited:
        hook._HOOK_STARTED_AT = hook.time.monotonic()
        hook.main()

    assert exited.value.code == 0
    assert len(turns[-1]["deliveries"]) == 1
    assert turns[-1]["has_more"] is False
    assert turns[-1]["remaining_count"] == 0
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""
    assert len(contexts) == 1
    assert "payload omitted because sanitization exceeded the Relay limit" in contexts[0]
    assert "pwd:a" not in contexts[0]
    delivery = client.get(
        f"/relay/messages/{sent.json()['message_id']}", params=scope,
    ).json()["deliveries"][0]
    assert delivery["state"] == "delivered" and delivery["attempts"] == 1


def test_actual_codex_hook_drains_bounded_backlog_and_arrival_once(
    client, monkeypatch, tmp_path,
) -> None:
    from integrations.codex.hooks import user_prompt_submit as hook

    scope = {"container_ref": SCOPE["container_ref"]}
    state_dir = tmp_path / "drain-hook-state"
    monkeypatch.setattr(hook._common, "STATE_DIR", state_dir)
    monkeypatch.setattr(hook._common, "SESSIONS_DIR", state_dir / "sessions")
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda _: ([], 0))
    scheduled = []
    monkeypatch.setattr(
        "app.dependencies.schedule_codex_relay_wake",
        lambda result, scope, **_kwargs: scheduled.append((result, scope)),
    )
    for runtime, session in (("claude-code", "drain-sender"), ("codex", "drain-target")):
        assert client.post("/relay/turn", json={
            "runtime": runtime, "session_ref": session, **scope,
        }).status_code == 200

    sent = []
    contexts = []

    def send(index: int) -> None:
        response = client.post("/relay/messages", json={
            "sender_runtime": "claude-code",
            "sender_session_ref": "drain-sender",
            "recipient": "codex:drain-target",
            "message_id": f"drain-{index}",
            "payload": f"work-{index} →",
            **scope,
        })
        assert response.status_code == 200
        sent.append(response.json())

    def relay_request(method: str, path: str, payload: dict, *, timeout: float):
        response = client.request(method, path, json=payload)
        assert response.status_code == 200, f"{path}: {response.text}"
        return response.json()

    monkeypatch.setattr(hook, "relay_request", relay_request)
    monkeypatch.setattr(hook._common, "relay_request", relay_request)
    monkeypatch.setattr(
        hook,
        "pallium_request",
        lambda *_args, **_kwargs: pytest.fail("Relay wake text must not become memory"),
    )
    monkeypatch.setattr(hook, "emit_context", lambda text, _event: contexts.append(text))
    hook._common.pin_container("drain-target", scope["container_ref"])
    monkeypatch.setattr(
        hook,
        "read_hook_input",
        lambda: {
            "cwd": str(tmp_path),
            "session_id": "drain-target",
            "prompt": codex_wake._wake_prompt(),
        },
    )

    for index in range(9):
        send(index)
    assert len(scheduled) == 9
    scheduled.clear()

    with pytest.raises(SystemExit):
        hook._HOOK_STARTED_AT = hook.time.monotonic()
        hook.main()
    assert len(scheduled) == 8
    assert {
        call[0]["deliveries"][0]["delivery_id"] for call in scheduled
    } == {sent[8]["deliveries"][0]["delivery_id"]}
    assert all(call[1] == scope for call in scheduled)
    first_relay, first_scope = contexts[0].rsplit("\n\n", 1)
    assert first_relay.count("[Pallium Relay message") == 8
    assert first_relay.endswith("[Relay: 1 more; Pallium continues.]")
    assert len(first_relay) <= hook.RELAY_BATCH_OUTPUT_BUDGET
    assert first_scope.startswith("[Pallium scope — ")

    send(9)
    assert len(scheduled) == 9
    with pytest.raises(SystemExit):
        hook._HOOK_STARTED_AT = hook.time.monotonic()
        hook.main()
    assert len(scheduled) == 9
    assert len(contexts) == 2
    assert contexts[1].count("[Pallium Relay message") == 2
    assert "[Relay:" not in contexts[1]
    combined = "\n".join(contexts)
    for index in range(10):
        assert combined.count(f"message_id: drain-{index}\n") == 1
        assert combined.count(f"\nwork-{index} →\n") == 1
        delivery_id = sent[index]["deliveries"][0]["delivery_id"]
        assert combined.count(f"delivery_id: {delivery_id}\n") == 1
        status = client.get(f"/relay/messages/{sent[index]['message_id']}", params=scope)
        assert status.status_code == 200, status.text
        row = status.json()["deliveries"][0]
        assert (row["delivery_id"], row["state"], row["attempts"]) == (delivery_id, "delivered", 1)

@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_actual_codex_hook_keeps_maximum_delivery_with_notice_inside_budget(
    client, monkeypatch, tmp_path, relay_admission_clock,
) -> None:
    from integrations.codex.hooks import user_prompt_submit as hook
    from storage import sqlite_queue

    scope = {
        "container_ref": SCOPE["container_ref"],
    }
    state_dir = tmp_path / "maximum-hook-state"
    monkeypatch.setattr(hook._common, "STATE_DIR", state_dir)
    monkeypatch.setattr(hook._common, "SESSIONS_DIR", state_dir / "sessions")
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda _: ([], 0))
    monkeypatch.setattr("app.dependencies.schedule_codex_relay_wake", lambda *_args, **_kwargs: None)

    sender = "s" * 255
    target = "maximum-target"
    native_queue_time = sqlite_queue.time
    with relay_admission_clock(
        client.app.state.pallium_service._storage, expected_admissions=2,
    ):
        for runtime, session in (("claude-code", sender), ("codex", target)):
            assert client.post("/relay/turn", json={
                "runtime": runtime,
                "session_ref": session,
                **scope,
            }).status_code == 200
    assert sqlite_queue.time is native_queue_time

    parent_id = "p" * 128
    parent = client.post("/relay/messages", json={
        "sender_runtime": "claude-code",
        "sender_session_ref": sender,
        "recipient": f"codex:{target}",
        "message_id": parent_id,
        "payload": "parent",
        **scope,
    }).json()
    parent_claim = client.post("/relay/turn", json={
        "runtime": "codex",
        "session_ref": target,
        "max_messages": 1,
        **scope,
    }).json()["deliveries"][0]
    assert client.post("/relay/deliveries/ack", json={
        "delivery_id": parent_claim["delivery_id"],
        "claim_token": parent_claim["claim_token"],
        **scope,
    }).status_code == 200
    assert parent["message_id"] == parent_id

    maximum = client.post("/relay/messages", json={
        "sender_runtime": "claude-code",
        "sender_session_ref": sender,
        "recipient": f"codex:{target}",
        "message_id": "m" * 128,
        "in_reply_to": parent_id,
        "payload": "😀" * 16000,
        **scope,
    }).json()
    siblings = []
    for index in range(7):
        response = client.post("/relay/messages", json={
            "sender_runtime": "claude-code", "sender_session_ref": sender,
            "recipient": f"codex:{target}", "message_id": f"envelope-sibling-{index}",
            "payload": "sibling", **scope,
        })
        assert response.status_code == 200, response.text
        siblings.append(response.json())
    later = client.post("/relay/messages", json={
        "sender_runtime": "claude-code",
        "sender_session_ref": sender,
        "recipient": f"codex:{target}",
        "message_id": "later",
        "payload": "later",
        **scope,
    }).json()

    def relay_request(method: str, path: str, payload: dict, *, timeout: float):
        response = client.request(method, path, json=payload)
        assert response.status_code == 200, f"{path}: {response.text}"
        return response.json()

    contexts = []
    monkeypatch.setattr(hook, "relay_request", relay_request)
    monkeypatch.setattr(hook._common, "relay_request", relay_request)
    monkeypatch.setattr(
        hook,
        "pallium_request",
        lambda *_args, **_kwargs: pytest.fail("Relay must skip memory"),
    )
    monkeypatch.setattr(hook, "emit_context", lambda text, _event: contexts.append(text))
    hook._common.pin_container(target, scope["container_ref"])
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": str(tmp_path),
        "session_id": target,
        "prompt": codex_wake._wake_prompt(),
    })

    with pytest.raises(SystemExit):
        hook._HOOK_STARTED_AT = hook.time.monotonic()
        hook.main()

    assert len(contexts) == 1
    relay_text, scope_line = contexts[0].rsplit("\n\n", 1)
    message_ids = [
        line.removeprefix("message_id: ")
        for line in relay_text.splitlines() if line.startswith("message_id: ")
    ]
    backlog = [maximum, *siblings, later]
    assert 1 <= len(message_ids) <= hook.RELAY_BATCH_MAX_MESSAGES == 8
    assert message_ids == [item["message_id"] for item in backlog[:len(message_ids)]]
    preview_chars = relay_text.count("😀")
    assert 0 < preview_chars < 16000
    assert f"{16000 - preview_chars} characters omitted" in relay_text
    assert f'pallium_relay_status(message_id="{maximum["message_id"]}", offset={preview_chars})' in relay_text
    restored = "😀" * preview_chars
    offset = preview_chars
    while offset is not None:
        page = client.get(
            f"/relay/messages/{maximum['message_id']}",
            params={**scope, "offset": offset, "page_size": 1500},
        )
        assert page.status_code == 200, page.text
        continuation = page.json()
        assert continuation["payload_offset"] == offset
        assert continuation["payload_total_chars"] == 16000
        assert 0 < len(continuation["payload"]) <= 1500
        restored += continuation["payload"]
        end = offset + len(continuation["payload"])
        assert offset < end <= 16000
        offset = continuation["next_offset"]
        if offset is None:
            assert end == 16000
        else:
            assert offset == end
    assert restored == maximum["payload"]
    remaining = len(backlog) - len(message_ids)
    assert remaining >= 1
    assert relay_text.endswith(f"[Relay: {remaining} more; Pallium continues.]")
    assert len(relay_text) <= hook.RELAY_BATCH_OUTPUT_BUDGET
    assert len(scope_line) <= hook.RELAY_OUTPUT_BUDGET
    for item in backlog:
        status = client.get(f"/relay/messages/{item['message_id']}", params=scope)
        assert status.status_code == 200, status.text
        row = status.json()["deliveries"][0]
        delivered = item["message_id"] in message_ids
        assert row["delivery_id"] == item["deliveries"][0]["delivery_id"]
        assert (row["state"], row["attempts"]) == (("delivered", 1) if delivered else ("pending", 0))
    assert maximum["message_id"] in message_ids
    assert later["message_id"] not in message_ids

def test_hook_ack_rearms_next_codex_batch_without_changing_ack_contract(client, monkeypatch) -> None:
    from itertools import count
    from types import SimpleNamespace
    from storage import sqlite_queue

    app = FastAPI()
    app.include_router(build_router(
        client.app.state.pallium_service,
        relay_storage=client.app.state.pallium_service._storage,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route = TestClient(app)
    with patch("app.dependencies.schedule_codex_relay_wake") as schedule:
        # Registration prepares this ACK journey; restore native time before the contract checks.
        native_queue_time = sqlite_queue.time
        with monkeypatch.context() as setup_patch:
            setup_time = SimpleNamespace(**vars(native_queue_time))
            setup_time.monotonic = count(step=0.001).__next__
            setup_patch.setattr(sqlite_queue, "time", setup_time)
            for runtime, session in (("claude-code", "sender"), ("codex", "target")):
                assert route.post("/relay/turn", json={
                    "runtime": runtime, "session_ref": session, **SCOPE,
                }).status_code == 200
        assert sqlite_queue.time is native_queue_time
        sent = []
        for message_id in ("batch-1", "batch-2"):
            response = route.post("/relay/messages", json={
                "sender_runtime": "claude-code",
                "sender_session_ref": "sender",
                "recipient": "codex:target",
                "message_id": message_id,
                "payload": "x" * 1500,
                **SCOPE,
            })
            assert response.status_code == 200
            sent.append(response.json())

        schedule.reset_mock()
        turn = route.post("/relay/turn", json={
            "runtime": "codex", "session_ref": "target", "max_chars": 2400, "max_messages": 1, **SCOPE,
        }).json()
        assert len(turn["deliveries"]) == 1 and turn["has_more"] is True
        claimed = turn["deliveries"][0]
        ack_body = {
            "delivery_id": claimed["delivery_id"],
            "claim_token": claimed["claim_token"],
            **SCOPE,
        }
        assert route.post(
            "/relay/deliveries/ack", json={**ack_body, "claim_token": "stale"},
        ).status_code == 409
        schedule.assert_not_called()

        ack = route.post("/relay/deliveries/ack", json=ack_body)
        assert ack.status_code == 200
        assert set(ack.json()) == {
            "delivery_id", "state", "delivered_at", "already_delivered",
        }
        wake, scope = schedule.call_args.args
        assert scope == SCOPE
        assert wake["recipient"] == "codex:target"
        assert wake["deliveries"] == [{
            "delivery_id": sent[1]["deliveries"][0]["delivery_id"],
            "state": "pending",
            "recipient_endpoint_id": sent[1]["deliveries"][0]["recipient_endpoint_id"],
            "recipient_runtime": "codex",
            "recipient_session_ref": "target",
            "recipient_container_ref": SCOPE["container_ref"],
        }]

        duplicate = route.post("/relay/deliveries/ack", json=ack_body)
        assert duplicate.status_code == 200
        assert duplicate.json()["already_delivered"] is True
        assert schedule.call_count == 2

        second = route.post("/relay/turn", json={
            "runtime": "codex", "session_ref": "target", **SCOPE,
        }).json()["deliveries"][0]
        schedule.reset_mock()
        assert route.post("/relay/deliveries/mcp-ack", json={
            "delivery_id": second["delivery_id"],
            "receipt": second["receipt"],
            **SCOPE,
        }).status_code == 200
        schedule.assert_not_called()

        third = route.post("/relay/messages", json={
            "sender_runtime": "claude-code",
            "sender_session_ref": "sender",
            "recipient": "codex:target",
            "payload": "callback failure remains fail-soft",
            **SCOPE,
        }).json()
        route.post("/relay/messages", json={
            "sender_runtime": "claude-code",
            "sender_session_ref": "sender",
            "recipient": "codex:target",
            "payload": "pending candidate invokes the callback",
            **SCOPE,
        }).raise_for_status()
        claimed_third = route.post("/relay/turn", json={
            "runtime": "codex",
            "session_ref": "target",
            "max_messages": 1,
            **SCOPE,
        }).json()["deliveries"][0]
        schedule.reset_mock()
        schedule.side_effect = RuntimeError("wake failure")
        assert route.post("/relay/deliveries/ack", json={
            "delivery_id": claimed_third["delivery_id"],
            "claim_token": claimed_third["claim_token"],
            **SCOPE,
        }).status_code == 200
        assert third["deliveries"][0]["delivery_id"] == claimed_third["delivery_id"]
        schedule.assert_called_once()

    properties = app.openapi()["components"]["schemas"]["RelayAckResponse"]["properties"]
    assert set(properties) == {
        "delivery_id", "state", "delivered_at", "already_delivered",
    }

    turn_limit = (
        app.openapi()["components"]["schemas"]["RelayTurnRequest"]
        ["properties"]["max_messages"]
    )
    assert turn_limit["default"] == 3
    assert turn_limit["minimum"] == 0

def test_build_router_normalizes_endpoint_send_for_codex_wake(client) -> None:
    app = FastAPI()
    app.include_router(build_router(
        client.app.state.pallium_service,
        relay_storage=client.app.state.pallium_service._storage,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route = TestClient(app)
    target_scope = {"container_ref": "git:example.test/target"}
    source_scope = {"container_ref": "git:example.test/source"}
    target = route.post("/relay/turn", json={"runtime": "codex", "session_ref": "target-session", **target_scope})
    assert target.status_code == 200
    endpoint_id = target.json()["session"]["endpoint_id"]
    assert route.post("/relay/turn", json={"runtime": "claude-code", "session_ref": "sender", **source_scope}).status_code == 200
    assert route.post("/relay/sessions/name", json={"runtime": "codex", "session_ref": "target-session", "alias": "target", **target_scope}).status_code == 200
    with patch("app.dependencies.schedule_codex_relay_wake") as schedule:
        response = route.post("/relay/messages", json={
            "sender_runtime": "claude-code", "sender_session_ref": "sender",
            "recipient": endpoint_id, "payload": "wake", **source_scope,
        })
    assert response.status_code == 200
    wake, scope = schedule.call_args.args
    assert scope == target_scope
    assert wake["recipient"] == "codex:target-session"



@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_ack_rearm_after_scope_transition_uses_live_container_and_historical_delivery_snapshot(client, relay_admission_clock) -> None:
    app = FastAPI()
    app.include_router(build_router(
        client.app.state.pallium_service,
        relay_storage=client.app.state.pallium_service._storage,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route = TestClient(app)
    old = {"container_ref": "git:example.test/wake-old"}
    new = {"container_ref": "git:example.test/wake-new"}
    sender = {"container_ref": "git:example.test/wake-sender"}
    with patch("app.dependencies.schedule_codex_relay_wake") as schedule:
        from storage import sqlite_queue

        storage = client.app.state.pallium_service._storage
        native_time = sqlite_queue.time
        native_begin = storage._begin_relay_immediate
        with relay_admission_clock(storage, expected_admissions=2):
            assert route.post("/relay/turn", json={"runtime": "claude-code", "session_ref": "sender", **sender}).status_code == 200
            registered = route.post("/relay/turn", json={"runtime": "codex", "session_ref": "target", **old})
            assert registered.status_code == 200
        assert sqlite_queue.time is native_time
        assert storage._begin_relay_immediate == native_begin
        endpoint = registered.json()["session"]["endpoint_id"]
        sent = []
        for message_id in ("transition-batch-1", "transition-batch-2"):
            response = route.post("/relay/messages", json={
                "sender_runtime": "claude-code", "sender_session_ref": "sender",
                "recipient": endpoint, "message_id": message_id,
                "payload": "wake payload", **sender,
            })
            assert response.status_code == 200, response.text
            sent.append(response.json())

        schedule.reset_mock()
        claimed = route.post("/relay/turn", json={
            "runtime": "codex", "session_ref": "target", "max_messages": 1, **old,
        }).json()["deliveries"][0]
        moved = route.post("/relay/turn", json={
            "runtime": "codex", "session_ref": "target", "max_chars": 1, "max_messages": 1,
            "previous_container_ref": old["container_ref"],
            "previous_endpoint_id": endpoint, "previous_scope_generation": 0, **new,
        })
        assert moved.status_code == 200, moved.text
        assert moved.json()["session"]["endpoint_id"] == endpoint
        assert moved.json()["session"]["scope_generation"] == 1
        assert moved.json()["deliveries"] == []

        # ACK through the historical snapshot: the endpoint is now live in new.
        ack = route.post("/relay/deliveries/ack", json={
            "delivery_id": claimed["delivery_id"],
            "claim_token": claimed["claim_token"],
            **old,
        })
        assert ack.status_code == 200, ack.text
        schedule.assert_called_once()
        wake, live_scope = schedule.call_args.args
        assert live_scope == new
        assert wake["recipient"] == "codex:target"
        assert wake["deliveries"][0]["delivery_id"] == sent[1]["deliveries"][0]["delivery_id"]
        assert wake["deliveries"][0]["recipient_container_ref"] == new["container_ref"]

        stored = route.get(f"/relay/messages/{sent[1]['message_id']}", params=old).json()["deliveries"][0]
        assert stored["recipient_container_ref"] == old["container_ref"]
        assert stored["state"] == "pending"

def test_relay_turn_callback_rearms_only_after_success(client) -> None:
    callbacks = []
    app = FastAPI()
    app.include_router(create_router(
        client.app.state.pallium_service,
        relay_service=RelayService(client.app.state.pallium_service._storage),
        relay_turn_callback=lambda request, result: callbacks.append(
            (request, result)
        ),
    ))
    route_client = TestClient(app)
    delivery_id = "relay-delivery-" + "a" * 32
    response = route_client.post("/relay/turn", json={
        "runtime": "codex",
        "session_ref": "target",
        "wake_delivery_id": delivery_id,
        **SCOPE,
    })
    assert response.status_code == 200
    assert len(callbacks) == 1
    request, result = callbacks[0]
    assert request["wake_delivery_id"] == delivery_id
    assert result["session"]["session_ref"] == "target"

    assert route_client.post("/relay/turn", json={
        "runtime": "codex", "session_ref": "target", **SCOPE,
    }).status_code == 200
    assert callbacks[-1][0]["wake_delivery_id"] is None

    invalid = [
        {
            "runtime": "codex",
            "session_ref": "target",
            "wake_delivery_id": "relay-delivery-invalid",
            **SCOPE,
        },
        {
            "runtime": "claude-code",
            "session_ref": "target",
            "wake_delivery_id": delivery_id,
            **SCOPE,
        },
    ]
    for body in invalid:
        assert route_client.post("/relay/turn", json=body).status_code == 422
    assert len(callbacks) == 2

@pytest.mark.parametrize("queue_delay_ms", (0, 500))
def test_relay_turn_logs_correlated_service_and_route_ready_timing(client, caplog, monkeypatch, queue_delay_ms) -> None:
    import re
    import time
    from api import routes

    native_monotonic = time.monotonic
    clock = [0.0]
    local_time = SimpleNamespace(**vars(time))
    local_time.monotonic = lambda: clock[0]
    monkeypatch.setattr(routes, "time", local_time)

    callbacks, events = [], []
    app = FastAPI()
    relay = RelayService(client.app.state.pallium_service._storage)

    def successful_turn(**request):
        # This test measures route logging; adjacent tests exercise actual SQLite claims.
        events.append("turn")
        clock[0] += .25
        return {
            "session": {
                "endpoint_id": "relay-session-" + "a" * 32,
                "runtime": request["runtime"], "session_ref": request["session_ref"],
                "container_ref": request["container_ref"], "state": "active",
                "first_seen_at": "2026-01-01T00:00:00Z", "last_seen_at": "2026-01-01T00:00:00Z",
            },
            "deliveries": [], "has_more": False, "remaining_count": 0,
        }

    monkeypatch.setattr(relay, "turn", successful_turn)

    def delayed_callback(request, result):
        events.append("callback")
        callbacks.append((request, result))
        clock[0] += .125

    async def runner(operation):
        clock[0] += queue_delay_ms / 1000
        return operation()

    app.include_router(create_router(
        client.app.state.pallium_service,
        relay_service=relay,
        relay_turn_callback=delayed_callback,
        relay_runner=runner,
    ))
    route = TestClient(app)
    delivery_id = "relay-delivery-" + "b" * 32
    caplog.set_level(logging.INFO, logger="api.routes")

    response = route.post("/relay/turn", json={
        "runtime": "codex",
        "session_ref": "target",
        "wake_delivery_id": delivery_id,
        **SCOPE,
    })
    assert response.status_code == 200
    assert response.json()["session"]["session_ref"] == "target"
    assert len(callbacks) == 1
    assert events == ["turn", "callback"]
    records = [record.getMessage() for record in caplog.records if delivery_id in record.getMessage()]
    assert len(records) == 1
    snapshot_suffix = re.escape(
        " snapshot_phase_ms={'connection': 'unknown', 'sql': 'unknown', "
        "'decode_validation': 'unknown', 'settlement': 'unknown'} "
        "snapshot_pool={'pool_size': 'unknown', 'pool_overflow': 'unknown'} expiry_detected_at=none"
    )
    match = re.fullmatch(
        rf"relay_turn_timing delivery_ref={delivery_id} service_ms=(\d+) route_ready_ms=(\d+) outcome=ready "
        rf"worker_start_ms=(\d+) snapshot_ms=(\d+) error_status=none error_category=none" + snapshot_suffix,
        records[0],
    )
    assert match, records[0]
    service_ms, route_ready_ms, worker_start_ms, snapshot_ms = map(int, match.groups())
    assert route_ready_ms >= service_ms
    assert (service_ms, route_ready_ms) == (250, 375 + queue_delay_ms)
    assert (worker_start_ms, snapshot_ms) == (queue_delay_ms, 0)
    assert clock[0] == .375 + queue_delay_ms / 1000 and time.monotonic is native_monotonic
    assert SCOPE["container_ref"] not in records[0]

    caplog.clear()
    without_wake_id = route.post("/relay/turn", json={
        "runtime": "codex", "session_ref": "target", **SCOPE,
    })
    assert without_wake_id.status_code == 200
    assert events == ["turn", "callback", "turn", "callback"]
    assert not any("service_ms=" in record.getMessage() for record in caplog.records)

    caplog.clear()
    invalid = route.post("/relay/turn", json={
        "runtime": "codex",
        "session_ref": "target",
        "wake_delivery_id": "relay-delivery-invalid",
        **SCOPE,
    })
    assert invalid.status_code == 422
    assert events == ["turn", "callback", "turn", "callback"]
    assert not any("service_ms=" in record.getMessage() for record in caplog.records)

def test_relay_turn_logs_service_time_when_exact_wake_fails(
    client, caplog, monkeypatch,
) -> None:
    import re
    import time
    from api import routes

    native_monotonic = time.monotonic
    clock = [0.0]
    local_time = SimpleNamespace(**vars(time))
    local_time.monotonic = lambda: clock[0]
    monkeypatch.setattr(routes, "time", local_time)

    relay = RelayService(client.app.state.pallium_service._storage)

    def snapshot(_request):
        clock[0] += .125

    def unavailable_turn(**_kwargs):
        clock[0] += .25
        raise RelayUnavailableError("unavailable")

    monkeypatch.setattr(relay, "turn", unavailable_turn)
    app = FastAPI()
    app.include_router(create_router(
        client.app.state.pallium_service,
        relay_service=relay,
        relay_turn_snapshot_callback=snapshot,
    ))
    delivery_id = "relay-delivery-" + "d" * 32
    caplog.set_level(logging.INFO, logger="api.routes")
    response = TestClient(app).post("/relay/turn", json={
        "runtime": "codex",
        "session_ref": "target",
        "wake_delivery_id": delivery_id,
        **SCOPE,
    })
    assert response.status_code == 501
    records = [
        record.getMessage() for record in caplog.records
        if "relay_turn_timing" in record.getMessage()
    ]
    assert len(records) == 1
    snapshot_suffix = re.escape(
        " snapshot_phase_ms={'connection': 'unknown', 'sql': 'unknown', "
        "'decode_validation': 'unknown', 'settlement': 'unknown'} "
        "snapshot_pool={'pool_size': 'unknown', 'pool_overflow': 'unknown'} "
        "expiry_detected_at=none request_owner=unknown blocking_owner=unknown"
    )
    match = re.fullmatch(
        rf"relay_turn_timing delivery_ref={delivery_id} service_ms=(\d+) "
        rf"route_ready_ms=(\d+) outcome=error worker_start_ms=0 snapshot_ms=125 "
        rf"error_status=501 error_category=http_error" + snapshot_suffix,
        records[0],
    )
    assert match, records[0]
    service_ms, route_ready_ms = map(int, match.groups())
    assert service_ms >= 10
    assert route_ready_ms >= service_ms
    assert (service_ms, route_ready_ms) == (250, 375)
    assert clock[0] == .375 and time.monotonic is native_monotonic
    assert SCOPE["container_ref"] not in records[0]

@pytest.mark.parametrize("failure,status,category", [
    ("conflict", 409, "conflict"), ("busy", 503, "busy"),
    ("missing", 404, "http_error"), ("invalid", 422, "http_error"),
    ("http", 418, "http_error"), ("unexpected", None, "unexpected"),
    ("expiry_lookalike", 409, "conflict"), ("http_conflict", 409, "conflict"),
])
def test_relay_turn_logs_safe_failure_category(client, caplog, monkeypatch, failure, status, category):
    from fastapi import HTTPException
    from core.errors import ImmediateTransactionBusyError
    from core.relay import RelayConflictError, RelayNotFoundError

    note = "fixture-note-alpha"
    session_ref = "fixture-session-alpha"
    error = {
        "conflict": RelayConflictError(note), "busy": ImmediateTransactionBusyError(note),
        "missing": RelayNotFoundError(note), "invalid": ValueError(note),
        "http": HTTPException(418, detail={"fixture-note": note}), "unexpected": RuntimeError(note),
        "expiry_lookalike": RelayConflictError("Relay claim request expired: " + note),
        "http_conflict": HTTPException(409, detail={"reason": "Relay claim request expired", "fixture-note": note}),
    }[failure]
    relay = RelayService(client.app.state.pallium_service._storage)

    def fail(**_kwargs):
        raise error

    monkeypatch.setattr(relay, "turn", fail)
    app = FastAPI()
    app.include_router(create_router(client.app.state.pallium_service, relay_service=relay))
    caplog.set_level(logging.INFO, logger="api.routes")
    delivery_id = "relay-delivery-" + "e" * 32
    body = {"runtime": "codex", "session_ref": session_ref, "wake_delivery_id": delivery_id, **SCOPE}
    with TestClient(app) as route:
        if status is None:
            with pytest.raises(RuntimeError) as observed:
                route.post("/relay/turn", json=body)
            assert observed.value is error
        else:
            response = route.post("/relay/turn", json=body)
            assert response.status_code == status
            if failure in {"conflict", "invalid"}:
                assert response.json() == {"detail": note}
            elif failure == "expiry_lookalike":
                assert response.json() == {"detail": "Relay claim request expired: " + note}
            elif failure in {"http", "http_conflict"}:
                assert response.json() == {"detail": error.detail}
            elif failure == "busy":
                assert response.json() == {"detail": {"code": "relay_busy", "retryable": True}}
    records = [r.getMessage() for r in caplog.records if r.getMessage().startswith("relay_turn_timing")]
    assert len(records) == 1
    # Appended diagnostic dictionaries contain spaces; retain the original scalar-prefix checks.
    timing_prefix, separator, _diagnostics = records[0].partition(" snapshot_phase_ms=")
    assert separator == " snapshot_phase_ms="
    fields = dict(part.split("=", 1) for part in timing_prefix.split()[1:])
    assert fields["error_status"] == (str(status) if status is not None else "none")
    assert fields["error_category"] == category
    assert int(fields["worker_start_ms"]) >= 0 and int(fields["snapshot_ms"]) >= 0
    assert note not in records[0] and session_ref not in records[0]
    assert SCOPE["container_ref"] not in records[0]


@pytest.mark.parametrize("failure", ("cancelled", "http"))
def test_relay_turn_logs_failure_before_worker_entry(client, caplog, failure):
    import asyncio
    from concurrent.futures import CancelledError
    from fastapi import HTTPException

    async def refused(_operation):
        if failure == "cancelled":
            raise asyncio.CancelledError()
        raise HTTPException(409, detail="Relay claim request expired")

    app = FastAPI()
    app.include_router(create_router(client.app.state.pallium_service, relay_runner=refused))
    caplog.set_level(logging.INFO, logger="api.routes")
    body = {"runtime": "codex", "session_ref": "target", "wake_delivery_id": "relay-delivery-" + "f" * 32, **SCOPE}
    with TestClient(app) as route:
        if failure == "cancelled":
            with pytest.raises(CancelledError):
                route.post("/relay/turn", json=body)
        else:
            response = route.post("/relay/turn", json=body)
            assert response.status_code == 409 and response.json() == {"detail": "Relay claim request expired"}
    records = [r.getMessage() for r in caplog.records if r.getMessage().startswith("relay_turn_timing")]
    assert len(records) == 1
    assert "service_ms=none" in records[0]
    status, category = ("none", "cancelled") if failure == "cancelled" else ("409", "claim_expired")
    expiry_checkpoint = "none" if failure == "cancelled" else "unknown"
    snapshot_suffix = (
        " snapshot_phase_ms={'connection': 'unknown', 'sql': 'unknown', "
        "'decode_validation': 'unknown', 'settlement': 'unknown'} "
        "snapshot_pool={'pool_size': 'unknown', 'pool_overflow': 'unknown'} "
        f"expiry_detected_at={expiry_checkpoint} request_owner=unknown blocking_owner=unknown"
    )
    assert records[0].endswith(
        f"worker_start_ms=none snapshot_ms=none error_status={status} error_category={category}"
        + snapshot_suffix
    )


def test_relay_turn_logs_actual_expiry_without_claim_then_preserves_delivery_lifecycle(client, caplog):
    payload = "fixture-message-beta"
    endpoints = {}
    for session in ("metadata-sender", "metadata-target"):
        response = client.post("/relay/turn", json={"runtime": "codex", "session_ref": session, **SCOPE})
        assert response.status_code == 200, response.text
        endpoints[session] = response.json()["session"]["endpoint_id"]
    message = client.post("/relay/messages", json={"sender_runtime": "codex",
        "sender_session_ref": "metadata-sender", "recipient": endpoints["metadata-target"],
        "payload": payload, **SCOPE})
    assert message.status_code == 200, message.text
    message_id = message.json()["message_id"]
    delivery_id = message.json()["deliveries"][0]["delivery_id"]
    before = client.get("/relay/messages/" + message_id, params=SCOPE).json()["deliveries"][0]
    caplog.clear()
    caplog.set_level(logging.INFO, logger="api.routes")
    body = {"runtime": "codex", "session_ref": "metadata-target", "max_chars": 2400,
        "wake_delivery_id": delivery_id, **SCOPE}
    expired = client.post("/relay/turn", json={**body, "claim_expires_at_ms": 1})
    assert expired.status_code == 409
    assert expired.json() == {"detail": "Relay claim request expired"}
    after = client.get("/relay/messages/" + message_id, params=SCOPE).json()["deliveries"][0]
    assert after == before and after["state"] == "pending" and after["attempts"] == 0
    records = [r.getMessage() for r in caplog.records if r.getMessage().startswith("relay_turn_timing")]
    assert len(records) == 1
    timing_prefix, separator, diagnostics = records[0].partition(" snapshot_phase_ms=")
    assert separator == " snapshot_phase_ms="
    assert timing_prefix.endswith("error_status=409 error_category=claim_expired")
    assert " expiry_detected_at=before_acquisition request_owner=" in diagnostics
    assert " blocking_owner=" in diagnostics
    assert payload not in records[0] and SCOPE["container_ref"] not in records[0]
    fresh = client.post("/relay/turn", json=body)
    assert fresh.status_code == 200, fresh.text
    claim, = fresh.json()["deliveries"]
    assert claim["delivery_id"] == delivery_id and claim["payload"] == payload
    ack = client.post("/relay/deliveries/ack", json={"delivery_id": delivery_id,
        "claim_token": claim["claim_token"], **SCOPE})
    assert ack.status_code == 200, ack.text
    final = client.get("/relay/messages/" + message_id, params=SCOPE).json()["deliveries"][0]
    assert final["state"] == "delivered" and final["attempts"] == 1


def test_delivery_specific_turn_claims_exact_message_beyond_normal_limit(client) -> None:
    callbacks = []
    app = FastAPI()
    app.include_router(create_router(
        client.app.state.pallium_service,
        relay_service=RelayService(client.app.state.pallium_service._storage),
        relay_turn_callback=lambda request, result: callbacks.append(
            (request, result)
        ),
    ))
    route = TestClient(app)
    assert route.post("/relay/turn", json={
        "runtime": "claude-code", "session_ref": "sender", **SCOPE,
    }).status_code == 200
    target = route.post("/relay/turn", json={
        "runtime": "codex", "session_ref": "target", **SCOPE,
    }).json()["session"]
    sent = []
    for index in range(4):
        response = route.post("/relay/messages", json={
            "sender_runtime": "claude-code",
            "sender_session_ref": "sender",
            "recipient": target["endpoint_id"],
            "message_id": f"exact-wake-order-{index}",
            "payload": f"queued message {index}",
            **SCOPE,
        })
        assert response.status_code == 200, response.text
        sent.append(response.json())

    expected = sent[-1]["deliveries"][0]["delivery_id"]
    response = route.post("/relay/turn", json={
        "runtime": "codex",
        "session_ref": "target",
        "max_messages": 1,
        "wake_delivery_id": expected,
        **SCOPE,
    })
    assert response.status_code == 200, response.text
    result = response.json()
    assert [item["delivery_id"] for item in result["deliveries"]] == [expected]
    assert result["has_more"] is True
    assert result["remaining_count"] == 3
    assert callbacks[-1][0]["wake_delivery_id"] == expected
    for unavailable in (expected, "relay-delivery-" + "f" * 32):
        unavailable_result = route.post("/relay/turn", json={
            "runtime": "codex",
            "session_ref": "target",
            "max_messages": 1,
            "wake_delivery_id": unavailable,
            **SCOPE,
        }).json()
        assert unavailable_result["deliveries"] == []
        assert unavailable_result["has_more"] is True
        assert unavailable_result["remaining_count"] == 3
    for message in sent[:-1]:
        status = route.get(
            f"/relay/messages/{message['message_id']}", params=SCOPE
        )
        assert status.status_code == 200
        assert status.json()["deliveries"][0]["state"] == "pending"

def test_relay_turn_callback_failure_keeps_successful_response(client) -> None:
    app = FastAPI()
    app.include_router(create_router(
        client.app.state.pallium_service,
        relay_service=RelayService(client.app.state.pallium_service._storage),
        relay_turn_callback=lambda _request, _result: (_ for _ in ()).throw(RuntimeError("callback")),
    ))
    response = TestClient(app).post("/relay/turn", json={"runtime": "codex", "session_ref": "target", **SCOPE})
    assert response.status_code == 200

def test_build_router_turn_never_releases_actual_codex_wake_state(client, monkeypatch) -> None:
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    with patch("app.codex_wake.threading.Thread") as thread:
        _schedule(_delivery())
        assert codex_wake._scheduled_session_generations
        app = FastAPI()
        app.include_router(build_router(
            client.app.state.pallium_service,
            relay_storage=client.app.state.pallium_service._storage,
            relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
        ))
        route = TestClient(app)
        assert route.post("/relay/turn", json={"runtime": "bad", "session_ref": "target-session", **SCOPE}).status_code == 422
        assert codex_wake._scheduled_session_generations
        assert route.post("/relay/turn", json={
            "runtime": "codex",
            "session_ref": "target-session",
            "container_ref": "git:example.test/wrong",
        }).status_code == 200
        assert codex_wake._scheduled_session_generations
        assert route.post("/relay/turn", json={"runtime": "codex", "session_ref": "target-session", **SCOPE}).status_code == 200
        assert codex_wake._scheduled_session_generations
        assert codex_wake._scheduled_delivery_ids == {"delivery-1"}
        _schedule(_delivery("delivery-2"))
    assert thread.call_count == 1


def test_failed_old_generation_cannot_submit_or_clear_replacement(monkeypatch) -> None:
    registry = CodexWakeRegistry()
    endpoint_id = "relay-session-" + "a" * 32
    old = registry.reserve(
        recipient_endpoint_id=endpoint_id, delivery_id="delivery-old",
        session_ref="target-session", container_ref=SCOPE["container_ref"],
    )
    assert old is not None
    assert registry.release_delivery("delivery-old") == old
    new = registry.reserve(
        recipient_endpoint_id=endpoint_id, delivery_id="delivery-new",
        session_ref="target-session", container_ref=SCOPE["container_ref"],
    )
    assert new is not None and new.generation > old.generation
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    with patch("app.codex_wake._start_launch") as start:
        codex_wake._wake_after_debounce(old, registry)
    start.assert_not_called()
    assert registry.snapshot(endpoint_id) == new


def test_ack_during_process_wait_releases_without_deadlock(
    monkeypatch, tmp_path,
) -> None:
    registry = CodexWakeRegistry()
    endpoint_id = "relay-session-" + "a" * 32
    reservation = registry.reserve(
        recipient_endpoint_id=endpoint_id, delivery_id="delivery",
        session_ref="target-session", container_ref=SCOPE["container_ref"],
    )
    assert reservation is not None
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    started = threading.Event()
    finish = threading.Event()
    completed = threading.Event()
    process = MagicMock(returncode=0)

    def communicate(*, timeout: float):
        assert timeout == 30
        started.set()
        assert finish.wait(10)
        completed.set()
        return None, ""

    process.communicate.side_effect = communicate
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    with patch("app.codex_wake._codex_home", return_value=codex_home), patch(
        "app.codex_wake._popen", return_value=process,
    ) as popen:
        worker = threading.Thread(
            target=codex_wake._wake_after_debounce, args=(reservation, registry),
        )
        worker.start()
        try:
            assert started.wait(10)
            assert codex_wake.release_codex_relay_wake(
                "delivery", registry=registry,
            )
        finally:
            finish.set()
            worker.join(timeout=10)
    popen.assert_called_once()
    assert not worker.is_alive()
    assert completed.is_set()
    assert registry.snapshot(endpoint_id) is None

def test_idempotent_send_schedules_one_codex_wake(client, monkeypatch) -> None:
    monkeypatch.setattr(
        "app.dependencies.schedule_codex_relay_wake",
        codex_wake.schedule_codex_relay_wake,
    )
    registry = _sqlite_wake_registry(client.app.state.pallium_service._storage)
    app = FastAPI()
    app.include_router(build_router(
        client.app.state.pallium_service,
        relay_storage=client.app.state.pallium_service._storage,
        codex_wake_registry=registry,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route = TestClient(app)
    assert route.post(
        "/relay/turn",
        json={"runtime": "codex", "session_ref": "sender", **SCOPE},
    ).status_code == 200
    assert route.post(
        "/relay/turn",
        json={"runtime": "codex", "session_ref": "target-session", **SCOPE},
    ).status_code == 200
    body = {
        "sender_runtime": "codex",
        "sender_session_ref": "sender",
        "recipient": "codex:target-session",
        "payload": "one persisted request",
        "message_id": "stable-wake-message",
        **SCOPE,
    }
    with patch("app.codex_wake.threading.Thread") as thread:
        first = route.post("/relay/messages", json=body)
        second = route.post("/relay/messages", json=body)

    assert first.status_code == second.status_code == 200
    assert first.json()["message_id"] == second.json()["message_id"]
    assert thread.call_count == 1
    assert codex_wake._scheduled_delivery_ids == {
        first.json()["deliveries"][0]["delivery_id"]
    }


@pytest.mark.parametrize("authority_state", ["valid", "missing-row", "malformed-row", "read-error"])
def test_exclusive_trial_endpoint_suppresses_send_and_recovery_native_wake(client, monkeypatch, authority_state) -> None:
    from app.dependencies import recover_expired_relay_wakes

    storage = client.app.state.pallium_service._storage
    registry = _sqlite_wake_registry(storage)
    app = FastAPI()
    app.include_router(build_router(
        client.app.state.pallium_service,
        relay_storage=storage,
        codex_wake_registry=registry,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route = TestClient(app)
    scope = {"container_ref": "git:example.test/exclusive-trial"}
    for runtime, session in (("claude-code", "sender"), ("codex", "trial"), ("codex", "ordinary")):
        assert route.post("/relay/turn", json={
            "runtime": runtime, "session_ref": session, **scope,
        }).status_code == 200
    trial_endpoint = route.post("/relay/turn", json={
        "runtime": "codex", "session_ref": "trial", **scope,
    }).json()["session"]["endpoint_id"]
    relay = RelayService(storage)
    assert relay.enroll_codex_trial(
        endpoint_id=trial_endpoint, session_ref="trial",
        container_ref=scope["container_ref"], trial_id="fixed-trial",
    ) is True
    assert relay.codex_trial_native_suppressed(trial_endpoint) is True
    if authority_state in {"missing-row", "malformed-row"}:
        statement = (
            "DELETE FROM relay_codex_trial WHERE recipient_endpoint_id = :endpoint"
            if authority_state == "missing-row" else
            "UPDATE relay_codex_trial SET spent = 9 WHERE recipient_endpoint_id = :endpoint"
        )
        with storage._begin_relay_immediate() as db:
            db.execute(text(statement), {"endpoint": trial_endpoint})
    elif authority_state == "read-error":
        def failed_authority_read(_self, _endpoint):
            raise OSError("fixture-read-error")
        monkeypatch.setattr(RelayService, "codex_trial_native_suppressed", failed_authority_read)
    with patch("app.dependencies.schedule_codex_relay_wake") as schedule:
        sent = route.post("/relay/messages", json={
            "sender_runtime": "claude-code", "sender_session_ref": "sender",
            "recipient": trial_endpoint, "payload": "pending trial payload", **scope,
        })
        assert sent.status_code == 200
        assert sent.json()["deliveries"][0]["state"] == "pending"
        recover_expired_relay_wakes(relay, ClaudeWakeRegistry(), registry)
        schedule.assert_not_called()

        if authority_state != "read-error":
            ordinary = route.post("/relay/messages", json={
                "sender_runtime": "claude-code", "sender_session_ref": "sender",
                "recipient": "codex:ordinary", "payload": "ordinary payload", **scope,
            })
            assert ordinary.status_code == 200
            schedule.assert_called_once()
    readback = route.get(f"/relay/messages/{sent.json()['message_id']}", params=scope)
    assert readback.status_code == 200
    assert readback.json()["deliveries"][0]["state"] == "pending"


def test_exclusive_trial_install_waits_for_inflight_native_reservation(client, monkeypatch) -> None:
    storage = client.app.state.pallium_service._storage
    relay = RelayService(storage)
    registry = _sqlite_wake_registry(storage)
    app = FastAPI()
    app.include_router(build_router(client.app.state.pallium_service, relay_storage=storage,
                                    codex_wake_registry=registry, relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event)))
    route = TestClient(app)
    scope = {"container_ref": "git:example.test/trial-install-race"}
    for runtime, session in (("claude-code", "sender"), ("codex", "target")):
        assert route.post("/relay/turn", json={
            "runtime": runtime, "session_ref": session, **scope,
        }).status_code == 200
    endpoint = relay.turn(runtime="codex", session_ref="target", **scope)["session"]["endpoint_id"]
    scheduled = threading.Event()
    release = threading.Event()
    attempting_install = threading.Event()
    installed = threading.Event()
    outcome = {}

    def reserve_then_hold(result, _scope, **_kwargs):
        delivery = result["deliveries"][0]
        assert registry.reserve(
            recipient_endpoint_id=endpoint, delivery_id=delivery["delivery_id"],
            session_ref="target", container_ref=scope["container_ref"],
        ) is not None
        scheduled.set()
        assert release.wait(3)

    monkeypatch.setattr("app.dependencies.schedule_codex_relay_wake", reserve_then_hold)

    def send():
        outcome["send"] = route.post("/relay/messages", json={
            "sender_runtime": "claude-code", "sender_session_ref": "sender",
            "recipient": endpoint, "payload": "pending exact payload", **scope,
        })

    def install():
        attempting_install.set()
        with registry._lock:
            outcome["install"] = relay.enroll_codex_trial(
                endpoint_id=endpoint, session_ref="target",
                container_ref=scope["container_ref"], trial_id="single-trial",
            )
        installed.set()

    sender = threading.Thread(target=send)
    installer = threading.Thread(target=install)
    try:
        sender.start()
        assert scheduled.wait(3)
        installer.start()
        assert attempting_install.wait(3)
        assert not installed.wait(.05)
    finally:
        release.set()
        sender.join(timeout=3)
        if installer.ident is not None:
            installer.join(timeout=3)
    assert not sender.is_alive() and not installer.is_alive()
    assert outcome["send"].status_code == 200
    assert outcome["install"] is False
    assert registry.snapshot(endpoint) is not None
    assert not relay.codex_trial_native_suppressed(endpoint)


@pytest.mark.parametrize("durable", [False, True])
@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_exclusive_trial_binding_and_spend_survive_restart_and_later_delivery(
    client, durable, relay_admission_clock,
) -> None:
    from storage import sqlite_queue

    storage = client.app.state.pallium_service._storage
    native_time, native_begin = sqlite_queue.time, storage._begin_relay_immediate
    registry = _sqlite_wake_registry(storage)
    app = FastAPI()
    app.include_router(build_router(
        client.app.state.pallium_service, relay_storage=storage,
        codex_wake_registry=registry,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route = TestClient(app)
    scope = {"container_ref": "git:example.test/trial-spent"}
    with relay_admission_clock(storage, expected_admissions=3):
        for runtime, session in (("claude-code", "sender"), ("codex", "target")):
            assert route.post("/relay/turn", json={"runtime": runtime, "session_ref": session, **scope}).status_code == 200
        endpoint = route.post("/relay/turn", json={
            "runtime": "codex", "session_ref": "target", **scope,
        }).json()["session"]["endpoint_id"]
    assert sqlite_queue.time is native_time
    assert storage._begin_relay_immediate == native_begin
    relay = RelayService(storage)
    assert relay.enroll_codex_trial(
        endpoint_id=endpoint, session_ref="target", container_ref=scope["container_ref"],
        trial_id="one-trial",
    )
    with patch("app.dependencies.schedule_codex_relay_wake") as schedule:
        sent = route.post("/relay/messages", json={
            "sender_runtime": "claude-code", "sender_session_ref": "sender",
            "recipient": endpoint, "payload": "pending exact payload", **scope,
            **({"expires_in_seconds": None} if durable else {}),
        })
        assert sent.status_code == 200
        schedule.assert_not_called()
    delivery_id = sent.json()["deliveries"][0]["delivery_id"]
    assert relay.bind_codex_trial_delivery(endpoint_id=endpoint, trial_id="one-trial", delivery_id=delivery_id)
    assert relay.spend_codex_trial(endpoint_id=endpoint, trial_id="one-trial", delivery_id=delivery_id)

    restarted = RelayService(storage)
    assert restarted.codex_trial_native_suppressed(endpoint)
    assert not restarted.spend_codex_trial(endpoint_id=endpoint, trial_id="one-trial", delivery_id=delivery_id)
    later = route.post("/relay/messages", json={
        "sender_runtime": "claude-code", "sender_session_ref": "sender",
        "recipient": endpoint, "payload": "later payload", **scope,
    })
    assert later.status_code == 200
    assert not restarted.bind_codex_trial_delivery(
        endpoint_id=endpoint, trial_id="one-trial",
        delivery_id=later.json()["deliveries"][0]["delivery_id"],
    )


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
@pytest.mark.parametrize("changed_before", ["bind", "spend"])
@pytest.mark.parametrize("change", ["closed", "expired"])
def test_exclusive_trial_rejects_stale_endpoint_or_delivery_before_native_action(
    client, changed_before, change, relay_admission_clock,
) -> None:
    from storage import sqlite_queue

    storage = client.app.state.pallium_service._storage
    native_time, native_begin = sqlite_queue.time, storage._begin_relay_immediate
    relay = RelayService(storage)
    app = FastAPI()
    app.include_router(build_router(client.app.state.pallium_service, relay_storage=storage, relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event)))
    route = TestClient(app)
    scope = {"container_ref": "git:example.test/trial-closed"}
    with relay_admission_clock(storage, expected_admissions=3):
        for runtime, session in (("claude-code", "sender"), ("codex", "target")):
            assert route.post("/relay/turn", json={"runtime": runtime, "session_ref": session, **scope}).status_code == 200
        endpoint = route.post("/relay/turn", json={
            "runtime": "codex", "session_ref": "target", **scope,
        }).json()["session"]["endpoint_id"]
    assert sqlite_queue.time is native_time
    assert storage._begin_relay_immediate == native_begin
    assert relay.enroll_codex_trial(
        endpoint_id=endpoint, session_ref="target", container_ref=scope["container_ref"],
        trial_id="closed-trial",
    )
    sent = route.post("/relay/messages", json={
        "sender_runtime": "claude-code", "sender_session_ref": "sender",
        "recipient": endpoint, "payload": "pending trial", **scope,
    })
    assert sent.status_code == 200
    delivery_id = sent.json()["deliveries"][0]["delivery_id"]
    if changed_before == "spend":
        assert relay.bind_codex_trial_delivery(
            endpoint_id=endpoint, trial_id="closed-trial", delivery_id=delivery_id,
        )
    if change == "closed":
        assert route.post("/relay/sessions/close", json={
            "runtime": "codex", "session_ref": "target", **scope,
        }).status_code == 200
    else:
        from storage.sqlite_schema import RelayMessageRecord
        with storage._begin_relay_immediate() as db:
            db.get(RelayMessageRecord, sent.json()["message_id"]).expires_at = (
                datetime.now(timezone.utc) - timedelta(seconds=1)
            )
    if changed_before == "bind":
        assert not relay.bind_codex_trial_delivery(
            endpoint_id=endpoint, trial_id="closed-trial", delivery_id=delivery_id,
        )
    else:
        assert not relay.spend_codex_trial(
            endpoint_id=endpoint, trial_id="closed-trial", delivery_id=delivery_id,
        )


def test_exclusive_trial_rejects_endpoint_scope_generation_aba_before_action(client) -> None:
    storage = client.app.state.pallium_service._storage
    relay = RelayService(storage)
    app = FastAPI()
    app.include_router(build_router(client.app.state.pallium_service, relay_storage=storage, relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event)))
    route = TestClient(app)
    old = {"container_ref": "git:example.test/trial-aba-old"}
    new = {"container_ref": "git:example.test/trial-aba-new"}
    assert route.post("/relay/turn", json={"runtime": "claude-code", "session_ref": "sender", **old}).status_code == 200
    target = route.post("/relay/turn", json={"runtime": "codex", "session_ref": "target", **old})
    assert target.status_code == 200
    endpoint = target.json()["session"]["endpoint_id"]
    assert relay.enroll_codex_trial(
        endpoint_id=endpoint, session_ref="target", container_ref=old["container_ref"], trial_id="aba-trial",
    )
    sent = route.post("/relay/messages", json={
        "sender_runtime": "claude-code", "sender_session_ref": "sender",
        "recipient": endpoint, "payload": "pending exact payload", **old,
    })
    assert sent.status_code == 200
    delivery_id = sent.json()["deliveries"][0]["delivery_id"]
    assert relay.bind_codex_trial_delivery(endpoint_id=endpoint, trial_id="aba-trial", delivery_id=delivery_id)
    moved = route.post("/relay/turn", json={
        "runtime": "codex", "session_ref": "target", "max_messages": 0,
        "previous_container_ref": old["container_ref"], "previous_endpoint_id": endpoint,
        "previous_scope_generation": 0, **new,
    })
    assert moved.status_code == 200
    assert moved.json()["session"]["scope_generation"] == 1
    returned = route.post("/relay/turn", json={
        "runtime": "codex", "session_ref": "target", "max_messages": 0,
        "previous_container_ref": new["container_ref"], "previous_endpoint_id": endpoint,
        "previous_scope_generation": 1, **old,
    })
    assert returned.status_code == 200
    assert returned.json()["session"]["scope_generation"] == 2
    assert not relay.spend_codex_trial(endpoint_id=endpoint, trial_id="aba-trial", delivery_id=delivery_id)


def _record_recovered_hook_evidence(evidence, boundary, phase, value=None, *, timeout=None):
    try:
        if len(evidence) >= 32:
            return
        event = {"boundary": boundary, "phase": phase}
        if phase == "exception":
            event["category"] = next((
                category for kind, category in (
                    (TimeoutError, "timeout"), (AssertionError, "assertion"),
                    (OSError, "os_error"), (ValueError, "value_error"),
                ) if isinstance(value, kind)
            ), "other")
        elif phase == "response" and type(value) is int:
            event["status"] = value
        elif phase == "return":
            event["kind"] = (
                "none" if value is None else "dict" if type(value) is dict
                else "tuple" if type(value) is tuple else "other"
            )
            if boundary == "lock":
                event["acquired"] = value is not None
            elif boundary == "state_write":
                event["written"] = value is True
            elif boundary == "format" and type(value) is tuple and len(value) == 2 and type(value[1]) is list:
                event["rendered_count"] = len(value[1])
        if type(timeout) in (int, float) and 0 <= timeout <= 60:
            event["timeout"] = timeout
        evidence.append(event)
    except BaseException:
        pass


@contextmanager
def _observe_recovered_hook(monkeypatch, hook, evidence):
    def observe(original, boundary):
        def observed(*args, **kwargs):
            _record_recovered_hook_evidence(evidence, boundary, "entry", timeout=kwargs.get("timeout"))
            try:
                result = original(*args, **kwargs)
            except BaseException as error:
                _record_recovered_hook_evidence(evidence, boundary, "exception", error)
                raise
            _record_recovered_hook_evidence(evidence, boundary, "return", result)
            return result
        return observed

    with monkeypatch.context() as spies:
        for namespace, name, boundary in (
            (hook, "relay_turn", "turn"), (hook, "format_relay", "format"),
            (hook._common, "_acquire_session_lock", "lock"),
            (hook._common, "_write_session_state_locked", "state_write"),
        ):
            spies.setattr(namespace, name, observe(getattr(namespace, name), boundary))
        yield


@pytest.mark.parametrize("recording_fails", [False, True])
def test_recovered_hook_evidence_preserves_calls_and_restores_spies(monkeypatch, recording_fails):
    class BrokenEvidence(list):
        def append(self, value):
            raise RuntimeError("fixture-recording-error")

    evidence = BrokenEvidence() if recording_fails else []
    fixture_item = "fixture-item-gamma"
    result = {"fixture-result": fixture_item}
    formatted = ("fixture-format-gamma", [result])
    lock = object()
    error = RuntimeError("fixture-turn-error")
    turn = MagicMock(side_effect=[result, error])
    formatting = MagicMock(return_value=formatted)
    acquire = MagicMock(return_value=lock)
    write = MagicMock(return_value=True)
    hook = SimpleNamespace(relay_turn=turn, format_relay=formatting, _common=SimpleNamespace(
        _acquire_session_lock=acquire, _write_session_state_locked=write,
    ))
    with pytest.raises(RuntimeError) as failure:
        with _observe_recovered_hook(monkeypatch, hook, evidence):
            assert hook.relay_turn(timeout=1.5) is result
            assert hook._common._acquire_session_lock(timeout=1.5) is lock
            assert hook._common._write_session_state_locked() is True
            assert hook.format_relay() is formatted
            hook.relay_turn()
    assert failure.value is error
    assert hook.relay_turn is turn and hook.format_relay is formatting
    assert hook._common._acquire_session_lock is acquire
    assert hook._common._write_session_state_locked is write
    assert turn.call_count == 2 and all(mock.call_count == 1 for mock in (formatting, acquire, write))
    assert "fixture-" not in repr(evidence) and fixture_item not in repr(evidence)
    if recording_fails:
        assert evidence == []
    else:
        assert {"boundary": "lock", "phase": "return", "kind": "other", "acquired": True} in evidence
        assert {"boundary": "state_write", "phase": "return", "kind": "other", "written": True} in evidence
        assert {"boundary": "format", "phase": "return", "kind": "tuple", "rendered_count": 1} in evidence
        for _ in range(40):
            _record_recovered_hook_evidence(evidence, "http_turn", "response", 200)
        assert len(evidence) == 32


def test_crash_after_claim_rewakes_and_actual_codex_hook_delivers_once(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path, capsys, *, force_setup_refusal=False,
) -> None:
    import storage.sqlite_relay as sqlite_relay
    from app.dependencies import recover_expired_relay_wakes
    from integrations.codex.hooks import user_prompt_submit as hook
    from tests.codex_wake_setup import initialize_empty_wake_registry

    clock = [datetime(2030, 9, 5, tzinfo=timezone.utc)]

    def controlled_now(value=None):
        current = value or clock[0]
        return current if current.tzinfo is not None else current.replace(tzinfo=timezone.utc)

    monkeypatch.setattr(sqlite_relay, "_now", controlled_now)
    storage = client.app.state.pallium_service._storage
    relay = RelayService(storage)
    registry_root = tmp_path / "wake-registry"
    registry = CodexWakeRegistry(relay_service=relay, legacy_state_dir=registry_root)
    initialize_empty_wake_registry(
        registry, relay, storage, expected_database=tmp_path / "test-relay.db", legacy=registry_root,
        monkeypatch=monkeypatch, force_refusal=force_setup_refusal,
    )
    workers = []
    native_prompts = []
    retry_launched = threading.Event()

    def schedule(result, scope, **kwargs):
        worker = codex_wake.schedule_codex_relay_wake(
            result, scope, **kwargs
        )
        workers.append(worker)
        return worker

    def launch(session_ref, prompt):
        native_prompts.append((session_ref, prompt))
        if len(native_prompts) == 2:
            retry_launched.set()
        return None, ("queued", None, 0)

    monkeypatch.setattr("app.dependencies.schedule_codex_relay_wake", schedule)
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    monkeypatch.setattr(codex_wake, "_start_launch", launch)
    app = FastAPI()
    app.include_router(build_router(
        client.app.state.pallium_service,
        relay_storage=storage,
        codex_wake_registry=registry,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route = TestClient(app)
    assert route.post("/relay/turn", json={
        "runtime": "claude-code", "session_ref": "sender", **SCOPE,
    }).status_code == 200
    assert route.post("/relay/turn", json={
        "runtime": "codex", "session_ref": "crash-target", **SCOPE,
    }).status_code == 200
    sent_response = route.post("/relay/messages", json={
        "sender_runtime": "claude-code",
        "sender_session_ref": "sender",
        "recipient": "codex:crash-target",
        "payload": "😀" * 1500,
        **SCOPE,
    })
    assert sent_response.status_code == 200
    sent = sent_response.json()
    workers[0].join(timeout=2)
    assert not workers[0].is_alive()
    assert native_prompts == [(
        "crash-target",
        codex_wake._wake_prompt(sent["deliveries"][0]["delivery_id"]),
    )]
    reservation = registry.reservations()[0]
    assert reservation.outcome == "accepted"
    assert reservation.correlated_claim_attempts is None

    state_dir = tmp_path / "timeout-hook-state"
    monkeypatch.setattr(hook._common, "STATE_DIR", state_dir)
    monkeypatch.setattr(hook._common, "SESSIONS_DIR", state_dir / "sessions")
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda _: ([], 0))
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: SCOPE["container_ref"])
    monkeypatch.setattr(
        hook,
        "pallium_request",
        lambda *_args, **_kwargs: pytest.fail(
            "timed-out Relay wake must not query memory"
        ),
    )
    timeout_contexts: list[str] = []
    monkeypatch.setattr(
        hook, "emit_context", lambda output, _event: timeout_contexts.append(output)
    )
    timed_out_turn: dict = {}

    def timeout_after_server_claim(
        method: str, path: str, payload: dict, *, timeout: float, deadline=None
    ):
        response = route.request(method, path, json=payload)
        assert response.status_code == 200, response.text
        body = response.json() if response.content else None
        if path == "/relay/turn":
            timed_out_turn.update(body)
            return None
        return body

    monkeypatch.setattr(hook, "relay_request", timeout_after_server_claim)
    monkeypatch.setattr(hook._common, "relay_request", timeout_after_server_claim)
    hook._common.pin_container("crash-target", SCOPE["container_ref"])
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": str(tmp_path),
        "session_id": "crash-target",
        "prompt": codex_wake._wake_prompt(
            sent["deliveries"][0]["delivery_id"]
        ),
    })
    with pytest.raises(SystemExit):
        hook._HOOK_STARTED_AT = hook.time.monotonic()
        hook.main()

    assert json.loads(capsys.readouterr().out)["decision"] == "block"
    assert timeout_contexts == []
    claimed = timed_out_turn["deliveries"][0]
    assert claimed["delivery_id"] == sent["deliveries"][0]["delivery_id"]
    assert relay.message_status(
        message_id=sent["message_id"], **SCOPE
    )["deliveries"][0]["state"] == "claimed"
    reservation = registry.reservations()[0]
    assert reservation.correlated_claim_attempts is None
    assert claimed["attempts"] == 1
    committed = relay.codex_wake_reservation_state(delivery_id=claimed["delivery_id"])
    assert (
        committed["delivery_id"], committed["recipient_endpoint_id"],
        committed["state"], committed["stored_state"], committed["attempts"],
        committed["codex_wake_generation"],
    ) == (
        reservation.delivery_id, reservation.recipient_endpoint_id,
        "claimed", "claimed", 1, reservation.generation,
    )

    registry = _sqlite_wake_registry(storage, registry_root)
    assert registry.reservations()[0] == reservation
    assert relay.codex_wake_reservation_state(delivery_id=claimed["delivery_id"]) == committed
    recovered_app = FastAPI()
    recovered_app.include_router(build_router(
        client.app.state.pallium_service,
        relay_storage=storage,
        codex_wake_registry=registry,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route = TestClient(recovered_app)

    clock[0] += timedelta(seconds=61)
    recover_expired_relay_wakes(
        relay, ClaudeWakeRegistry(), codex_registry=registry
    )
    assert retry_launched.wait(2)
    assert len(native_prompts) == 2
    assert native_prompts[-1] == (
        "crash-target",
        codex_wake._wake_prompt(claimed["delivery_id"]),
    )
    replacement = registry.reservations()[0]
    assert replacement.generation > reservation.generation
    assert replacement.correlated_claim_attempts is None

    state_dir = tmp_path / "recovered-hook-state"
    monkeypatch.setattr(hook._common, "STATE_DIR", state_dir)
    monkeypatch.setattr(hook._common, "SESSIONS_DIR", state_dir / "sessions")
    contexts: list[str] = []
    monkeypatch.setattr(
        hook, "emit_context", lambda output, _event: contexts.append(output)
    )

    evidence = []

    def relay_request(method: str, path: str, payload: dict, *, timeout: float, deadline=None):
        operation = "http_other"
        try:
            operation = {
                ("POST", "/relay/turn"): "http_turn",
                ("GET", "/relay/sessions"): "http_sessions",
                ("POST", "/relay/deliveries/ack"): "http_ack",
            }.get((method, path), "http_other")
        except BaseException:
            pass
        _record_recovered_hook_evidence(evidence, operation, "entry", timeout=timeout)
        try:
            response = route.request(method, path, json=payload)
            _record_recovered_hook_evidence(evidence, operation, "response", response.status_code)
            assert response.status_code == 200, response.text
            return response.json() if response.content else None
        except BaseException as error:
            _record_recovered_hook_evidence(evidence, operation, "exception", error)
            raise

    monkeypatch.setattr(hook, "relay_request", relay_request)
    monkeypatch.setattr(hook._common, "relay_request", relay_request)
    hook._common.pin_container("crash-target", SCOPE["container_ref"])
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": str(tmp_path),
        "session_id": "crash-target",
        "prompt": codex_wake._wake_prompt(claimed["delivery_id"]),
    })

    with _observe_recovered_hook(monkeypatch, hook, evidence):
        with pytest.raises(SystemExit):
            hook._HOOK_STARTED_AT = hook.time.monotonic()
            hook.main()

    assert len(contexts) == 1 and contexts[0].count("😀") == 1500, (
        "recovered_hook_evidence=" + json.dumps(evidence, separators=(",", ":"))
    )
    delivered = relay.message_status(
        message_id=sent["message_id"], **SCOPE
    )["deliveries"][0]
    assert delivered["state"] == "delivered"
    assert delivered["attempts"] == 2
    assert registry.reservations() == ()
    recover_expired_relay_wakes(
        relay, ClaudeWakeRegistry(), codex_registry=registry
    )
    assert len(native_prompts) == 2
    assert relay.turn(
        runtime="codex", session_ref="crash-target", **SCOPE
    )["deliveries"] == []


def test_crash_after_claim_hook_recovers_empty_setup_refusal(client, monkeypatch, tmp_path, capsys):
    test_crash_after_claim_rewakes_and_actual_codex_hook_delivers_once(
        client, monkeypatch, tmp_path, capsys, force_setup_refusal=True,
    )


def test_late_exact_hook_claim_is_correlated_before_expired_wake_sweep(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import time

    import storage.sqlite_relay as sqlite_relay
    from app.dependencies import recover_expired_relay_wakes
    from integrations.codex.hooks import user_prompt_submit as hook

    clock = [datetime(2030, 9, 5, tzinfo=timezone.utc)]
    def controlled_now(value=None):
        current = value or clock[0]
        return current if current.tzinfo is not None else current.replace(tzinfo=timezone.utc)

    monkeypatch.setattr(sqlite_relay, "_now", controlled_now)
    storage = client.app.state.pallium_service._storage
    relay = RelayService(storage)
    registry = _sqlite_wake_registry(storage, tmp_path / "wake-registry")
    workers, native_submissions = [], []
    retry_submitted = threading.Event()

    def schedule(result, scope, **kwargs):
        worker = codex_wake.schedule_codex_relay_wake(result, scope, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr("app.dependencies.schedule_codex_relay_wake", schedule)
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)

    def launch(session, prompt):
        native_submissions.append((session, prompt))
        if len(native_submissions) == 2:
            retry_submitted.set()
        return None, ("queued", None, 0)

    monkeypatch.setattr(codex_wake, "_start_launch", launch)
    app = FastAPI()
    app.include_router(build_router(
        client.app.state.pallium_service, relay_storage=storage,
        codex_wake_registry=registry,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route = TestClient(app)
    for runtime, session in (("claude-code", "sender"), ("codex", "late-target")):
        assert route.post("/relay/turn", json={
            "runtime": runtime, "session_ref": session, **SCOPE,
        }).status_code == 200
    sent = route.post("/relay/messages", json={
        "sender_runtime": "claude-code", "sender_session_ref": "sender",
        "recipient": "codex:late-target", "message_id": "late-claim-first",
        "payload": "first payload", **SCOPE,
    })
    assert sent.status_code == 200, sent.text
    sent = sent.json()
    first_id = sent["deliveries"][0]["delivery_id"]
    assert workers[0] is not None
    workers[0].join(timeout=2)
    assert not workers[0].is_alive()
    initial = registry.reservations()[0]

    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import time

    hook_done, claim_done, response_done = threading.Event(), threading.Event(), threading.Event()
    times, events = {}, []

    class Server(ThreadingHTTPServer):
        daemon_threads = True

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if self.path == "/relay/turn":
                assert hook_done.wait(5)
                # Legacy callers omit the new optional expiry; retain every late-claim recovery oracle.
                legacy_body = json.loads(body)
                assert type(legacy_body.pop("claim_expires_at_ms")) is int
                body = json.dumps(legacy_body).encode("utf-8")
            response = route.request("POST", self.path, content=body, headers={
                "content-type": self.headers.get("Content-Type", "application/json"),
            })
            if self.path == "/relay/turn":
                times["claim"] = time.monotonic()
                claim_done.set()
            try:
                self.send_response(response.status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response.content)))
                self.end_headers()
                self.wfile.write(response.content)
            except (ConnectionAbortedError, BrokenPipeError, OSError):
                pass
            finally:
                if self.path == "/relay/turn":
                    response_done.set()

        def log_message(self, *_args):
            return

    server = Server(("127.0.0.1", 0), Handler)
    monkeypatch.setattr(hook._common, "PALLIUM_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    events = []
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": str(tmp_path), "session_id": "late-target",
        "prompt": codex_wake._wake_prompt(first_id),
    })
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_: ([], 0))
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: SCOPE["container_ref"])
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "discover_work_refs", lambda *_: hook._common.WorkRefDiscovery())
    monkeypatch.setattr(hook, "pallium_request", lambda *_a, **_k: pytest.fail(
        "exact wake must not query memory"
    ))

    def record_event(**event):
        events.append(event)
        if event.get("stage") == "relay_request_completed":
            times["hook"] = time.monotonic()
            hook_done.set()

    monkeypatch.setattr(hook, "record_codex_wake_event", record_event)
    try:
        with pytest.raises(SystemExit):
            hook._HOOK_STARTED_AT = hook.time.monotonic()
            hook.main()
        assert claim_done.wait(3) and response_done.wait(3)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    request_event = next(event for event in events if event["stage"] == "relay_request_completed")
    assert request_event["outcome"] == "unavailable" and request_event["elapsed_ms"] >= 1800
    assert times["claim"] > times["hook"]
    claimed = route.get(f"/relay/messages/{sent['message_id']}", params=SCOPE).json()["deliveries"][0]
    assert (claimed["delivery_id"], claimed["state"], claimed["attempts"]) == (first_id, "claimed", 1)
    correlated = registry.reservations()[0]
    assert correlated == initial and correlated.correlated_claim_attempts is None
    committed = relay.codex_wake_reservation_state(delivery_id=first_id)
    assert (
        committed["delivery_id"], committed["recipient_endpoint_id"],
        committed["state"], committed["stored_state"], committed["attempts"],
        committed["codex_wake_generation"],
    ) == (
        correlated.delivery_id, correlated.recipient_endpoint_id,
        "claimed", "claimed", 1, correlated.generation,
    )

    later = route.post("/relay/messages", json={
        "sender_runtime": "claude-code", "sender_session_ref": "sender",
        "recipient": "codex:late-target", "message_id": "late-claim-successor",
        "payload": "later payload", **SCOPE,
    })
    assert later.status_code == 200, later.text
    later = later.json()
    later_id = later["deliveries"][0]["delivery_id"]
    assert len(native_submissions) == 1

    clock[0] += timedelta(seconds=61)
    recover_expired_relay_wakes(relay, ClaudeWakeRegistry(), codex_registry=registry)
    assert retry_submitted.wait(2)
    current = registry.reservations()[0]
    assert current.generation > initial.generation
    assert current.delivery_id == first_id and current.correlated_claim_attempts is None
    assert len(native_submissions) == 2
    later_state = route.get(f"/relay/messages/{later['message_id']}", params=SCOPE).json()["deliveries"][0]
    assert (later_state["delivery_id"], later_state["state"], later_state["attempts"]) == (later_id, "pending", 0)

def test_pending_and_expired_codex_work_rewakes_after_real_app_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    import app.main as main
    import storage.sqlite_relay as sqlite_relay
    from app.config import AppConfig
    from storage.vector_index import VectorIndexConfig

    clock = [datetime(2030, 9, 5, tzinfo=timezone.utc)]

    def controlled_now(value=None):
        current = value or clock[0]
        return current if current.tzinfo is not None else current.replace(tzinfo=timezone.utc)

    monkeypatch.setattr(sqlite_relay, "_now", controlled_now)
    config = AppConfig(
        storage_backend="sqlite",
        sqlite_url=f"sqlite:///{tmp_path / 'relay.db'}",
        default_use_case="demo_agent_memory",
        semantic_packages=DEMO_SEMANTIC_PACKAGES,
        vector_index=VectorIndexConfig(enabled=False),
    )
    original_start = main.start_claude_wake_reconciler
    monkeypatch.setattr(
        main, "start_claude_wake_reconciler", lambda *_args, **_kwargs: None
    )
    with TestClient(create_app(config), client=("127.0.0.1", 50000)) as http_a:
        relay = RelayService(http_a.app.state.pallium_service._storage)
        relay.turn(runtime="claude-code", session_ref="sender", **SCOPE)
        relay.turn(runtime="codex", session_ref="restart-target", **SCOPE)
        sent = relay.send(
            sender_runtime="claude-code",
            sender_session_ref="sender",
            recipient="codex:restart-target",
            payload="persisted Codex crash ✓",
            **SCOPE,
        )
        claimed = relay.turn(
            runtime="codex", session_ref="restart-target", **SCOPE
        )["deliveries"][0]
        assert claimed["delivery_id"] == sent["deliveries"][0]["delivery_id"]
        relay.turn(runtime="codex", session_ref="pending-target", **SCOPE)
        pending = relay.send(
            sender_runtime="claude-code",
            sender_session_ref="sender",
            recipient="codex:pending-target",
            payload="persisted pending Codex wake ✓",
            **SCOPE,
        )

    clock[0] += timedelta(seconds=61)
    scheduled = threading.Event()
    wake_calls: list[tuple[dict, dict]] = []

    def schedule(result: dict, scope: dict, **_kwargs) -> None:
        wake_calls.append((result, scope))
        if len(wake_calls) == 2:
            scheduled.set()

    monkeypatch.setattr("app.dependencies.schedule_codex_relay_wake", schedule)
    monkeypatch.setattr(main, "start_claude_wake_reconciler", original_start)
    app_b = create_app(config)
    with TestClient(app_b, client=("127.0.0.1", 50000)) as http_b:
        # The app reports startup before its background recovery sweep completes.
        assert scheduled.wait(timeout=5), f"restart recovery scheduled {len(wake_calls)}/2 wakes"
        assert len(wake_calls) == 2
        assert {
            call[0]["deliveries"][0]["delivery_id"] for call in wake_calls
        } == {
            claimed["delivery_id"],
            pending["deliveries"][0]["delivery_id"],
        }
        assert all(call[1] == SCOPE for call in wake_calls)

        from integrations.codex.hooks import user_prompt_submit as hook

        state_dir = tmp_path / "restart-hook-state"
        monkeypatch.setattr(hook._common, "STATE_DIR", state_dir)
        monkeypatch.setattr(hook._common, "SESSIONS_DIR", state_dir / "sessions")
        monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda _: ([], 0))
        monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: SCOPE["container_ref"])
        monkeypatch.setattr(
            hook,
            "pallium_request",
            lambda *_args, **_kwargs: pytest.fail("Relay recovery must not ingest synthetic memory"),
        )
        contexts: list[str] = []
        monkeypatch.setattr(hook, "emit_context", lambda output, _event: contexts.append(output))

        def relay_request(method: str, path: str, payload: dict, *, timeout: float):
            response = http_b.request(method, path, json=payload)
            assert response.status_code == 200, response.text
            return response.json() if response.content else None

        monkeypatch.setattr(hook, "relay_request", relay_request)
        monkeypatch.setattr(hook._common, "relay_request", relay_request)
        hook._common.pin_container("restart-target", SCOPE["container_ref"])
        monkeypatch.setattr(hook, "read_hook_input", lambda: {
            "cwd": str(tmp_path),
            "session_id": "restart-target",
            "prompt": codex_wake._wake_prompt(),
        })
        with pytest.raises(SystemExit):
            hook._HOOK_STARTED_AT = hook.time.monotonic()
            hook.main()
        hook._common.pin_container("pending-target", SCOPE["container_ref"])
        monkeypatch.setattr(hook, "read_hook_input", lambda: {
            "cwd": str(tmp_path),
            "session_id": "pending-target",
            "prompt": codex_wake._wake_prompt(),
        })
        with pytest.raises(SystemExit):
            hook._HOOK_STARTED_AT = hook.time.monotonic()
            hook.main()

        relay = RelayService(http_b.app.state.pallium_service._storage)
        assert len(contexts) == 2
        assert any("persisted Codex crash ✓" in context for context in contexts)
        assert any("persisted pending Codex wake ✓" in context for context in contexts)
        delivered = relay.message_status(message_id=sent["message_id"], **SCOPE)["deliveries"][0]
        assert delivered["state"] == "delivered" and delivered["attempts"] == 2
        pending_delivered = relay.message_status(
            message_id=pending["message_id"], **SCOPE
        )["deliveries"][0]
        assert pending_delivered["state"] == "delivered"
        assert pending_delivered["attempts"] == 1
        wake_calls.clear()
        assert relay.turn(
            runtime="codex", session_ref="restart-target", **SCOPE
        )["deliveries"] == []
        assert wake_calls == []

    reconciler = app_b.state._claude_wake_reconciler
    assert reconciler._thread is not None and not reconciler._thread.is_alive()

@pytest.mark.parametrize(
    "rejection",
    [
        "delivery_endpoint",
        "delivery_session",
        "delivery_container",
        "snapshot_runtime",
        "snapshot_endpoint",
        "snapshot_session",
        "snapshot_container",
        "legacy",
        "absent",
        "gap",
        "truncated",
        "pruned",
        "has_more",
        "missing_flag",
        "scope_generation",
        "accepted",
        "reserved",
        "retry_safe",
        "missing_prepared",
        "bad_attempt",
        "newer_accepted",
        "newer_prepared",
        "duplicate_sequence",
        "trailing_wrong_attempt_association",
        "duplicate_association",
        "other_trailing_stage",
        "pre_completion_association",
    ],
)
def test_restart_trace_association_rejects_ambiguous_evidence(
    rejection: str,
) -> None:
    retained = CodexWakeReservation(
        "relay-session-" + "a" * 32,
        "relay-delivery-" + "1" * 32,
        "target",
        SCOPE["container_ref"],
        1,
        "uncertain",
    )
    attempt_id = "relay-activation-" + "b" * 32
    trace = {
        "contract": "relay-delivery-trace/v1",
        "legacy": False,
        "absent": False,
        "gap": False,
        "truncated": False,
        "pruned": False,
        "has_more": False,
        "delivery_snapshots": [{
            "delivery_id": retained.delivery_id,
            "state": "pending",
            "recipient_runtime": "codex",
            "recipient_endpoint_id": retained.recipient_endpoint_id,
            "recipient_session_ref": retained.session_ref,
            "recipient_container_ref": retained.container_ref,
        }],
        "events": [
            {
                "sequence": 1,
                "attempt_id": attempt_id,
                "delivery_id": retained.delivery_id,
                "shared": False,
                "stage": "prepared",
            },
            {
                "sequence": 2,
                "attempt_id": attempt_id,
                "delivery_id": retained.delivery_id,
                "shared": False,
                "stage": "completed",
                "outcome": "uncertain",
                "native_retry_safe": False,
            },
        ],
    }
    delivery = {
        "delivery_id": "relay-delivery-" + "2" * 32,
        "recipient_runtime": "codex",
        "recipient_endpoint_id": retained.recipient_endpoint_id,
        "recipient_session_ref": retained.session_ref,
        "recipient_container_ref": retained.container_ref,
    }

    if rejection.startswith("delivery_"):
        field = "recipient_" + rejection.removeprefix("delivery_") + "_ref"
        if rejection == "delivery_endpoint":
            field = "recipient_endpoint_id"
        delivery[field] = "wrong"
    elif rejection.startswith("snapshot_"):
        field = "recipient_" + rejection.removeprefix("snapshot_") + "_ref"
        if rejection == "snapshot_runtime":
            field = "recipient_runtime"
        elif rejection == "snapshot_endpoint":
            field = "recipient_endpoint_id"
        trace["delivery_snapshots"][0][field] = "wrong"
    elif rejection in {"legacy", "absent", "gap", "truncated", "pruned", "has_more"}:
        trace[rejection] = True
    elif rejection == "missing_flag":
        trace.pop("gap")
    elif rejection in {"accepted", "reserved"}:
        retained = CodexWakeReservation(
            retained.recipient_endpoint_id,
            retained.delivery_id,
            retained.session_ref,
            retained.container_ref,
            retained.generation,
            rejection,
        )
    elif rejection == "retry_safe":
        trace["events"][1]["native_retry_safe"] = True
    elif rejection == "missing_prepared":
        trace["events"] = [trace["events"][1]]
    elif rejection == "bad_attempt":
        trace["events"][1]["attempt_id"] = "invalid"
    elif rejection == "newer_accepted":
        trace["events"].extend([
            {
                "sequence": 3,
                "attempt_id": "relay-activation-" + "c" * 32,
                "delivery_id": retained.delivery_id,
                "shared": False,
                "stage": "prepared",
            },
            {
                "sequence": 4,
                "attempt_id": "relay-activation-" + "c" * 32,
                "delivery_id": retained.delivery_id,
                "shared": False,
                "stage": "completed",
                "outcome": "accepted",
                "native_retry_safe": False,
            },
        ])
    elif rejection == "newer_prepared":
        trace["events"].append({
            "sequence": 3,
            "attempt_id": "relay-activation-" + "c" * 32,
            "delivery_id": retained.delivery_id,
            "shared": False,
            "stage": "prepared",
        })
    elif rejection == "trailing_wrong_attempt_association":
        trace["events"].append({
            "sequence": 3,
            "attempt_id": "relay-activation-" + "c" * 32,
            "delivery_id": retained.delivery_id,
            "shared": False,
            "stage": "associated",
        })
    elif rejection == "duplicate_association":
        trace["events"].extend([
            {
                "sequence": 3,
                "attempt_id": attempt_id,
                "delivery_id": retained.delivery_id,
                "shared": False,
                "stage": "associated",
            },
            {
                "sequence": 4,
                "attempt_id": attempt_id,
                "delivery_id": retained.delivery_id,
                "shared": False,
                "stage": "associated",
            },
        ])
    elif rejection == "other_trailing_stage":
        trace["events"].append({
            "sequence": 3,
            "attempt_id": attempt_id,
            "delivery_id": retained.delivery_id,
            "shared": False,
            "stage": "hook_started",
        })
    elif rejection == "pre_completion_association":
        trace["events"].insert(1, {
            "sequence": 2,
            "attempt_id": attempt_id,
            "delivery_id": retained.delivery_id,
            "shared": False,
            "stage": "associated",
        })
        trace["events"][2]["sequence"] = 3
    else:
        trace["events"].append({
            "sequence": 2,
            "attempt_id": "relay-activation-" + "c" * 32,
            "delivery_id": retained.delivery_id,
            "shared": False,
            "stage": "completed",
            "outcome": "uncertain",
            "native_retry_safe": False,
        })

    class Relay:
        def list_sessions(self, **kwargs):
            assert kwargs == {
                "container_ref": retained.container_ref,
                "runtime": "codex",
                "session_ref": retained.session_ref,
                "include_inactive": True,
            }
            return [{
                "endpoint_id": retained.recipient_endpoint_id,
                "runtime": "codex",
                "session_ref": retained.session_ref,
                "container_ref": retained.container_ref,
                "scope_generation": 1 if rejection == "scope_generation" else 0,
            }]

        def trace_message(self, **kwargs):
            assert kwargs == {"message_id": retained.delivery_id, "limit": 100}
            return trace

    assert codex_wake._restart_trace_attempt_id(
        Relay(), retained, delivery
    ) is None


def test_restart_trace_association_accepts_same_attempt_trailing_fact() -> None:
    retained = CodexWakeReservation(
        "relay-session-" + "a" * 32,
        "relay-delivery-" + "1" * 32,
        "target",
        SCOPE["container_ref"],
        1,
        "uncertain",
    )
    attempt_id = "relay-activation-" + "b" * 32
    trace = {
        "contract": "relay-delivery-trace/v1",
        "legacy": False,
        "absent": False,
        "gap": False,
        "truncated": False,
        "pruned": False,
        "has_more": False,
        "delivery_snapshots": [{
            "delivery_id": retained.delivery_id,
            "state": "pending",
            "recipient_runtime": "codex",
            "recipient_endpoint_id": retained.recipient_endpoint_id,
            "recipient_session_ref": retained.session_ref,
            "recipient_container_ref": retained.container_ref,
        }],
        "events": [
            {
                "sequence": 1,
                "attempt_id": attempt_id,
                "delivery_id": retained.delivery_id,
                "shared": False,
                "stage": "prepared",
            },
            {
                "sequence": 2,
                "attempt_id": attempt_id,
                "delivery_id": retained.delivery_id,
                "shared": False,
                "stage": "completed",
                "outcome": "uncertain",
                "native_retry_safe": False,
            },
            {
                "sequence": 3,
                "attempt_id": attempt_id,
                "delivery_id": retained.delivery_id,
                "shared": False,
                "stage": "associated",
            },
        ],
    }

    class Relay:
        def list_sessions(self, **kwargs):
            assert kwargs == {
                "container_ref": retained.container_ref,
                "runtime": "codex",
                "session_ref": retained.session_ref,
                "include_inactive": True,
            }
            return [{
                "endpoint_id": retained.recipient_endpoint_id,
                "runtime": "codex",
                "session_ref": retained.session_ref,
                "container_ref": retained.container_ref,
                "scope_generation": 0,
            }]

        def trace_message(self, **kwargs):
            assert kwargs == {
                "message_id": retained.delivery_id,
                "limit": 100,
            }
            return trace

    delivery = {
        "delivery_id": "relay-delivery-" + "2" * 32,
        "recipient_runtime": "codex",
        "recipient_endpoint_id": retained.recipient_endpoint_id,
        "recipient_session_ref": retained.session_ref,
        "recipient_container_ref": retained.container_ref,
    }
    assert codex_wake._restart_trace_attempt_id(
        Relay(), retained, delivery
    ) == attempt_id


@pytest.mark.parametrize("round_trip_scope,relay_admission_clock", [
    pytest.param(False, "semantic", id="False"),
    pytest.param(True, "semantic", id="True"),
], indirect=["relay_admission_clock"])
def test_restart_trace_association_is_http_visible_without_second_native_submission(
    client,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    round_trip_scope: bool,
    relay_admission_clock,
) -> None:
    service = client.app.state.pallium_service
    storage = service._storage
    registry_root = tmp_path / "restart-trace-registry"
    registry_a = _sqlite_wake_registry(storage, registry_root)
    workers = []
    native_calls: list[tuple[str, str]] = []

    monkeypatch.setattr(
        client.app.state.relay_trace_writer,
        "enqueue",
        lambda writer, event: bool(writer(event)),
    )
    monkeypatch.setattr(codex_wake, "_DEBOUNCE_SECONDS", 0)
    monkeypatch.setattr(
        codex_wake,
        "_start_launch",
        lambda session, prompt: (
            native_calls.append((session, prompt))
            or (None, ("failed", "nonzero_exit", 1))
        ),
    )

    def schedule(result, scope, **kwargs):
        worker = codex_wake.schedule_codex_relay_wake(result, scope, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(
        "app.dependencies.schedule_codex_relay_wake", schedule
    )
    app_a = FastAPI()
    app_a.include_router(build_router(
        service,
        relay_storage=storage,
        codex_wake_registry=registry_a,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route_a = TestClient(app_a)
    scope = {"container_ref": "git:example.test/restart-link"}
    with relay_admission_clock(storage, expected_admissions=2):
        for runtime, session in (("claude-code", "sender"), ("codex", "target")):
            assert route_a.post(
                "/relay/turn",
                json={"runtime": runtime, "session_ref": session, **scope},
            ).status_code == 200

    first = route_a.post("/relay/messages", json={
        "sender_runtime": "claude-code",
        "sender_session_ref": "sender",
        "recipient": "codex:target",
        "payload": "retained uncertain request",
        **scope,
    })
    assert first.status_code == 200
    assert len(workers) == 1 and workers[0] is not None
    workers[0].join(timeout=2)
    assert not workers[0].is_alive()
    first_delivery = first.json()["deliveries"][0]
    retained = registry_a.snapshot(first_delivery["recipient_endpoint_id"])
    assert retained is not None and retained.outcome == "uncertain"
    relay = RelayService(storage)
    assert codex_wake.schedule_codex_relay_wake(
        first.json(),
        scope,
        relay_service=relay,
        registry=registry_a,
        trace_callback=lambda event: client.app.state.relay_trace_writer.enqueue(
            relay.record_trace_event, event
        ),
    ) is None
    first_trace = route_a.get(
        f"/relay/messages/{first.json()['message_id']}/trace", params=scope
    ).json()
    assert [event["stage"] for event in first_trace["events"]] == [
        "prepared",
        "completed",
        "associated",
    ]
    with patch("app.dependencies.schedule_codex_relay_wake", return_value=None):
        second = route_a.post("/relay/messages", json={
            "sender_runtime": "claude-code",
            "sender_session_ref": "sender",
            "recipient": "codex:target",
            "payload": "later request already pending before restart",
            **scope,
        })
    assert second.status_code == 200 and len(workers) == 1
    second_message = second.json()
    second_delivery = second_message["deliveries"][0]

    with codex_wake._scheduled_lock:
        codex_wake._scheduled_delivery_ids.clear()
        codex_wake._scheduled_session_generations.clear()
        codex_wake._scheduled_session_delivery_ids.clear()
        codex_wake._scheduled_session_attempt_ids.clear()
    registry_b = _sqlite_wake_registry(storage, registry_root)
    app_b = FastAPI()
    app_b.include_router(build_router(
        service,
        relay_storage=storage,
        codex_wake_registry=registry_b,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route_b = TestClient(app_b)
    if round_trip_scope:
        moved_scope = {"container_ref": "git:example.test/restart-link-moved"}
        moved = route_b.post("/relay/turn", json={
            "runtime": "codex",
            "session_ref": "target",
            "max_chars": 1,
            "max_messages": 1,
            "previous_container_ref": scope["container_ref"],
            "previous_endpoint_id": retained.recipient_endpoint_id,
            "previous_scope_generation": 0,
            **moved_scope,
        })
        assert moved.status_code == 200 and moved.json()["deliveries"] == []
        returned = route_b.post("/relay/turn", json={
            "runtime": "codex",
            "session_ref": "target",
            "max_chars": 1,
            "max_messages": 1,
            "previous_container_ref": moved_scope["container_ref"],
            "previous_endpoint_id": retained.recipient_endpoint_id,
            "previous_scope_generation": 1,
            **scope,
        })
        assert returned.status_code == 200 and returned.json()["deliveries"] == []

    from app.dependencies import recover_expired_relay_wakes
    from core.claude_wake import ClaudeWakeRegistry

    recover_expired_relay_wakes(
        relay,
        ClaudeWakeRegistry(),
        codex_registry=registry_b,
        trace_callback=lambda event: client.app.state.relay_trace_writer.enqueue(
            relay.record_trace_event, event
        ),
    )
    assert len(workers) == 2 and workers[1:] == [None]
    assert len(native_calls) == 1
    status = route_b.get(
        f"/relay/messages/{second_message['message_id']}", params=scope
    ).json()["deliveries"][0]
    trace = route_b.get(
        f"/relay/messages/{second_message['message_id']}/trace", params=scope
    ).json()

    assert status["attempts"] == 0 and status["state"] == "pending"
    if round_trip_scope:
        assert trace["explanation"].startswith("Queued:")
        assert trace["events"] == []
    else:
        assert trace["explanation"].startswith("Needs intervention:")
        assert [event["stage"] for event in trace["events"]] == [
            "prepared",
            "completed",
            "associated",
        ]
        assert len({event["attempt_id"] for event in trace["events"]}) == 1
        associated = trace["events"][-1]
        assert associated["delivery_id"] == second_delivery["delivery_id"]
        assert associated["shared"] is False


def test_relay_profile_parses_to_exact_read_only_tools(monkeypatch, tmp_path) -> None:
    from app.cli import setup_codex
    import tomllib

    monkeypatch.setattr(setup_codex.Path, "home", lambda: tmp_path)
    setup_codex._install_relay_profile()
    profile = tomllib.loads((tmp_path / ".codex" / "pallium-relay.config.toml").read_text(encoding="utf-8"))["mcp_servers"]["pallium"]
    expected = {"pallium_relay_send", "pallium_relay_reply", "pallium_relay_ack", "pallium_relay_receive", "pallium_relay_trace", "pallium_search_history_by_work_ref", "pallium_search_history", "pallium_expand_source"}
    assert set(profile["enabled_tools"]) == expected == set(profile["tools"])
    assert {tool["approval_mode"] for tool in profile["tools"].values()} == {"approve"}


@pytest.mark.parametrize("base_required", [True, False])
@pytest.mark.parametrize("existing_required", [None, True, False])
def test_relay_profile_preserves_explicit_startup_and_approval_choices(monkeypatch, tmp_path, base_required, existing_required):
    from app.cli import setup_codex
    import json
    import tomllib

    monkeypatch.setattr(setup_codex.Path, "home", lambda: tmp_path)
    config_path = tmp_path / ".codex" / "config.toml"
    config_path.parent.mkdir()
    config_path.write_text(
        f'[mcp_servers.pallium]\nrequired = {json.dumps(base_required)}\n'
        'tools = { pallium_relay_send = { approval_mode = "prompt" } }\n',
        encoding="utf-8",
    )
    profile_path = tmp_path / ".codex" / "pallium-relay.config.toml"
    explicit_cwd = (tmp_path / "profil 任务 😀").as_posix()
    unicode_key = "CREDENTIAL_😀"
    unicode_value = 'retained 😀 "quoted" \\ path\tline\nnext\x7f'
    if existing_required is not None:
        profile_path.write_text(
            f'[mcp_servers.pallium]\nrequired = {json.dumps(existing_required)}\ncwd = {json.dumps(explicit_cwd, ensure_ascii=False)}\n'
            'startup_readiness = "connection"\nstartup_timeout_sec = 14\ntool_timeout_sec = 42\n'
            'env = { CREDENTIAL_SENTINEL = "retained-value", "CREDENTIAL_😀" = "retained 😀 \\"quoted\\" \\\\ path\\tline\\nnext\\u007f" }\n'
            'enabled_tools = ["pallium_relay_send"]\ndisabled_tools = []\n'
            'default_tools_approval_mode = "writes"\n'
            'tools = { pallium_relay_send = { approval_mode = "writes" } }\n'
            '[other]\nvalue = "keep"\n',
            encoding="utf-8",
        )
    setup_codex._install_relay_profile()
    installed = profile_path.read_bytes()
    setup_codex._install_relay_profile()
    assert profile_path.read_bytes() == installed
    parsed = tomllib.loads(installed.decode())
    profile = parsed["mcp_servers"]["pallium"]
    assert profile["required"] is (base_required if existing_required is None else existing_required)
    assert "command" not in profile and "args" not in profile
    if existing_required is None:
        assert "cwd" not in profile and "startup_timeout_sec" not in profile and "tool_timeout_sec" not in profile
        assert profile["tools"]["pallium_relay_send"] == {"approval_mode": "prompt"}
        assert len(profile["enabled_tools"]) == 8
    else:
        assert profile["cwd"] == explicit_cwd
        assert profile["startup_readiness"] == "connection"
        assert profile["startup_timeout_sec"] == 14 and profile["tool_timeout_sec"] == 42
        assert profile["env"] == {"CREDENTIAL_SENTINEL": "retained-value", unicode_key: unicode_value}
        assert profile["enabled_tools"] == ["pallium_relay_send"] and profile["disabled_tools"] == []
        assert profile["default_tools_approval_mode"] == "writes"
        assert profile["tools"]["pallium_relay_send"] == {"approval_mode": "writes"}
        assert parsed["other"] == {"value": "keep"}
    setup_codex._remove_relay_profile()
    assert not profile_path.exists()

def test_http_repeat_ack_mcp_ack_and_atomic_reply_release_exact_codex_reservation(
    client, isolated_codex_registry: CodexWakeRegistry,
) -> None:
    app = FastAPI()
    app.include_router(build_router(
        client.app.state.pallium_service,
        relay_storage=client.app.state.pallium_service._storage,
        codex_wake_registry=isolated_codex_registry,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route = TestClient(app)
    scope = {"container_ref": "git:example.test/ack-release"}
    for runtime, session in (("claude-code", "sender"), ("codex", "target")):
        assert route.post("/relay/turn", json={
            "runtime": runtime, "session_ref": session, **scope,
        }).status_code == 200

    def send_and_claim(payload: str) -> tuple[dict, dict]:
        with patch("app.codex_wake._wake_after_debounce"), patch(
            "app.dependencies.schedule_codex_relay_wake",
            wraps=codex_wake.schedule_codex_relay_wake,
        ) as schedule:
            sent = route.post("/relay/messages", json={
                "sender_runtime": "claude-code",
                "sender_session_ref": "sender",
                "recipient": "codex:target",
                "payload": payload,
                **scope,
            }).json()
        schedule.assert_called_once()
        assert schedule.call_args.kwargs["registry"] is isolated_codex_registry
        delivery = sent["deliveries"][0]
        activation = delivery["activation"]
        assert activation["contract"] == "relay-activation/v1"
        assert activation["behavior"] == "busy_queue"
        assert activation["fallback"] == "next_natural_turn"
        assert "turn_started" not in activation["supported_evidence"]
        assert isolated_codex_registry.reserved(delivery["recipient_endpoint_id"])
        turn = route.post("/relay/turn", json={
            "runtime": "codex", "session_ref": "target", **scope,
        }).json()
        claim = next(
            item for item in turn["deliveries"]
            if item["delivery_id"] == delivery["delivery_id"]
        )
        assert isolated_codex_registry.reserved(delivery["recipient_endpoint_id"])
        return delivery, claim

    normal, normal_claim = send_and_claim("normal ACK")
    ack_body = {
        "delivery_id": normal_claim["delivery_id"],
        "claim_token": normal_claim["claim_token"],
        **scope,
    }
    assert route.post("/relay/deliveries/ack", json=ack_body).status_code == 200
    assert not isolated_codex_registry.reserved(normal["recipient_endpoint_id"])
    assert isolated_codex_registry.reserve(
        recipient_endpoint_id=normal["recipient_endpoint_id"],
        delivery_id=normal["delivery_id"],
        session_ref="target", container_ref=scope["container_ref"],
    ) is not None
    assert isolated_codex_registry.reserved(normal["recipient_endpoint_id"])
    repeated = route.post("/relay/deliveries/ack", json=ack_body)
    assert repeated.status_code == 200 and repeated.json()["already_delivered"] is True
    assert not isolated_codex_registry.reserved(normal["recipient_endpoint_id"])

    mcp, mcp_claim = send_and_claim("MCP ACK")
    assert route.post("/relay/deliveries/mcp-ack", json={
        "delivery_id": mcp_claim["delivery_id"],
        "receipt": mcp_claim["receipt"],
        **scope,
    }).status_code == 200
    assert not isolated_codex_registry.reserved(mcp["recipient_endpoint_id"])

    reply, reply_claim = send_and_claim("atomic reply")
    response = route.post("/relay/replies", json={
        "delivery_id": reply_claim["delivery_id"],
        "receipt": reply_claim["receipt"],
        "payload": "reply",
        **scope,
    })
    assert response.status_code == 200
    assert not isolated_codex_registry.reserved(reply["recipient_endpoint_id"])
    assert "turn_started" not in response.text

    assert route.post("/relay/sessions/close", json={
        "runtime": "codex", "session_ref": "target", **scope,
    }).status_code == 200
    status = route.get(
        f"/relay/messages/{reply['message_id']}", params=scope,
    ).json()
    closed = next(
        item for item in status["deliveries"]
        if item["delivery_id"] == reply["delivery_id"]
    )["activation"]
    assert closed["availability"] == "closed"
    assert closed["qualification"] == "unknown"


def test_expired_atomic_reply_keeps_exact_codex_activation_reservation(
    client, isolated_codex_registry: CodexWakeRegistry,
) -> None:
    app = FastAPI()
    app.include_router(build_router(
        client.app.state.pallium_service,
        relay_storage=client.app.state.pallium_service._storage,
        codex_wake_registry=isolated_codex_registry,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route = TestClient(app)
    scope = {"container_ref": "git:example.test/expired-reply-fence"}
    for runtime, session in (("claude-code", "sender"), ("codex", "target")):
        assert route.post("/relay/turn", json={
            "runtime": runtime, "session_ref": session, **scope,
        }).status_code == 200

    with patch("app.codex_wake._wake_after_debounce"), patch(
        "app.dependencies.schedule_codex_relay_wake",
        wraps=codex_wake.schedule_codex_relay_wake,
    ) as schedule:
        response = route.post("/relay/messages", json={
            "sender_runtime": "claude-code",
            "sender_session_ref": "sender",
            "recipient": "codex:target",
            "payload": "expired atomic reply",
            **scope,
        })
    assert response.status_code == 200, response.text
    schedule.assert_called_once()
    sent = response.json()
    delivery = sent["deliveries"][0]
    endpoint_id = delivery["recipient_endpoint_id"]
    assert isolated_codex_registry.reserved(endpoint_id)

    claimed = route.post("/relay/turn", json={
        "runtime": "codex", "session_ref": "target", **scope,
    }).json()["deliveries"][0]
    from storage.sqlite_schema import RelayMessageRecord
    with client.app.state.pallium_service._storage._begin_relay_immediate() as db:
        db.get(RelayMessageRecord, sent["message_id"]).expires_at = (
            datetime.now(timezone.utc) - timedelta(seconds=1)
        )

    rejected = route.post("/relay/replies", json={
        "delivery_id": claimed["delivery_id"],
        "receipt": claimed["receipt"],
        "payload": "must not be created",
        **scope,
    })
    assert rejected.status_code == 409
    assert rejected.json()["detail"] == "message has expired"
    assert isolated_codex_registry.reserved(endpoint_id)

    status = route.get(
        f"/relay/messages/{sent['message_id']}", params=scope,
    ).json()
    stored = status["deliveries"][0]
    assert stored["delivery_id"] == delivery["delivery_id"]
    assert stored["state"] == "expired"
    assert stored["activation"]["availability"] == "attempt_inflight"
    assert stored["activation"]["fallback"] == "next_natural_turn"
    assert route.post("/relay/turn", json={
        "runtime": "claude-code", "session_ref": "sender", **scope,
    }).json()["deliveries"] == []
    assert isolated_codex_registry.reserved(endpoint_id)

def _public_ack_route(client, runtime: str):
    from tests.conftest import relay_admission_clock

    scope = {"container_ref": f"git:example.test/public-ack-{runtime}"}
    source_runtime = "claude-code" if runtime == "codex" else "codex"
    claude_registry = ClaudeWakeRegistry()
    codex_registry = CodexWakeRegistry()
    app = FastAPI()
    app.include_router(build_router(
        client.app.state.pallium_service,
        relay_storage=client.app.state.pallium_service._storage,
        claude_wake_registry=claude_registry,
        codex_wake_registry=codex_registry,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route = TestClient(app)
    claim_app = FastAPI()
    claim_app.include_router(create_router(
        client.app.state.pallium_service,
        relay_service=RelayService(client.app.state.pallium_service._storage),
    ))
    claim_route = TestClient(claim_app)
    with pytest.MonkeyPatch.context() as preparation:
        admission = relay_admission_clock.__wrapped__(SimpleNamespace(param="semantic"), preparation)
        with admission(client.app.state.pallium_service._storage, expected_admissions=2):
            assert route.post("/relay/turn", json={
                "runtime": source_runtime, "session_ref": "sender", **scope,
            }).status_code == 200
            target = route.post("/relay/turn", json={
                "runtime": runtime, "session_ref": "target", **scope,
            })
            assert target.status_code == 200
    endpoint_id = target.json()["session"]["endpoint_id"]
    if runtime == "claude-code":
        assert claude_registry.register(
            runtime="claude-code", session_ref="target",
            container_ref=scope["container_ref"], socket_path="fixture-socket",
            token="fixture-handshake", idle=True,
        )
    registry = codex_registry if runtime == "codex" else claude_registry
    return route, claim_route, scope, source_runtime, endpoint_id, registry


@pytest.mark.parametrize("runtime", ("codex", "claude-code"))
def test_public_ack_preparation_restores_native_subject_policy(client, monkeypatch, runtime):
    from core.errors import ImmediateTransactionBusyError
    from storage import sqlite_queue

    storage = client.app.state.pallium_service._storage
    native_time, native_begin = sqlite_queue.time, storage._begin_relay_immediate
    requests = []
    original_request = TestClient.request

    def request(self, method, url, **kwargs):
        if method.upper() == "POST":
            requests.append((str(url), sqlite_queue.time is native_time,
                             storage._begin_relay_immediate == native_begin))
        return original_request(self, method, url, **kwargs)

    monkeypatch.setattr(TestClient, "request", request)
    monkeypatch.setattr("app.dependencies.schedule_codex_relay_wake", lambda *_a, **_k: None)
    monkeypatch.setattr("app.dependencies.schedule_claude_relay_wake", lambda *_a, **_k: None)
    route, claim_route, scope, source_runtime, endpoint_id, _ = _public_ack_route(client, runtime)
    assert requests == [("/relay/turn", False, False)] * 2
    assert sqlite_queue.time is native_time and storage._begin_relay_immediate == native_begin

    sent = route.post("/relay/messages", json={
        "sender_runtime": source_runtime, "sender_session_ref": "sender",
        "recipient": endpoint_id, "payload": "native ACK policy", **scope,
    })
    assert sent.status_code == 200, sent.text
    claimed = claim_route.post("/relay/turn", json={
        "runtime": runtime, "session_ref": "target", **scope,
    })
    assert claimed.status_code == 200, claimed.text
    delivery, = claimed.json()["deliveries"]
    ack = route.post("/relay/deliveries/ack", json={
        "delivery_id": delivery["delivery_id"], "claim_token": delivery["claim_token"], **scope,
    })
    assert ack.status_code == 200, ack.text
    assert requests[2:] == [(path, True, True) for path in (
        "/relay/messages", "/relay/turn", "/relay/deliveries/ack",
    )]
    _assert_public_ack_readback(
        route, scope, sent.json()["message_id"], delivery["delivery_id"], endpoint_id, runtime,
    )

    refusals = []

    def refused():
        assert sqlite_queue.time is native_time
        refusals.append(True)
        raise ImmediateTransactionBusyError("controlled native refusal", acquisition_stage="local_gate")

    monkeypatch.setattr(storage, "_begin_relay_immediate", refused)
    blocked = route.post("/relay/turn", json={
        "runtime": runtime, "session_ref": "target", **scope,
    })
    assert blocked.status_code == 503
    assert blocked.json() == {"detail": {"code": "relay_busy", "retryable": True}}
    assert refusals == [True]


def _assert_public_ack_readback(route, scope, message_id, delivery_id, endpoint_id, runtime):
    stored = route.get(
        f"/relay/messages/{message_id}", params=scope,
    ).json()["deliveries"][0]
    assert {
        key: stored[key]
        for key in (
            "delivery_id", "recipient_endpoint_id", "recipient_runtime",
            "recipient_session_ref", "recipient_container_ref", "state",
        )
    } == {
        "delivery_id": delivery_id,
        "recipient_endpoint_id": endpoint_id,
        "recipient_runtime": runtime,
        "recipient_session_ref": "target",
        "recipient_container_ref": scope["container_ref"],
        "state": "delivered",
    }


@pytest.mark.parametrize("runtime", ("codex", "claude-code"))
def test_atomic_reply_releases_first_and_dispatches_next_pending_once(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path, runtime: str,
) -> None:
    monkeypatch.setattr("app.dependencies.current_platform", lambda: "windows")
    route, claim_route, scope, source_runtime, endpoint_id, registry = (
        _public_ack_route(client, runtime)
    )
    scheduled: list[str] = []
    native_writes: list[object] = []
    target_scheduler = (
        "app.dependencies.schedule_codex_relay_wake"
        if runtime == "codex"
        else "app.dependencies.schedule_claude_relay_wake"
    )
    other_scheduler = (
        "app.dependencies.schedule_claude_relay_wake"
        if runtime == "codex"
        else "app.dependencies.schedule_codex_relay_wake"
    )
    real_schedule = (
        codex_wake.schedule_codex_relay_wake
        if runtime == "codex"
        else claude_wake.schedule_claude_relay_wake
    )

    def schedule(result, wake_scope, **kwargs):
        scheduled.append(result["deliveries"][0]["delivery_id"])
        worker = real_schedule(result, wake_scope, **kwargs)
        if worker is not None:
            worker.join(timeout=5)
            assert not worker.is_alive()
        return worker

    if runtime == "codex":
        from storage import sqlite_queue

        original_clock = codex_wake.time
        monkeypatch.setattr(codex_wake, "time", SimpleNamespace(
            sleep=lambda _: None, monotonic=original_clock.monotonic,
        ))
        assert sqlite_queue.time.sleep is original_clock.sleep
        assert sqlite_queue.time.monotonic is original_clock.monotonic
        assert sqlite_queue.time.sleep is not codex_wake.time.sleep
        monkeypatch.setattr(codex_wake, "_codex_home", lambda: tmp_path)

        def popen(*_args, **_kwargs):
            native_writes.append(True)
            process = MagicMock(returncode=0)
            process.communicate.return_value = (None, "")
            return process

        monkeypatch.setattr(codex_wake, "_popen", popen)
    else:
        monkeypatch.setattr(
            claude_wake,
            "claude_wake_transport",
            lambda *_args: native_writes.append(True) or "accepted",
        )

    with patch(target_scheduler, side_effect=schedule), patch(
        other_scheduler, return_value=None,
    ):
        def send(index: int) -> dict:
            response = route.post("/relay/messages", json={
                "sender_runtime": source_runtime,
                "sender_session_ref": "sender",
                "recipient": endpoint_id,
                "message_id": f"atomic-next-{runtime}-{index}",
                "payload": f"pending {index}",
                **scope,
            })
            assert response.status_code == 200, response.text
            return response.json()

        sent = [send(1)]
        first_id = sent[0]["deliveries"][0]["delivery_id"]
        assert native_writes == [True]
        claimed = claim_route.post("/relay/turn", json={
            "runtime": runtime,
            "session_ref": "target",
            "max_messages": 1,
            **scope,
        })
        assert claimed.status_code == 200, claimed.text
        claim = claimed.json()["deliveries"][0]
        assert claim["delivery_id"] == first_id
        if runtime == "codex":
            assert codex_wake.reconcile_codex_relay_wake_reservations(
                RelayService(client.app.state.pallium_service._storage),
                registry=registry,
            ) == 0
            assert registry.snapshot(endpoint_id).delivery_id == first_id
        sent.append(send(2))
        second_id = sent[1]["deliveries"][0]["delivery_id"]
        assert native_writes == [True]
        reply = route.post("/relay/replies", json={
            "delivery_id": first_id,
            "receipt": claim["receipt"],
            "payload": "atomic continuation",
            **scope,
        })

    assert reply.status_code == 200, reply.text
    assert {
        key: reply.json().get(key)
        for key in ("sender_endpoint_id", "sender_runtime", "sender_session_ref")
    } == {
        "sender_endpoint_id": endpoint_id,
        "sender_runtime": runtime,
        "sender_session_ref": "target",
    }
    assert scheduled == [first_id, second_id, second_id]
    first_status = route.get(
        f"/relay/messages/{sent[0]['message_id']}", params=scope,
    ).json()["deliveries"][0]
    second_status = route.get(
        f"/relay/messages/{sent[1]['message_id']}", params=scope,
    ).json()["deliveries"][0]
    assert (first_status["delivery_id"], first_status["state"]) == (
        first_id, "delivered",
    )
    assert (second_status["delivery_id"], second_status["state"]) == (
        second_id, "pending",
    )
    if runtime == "codex":
        assert native_writes == [True, True]
        retained = registry.snapshot(endpoint_id)
        assert retained is not None
        assert (retained.delivery_id, retained.outcome) == (second_id, "accepted")
    else:
        # ACK releases Claude to busy, so the exact next candidate is dispatched
        # once but safely defers its native write until a later idle observation.
        assert native_writes == [True]
        assert all(
            item["state"] != "wake_inflight"
            for item in registry.recovery_candidates()
        )

@pytest.mark.parametrize("runtime", ("codex", "claude-code"))
def test_http_ack_before_reserve_prevents_fence_and_native_write(
    client, monkeypatch: pytest.MonkeyPatch, runtime: str,
) -> None:
    route, claim_route, scope, source_runtime, endpoint_id, registry = _public_ack_route(client, runtime)
    scheduler_entered = threading.Event()
    continue_scheduler = threading.Event()
    callback_entered = threading.Event()
    workers = []
    native_writes = []
    real_schedule = codex_wake.schedule_codex_relay_wake if runtime == "codex" else claude_wake.schedule_claude_relay_wake

    def gated_schedule(result, wake_scope, **kwargs):
        scheduler_entered.set()
        assert continue_scheduler.wait(2)
        worker = real_schedule(result, wake_scope, **kwargs)
        workers.append(worker)
        return worker

    original_release = registry.release_delivery

    def release(delivery_id):
        callback_entered.set()
        return original_release(delivery_id)

    monkeypatch.setattr(registry, "release_delivery", release)
    if runtime == "codex":
        monkeypatch.setattr(codex_wake, "_start_launch", lambda *_: native_writes.append(True))
    else:
        monkeypatch.setattr(claude_wake, "claude_wake_transport", lambda *_: native_writes.append(True))
    responses = {}
    message_id = f"public-ack-before-{runtime}"

    def send():
        responses["send"] = route.post("/relay/messages", json={
            "sender_runtime": source_runtime, "sender_session_ref": "sender",
            "recipient": endpoint_id, "message_id": message_id,
            "payload": "ACK before reservation", **scope,
        })

    target = "app.dependencies.schedule_codex_relay_wake" if runtime == "codex" else "app.dependencies.schedule_claude_relay_wake"
    with patch(target, side_effect=gated_schedule):
        send_thread = threading.Thread(target=send)
        send_thread.start()
        try:
            assert scheduler_entered.wait(2), {
                "send_status": getattr(responses.get("send"), "status_code", None),
                "sender_alive": send_thread.is_alive(),
                "scheduler_entered": scheduler_entered.is_set(),
                "callback_entered": callback_entered.is_set(),
                "workers_alive": [None if worker is None else worker.is_alive() for worker in workers[:4]],
            }
            claim_response = claim_route.post("/relay/turn", json={
                "runtime": runtime, "session_ref": "target", **scope,
            })
            assert claim_response.status_code == 200
            claim = claim_response.json()["deliveries"][0]
            ack = route.post("/relay/deliveries/ack", json={
                "delivery_id": claim["delivery_id"], "claim_token": claim["claim_token"], **scope,
            })
            assert ack.status_code == 200 and callback_entered.is_set()

        finally:
            continue_scheduler.set()
            send_thread.join(timeout=2)
            for worker in workers:
                if worker is not None:
                    worker.join(timeout=2)

    assert not send_thread.is_alive() and responses["send"].status_code == 200
    for worker in workers:
        if worker is not None:
            assert not worker.is_alive()
    assert native_writes == []
    if runtime == "codex":
        assert registry.snapshot(endpoint_id) is None
    else:
        assert all(item["state"] != "wake_inflight" for item in registry.recovery_candidates())
    _assert_public_ack_readback(route, scope, message_id, claim["delivery_id"], endpoint_id, runtime)


@pytest.mark.parametrize("runtime", ("codex", "claude-code"))
def test_http_ack_after_validation_serializes_with_native_start_and_releases_fence(
    client, monkeypatch: pytest.MonkeyPatch, runtime: str,
) -> None:
    route, claim_route, scope, source_runtime, endpoint_id, registry = _public_ack_route(client, runtime)
    validated = threading.Event()
    continue_native = threading.Event()
    callback_entered = threading.Event()
    workers = []
    native_writes = []
    ack_thread = None
    original_release = registry.release_delivery

    def release(delivery_id):
        callback_entered.set()
        return original_release(delivery_id)

    monkeypatch.setattr(registry, "release_delivery", release)
    real_schedule = codex_wake.schedule_codex_relay_wake if runtime == "codex" else claude_wake.schedule_claude_relay_wake

    def capture_schedule(result, wake_scope, **kwargs):
        worker = real_schedule(result, wake_scope, **kwargs)
        workers.append(worker)
        return worker

    if runtime == "codex":
        continue_worker = threading.Event()
        monkeypatch.setattr(codex_wake.time, "sleep", lambda _: continue_worker.wait(2))
        monkeypatch.setattr(codex_wake, "_codex_home", codex_wake.Path.cwd)
        process = MagicMock(returncode=0)
        process.communicate.return_value = (None, "")

        def popen(*args, **kwargs):
            native_writes.append((args, kwargs))
            validated.set()
            assert continue_native.wait(2)
            return process

        monkeypatch.setattr(codex_wake, "_popen", popen)
    else:
        original_pending = RelayService.pending_candidate
        first = True

        def pending_candidate(relay, **kwargs):
            nonlocal first
            candidate = original_pending(relay, **kwargs)
            if first:
                expected_delivery_id = kwargs.get("delivery_id")
                assert isinstance(expected_delivery_id, str) and expected_delivery_id
                assert isinstance(candidate, dict)
                assert candidate.get("delivery_id") == expected_delivery_id
                assert candidate.get("recipient_endpoint_id") == endpoint_id
                assert candidate.get("state") == "pending"
                first = False
                validated.set()
                assert continue_native.wait(2)
            return candidate

        monkeypatch.setattr(RelayService, "pending_candidate", pending_candidate)
        monkeypatch.setattr(claude_wake, "claude_wake_transport", lambda *args: native_writes.append(args) or "accepted")

    target = "app.dependencies.schedule_codex_relay_wake" if runtime == "codex" else "app.dependencies.schedule_claude_relay_wake"
    message_id = f"public-ack-native-{runtime}"
    ack_responses = []
    try:
        with patch(target, side_effect=capture_schedule):
            sent = route.post("/relay/messages", json={
                "sender_runtime": source_runtime, "sender_session_ref": "sender",
                "recipient": endpoint_id, "message_id": message_id,
                "payload": "ACK at native boundary", **scope,
            })
            assert sent.status_code == 200
            assert len(workers) == 1 and workers[0] is not None
            if runtime == "claude-code":
                assert validated.wait(2)
            claim_response = claim_route.post("/relay/turn", json={
                "runtime": runtime, "session_ref": "target", **scope,
            })
            assert claim_response.status_code == 200
            claim = claim_response.json()["deliveries"][0]
            if runtime == "codex":
                continue_worker.set()
                assert validated.wait(2)

            def acknowledge():
                ack_responses.append(route.post("/relay/deliveries/ack", json={
                    "delivery_id": claim["delivery_id"], "claim_token": claim["claim_token"], **scope,
                }))

            ack_thread = threading.Thread(target=acknowledge)
            ack_thread.start()
            assert callback_entered.wait(2)
            assert ack_thread.is_alive()
            continue_native.set()
    finally:
        continue_native.set()
        if runtime == "codex":
            continue_worker.set()
        if ack_thread is not None:
            ack_thread.join(timeout=2)
        for worker in workers:
            if worker is not None:
                worker.join(timeout=2)

    assert ack_thread is not None and not ack_thread.is_alive() and not workers[0].is_alive()
    assert len(ack_responses) == 1 and ack_responses[0].status_code == 200
    assert len(native_writes) == 1
    if runtime == "codex":
        assert registry.snapshot(endpoint_id) is None
    else:
        assert all(item["state"] != "wake_inflight" for item in registry.recovery_candidates())
    _assert_public_ack_readback(route, scope, message_id, claim["delivery_id"], endpoint_id, runtime)

@pytest.mark.parametrize(
    ("native_outcome", "durable_outcome"),
    (("queued", "accepted"), ("ambiguous", "uncertain")),
)
@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_http_scope_move_reads_current_endpoint_activation_and_historical_delivery(
    client, tmp_path, monkeypatch, native_outcome: str, durable_outcome: str, relay_admission_clock,
    *, force_move_refusal=False,
) -> None:
    import time
    from core.errors import ImmediateTransactionBusyError
    from storage import sqlite_queue

    native_sleep = time.sleep
    registry_root = tmp_path / native_outcome
    registry = _sqlite_wake_registry(
        client.app.state.pallium_service._storage, registry_root,
    )
    storage = client.app.state.pallium_service._storage
    native_time = sqlite_queue.time
    native_writer = storage._begin_relay_immediate
    app = FastAPI()
    app.include_router(build_router(
        client.app.state.pallium_service,
        relay_storage=storage,
        codex_wake_registry=registry,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route = TestClient(app)
    source = {"container_ref": "git:example.test/scope-source"}
    old = {"container_ref": "git:example.test/scope-old"}
    new = {"container_ref": "git:example.test/scope-new"}
    assert route.post("/relay/turn", json={
        "runtime": "claude-code", "session_ref": "sender", **source,
    }).status_code == 200
    registered = route.post("/relay/turn", json={
        "runtime": "codex", "session_ref": "target", **old,
    }).json()["session"]
    endpoint_id = registered["endpoint_id"]
    assert route.post("/relay/turn", json={
        "runtime": "claude-code", "session_ref": "new-scope-peer", **new,
    }).status_code == 200

    process = MagicMock(returncode=0)
    if native_outcome == "queued":
        process.communicate.return_value = (None, "")
    else:
        process.communicate.side_effect = [
            subprocess.TimeoutExpired([], 30), (None, ""),
        ]
    scheduled = []

    def schedule(result, scope, **kwargs):
        scheduled.append((result, scope, kwargs))

    initial_finished, initial_errors = threading.Event(), []
    original_wake = codex_wake._wake_after_debounce

    def initial_wake(*args, **kwargs):
        try:
            return original_wake(*args, **kwargs)
        except BaseException as error:
            initial_errors.append(error)
            raise
        finally:
            initial_finished.set()

    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    monkeypatch.setattr(codex_wake, "_codex_home", lambda: tmp_path)
    with patch("app.codex_wake._popen", return_value=process) as native_write, patch(
        "app.dependencies.schedule_codex_relay_wake", side_effect=schedule,
    ), patch(
        "app.codex_wake._wake_after_debounce", side_effect=initial_wake,
    ) as initial_dispatch:
        # Stabilize only the setup send; reservation and dispatch use native timing.
        with relay_admission_clock(storage, expected_admissions=1):
            response = route.post("/relay/messages", json={
                "sender_runtime": "claude-code",
                "sender_session_ref": "sender",
                "recipient": endpoint_id,
                "payload": "durable scope movement",
                **source,
            })
            assert response.status_code == 200, response.text
        assert sqlite_queue.time is native_time
        assert storage._begin_relay_immediate == native_writer
        sent = response.json()
        (result, scope, options), = scheduled
        assert result["deliveries"][0]["delivery_id"] == sent["deliveries"][0]["delivery_id"]
        worker = codex_wake.schedule_codex_relay_wake(result, scope, **options)
        assert worker is not None
        setup_deadline = time.monotonic() + 5
        assert initial_finished.wait(max(0, setup_deadline - time.monotonic())), "initial native worker did not finish"
        worker.join(timeout=max(0, setup_deadline - time.monotonic()))
        assert not worker.is_alive()
        assert initial_errors == []
        initial_dispatch.assert_called_once()
        native_write.assert_called_once()

    delivery = sent["deliveries"][0]
    initial = registry.snapshot(endpoint_id)
    assert initial.outcome == durable_outcome
    relay = RelayService(storage)
    move = {
        "runtime": "codex",
        "session_ref": "target",
        "max_chars": 1,
        "max_messages": 1,
        "previous_container_ref": old["container_ref"],
        "previous_endpoint_id": endpoint_id,
        "previous_scope_generation": 0,
        **new,
    }
    original_turn = storage.relay_turn
    attempts = []

    def observed_turn(**kwargs):
        attempt = {}
        attempts.append(attempt)
        try:
            if force_move_refusal and len(attempts) == 1:
                attempt["forced"] = True
                raise ImmediateTransactionBusyError("controlled precommit move refusal", acquisition_stage="setup_deadline")
            result = original_turn(**kwargs)
        except Exception as error:
            attempt["error"] = error
            raise
        attempt["result"] = result
        return result

    with monkeypatch.context() as move_patch, patch("app.codex_wake._popen", native_write):
        move_patch.setattr(storage, "relay_turn", observed_turn)
        deadline = time.monotonic() + 5
        moved = route.post("/relay/turn", json=move)
        assert not force_move_refusal or attempts[0].get("forced") is True
        expected_attempts = 1
        if (moved.status_code == 503 and len(attempts) == 1
                and type(attempts[0].get("error")) is ImmediateTransactionBusyError):
            assert moved.json() == {"detail": {"code": "relay_busy", "retryable": True}}
            retry_after = moved.headers.get("Retry-After", "")
            assert retry_after.isascii() and retry_after.isdecimal()
            delay = int(retry_after)
            assert delay < deadline - time.monotonic()
            current = relay.session_view_by_endpoint(endpoint_id)
            assert (current["endpoint_id"], current["runtime"], current["session_ref"],
                    current["container_ref"], current["scope_generation"], current["destination_health"]) == (
                        endpoint_id, "codex", "target", old["container_ref"], 0, "active",
                    )
            assert registry.snapshot(endpoint_id) == initial
            historical, = route.get(f"/relay/messages/{sent['message_id']}", params=source).json()["deliveries"]
            assert (historical["delivery_id"], historical["recipient_endpoint_id"],
                    historical["recipient_container_ref"], historical["state"], historical["attempts"]) == (
                        delivery["delivery_id"], endpoint_id, old["container_ref"], "pending", 0,
                    )
            assert native_write.call_count == 1
            native_sleep(delay)
            assert time.monotonic() < deadline
            moved = route.post("/relay/turn", json=move)
            expected_attempts = 2
        assert len(attempts) == expected_attempts and "error" not in attempts[-1]
        assert isinstance(attempts[-1].get("result"), dict)
        native_write.assert_called_once()
    assert storage.relay_turn == original_turn
    assert moved.status_code == 200 and moved.json()["deliveries"] == []
    assert moved.json()["session"]["endpoint_id"] == endpoint_id
    assert moved.json()["session"]["scope_generation"] == 1

    from app.dependencies import recover_expired_relay_wakes
    from core.claude_wake import ClaudeWakeRegistry

    assert codex_wake.reconcile_codex_relay_wake_reservations(
        relay, registry=registry
    ) == 0
    with patch("app.codex_wake._popen") as duplicate_native_write:
        recover_expired_relay_wakes(
            relay,
            ClaudeWakeRegistry(),
            codex_registry=registry,
        )
    duplicate_native_write.assert_not_called()
    assert registry.snapshot(endpoint_id).outcome == durable_outcome

    restarted = _sqlite_wake_registry(
        client.app.state.pallium_service._storage, registry_root,
    )
    read_app = FastAPI()
    read_app.include_router(build_router(
        client.app.state.pallium_service,
        relay_storage=storage,
        codex_wake_registry=restarted,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    status = TestClient(read_app).get(
        f"/relay/messages/{sent['message_id']}", params=source,
    ).json()["deliveries"][0]
    assert {
        key: status[key]
        for key in (
            "delivery_id", "recipient_endpoint_id", "recipient_runtime",
            "recipient_session_ref", "recipient_container_ref", "state",
        )
    } == {
        "delivery_id": delivery["delivery_id"],
        "recipient_endpoint_id": endpoint_id,
        "recipient_runtime": "codex",
        "recipient_session_ref": "target",
        "recipient_container_ref": old["container_ref"],
        "state": "pending",
    }
    assert status["activation"]["availability"] == "attempt_inflight"
    assert status["activation"]["qualification"] == "qualified"
    assert status["activation"]["fallback"] == "next_natural_turn"
    assert restarted.snapshot(endpoint_id).outcome == durable_outcome


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_http_scope_move_recovers_proven_precommit_refusal(client, tmp_path, monkeypatch, relay_admission_clock):
    test_http_scope_move_reads_current_endpoint_activation_and_historical_delivery(
        client, tmp_path, monkeypatch, "ambiguous", "uncertain", relay_admission_clock, force_move_refusal=True,
    )


def test_exact_claim_survives_lost_callback_and_rearms_once_after_lease(
    client, monkeypatch: pytest.MonkeyPatch, isolated_codex_registry,
) -> None:
    import storage.sqlite_relay as sqlite_relay
    from app.dependencies import reconcile_codex_relay_wake_reservations

    clock = [datetime(2030, 9, 5, tzinfo=timezone.utc)]
    def controlled_now(value=None):
        current = value or clock[0]
        return current if current.tzinfo is not None else current.replace(tzinfo=timezone.utc)
    monkeypatch.setattr(sqlite_relay, "_now", controlled_now)
    storage = client.app.state.pallium_service._storage
    relay = RelayService(storage)
    launches = []
    launched = threading.Event()

    def launch(session, prompt):
        launches.append((session, prompt))
        launched.set()
        return None, ("queued", None, 0)

    monkeypatch.setattr(codex_wake, "_start_launch", launch)
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    def snapshot_claim(request):
        if request.get("wake_delivery_id") != delivery["delivery_id"]:
            return None
        reservation = isolated_codex_registry.snapshot(delivery["recipient_endpoint_id"])
        return reservation if reservation is not None and reservation.session_ref == "target" and reservation.container_ref == SCOPE["container_ref"] else None
    app = FastAPI()
    app.include_router(create_router(
        client.app.state.pallium_service,
        relay_service=relay,
        relay_turn_snapshot_callback=snapshot_claim,
        relay_turn_callback=lambda _request, _result: (_ for _ in ()).throw(RuntimeError("lost callback")),
        relay_ack_callback=lambda result, _scope: isolated_codex_registry.release_delivery(result["delivery_id"]),
    ))
    route = TestClient(app)
    for runtime, session in (("claude-code", "sender"), ("codex", "target")):
        assert route.post("/relay/turn", json={
            "runtime": runtime, "session_ref": session, **SCOPE,
        }).status_code == 200
    sent = route.post("/relay/messages", json={
        "sender_runtime": "claude-code", "sender_session_ref": "sender",
        "recipient": "codex:target", "message_id": "callback-loss",
        "payload": "synthetic payload", **SCOPE,
    }).json()
    delivery = sent["deliveries"][0]
    reservation = isolated_codex_registry.reserve(
        recipient_endpoint_id=delivery["recipient_endpoint_id"],
        delivery_id=delivery["delivery_id"], session_ref="target",
        container_ref=SCOPE["container_ref"],
    )
    assert reservation is not None
    reservation = isolated_codex_registry.begin_native_attempt(reservation)
    assert reservation is not None
    assert isolated_codex_registry.record_outcome(reservation, "accepted")
    reservation = isolated_codex_registry.snapshot(delivery["recipient_endpoint_id"])
    assert reservation is not None and reservation.outcome == "accepted"

    claim = route.post("/relay/turn", json={
        "runtime": "codex", "session_ref": "target",
        "wake_delivery_id": delivery["delivery_id"], **SCOPE,
    })
    assert claim.status_code == 200, claim.text
    claimed = route.get(
        f"/relay/messages/{sent['message_id']}", params=SCOPE,
    ).json()["deliveries"][0]
    assert (claimed["state"], claimed["attempts"]) == ("claimed", 1)
    assert controlled_now(datetime.fromisoformat(claimed["lease_expires_at"])) > clock[0]

    assert reconcile_codex_relay_wake_reservations(
        relay, registry=isolated_codex_registry,
    ) == 0
    assert isolated_codex_registry.snapshot(delivery["recipient_endpoint_id"]) == reservation
    assert launches == []

    clock[0] += timedelta(seconds=61)
    assert reconcile_codex_relay_wake_reservations(
        relay, registry=isolated_codex_registry,
    ) == 1
    assert launched.wait(2)
    replacement = isolated_codex_registry.snapshot(delivery["recipient_endpoint_id"])
    assert replacement is not None and replacement.generation > reservation.generation
    assert replacement.delivery_id == delivery["delivery_id"]
    assert len(launches) == 1

    assert reconcile_codex_relay_wake_reservations(
        relay, registry=isolated_codex_registry,
    ) == 0
    recovered = route.post("/relay/turn", json={
        "runtime": "codex", "session_ref": "target",
        "wake_delivery_id": delivery["delivery_id"], **SCOPE,
    })
    assert recovered.status_code == 200, recovered.text
    assert [(item["delivery_id"], item["payload"]) for item in recovered.json()["deliveries"]] == [
        (delivery["delivery_id"], "synthetic payload"),
    ]
    claim_token = recovered.json()["deliveries"][0]["claim_token"]
    ack = route.post("/relay/deliveries/ack", json={
        "delivery_id": delivery["delivery_id"], "claim_token": claim_token, **SCOPE,
    })
    assert ack.status_code == 200, ack.text
    delivered = route.get(
        f"/relay/messages/{sent['message_id']}", params=SCOPE,
    ).json()["deliveries"][0]
    assert (delivered["state"], delivered["attempts"]) == ("delivered", 2)
    assert isolated_codex_registry.snapshot(delivery["recipient_endpoint_id"]) is None
    assert reconcile_codex_relay_wake_reservations(
        relay, registry=isolated_codex_registry,
    ) == 0
    assert len(launches) == 1
    assert route.post("/relay/turn", json={
        "runtime": "codex", "session_ref": "target", **SCOPE,
    }).json()["deliveries"] == []

def test_ordinary_and_mismatched_claims_keep_unrelated_wake_fences(
    client, monkeypatch: pytest.MonkeyPatch, isolated_codex_registry,
) -> None:
    import storage.sqlite_relay as sqlite_relay
    from app.dependencies import reconcile_codex_relay_wake_reservations

    clock = [datetime(2030, 9, 5, tzinfo=timezone.utc)]
    def controlled_now(value=None):
        current = value or clock[0]
        return current if current.tzinfo is not None else current.replace(tzinfo=timezone.utc)
    monkeypatch.setattr(sqlite_relay, "_now", controlled_now)
    monkeypatch.setattr("app.dependencies.schedule_codex_relay_wake", lambda *_a, **_k: None)
    launches = []
    monkeypatch.setattr(codex_wake, "_start_launch", lambda *args: launches.append(args))
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    storage = client.app.state.pallium_service._storage
    relay = RelayService(storage)
    app = FastAPI()
    app.include_router(build_router(
        client.app.state.pallium_service,
        relay_storage=storage,
        codex_wake_registry=isolated_codex_registry,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route = TestClient(app)
    for runtime, session in (
        ("claude-code", "sender"),
        ("codex", "ordinary"),
        ("codex", "mismatch"),
    ):
        assert route.post("/relay/turn", json={
            "runtime": runtime, "session_ref": session, **SCOPE,
        }).status_code == 200

    def send(target, message_id):
        response = route.post("/relay/messages", json={
            "sender_runtime": "claude-code", "sender_session_ref": "sender",
            "recipient": f"codex:{target}", "message_id": message_id,
            "payload": "synthetic payload", **SCOPE,
        })
        assert response.status_code == 200, response.text
        return response.json()

    ordinary = send("ordinary", "ordinary-claim")
    first, second = send("mismatch", "mismatch-fenced"), send("mismatch", "mismatch-claimed")
    fenced = []
    for target, result in (("ordinary", ordinary), ("mismatch", first)):
        delivery = result["deliveries"][0]
        reservation = isolated_codex_registry.reserve(
            recipient_endpoint_id=delivery["recipient_endpoint_id"],
            delivery_id=delivery["delivery_id"], session_ref=target,
            container_ref=SCOPE["container_ref"],
        )
        assert reservation is not None
        reservation = isolated_codex_registry.begin_native_attempt(reservation)
        assert reservation is not None
        assert isolated_codex_registry.record_outcome(reservation, "accepted")
        fenced.append(isolated_codex_registry.snapshot(delivery["recipient_endpoint_id"]))

    ordinary_claim = route.post("/relay/turn", json={
        "runtime": "codex", "session_ref": "ordinary", **SCOPE,
    })
    assert ordinary_claim.status_code == 200
    mismatch_claim = route.post("/relay/turn", json={
        "runtime": "codex", "session_ref": "mismatch",
        "wake_delivery_id": second["deliveries"][0]["delivery_id"], **SCOPE,
    })
    assert mismatch_claim.status_code == 200

    clock[0] += timedelta(seconds=61)
    assert reconcile_codex_relay_wake_reservations(
        relay, registry=isolated_codex_registry,
    ) == 0
    assert [isolated_codex_registry.snapshot(item.recipient_endpoint_id) for item in fenced] == fenced
    assert launches == []

def test_old_inflight_claim_generation_cannot_unlock_replacement(
    client, monkeypatch: pytest.MonkeyPatch, isolated_codex_registry,
) -> None:
    import storage.sqlite_relay as sqlite_relay
    from app import dependencies
    from app.dependencies import reconcile_codex_relay_wake_reservations

    clock = [datetime(2030, 9, 5, tzinfo=timezone.utc)]
    def controlled_now(value=None):
        current = value or clock[0]
        return current if current.tzinfo is not None else current.replace(tzinfo=timezone.utc)
    monkeypatch.setattr(sqlite_relay, "_now", controlled_now)
    monkeypatch.setattr("app.dependencies.schedule_codex_relay_wake", lambda *_a, **_k: None)
    launches = []
    monkeypatch.setattr(codex_wake, "_start_launch", lambda *args: launches.append(args))
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    storage = client.app.state.pallium_service._storage
    relay = RelayService(storage)
    registry = isolated_codex_registry
    racing = [False]
    replacements = []
    captured = []

    def capture_router_snapshot(service, **kwargs):
        snapshot = kwargs["relay_turn_snapshot_callback"]

        def capture_before_replacement(request):
            old = snapshot(request)
            captured.append(old)
            racing[0] = True
            return old

        kwargs["relay_turn_snapshot_callback"] = capture_before_replacement
        return create_router(service, **kwargs)

    monkeypatch.setattr(dependencies, "create_router", capture_router_snapshot)

    original_turn = RelayService.turn

    def replace_before_claim(self, **kwargs):
        if racing[0]:
            racing[0] = False
            old = registry.snapshot(endpoint_id)
            assert old == reservation
            assert registry.release_generation(old)
            current = registry.reserve(
                recipient_endpoint_id=endpoint_id, delivery_id=delivery_id,
                session_ref="target", container_ref=SCOPE["container_ref"],
            )
            assert current is not None and current.generation > old.generation
            current = registry.begin_native_attempt(current)
            assert current is not None
            assert registry.record_outcome(current, "accepted")
            replacements.append(registry.snapshot(endpoint_id))
        return original_turn(self, **kwargs)

    monkeypatch.setattr(RelayService, "turn", replace_before_claim)

    async def relay_runner(operation):
        return operation()

    app = FastAPI()
    app.include_router(build_router(
        client.app.state.pallium_service,
        relay_storage=storage,
        codex_wake_registry=registry,
        relay_runner=relay_runner,
        relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
    ))
    route = TestClient(app)
    for runtime, session in (("claude-code", "sender"), ("codex", "target")):
        assert route.post("/relay/turn", json={
            "runtime": runtime, "session_ref": session, **SCOPE,
        }).status_code == 200
    sent = route.post("/relay/messages", json={
        "sender_runtime": "claude-code", "sender_session_ref": "sender",
        "recipient": "codex:target", "message_id": "old-generation",
        "payload": "synthetic payload", **SCOPE,
    }).json()
    delivery = sent["deliveries"][0]
    endpoint_id = delivery["recipient_endpoint_id"]
    delivery_id = delivery["delivery_id"]
    reservation = registry.reserve(
        recipient_endpoint_id=endpoint_id, delivery_id=delivery_id,
        session_ref="target", container_ref=SCOPE["container_ref"],
    )
    assert reservation is not None
    reservation = registry.begin_native_attempt(reservation)
    assert reservation is not None
    assert registry.record_outcome(reservation, "accepted")
    reservation = registry.snapshot(endpoint_id)
    assert reservation is not None

    claim = route.post("/relay/turn", json={
        "runtime": "codex", "session_ref": "target",
        "wake_delivery_id": delivery_id, **SCOPE,
    })
    assert claim.status_code == 200, claim.text
    assert captured == [reservation]
    replacement = replacements[0]
    assert registry.snapshot(endpoint_id) == replacement
    assert replacement.correlated_claim_attempts is None

    clock[0] += timedelta(seconds=61)
    assert reconcile_codex_relay_wake_reservations(
        relay, registry=registry,
    ) == 0
    assert registry.snapshot(endpoint_id) == replacement
    assert launches == []


def test_file_backed_wake_generation_migration_preserves_exact_and_legacy_null(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    import sqlite3

    import storage.sqlite_relay as sqlite_relay
    from app.dependencies import reconcile_codex_relay_wake_reservations
    from storage.sqlite import SQLiteStorageProvider

    clock = [datetime(2030, 9, 5, tzinfo=timezone.utc)]
    def controlled_now(value=None):
        current = value or clock[0]
        return current if current.tzinfo is not None else current.replace(tzinfo=timezone.utc)
    monkeypatch.setattr(sqlite_relay, "_now", controlled_now)
    monkeypatch.setattr(codex_wake.time, "sleep", lambda _: None)
    monkeypatch.setattr(codex_wake, "_start_launch", lambda *_: (None, ("queued", None, 0)))

    db_path = tmp_path / "relay.db"
    db_url = f"sqlite:///{db_path}"
    storage = SQLiteStorageProvider(db_url)
    relay = RelayService(storage)
    relay.turn(runtime="claude-code", session_ref="sender", **SCOPE)
    target = relay.turn(runtime="codex", session_ref="target", **SCOPE)["session"]
    legacy = relay.send(
        sender_runtime="claude-code", sender_session_ref="sender",
        recipient="codex:target", payload="legacy claim", **SCOPE,
    )["deliveries"][0]
    registry = CodexWakeRegistry()
    old = registry.reserve(
        recipient_endpoint_id=target["endpoint_id"], delivery_id=legacy["delivery_id"],
        session_ref="target", container_ref=SCOPE["container_ref"],
    )
    assert old is not None
    old = registry.begin_native_attempt(old)
    assert old is not None
    assert registry.record_outcome(old, "accepted")
    old = registry.snapshot(target["endpoint_id"])
    assert old is not None
    relay.turn(runtime="codex", session_ref="target", **SCOPE)
    storage.close()

    with sqlite3.connect(db_path) as connection:
        connection.execute("ALTER TABLE relay_deliveries DROP COLUMN codex_wake_generation")

    clock[0] += timedelta(seconds=61)
    storage = SQLiteStorageProvider(db_url)
    relay = RelayService(storage)
    assert reconcile_codex_relay_wake_reservations(relay, registry=registry) == 0
    assert registry.snapshot(target["endpoint_id"]) == old
    assert relay.codex_wake_reservation_state(delivery_id=legacy["delivery_id"])["codex_wake_generation"] is None

    current = relay.send(
        sender_runtime="claude-code", sender_session_ref="sender",
        recipient="codex:target", payload="exact generation", **SCOPE,
    )["deliveries"][0]
    relay.turn(
        runtime="codex", session_ref="target", exact_delivery_id=current["delivery_id"],
        codex_wake_endpoint_id=target["endpoint_id"], codex_wake_generation=41,
        **SCOPE,
    )
    storage.close()

    restarted = SQLiteStorageProvider(db_url)
    relay = RelayService(restarted)
    assert relay.codex_wake_reservation_state(delivery_id=legacy["delivery_id"])["codex_wake_generation"] is None
    assert relay.codex_wake_reservation_state(delivery_id=current["delivery_id"])["codex_wake_generation"] == 41
    restarted.close()
