from __future__ import annotations

import asyncio
import itertools
import sys
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import anyio
import httpx
import pytest

from app.config import AppConfig
from app.main import create_app
from storage.sqlite_schema import RelayMessageRecord
from storage.vector_index import VectorIndexConfig
from tests.config_helpers import DEMO_SEMANTIC_PACKAGES


@contextmanager
def _observe_setup_writer(storage, monkeypatch):
    """Attach acquisition evidence to failures in the two real-DB setup probes."""
    import json
    import time
    from sqlalchemy import event

    stages, active = [], set()
    overflow = [False]
    original_begin = storage._begin_relay_immediate
    original_lock = storage._relay_writer_lock
    engine = storage._relay_engine

    def record(stage, **values):
        if len(stages) >= 128:
            overflow[0] = True
            return
        stages.append({"stage": stage, "at": time.monotonic(),
                       "thread": threading.get_ident(), **values})

    class ObservedLock:
        def acquire(self, *args, **kwargs):
            observed = threading.get_ident() in active
            if observed:
                record("local_wait")
            result = original_lock.acquire(*args, **kwargs)
            if observed:
                record("local_result", acquired=result)
            return result

        def release(self):
            return original_lock.release()

        def locked(self):
            return original_lock.locked()

    @contextmanager
    def begin():
        ident = threading.get_ident()
        active.add(ident)
        record("helper_enter")
        try:
            with original_begin() as session:
                record("acquired")
                yield session
        except BaseException as exc:
            record("helper_error", category=type(exc).__name__)
            raise
        finally:
            record("helper_exit")
            active.discard(ident)

    def sql(stage, statement, error=None):
        if threading.get_ident() in active:
            normalized = (statement or "").strip().upper()
            if normalized == "BEGIN IMMEDIATE" or normalized.startswith("PRAGMA BUSY_TIMEOUT="):
                record(stage, statement=normalized,
                       code=getattr(error, "sqlite_errorcode", None))

    def before(_conn, _cursor, statement, _params, _context, _many):
        sql("sql_enter", statement)

    def after(_conn, _cursor, statement, _params, _context, _many):
        sql("sql_exit", statement)

    def error(context):
        sql("sql_error", context.statement, context.original_exception)

    listeners = [("before_cursor_execute", before), ("after_cursor_execute", after), ("handle_error", error)]
    with monkeypatch.context() as local:
        local.setattr(storage, "_relay_writer_lock", ObservedLock())
        local.setattr(storage, "_begin_relay_immediate", begin)
        for name, callback in listeners:
            event.listen(engine, name, callback)
        try:
            yield
        except BaseException as exc:
            exc.add_note("relay setup acquisition: " + json.dumps({
                "stages": stages, "overflow": overflow[0],
            }))
            raise
        finally:
            for name, callback in listeners:
                event.remove(engine, name, callback)


@pytest.mark.parametrize("receipt_ack", [False, True])
@pytest.mark.parametrize("callback_failure", [False, True])
def test_tcp_ack_receipt_precedes_owned_callback_and_shutdown_drains(
    tmp_path, monkeypatch, caplog, request, receipt_ack, callback_failure,
) -> None:
    import socket
    from contextlib import ExitStack
    from concurrent.futures import ThreadPoolExecutor
    from app import dependencies, main as app_main, codex_bridge_pipe
    from scripts.live_funnel_smoke import ScratchServer
    import scripts.live_funnel_smoke as live_funnel_smoke

    def no_proxy_health(url, timeout=10.0):
        response = httpx.get(url, timeout=timeout, trust_env=False, follow_redirects=False)
        response.raise_for_status()
        return response.json()

    monkeypatch.setattr(live_funnel_smoke, "http_get_json", no_proxy_health)

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    closed, shutdown_started = threading.Event(), threading.Event()
    calls, dispatches, native_calls = [], [], []
    original_router = dependencies.create_router
    cleanup, original_storage = ExitStack(), app_main.build_storage_provider
    server, pool, shutdown = None, None, None
    retained_resources = []

    def close_constructed_if_drained():
        server_alive = server is not None and server._thread is not None and server._thread.is_alive()
        worker_alive = pool is not None and any(worker.is_alive() for worker in tuple(pool._threads))
        shutdown_alive = shutdown is not None and shutdown.is_alive()
        if server_alive or worker_alive or shutdown_alive:
            retained_resources.extend((cleanup.pop_all(), server, pool, shutdown))
            pytest.fail("owned ACK resources retained because their owners did not drain")
        cleanup.close()

    request.addfinalizer(close_constructed_if_drained)

    def own_storage(*args, **kwargs):
        storage = original_storage(*args, **kwargs)
        original_close = storage.close

        def close():
            original_close()
            closed.set()

        monkeypatch.setattr(storage, "close", close)
        cleanup.callback(storage.close)
        return storage

    def router(service, **kwargs):
        callback = kwargs["relay_ack_callback"]

        def held_callback(result, scope):
            calls.append((result["delivery_id"], result["state"], result["recipient_runtime"]))
            entered.set()
            try:
                if not release.wait(5):
                    raise RuntimeError("callback gate watchdog expired")
                if callback_failure:
                    raise RuntimeError("controlled ACK cleanup failure")
                return callback(result, scope)
            finally:
                finished.set()

        kwargs["relay_ack_callback"] = held_callback
        kwargs["relay_send_callback"] = None
        return original_router(service, **kwargs)

    def schedule(result, *_args, **_kwargs):
        dispatches.extend(row["delivery_id"] for row in result["deliveries"])

    monkeypatch.setattr(dependencies, "create_router", router)
    monkeypatch.setattr(dependencies, "schedule_codex_relay_wake", schedule)
    monkeypatch.setattr(app_main, "build_storage_provider", own_storage)
    monkeypatch.setattr("app.mcp.server.create_server", lambda **_: (_ for _ in ()).throw(ImportError()))
    # Keep periodic recovery from racing the ACK-owned scheduler observation.
    monkeypatch.setattr(app_main, "start_claude_wake_reconciler", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(codex_bridge_pipe, "start_shadow_service", lambda *_: None)
    monkeypatch.setattr(codex_bridge_pipe, "start_inventory_service", lambda **_: None)
    monkeypatch.setattr(codex_bridge_pipe, "start_retained_service", lambda **_: None)
    app = create_app(AppConfig(
        storage_backend="sqlite", sqlite_url=f"sqlite:///{tmp_path / 'main.db'}",
        relay_sqlite_url=f"sqlite:///{tmp_path / 'relay.db'}",
        default_use_case="demo_agent_memory", semantic_packages=DEMO_SEMANTIC_PACKAGES,
        vector_index=VectorIndexConfig(enabled=False),
    ))
    response_body_sent, invocation_returned = threading.Event(), threading.Event()
    observed_ack_path = None

    async def observe_ack_asgi(scope, receive, send):
        if scope.get("type") != "http" or scope.get("path") != observed_ack_path:
            await app(scope, receive, send)
            return

        async def observe_send(message):
            await send(message)
            if message.get("type") == "http.response.body" and not message.get("more_body", False):
                response_body_sent.set()

        try:
            await app(scope, receive, observe_send)
        finally:
            invocation_returned.set()

    cleanup.callback(app.state._close_constructed)
    registry = app.state.codex_wake_registry
    assert registry.initialize(old_owner_drained=True)
    scope = {"container_ref": "git:example.test/ack-response-owner"}
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    server = ScratchServer(observe_ack_asgi, "127.0.0.1", port)
    pool = ThreadPoolExecutor(max_workers=1)
    shutdown = None
    response = None
    closed_by_lifespan = False
    ack_request = None
    worker_drained = False
    try:
        server.__enter__()
        with httpx.Client(
            base_url=server.base_url, timeout=2, trust_env=False, follow_redirects=False,
        ) as client:
            for session in ("sender", "target"):
                registered = client.post("/relay/turn", json={"runtime": "codex", "session_ref": session, **scope}, timeout=5)
                assert registered.status_code == 200, registered.text
            sent = []
            for payload in ("first café 東京", "next café 東京"):
                message = client.post("/relay/messages", json={
                    "sender_runtime": "codex", "sender_session_ref": "sender",
                    "recipient": "codex:target", "payload": payload, **scope,
                }, timeout=5)
                assert message.status_code == 200, message.text
                sent.append(message.json())
            first = sent[0]["deliveries"][0]
            saved = registry.reserve(
                recipient_endpoint_id=first["recipient_endpoint_id"],
                delivery_id=first["delivery_id"], session_ref="target", **scope,
            )
            assert saved is not None
            claimed = client.post("/relay/turn", json={
                "runtime": "codex", "session_ref": "target", "max_messages": 1,
                "wake_delivery_id": first["delivery_id"], **scope,
            })
            assert claimed.status_code == 200, claimed.text
            delivery, = claimed.json()["deliveries"]
            assert delivery["delivery_id"] == first["delivery_id"]
            assert delivery["attempts"] == 1
            path = "/relay/deliveries/mcp-ack" if receipt_ack else "/relay/deliveries/ack"
            observed_ack_path = path
            proof = {"receipt": delivery["receipt"]} if receipt_ack else {"claim_token": delivery["claim_token"]}
            ack_request = pool.submit(client.post, path, json={"delivery_id": delivery["delivery_id"], **proof, **scope}, timeout=0.5)
            assert entered.wait(2), "actual ACK callback did not enter"
            try:
                response = ack_request.result(2)
            except httpx.TimeoutException:
                pass
            assert response is not None, "durable ACK response waited for callback cleanup"
            assert response.status_code == 200, response.text
            assert response.json()["delivery_id"] == delivery["delivery_id"]
            assert response.json()["state"] == "delivered"
            assert response_body_sent.is_set()
            assert not invocation_returned.is_set() and not finished.is_set()
            retained = client.get(f"/relay/messages/{sent[0]['message_id']}", params=scope)
            assert retained.status_code == 200, retained.text
            stored, = retained.json()["deliveries"]
            assert (stored["delivery_id"], stored["state"], stored["attempts"]) == (delivery["delivery_id"], "delivered", 1)
            assert registry.run_if_current(saved, lambda: native_calls.append("duplicate")) == (False, None)
            assert native_calls == []
            assert not finished.is_set() and not closed.is_set()

            def stop():
                shutdown_started.set()
                server.__exit__()

            shutdown = threading.Thread(target=stop, name="ack-owned-shutdown")
            shutdown.start()
            assert shutdown_started.wait(2)
            shutdown.join(0.1)
            assert shutdown.is_alive() and not closed.is_set(), "shutdown bypassed request-owned callback"
    finally:
        release.set()
        if ack_request is not None:
            try:
                ack_request.result(timeout=2)
            except BaseException:
                pass
        pool.shutdown(wait=False, cancel_futures=True)
        workers = tuple(pool._threads)
        for worker in workers:
            worker.join(timeout=3)
        worker_drained = (ack_request is None or ack_request.done()) and all(not worker.is_alive() for worker in workers)
        if shutdown is not None:
            shutdown.join(10)
        try:
            server.__exit__()
        finally:
            closed_by_lifespan = closed.is_set()
            close_constructed_if_drained()
    assert shutdown is not None and not shutdown.is_alive()
    assert server._thread is not None and not server._thread.is_alive()
    assert worker_drained, "ACK request worker did not drain"
    assert finished.is_set() and invocation_returned.is_set() and closed_by_lifespan
    assert calls == [(first["delivery_id"], "delivered", "codex")]
    assert dispatches == ([] if callback_failure else [sent[1]["deliveries"][0]["delivery_id"]])
    if callback_failure:
        assert any("Relay ACK callback failed after persistence" in record.message or
                   "Relay MCP ACK callback failed after persistence" in record.message for record in caplog.records)



@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
@pytest.mark.parametrize("receipt_ack", [False, True])
def test_failed_ack_callback_recovers_next_delivery_once_through_native_fence(
    tmp_path, monkeypatch, caplog, receipt_ack, relay_admission_clock,
) -> None:
    from contextlib import ExitStack
    from app import dependencies, main as app_main, codex_bridge_pipe, codex_wake
    from core.claude_wake import ClaudeWakeRegistry
    from core.relay import RelayService
    from fastapi.testclient import TestClient

    callback_calls, native_calls = [], []
    original_router = dependencies.create_router
    storage_closed = threading.Event()
    with ExitStack() as cleanup:
        original_storage = app_main.build_storage_provider

        def own_storage(*args, **kwargs):
            storage = original_storage(*args, **kwargs)
            original_close = storage.close

            def close():
                storage_closed.set()
                original_close()

            storage.close = close
            cleanup.callback(storage.close)
            return storage

        def router(service, **kwargs):
            callback = kwargs["relay_ack_callback"]

            def fail_first_callback(result, scope):
                callback_calls.append(result["delivery_id"])
                if len(callback_calls) == 1:
                    raise RuntimeError("controlled ACK cleanup failure")
                return callback(result, scope)

            kwargs["relay_ack_callback"] = fail_first_callback
            kwargs["relay_send_callback"] = None
            return original_router(service, **kwargs)

        monkeypatch.setattr(dependencies, "create_router", router)
        monkeypatch.setattr(app_main, "build_storage_provider", own_storage)
        monkeypatch.setattr(app_main, "start_claude_wake_reconciler", lambda *_args, **_kwargs: None)
        monkeypatch.setattr("app.mcp.server.create_server", lambda **_: (_ for _ in ()).throw(ImportError()))
        monkeypatch.setattr(codex_bridge_pipe, "start_shadow_service", lambda *_: None)
        monkeypatch.setattr(codex_bridge_pipe, "start_inventory_service", lambda **_: None)
        monkeypatch.setattr(codex_bridge_pipe, "start_retained_service", lambda **_: None)
        monkeypatch.setattr(codex_bridge_pipe, "retained_wake_enabled", lambda: False)
        monkeypatch.setattr(codex_wake, "_codex_home", lambda: tmp_path)
        monkeypatch.setattr(codex_wake, "_codex_executable", lambda: "fake-codex")

        def popen(argv, **_kwargs):
            native_calls.append(argv)
            return SimpleNamespace(returncode=0, communicate=lambda **_args: (None, ""))

        monkeypatch.setattr(codex_wake, "_popen", popen)
        app = create_app(AppConfig(
            storage_backend="sqlite", sqlite_url=f"sqlite:///{tmp_path / 'main.db'}",
            relay_sqlite_url=f"sqlite:///{tmp_path / 'relay.db'}",
            default_use_case="demo_agent_memory", semantic_packages=DEMO_SEMANTIC_PACKAGES,
            vector_index=VectorIndexConfig(enabled=False),
        ))
        cleanup.callback(app.state._close_constructed)
        registry = app.state.codex_wake_registry
        cleanup.callback(codex_wake.drain_codex_relay_wakes, registry)
        assert registry.initialize(old_owner_drained=True)
        client = cleanup.enter_context(TestClient(app))
        scope = {"container_ref": "git:example.test/ack-callback-recovery"}

        with relay_admission_clock(app.state.pallium_service._storage, expected_admissions=2):
            for session in ("sender", "target"):
                response = client.post("/relay/turn", json={
                    "runtime": "codex", "session_ref": session, **scope,
                })
                assert response.status_code == 200, response.text
        sent = []
        for payload in ("first café 東京", "next café 東京"):
            response = client.post("/relay/messages", json={
                "sender_runtime": "codex", "sender_session_ref": "sender",
                "recipient": "codex:target", "payload": payload, **scope,
            })
            assert response.status_code == 200, response.text
            sent.append(response.json())

        first = sent[0]["deliveries"][0]
        next_delivery = sent[1]["deliveries"][0]
        old = registry.reserve(
            recipient_endpoint_id=first["recipient_endpoint_id"],
            delivery_id=first["delivery_id"], session_ref="target", **scope,
        )
        assert old is not None
        claimed = client.post("/relay/turn", json={
            "runtime": "codex", "session_ref": "target", "max_messages": 1,
            "wake_delivery_id": first["delivery_id"], **scope,
        })
        assert claimed.status_code == 200, claimed.text
        delivery, = claimed.json()["deliveries"]
        assert (delivery["delivery_id"], delivery["attempts"]) == (first["delivery_id"], 1)

        path = "/relay/deliveries/mcp-ack" if receipt_ack else "/relay/deliveries/ack"
        proof = {"receipt": delivery["receipt"]} if receipt_ack else {"claim_token": delivery["claim_token"]}
        ack = client.post(path, json={"delivery_id": first["delivery_id"], **proof, **scope})
        assert ack.status_code == 200, ack.text
        assert ack.json()["state"] == "delivered"
        assert callback_calls == [first["delivery_id"]]
        assert any("Relay ACK callback failed after persistence" in record.message or
                   "Relay MCP ACK callback failed after persistence" in record.message
                   for record in caplog.records)
        first_readback = client.get(f"/relay/messages/{sent[0]['message_id']}", params=scope)
        assert first_readback.status_code == 200, first_readback.text
        first_stored, = first_readback.json()["deliveries"]
        assert (first_stored["delivery_id"], first_stored["state"], first_stored["attempts"]) == (
            first["delivery_id"], "delivered", 1,
        )
        assert registry.run_if_current(old, lambda: native_calls.append("stale")) == (False, None)
        assert native_calls == []

        relay = RelayService(app.state.pallium_service._storage)
        dependencies.recover_expired_relay_wakes(
            relay, ClaudeWakeRegistry(), codex_registry=registry,
        )
        codex_wake.drain_codex_relay_wakes(registry)
        current = registry.snapshot(next_delivery["recipient_endpoint_id"])
        assert current is not None
        assert current.delivery_id == next_delivery["delivery_id"]
        assert current.recipient_endpoint_id == next_delivery["recipient_endpoint_id"]
        assert (current.session_ref, current.container_ref) == ("target", scope["container_ref"])
        assert current.generation > old.generation
        assert current.outcome == "accepted"
        assert len(native_calls) == 1
        assert native_calls[0][:6] == [
            "fake-codex", "queue", "--profile", "pallium-relay",
            "--thread", "target",
        ]
        assert native_calls[0][6] == "--message"
        assert next_delivery["delivery_id"] in native_calls[0][7]
        assert registry.run_if_current(old, lambda: native_calls.append("stale")) == (False, None)
        next_pending = client.get(f"/relay/messages/{sent[1]['message_id']}", params=scope)
        assert next_pending.status_code == 200, next_pending.text
        next_pending_row, = next_pending.json()["deliveries"]
        assert (next_pending_row["delivery_id"], next_pending_row["state"], next_pending_row["attempts"]) == (
            next_delivery["delivery_id"], "pending", 0,
        )

        for _ in range(3):
            dependencies.recover_expired_relay_wakes(
                relay, ClaudeWakeRegistry(), codex_registry=registry,
            )
            codex_wake.drain_codex_relay_wakes(registry)
            assert registry.snapshot(next_delivery["recipient_endpoint_id"]) == current
        assert len(native_calls) == 1

        claimed_next = client.post("/relay/turn", json={
            "runtime": "codex", "session_ref": "target", "max_messages": 1,
            "wake_delivery_id": next_delivery["delivery_id"], **scope,
        })
        assert claimed_next.status_code == 200, claimed_next.text
        next_claim, = claimed_next.json()["deliveries"]
        assert (next_claim["delivery_id"], next_claim["attempts"]) == (
            next_delivery["delivery_id"], 1,
        )
        next_proof = {"receipt": next_claim["receipt"]} if receipt_ack else {
            "claim_token": next_claim["claim_token"],
        }
        next_ack = client.post(path, json={
            "delivery_id": next_delivery["delivery_id"], **next_proof, **scope,
        })
        assert next_ack.status_code == 200, next_ack.text
        next_readback = client.get(f"/relay/messages/{sent[1]['message_id']}", params=scope)
        assert next_readback.status_code == 200, next_readback.text
        next_stored, = next_readback.json()["deliveries"]
        assert (next_stored["delivery_id"], next_stored["state"], next_stored["attempts"]) == (
            next_delivery["delivery_id"], "delivered", 1,
        )
        assert registry.run_if_current(
            current, lambda: native_calls.append("stale-next"),
        ) == (False, None)
        dependencies.recover_expired_relay_wakes(
            relay, ClaudeWakeRegistry(), codex_registry=registry,
        )
        codex_wake.drain_codex_relay_wakes(registry)
        assert registry.snapshot(next_delivery["recipient_endpoint_id"]) is None
        assert len(native_calls) == 1
        assert callback_calls == [first["delivery_id"], next_delivery["delivery_id"]]
        first_final = client.get(f"/relay/messages/{sent[0]['message_id']}", params=scope)
        assert first_final.status_code == 200, first_final.text
        first_final_row, = first_final.json()["deliveries"]
        assert (first_final_row["delivery_id"], first_final_row["state"], first_final_row["attempts"]) == (
            first["delivery_id"], "delivered", 1,
        )
    assert storage_closed.is_set()


@pytest.mark.parametrize("failure", [
    None, "snapshot", "turn_callback", "admission", "projection",
    "not_found", "conflict", "unavailable", "busy", "invalid", "runner_busy", "cancel_after_claim",
])
def test_exact_codex_turn_uses_one_admission_and_preserves_phase_failures(
    tmp_path, monkeypatch, caplog, failure,
) -> None:
    from contextlib import ExitStack
    from storage import sqlite_queue
    from app import dependencies, main as app_main
    from core.errors import ImmediateTransactionBusyError
    from core.relay import (
        RelayConflictError, RelayNotFoundError, RelayService, RelayUnavailableError,
    )

    armed = False
    admissions, phases = [], []
    claimed_rows = []
    callback_entered, release_callback = threading.Event(), threading.Event()
    local = threading.local()
    original_router = dependencies.create_router
    original_turn = RelayService.turn
    durable_errors = {
        "not_found": (RelayNotFoundError, 404, "relay entity not found in the requested scope"),
        "conflict": (RelayConflictError, 409, "controlled conflict"),
        "unavailable": (RelayUnavailableError, 501, "controlled unavailable"),
        "busy": (ImmediateTransactionBusyError, 503, {"code": "relay_busy", "retryable": True}),
        "invalid": (ValueError, 422, "controlled invalid"),
        "runner_busy": (ImmediateTransactionBusyError, 503, {"code": "relay_busy", "retryable": True}),
    }

    def phase(name):
        phases.append((name, local.admission, threading.get_ident()))

    def observe_turn(self, **kwargs):
        if armed:
            phase("claim")
            if failure in durable_errors:
                error, _, _ = durable_errors[failure]
                raise error(f"controlled {failure}")
            # Qualify the claim prerequisite before exercising callback/caller failures.
            provider_thread = threading.get_ident()
            native_time = sqlite_queue.time
            qualified_time = SimpleNamespace(**vars(native_time))
            logical_monotonic = itertools.count(step=.001).__next__
            qualified_time.monotonic = lambda: (logical_monotonic()
                if threading.get_ident() == provider_thread else native_time.monotonic())
            with monkeypatch.context() as claim_setup:
                claim_setup.setattr(sqlite_queue, "time", qualified_time)
                result = original_turn(self, **kwargs)
            assert sqlite_queue.time is native_time
            return result
        return original_turn(self, **kwargs)

    def observe_router(service, **kwargs):
        for name in ("relay_runner", "relay_wake_runner"):
            original = kwargs[name]

            async def runner(operation, _name=name, _original=original):
                if not armed:
                    return await _original(operation)
                token = (_name, len(admissions))
                admissions.append(token)
                if failure == "runner_busy":
                    raise ImmediateTransactionBusyError("controlled runner rejection")

                def observed():
                    local.admission = token
                    try:
                        return operation()
                    finally:
                        del local.admission
                return await _original(observed)
            kwargs[name] = runner

        def snapshot(_request):
            if not armed:
                return None
            phase("snapshot")
            if failure == "snapshot":
                raise RuntimeError("controlled snapshot failure")
            return None

        def turn_callback(_request, result):
            phase("turn_callback")
            assert result["deliveries"][0]["state"] == "claimed"
            claimed_rows.append(dict(result["deliveries"][0]))
            if failure == "cancel_after_claim":
                callback_entered.set()
                assert release_callback.wait(5), "exact callback gate watchdog expired"
            if failure == "turn_callback":
                raise RuntimeError("controlled turn callback failure")

        def admission(_request, result, reservation):
            phase("admission")
            assert reservation is None
            assert result["deliveries"][0]["attempts"] == 1
            if failure == "admission":
                raise RuntimeError("controlled admission failure")

        activation = kwargs["relay_activation_callback"]
        def project(row):
            if armed:
                phase("projection")
                if failure == "projection" and "session_ref" in row:
                    raise RuntimeError("controlled projection failure")
            return activation(row)

        # Native transport is outside this caller/ordering regression.
        kwargs["relay_send_callback"] = None
        kwargs["relay_ack_callback"] = None
        kwargs["relay_turn_snapshot_callback"] = snapshot
        kwargs["relay_turn_callback"] = lambda *args: turn_callback(*args) if armed else None
        kwargs["relay_turn_admission_callback"] = lambda *args: admission(*args) if armed else None
        kwargs["relay_activation_callback"] = project
        return original_router(service, **kwargs)

    monkeypatch.setattr(dependencies, "create_router", observe_router)
    monkeypatch.setattr(RelayService, "turn", observe_turn)
    monkeypatch.setattr("app.mcp.server.create_server", lambda **_: (_ for _ in ()).throw(ImportError()))
    cleanup, original_storage = ExitStack(), app_main.build_storage_provider
    def owned_storage(*args, **kwargs):
        storage = original_storage(*args, **kwargs)
        cleanup.callback(storage.close)
        return storage
    monkeypatch.setattr(app_main, "build_storage_provider", owned_storage)
    app = None

    async def exercise():
        nonlocal armed
        loop_thread = threading.get_ident()
        scope = {"container_ref": "git:example.test/exact-turn-admission"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            for session in ("sender", "target"):
                response = await client.post("/relay/turn", json={"runtime": "codex", "session_ref": session, **scope})
                assert response.status_code == 200, response.text
            sent = await client.post("/relay/messages", json={
                "sender_runtime": "codex", "sender_session_ref": "sender",
                "recipient": "codex:target", "payload": "one admission café 東京", **scope,
            })
            assert sent.status_code == 200, sent.text
            delivery_id = sent.json()["deliveries"][0]["delivery_id"]
            exact_request = {
                "runtime": "codex", "session_ref": "target",
                "wake_delivery_id": delivery_id, "max_messages": 1, **scope,
            }
            armed = True
            try:
                if failure == "cancel_after_claim":
                    request = asyncio.create_task(client.post("/relay/turn", json=exact_request))
                    try:
                        assert await asyncio.to_thread(callback_entered.wait, 5)
                        request.cancel()
                        await asyncio.sleep(0)
                        assert not app.state._wait_for_operations(0)
                        release_callback.set()
                        with pytest.raises(asyncio.CancelledError):
                            await request
                    finally:
                        release_callback.set()
                        if not request.done():
                            request.cancel()
                            with pytest.raises(asyncio.CancelledError):
                                await request
                        assert await asyncio.to_thread(app.state._wait_for_operations, 5)
                else:
                    response = await client.post("/relay/turn", json=exact_request)
            finally:
                armed = False
            if failure in durable_errors:
                _, status, detail = durable_errors[failure]
                assert response.status_code == status, response.text
                assert response.json() == {"detail": detail}
                if failure in {"busy", "runner_busy"}:
                    assert response.headers["Retry-After"] == "1"
                assert [p[0] for p in phases] == ([] if failure == "runner_busy" else ["snapshot", "claim"])
            else:
                if failure == "cancel_after_claim":
                    committed = await client.get(f"/relay/messages/{sent.json()['message_id']}", params=scope)
                    assert committed.status_code == 200, committed.text
                    persisted, = committed.json()["deliveries"]
                    assert persisted["delivery_id"] == delivery_id
                    assert persisted["state"] == "claimed"
                    assert persisted["attempts"] == 1
                    duplicate = await client.post("/relay/turn", json=exact_request)
                    assert duplicate.status_code == 200, duplicate.text
                    assert duplicate.json()["deliveries"] == []
                    delivery, = claimed_rows
                else:
                    assert response.status_code == 200, response.text
                    delivery, = response.json()["deliveries"]
                assert delivery["delivery_id"] == delivery_id
                assert delivery["payload"] == "one admission café 東京"
                assert delivery["attempts"] == 1
                assert [p[0] for p in phases] == [
                    "snapshot", "claim", "turn_callback", "admission", "projection", "projection",
                ]
                acknowledged = await client.post("/relay/deliveries/ack", json={
                    "delivery_id": delivery_id, "claim_token": delivery["claim_token"], **scope,
                })
                assert acknowledged.status_code == 200, acknowledged.text
            readback = await client.get(f"/relay/messages/{sent.json()['message_id']}", params=scope)
            assert readback.status_code == 200, readback.text
            retained, = readback.json()["deliveries"]
            assert retained["delivery_id"] == delivery_id
            assert retained["state"] == ("pending" if failure in durable_errors else "delivered")
            assert retained["attempts"] == (0 if failure in durable_errors else 1)
            if failure in {"snapshot", "turn_callback", "admission", "projection"}:
                assert any("snapshot unavailable" in r.message or "failed" in r.message for r in caplog.records)
            assert app.state._wait_for_operations(0)
            assert admissions == [("relay_runner", 0)], admissions
            assert all(p[1] == admissions[0] and p[2] != loop_thread for p in phases), phases

    try:
        app = create_app(AppConfig(
            storage_backend="sqlite", sqlite_url=f"sqlite:///{tmp_path / 'main.db'}",
            relay_sqlite_url=f"sqlite:///{tmp_path / 'relay.db'}",
            default_use_case="demo_agent_memory", semantic_packages=DEMO_SEMANTIC_PACKAGES,
            vector_index=VectorIndexConfig(enabled=False),
        ))
        cleanup.callback(app.state.pallium_service._storage.close)
        cleanup.callback(app.state._close_constructed)
        asyncio.run(exercise())
    finally:
        release_callback.set()
        cleanup.close()


@pytest.mark.parametrize("runtime", ["codex", "claude-code", "opencode", "hermes"])
def test_ack_release_uses_durable_runtime_when_endpoint_scope_read_fails(
    client, monkeypatch, runtime,
) -> None:
    from app import dependencies
    from core.relay import RelayNotFoundError, RelayService

    calls = []
    registry = client.app.state.claude_wake_registry
    original_claude_release = registry.release_delivery
    original_codex_release = dependencies.release_codex_relay_wake

    def claude_release(*args, **kwargs):
        calls.append("claude-code")
        return original_claude_release(*args, **kwargs)

    def codex_release(*args, **kwargs):
        calls.append("codex")
        return original_codex_release(*args, **kwargs)

    monkeypatch.setattr(registry, "release_delivery", claude_release)
    monkeypatch.setattr(dependencies, "release_codex_relay_wake", codex_release)
    monkeypatch.setattr(dependencies, "schedule_codex_relay_wake", lambda *_, **__: None)
    monkeypatch.setattr(dependencies, "schedule_claude_relay_wake", lambda *_, **__: None)
    scope = {"container_ref": "git:example.test/ack-scope-fallback"}
    for session in ("sender", "target"):
        response = client.post("/relay/turn", json={"runtime": runtime, "session_ref": session, **scope})
        assert response.status_code == 200, response.text
    sent = client.post("/relay/messages", json={
        "sender_runtime": runtime, "sender_session_ref": "sender",
        "recipient": f"{runtime}:target", "payload": "scope fallback 東京", **scope,
    })
    assert sent.status_code == 200, sent.text
    claimed = client.post("/relay/turn", json={"runtime": runtime, "session_ref": "target", **scope})
    assert claimed.status_code == 200, claimed.text
    delivery, = claimed.json()["deliveries"]
    original_scope = RelayService.session_scope_by_endpoint

    def unavailable_scope(*_args, **_kwargs):
        raise RelayNotFoundError("endpoint scope unavailable")

    monkeypatch.setattr(RelayService, "session_scope_by_endpoint", unavailable_scope)
    acknowledged = client.post("/relay/deliveries/ack", json={
        "delivery_id": delivery["delivery_id"], "claim_token": delivery["claim_token"], **scope,
    })
    assert acknowledged.status_code == 200, acknowledged.text
    assert acknowledged.json()["delivery_id"] == delivery["delivery_id"]
    assert acknowledged.json()["state"] == "delivered"
    assert calls == {
        "codex": ["codex"],
        "claude-code": ["claude-code"],
        "opencode": [],
        "hermes": ["claude-code", "codex"],
    }[runtime]
    monkeypatch.setattr(RelayService, "session_scope_by_endpoint", original_scope)
    readback = client.get(f"/relay/messages/{sent.json()['message_id']}", params=scope)
    assert readback.status_code == 200, readback.text
    retained, = readback.json()["deliveries"]
    assert retained["delivery_id"] == delivery["delivery_id"]
    assert retained["state"] == "delivered"
    assert retained["attempts"] == 1


@pytest.mark.parametrize("outcome", ["slow", "busy"])
def test_relay_warning_sink_uses_tracked_worker_while_health_progresses(
    tmp_path, monkeypatch, outcome,
) -> None:
    from api import routes
    from core.errors import ImmediateTransactionBusyError
    from core.relay import RelayService

    entered, release = threading.Event(), threading.Event()
    warnings = []
    original_warning = routes.logger.warning
    loop_thread = threading.get_ident()
    monkeypatch.setattr(routes, "time", SimpleNamespace(**{
        **vars(routes.time), "monotonic": itertools.count(step=0.2).__next__,
    }))
    monkeypatch.setattr("app.mcp.server.create_server", lambda **_: (_ for _ in ()).throw(ImportError()))
    app = create_app(AppConfig(
        storage_backend="sqlite", sqlite_url=f"sqlite:///{tmp_path / 'main.db'}",
        relay_sqlite_url=f"sqlite:///{tmp_path / 'relay.db'}",
        default_use_case="demo_agent_memory", semantic_packages=DEMO_SEMANTIC_PACKAGES,
        vector_index=VectorIndexConfig(enabled=False),
    ))

    def warning(message, *args, **kwargs):
        if args and args[0] == "message_trace":
            warnings.append((threading.get_ident(), message, args))
            entered.set()
            if threading.get_ident() != loop_thread:
                assert release.wait(5), "warning sink watchdog expired"
        return original_warning(message, *args, **kwargs)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            scope = {"container_ref": "git:example.test/log-sink"}
            for session in ("sender", "target"):
                response = await client.post("/relay/turn", json={"runtime": "opencode", "session_ref": session, **scope})
                assert response.status_code == 200, response.text
            sent = await client.post("/relay/messages", json={
                "sender_runtime": "opencode", "sender_session_ref": "sender",
                "recipient": "opencode:target", "payload": "logging 東京", **scope,
            })
            assert sent.status_code == 200, sent.text
            if outcome == "busy":
                def busy_trace(*_args, **_kwargs):
                    raise ImmediateTransactionBusyError("writer busy")
                monkeypatch.setattr(RelayService, "trace_message", busy_trace)
            monkeypatch.setattr(routes.logger, "warning", warning)
            request = asyncio.create_task(client.get(f"/relay/messages/{sent.json()['message_id']}/trace"))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                assert warnings[0][0] != loop_thread
                health = await asyncio.wait_for(client.get("/health"), 5)
                assert health.status_code in {200, 503}
                assert not request.done()
                assert not app.state._wait_for_operations(0)
            finally:
                release.set()
                response = await asyncio.wait_for(request, 5)
            assert len(warnings) == 1
            assert f"outcome={outcome}" in warnings[0][1]
            if outcome == "busy":
                assert response.status_code == 503, response.text
                assert response.headers["Retry-After"] == "1"
                assert response.json() == {"detail": {"code": "relay_busy", "retryable": True}}
            else:
                assert response.status_code == 200, response.text
                assert response.json()["message_id"] == sent.json()["message_id"]
            assert app.state._wait_for_operations(0)

    try:
        asyncio.run(exercise())
    finally:
        release.set()
        try:
            app.state._close_constructed()
        finally:
            app.state.pallium_service._storage.close()


def test_independent_relay_operations_progress_with_all_codex_callbacks_waiting(
    tmp_path, monkeypatch,
) -> None:
    from app import dependencies
    from core.relay import RelayService

    held, release, sends_persisted = (
        threading.Event(), threading.Event(), threading.Event()
    )
    callback_threads, admissions, gate_errors, native_schedules, persisted = [], [], [], [], []
    codex_requests = []
    armed = False
    original_router = dependencies.create_router

    def observe_router(service, **kwargs):
        callback = kwargs["relay_send_callback"]
        codex_runner = kwargs.get("relay_wake_runner")
        if codex_runner is not None:
            async def observe_codex_runner(operation):
                if armed:
                    codex_requests.append(operation)
                return await codex_runner(operation)
            kwargs["relay_wake_runner"] = observe_codex_runner

        def observe_send(result, scope):
            if armed and result["deliveries"][0]["recipient_runtime"] == "codex":
                callback_threads.append(threading.get_ident())
            return callback(result, scope)

        kwargs["relay_send_callback"] = observe_send
        return original_router(service, **kwargs)

    monkeypatch.setattr(dependencies, "create_router", observe_router)
    # Keep durable reserve/reconcile intact; stop before the native worker starts.
    monkeypatch.setattr(
        "app.codex_wake._schedule_reserved_codex_relay_wake",
        lambda reservation, *_args, **_kwargs: native_schedules.append(reservation),
    )
    monkeypatch.setattr(
        "app.mcp.server.create_server",
        lambda **_: (_ for _ in ()).throw(ImportError()),
    )
    for name in ("trace_message", "message_status", "turn", "send"):
        original = getattr(RelayService, name)

        def observe_entry(self, *args, _name=name, _original=original, **kwargs):
            if armed and _name != "send":
                admissions.append((_name, kwargs.get("message_id", kwargs.get("session_ref"))))
            result = _original(self, *args, **kwargs)
            if armed and _name == "send" and result["deliveries"][0]["recipient_runtime"] == "codex":
                persisted.append(result["message_id"])
                if len(persisted) == 4:
                    sends_persisted.set()
            return result

        monkeypatch.setattr(RelayService, name, observe_entry)

    app = create_app(AppConfig(
        storage_backend="sqlite",
        sqlite_url=f"sqlite:///{tmp_path / 'main.db'}",
        relay_sqlite_url=f"sqlite:///{tmp_path / 'relay.db'}",
        default_use_case="demo_agent_memory",
        semantic_packages=DEMO_SEMANTIC_PACKAGES,
        vector_index=VectorIndexConfig(enabled=False),
    ))
    scope = {"container_ref": "git:example.test/mixed-capacity"}
    # These databases are freshly created under tmp_path; no prior owner exists.
    assert app.state.codex_wake_registry.initialize(old_owner_drained=True)

    def hold_registry():
        with app.state.codex_wake_registry._lock:
            held.set()
            if not release.wait(15):
                gate_errors.append("registry gate watchdog expired")

    holder = threading.Thread(target=hold_registry, name="test-codex-registry-holder")

    def completed_send_state(request):
        if not request.done():
            return {"state": "unsettled"}
        if request.cancelled():
            return {"state": "cancelled"}
        error = request.exception()
        if error is not None:
            return {"state": "error", "error_type": type(error).__name__}
        response = request.result()
        return {
            "state": "completed",
            "status": response.status_code if isinstance(response, httpx.Response) else "unknown",
        }

    async def exercise():
        nonlocal armed
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for runtime, session in [
                ("opencode", "sender"),
                *[("codex", f"blocked-{i}") for i in range(4)],
                *[("opencode", f"passive-{i}") for i in range(8)],
                *[("opencode", f"ack-passive-{i}") for i in range(8)],
            ]:
                registered = await client.post("/relay/turn", json={
                    "runtime": runtime, "session_ref": session, **scope,
                })
                assert registered.status_code == 200, registered.text
            messages = []
            for i in range(8):
                sent = await client.post("/relay/messages", json={
                    "sender_runtime": "opencode", "sender_session_ref": "sender",
                    "recipient": f"opencode:passive-{i}", "payload": f"mixed 東京 {i}", **scope,
                })
                assert sent.status_code == 200, sent.text
                messages.append(sent.json())

            acknowledgments = []
            for i in range(8):
                sent = await client.post("/relay/messages", json={
                    "sender_runtime": "opencode", "sender_session_ref": "sender",
                    "recipient": f"opencode:ack-passive-{i}", "payload": f"ACK {i}", **scope,
                })
                assert sent.status_code == 200, sent.text
                claimed = await client.post("/relay/turn", json={
                    "runtime": "opencode", "session_ref": f"ack-passive-{i}", **scope,
                })
                assert claimed.status_code == 200, claimed.text
                delivery, = claimed.json()["deliveries"]
                assert delivery["delivery_id"] == sent.json()["deliveries"][0]["delivery_id"]
                acknowledgments.append(delivery)

            holder.start()
            assert await asyncio.to_thread(held.wait, 5)
            armed = True
            sends = [asyncio.create_task(client.post("/relay/messages", json={
                "sender_runtime": "opencode", "sender_session_ref": "sender",
                "recipient": f"codex:blocked-{i}", "payload": f"blocked {i}", **scope,
            })) for i in range(4)]
            probes = []
            ack_probes = []
            progressed = False
            evidence = {}
            try:
                assert await asyncio.to_thread(sends_persisted.wait, 5), {
                    "persisted_ids": persisted[:4],
                    "callback_count": len(callback_threads),
                    "codex_request_count": len(codex_requests),
                    "registry_held": held.is_set() and not release.is_set(),
                    "holder_alive": holder.is_alive(),
                    "gate_errors": gate_errors[:1],
                    "sends": [completed_send_state(request) for request in sends],
                }
                stacks = {}
                deadline = asyncio.get_running_loop().time() + 5
                while True:
                    for ident in callback_threads:
                        frame, stack = sys._current_frames().get(ident), []
                        while frame is not None:
                            stack.append((frame.f_code.co_name, frame.f_lineno))
                            frame = frame.f_back
                        stacks[ident] = stack[:12]
                    if len(stacks) == 3 and len(codex_requests) == 4 and all(any(name == "dispatch_relay_wake" for name, _ in stack)
                           for stack in stacks.values()):
                        break
                    if asyncio.get_running_loop().time() >= deadline:
                        break
                    await asyncio.sleep(0)
                assert len(stacks) == 3 and len(codex_requests) == 4, (stacks, len(codex_requests))
                assert all(any(name == "dispatch_relay_wake" for name, _ in stack)
                           for stack in stacks.values()), stacks
                for i, message in enumerate(messages):
                    message_id = message["message_id"]
                    probes.extend([
                        asyncio.create_task(client.get(f"/relay/messages/{message_id}/trace")),
                        asyncio.create_task(client.get(f"/relay/messages/{message_id}", params=scope)),
                        asyncio.create_task(client.post("/relay/turn", json={
                            "runtime": "opencode", "session_ref": f"passive-{i}",
                            "max_chars": 1000, **scope,
                        })),
                    ])
                for index, delivery in enumerate(acknowledgments):
                    if index % 3 == 0:
                        path, arguments = "/relay/deliveries/ack", {"claim_token": delivery["claim_token"]}
                    elif index % 3 == 1:
                        path, arguments = "/relay/deliveries/mcp-ack", {"receipt": delivery["receipt"]}
                    else:
                        path, arguments = "/relay/replies", {
                            "receipt": delivery["receipt"], "payload": f"Reply 東京 {index}",
                        }
                    ack_probes.append(asyncio.create_task(client.post(path, json={
                        "delivery_id": delivery["delivery_id"], **arguments, **scope,
                    })))
                health = await asyncio.wait_for(client.get("/health"), 5)
                assert health.status_code in {200, 503}
                combined = asyncio.gather(*probes, *ack_probes)
                try:
                    await asyncio.wait_for(asyncio.shield(combined), 5)
                    progressed = True
                except asyncio.TimeoutError:
                    pass
                evidence = {
                    "callback_threads": callback_threads,
                    "blocked_stacks": stacks,
                    "storage_admissions_while_held": list(admissions),
                    "completed_independent_requests": sum(task.done() for task in probes),
                    "completed_independent_acks": sum(task.done() for task in ack_probes),
                    "persisted_sends_waiting_for_callbacks": len(persisted),
                    "codex_callbacks_inside": len(stacks),
                    "codex_callbacks_queued_before_total_capacity": len(codex_requests) - len(stacks),
                    "health_status": health.status_code,
                    "native_schedules_while_held": len(native_schedules),
                }
            finally:
                release.set()
                await asyncio.to_thread(holder.join, 5)
                assert not holder.is_alive()
                send_results = await asyncio.wait_for(asyncio.gather(*sends), 5)
                probe_results = await asyncio.wait_for(asyncio.gather(*probes), 5)
                ack_results = await asyncio.wait_for(asyncio.gather(*ack_probes), 5)
                armed = False
            assert gate_errors == [], gate_errors
            assert len(native_schedules) == 4
            assert all(response.status_code == 200 for response in send_results), [
                (response.status_code, response.text) for response in send_results
            ]
            assert all(response.status_code == 200 for response in probe_results), [
                (response.status_code, response.text) for response in probe_results
            ]
            assert all(response.status_code == 200 for response in ack_results), [
                (response.status_code, response.text) for response in ack_results
            ]
            replies = []
            for index, (expected, acknowledged) in enumerate(zip(acknowledgments, ack_results)):
                if index % 3 == 2:
                    reply = acknowledged.json()
                    assert reply["in_reply_to"] == expected["message_id"]
                    assert reply["payload"] == f"Reply 東京 {index}"
                    reply_delivery, = reply["deliveries"]
                    assert reply_delivery["recipient_runtime"] == "opencode"
                    assert reply_delivery["recipient_session_ref"] == "sender"
                    assert reply_delivery["state"] == "pending"
                    replies.append(reply)
                else:
                    assert acknowledged.json()["delivery_id"] == expected["delivery_id"]
                    assert acknowledged.json()["state"] == "delivered"
                state = await client.get(f"/relay/messages/{expected['message_id']}", params=scope)
                assert state.status_code == 200, state.text
                retained, = state.json()["deliveries"]
                assert retained["delivery_id"] == expected["delivery_id"]
                assert retained["state"] == "delivered"
                assert retained["attempts"] == 1
            sender_turn = await client.post("/relay/turn", json={
                "runtime": "opencode", "session_ref": "sender", **scope,
            })
            assert sender_turn.status_code == 200, sender_turn.text
            assert {delivery["delivery_id"] for delivery in sender_turn.json()["deliveries"]} == {
                reply["deliveries"][0]["delivery_id"] for reply in replies
            }
            for delivery in sender_turn.json()["deliveries"]:
                acknowledged = await client.post("/relay/deliveries/ack", json={
                    "delivery_id": delivery["delivery_id"], "claim_token": delivery["claim_token"], **scope,
                })
                assert acknowledged.status_code == 200, acknowledged.text
            for i, message in enumerate(messages):
                trace, status, claimed = probe_results[i * 3:i * 3 + 3]
                assert trace.json()["message_id"] == status.json()["message_id"] == message["message_id"]
                delivery, = claimed.json()["deliveries"]
                assert delivery["delivery_id"] == message["deliveries"][0]["delivery_id"]
                assert delivery["attempts"] == 1
                acknowledged = await client.post("/relay/deliveries/ack", json={
                    "delivery_id": delivery["delivery_id"], "claim_token": delivery["claim_token"], **scope,
                })
                assert acknowledged.status_code == 200, acknowledged.text
                readback = await client.get(f"/relay/messages/{message['message_id']}", params=scope)
                assert readback.status_code == 200, readback.text
                retained, = readback.json()["deliveries"]
                assert retained["delivery_id"] == delivery["delivery_id"]
                assert retained["state"] == "delivered"
                assert retained["attempts"] == 1
            assert app.state._wait_for_operations(0)
            assert progressed, evidence

    try:
        asyncio.run(exercise())
    finally:
        release.set()
        if holder.ident is not None:
            holder.join(5)
        try:
            app.state._close_constructed()
        finally:
            app.state.pallium_service._storage.close()


async def _start_operation_barrier(app):
    entered = threading.Event()

    def wait_for_operations() -> bool:
        entered.set()
        return app.state._wait_for_operations()

    barrier = asyncio.create_task(asyncio.to_thread(wait_for_operations))
    assert await asyncio.to_thread(entered.wait, 1)
    return barrier


async def _assert_barrier_waiting(barrier) -> None:
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(asyncio.shield(barrier), 0.05)


def test_operation_barrier_has_no_setup_timeout_while_workers_are_held():
    held, release = threading.Event(), threading.Event()
    waiter_started, waiter_finished = threading.Event(), threading.Event()
    wait_timeouts = []

    def wait_for_operations(timeout=None):
        wait_timeouts.append(timeout)
        if timeout is not None:
            return not held.is_set()
        waiter_started.set()
        try:
            release.wait()
            return not held.is_set()
        finally:
            waiter_finished.set()

    app = SimpleNamespace(state=SimpleNamespace(_wait_for_operations=wait_for_operations))
    held.set()
    assert app.state._wait_for_operations(2) is False

    async def exercise():
        barrier = None
        try:
            barrier = await _start_operation_barrier(app)
            await _assert_barrier_waiting(barrier)
            assert waiter_started.is_set()
            assert wait_timeouts == [2, None]
            held.clear()
            release.set()
            assert await asyncio.wait_for(asyncio.shield(barrier), 1)
        finally:
            held.clear()
            release.set()
            if waiter_started.is_set():
                assert await asyncio.to_thread(waiter_finished.wait, 1)
            if barrier is not None:
                if not barrier.done():
                    await asyncio.wait_for(asyncio.shield(barrier), 1)
                await asyncio.gather(barrier, return_exceptions=True)

    asyncio.run(exercise())


@pytest.mark.parametrize("projection_fails", [False, True])
def test_activation_projection_uses_tracked_relay_runner_after_admission(
    tmp_path, monkeypatch, projection_fails,
) -> None:
    from app import dependencies

    original_create_router = dependencies.create_router
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    events, runner_calls, projection_threads, projections = [], [], [], []
    loop_thread = threading.get_ident()

    def observe_router(service, **kwargs):
        runner = kwargs["relay_runner"]
        project = kwargs["relay_activation_callback"]
        admit = kwargs["relay_turn_admission_callback"]

        async def observed_runner(operation):
            runner_calls.append(operation)
            return await runner(operation)

        codex_runner = kwargs.get("relay_wake_runner")
        if codex_runner is not None:
            async def observed_codex_runner(operation):
                runner_calls.append(operation)
                return await codex_runner(operation)
            kwargs["relay_wake_runner"] = observed_codex_runner
        read_runner = kwargs["relay_read_runner"]

        async def observed_read_runner(operation):
            runner_calls.append(operation)
            return await read_runner(operation)
        kwargs["relay_read_runner"] = observed_read_runner

        def observed_admission(*args):
            events.append("admission")
            return admit(*args)

        def observed_projection(row):
            events.append("projection")
            projection_threads.append(threading.get_ident())
            entered.set()
            try:
                # Avoid hanging the regression on the broken event-loop path.
                if threading.get_ident() != loop_thread:
                    assert release.wait(10), "projection release watchdog expired"
                if projection_fails:
                    raise RuntimeError("activation read unavailable")
                projection = project(row)
                projections.append(projection)
                return projection
            finally:
                finished.set()

        kwargs.update(
            relay_runner=observed_runner,
            relay_turn_callback=lambda *_: events.append("turn_callback"),
            relay_turn_admission_callback=observed_admission,
            relay_activation_callback=observed_projection,
        )
        return original_create_router(service, **kwargs)

    monkeypatch.setattr(dependencies, "create_router", observe_router)
    monkeypatch.setattr(
        "app.mcp.server.create_server",
        lambda **_: (_ for _ in ()).throw(ImportError()),
    )
    app = create_app(AppConfig(
        storage_backend="sqlite",
        sqlite_url=f"sqlite:///{tmp_path / 'main.db'}",
        relay_sqlite_url=f"sqlite:///{tmp_path / 'relay.db'}",
        default_use_case="demo_agent_memory",
        semantic_packages=DEMO_SEMANTIC_PACKAGES,
        vector_index=VectorIndexConfig(enabled=False),
    ))
    scope = {"container_ref": "git:example.test/activation-projection"}

    async def exercise():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            turn = asyncio.create_task(client.post("/relay/turn", json={
                "runtime": "codex", "session_ref": "projection-東京", **scope,
            }))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                assert len(projection_threads) == 1
                assert projection_threads[0] != loop_thread
                assert events == ["turn_callback", "admission", "projection"]
                assert len(runner_calls) == 4
                health = await asyncio.wait_for(client.get("/health"), 5)
                assert health.status_code in {200, 503}
                assert not finished.is_set()
                assert not turn.done()
                assert not app.state._wait_for_operations(0)
            finally:
                release.set()
                response = await asyncio.wait_for(turn, 5)
            assert response.status_code == 200
            result = response.json()
            assert result["session"]["session_ref"] == "projection-東京"
            assert result["deliveries"] == []
            assert result["session"]["activation"] == (
                None if projection_fails else projections[0]
            )
            assert app.state._wait_for_operations(0)
            listed = await client.get("/relay/sessions", params=scope)
            assert listed.status_code == 200
            assert len(listed.json()) == 1
            listed_session = listed.json()[0]
            for field in ("first_seen_at", "last_seen_at"):
                assert datetime.fromisoformat(listed_session.pop(field)).replace(tzinfo=timezone.utc) == (
                    datetime.fromisoformat(result["session"].pop(field)).replace(tzinfo=timezone.utc)
                )
            assert listed_session == result["session"]
            assert len(runner_calls) == 6

    try:
        asyncio.run(exercise())
    finally:
        release.set()
        app.state.pallium_service._storage.close()


@pytest.mark.parametrize("phase,outcome", [
    (phase, outcome)
    for phase in (
        "snapshot", "turn", "admission", "send", "reply_ack", "reply_send",
        "ack", "mcp_ack", "register", "close",
    )
    for outcome in ("success", "error")
] + [("register", "refused"), ("close", "refused")])
def test_relay_callbacks_use_tracked_runner_without_blocking_health(
    tmp_path, monkeypatch, phase, outcome,
) -> None:
    import time
    from app import dependencies
    from core.claude_wake import ClaudeWakeRegistry
    from storage import sqlite_queue

    entered, release = threading.Event(), threading.Event()
    events, callback_threads, gate_errors = [], [], []
    sent_message_ids = []
    loop_thread = threading.get_ident()
    armed = False
    selected = {"reply_ack": "ack", "reply_send": "send", "mcp_ack": "ack"}.get(phase, phase)

    def observe(name, callback):
        def call(*args, **kwargs):
            if armed:
                events.append(name)
                if name == "send":
                    sent_message_ids.append(args[0]["message_id"])
                if name == selected:
                    callback_threads.append(threading.get_ident())
                    entered.set()
                    # Broken synchronous dispatch must fail without hanging the loop.
                    if threading.get_ident() != loop_thread and not release.wait(10):
                        gate_errors.append("callback release watchdog expired")
                    if outcome == "error":
                        if name in {"register", "close"}:
                            raise ValueError("invalid registration")
                        raise RuntimeError("callback unavailable")
                    if outcome == "refused":
                        return False
            return callback(*args, **kwargs) if callback is not None else None
        return call

    original_create_router = dependencies.create_router

    def observe_router(service, **kwargs):
        for name, key in (
            ("snapshot", "relay_turn_snapshot_callback"),
            ("turn", "relay_turn_callback"),
            ("admission", "relay_turn_admission_callback"),
            ("send", "relay_send_callback"),
            ("ack", "relay_ack_callback"),
        ):
            kwargs[key] = observe(name, kwargs.get(key))
        return original_create_router(service, **kwargs)

    registry = ClaudeWakeRegistry()
    monkeypatch.setattr(dependencies, "create_router", observe_router)
    monkeypatch.setattr("app.main.build_claude_wake_registry", lambda *_: registry)
    # The callback contract ends at scheduling, before external native transport.
    monkeypatch.setattr(dependencies, "schedule_codex_relay_wake", lambda *_, **__: None)
    monkeypatch.setattr(dependencies, "schedule_claude_relay_wake", lambda *_, **__: None)
    monkeypatch.setattr(
        "app.mcp.server.create_server",
        lambda **_: (_ for _ in ()).throw(ImportError()),
    )
    app = create_app(AppConfig(
        storage_backend="sqlite",
        sqlite_url=f"sqlite:///{tmp_path / 'main.db'}",
        relay_sqlite_url=f"sqlite:///{tmp_path / 'relay.db'}",
        default_use_case="demo_agent_memory",
        semantic_packages=DEMO_SEMANTIC_PACKAGES,
        vector_index=VectorIndexConfig(enabled=False),
    ))
    monkeypatch.setattr(registry, "register", observe("register", registry.register))
    monkeypatch.setattr(registry, "close", observe("close", registry.close))
    scope = {"container_ref": "git:example.test/callbacks-東京"}
    runtime = "claude-code" if phase in {"register", "close"} else "codex"
    registration = {
        "runtime": "claude-code", "session_ref": "target", **scope,
        "socket_path": "/tmp/callback.sock", "token": "callback-token",
        "idle": True, "intent_id": "callback-intent",
    }

    async def exercise():
        nonlocal armed
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            storage = app.state.pallium_service._storage
            native_turn, native_time = storage.relay_turn, sqlite_queue.time
            native_monotonic = native_time.monotonic

            def setup_turn(**kwargs):
                provider_thread = threading.get_ident()
                qualified_time = SimpleNamespace(**vars(native_time))
                logical_monotonic = itertools.count(step=.001).__next__
                qualified_time.monotonic = lambda: (logical_monotonic()
                    if threading.get_ident() == provider_thread else native_monotonic())
                with monkeypatch.context() as setup_clock:
                    setup_clock.setattr(sqlite_queue, "time", qualified_time)
                    return native_turn(**kwargs)

            with monkeypatch.context() as setup:
                setup.setattr(storage, "relay_turn", setup_turn)
                with _observe_setup_writer(storage, monkeypatch):
                    for role in ("sender", "target"):
                        response = await client.post("/relay/turn", json={
                            "runtime": runtime, "session_ref": role, **scope,
                        })
                        assert response.status_code == 200, response.text
            assert storage.relay_turn == native_turn
            assert sqlite_queue.time is native_time
            assert time.monotonic is native_monotonic
            message = await client.post("/relay/messages", json={
                "sender_runtime": runtime, "sender_session_ref": "sender",
                "recipient": f"{runtime}:target",
                "payload": "callback payload 東京", **scope,
            })
            assert message.status_code == 200
            message_id = message.json()["message_id"]
            delivery_id = message.json()["deliveries"][0]["delivery_id"]
            turn_payload = {"runtime": runtime, "session_ref": "target", "max_chars": 1000, **scope}
            if phase in {"snapshot", "turn", "admission"}:
                path, payload = "/relay/turn", {**turn_payload, "wake_delivery_id": delivery_id}
                expected_events = ["snapshot", "turn", "admission"]
            elif phase == "send":
                path, payload = "/relay/messages", {
                    "sender_runtime": runtime, "sender_session_ref": "sender",
                    "recipient": f"{runtime}:target",
                    "payload": "second payload", **scope,
                }
                expected_events = ["send"]
            elif phase in {"register", "close"}:
                if phase == "close":
                    assert (await client.post("/internal/claude-wake/register", json=registration)).status_code == 204
                path = f"/internal/claude-wake/{phase}"
                payload = registration if phase == "register" else {
                    "runtime": runtime, "session_ref": "target", **scope,
                    "intent_id": "callback-intent",
                }
                expected_events = [phase]
            else:
                claimed = await client.post("/relay/turn", json=turn_payload)
                assert claimed.status_code == 200
                delivery = claimed.json()["deliveries"][0]
                payload = {"delivery_id": delivery_id, **scope}
                if phase == "ack":
                    path = "/relay/deliveries/ack"
                    payload["claim_token"] = delivery["claim_token"]
                else:
                    payload["receipt"] = delivery["receipt"]
                    path = "/relay/deliveries/mcp-ack"
                expected_events = ["ack"]
                if phase.startswith("reply_"):
                    path = "/relay/replies"
                    payload["payload"] = "reply 東京"
                    expected_events = ["ack", "send"]
            armed = True
            request = asyncio.create_task(client.post(path, json=payload))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                assert len(callback_threads) == 1
                assert callback_threads[0] != loop_thread
                health = await asyncio.wait_for(client.get("/health"), 5)
                assert health.status_code in {200, 503}
                assert not request.done()
                assert not app.state._wait_for_operations(0)
                # Persistence precedes callbacks; snapshot precedes the exact claim.
                persisted_message_id = sent_message_ids[0] if phase == "send" else message_id
                state = await client.get(f"/relay/messages/{persisted_message_id}", params=scope)
                assert state.status_code == 200
                if phase == "send":
                    assert persisted_message_id != message_id
                    assert state.json()["payload"] == payload["payload"]
                expected_state = (
                    "pending" if phase in {"snapshot", "send", "register", "close"}
                    else "claimed" if phase in {"turn", "admission"} else "delivered"
                )
                assert state.json()["deliveries"][0]["state"] == expected_state
            finally:
                release.set()
                response = await asyncio.wait_for(request, 5)
                armed = False
            assert gate_errors == []
            assert events == expected_events
            assert app.state._wait_for_operations(0)
            expected_status = 200
            if phase in {"register", "close"}:
                expected_status = 204 if outcome == "success" else (
                    409 if phase == "register" and outcome == "refused" else 400
                )
            assert response.status_code == expected_status, response.text
            if phase == "send" or phase.startswith("reply_"):
                assert sent_message_ids == [response.json()["message_id"]]
                sent = await client.get(f"/relay/messages/{sent_message_ids[0]}", params=scope)
                assert sent.status_code == 200
                assert sent.json()["payload"] == payload["payload"]
                assert sent.json()["deliveries"][0]["state"] == "pending"
                if phase.startswith("reply_"):
                    assert response.json()["in_reply_to"] == message_id
                    assert sent.json()["in_reply_to"] == message_id
                    assert sent.json()["deliveries"][0]["recipient_session_ref"] == "sender"
            if expected_status == 400:
                assert response.json()["detail"] == "invalid registration"
            elif expected_status == 409:
                assert response.json()["detail"] == "registration rejected"
            if phase in {"snapshot", "turn", "admission"}:
                claimed = response.json()["deliveries"]
                assert len(claimed) == 1
                assert claimed[0]["delivery_id"] == delivery_id
                ack = await client.post("/relay/deliveries/ack", json={
                    "delivery_id": delivery_id, "claim_token": claimed[0]["claim_token"], **scope,
                })
                assert ack.status_code == 200
            if phase not in {"send", "register", "close"}:
                state = await client.get(f"/relay/messages/{message_id}", params=scope)
                assert state.status_code == 200
                assert state.json()["deliveries"][0]["state"] == "delivered"
            if phase in {"register", "close"}:
                listed = await client.get("/relay/sessions", params=scope)
                assert listed.status_code == 200
                target = next(row for row in listed.json() if row["session_ref"] == "target")
                registered = (phase == "register" and outcome == "success") or (phase == "close" and outcome != "success")
                assert target["activation"]["availability"] == ("ready" if registered else "unknown")

    try:
        asyncio.run(exercise())
    finally:
        release.set()
        try:
            app.state._close_constructed()
        finally:
            app.state.pallium_service._storage.close()


@pytest.mark.parametrize("runtime", ["claude-code", "opencode"])
def test_non_codex_http_activation_does_not_read_codex_authority(
    tmp_path, monkeypatch, runtime,
) -> None:
    monkeypatch.setattr(
        "app.mcp.server.create_server",
        lambda **_: (_ for _ in ()).throw(ImportError()),
    )
    monkeypatch.setattr("app.dependencies.schedule_claude_relay_wake", lambda *_, **__: None)
    app = create_app(AppConfig(
        storage_backend="sqlite",
        sqlite_url=f"sqlite:///{tmp_path / 'main.db'}",
        relay_sqlite_url=f"sqlite:///{tmp_path / 'relay.db'}",
        default_use_case="demo_agent_memory",
        semantic_packages=DEMO_SEMANTIC_PACKAGES,
        vector_index=VectorIndexConfig(enabled=False),
    ))
    reads = []

    def unexpected_authority_read(_registry):
        reads.append("usable")
        raise AssertionError("non-Codex projection consulted Codex authority")

    scope = {"container_ref": "git:example.test/runtime-isolation"}

    async def exercise():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for session in ("sender", "target"):
                response = await client.post("/relay/turn", json={
                    "runtime": runtime, "session_ref": session, **scope,
                })
                assert response.status_code == 200
            message = await client.post("/relay/messages", json={
                "sender_runtime": runtime, "sender_session_ref": "sender",
                "recipient": f"{runtime}:target", "payload": "runtime isolation", **scope,
            })
            assert message.status_code == 200
            monkeypatch.setattr(
                type(app.state.codex_wake_registry), "usable", property(unexpected_authority_read),
            )
            sessions = await client.get("/relay/sessions", params=scope)
            assert sessions.status_code == 200
            assert len(sessions.json()) == 2
            assert all(row["activation"]["runtime"] == runtime for row in sessions.json())
            status = await client.get(f"/relay/messages/{message.json()['message_id']}", params=scope)
            assert status.status_code == 200
            assert status.json()["deliveries"][0]["activation"]["runtime"] == runtime
            assert reads == []

    try:
        asyncio.run(exercise())
    finally:
        try:
            app.state._close_constructed()
        finally:
            app.state.pallium_service._storage.close()


def test_relay_and_diagnostics_survive_saturated_memory_worker_capacity(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "app.mcp.server.create_server",
        lambda **_: (_ for _ in ()).throw(ImportError()),
    )
    app = create_app(AppConfig(
        storage_backend="sqlite",
        sqlite_url=f"sqlite:///{tmp_path / 'main.db'}",
        relay_sqlite_url=f"sqlite:///{tmp_path / 'relay.db'}",
        default_use_case="demo_agent_memory",
        semantic_packages=DEMO_SEMANTIC_PACKAGES,
        vector_index=VectorIndexConfig(enabled=False),
    ))
    started = threading.Event()
    release = threading.Event()

    @app.get("/_test/block-memory-worker")
    def block_memory_worker():
        started.set()
        release.wait(10)
        return {"released": True}

    async def exercise() -> None:
        limiter = anyio.to_thread.current_default_thread_limiter()
        original_tokens = limiter.total_tokens
        limiter.total_tokens = 1
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            blocked = asyncio.create_task(client.get("/_test/block-memory-worker"))
            try:
                assert await asyncio.to_thread(started.wait, 5.0)
                health, status, queue, summary, turn = await asyncio.wait_for(
                    asyncio.gather(
                        client.get("/health"), client.get("/status"),
                        client.get("/debug/queue/health"),
                        client.get("/dashboard/api/relay/summary"),
                        client.post("/relay/turn", json={
                            "runtime": "codex", "session_ref": "capacity-target",
                            "container_ref": "git:example.test/capacity",
                            "actor_ref": "capacity-user",
                        }),
                    ), timeout=5.0,
                )
                assert health.status_code in {200, 503} and turn.status_code == 200
                assert summary.status_code == 200
                assert summary.json()["deliveries"]["pending_now"] == 0
                assert set(status.json()) == {
                    "pending_items", "oldest_pending_age_seconds",
                    "total_source_items", "total_memory_objects",
                    "active_memory_objects", "snapshot", "storage",
                    "vector_index_ready", "embedding_provider_ok", "ingestion",
                    "vector_expected", "vector_rebuild", "vector_degraded_reason", "uptime_seconds",
                    "query", "metrics_summary", "historical_lookup_funnel",
                    "derived_memory", "relay_wake",
                }
                assert set(queue.json()) == {
                    "status_counts", "status_counts_24h",
                    "oldest_pending_age_seconds", "pending_without_use_case_count",
                    "unclaimable_pending_counts", "leased_source_items",
                    "leased_thread_scopes", "recent_failures", "retention",
                }
            finally:
                release.set()
                await blocked
                limiter.total_tokens = original_tokens

            relay_started = threading.Event()
            relay_release = threading.Event()
            relay_finished = threading.Event()
            storage = app.state.pallium_service._storage
            original_relay_turn = storage.relay_turn

            def block_relay_operation(**kwargs):
                relay_started.set()
                assert relay_release.wait(2)
                try:
                    return original_relay_turn(**kwargs)
                finally:
                    relay_finished.set()

            monkeypatch.setattr(storage, "relay_turn", block_relay_operation)
            cancelled = asyncio.create_task(client.post("/relay/turn", json={
                "runtime": "codex",
                "session_ref": "cancelled-request-target",
                "container_ref": "git:example.test/capacity",
                "actor_ref": "capacity-user",
            }))
            try:
                assert await asyncio.to_thread(relay_started.wait, 0.5)
                cancelled.cancel()
                await asyncio.sleep(0)
                assert not relay_finished.is_set()
                shutdown_barrier = await _start_operation_barrier(app)
                await _assert_barrier_waiting(shutdown_barrier)
            finally:
                relay_release.set()
                await asyncio.gather(cancelled, return_exceptions=True)
            assert cancelled.cancelled(), "cancelled Relay request must stay cancelled"
            assert await asyncio.to_thread(relay_finished.wait, 0.5)
            assert await asyncio.wait_for(shutdown_barrier, 1)

            monkeypatch.setattr(storage, "relay_turn", original_relay_turn)
            diagnostic_slots_full = threading.Event()
            diagnostic_release = threading.Event()
            diagnostic_finished = threading.Event()
            diagnostic_lock = threading.Lock()
            diagnostic_started = 0
            diagnostic_completed = 0
            original_queue_health = storage.get_queue_health_snapshot

            def block_diagnostic_operation(**kwargs):
                nonlocal diagnostic_started, diagnostic_completed
                with diagnostic_lock:
                    diagnostic_started += 1
                    if diagnostic_started == 2:
                        diagnostic_slots_full.set()
                assert diagnostic_release.wait(2)
                try:
                    return original_queue_health(**kwargs)
                finally:
                    with diagnostic_lock:
                        diagnostic_completed += 1
                        if diagnostic_completed == 3:
                            diagnostic_finished.set()

            monkeypatch.setattr(
                storage, "get_queue_health_snapshot", block_diagnostic_operation,
            )
            diagnostics = [
                asyncio.create_task(client.get("/debug/queue/health"))
                for _ in range(3)
            ]
            assert await asyncio.to_thread(diagnostic_slots_full.wait, 0.5)
            with diagnostic_lock:
                assert diagnostic_started == 2
            relay_during_diagnostic = await asyncio.wait_for(
                client.post("/relay/turn", json={
                    "runtime": "codex",
                    "session_ref": "diagnostic-isolation-target",
                    "container_ref": "git:example.test/capacity",
                    "actor_ref": "capacity-user",
                }),
                timeout=1.0,
            )
            assert relay_during_diagnostic.status_code == 200
            diagnostic_barrier = await _start_operation_barrier(app)
            await _assert_barrier_waiting(diagnostic_barrier)
            diagnostic_release.set()
            responses = await asyncio.wait_for(asyncio.gather(*diagnostics), 1.0)
            assert all(response.status_code == 200 for response in responses)
            assert await asyncio.to_thread(diagnostic_finished.wait, 0.5)
            assert await asyncio.wait_for(diagnostic_barrier, 1)
    try:
        asyncio.run(exercise())
    finally:
        app.state.pallium_service._storage.close()

@pytest.mark.parametrize("failure", [None, "callback", "schedule"])
def test_codex_operation_tracking_settles_after_event_loop_closes(tmp_path, monkeypatch, failure):
    from contextlib import ExitStack
    import json
    import time
    from app import dependencies, main as app_main

    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    worker_threads, outcomes = [], []
    readiness = {}
    original_router, original_dispatch = dependencies.create_router, anyio.to_thread.run_sync
    callback_error = ValueError("controlled callback failure")
    schedule_error = RuntimeError("controlled open-loop scheduling failure")
    callback_result = object()

    def callback(*_args):
        worker_threads.append(threading.current_thread())
        started.set()
        assert release.wait(5), "callback gate watchdog expired"
        if failure == "callback":
            raise callback_error
        return callback_result

    def observe_router(service, **kwargs):
        kwargs["relay_turn_callback"] = callback
        return original_router(service, **kwargs)

    async def observe_dispatch(operation, **kwargs):
        def observe_completion():
            try:
                result = operation()
                if worker_threads and threading.current_thread() is worker_threads[0]:
                    outcomes.append(result)
                return result
            except BaseException as error:
                if worker_threads and threading.current_thread() is worker_threads[0]:
                    outcomes.append(error)
                raise
            finally:
                if worker_threads and threading.current_thread() is worker_threads[0]:
                    finished.set()
        # Inject loss of the waiter so this fault test can close its loop
        # before the worker finishes, regardless of AnyIO's cancellation policy.
        return await original_dispatch(observe_completion, **{**kwargs, "abandon_on_cancel": True})

    monkeypatch.setattr(dependencies, "create_router", observe_router)
    monkeypatch.setattr("app.main.anyio.to_thread.run_sync", observe_dispatch)
    monkeypatch.setattr("app.mcp.server.create_server", lambda **_: (_ for _ in ()).throw(ImportError()))
    cleanup, original_storage = ExitStack(), app_main.build_storage_provider

    def owned_storage(*args, **kwargs):
        storage = original_storage(*args, **kwargs)
        cleanup.callback(storage.close)
        return storage

    monkeypatch.setattr(app_main, "build_storage_provider", owned_storage)
    try:
        app = create_app(AppConfig(
            storage_backend="sqlite", sqlite_url=f"sqlite:///{tmp_path / 'main.db'}",
            relay_sqlite_url=f"sqlite:///{tmp_path / 'relay.db'}",
            default_use_case="demo_agent_memory", semantic_packages=DEMO_SEMANTIC_PACKAGES,
            vector_index=VectorIndexConfig(enabled=False),
        ))
    except BaseException:
        cleanup.close()
        raise
    cleanup.callback(app.state.pallium_service._storage.close)
    cleanup.callback(app.state._close_constructed)
    loop = asyncio.new_event_loop()
    if failure == "schedule":
        original_schedule = loop.call_soon_threadsafe

        def fail_permit_schedule(callback, *args, **kwargs):
            if getattr(callback, "__name__", None) == "release_on_behalf_of":
                assert not loop.is_closed()
                raise schedule_error
            return original_schedule(callback, *args, **kwargs)

        monkeypatch.setattr(loop, "call_soon_threadsafe", fail_permit_schedule)

    async def cancel_http_request():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            # Qualify steady-state worker settlement separately from first-route setup.
            began = time.monotonic()
            warmup = await client.post("/relay/turn", json={})
            readiness["warmup_seconds"] = time.monotonic() - began
            assert warmup.status_code == 422, warmup.text
            assert not started.is_set() and not finished.is_set()
            assert worker_threads == [] and outcomes == []
            assert app.state._wait_for_operations(0)
            request = asyncio.create_task(client.post("/relay/turn", json={
                "runtime": "codex", "session_ref": "loop-close-target",
                "container_ref": "git:example.test/loop-close", "actor_ref": "capacity-user",
            }))
            try:
                # Establish callback entry before exercising cancellation/loop closure.
                assert await asyncio.to_thread(started.wait, 5)
                assert await asyncio.to_thread(started.wait, 1)
            finally:
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request

    try:
        loop.run_until_complete(cancel_http_request())
        if failure != "schedule":
            loop.close()
        assert not finished.is_set()
        assert not app.state._wait_for_operations(0)
        release.set()
        # AnyIO can keep the pool thread alive after this operation finishes.
        assert finished.wait(1)
        assert app.state._wait_for_operations(1)
        expected = {None: callback_result, "callback": callback_error, "schedule": schedule_error}
        assert outcomes == [expected[failure]]
    finally:
        release.set()
        if not loop.is_closed():
            loop.close()
        app.state._wait_for_operations()
        cleanup.close()
        print("pallium closed-loop readiness: " + json.dumps(readiness), file=sys.stderr)
        (tmp_path / "closed-loop-readiness.json").write_text(
            json.dumps(readiness), encoding="utf-8",
        )


def test_closed_loop_cleanup_drains_before_storage_close_on_callback_entry_assertion(
    tmp_path, monkeypatch,
):
    """The cleanup path drains a real worker when callback entry never occurs."""
    from app import dependencies, main as app_main

    worker_gate = threading.Event()
    worker_gate_timed_out = threading.Event()
    worker_entered = threading.Event()
    worker_finished = threading.Event()
    drain_entered = threading.Event()
    drain_entry_worker_finished = []
    close_observations = []
    app_ref = {}

    original_router = dependencies.create_router

    def hold_callback_until_drain(service, **kwargs):
        from api.schemas import RelayTurnRequest

        callback = kwargs["relay_turn_callback"]
        relay = kwargs["relay_service"]
        native_turn = relay.turn
        identity = {"runtime": "codex", "session_ref": "loop-close-target",
                    "container_ref": "git:example.test/loop-close"}
        request_data = RelayTurnRequest(**identity, actor_ref="capacity-user").model_dump()
        # actor_ref is an ignored HTTP extra, not part of the existing turn schema.
        assert "actor_ref" not in request_data
        request_data.pop("claim_expires_at_ms")
        request_data.pop("claude_turn_admission")
        request_data["exact_delivery_id"] = request_data.pop("wake_delivery_id")
        prepared = native_turn(**request_data)
        assert prepared["session"]["runtime"] == identity["runtime"]
        assert prepared["session"]["session_ref"] == identity["session_ref"]
        assert prepared["session"]["container_ref"] == identity["container_ref"]
        assert prepared["session"]["endpoint_id"].startswith("relay-session-")
        assert prepared["deliveries"] == []
        app_ref.update(relay=relay, native_turn=native_turn, prepared_request=request_data, prepared_calls=[])

        def prepared_once(**turn_kwargs):
            # Only this negative control isolates callback-entry cleanup from SQL setup.
            relay.turn = native_turn
            assert turn_kwargs == request_data
            app_ref["prepared_calls"].append(turn_kwargs)
            return prepared

        relay.turn = prepared_once

        def held_callback(*args, **callback_kwargs):
            assert relay.turn == native_turn
            worker_entered.set()
            if not worker_gate.wait(5):
                worker_gate_timed_out.set()
                raise AssertionError("cleanup did not release the tracked callback")
            try:
                return callback(*args, **callback_kwargs)
            finally:
                worker_finished.set()

        kwargs["relay_turn_callback"] = held_callback
        return original_router(service, **kwargs)

    original_factory = app_main.build_storage_provider

    def observe_storage_factory(*args, **kwargs):
        storage = original_factory(*args, **kwargs)
        original_close = storage.close

        def observe_close():
            close_observations.append((drain_entered.is_set(), worker_finished.is_set()))
            if not drain_entered.is_set():
                # Keep the control safe on the unfixed path while preserving the
                # evidence that storage teardown started before the operation drain.
                worker_gate.set()
                wait = app_ref.get("wait")
                if wait is not None:
                    wait()
            return original_close()

        storage.close = observe_close
        return storage

    original_create_app = create_app

    def capture_app(*args, **kwargs):
        app = original_create_app(*args, **kwargs)
        original_wait = app.state._wait_for_operations
        app_ref["wait"] = original_wait

        def observe_wait(*wait_args, **wait_kwargs):
            if not wait_args and not wait_kwargs:
                drain_entered.set()
                drain_entry_worker_finished.append(worker_finished.is_set())
                worker_gate.set()
            return original_wait(*wait_args, **wait_kwargs)

        app.state._wait_for_operations = observe_wait
        return app

    monkeypatch.setattr(dependencies, "create_router", hold_callback_until_drain)
    monkeypatch.setattr(app_main, "build_storage_provider", observe_storage_factory)
    monkeypatch.setattr(sys.modules[__name__], "create_app", capture_app)
    nested_tmp_path = tmp_path / "early-callback-assertion"
    nested_tmp_path.mkdir()

    original_to_thread = asyncio.to_thread
    test_asyncio = SimpleNamespace(**vars(asyncio))

    async def synchronize_callback_entry(func, /, *args, **kwargs):
        if (
            getattr(func, "__name__", None) == "wait"
            and isinstance(getattr(func, "__self__", None), threading.Event)
            and args in ((5,), (1,))
            and not kwargs
        ):
            assert await original_to_thread(worker_entered.wait, 5)
            # The preparation handshake passes; the original contract assertion fails.
            return args == (5,)
        return await original_to_thread(func, *args, **kwargs)

    test_asyncio.to_thread = synchronize_callback_entry
    monkeypatch.setattr(sys.modules[__name__], "asyncio", test_asyncio)

    try:
        with pytest.raises(AssertionError) as failure:
            test_codex_operation_tracking_settles_after_event_loop_closes(
                nested_tmp_path, monkeypatch, None,
            )
    finally:
        worker_gate.set()
        wait = app_ref.get("wait")
        if wait is not None:
            wait()
        if "relay" in app_ref:
            app_ref["relay"].turn = app_ref["native_turn"]

    assert failure.traceback[-1].name == "cancel_http_request"
    assert app_ref["prepared_calls"] == [app_ref["prepared_request"]]
    assert app_ref["relay"].turn == app_ref["native_turn"]
    assert worker_entered.is_set()
    assert not worker_gate_timed_out.is_set()
    assert worker_finished.is_set()
    assert drain_entered.is_set()
    assert drain_entry_worker_finished == [False]
    assert close_observations
    assert all(drained and finished for drained, finished in close_observations)


@pytest.mark.parametrize("blocked", ["turns", "expired status"])
def test_reads_finish_while_writes_wait_for_a_stuck_writer(tmp_path, monkeypatch, blocked) -> None:
    """Writes that wait for the lock must not take every worker from requests that only read."""
    monkeypatch.setattr("app.mcp.server.create_server", lambda **_: (_ for _ in ()).throw(ImportError()))
    app = create_app(AppConfig(
        storage_backend="sqlite",
        sqlite_url=f"sqlite:///{tmp_path / 'main.db'}",
        relay_sqlite_url=f"sqlite:///{tmp_path / 'relay.db'}",
        default_use_case="demo_agent_memory",
        semantic_packages=DEMO_SEMANTIC_PACKAGES,
        vector_index=VectorIndexConfig(enabled=False),
    ))
    storage = app.state.pallium_service._storage
    # The writers then wait until the test lets go, instead of giving up first.
    monkeypatch.setattr(type(storage), "_RELAY_IMMEDIATE_ACQUISITION_SECONDS", 30)
    scope = {"container_ref": "git:example.test/reads-beside-a-writer"}
    waiting, all_waiting = [], threading.Event()
    begin = type(storage)._begin_relay_immediate

    def counted(self):
        waiting.append(True)
        if len(waiting) >= (4 if blocked == "turns" else 2):
            all_waiting.set()
        return begin(self)

    async def exercise():
        transport = httpx.ASGITransport(app=app)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=transport, base_url="http://test",
        ) as client:
            async def turn(session_ref):
                response = await client.post(
                    "/relay/turn", json={"runtime": "opencode", "session_ref": session_ref, **scope})
                assert response.status_code == 200, response.text

            async def send(payload):
                sent = await client.post("/relay/messages", json={
                    "sender_runtime": "opencode", "sender_session_ref": "a",
                    "recipient": "opencode:b", "payload": payload, **scope})
                assert sent.status_code == 200, sent.text
                return sent.json()["message_id"]

            async def expired_status():
                response = await client.get(f"/relay/messages/{expired}", params=scope)
                assert response.status_code == 200, response.text
                assert [item["state"] for item in response.json()["deliveries"]] == ["expired"]

            await turn("a")
            await turn("b")
            message, expired = f"/relay/messages/{await send('hello')}", await send("old")
            with storage._relay_session_factory.begin() as db:
                db.get(RelayMessageRecord, expired).expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            session = {"runtime": "opencode", "session_ref": "b", **scope}
            reference = {"scope_ref": "example:work", "local_ref": "item-1"}
            monkeypatch.setattr(type(storage), "_begin_relay_immediate", counted)
            storage._relay_writer_lock.acquire()
            writes = []
            try:
                writes = [asyncio.create_task(turn("a") if blocked == "turns" else expired_status())
                          for _ in range(8 if blocked == "turns" else 2)]
                assert await asyncio.to_thread(all_waiting.wait, 10)
                for url, params in (
                    ("/relay/sessions", scope), (message, scope), (f"{message}/trace", {}),
                    ("/relay/pending-candidate", session), ("/relay/sessions/work-refs", session),
                    ("/relay/work-refs/participants", reference),
                ):
                    read = await asyncio.wait_for(client.get(url, params=params), 10)
                    assert read.status_code == 200, read.text
                counts = await asyncio.wait_for(client.post(
                    "/relay/work-refs/participant-counts", json={"references": [reference]}), 10)
                assert counts.status_code == 200, counts.text
                assert not any(write.done() for write in writes)
            finally:
                storage._relay_writer_lock.release()
                await asyncio.gather(*writes)

    asyncio.run(exercise())


def test_capacity_limiter_reserves_released_token_for_waiting_borrower() -> None:
    import anyio

    async def exercise():
        limiter = anyio.CapacityLimiter(4)
        held = []
        newcomer, waiting_borrower = object(), object()
        started, awakened, settle = asyncio.Event(), asyncio.Event(), asyncio.Event()
        newcomer_acquired = False
        task = None

        async def waiter():
            started.set()
            await limiter.acquire_on_behalf_of(waiting_borrower)
            try:
                awakened.set()
                await settle.wait()
            finally:
                limiter.release_on_behalf_of(waiting_borrower)

        try:
            for _ in range(4):
                borrower = object()
                await limiter.acquire_on_behalf_of(borrower)
                held.append(borrower)
            task = asyncio.create_task(waiter())
            await started.wait()
            assert limiter.statistics().tasks_waiting == 1
            limiter.release_on_behalf_of(held.pop())
            newcomer_refused = False
            try:
                limiter.acquire_on_behalf_of_nowait(newcomer)
            except anyio.WouldBlock:
                newcomer_refused = True
            else:
                newcomer_acquired = True
            await awakened.wait()
            assert limiter.borrowed_tokens == limiter.total_tokens == 4
            assert newcomer_refused
            assert limiter.statistics().tasks_waiting == 0
        finally:
            settle.set()
            if newcomer_acquired:
                limiter.release_on_behalf_of(newcomer)
            for borrower in held:
                limiter.release_on_behalf_of(borrower)
            if task is not None:
                await task
            assert limiter.borrowed_tokens == 0
            assert limiter.statistics().tasks_waiting == 0

    anyio.run(exercise, backend="asyncio")


def test_operation_tracking_covers_cancellation_and_failure_boundaries(tmp_path, monkeypatch) -> None:
    from app import dependencies

    captured_runners = {}
    original_router = dependencies.create_router

    def observe_router(service, **kwargs):
        captured_runners["codex"] = kwargs["relay_wake_runner"]
        captured_runners["ordinary"] = kwargs["relay_runner"]
        return original_router(service, **kwargs)

    monkeypatch.setattr(dependencies, "create_router", observe_router)
    monkeypatch.setattr(
        "app.mcp.server.create_server",
        lambda **_: (_ for _ in ()).throw(ImportError()),
    )
    app = create_app(AppConfig(
        storage_backend="sqlite",
        sqlite_url=f"sqlite:///{tmp_path / 'main.db'}",
        relay_sqlite_url=f"sqlite:///{tmp_path / 'relay.db'}",
        default_use_case="demo_agent_memory",
        semantic_packages=DEMO_SEMANTIC_PACKAGES,
        vector_index=VectorIndexConfig(enabled=False),
    ))
    storage = app.state.pallium_service._storage
    original_relay_turn = storage.relay_turn
    original_dispatch = anyio.to_thread.run_sync

    def payload(session_ref: str) -> dict[str, str]:
        return {
            "runtime": "codex",
            "session_ref": session_ref,
            "container_ref": "git:example.test/operation-tracking",
            "actor_ref": "capacity-user",
        }

    async def exercise() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            captured = []
            dispatched = asyncio.Event()
            storage_calls = 0

            def observe_relay_turn(**kwargs):
                nonlocal storage_calls
                storage_calls += 1
                return original_relay_turn(**kwargs)

            async def hold_before_worker_claim(operation, **_kwargs):
                captured.append(operation)
                dispatched.set()
                await asyncio.Future()

            monkeypatch.setattr(storage, "relay_turn", observe_relay_turn)
            monkeypatch.setattr("app.main.anyio.to_thread.run_sync", hold_before_worker_claim)
            cancelled_after_dispatch = asyncio.create_task(
                client.post("/relay/turn", json=payload("cancelled-after-dispatch"))
            )
            await asyncio.wait_for(dispatched.wait(), 1)
            cancelled_after_dispatch.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled_after_dispatch
            assert len(captured) == 1
            assert captured[0]() is None
            assert storage_calls == 0
            assert await asyncio.to_thread(app.state._wait_for_operations, 1)

            async def fail_dispatch(*_args, **_kwargs):
                raise RuntimeError("dispatch failed")

            monkeypatch.setattr("app.main.anyio.to_thread.run_sync", fail_dispatch)
            with pytest.raises(RuntimeError, match="dispatch failed"):
                await client.post("/relay/turn", json=payload("dispatch-failure"))
            assert await asyncio.to_thread(app.state._wait_for_operations, 1)

            monkeypatch.setattr("app.main.anyio.to_thread.run_sync", original_dispatch)
            relay_release = threading.Event()
            four_started = threading.Event()
            started_count = 0
            started_lock = threading.Lock()

            def block_four_relay_workers(**kwargs):
                nonlocal started_count
                with started_lock:
                    started_count += 1
                    if started_count == 4:
                        four_started.set()
                assert four_started.wait(5)
                assert relay_release.wait(3)
                return original_relay_turn(**kwargs)

            monkeypatch.setattr(storage, "relay_turn", block_four_relay_workers)
            active = [
                asyncio.create_task(client.post("/relay/turn", json=payload(f"active-{index}")))
                for index in range(4)
            ]
            queued = queued_barrier = None
            try:
                # Admission is setup; start the release gate after all four arrive.
                assert await asyncio.to_thread(four_started.wait, 5)
                assert await asyncio.to_thread(four_started.wait, 1)
                queued = asyncio.create_task(
                    client.post("/relay/turn", json=payload("cancelled-while-queued"))
                )
                await asyncio.sleep(0.05)
                queued.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await queued
                queued_barrier = await _start_operation_barrier(app)
                await _assert_barrier_waiting(queued_barrier)
                relay_release.set()
                responses = await asyncio.wait_for(asyncio.gather(*active), 3)
                assert all(response.status_code == 200 for response in responses)
                assert await asyncio.wait_for(queued_barrier, 1)
                assert started_count == 4
            finally:
                four_started.set()
                relay_release.set()
                owned = [*active, *(task for task in (queued, queued_barrier) if task is not None)]
                for task in owned:
                    if not task.done():
                        task.cancel()
                try:
                    await asyncio.wait_for(asyncio.gather(*owned, return_exceptions=True), 3)
                finally:
                    assert await asyncio.to_thread(app.state._wait_for_operations, 3)

            native_release, three_native_started = threading.Event(), threading.Event()
            native_calls = []

            def block_codex_operation():
                native_calls.append(threading.get_ident())
                if len(native_calls) == 3:
                    three_native_started.set()
                assert native_release.wait(3)

            active_native = [asyncio.create_task(captured_runners["codex"](block_codex_operation))
                             for _ in range(3)]
            queued_at_gate = asyncio.Event()

            async def queue_codex_operation():
                queued_at_gate.set()
                return await captured_runners["codex"](lambda: native_calls.append("cancelled"))

            try:
                assert await asyncio.to_thread(three_native_started.wait, 1)
                queued_native = asyncio.create_task(queue_codex_operation())
                await asyncio.wait_for(queued_at_gate.wait(), 1)
                queued_native.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await queued_native
                native_barrier = await _start_operation_barrier(app)
                await _assert_barrier_waiting(native_barrier)
            finally:
                native_release.set()
                await asyncio.wait_for(asyncio.gather(*active_native), 3)
            assert await asyncio.wait_for(native_barrier, 1)
            assert len(native_calls) == 3
            assert "cancelled" not in native_calls

            native_release.clear()
            three_native_started.clear()
            native_calls.clear()
            running_native = [asyncio.create_task(captured_runners["codex"](block_codex_operation))
                              for _ in range(3)]
            replacement_started = threading.Event()
            replacement = None
            try:
                assert await asyncio.to_thread(three_native_started.wait, 1)
                for task in running_native:
                    task.cancel()
                await asyncio.sleep(0)
                replacement = asyncio.create_task(captured_runners["codex"](replacement_started.set))
                # An ordinary operation can complete, while a fourth Codex worker cannot.
                assert await asyncio.wait_for(captured_runners["ordinary"](lambda: "ordinary"), 1) == "ordinary"
                await _assert_barrier_waiting(replacement)
                assert not replacement_started.is_set()
                assert len(native_calls) == 3
                assert not app.state._wait_for_operations(0)
                running_barrier = await _start_operation_barrier(app)
                await _assert_barrier_waiting(running_barrier)
            finally:
                native_release.set()
                await asyncio.gather(*running_native, return_exceptions=True)
                if replacement is not None:
                    await asyncio.wait_for(replacement, 3)
                assert await asyncio.to_thread(app.state._wait_for_operations, 3)
            assert all(task.cancelled() for task in running_native)
            assert replacement_started.is_set()
            assert await asyncio.wait_for(running_barrier, 1)

            def fail_worker(**_kwargs):
                raise RuntimeError("worker failed")

            monkeypatch.setattr(storage, "relay_turn", fail_worker)
            with pytest.raises(RuntimeError, match="worker failed"):
                await client.post("/relay/turn", json=payload("worker-failure"))
            assert await asyncio.to_thread(app.state._wait_for_operations, 1)

            monkeypatch.setattr(storage, "relay_turn", original_relay_turn)
            response = await client.post(
                "/relay/turn", json=payload("success-after-failures"),
            )
            assert response.status_code == 200
            assert await asyncio.to_thread(app.state._wait_for_operations, 1)

    try:
        asyncio.run(exercise())
    finally:
        # The bounded phase cleanup may itself fail; storage still needs its drain.
        app.state._wait_for_operations()
        app.state.pallium_service._storage.close()


def test_operation_tracking_early_failure_drains_before_storage_close(tmp_path, monkeypatch) -> None:
    native_asyncio, native_threading = asyncio, threading
    drain_entered = threading.Event()
    first_phase_events, close_observations, drain_gate_observations = [], [], []
    app_ref = {}
    original_create_app = create_app

    def observe_app(*args, **kwargs):
        app = original_create_app(*args, **kwargs)
        storage = app.state.pallium_service._storage
        original_wait, original_close = app.state._wait_for_operations, storage.close
        app_ref["wait"] = original_wait

        def observe_wait(*args, **kwargs):
            if len(first_phase_events) == 2 and first_phase_events[1].is_set():
                drain_entered.set()
                drain_gate_observations.append(first_phase_events[0].is_set())
            return original_wait(*args, **kwargs)

        def observe_close():
            close_observations.append((drain_entered.is_set(), original_wait(0)))
            # Rescue RED after retaining its wrong teardown ordering.
            if not drain_entered.is_set() and first_phase_events:
                first_phase_events[0].set()
                original_wait()
            return original_close()

        app.state._wait_for_operations, storage.close = observe_wait, observe_close
        return app

    def event():
        value = native_threading.Event()
        first_phase_events.append(value)
        return value

    async def force_first_phase_assertion(func, /, *args, **kwargs):
        if (len(first_phase_events) >= 2 and getattr(func, "__self__", None) is first_phase_events[1]
                and args == (1,) and not kwargs):
            assert len(first_phase_events) == 2
            assert await native_asyncio.to_thread(func, 5)
            assert not first_phase_events[0].is_set()
            app_ref["tracked_at_failure"] = not app_ref["wait"](0)
            return False
        return await native_asyncio.to_thread(func, *args, **kwargs)

    monkeypatch.setattr(sys.modules[__name__], "create_app", observe_app)
    monkeypatch.setattr(sys.modules[__name__], "threading", SimpleNamespace(**{
        **vars(native_threading), "Event": event,
    }))
    monkeypatch.setattr(sys.modules[__name__], "asyncio", SimpleNamespace(**{
        **vars(native_asyncio), "to_thread": force_first_phase_assertion,
    }))
    try:
        with pytest.raises(AssertionError) as failure:
            test_operation_tracking_covers_cancellation_and_failure_boundaries(tmp_path, monkeypatch)
    finally:
        if first_phase_events:
            first_phase_events[0].set()
        if "wait" in app_ref:
            app_ref["wait"]()

    assert "four_started.wait" in str(failure.traceback[-1].statement)
    assert len(first_phase_events) == 2
    assert app_ref["tracked_at_failure"]
    assert drain_entered.is_set()
    assert drain_gate_observations and all(drain_gate_observations)
    assert close_observations and all(drained and finished for drained, finished in close_observations)


@pytest.mark.parametrize("cancel_target", ["queued", "started"])
def test_summary_cancellation_keeps_diagnostic_workers_owned_until_drain(
    client, monkeypatch, cancel_target,
    *, health_after_summary_exit=None, turn_observer=None,
):
    from app import codex_readiness

    app = client.app
    first, full, release = threading.Event(), threading.Event(), threading.Event()
    first_worker_exited, health_entered = threading.Event(), threading.Event()
    finished, closed = threading.Event(), threading.Event()
    lock = threading.Lock()
    started_count = completed_count = 0
    original_read = codex_readiness.read

    def held_readiness():
        nonlocal started_count, completed_count
        with lock:
            started_count += 1
            first_call = started_count == 1
            first.set()
            if started_count == 2:
                full.set()
        try:
            if health_after_summary_exit and first_call:
                assert health_entered.wait(5), "dependent health worker did not enter"
            else:
                assert release.wait(10), "summary worker watchdog expired"
            assert not closed.is_set(), "summary accessed closed storage"
            return original_read()
        finally:
            with lock:
                completed_count += 1
                if completed_count == (2 if cancel_target == "queued" else 3):
                    finished.set()

    monkeypatch.setattr(codex_readiness, "read", held_readiness)
    if health_after_summary_exit:
        original_health = app.state.pallium_service.get_queue_health

        def dependent_health():
            health_entered.set()
            assert first_worker_exited.wait(5), "first summary worker did not exit"
            return original_health()

        monkeypatch.setattr(app.state.pallium_service, "get_queue_health", dependent_health)

    async def exercise():
        queued = asyncio.Event()
        original_dispatch = anyio.to_thread.run_sync

        async def observe_dispatch(operation, *args, **kwargs):
            if asyncio.current_task().get_name() == "summary-queued":
                queued.set()
            if asyncio.current_task().get_name() == "summary-first":
                def observe_first_worker():
                    try:
                        result = operation()
                        if health_after_summary_exit == "failed":
                            raise RuntimeError("controlled first summary failure")
                        return result
                    finally:
                        first_worker_exited.set()

                return await original_dispatch(observe_first_worker, *args, **kwargs)
            return await original_dispatch(operation, *args, **kwargs)

        monkeypatch.setattr(anyio.to_thread, "run_sync", observe_dispatch)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            requests = [asyncio.create_task(http.get("/dashboard/api/relay/summary"), name="summary-first")]
            barrier = pair = turn_request = None
            try:
                # Worker admission is setup, not a product latency requirement.
                assert await asyncio.to_thread(first.wait, 5)
                pair = asyncio.gather(
                    http.get("/status"), http.get("/debug/queue/health"),
                )
                # Prove independence from the held worker, not database speed.
                done, _ = await asyncio.wait((pair, requests[0]), return_when=asyncio.FIRST_COMPLETED)
                assert (pair in done and not requests[0].done()
                        and not first_worker_exited.is_set() and not release.is_set()), (
                    "diagnostics did not complete while first summary worker was held"
                )
                status, queue = pair.result()
                assert status.status_code == queue.status_code == 200
                requests.append(asyncio.create_task(http.get("/dashboard/api/relay/summary")))
                assert await asyncio.to_thread(full.wait, 1)
                requests.append(asyncio.create_task(
                    http.get("/dashboard/api/relay/summary"), name="summary-queued",
                ))
                await asyncio.wait_for(queued.wait(), 1)
                assert started_count == 2 and not requests[2].done()
                cancelled = requests[2 if cancel_target == "queued" else 0]
                cancelled.cancel()
                await asyncio.sleep(0)
                assert not finished.is_set()
                turn_request = asyncio.create_task(http.post("/relay/turn", json={
                    "runtime": "claude-code", "session_ref": "summary-drain-target",
                    "container_ref": "git:example.test/summary-drain",
                }))
                done, _ = await asyncio.wait((turn_request, requests[1]), return_when=asyncio.FIRST_COMPLETED)
                assert (turn_request in done and not requests[1].done()
                        and not first_worker_exited.is_set() and not release.is_set()
                        and not finished.is_set()), "Relay did not complete while summary workers were held"
                if turn_observer is not None:
                    turn_observer(turn_request.result())
                assert turn_request.result().status_code == 200
                # Observe summary ownership without including unrelated Relay-body time.
                barrier = await _start_operation_barrier(app)
                await _assert_barrier_waiting(barrier)
                release.set()
                results = await asyncio.gather(*requests, return_exceptions=True)
                assert cancelled.cancelled()
                assert sum(isinstance(result, asyncio.CancelledError) for result in results) == 1
                responses = [result for result in results if isinstance(result, httpx.Response)]
                assert len(responses) == 2 and all(result.status_code == 200 for result in responses)
                assert await asyncio.to_thread(finished.wait, 1)
                assert await asyncio.wait_for(barrier, 1)
                assert started_count == completed_count == (2 if cancel_target == "queued" else 3)
                closed.set()
                app.state.pallium_service._storage.close()
            finally:
                release.set()
                if turn_request is not None:
                    await asyncio.gather(turn_request, return_exceptions=True)
                if pair is not None:
                    if not pair.done():
                        pair.cancel()
                    await asyncio.gather(pair, return_exceptions=True)
                await asyncio.gather(*requests, return_exceptions=True)
                if barrier is not None:
                    await asyncio.wait_for(barrier, 2)

    asyncio.run(exercise())


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
@pytest.mark.parametrize("delayed_phase", ["summary-admission", "relay-body"])
def test_summary_isolation_allows_delayed_admission_and_relay_body(
    client, monkeypatch, delayed_phase, relay_admission_clock,
):
    import time
    from core.relay import RelayService

    original_dispatch, original_turn = anyio.to_thread.run_sync, RelayService.turn
    delayed = threading.Event()

    async def dispatch(operation, *args, **kwargs):
        if delayed_phase == "summary-admission" and asyncio.current_task().get_name() == "summary-first":
            delayed.set()
            await asyncio.sleep(1.1)
        return await original_dispatch(operation, *args, **kwargs)

    def turn(self, **kwargs):
        if delayed_phase == "relay-body" and kwargs.get("session_ref") == "summary-drain-target":
            delayed.set()
            time.sleep(2.1)
        return original_turn(self, **kwargs)

    monkeypatch.setattr(anyio.to_thread, "run_sync", dispatch)
    monkeypatch.setattr(RelayService, "turn", turn)
    storage = client.app.state.pallium_service._storage
    with relay_admission_clock(storage, expected_admissions=1):
        test_summary_cancellation_keeps_diagnostic_workers_owned_until_drain(client, monkeypatch, "queued")
    assert delayed.is_set()


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
@pytest.mark.parametrize("held_writer", ["mutex", "sqlite"])
def test_modeled_summary_turn_refuses_real_writer_contention(
    client, monkeypatch, relay_admission_clock, held_writer,
):
    from storage import sqlite_queue

    storage = client.app.state.pallium_service._storage
    scope = {"container_ref": "git:example.test/summary-drain", "include_inactive": True}
    before = client.get("/relay/sessions", params=scope)
    assert before.status_code == 200
    assert not any(row["session_ref"] == "summary-drain-target" for row in before.json())
    native_time, native_begin = sqlite_queue.time, storage._begin_relay_immediate
    observed = []
    gate = connection = None
    try:
        if held_writer == "mutex":
            writer_gate = storage._relay_writer_lock
            assert writer_gate.acquire(blocking=False)
            gate = writer_gate
        else:
            connection = storage._relay_engine.connect()
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        with relay_admission_clock(storage, expected_admissions=1):
            with pytest.raises(AssertionError):
                test_summary_cancellation_keeps_diagnostic_workers_owned_until_drain(
                    client, monkeypatch, "queued", turn_observer=observed.append,
                )
        assert len(observed) == 1 and observed[0].status_code == 503
        assert sqlite_queue.time is native_time
        assert storage._begin_relay_immediate == native_begin
        while_held = client.get("/relay/sessions", params=scope)
        assert while_held.status_code == 200
        assert while_held.json() == before.json()
    finally:
        if gate is not None:
            gate.release()
        if connection is not None:
            try:
                connection.rollback()
            finally:
                connection.close()
    recovered = client.post("/relay/turn", json={
        "runtime": "claude-code", "session_ref": "summary-drain-target",
        "container_ref": scope["container_ref"],
    })
    assert recovered.status_code == 200
    readback = client.get("/relay/sessions", params=scope)
    assert readback.status_code == 200
    assert [row["endpoint_id"] for row in readback.json()
            if row["session_ref"] == "summary-drain-target"] == [recovered.json()["session"]["endpoint_id"]]


@pytest.mark.parametrize("relay_admission_clock,expected_admissions", [
    ("native", None), ("semantic", 1),
], indirect=["relay_admission_clock"], ids=["native", "semantic"])
def test_summary_relay_progress_after_worker_release_is_rejected(
    client, monkeypatch, relay_admission_clock, expected_admissions,
):
    from core.relay import RelayService

    events, event_type = [], threading.Event
    original_turn = RelayService.turn

    def event():
        value = event_type()
        events.append(value)
        return value

    def turn(self, **kwargs):
        if kwargs.get("session_ref") == "summary-drain-target":
            # Force progress only after the helper's held worker exits.
            assert len(events) == 7
            events[2].set()
            assert events[3].wait(5)
        return original_turn(self, **kwargs)

    monkeypatch.setattr(sys.modules[__name__], "threading", SimpleNamespace(**{
        **vars(threading), "Event": event,
    }))
    monkeypatch.setattr(RelayService, "turn", turn)
    storage = client.app.state.pallium_service._storage
    with relay_admission_clock(storage, expected_admissions=expected_admissions):
        with pytest.raises(AssertionError, match="Relay did not complete while summary workers were held"):
            test_summary_cancellation_keeps_diagnostic_workers_owned_until_drain(client, monkeypatch, "queued")


def test_summary_health_progress_allows_slow_native_body(client, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    fired = threading.Event()
    service = client.app.state.pallium_service
    original_health = service.get_queue_health

    def finish_delay():
        fired.set()
        release.set()

    timer = threading.Timer(2.1, finish_delay)

    def delayed_health():
        entered.set()
        timer.start()
        assert release.wait(5), "controlled health body delay did not finish"
        return original_health()

    monkeypatch.setattr(service, "get_queue_health", delayed_health)
    try:
        test_summary_cancellation_keeps_diagnostic_workers_owned_until_drain(
            client, monkeypatch, "started",
        )
        assert entered.is_set() and fired.is_set()
    finally:
        print("controlled_health_delay", {"entered": entered.is_set(), "fired": fired.is_set()})
        release.set()
        timer.cancel()
        if timer.ident is not None:
            timer.join(5)
            assert not timer.is_alive(), "controlled health timer did not drain"


@pytest.mark.parametrize("summary_exit", ["returned", "failed"])
def test_summary_health_dependency_on_worker_exit_is_rejected(client, monkeypatch, summary_exit):
    with pytest.raises(AssertionError, match="diagnostics did not complete while first summary worker was held"):
        test_summary_cancellation_keeps_diagnostic_workers_owned_until_drain(
            client, monkeypatch, "started", health_after_summary_exit=summary_exit,
        )


def test_standalone_summary_mount_preserves_sqlite_and_unsupported_responses(client):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.dashboard import mount_dashboard
    from core.codex_wake import CodexWakeRegistry

    standalone = FastAPI()
    standalone.state.pallium_service = client.app.state.pallium_service
    mount_dashboard(standalone, codex_wake_registry=CodexWakeRegistry())
    with TestClient(standalone) as http:
        response = http.get("/dashboard/api/relay/summary")
        assert response.status_code == 200
        assert response.json()["deliveries"]["pending_now"] == 0
        standalone.state.pallium_service = SimpleNamespace(_storage=object())
        unsupported = http.get("/dashboard/api/relay/summary")
        assert unsupported.status_code == 501
        assert unsupported.json() == {"error": "requires SQLite backend"}


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
@pytest.mark.parametrize("held_phase", ["none", "poll", "projection"])
@pytest.mark.parametrize("claim_before_ack", [False, True])
def test_shared_wake_admission_preserves_ack_under_poll_and_projection(
    client, monkeypatch, tmp_path, capsys, relay_admission_clock, held_phase, claim_before_ack,
):
    import contextvars
    import json
    import socket
    import time
    from concurrent.futures import ThreadPoolExecutor
    from core.relay import RelayService
    from integrations.codex.hooks import common
    from scripts.live_funnel_smoke import ScratchServer
    import scripts.live_funnel_smoke as smoke

    held_polls = 0 if held_phase == "none" else 4
    armed = False
    all_poll_http = threading.Event()
    poll_http_entries = []
    app, storage = client.app, client.app.state.pallium_service._storage
    release, polls_entered, ack_finished = (threading.Event() for _ in range(3))
    poll_entries, ack_calls, errors, stamps = [], [], [], {}
    ack_context = contextvars.ContextVar("wake_ack_observation", default=False)
    lock = threading.Lock()
    original_poll, original_ack = RelayService.opencode_wake, RelayService.acknowledge
    original_projection = RelayService.opencode_wake_active
    original_runner = anyio.to_thread.run_sync

    def hold():
        if release.is_set():
            return
        with lock:
            poll_entries.append(time.monotonic())
            if len(poll_entries) >= 3:
                polls_entered.set()
        if not release.wait(6):
            errors.append("wake phase hold watchdog expired")
            raise AssertionError(errors[-1])

    def poll(self, **kwargs):
        if armed and held_phase == "poll" and kwargs["operation"] == "poll":
            hold()
        return original_poll(self, **kwargs)

    def projection(self, endpoint_id):
        if armed and held_phase == "projection":
            hold()
        return original_projection(self, endpoint_id)

    def ack(self, **kwargs):
        ack_calls.append(True)
        stamps["ack_service_entered"] = time.monotonic()
        try:
            return original_ack(self, **kwargs)
        finally:
            stamps["ack_service_returned"] = time.monotonic()
            ack_finished.set()

    async def runner(function, *args, **kwargs):
        if not ack_context.get() or "ack_runner_submitted" in stamps:
            return await original_runner(function, *args, **kwargs)
        stamps["ack_runner_submitted"] = time.monotonic()

        def entered(*values):
            stamps["ack_worker_entered"] = time.monotonic()
            return function(*values)

        return await original_runner(entered, *args, **kwargs)

    async def observed(scope, receive, send):
        if armed and scope.get("type") == "http" and scope.get("path") == "/relay/opencode/wake":
            with lock:
                poll_http_entries.append(True)
                if len(poll_http_entries) == held_polls:
                    all_poll_http.set()
        if scope.get("type") != "http" or scope.get("path") != "/relay/deliveries/ack":
            return await app(scope, receive, send)
        stamps["ack_http_entered"] = time.monotonic()
        token = ack_context.set(True)

        async def sent(message):
            await send(message)
            if message.get("type") == "http.response.body" and not message.get("more_body", False):
                stamps["ack_asgi_body_sent"] = time.monotonic()

        try:
            return await app(scope, receive, sent)
        finally:
            ack_context.reset(token)

    def health(url, timeout=10):
        response = httpx.get(url, timeout=timeout, trust_env=False)
        response.raise_for_status()
        return response.json()

    monkeypatch.setattr(RelayService, "opencode_wake", poll)
    monkeypatch.setattr(RelayService, "acknowledge", ack)
    monkeypatch.setattr(RelayService, "opencode_wake_active", projection)
    monkeypatch.setattr(anyio.to_thread, "run_sync", runner)
    monkeypatch.setattr(smoke, "http_get_json", health)
    with socket.socket() as port_owner:
        port_owner.bind(("127.0.0.1", 0))
        port = port_owner.getsockname()[1]
    scope = {"container_ref": "git:example.test/poll-ack-capacity"}
    with ScratchServer(observed, "127.0.0.1", port) as server, ThreadPoolExecutor(max_workers=4) as pool:
        monkeypatch.setattr(common, "PALLIUM_BASE_URL", server.base_url)
        with httpx.Client(base_url=server.base_url, timeout=5, trust_env=False) as http:
            poll_bodies, futures = [], []
            with relay_admission_clock(storage, expected_admissions=(3 if claim_before_ack else 4) + 2 * held_polls):
                for session in ("sender", "target"):
                    own = {"session_namespace": common.SESSION_NAMESPACE} if session == "target" else {}
                    response = http.post("/relay/turn", json={"runtime": "codex", "session_ref": session, **own, **scope})
                    assert response.status_code == 200, response.text
                sent_message = http.post("/relay/messages", json={
                    "sender_runtime": "codex", "sender_session_ref": "sender",
                    "recipient": "codex:target", "payload": "capacity observation", **scope,
                })
                assert sent_message.status_code == 200, sent_message.text
                delivery, = sent_message.json()["deliveries"]
                if not claim_before_ack:
                    claimed = http.post("/relay/turn", json={
                        "runtime": "codex", "session_ref": "target", "session_namespace": common.SESSION_NAMESPACE, **scope})
                    assert claimed.status_code == 200, claimed.text
                    delivery, = claimed.json()["deliveries"]
                for index in range(held_polls):
                    registration = http.post("/relay/turn", json={"runtime": "opencode", "session_ref": f"poll-{index}", **scope})
                    assert registration.status_code == 200, registration.text
                    row = registration.json()["session"]
                    body = {"session_ref": row["session_ref"], "endpoint_id": row["endpoint_id"],
                            "scope_generation": row["scope_generation"], "native_location": str(tmp_path),
                            "owner_id": "opencode-owner-" + f"{index:032x}", **scope}
                    enrollment = http.post("/relay/opencode/wake", json={"operation": "enroll", **body})
                    assert enrollment.status_code == 200, enrollment.text
                    poll_bodies.append({"operation": "poll", **body})
            armed = True
            try:
                futures = [pool.submit(http.post, "/relay/opencode/wake", json=body) for body in poll_bodies]
                if held_polls:
                    assert polls_entered.wait(3), "three real wake workers did not enter"
                    assert all_poll_http.wait(3), "four poll HTTP requests did not arrive"
                if claim_before_ack:
                    monkeypatch.setattr(common, "SESSIONS_DIR", tmp_path / "hook-sessions")
                    stamps["client_claim_started"] = time.monotonic()
                    claimed = common.relay_turn(
                        "codex", "target", scope["container_ref"],
                        wake_delivery_id=delivery["delivery_id"], max_chars=2000, timeout=2,
                        deadline=common.HookDeadline(time.monotonic() + 2),
                    )
                    stamps["client_claim_returned"] = time.monotonic()
                    assert isinstance(claimed, dict), {"phase": held_phase, "stamps": stamps}
                    received, = claimed["deliveries"]
                    assert received["delivery_id"] == delivery["delivery_id"]
                    assert received["payload"] == "capacity observation"
                    assert received["attempts"] == 1 and received["claim_token"]
                    delivery = received
                    assert not release.is_set()
                stamps["client_ack_started"] = time.monotonic()
                confirmed = common.acknowledge_relay([delivery], container_ref=scope["container_ref"])
                stamps["client_ack_returned"] = time.monotonic()
                assert confirmed == [delivery] and ack_finished.is_set(), {"phase": held_phase, "stamps": stamps}
                if claim_before_ack:
                    duplicate = common.relay_turn(
                        "codex", "target", scope["container_ref"],
                        wake_delivery_id=delivery["delivery_id"], max_chars=2000, timeout=2,
                        deadline=common.HookDeadline(time.monotonic() + 2),
                    )
                    assert isinstance(duplicate, dict) and duplicate["deliveries"] == []
                if held_polls:
                    assert len(poll_entries) == 3
                assert not errors and not release.is_set()
            finally:
                stamps["polls_released"] = time.monotonic()
                release.set()
                for future, body in zip(futures, poll_bodies):
                    response = future.result(timeout=5)
                    assert response.status_code == 200, response.text
                    view = response.json()
                    assert view["deliveries"] == [] and view["wake"] is None
                    assert (view["session"]["runtime"], view["session"]["endpoint_id"], view["session"]["scope_generation"]) == (
                        "opencode", body["endpoint_id"], body["scope_generation"],
                    )
            assert ack_finished.wait(3) and ack_calls == [True]
            snapshot = http.get(f"/relay/messages/{sent_message.json()['message_id']}", params=scope)
            assert snapshot.status_code == 200, snapshot.text
            stored, = snapshot.json()["deliveries"]
            assert (stored["delivery_id"], stored["state"], stored["attempts"]) == (delivery["delivery_id"], "delivered", 1)
            assert stamps["ack_worker_entered"] <= stamps["polls_released"]
    assert not errors and len(poll_entries) == (3 if held_polls else 0)
    result = {"held_phase": held_phase, "held_polls": held_polls, "claim_before_ack": claim_before_ack, "stamps": stamps, "single_ack": len(ack_calls),
              "hook_confirmed": bool(confirmed), "eventual_state": "delivered", "claim_attempts": 1,
              "client_stderr": capsys.readouterr().err[-1200:],
              "limit": "native ACK regression under controlled wake phases, not historical cause"}
    (tmp_path / "wake-admission-result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
