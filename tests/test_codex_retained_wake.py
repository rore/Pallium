"""Retained wake HTTP/MCP journeys using a local fake Desktop transport."""
from contextlib import asynccontextmanager, contextmanager
import asyncio
import json
import logging
import os
from pathlib import Path
import threading
import time
import sys
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from app import codex_bridge_pipe as bridge, codex_wake, claude_wake
from app.dependencies import build_router, recover_expired_relay_wakes
from app.mcp import server as mcp_server
from app.cli import setup_codex
from core.codex_wake import CodexWakeRegistry
from core.claude_wake import ClaudeWakeRegistry
from core.errors import ImmediateTransactionBusyError
from core.relay import RelayService
from app.mcp.context import host_namespace
from tests.test_codex_mcp_desktop_bridge import _serve_protocol
from tests.test_agent_relay_hooks import _load

SCOPE = {"container_ref": "git:example.test/retained-東京"}
TARGET = "target-session"


def _own(runtime):
    """What the real Codex hook adds to its own session's requests."""
    return {"session_namespace": host_namespace("codex")} if runtime == "codex" else {}


OWN = _own("codex")

ARCHIVE_SCHEMA = {"namespace": "codex_app", "name": "list_archived_threads", "inputSchema": {
    "type": "object", "properties": {
        "source": {"type": "string", "enum": ["codex", "chatgpt"]},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        "cursor": {"type": "string"}}, "additionalProperties": False}}

class Peer:
    def __init__(self, w, pid, sid=None, creation=None):
        self.w, self.pid, self.handle = w, pid, pid
        self.creation = creation or f"{pid:03}"
        self.closed = self.gone = False
    def check(self):
        if self.closed or self.gone:
            raise bridge.ShadowUnavailable("peer-gone")
    verify = check
    def close(self):
        self.closed = True

class Desktop:
    def __init__(self, w, handle, stop):
        self.handle, self.stop = handle, stop
        self.unresolved = self.closed = False
        self.writes = []
        self.state = "notLoaded"
        self.body = self.response = self.on_owner = self.on_state = None
        self.schemas = [
            {"namespace": "codex_app", "name": "send_message_to_thread", "inputSchema": {
                "type": "object", "required": ["threadId", "prompt"],
                "properties": {"threadId": {"type": "string"}, "prompt": {"type": "string"}}}},
            {"namespace": "codex_app", "name": "read_thread", "inputSchema": {
                "type": "object", "required": ["threadId"], "properties": {
                    "threadId": {"type": "string"}, "turnLimit": {"type": "number"},
                    "includeOutputs": {"type": "boolean"}, "maxOutputCharsPerItem": {"type": "integer"}}}}]
    def write(self, value, deadline):
        assert not self.closed and not self.stop.is_set()
        self.writes.append(value)
    def read(self, deadline):
        request = self.writes[-1]
        if request["method"] == "tools/list":
            result = {"tools": self.schemas}
        elif request["params"]["tool"] == "read_thread":
            body = self.body or json.dumps({"schemaVersion": 1, "thread": {
                "id": request["params"]["arguments"]["threadId"], "kind": "codex", "hostId": "local",
                "status": {"type": self.state}}, "turns": ["private-history-sentinel"]})
            if self.on_state:
                self.on_state()
            result = {"success": True, "contentItems": [{"type": "inputText", "text": body}]}
        elif request["params"]["tool"] == "list_archived_threads":
            arguments = request["params"]["arguments"]
            assert arguments["source"] == "codex" and arguments["limit"] == 50
            body = self.archive_pages[arguments.get("cursor")]
            if callable(body):
                body = body(deadline)
            result = {"success": True, "contentItems": [{"type": "inputText", "text": json.dumps(body)}]}
        else:
            if self.on_owner:
                self.on_owner(request)
            if self.response == "lost":
                raise bridge.ShadowUnavailable("transport-failed")
            result = {} if self.response == "malformed" else {"success": self.response != "native-error", "contentItems": [{"type": "inputText", "text": "submitted"}]}
        return {"jsonrpc": "2.0", "id": request["id"], "result": result}
    def close(self):
        self.closed = True
    @property
    def owners(self):
        return [v for v in self.writes if v.get("params", {}).get("tool") == "send_message_to_thread"]

@pytest.fixture
def retained(monkeypatch, tmp_path, request):
    archive_option = getattr(request, "param", None)
    archive_enabled = archive_option == "archive" or isinstance(archive_option, dict)
    monkeypatch.setattr(codex_wake, "_scheduled_delivery_ids", set())
    monkeypatch.setattr(codex_wake, "_scheduled_session_generations", {})
    monkeypatch.setattr(codex_wake, "_scheduled_session_delivery_ids", {})
    monkeypatch.setattr(codex_wake, "_scheduled_session_attempt_ids", {})
    monkeypatch.setattr(bridge, "retained_wake_enabled", lambda: True)
    monkeypatch.setattr(bridge, "_native_uncertain", False)
    monkeypatch.setattr(codex_wake, "_DEBOUNCE_SECONDS", 0)
    monkeypatch.setattr(codex_wake, "_start_launch", lambda *a: pytest.fail("retained mode used CLI"))
    w = SimpleNamespace(con=SimpleNamespace(GENERIC_READ=1, GENERIC_WRITE=2, OPEN_EXISTING=3,
            FILE_FLAG_OVERLAPPED=4, SECURITY_SQOS_PRESENT=8),
        file=SimpleNamespace(SECURITY_IDENTIFICATION=16, CreateFile=lambda *a: 90),
        pipe=SimpleNamespace(GetNamedPipeServerProcessId=lambda h: 40),
        event=SimpleNamespace(WaitForSingleObject=lambda h, t: 258, WAIT_OBJECT_0=0, WAIT_TIMEOUT=258))
    monkeypatch.setattr(bridge, "_Peer", Peer)
    monkeypatch.setattr(bridge, "_parent_pids", lambda: {42: 41, 41: 40})
    monkeypatch.setattr(bridge, "_process_image", lambda *a: (str(Path("C:/Apps") / "Codex.exe"), "1.2.3.4"))
    def desktop_peer(w, descriptor):
        peer = Peer(w, descriptor.desktop_pid)
        peer.policy = descriptor
        return peer
    monkeypatch.setattr(bridge, "_DesktopPeer", desktop_peer)
    natives = []
    def native(*args):
        value = Desktop(*args)
        if archive_enabled:
            schema = json.loads(json.dumps(ARCHIVE_SCHEMA))
            if isinstance(archive_option, dict):
                schema["inputSchema"] = archive_option
            value.schemas.append(schema)
            value.archive_pages = {None: {"threads": [], "nextCursor": None}}
        natives.append(value)
        return value
    monkeypatch.setattr(bridge, "_DesktopIO", native)
    service = bridge.RetainedService(tmp_path)
    service.w, service.sid = w, "same-user"
    service.current = Peer(w, 30)
    service.source = Peer(w, 42)
    request = {"version": 1, "verb": "register", "epoch": service.epoch, "sequence": 1,
               "thread_ref": "source-α", "turn_ref": "turn-β", "endpoint": r"\\.\pipe\desktop-private"}
    yield service, request, natives
    service.stop_event.set()
    service._drop()
    assert service.custody is None or service.unresolved

def register(retained):
    service, request, natives = retained
    assert service._process(request, service.source, 0, float("inf"))["status"] == "registered"
    return service, natives[-1]


def test_enrollment_diagnostics_are_cached_defensive_and_survive_cleanup(retained, monkeypatch):
    service, request, _ = retained
    request = {**request, "continuity": None}
    result = service._process(request, service.source, 0, float("inf"))
    assert result["status"] == "registered" and len(result["continuity"]) == 64
    snapshot = service.enrollment_diagnostics()
    assert snapshot["accepted"] and snapshot["registration_remembered"]
    assert snapshot["custody_present"] and snapshot["continuity_opted_in"]
    snapshot["accepted"] = False

    service._custody_lock.acquire()
    observed, finished = [], threading.Event()
    reader = threading.Thread(target=lambda: (observed.append(service.enrollment_diagnostics()), finished.set()), daemon=True)
    reader.start()
    try:
        assert finished.wait(1), "cached diagnostics waited for the custody lock"
    finally:
        service._custody_lock.release()
        reader.join(1)
    assert not reader.is_alive() and observed[0]["accepted"]

    service._drop()
    monkeypatch.setattr(service, "_open_custody", lambda *a, **kw: (_ for _ in ()).throw(bridge.ShadowUnavailable("peer-mismatch")))
    retry = {**request, "sequence": 2}
    with pytest.raises(bridge.ShadowUnavailable):
        service._process(retry, service.source, 1, float("inf"))
    service._drop()
    service._drop()
    final = service.enrollment_diagnostics()
    assert final["accepted"] and not final["registration_remembered"] and not final["custody_present"]
    assert final["continuity_opted_in"]
    assert (final["last_failure_stage"], final["last_failure_reason"]) == ("register", "peer-mismatch")


def test_lost_enrollment_cache_stays_unavailable_after_cleanup_and_denial(client, retained, monkeypatch):
    service, request, _ = retained
    assert service._process(request, service.source, 0, float("inf"))["status"] == "registered"
    client.app.state.codex_wake_registry.retained_service = service
    service._enrollment_diagnostics = None
    service._drop()
    monkeypatch.setattr(service, "_open_custody", lambda *a, **kw: (_ for _ in ()).throw(bridge.ShadowUnavailable("peer-mismatch")))
    with pytest.raises(bridge.ShadowUnavailable):
        service._process({**request, "sequence": 2}, service.source, 1, float("inf"))
    service._drop()
    assert service.enrollment_diagnostics() is None
    for path in ("/status", "/dashboard/api/relay/summary"):
        response = client.get(path)
        assert response.status_code == 200
        enrollment = response.json()["relay_wake"]["native_enrollment"]
        assert enrollment["state"] == "unavailable" and enrollment["reason"] == "snapshot_unavailable"


def test_diagnostic_publication_failure_does_not_change_registration_result(client, retained, monkeypatch):
    service, request, _ = retained
    broken_clock = SimpleNamespace(now=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("clock unavailable")))
    monkeypatch.setattr(bridge, "datetime", broken_clock)
    replacement = bridge.RetainedService(service.directory)
    assert replacement.enrollment_diagnostics()["observed_at"] is None
    client.app.state.codex_wake_registry.retained_service = service
    result = service._process(request, service.source, 0, float("inf"))
    assert result["status"] == "registered" and service.retained_registration is not None
    assert service.enrollment_diagnostics()["accepted"] is True
    for path in ("/status", "/dashboard/api/relay/summary"):
        response = client.get(path)
        assert response.status_code == 200
        assert response.json()["relay_wake"]["native_enrollment"]["state"] == "unavailable"


def test_terminal_invalidation_wins_over_inflight_diagnostic_publication(
    client, retained, monkeypatch,
):
    service, request, natives = retained
    assert service._process(request, service.source, 0, float("inf"))["status"] == "registered"
    client.app.state.codex_wake_registry.retained_service = service
    service._drop(preserve_registration=True)
    native = natives[-1]
    native_state = (len(native.writes), len(native.owners))
    entered, release, worker_release = threading.Event(), threading.Event(), threading.Event()
    clear_completed, inherited_join, stop_completed = (
        threading.Event(), threading.Event(), threading.Event(),
    )
    original_datetime = bridge.datetime
    class PausingClock:
        @staticmethod
        def now(*_args, **_kwargs):
            if threading.current_thread().name == "diagnostic-publisher":
                entered.set()
                release.wait()
            return original_datetime.now(*_args, **_kwargs)
    monkeypatch.setattr(bridge, "datetime", PausingClock)
    worker_entered = threading.Event()
    def blocked_worker():
        worker_entered.set()
        worker_release.wait()
    class ObservableThread(threading.Thread):
        def join(self, timeout=None):
            if timeout == .5 and not inherited_join.is_set():
                inherited_join.set()
                assert entered.wait(2), "publisher did not pause before the shutdown timeout"
            return super().join(timeout)
    worker = ObservableThread(target=blocked_worker, daemon=True)
    service.thread = worker
    worker.start()
    publisher = None
    stop_thread = None
    try:
        assert worker_entered.wait(1)
        original_clear = service._clear_registration
        def clear_then_signal():
            original_clear()
            clear_completed.set()
        monkeypatch.setattr(service, "_clear_registration", clear_then_signal)
        def stop_service():
            try:
                service.stop()
            finally:
                stop_completed.set()
        stop_thread = threading.Thread(target=stop_service, daemon=True)
        stop_thread.start()
        assert clear_completed.wait(1) and inherited_join.wait(1)
        def publish():
            with service._custody_lock:
                service._publish_enrollment_diagnostics(failure=("register", "peer-mismatch"))
        publisher = threading.Thread(
            target=publish,
            name="diagnostic-publisher",
            daemon=True,
        )
        publisher.start()
        assert entered.wait(1)
        assert stop_completed.wait(1)
        assert service.unresolved and service.enrollment_diagnostics() is None
        release.set()
        publisher.join(1)
        assert not publisher.is_alive()
        stop_thread.join(1)
        assert not stop_thread.is_alive()
        for path in ("/status", "/dashboard/api/relay/summary"):
            enrollment = client.get(path).json()["relay_wake"]["native_enrollment"]
            assert enrollment["state"] == "unavailable"
        service._drop()
        for path in ("/status", "/dashboard/api/relay/summary"):
            enrollment = client.get(path).json()["relay_wake"]["native_enrollment"]
            assert enrollment["state"] == "unavailable"
        assert (len(native.writes), len(native.owners)) == native_state
    finally:
        release.set()
        worker_release.set()
        if publisher is not None:
            publisher.join(1)
        if stop_thread is not None:
            stop_thread.join(1)
        worker.join(1)
    assert not worker.is_alive()


def test_real_enrollment_lifecycle_is_visible_on_both_http_views(client, retained, monkeypatch):
    service, request, natives = retained
    registry = client.app.state.codex_wake_registry
    registry.retained_service = service
    paths = ("/status", "/dashboard/api/relay/summary")

    def snapshots():
        result = []
        for path in paths:
            response = client.get(path)
            assert response.status_code == 200, response.text
            result.append(response.json()["relay_wake"]["native_enrollment"])
        return result

    def assert_state(state):
        views = snapshots()
        assert [view["state"] for view in views] == [state, state]
        serialized = json.dumps(views, ensure_ascii=False)
        for secret in (request["endpoint"], request["thread_ref"], request["turn_ref"], service.sid):
            assert secret not in serialized
        return views

    assert_state("never_registered")
    result = service._process(request, service.source, 0, float("inf"))
    assert result["status"] == "registered"
    assert_state("registered")

    durable_before = registry.reservations()
    native_before = len(natives)
    writes_before = len(natives[-1].writes)
    owners_before = len(natives[-1].owners)
    service._custody_lock.acquire()
    results, finished = [], threading.Event()
    def read_views():
        try:
            results.extend(snapshots())
        finally:
            finished.set()
    reader = threading.Thread(target=read_views, daemon=True)
    reader.start()
    try:
        assert finished.wait(2), "HTTP diagnostics waited for the native custody lock"
    finally:
        service._custody_lock.release()
        reader.join(2)
    assert not reader.is_alive() and [value["state"] for value in results] == ["registered", "registered"]
    assert registry.reservations() == durable_before and len(natives) == native_before
    assert len(natives[-1].writes) == writes_before and len(natives[-1].owners) == owners_before

    service._drop(preserve_registration=True)
    assert_state("retained_disconnected")
    continuity = service._process({**request, "sequence": 2, "continuity": None},
                                  service.source, 1, float("inf"))
    assert continuity["status"] == "registered" and len(continuity["continuity"]) == 64
    opted_in = assert_state("registered")
    assert opted_in[0]["continuity_opted_in"] and opted_in[1]["continuity_opted_in"]

    service.source.gone = True
    service._maintain()
    maintenance = assert_state("released")
    assert [(value["last_failure_stage"], value["last_failure_reason"]) for value in maintenance] == [
        ("maintenance", "peer-mismatch"), ("maintenance", "peer-mismatch"),
    ]
    service.source.gone = False
    assert service._process({**request, "sequence": 3}, service.source, 2, float("inf"))["status"] == "registered"
    assert_state("registered")
    service._clear_registration()
    assert_state("authority_cleared")
    service._drop()
    assert_state("released")

    with monkeypatch.context() as scoped:
        scoped.setattr(service, "_open_custody", lambda *a, **kw: (_ for _ in ()).throw(bridge.ShadowUnavailable("peer-mismatch")))
        denied = {**request, "sequence": 4}
        with pytest.raises(bridge.ShadowUnavailable):
            service._process(denied, service.source, 3, float("inf"))
    after_denial = assert_state("released")
    assert after_denial[0]["accepted"] and after_denial[1]["accepted"]
    assert after_denial[0]["last_failure_reason"] == after_denial[1]["last_failure_reason"] == "peer-mismatch"

    fresh = bridge.RetainedService(service.directory)
    fresh.w, fresh.sid, fresh.current, fresh.source = service.w, service.sid, service.current, service.source
    registry.retained_service = fresh
    assert_state("never_registered")
    with monkeypatch.context() as scoped:
        scoped.setattr(fresh, "_open_custody", lambda *a, **kw: (_ for _ in ()).throw(bridge.ShadowUnavailable("peer-mismatch")))
        with pytest.raises(bridge.ShadowUnavailable):
            fresh._process({**request, "epoch": fresh.epoch}, fresh.source, 0, float("inf"))
    before_acceptance_denial = assert_state("never_registered")
    assert before_acceptance_denial[0]["last_failure_reason"] == "peer-mismatch"

    registry.retained_service = service
    stopped_request = {**request, "sequence": 5}
    assert service._process(stopped_request, service.source, 4, float("inf"))["status"] == "registered"
    service.stop()
    assert_state("authority_cleared")
    service.stop()
    assert_state("authority_cleared")
    service._drop()
    assert_state("released")
    service._drop()
    assert_state("released")

    unresolved = bridge.RetainedService(service.directory)
    unresolved.w, unresolved.sid = service.w, service.sid
    unresolved.current, unresolved.source = service.current, service.source
    registry.retained_service = unresolved
    unresolved_request = {**request, "epoch": unresolved.epoch}
    assert unresolved._process(unresolved_request, unresolved.source, 0, float("inf"))["status"] == "registered"
    unresolved.custody.unresolved = True
    unresolved._drop()
    assert_state("unresolved_handles")


def test_dispatch_reopens_retained_registration_without_http_side_effects(client, http_wake):
    http, _, registry, service, desktop, send, _ = http_wake
    main_registry = client.app.state.codex_wake_registry
    main_registry.retained_service = service
    service._drop(preserve_registration=True)
    for path in ("/status", "/dashboard/api/relay/summary"):
        assert client.get(path).json()["relay_wake"]["native_enrollment"]["state"] == "retained_disconnected"

    before = (len(desktop.writes), len(desktop.owners))
    delivery = send()
    assert delivery["state"] == "pending"
    assert service.custody is not None and service.retained_registration is not None
    assert len(service.custody.owners) == 1
    for path in ("/status", "/dashboard/api/relay/summary"):
        response = client.get(path)
        assert response.status_code == 200
        enrollment = response.json()["relay_wake"]["native_enrollment"]
        assert enrollment["state"] == "registered"
        serialized = json.dumps(enrollment, ensure_ascii=False)
        for private in (r"\\.\pipe\desktop-private", "source-α", "turn-β", service.sid, "private-payload-東京"):
            assert private not in serialized
    assert len(desktop.writes) == before[0] and len(desktop.owners) == before[1]
    after_dispatch = http.get("/relay/messages/retained-journey", params=SCOPE).json()
    writes_after_dispatch = len(service.custody.writes)
    owners_after_dispatch = len(service.custody.owners)
    durable_after_dispatch = after_dispatch
    for path in ("/status", "/dashboard/api/relay/summary"):
        assert client.get(path).status_code == 200
    assert len(service.custody.writes) == writes_after_dispatch
    assert len(service.custody.owners) == owners_after_dispatch
    assert http.get("/relay/messages/retained-journey", params=SCOPE).json() == durable_after_dispatch


def test_inherited_stop_timeout_invalidates_enrollment_evidence(client, retained):
    service, request, _ = retained
    assert service._process(request, service.source, 0, float("inf"))["status"] == "registered"
    client.app.state.codex_wake_registry.retained_service = service
    entered, release = threading.Event(), threading.Event()
    def blocked():
        entered.set()
        release.wait()
    worker = threading.Thread(target=blocked, daemon=True)
    service.thread = worker
    worker.start()
    try:
        assert entered.wait(1)
        service.stop()
        assert service.unresolved
        assert service.enrollment_diagnostics() is None
        for path in ("/status", "/dashboard/api/relay/summary"):
            enrollment = client.get(path).json()["relay_wake"]["native_enrollment"]
            assert enrollment["state"] == "unavailable"
    finally:
        release.set()
        worker.join(1)
    assert not worker.is_alive()


@pytest.mark.parametrize("diagnostic", ["alive", "exited", "wait-failed", "wait-error", "missing-handle",
                                      "pid-bool", "pid-large", "creation-invalid", "hostile-pid",
                                      "hostile-creation", "getter-error", "logger-error"])
def test_conclusive_source_channel_eof_clears_registration_while_source_is_alive(
    retained, monkeypatch, caplog, capsys, diagnostic,
):
    monkeypatch.setattr(bridge._log, "handlers", [*bridge._log.handlers, caplog.handler])
    service, request, natives = retained
    source = service.source
    service.ready_deadline = time.monotonic() + bridge.GRANT_SECONDS
    observations = []
    terminal_notifications = []
    service._on_terminal = lambda: terminal_notifications.append(True)
    w = service.w
    w.con.FILE_FLAG_OVERLAPPED = 4
    for name, value in dict(PIPE_ACCESS_DUPLEX=1, PIPE_TYPE_MESSAGE=2,
                           PIPE_READMODE_MESSAGE=4, PIPE_WAIT=8,
                           PIPE_REJECT_REMOTE_CLIENTS=16).items():
        setattr(w.pipe, name, value)
    w.pipe.CreateNamedPipe = lambda *args: 91
    w.pipe.GetNamedPipeClientProcessId = lambda handle: source.pid
    original_pid = source.pid
    creation = "2026-01-02T03:04:05.123456+00:00"
    waits = []

    def observe(handle, timeout):
        waits.append((handle, timeout))
        assert (handle, timeout) == (original_pid, 0)
        if diagnostic == "wait-error":
            raise RuntimeError("private-native-error-sentinel")
        return {"exited": 0, "wait-failed": 0xffffffff}.get(diagnostic, 258)

    class Hostile:
        def __str__(self):
            raise AssertionError("diagnostic stringified private value")
        __repr__ = __str__

    class GetterError(Peer):
        @property
        def creation(self):
            raise RuntimeError("private-getter-sentinel")

    def logger_error(*args):
        raise RuntimeError("private-logger-sentinel")

    def disconnected(handle):
        observations.append((service.retained_registration, service.custody,
                             source.gone, service.stop_event.is_set()))
        service.stop_event.set()

    w.pipe.DisconnectNamedPipe = disconnected

    class SourceIO:
        unresolved = False
        def __init__(self, *args):
            self.reads = 0
        def accept(self, deadline):
            pass
        def read(self, deadline):
            self.reads += 1
            if self.reads == 1:
                return {**request, "continuity": None}
            assert service.retained_registration is not None
            assert not source.gone and service.source is source
            assert not source.closed
            monkeypatch.setattr(w.event, "WaitForSingleObject", observe)
            source.creation = creation
            if diagnostic == "missing-handle":
                source.handle = None
            if diagnostic == "pid-bool":
                source.pid = True
            if diagnostic == "pid-large":
                source.pid = 1 << 32
            if diagnostic == "creation-invalid":
                source.creation = "private-path-sentinel\nprivate-token-sentinel"
            if diagnostic == "hostile-pid":
                source.pid = Hostile()
            if diagnostic == "hostile-creation":
                source.creation = Hostile()
            if diagnostic == "getter-error":
                source.__class__ = GetterError
            if diagnostic == "logger-error":
                monkeypatch.setattr(bridge._log, "warning", logger_error)
            raise bridge.ShadowUnavailable("transport-failed")
        def write(self, response, deadline):
            assert response["status"] == "registered"
            assert response["connected"] and not response["source_exited"]
        def close(self):
            pass

    monkeypatch.setattr(bridge, "_native", lambda: w)
    monkeypatch.setattr(bridge, "_self_sid", lambda _w: service.sid)
    monkeypatch.setattr(bridge, "_check_path", lambda *args, **kwargs: None)
    monkeypatch.setattr(bridge, "_lock_file", lambda *args: 92)
    monkeypatch.setattr(bridge, "_security_attributes", lambda *args, **kwargs: None)
    monkeypatch.setattr(bridge, "_atomic_private", lambda *args: None)
    monkeypatch.setattr(bridge, "_PipeIO", SourceIO)
    service._run()
    assert observations == [(None, None, False, False)]
    assert terminal_notifications == []
    assert len(natives) == 1 and natives[0].closed and not natives[0].owners
    assert not service.unresolved and not source.gone
    assert not any(record.msg.startswith("codex_retained_terminal_failure ")
                   for record in caplog.records)
    records = [record for record in caplog.records
               if record.msg.startswith("codex_retained_source_channel_closed ")]
    if diagnostic == "logger-error":
        assert records == []
    else:
        assert len(records) == 1
        line = records[0].getMessage()
        expected_pid = "unknown" if diagnostic in {"pid-bool", "pid-large", "hostile-pid", "getter-error"} else str(original_pid)
        expected_creation = "unknown" if diagnostic in {"creation-invalid", "hostile-creation", "getter-error"} else creation
        expected_state = {"exited": "exited", "wait-failed": "unknown", "wait-error": "unknown",
                          "missing-handle": "unknown", "getter-error": "unknown"}.get(diagnostic, "alive")
        assert f"source_pid={expected_pid} source_creation={expected_creation} source_state={expected_state} close_cause=unknown" in line
        assert line in capsys.readouterr().err
        assert "private-" not in line and "thread_ref" not in line and "turn_ref" not in line
    assert waits == ([] if diagnostic in {"missing-handle", "getter-error"} else [(original_pid, 0)])


@pytest.mark.parametrize("fault", ["resolved", "fenced", "source-unresolved", "native-uncertain",
                                 "drop-unresolved", "drop-stopped", "drop-uncertain",
                                 "stopped", "reset-failed", "unknown"])
def test_closed_accept_resets_only_resolved_retained_listener(retained, monkeypatch, fault):
    service, request, natives = retained
    service._process({**request, "continuity": None}, service.source, 0, float("inf"))
    source = service.source
    service.ready_deadline = float("inf")
    service.fenced = fault == "fenced"
    notifications, resets, accepts, peers = [], [], [], []
    service._on_terminal = lambda: notifications.append(True)
    original_drop = service._drop
    def drop(*args, **kwargs):
        original_drop(*args, **kwargs)
        if fault == "drop-stopped":
            service.stop_event.set()
        if fault == "drop-uncertain":
            bridge._native_uncertain = True
    monkeypatch.setattr(service, "_drop", drop)
    w = service.w
    for name in ("PIPE_ACCESS_DUPLEX", "PIPE_TYPE_MESSAGE", "PIPE_READMODE_MESSAGE", "PIPE_WAIT",
                 "PIPE_REJECT_REMOTE_CLIENTS"):
        setattr(w.pipe, name, 1)
    w.pipe.CreateNamedPipe = lambda *_: 91
    w.pipe.GetNamedPipeClientProcessId = lambda *_: (peers.append(True), 42)[1]

    def disconnect(_handle):
        resets.append((service.retained_registration, service.custody))
        if fault == "reset-failed":
            raise OSError("controlled reset failure")

    w.pipe.DisconnectNamedPipe = disconnect

    class SourceIO:
        unresolved = False
        def __init__(self, *_):
            pass
        def accept(self, _deadline):
            accepts.append(True)
            if len(accepts) == 2:
                assert source.closed and service.source is None and not service.ready_announced
                assert service.retained_registration is None and service.custody is None
                service.stop_event.set()
                return
            self.unresolved = fault == "source-unresolved"
            if fault == "native-uncertain":
                bridge._native_uncertain = True
            if fault == "drop-unresolved":
                service.custody.unresolved = True
            if fault == "stopped":
                service._explicit_stop.set()
                service.stop_event.set()
            raise bridge.ShadowUnavailable("transport-failed" if fault == "unknown" else "peer-closed")
        def close(self):
            pass

    monkeypatch.setattr(bridge, "_native_uncertain", False)
    monkeypatch.setattr(bridge, "_native", lambda: w)
    monkeypatch.setattr(bridge, "_self_sid", lambda *_: service.sid)
    monkeypatch.setattr(bridge, "_check_path", lambda *_: None)
    monkeypatch.setattr(bridge, "_lock_file", lambda *_: 92)
    monkeypatch.setattr(bridge, "_security_attributes", lambda *_: None)
    monkeypatch.setattr(bridge, "_atomic_private", lambda *_: None)
    monkeypatch.setattr(bridge, "_PipeIO", SourceIO)
    service._run()
    recovered = fault in {"resolved", "fenced"}
    assert len(accepts) == (2 if recovered else 1)
    assert len(peers) == (1 if recovered else 0)  # Never construct a peer for the failed accept.
    assert notifications == ([] if recovered or fault == "stopped" else [True])
    assert service._terminal_failure is (not recovered)
    assert service.fenced is (fault == "fenced")
    assert all(registration is None and custody is None for registration, custody in resets)
    assert len(resets) == (2 if recovered else 1 if fault == "reset-failed" else 0)
    assert service.retained_registration is None and not natives[0].owners


@pytest.mark.parametrize("failure_at", ["accept", "read"])
@pytest.mark.parametrize("broken_sink", [False, True])
def test_inherited_source_io_unresolved_invalidates_enrollment_evidence(
    client, retained, monkeypatch, caplog, failure_at, broken_sink,
):
    monkeypatch.setattr(bridge._log, "handlers", [*bridge._log.handlers, caplog.handler])
    service, request, _ = retained
    events = []
    original_warning = bridge._log.warning
    original_stop = service.stop_event.set
    original_drop = service._drop
    original_record = service._record_failure
    failures = []
    primary_error = bridge.ShadowUnavailable("transport-failed")
    primary_error.args = ("private-error-sentinel",)
    def no_unresolved_wait(*args):
        pytest.fail("unresolved diagnostic waited on peer")
    def record(error):
        failures.append(error)
        return original_record(error)
    monkeypatch.setattr(service, "_record_failure", record)
    notifications = []
    def terminal_callback():
        notifications.append((events[-1], service.stop_event.is_set(), service.unresolved))
    service._on_terminal = terminal_callback

    def warning(message, *args, **kwargs):
        if message.startswith("codex_retained_terminal_failure "):
            events.append("terminal")
            if broken_sink:
                raise OSError("private-sink-sentinel")
        return original_warning(message, *args, **kwargs)

    def stop():
        events.append("stop")
        return original_stop()

    def drop(*args, **kwargs):
        events.append("drop")
        return original_drop(*args, **kwargs)

    monkeypatch.setattr(bridge._log, "warning", warning)
    monkeypatch.setattr(service.stop_event, "set", stop)
    monkeypatch.setattr(service, "_drop", drop)
    assert service._process(request, service.source, 0, float("inf"))["status"] == "registered"
    client.app.state.codex_wake_registry.retained_service = service
    monkeypatch.setattr(bridge, "_retained", [])
    w = SimpleNamespace(
        con=SimpleNamespace(FILE_FLAG_OVERLAPPED=4),
        pipe=SimpleNamespace(
            PIPE_ACCESS_DUPLEX=1, PIPE_TYPE_MESSAGE=2, PIPE_READMODE_MESSAGE=4,
            PIPE_WAIT=8, PIPE_REJECT_REMOTE_CLIENTS=16,
            CreateNamedPipe=lambda *args: 91,
            GetNamedPipeClientProcessId=lambda handle: 42,
            GetNamedPipeServerProcessId=lambda handle: 40,
            DisconnectNamedPipe=lambda handle: None,
        ),
        event=SimpleNamespace(WaitForSingleObject=lambda *args: 258,
                              WAIT_OBJECT_0=0, WAIT_TIMEOUT=258),
    )
    class BrokenIO:
        def __init__(self, *_args):
            self.unresolved = False
            self.reads = 0
        def accept(self, _deadline):
            if failure_at == "read":
                return
            self.unresolved = True
            monkeypatch.setattr(w.event, "WaitForSingleObject", no_unresolved_wait)
            raise primary_error
        def read(self, _deadline):
            self.reads += 1
            if self.reads == 1:
                assert not any("codex_retained_source_channel_closed" in record.message for record in caplog.records)
                raise bridge.ShadowUnavailable("deadline")
            self.unresolved = True
            monkeypatch.setattr(w.event, "WaitForSingleObject", no_unresolved_wait)
            raise primary_error
        def close(self):
            pass
    monkeypatch.setattr(bridge, "_native", lambda: w)
    monkeypatch.setattr(bridge, "_self_sid", lambda _w: service.sid)
    monkeypatch.setattr(bridge, "_check_path", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(bridge, "_lock_file", lambda *_args: 92)
    monkeypatch.setattr(bridge, "_security_attributes", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(bridge, "_atomic_private", lambda *_args: None)
    monkeypatch.setattr(bridge, "_PipeIO", BrokenIO)
    service._run()
    assert failures == [primary_error] and failures[0] is primary_error
    records = [record for record in caplog.records if "codex_retained_source_channel_closed" in record.message]
    assert len(records) == (1 if failure_at == "read" else 0)
    if records:
        message, observed_at = records[0].message.split(" observed_at=")
        assert message == "codex_retained_source_channel_closed category=transport-failed unresolved=True stopping=False"
        observed_at, identity = observed_at.split(" source_pid=")
        identity, separator, diagnostics = identity.partition(" source_call=")
        assert identity == "42 source_creation=unknown source_state=unknown close_cause=unknown"
        assert separator == " source_call=" and diagnostics
        assert " service_stage=" in diagnostics and " io_settled=" in diagnostics
        assert bridge.datetime.fromisoformat(observed_at).utcoffset().total_seconds() == 0
        assert records[0].exc_info is None
        assert records[0].created > 0
    assert "private-error-sentinel" not in caplog.text
    terminal = [record for record in caplog.records
                if record.msg.startswith("codex_retained_terminal_failure ")]
    assert len(terminal) == (0 if broken_sink else 1)
    if terminal:
        timestamp, category, origin_line = terminal[0].args
        assert bridge.datetime.fromisoformat(timestamp).utcoffset().total_seconds() == 0
        assert category == "transport-failed" and terminal[0].exc_info is None
        assert type(origin_line) is int and 0 < origin_line <= 100000
    terminal_index = events.index("terminal")
    assert events[terminal_index:terminal_index + 2] == ["terminal", "stop"]
    assert events[-1] == "drop"
    assert notifications == [("drop", True, True)]
    assert service.unresolved and service.enrollment_diagnostics() is None
    for path in ("/status", "/dashboard/api/relay/summary"):
        enrollment = client.get(path).json()["relay_wake"]["native_enrollment"]
        assert enrollment["state"] == "unavailable"


@pytest.mark.parametrize("case,expected", [
    ("safe", "deadline"), ("unknown", "unexpected"), ("missing", "unexpected"),
    ("nonstring", "unexpected"), ("hostile", "unexpected"),
])
def test_retained_terminal_failure_category_is_bounded(tmp_path, monkeypatch, caplog, case, expected):
    monkeypatch.setattr(bridge._log, "handlers", [caplog.handler])
    service = bridge.RetainedService(tmp_path)

    class HostileCategory(Exception):
        @property
        def category(self):
            raise OSError("private-category-sentinel")

    error = {
        "safe": bridge.ShadowUnavailable("deadline"),
        "unknown": bridge.ShadowUnavailable("private-category-sentinel"),
        "missing": RuntimeError("private-message-sentinel"),
        "nonstring": SimpleNamespace(category=[]),
        "hostile": HostileCategory("private-message-sentinel"),
    }[case]
    before = service.enrollment_diagnostics()
    service._record_failure(error)
    records = [record for record in caplog.records
               if record.msg.startswith("codex_retained_terminal_failure ")]
    assert len(records) == 1
    timestamp, category, origin_line = records[0].args
    assert category == expected and records[0].exc_info is None
    assert origin_line == 0
    assert bridge.datetime.fromisoformat(timestamp).utcoffset().total_seconds() == 0
    assert "private" not in caplog.text
    assert not service.stop_event.is_set()
    assert service.enrollment_diagnostics() == before


def test_retained_terminal_generic_failure_records_only_module_line(tmp_path, monkeypatch, caplog):
    import inspect

    monkeypatch.setattr(bridge._log, "handlers", [caplog.handler])
    service = bridge.RetainedService(tmp_path)
    source, first_line = inspect.getsourcelines(bridge.InventoryService._run)
    expected_line = next(first_line + index for index, line in enumerate(source)
                         if line.strip() == "self.w = _native()")

    def native_failure():
        raise RuntimeError("private-native-sentinel")

    monkeypatch.setattr(bridge, "_native", native_failure)
    service._run()
    records = [record for record in caplog.records
               if record.msg.startswith("codex_retained_terminal_failure ")]
    assert len(records) == 1 and records[0].args[1:] == ("unexpected", expected_line)
    assert records[0].exc_info is None
    assert "private" not in caplog.text and bridge.__file__ not in caplog.text
    assert service.stop_event.is_set() and service.custody is None


@pytest.mark.parametrize("case", ["absent", "foreign", "hostile", "invalid", "truncated"])
def test_retained_terminal_unknown_origin_is_zero(tmp_path, monkeypatch, caplog, case):
    import inspect
    from types import TracebackType

    monkeypatch.setattr(bridge._log, "handlers", [caplog.handler])
    service = bridge.RetainedService(tmp_path)

    class UnsafeTrace(Exception):
        def __getattribute__(self, name):
            if name == "__traceback__":
                if case == "invalid":
                    return SimpleNamespace(tb_lineno=123, tb_next=None)
                raise OSError("private-trace-sentinel")
            return super().__getattribute__(name)

    error = RuntimeError("private-message-sentinel")
    if case in {"hostile", "invalid"}:
        error = UnsafeTrace("private-message-sentinel")
    elif case == "foreign":
        try:
            raise error
        except RuntimeError as caught:
            error = caught
    elif case == "truncated":
        namespace = {}
        exec(compile("def fail():\n    raise RuntimeError('private-message-sentinel')\n", bridge.__file__, "exec"), namespace)
        try:
            namespace["fail"]()
        except RuntimeError as caught:
            error = caught
            local = caught.__traceback__.tb_next
        frame = inspect.currentframe()
        tail = None
        for _ in range(33):
            tail = TracebackType(tail, frame, frame.f_lasti, frame.f_lineno)
        error.__traceback__ = TracebackType(tail, local.tb_frame, local.tb_lasti, local.tb_lineno)
    before = service.enrollment_diagnostics()
    service._record_failure(error)
    records = [record for record in caplog.records
               if record.msg.startswith("codex_retained_terminal_failure ")]
    assert len(records) == 1 and records[0].args[1:] == ("unexpected", 0)
    assert records[0].exc_info is None
    assert "private" not in caplog.text and bridge.__file__ not in caplog.text
    assert not service.stop_event.is_set() and service.enrollment_diagnostics() == before


@pytest.mark.parametrize("lines,expected", [
    ([1], 1), ([100000], 100000), ([0], 0), ([100001], 0),
    ([7] * 32, 7), ([7] * 33, 0), ([3, 5, 9], 9),
])
def test_retained_terminal_origin_bounds(tmp_path, monkeypatch, caplog, lines, expected):
    from types import TracebackType

    monkeypatch.setattr(bridge._log, "handlers", [caplog.handler])
    service = bridge.RetainedService(tmp_path)
    namespace = {}
    exec(compile("def anchor():\n    import sys\n    return sys._getframe()\n", bridge.__file__, "exec"), namespace)
    frame = namespace["anchor"]()
    trace = None
    for line in reversed(lines):
        trace = TracebackType(trace, frame, frame.f_lasti, line)
    error = RuntimeError("private-message-sentinel")
    error.__traceback__ = trace
    service._record_failure(error)
    records = [record for record in caplog.records
               if record.msg.startswith("codex_retained_terminal_failure ")]
    assert len(records) == 1 and records[0].args[1:] == ("unexpected", expected)
    assert records[0].exc_info is None
    assert "private" not in caplog.text and bridge.__file__ not in caplog.text
    assert not service.stop_event.is_set()


def test_retained_terminal_diagnostic_clock_failure_does_not_change_state(tmp_path, monkeypatch):
    service = bridge.RetainedService(tmp_path)
    before = service.enrollment_diagnostics()

    def unavailable(*_args):
        raise OSError("private-clock-sentinel")

    monkeypatch.setattr(bridge, "datetime", SimpleNamespace(now=unavailable))
    service._record_failure(RuntimeError("private-message-sentinel"))
    assert not service.stop_event.is_set()
    assert service.enrollment_diagnostics() == before


@pytest.mark.parametrize("category,expected", [("peer-gone", "peer-gone"), ("private-category-sentinel", "unavailable")])
def test_retained_maintenance_failure_logs_bounded_category_once(retained, monkeypatch, caplog, category, expected):
    monkeypatch.setattr(bridge._log, "handlers", [*bridge._log.handlers, caplog.handler])
    service, _ = register(retained)
    def fail():
        error = bridge.ShadowUnavailable(category)
        error.args = ("private-error-sentinel",)
        raise error
    monkeypatch.setattr(service, "_check_custody", fail)
    service._maintain()
    service._maintain()
    records = [record for record in caplog.records if "codex_retained_maintenance_failed" in record.message]
    assert len(records) == 1
    message, observed_at = records[0].message.split(" observed_at=")
    assert message == f"codex_retained_maintenance_failed category={expected} unresolved=False stopping=False"
    assert bridge.datetime.fromisoformat(observed_at).utcoffset().total_seconds() == 0
    assert records[0].exc_info is None and records[0].created > 0
    assert "private-error-sentinel" not in caplog.text
    assert "private-category-sentinel" not in caplog.text
    assert service.custody is None

@pytest.fixture
def http_wake(client, retained, monkeypatch, tmp_path):
    from tests.codex_wake_setup import initialize_empty_wake_registry

    storage = client.app.state.pallium_service._storage
    relay = RelayService(storage)
    registry = CodexWakeRegistry(relay_service=relay)
    initialize_empty_wake_registry(
        registry, relay, storage, expected_database=tmp_path / "test-relay.db",
        legacy=None, monkeypatch=monkeypatch,
    )
    service, desktop = register(retained)
    registry.retained_service = service
    workers = []
    original = codex_wake._schedule_reserved_codex_relay_wake
    def schedule(*args, **kwargs):
        worker = original(*args, **kwargs)
        if worker:
            workers.append(worker)
        return worker
    monkeypatch.setattr(codex_wake, "_schedule_reserved_codex_relay_wake", schedule)
    monkeypatch.setattr("app.dependencies.schedule_codex_relay_wake", codex_wake.schedule_codex_relay_wake)
    app = FastAPI()
    app.include_router(build_router(client.app.state.pallium_service, relay_storage=storage,
                                   codex_wake_registry=registry, relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event)))
    http = TestClient(app)
    from itertools import count
    from storage import sqlite_queue

    native_monotonic = time.monotonic
    native_queue_time = sqlite_queue.time
    # These registrations prepare the retained-state journey, rather than time admission.
    with monkeypatch.context() as setup_patch:
        setup_time = SimpleNamespace(**vars(native_queue_time))
        setup_time.monotonic = count(step=0.001).__next__
        setup_patch.setattr(sqlite_queue, "time", setup_time)
        assert sqlite_queue.time is not native_queue_time
        assert sqlite_queue.time.sleep is time.sleep
        for runtime, session in (("claude-code", "sender"), ("codex", TARGET)):
            assert http.post("/relay/turn", json={"runtime": runtime, "session_ref": session, **_own(runtime), **SCOPE}).status_code == 200
    assert sqlite_queue.time is native_queue_time
    assert time.monotonic is native_monotonic
    body = {"sender_runtime": "claude-code", "sender_session_ref": "sender", "recipient": f"codex:{TARGET}",
            "message_id": "retained-journey", "payload": "private-payload-東京", **SCOPE}
    def send(*, dispatch_completed=None):
        deadline = time.monotonic() + 2.0
        response = http.post("/relay/messages", json=body)
        try:
            response_body = response.json()
        except ValueError:
            response_body = None
        detail = response_body.get("detail") if isinstance(response_body, dict) else None
        if (response.status_code == 503 and isinstance(detail, dict)
                and detail.get("code") == "relay_busy" and detail.get("retryable") is True):
            try:
                delay = int(response.headers["Retry-After"])
            except (KeyError, ValueError):
                delay = -1
            remaining = deadline - time.monotonic()
            if 0 <= delay <= remaining:
                time.sleep(delay)
                if time.monotonic() < deadline:
                    response = http.post("/relay/messages", json=body)
        assert response.status_code == 200, response.text
        if dispatch_completed is not None:
            assert dispatch_completed.wait(5), "native setup dispatch did not complete"
        for worker in workers:
            worker.join(5)
            assert not worker.is_alive(), "native wake blocked hook/registry"
        return response.json()["deliveries"][0]
    yield http, relay, registry, service, desktop, send, workers
    for worker in workers:
        worker.join(5)
        assert not worker.is_alive()
    http.close()

@pytest.mark.parametrize("retained", ["archive"], indirect=True)
@pytest.mark.parametrize("log_failure", [False, True])
def test_archived_unloaded_recipient_has_no_native_submission(http_wake, monkeypatch, caplog, log_failure):
    http, _, registry, _, desktop, send, _ = http_wake
    if log_failure:
        def fail(*args, **kwargs):
            raise RuntimeError("private-log-sink-failure")
        monkeypatch.setattr(bridge._log, "warning", fail)
    else:
        monkeypatch.setattr(bridge._log, "handlers", [*bridge._log.handlers, caplog.handler])
        caplog.set_level(logging.INFO, logger=bridge._log.name)
    desktop.archive_pages = {None: {"threads": [
        {"id": TARGET, "kind": "codex", "hostId": "local"}], "nextCursor": None}}
    send()
    assert not desktop.owners
    assert not registry.reservations()
    delivery = http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"][0]
    assert delivery["state"] == "pending" and delivery["attempts"] == 0
    if not log_failure:
        record = next(record for record in caplog.records if "category=target-archived" in record.getMessage())
        assert delivery["delivery_id"] in record.getMessage()
        assert all(secret not in record.getMessage() for secret in (TARGET, "private-payload-東京", SCOPE["container_ref"]))


@pytest.mark.parametrize("retained", ["archive"], indirect=True)
@pytest.mark.parametrize("kind,host", [("codex", "remote"), ("chatgpt", "local"), ("codex", "local")])
def test_archive_membership_is_exact_and_custody_local(http_wake, kind, host):
    _, _, _, service, desktop, send, _ = http_wake
    desktop.archive_pages = {None: {"threads": [
        {"id": TARGET + "-other", "kind": "codex", "hostId": "local"},
        {"id": TARGET, "kind": kind, "hostId": host}], "nextCursor": None}}
    send()
    assert len(desktop.owners) == (0 if (kind, host) == ("codex", "local") else 1)
    assert service.custody is desktop


@pytest.mark.parametrize("retained", ["archive"], indirect=True)
@pytest.mark.parametrize("found", [False, True])
def test_archive_pagination_uses_one_deadline_and_caches_complete_absence(http_wake, found):
    _, _, _, service, desktop, send, _ = http_wake
    deadlines = []
    def page(cursor):
        def read(deadline):
            deadlines.append(deadline)
            return {"threads": [{"id": TARGET if found and cursor is None else "unrelated-東京",
                                 "kind": "codex", "hostId": "local"}],
                    "nextCursor": cursor}
        return read
    desktop.archive_pages = {None: page("first"), "first": page("second"), "second": page(None)}
    send()
    assert len(desktop.owners) == (0 if found else 1) and len(deadlines) == 3
    assert len(set(deadlines)) == 1
    assert not service._target_archived("another-session", time.monotonic() + 3)
    assert len(deadlines) == 3


@pytest.mark.parametrize("retained", ["archive"], indirect=True)
def test_partial_positive_archive_page_is_reused_but_not_a_cached_absence(http_wake):
    _, _, _, service, desktop, send, _ = http_wake
    row = {"id": TARGET, "kind": "codex", "hostId": "local"}
    desktop.archive_pages = {None: {"threads": [row], "nextCursor": "more"}}
    send()
    calls = lambda: [v for v in desktop.writes if v.get("params", {}).get("tool") == "list_archived_threads"]
    assert len(calls()) == 1 and not desktop.owners
    assert service._target_archived(TARGET, time.monotonic() + 3)
    assert len(calls()) == 1
    desktop.archive_pages["more"] = {"threads": [], "nextCursor": None}
    assert not service._target_archived("another-session", time.monotonic() + 3)
    assert len(calls()) == 3


@pytest.mark.parametrize("retained", ["archive"], indirect=True)
def test_restored_unloaded_recipient_recovers_after_archive_snapshot_expiry(http_wake, monkeypatch):
    _, _, _, service, desktop, send, _ = http_wake
    desktop.archive_pages = {None: {"threads": [
        {"id": TARGET, "kind": "codex", "hostId": "local"}], "nextCursor": None}}
    send()
    observed, ids, complete = service._archive_snapshot
    assert not desktop.owners
    desktop.archive_pages = {None: {"threads": [], "nextCursor": None}}
    # Expire observation time without changing shared native/SQLite clocks.
    monkeypatch.setattr(service, "_archive_snapshot", (observed - bridge.EXCHANGE_SECONDS, ids, complete))
    recover(http_wake)
    assert len(desktop.owners) == 1


@pytest.mark.parametrize("retained", ["archive"], indirect=True)
def test_fresh_idle_state_bypasses_cached_archived_membership(http_wake, monkeypatch):
    _, _, _, _, desktop, send, _ = http_wake
    desktop.archive_pages = {None: {"threads": [
        {"id": TARGET, "kind": "codex", "hostId": "local"}], "nextCursor": None}}
    send()
    launches = []
    monkeypatch.setattr(codex_wake, "_start_launch", lambda *args: launches.append(args) or "started")
    monkeypatch.setattr(codex_wake, "_finish_launch", lambda *args, **kw: ("accepted", "queued", "row"))
    desktop.state = "idle"
    recover(http_wake)
    assert len(launches) == 1
    assert len([v for v in desktop.writes if v.get("params", {}).get("tool") == "list_archived_threads"]) == 1


@pytest.mark.parametrize("retained", ["archive"], indirect=True)
@pytest.mark.parametrize("pages", [
    {None: {"threads": []}},
    {None: {"threads": [], "nextCursor": "same"}, "same": {"threads": [], "nextCursor": "same"}},
    {None: {"threads": [{"id": TARGET}], "nextCursor": None}},
    {None: {"threads": [], "nextCursor": 1}},
    {None: {"threads": "invalid", "nextCursor": None}},
    {None: {"threads": [{"id": TARGET, "kind": "codex", "hostId": "local"}] * 51, "nextCursor": None}},
])
def test_invalid_or_incomplete_archive_inventory_never_submits_or_caches_absence(http_wake, pages):
    http, _, _, service, desktop, send, _ = http_wake
    desktop.archive_pages = pages
    send()
    assert not desktop.owners and service._archive_snapshot is None
    assert http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"][0]["state"] == "pending"


@pytest.mark.parametrize("retained", ["archive"], indirect=True)
def test_archive_deadline_and_shutdown_preserve_existing_no_submission_fences(http_wake):
    _, _, _, service, desktop, send, _ = http_wake
    def fail(deadline):
        desktop.unresolved = True
        raise bridge.ShadowUnavailable("deadline")
    desktop.archive_pages = {None: fail}
    send()
    assert not desktop.owners and service.retained_registration is None
    assert service._archive_snapshot is None


def test_unknown_archive_capability_preserves_existing_unloaded_dispatch(http_wake):
    _, _, _, service, desktop, send, _ = http_wake
    send()
    assert service.archive_schema is None and len(desktop.owners) == 1


@pytest.mark.parametrize("retained", [
    {"type": "object", "properties": {"source": {"type": "string", "enum": ["chatgpt"]},
                                       "limit": {"type": "integer"}}},
    {"type": "object", "properties": {"source": {"type": "string"},
                                       "limit": {"type": "integer", "maximum": 49}}},
    {"type": "object", "properties": {"source": {"type": "string"},
                                       "limit": {"type": "integer", "enum": [10]}}},
    {"type": "object", "required": ["hostId"], "properties": ARCHIVE_SCHEMA["inputSchema"]["properties"]},
    {"type": "object", "properties": {"source": {"type": "string", "pattern": "^chatgpt$"},
                                       "limit": {"type": "integer"}}},
    {"type": "object", "properties": {"source": {"type": [{}]}, "limit": {"type": "integer"}}},
], indirect=True)
def test_unsupported_archive_schema_is_optional_at_registration_and_dispatch(http_wake):
    _, _, _, service, desktop, send, _ = http_wake
    assert service.archive_schema is None
    send()
    assert len(desktop.owners) == 1
    assert not any(v.get("params", {}).get("tool") == "list_archived_threads" for v in desktop.writes)


@pytest.mark.parametrize("retained", ["archive"], indirect=True)
def test_archive_lookup_failure_after_partial_page_does_not_cache_absence(http_wake):
    _, _, _, service, desktop, send, _ = http_wake
    def fail(deadline):
        raise bridge.ShadowUnavailable("native-tool-failed")
    desktop.archive_pages = {None: {"threads": [], "nextCursor": "next"}, "next": fail}
    send()
    assert not desktop.owners and service._archive_snapshot is None
    assert service.retained_registration is not None


@pytest.mark.parametrize("retained", ["archive"], indirect=True)
def test_drop_clears_archive_capability_and_evidence(http_wake):
    _, _, _, service, desktop, send, _ = http_wake
    desktop.archive_pages = {None: {"threads": [
        {"id": TARGET, "kind": "codex", "hostId": "local"}], "nextCursor": None}}
    send()
    assert service._archive_snapshot is not None
    service._drop(preserve_registration=True)
    assert service.archive_schema is None and service._archive_snapshot is None


@pytest.mark.parametrize("retained", ["archive"], indirect=True)
def test_archive_response_at_deadline_is_not_used_as_positive_evidence(http_wake, monkeypatch):
    _, _, _, service, desktop, send, _ = http_wake
    now = [100.0]
    monkeypatch.setattr(bridge, "time", SimpleNamespace(monotonic=lambda: now[0]))
    def late(deadline):
        now[0] = deadline
        return {"threads": [{"id": TARGET, "kind": "codex", "hostId": "local"}], "nextCursor": None}
    desktop.archive_pages = {None: late}
    send()
    assert not desktop.owners and service._archive_snapshot is None


@pytest.mark.parametrize("retained", [
    {"type": "object", "properties": {
        "source": {"type": "string"}, "limit": {"type": "integer"},
        **({"cursor": cursor} if cursor is not None else {}),
    }, "additionalProperties": False}
    for cursor in (
        {"type": "string", "maxLength": 3},
        {"type": "string", "enum": ["valid"]},
        None,
        {"type": "integer"},
    )
], ids=["length", "enum", "missing", "type"], indirect=True)
def test_archive_cursor_must_be_accepted_by_discovered_schema(http_wake):
    http, _, _, service, desktop, send, _ = http_wake
    assert service.archive_schema is not None
    desktop.archive_pages = {
        None: {"threads": [], "nextCursor": "too-long"},
        "too-long": {"threads": [{"id": TARGET, "kind": "codex", "hostId": "local"}],
                     "nextCursor": None},
    }
    send()
    assert not desktop.owners and service._archive_snapshot is None
    assert len([v for v in desktop.writes if v.get("params", {}).get("tool") == "list_archived_threads"]) == 1
    delivery = http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"][0]
    assert (delivery["state"], delivery["attempts"]) == ("pending", 0)


@pytest.mark.parametrize("retained", ["archive"], indirect=True)
def test_archive_maximum_page_size_accepts_unicode_membership(http_wake, monkeypatch):
    _, _, _, service, desktop, _, _ = http_wake
    target = "session-東京-שלום"
    desktop.archive_pages = {None: {"threads": [
        {"id": f"session-{n}", "kind": "codex", "hostId": "local"} for n in range(49)] + [
        {"id": target, "kind": "codex", "hostId": "local"}], "nextCursor": None}}
    assert service._target_archived(target, time.monotonic() + bridge.EXCHANGE_SECONDS)
    assert not service._target_archived("other-session", time.monotonic() + bridge.EXCHANGE_SECONDS)


@pytest.mark.parametrize("retained", ["archive"], indirect=True)
def test_archive_inventory_is_shared_by_distinct_http_deliveries(http_wake, monkeypatch):
    http, _, _, _, desktop, send, workers = http_wake
    frozen = SimpleNamespace(**vars(time))
    frozen.monotonic = lambda: 100.0
    monkeypatch.setattr(bridge, "time", frozen)
    desktop.archive_pages = {None: {"threads": [
        {"id": target, "kind": "codex", "hostId": "local"} for target in (TARGET, "other-target")],
        "nextCursor": None}}
    send()
    assert http.post("/relay/turn", json={"runtime": "codex", "session_ref": "other-target", **OWN, **SCOPE}).status_code == 200
    response = http.post("/relay/messages", json={"sender_runtime": "claude-code",
        "sender_session_ref": "sender", "recipient": "codex:other-target", "message_id": "second-archive-message",
        "payload": "private-second-payload", **SCOPE})
    assert response.status_code == 200
    for worker in workers:
        worker.join(5)
        assert not worker.is_alive()
    assert not desktop.owners
    assert len([v for v in desktop.writes if v.get("params", {}).get("tool") == "list_archived_threads"]) == 1


def recover(journey, *, hook_completed=None, until=None, now=None):
    _, relay, registry, _, _, _, workers = journey
    deadline = time.monotonic() + 5 if until is not None else None
    for _ in range(8 if until is not None else 1):
        if deadline is not None:
            assert time.monotonic() < deadline, "recovery progress exceeded wall-time bound"
        recover_expired_relay_wakes(relay, ClaudeWakeRegistry(), codex_registry=registry)
        if hook_completed is not None:
            assert hook_completed.wait(5), "recovery hook did not complete"
        for worker in workers:
            worker.join(5 if deadline is None else max(0, deadline - time.monotonic()))
            assert not worker.is_alive()
        if deadline is not None:
            assert time.monotonic() < deadline, "recovery progress exceeded wall-time bound"
        if until is None or until():
            return
        if now is not None:
            from datetime import datetime, timezone
            for fence in registry.reservations():
                if (fence.outcome in {"accepted", "uncertain"}
                        and fence.correlated_claim_attempts is None
                        and fence.retry_not_before is not None
                        and fence.retry_not_before > now[0].timestamp()):
                    state = relay.codex_wake_reservation_state(delivery_id=fence.delivery_id)
                    assert state["state"] == "pending"
                    assert state["recipient_endpoint_id"] == fence.recipient_endpoint_id
                    assert state["wake_target"] == {"runtime": "codex", "session_ref": fence.session_ref,
                                                   "container_ref": fence.container_ref}
                    now[0] = datetime.fromtimestamp(fence.retry_not_before, timezone.utc)
        time.sleep(.01)
    pytest.fail("recovery progress exceeded eight settled sweeps")


def _released_without_owner(journey, attempts, expected):
    _, relay, registry, _, desktop, _, _ = journey
    assert desktop.owners == []
    assert all(attempt["reservations"] == expected for attempt in attempts)
    successes = [attempt for attempt in attempts if "result" in attempt]
    assert len(successes) <= 1
    for attempt in attempts:
        if "error_type" in attempt:
            assert attempt["error_type"] is ImmediateTransactionBusyError
        else:
            assert attempt["result"] == expected
    for fence in expected:
        state = relay.codex_wake_reservation_state(delivery_id=fence.delivery_id)
        assert state["state"] == "pending" and state["attempts"] == 0
        assert state["recipient_endpoint_id"] == fence.recipient_endpoint_id
    current = registry.reservations()
    assert current in (expected, ())
    if current == ():
        assert len(successes) == 1
        return True
    assert successes == []
    return False


def _observe_transition_attempts(
    journey, monkeypatch, operation, *, force_refusal=False, forced_attempts=1, forced_stage=None,
):
    """Observe one journey's bounded transition; recovery stays explicit in its test."""
    assert operation in {"release", "retry", "retry_target", "begin_native_attempt"}
    relay = journey[1]
    original = relay.codex_wake_transition
    attempts = []

    def transition(actual_operation, **kwargs):
        if actual_operation != operation:
            return original(actual_operation, **kwargs)
        attempt = {"reservation": kwargs.get("reservation"),
                   "reservations": kwargs.get("reservations", ())}
        attempts.append(attempt)
        try:
            if force_refusal and len(attempts) <= forced_attempts:
                attempt["forced"] = True
                raise ImmediateTransactionBusyError(
                    "controlled transition refusal",
                    acquisition_stage=forced_stage or {"release": "setup_deadline",
                                       "retry": "late_begin", "retry_target": "late_begin",
                                       "begin_native_attempt": "retry_exhausted"}[operation],
                )
            result = original(actual_operation, **kwargs)
        except Exception as error:
            attempt["error_type"] = type(error)
            attempt["acquisition_stage"] = getattr(error, "acquisition_stage", None)
            raise
        attempt["result"] = result
        return result

    monkeypatch.setattr(relay, "codex_wake_transition", transition)
    return attempts


def _single_typed_transition_refusal(attempts):
    return (len(attempts) == 1 and "result" not in attempts[0]
            and attempts[0].get("error_type") is ImmediateTransactionBusyError)

@pytest.mark.parametrize("state", ["working", "unknown", "future", None, [], {}])
def test_pending_busy_or_unknown_releases_and_recovers(
    http_wake, state, monkeypatch, force_release_refusal=False,
):
    http, relay, registry, service, desktop, send, _ = http_wake
    release_results, release_errors, release_attempts = [], [], []
    original_transition = relay.codex_wake_transition
    original_release = registry.release_generation
    refusal_injected = False

    def transition(operation, **kwargs):
        nonlocal refusal_injected
        try:
            if operation == "release" and force_release_refusal and not refusal_injected:
                refusal_injected = True
                raise ImmediateTransactionBusyError(
                    "controlled release refusal", acquisition_stage="late_begin",
                )
            return original_transition(operation, **kwargs)
        except Exception as error:
            if operation == "release":
                release_errors.append(type(error))
            raise

    def release(reservation):
        release_attempts.append(reservation)
        result = original_release(reservation)
        release_results.append(result)
        return result

    monkeypatch.setattr(relay, "codex_wake_transition", transition)
    monkeypatch.setattr(registry, "release_generation", release)
    desktop.state = state
    delivery = send()
    assert not force_release_refusal or refusal_injected
    if not isinstance(state, (str, type(None))):
        assert service.retained_registration is None
    if release_results == [False] and release_errors and all(
        error_type is ImmediateTransactionBusyError for error_type in release_errors
    ):
        reservations = registry.reservations()
        assert len(release_attempts) == 1 and reservations == (release_attempts[0],)
        assert reservations[0].outcome == "prepared"
        assert reservations[0].delivery_id == delivery["delivery_id"]
        assert desktop.owners == []
        response = http.get("/relay/messages/retained-journey", params=SCOPE)
        assert response.status_code == 200, response.text
        pending = response.json()["deliveries"][0]
        assert pending["delivery_id"] == delivery["delivery_id"]
        assert pending["state"] == "pending" and pending["attempts"] == 0
        recover(http_wake)
    else:
        assert release_results == [True] and release_errors == []
    assert desktop.owners == [] and registry.reservations() == ()
    assert http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"][0]["state"] == "pending"
    if service.custody is None:
        request = {"version": 1, "verb": "register", "epoch": service.epoch, "sequence": 2,
                   "thread_ref": "source-α", "turn_ref": "turn-β", "endpoint": r"\\.\pipe\desktop-private"}
        assert service._process(request, service.source, 1, float("inf"))["status"] == "registered"
        desktop = service.custody
    desktop.state = "notLoaded"
    from sqlalchemy import select
    from storage.sqlite_schema import (
        RelayAliasRecord, RelayCodexWakeReservationRecord, RelayCodexWakeStateRecord,
        RelayDeliveryRecord, RelayMessageRecord, RelaySessionRecord, RelaySessionWorkRefRecord,
    )

    storage = relay._store
    workers = http_wake[6]
    attempts, acquisitions = [], []
    local = threading.local()
    begin = storage._begin_relay_immediate

    def authority():
        with storage._relay_engine.connect() as db:
            return tuple(db.execute(select(*[
                column for column in model.__table__.columns
                if column.name not in {"trace_version", "trace_truncated", "trace_pruned"}
            ]).order_by(*model.__table__.primary_key.columns)).all() for model in (
                RelayMessageRecord, RelayDeliveryRecord, RelaySessionRecord, RelayAliasRecord,
                RelaySessionWorkRefRecord, RelayCodexWakeStateRecord, RelayCodexWakeReservationRecord,
            ))

    def native_state():
        return (service.epoch, service.source, service.desktop, service.custody,
                service.retained_registration, desktop.closed, desktop.unresolved,
                tuple(desktop.writes), tuple(desktop.owners), tuple(workers))

    def observe_reserve(operation, **kwargs):
        if operation != "reserve":
            return transition(operation, **kwargs)
        attempt = {"values": dict(kwargs["values"])}
        attempts.append(attempt)
        local.reserve = True
        try:
            attempt["result"] = transition(operation, **kwargs)
            return attempt["result"]
        except BaseException as error:
            attempt["error"] = error
            raise
        finally:
            local.reserve = False

    @contextmanager
    def observe_begin():
        if not getattr(local, "reserve", False):
            with begin() as db:
                yield db
            return
        acquired = {"acquired": False}
        acquisitions.append(acquired)
        try:
            with begin() as db:
                acquired["acquired"] = True
                yield db
        except BaseException as error:
            acquired["error"] = error
            raise

    # A refused reservation can defer this functional recovery without spending a native attempt.
    before, native_before = authority(), native_state()
    assert relay.codex_wake_snapshot() == (True, ())
    with monkeypatch.context() as admission:
        admission.setattr(relay, "codex_wake_transition", observe_reserve)
        admission.setattr(storage, "_begin_relay_immediate", observe_begin)
        recover(http_wake)
        if not desktop.owners:
            assert len(attempts) == len(acquisitions) == 1
            assert "result" not in attempts[0] and acquisitions[0]["acquired"] is False
            assert type(attempts[0].get("error")) is ImmediateTransactionBusyError
            assert acquisitions[0].get("error") is attempts[0]["error"]
            assert attempts[0]["values"] == {
                "recipient_endpoint_id": delivery["recipient_endpoint_id"],
                "delivery_id": delivery["delivery_id"], "session_ref": TARGET, **SCOPE,
            }
            assert authority() == before and native_state() == native_before
            assert relay.codex_wake_snapshot() == (True, ())
            pending, = http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"]
            assert pending["delivery_id"] == delivery["delivery_id"]
            assert pending["state"] == "pending" and pending["attempts"] == 0
            with storage._relay_engine.connect() as db:
                row = db.execute(select(RelayDeliveryRecord.__table__).where(
                    RelayDeliveryRecord.id == delivery["delivery_id"],
                )).one()
            assert row.claim_token is row.claimed_at is row.lease_expires_at is None
            assert authority() == before and native_state() == native_before
            recover(http_wake)
            assert len(attempts) == len(acquisitions) == 2
        assert acquisitions[-1]["acquired"] is True and "error" not in acquisitions[-1]
        reserved = attempts[-1].get("result")
        assert reserved is not None and reserved.outcome == "prepared"
        assert attempts[-1]["values"] == {
            "recipient_endpoint_id": delivery["recipient_endpoint_id"],
            "delivery_id": delivery["delivery_id"], "session_ref": TARGET, **SCOPE,
        }
        assert reserved.generation == before[5][0].generation + 1
    assert len(desktop.owners) == 1
    assert registry.snapshot(delivery["recipient_endpoint_id"]).outcome == "uncertain"
    recover(http_wake)
    assert len(desktop.owners) == 1


def test_pending_invalid_state_release_busy_recovers_without_owner_replay(http_wake, monkeypatch):
    from itertools import count
    import time
    from storage import sqlite_queue

    relay = http_wake[1]
    original_transition = relay.codex_wake_transition
    native_queue_time, native_monotonic = sqlite_queue.time, time.monotonic
    qualified = []

    def transition(operation, **kwargs):
        if operation != "release" or qualified:
            return original_transition(operation, **kwargs)
        qualified.append(True)
        owner = threading.get_ident()
        ticks = count(step=.001).__next__
        release_time = SimpleNamespace(**vars(native_queue_time))
        release_time.monotonic = lambda: ticks() if threading.get_ident() == owner else native_monotonic()
        try:
            with monkeypatch.context() as admission:
                admission.setattr(sqlite_queue, "time", release_time)
                return original_transition(operation, **kwargs)
        finally:
            assert sqlite_queue.time is native_queue_time
            assert time.monotonic is native_monotonic

    # The helper injects its first refusal before delegation; qualify only real recovery.
    monkeypatch.setattr(relay, "codex_wake_transition", transition)
    test_pending_busy_or_unknown_releases_and_recovers(
        http_wake, [], monkeypatch, force_release_refusal=True,
    )
    assert qualified == [True] and sqlite_queue.time is native_queue_time

@pytest.mark.parametrize("body", ["{}", "bad-json", "[]", '{"schemaVersion":1,"schemaVersion":1}',
    json.dumps({"schemaVersion": True, "thread": {"id": TARGET, "kind": "codex", "hostId": "local", "status": {"type": "notLoaded"}}}),
    *[json.dumps({"schemaVersion": 1, "thread": {"id": TARGET, "kind": "codex", "hostId": "local", "status": {"type": "notLoaded"}, **change}})
      for change in ({"id": "other"}, {"kind": "chatgpt"}, {"hostId": "remote"}, {"status": "notLoaded"})]])
def test_malformed_descriptor_never_writes_owner(http_wake, body, caplog, monkeypatch):
    _, relay, registry, _, desktop, send, _ = http_wake
    release_results, release_errors = [], []
    original_transition = relay.codex_wake_transition
    original_release = registry.release_generation

    def transition(operation, **kwargs):
        try:
            return original_transition(operation, **kwargs)
        except Exception as exc:
            if operation == "release":
                release_errors.append(exc)
            raise

    def release(reservation):
        result = original_release(reservation)
        release_results.append(result)
        return result

    monkeypatch.setattr(relay, "codex_wake_transition", transition)
    monkeypatch.setattr(registry, "release_generation", release)
    desktop.body = body
    send()
    if release_results == [False] and release_errors and all(
        type(error) is ImmediateTransactionBusyError for error in release_errors
    ):
        recover(http_wake)
    assert desktop.owners == [] and registry.reservations() == ()
    assert "private-" not in caplog.text


def test_malformed_descriptor_release_busy_recovers_without_owner_replay(
    http_wake, monkeypatch, tmp_path, caplog,
):
    from sqlalchemy import event

    http, relay, registry, service, desktop, send, _ = http_wake
    storage = relay._store
    engine = storage._relay_engine
    native_errors, release_results, gate_errors = [], [], []
    release_thread = [None]
    original_release = registry.release_generation
    desktop.body = json.dumps({"schemaVersion": 1, "thread": {
        "id": TARGET, "kind": "codex", "hostId": "local", "status": "notLoaded",
    }})

    def observe_error(context):
        if threading.get_ident() != release_thread[0]:
            return
        error = context.original_exception
        statement = (context.statement or "").strip().upper()
        native_errors.append({
            "statement": statement if statement in {"BEGIN IMMEDIATE", "ROLLBACK", "COMMIT"}
            else statement.split(" ", 1)[0],
            "code": getattr(error, "sqlite_errorcode", None),
            "name": getattr(error, "sqlite_errorname", None),
            "error": str(error)[:160],
        })

    def held_release(reservation):
        if release_results:
            return original_release(reservation)
        args, kwargs = engine.dialect.create_connect_args(engine.url)
        writer = engine.dialect.dbapi.connect(*args, **kwargs)
        try:
            writer.execute("BEGIN IMMEDIATE")
            assert writer.in_transaction
            release_thread[0] = threading.get_ident()
            result = original_release(reservation)
            release_results.append(result)
            return result
        except BaseException as exc:
            gate_errors.append(exc)
            raise
        finally:
            release_thread[0] = None
            writer.rollback()
            writer.close()

    event.listen(engine, "handle_error", observe_error)
    monkeypatch.setattr(registry, "release_generation", held_release)
    try:
        delivery = send()
    finally:
        event.remove(engine, "handle_error", observe_error)
    assert gate_errors == []
    assert release_results == [False]
    assert native_errors and all(
        error["code"] == 5 and error["name"] == "SQLITE_BUSY" for error in native_errors
    ), json.dumps(native_errors)
    reservations = registry.reservations()
    assert len(reservations) == 1 and reservations[0].outcome == "prepared"
    assert reservations[0].delivery_id == delivery["delivery_id"]
    assert desktop.owners == []
    response = http.get("/relay/messages/retained-journey", params=SCOPE)
    assert response.status_code == 200, response.text
    pending = response.json()["deliveries"][0]
    assert pending["delivery_id"] == delivery["delivery_id"]
    assert pending["state"] == "pending" and pending["attempts"] == 0

    recover(http_wake)
    assert registry.reservations() == () and desktop.owners == []
    request = {"version": 1, "verb": "register", "epoch": service.epoch, "sequence": 2,
               "thread_ref": "source-α", "turn_ref": "turn-β", "endpoint": r"\\.\pipe\desktop-private"}
    assert service._process(request, service.source, 1, float("inf"))["status"] == "registered"
    valid_desktop = service.custody
    valid_desktop.body = None
    recover(http_wake)
    assert len(valid_desktop.owners) == 1
    events = []
    hook = _hook_runner(http, monkeypatch, "notLoaded", events, tmp_path)
    hook()
    assert [item[0] for item in events] == ["emit", "ack"]
    assert "private-payload-東京" in events[0][2]
    response = http.get("/relay/messages/retained-journey", params=SCOPE)
    assert response.status_code == 200, response.text
    delivered = response.json()["deliveries"][0]
    assert delivered["delivery_id"] == delivery["delivery_id"]
    assert delivered["state"] == "delivered" and delivered["attempts"] == 1
    assert len(valid_desktop.owners) == 1
    release_warnings = [record.message for record in caplog.records if record.name == "core.codex_wake"
                        and record.message.startswith("codex_wake_transition_failed operation=release error_type=ImmediateTransactionBusyError")]
    assert len(release_warnings) == 1
    stage_and_diagnostics = release_warnings[0].rpartition("acquisition_stage=")[2]
    stage, separator, diagnostics = stage_and_diagnostics.partition(" observed_relay_writer=")
    assert stage in ImmediateTransactionBusyError.ACQUISITION_STAGES
    assert separator == " observed_relay_writer="
    assert diagnostics.startswith("unknown acquisition_phase_ms=")

@pytest.mark.parametrize("fault", ["lost", "malformed", "native-error", None])
def test_write_is_fenced_across_concurrency_recovery_restart(http_wake, fault):
    http, relay, registry, service, desktop, send, _ = http_wake
    desktop.response = fault
    owner_entered, owners = threading.Event(), []

    def on_owner(_request):
        owners.append(threading.current_thread())
        owner_entered.set()

    desktop.on_owner = on_owner
    errors = []
    def run():
        try:
            send()
        except Exception as error:
            errors.append(error)
    threads = [threading.Thread(target=run) for _ in range(3)]
    try:
        for thread in threads:
            thread.start()
        assert owner_entered.wait(5), "native owner did not enter"
        owned, = owners
        owned.join(5)
        assert not owned.is_alive(), "owned native worker did not settle"
        for thread in threads:
            thread.join(3)
            assert not thread.is_alive()
    finally:
        for thread in threads:
            if thread.ident is not None:
                thread.join(5)
        assert all(not thread.is_alive() for thread in threads), "sender did not drain"
    assert errors == []
    assert len(desktop.owners) == 1
    recover(http_wake)
    assert len(desktop.owners) == 1
    restarted = CodexWakeRegistry(relay_service=relay)
    restarted.retained_service = service
    assert restarted.reservations()[0].outcome == "uncertain"
    assert codex_wake.schedule_codex_relay_wake({"recipient": f"codex:{TARGET}", "deliveries": [
        {**http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"][0],
         "recipient_session_ref": TARGET, "recipient_runtime": "codex"}]}, SCOPE,
        relay_service=relay, registry=restarted) is None
    assert len(desktop.owners) == 1
    read = next(v for v in desktop.writes if v.get("params", {}).get("tool") == "read_thread")
    assert read["params"]["arguments"] == {"threadId": TARGET, "turnLimit": 1,
        "includeOutputs": False, "maxOutputCharsPerItem": 1}
    owner = desktop.owners[0]
    assert owner["params"]["threadId"] == "source-α" and owner["params"]["turnId"] == "turn-β"
    assert set(owner["params"]["arguments"]) == {"threadId", "prompt"}

def test_http_retryable_busy_once_keeps_one_delivery_and_owner(http_wake, monkeypatch):
    http, relay, registry, _, desktop, send, _ = http_wake
    storage = relay._store
    original = storage._begin_relay_immediate
    attempts = 0

    @contextmanager
    def busy_once():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ImmediateTransactionBusyError("database is locked")
        with original() as db:
            yield db

    monkeypatch.setattr(storage, "_begin_relay_immediate", busy_once)
    delivery = send()
    recover(http_wake)  # The bare router omits production's periodic recovery sweep.

    status = http.get("/relay/messages/retained-journey", params=SCOPE)
    assert status.status_code == 200
    assert attempts >= 2
    assert len(status.json()["deliveries"]) == 1
    assert status.json()["deliveries"][0]["delivery_id"] == delivery["delivery_id"]
    assert len(desktop.owners) == 1
    reservations = registry.reservations()
    assert len(reservations) == 1 and reservations[0].outcome == "uncertain"

def test_http_retryable_busy_exhaustion_stays_closed(http_wake, monkeypatch):
    http, relay, registry, _, desktop, send, _ = http_wake
    original = relay._store._begin_relay_immediate
    attempts = 0

    @contextmanager
    def always_busy():
        nonlocal attempts
        attempts += 1
        raise ImmediateTransactionBusyError("database is locked")
        yield  # pragma: no cover

    monkeypatch.setattr(relay._store, "_begin_relay_immediate", always_busy)
    with pytest.raises(AssertionError, match="relay_busy"):
        send()

    assert attempts == 2
    monkeypatch.setattr(relay._store, "_begin_relay_immediate", original)
    assert http.get("/relay/messages/retained-journey", params=SCOPE).status_code == 404
    assert desktop.owners == [] and registry.reservations() == ()

def test_http_nonbusy_error_is_not_retried(http_wake, monkeypatch):
    http, relay, registry, _, desktop, send, _ = http_wake
    attempts = 0

    @contextmanager
    def invalid_request():
        nonlocal attempts
        attempts += 1
        raise ValueError("invalid request")
        yield  # pragma: no cover

    monkeypatch.setattr(relay._store, "_begin_relay_immediate", invalid_request)
    with pytest.raises(AssertionError, match="422"):
        send()

    assert attempts == 1
    assert desktop.owners == [] and registry.reservations() == ()

@pytest.mark.parametrize("body, retry_after", [
    (b"not-json", "1"),
    (b'{"detail":"malformed"}', "1"),
    (b'{"detail":{"code":"other","retryable":true}}', "1"),
    (b'{"detail":{"code":"relay_busy","retryable":false}}', "1"),
    (b'{"detail":{"code":"relay_busy","retryable":true}}', "3"),
])
def test_http_send_rejects_malformed_or_out_of_budget_busy(http_wake, monkeypatch, body, retry_after):
    _, _, registry, _, desktop, send, _ = http_wake
    requests = []

    def post(*args, **kwargs):
        requests.append(kwargs["json"])
        return httpx.Response(503, headers={"Retry-After": retry_after}, content=body)

    monkeypatch.setattr(http_wake[0], "post", post)
    with pytest.raises(AssertionError, match="503"):
        send()

    assert len(requests) == 1
    assert desktop.owners == [] and registry.reservations() == ()

def test_failed_spend_has_zero_owner_calls(http_wake, monkeypatch, force_refusal=False):
    http, _, registry, _, desktop, send, workers = http_wake
    attempts = _observe_transition_attempts(
        http_wake, monkeypatch, "release", force_refusal=force_refusal,
    )
    monkeypatch.setattr(registry, "begin_native_attempt", lambda *a: None)
    delivery = send()
    assert all(not worker.is_alive() for worker in workers)
    assert len(attempts) == 1
    assert not force_refusal or attempts[0].get("forced") is True
    expected = attempts[0]["reservations"]
    assert len(expected) == 1
    assert expected[0].delivery_id == delivery["delivery_id"]
    assert expected[0].recipient_endpoint_id == delivery["recipient_endpoint_id"]
    assert expected[0].session_ref == TARGET and expected[0].container_ref == SCOPE["container_ref"]
    assert expected[0].generation > 0 and expected[0].outcome == "prepared"
    assert expected[0].correlated_claim_attempts is None and expected[0].retry_not_before is None
    assert desktop.owners == []
    if _single_typed_transition_refusal(attempts):
        assert registry.reservations() == expected
        response = http.get("/relay/messages/retained-journey", params=SCOPE)
        assert response.status_code == 200, response.text
        pending = response.json()["deliveries"][0]
        assert pending["delivery_id"] == delivery["delivery_id"]
        assert pending["state"] == "pending" and pending["attempts"] == 0
        recover(http_wake, until=lambda: _released_without_owner(http_wake, attempts, expected))
        assert len(attempts) >= 2 and attempts[-1].get("result") == expected
    else:
        assert "error_type" not in attempts[0] and attempts[0].get("result") == expected
    assert all(not worker.is_alive() for worker in workers)
    assert desktop.owners == [] and registry.reservations() == ()
    response = http.get("/relay/messages/retained-journey", params=SCOPE)
    assert response.status_code == 200, response.text
    pending = response.json()["deliveries"][0]
    assert pending["delivery_id"] == delivery["delivery_id"]
    assert pending["state"] == "pending" and pending["attempts"] == 0


def test_failed_spend_release_refusal_recovers_without_owner(http_wake, monkeypatch):
    test_failed_spend_has_zero_owner_calls(http_wake, monkeypatch, force_refusal=True)

def test_owner_response_allows_hook_claim_ack_before_return(http_wake):
    http, _, registry, _, desktop, send, _ = http_wake
    received, errors = [], []
    callbacks, owner_errors, observations = [], [], []
    def on_owner(request):
        def hook():
            try:
                observations.append(("hook-start",))
                delivery_id = request["params"]["arguments"]["prompt"].split()[4].rstrip(".")
                response = http.post("/relay/turn", json={"runtime": "codex", "session_ref": TARGET, **OWN,
                    "wake_delivery_id": delivery_id, **SCOPE})
                observations.append(("claim-status", response.status_code))
                assert response.status_code == 200
                claimed = response.json()["deliveries"][0]
                received.append(claimed["payload"])
                response = http.post("/relay/deliveries/ack", json={"delivery_id": delivery_id,
                    "claim_token": claimed["claim_token"], **SCOPE})
                observations.append(("ack-status", response.status_code))
                assert response.status_code == 200
            except Exception as error:
                observations.append(("hook-error", type(error).__name__))
                errors.append(error)
            finally:
                observations.append(("hook-finished",))
        callback = threading.Thread(target=hook)
        callbacks.append(callback)
        try:
            callback.start()
            callback.join(1)
            completed_in_time = not callback.is_alive()
            observations.append(("one-second-completion", completed_in_time))
            assert completed_in_time, "registry lock held across native response"
        except Exception as error:
            observations.append(("owner-error", type(error).__name__))
            owner_errors.append(error)
            raise
    desktop.on_owner = on_owner
    try:
        send()
        observations.append(("send-returned",))
        if owner_errors:
            owner_errors[0].add_note(f"callback observations: {observations!r}")
            raise owner_errors[0]
        assert errors == [] and received == ["private-payload-東京"], observations
        assert http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"][0]["state"] == "delivered"
        assert registry.reservations() == ()
    finally:
        primary_error = sys.exc_info()[1]
        for callback in callbacks:
            if callback.ident is not None:
                callback.join(5)
                if callback.is_alive():
                    detail = f"test hook callback did not drain; observations: {observations!r}"
                    if primary_error is not None:
                        primary_error.add_note(detail)
                    else:
                        raise AssertionError(detail)

@pytest.mark.parametrize("loss", ["source", "desktop", "channel", "epoch", "unresolved"])
def test_connection_loss_defers_without_owner(
    http_wake, loss, monkeypatch, force_refusal=False, forced_attempts=1,
):
    http, _, registry, service, desktop, send, _ = http_wake
    attempts = _observe_transition_attempts(
        http_wake, monkeypatch, "release", force_refusal=force_refusal, forced_attempts=forced_attempts,
    )
    if loss == "source":
        service.source.gone = True
    elif loss == "desktop":
        service.desktop.gone = True
    elif loss == "channel":
        service._drop()
    elif loss == "epoch":
        registry.retained_service = bridge.RetainedService(Path("new-epoch"))
    else:
        desktop.unresolved = True
    delivery = send()
    assert not force_refusal or attempts[0].get("forced") is True
    if _single_typed_transition_refusal(attempts):
        expected = attempts[0]["reservations"]
        assert len(expected) == 1 and registry.reservations() == expected
        assert expected[0].outcome == "prepared"
        assert expected[0].delivery_id == delivery["delivery_id"]
        assert expected[0].container_ref == SCOPE["container_ref"]
        assert expected[0].retry_not_before is None and desktop.owners == []
        response = http.get("/relay/messages/retained-journey", params=SCOPE)
        assert response.status_code == 200, response.text
        pending = response.json()["deliveries"][0]
        assert pending["delivery_id"] == delivery["delivery_id"]
        assert pending["state"] == "pending" and pending["attempts"] == 0
        recover(http_wake, until=lambda: _released_without_owner(http_wake, attempts, expected))
    else:
        assert len(attempts) == 1 and "error_type" not in attempts[0]
        assert len(attempts[0]["reservations"]) == 1
        assert attempts[0].get("result") == attempts[0]["reservations"]
    assert desktop.owners == [] and registry.reservations() == ()


def test_connection_loss_release_refusal_recovers_without_owner(http_wake, monkeypatch):
    test_connection_loss_defers_without_owner(
        http_wake, "unresolved", monkeypatch, force_refusal=True,
    )


def test_connection_loss_repeated_release_refusals_recover_without_owner(http_wake, monkeypatch):
    test_connection_loss_defers_without_owner(
        http_wake, "unresolved", monkeypatch, force_refusal=True, forced_attempts=2,
    )

@pytest.mark.parametrize("change", [{"epoch": "wrong"}, {"sequence": True}, {"thread_ref": ""},
    {"turn_ref": "x" * 256}, {"endpoint": "not-a-pipe"}, {"extra": "data"}])
def test_registration_invalid_context_never_opens_desktop(retained, change):
    service, request, natives = retained
    with pytest.raises(bridge.ShadowUnavailable):
        service._process({**request, **change}, service.source, 0, float("inf"))
    assert natives == []

@pytest.mark.parametrize("image", ["Codex.exe", "ChatGPT.exe"])
def test_registration_rejects_unrelated_same_user_desktop_and_closes(retained, monkeypatch, image):
    service, request, natives = retained
    monkeypatch.setattr(bridge, "_process_image", lambda *args: (str(Path("C:/Apps") / image), "1.2.3.4"))
    monkeypatch.setattr(bridge, "_parent_pids", lambda: {42: 41, 41: 39})
    with pytest.raises(bridge.ShadowUnavailable):
        service._process(request, service.source, 0, float("inf"))
    assert natives[0].closed and service.custody is None and service.ancestors == []
    assert natives[0].owners == []

@pytest.mark.asyncio
@pytest.mark.parametrize("metadata", [{"threadId": "runtime-α", "turnId": "turn-β"}, None,
    {"threadId": "runtime-α", "turnId": "turn-β", "x-codex-turn-metadata": {"session_id": "other"}}])
@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("worker_present", [False, True])
async def test_ordinary_mcp_relay_captures_context_without_new_tool(monkeypatch, metadata, failed, worker_present, capsys):
    calls = []
    class Worker:
        async def register(self, caller):
            calls.append(caller)
            if failed:
                raise RuntimeError("private-capability-sentinel")
            return {"status": "registered", "reason": "ok", "endpoint": "private-capability-sentinel"}
    @asynccontextmanager
    async def lifespan(server):
        yield {"codex_retained": Worker()} if worker_present else {}
    class Client:
        def __init__(self, ctx):
            pass
        async def relay_status(self, *args, **kwargs):
            return {"message_id": "message", "payload": "", "deliveries": [], "payload_offset": 0,
                    "next_offset": None, "payload_total_chars": 0, "content_truncated": False}
    monkeypatch.setenv("PALLIUM_AGENT_REF", "codex")
    monkeypatch.setenv("PALLIUM_BASE_URL", "http://localhost:19836")
    monkeypatch.setenv("PALLIUM_CONTAINER_REF", SCOPE["container_ref"])
    monkeypatch.setattr(mcp_server, "PalliumMcpClient", Client)
    server = mcp_server.create_server(lifespan=lifespan, codex_retained=True)
    assert [t.model_dump() for t in await server.list_tools()] == [t.model_dump() for t in await mcp_server.create_server().list_tools()]
    async def call(session):
        result = await session.call_tool("pallium_relay_status", {"message_id": "message"}, meta=metadata)
        assert not result.isError, result
    await _serve_protocol(server, call)
    valid = bool(metadata) and "x-codex-turn-metadata" not in metadata
    assert calls == ([{"thread_ref": "runtime-α", "turn_ref": "turn-β"}] if valid and worker_present else [])
    diagnostic = capsys.readouterr().err
    expected = ("retained-register-exception" if metadata is None else
                "retained-caller-absent" if not valid else
                "retained-worker-absent" if not worker_present else
                "retained-register-exception" if failed else "retained-register-registered-ok")
    assert expected in diagnostic
    assert all(secret not in diagnostic for secret in ("private-capability-sentinel", "runtime-α", "turn-β", "message"))

def test_default_setup_and_http_transport_isolation(monkeypatch):
    assert "PALLIUM_CODEX_AUTOMATIC_WAKE" not in setup_codex._mcp_env_toml(19836)
    monkeypatch.setenv("PALLIUM_AGENT_REF", "codex")
    monkeypatch.setenv("CODEX_APP_TOOLS_PIPE_PATH", "private")
    assert not mcp_server._codex_retained_enabled("streamable-http")
    assert not mcp_server._codex_retained_enabled("sse")



def _hook_runner(http, monkeypatch, state, events, tmp_path, *, allow_preclaim_refusal=False):
    script = "user_prompt_submit" if state == "idle" else "session_start"
    # Restore the previous alias (including absence) for existing hook state isolation.
    monkeypatch.setitem(sys.modules, "codex_common", sys.modules.get("codex_common"))
    hook = _load("retained_" + script, "integrations/codex/hooks/" + script + ".py")
    monkeypatch.setattr(hook._common, "SESSIONS_DIR", tmp_path / "hook-sessions")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *a: "actor")
    if state == "idle":
        monkeypatch.setattr(hook, "resolve_container_ref", lambda *a: SCOPE["container_ref"])
        monkeypatch.setattr(hook, "discover_work_refs", lambda *a: hook._common.WorkRefDiscovery())
        monkeypatch.setattr(hook, "record_codex_hook_execution", lambda **k: None)
        monkeypatch.setattr(hook, "record_codex_wake_event", lambda **k: None)
    else:
        monkeypatch.setattr(hook, "derive_container_ref", lambda *a: SCOPE["container_ref"])
        monkeypatch.setattr(hook, "pin_container", lambda *a, **k: None)
        monkeypatch.setattr(hook, "_fetch_retrieval_fallback", lambda *a: [])
    refusals = []
    def relay(method, path, body, **kwargs):
        response = http.request(method, path, json=body)
        if allow_preclaim_refusal and response.status_code == 503:
            assert path == "/relay/turn"
            assert response.json() == {"detail": {"code": "relay_busy", "retryable": True}}
            assert response.json()["detail"]["retryable"] is True
            assert response.headers["Retry-After"] == "1"
            refusals.append((method, path, dict(body)))
            return None  # One native hook request failed before claim; recovery is separate.
        assert response.status_code == 200, response.text
        return response.json()
    monkeypatch.setattr(hook, "relay_request", relay)
    original_emit = hook.emit_context
    def emit(text, event):
        original_emit(text, event)
        events.append(("emit", event, text))
    monkeypatch.setattr(hook, "emit_context", emit)
    ack_responses = []
    def ack(deliveries, *, container_ref):
        assert events and events[-1][0] == "emit"
        for delivery in deliveries:
            try:
                response = http.post("/relay/deliveries/ack", json={"delivery_id": delivery["delivery_id"],
                    "claim_token": delivery["claim_token"], "container_ref": container_ref})
            except Exception as error:
                ack_responses.append({"error_class": type(error).__name__[:64]})
                del ack_responses[:-4]
                raise
            ack_responses.append({"status": response.status_code})
            del ack_responses[:-4]
            assert response.status_code == 200
        events.append(("ack",))
        return deliveries
    monkeypatch.setattr(hook, "acknowledge_relay", ack)
    def run(prompt="natural resume"):
        monkeypatch.setattr(hook, "read_hook_input", lambda: {
            "cwd": ".", "session_id": TARGET, "source": "resume", "prompt": prompt})
        with pytest.raises(SystemExit) as exited:
            hook.main()
        assert exited.value.code == 0
    run.refusals = refusals
    run.ack_responses = ack_responses
    return run


@pytest.mark.parametrize("allow_refusal", [False, True])
def test_hook_runner_preclaim_refusal_requires_explicit_opt_in(
    http_wake, monkeypatch, tmp_path, allow_refusal,
):
    http, relay, _, _, desktop, send, _ = http_wake
    first = send()
    events, requests = [], []
    if allow_refusal:
        run = _hook_runner(http, monkeypatch, "notLoaded", events, tmp_path,
                           allow_preclaim_refusal=True)
    else:
        run = _hook_runner(http, monkeypatch, "notLoaded", events, tmp_path)
    hook = sys.modules["relay_test_retained_session_start"]
    body = {"runtime": "codex", "session_ref": TARGET, **OWN, **SCOPE}
    before = http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"]
    owners = tuple(desktop.owners)

    def refuse(**kwargs):
        requests.append(kwargs)
        raise ImmediateTransactionBusyError("controlled hook refusal", acquisition_stage="setup_deadline")

    with monkeypatch.context() as fault:
        fault.setattr(relay._store, "relay_turn", refuse)
        if allow_refusal:
            assert hook.relay_request("POST", "/relay/turn", body) is None
        else:
            with pytest.raises(AssertionError, match="relay_busy"):
                hook.relay_request("POST", "/relay/turn", body)
    assert len(requests) == 1 and events == []
    assert len(run.refusals) == int(allow_refusal)
    assert http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"] == before
    assert tuple(desktop.owners) == owners
    run()
    assert [event[0] for event in events] == ["emit", "ack"]
    result, = http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"]
    assert (result["delivery_id"], result["state"], result["attempts"]) == (first["delivery_id"], "delivered", 1)


@pytest.mark.parametrize("state,event,explicit_cli", [
    ("idle", "UserPromptSubmit", False), ("idle", "UserPromptSubmit", True),
    ("notLoaded", "SessionStart", False),
])
def test_selected_transport_actual_hook_emits_then_acks(http_wake, monkeypatch, capsys, state, event, explicit_cli, tmp_path):
    http, _, registry, _, desktop, send, _ = http_wake
    desktop.state = state
    events, queues = [], []
    hook = _hook_runner(http, monkeypatch, state, events, tmp_path)
    if explicit_cli:
        from app.config import AppConfig
        executable = tmp_path / "native-cli.exe"
        executable.touch()
        monkeypatch.setenv("PALLIUM_CONFIG_FILE", str(tmp_path / "absent.toml"))
        monkeypatch.setenv("PALLIUM_ENV_FILE", str(tmp_path / "absent.env"))
        monkeypatch.setenv("PALLIUM_CODEX_WAKE_TRANSPORT", "auto")
        monkeypatch.setenv("CODEX_CLI_PATH", str(executable))
        config = AppConfig.from_env()
        assert config.codex_wake_transport == "auto" and config.codex_cli_path == str(executable)
        registry.queue_executable = config.codex_cli_path
    if state == "idle":
        class Process:
            returncode = 0
            def communicate(self, **kwargs):
                hook(queues[-1][1])
                return None, ""
        def launch(session, prompt, **kwargs):
            assert kwargs == ({"executable": registry.queue_executable} if explicit_cli else {})
            queues.append((session, prompt))
            return Process(), None
        monkeypatch.setattr(codex_wake, "_start_launch", launch)
    else:
        desktop.on_owner = lambda request: hook(request["params"]["arguments"]["prompt"])
    send()
    # The bare router fixture omits the production periodic recovery sweep.
    recover(http_wake)
    assert [e[0] for e in events] == ["emit", "ack"]
    output = json.loads(capsys.readouterr().out)
    assert output["hookSpecificOutput"]["hookEventName"] == event
    assert "private-payload-東京" in output["hookSpecificOutput"]["additionalContext"]
    assert len(queues) == (state == "idle") and len(desktop.owners) == (state == "notLoaded")
    assert http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"][0]["state"] == "delivered"
    assert registry.reservations() == ()
    send()
    assert len(events) == 2


@pytest.mark.parametrize("state", ["idle", "notLoaded"])
def test_each_native_wake_reaches_a_session_that_works_in_another_project(http_wake, monkeypatch, state, tmp_path):
    http, _, registry, _, desktop, _, workers = http_wake
    desktop.state = state
    events, queues = [], []
    hook = _hook_runner(http, monkeypatch, state, events, tmp_path)
    module = sys.modules["relay_test_retained_" + ("user_prompt_submit" if state == "idle" else "session_start")]
    monkeypatch.setattr(module, "resolve_container_ref" if state == "idle" else "derive_container_ref",
                        lambda *_: "git:example.test/another-project")
    if state == "idle":
        class Process:
            returncode = 0

            def communicate(self, **kwargs):
                hook(queues[-1])
                return None, ""

        monkeypatch.setattr(codex_wake, "_start_launch", lambda _, prompt, **__: queues.append(prompt) or (Process(), None))
    else:
        desktop.on_owner = lambda request: hook(request["params"]["arguments"]["prompt"])
    for number in (1, 2):
        sent = http.post("/relay/messages", json={
            "sender_runtime": "claude-code", "sender_session_ref": "sender", "recipient": f"codex:{TARGET}",
            "message_id": f"wake-{number}", "payload": f"payload-{number}", **SCOPE})
        assert sent.status_code == 200, sent.text
        for worker in workers:
            worker.join(5)
        recover(http_wake)
        assert [event[0] for event in events] == ["emit", "ack"] * number
        assert events[-2][2].count(f"payload-{number}") == 1
        assert len(queues if state == "idle" else desktop.owners) == number
        delivery, = http.get(f"/relay/messages/wake-{number}", params=SCOPE).json()["deliveries"]
        assert (delivery["state"], delivery["attempts"]) == ("delivered", 1)
    assert registry.reservations() == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["none", "release-twice", "claim-once"])
async def test_production_lifespan_automatically_recovers_spent_retained_wake(
    retained, monkeypatch, tmp_path, test_db_url, capsys, fault,
    *, release_after_sweep=False,
):
    from datetime import datetime, timedelta, timezone

    from app import main
    from app.config import AppConfig
    from storage import sqlite_queue
    import storage.sqlite_relay as sqlite_relay
    from tests.codex_wake_setup import initialize_empty_wake_registry
    from tests.test_health import _no_vector_config, _prebuilt_production_inner

    service, desktop = register(retained)
    config = _no_vector_config(test_db_url)
    monkeypatch.setenv("PALLIUM_HOME", str(tmp_path / "production-home"))
    monkeypatch.setenv("WEB_CONCURRENCY", "1")
    monkeypatch.setattr(AppConfig, "from_env", staticmethod(lambda: config))
    monkeypatch.setattr(bridge, "start_shadow_service", lambda *_a, **_k: None)
    monkeypatch.setattr(bridge, "start_inventory_service", lambda *_a, **_k: None)
    monkeypatch.setattr(bridge, "start_retained_service", lambda **_k: service)
    native_queue_time, native_monotonic = sqlite_queue.time, time.monotonic
    now = [datetime.now(timezone.utc)]

    def controlled_now(value=None):
        current = value or now[0]
        return current if current.tzinfo is not None else current.replace(tzinfo=timezone.utc)

    monkeypatch.setattr(sqlite_relay, "_now", controlled_now)
    reconcilers, callbacks, recovery_threads, workers, recovered_fences, events, closed = [], [], [], [], [], [], []
    emitted, recovery_completed = threading.Event(), threading.Event()
    proof_ready, release_faults_cleared, released = (threading.Event() for _ in range(3))
    release_waiting, sweep_returned, release_committed = (threading.Event() for _ in range(3))
    twice_refused, claim_failed, early_sweep = (threading.Event() for _ in range(3))
    release_attempts, claim_refusals, failed_at_sweep = [], [], []
    original_desktop = desktop
    recover = main.recover_expired_relay_wakes
    schedule = codex_wake._schedule_reserved_codex_relay_wake

    def observe_recovery(*args, **kwargs):
        if not proof_ready.is_set():
            return
        if fault == "release-twice" and (
            released.is_set()
            or len(release_attempts) >= 2 and not release_faults_cleared.is_set()
        ):
            return
        recovery_threads.append(threading.get_ident())
        try:
            return recover(*args, **kwargs)
        finally:
            if claim_failed.is_set() and len(recovery_threads) > failed_at_sweep[0]:
                early_sweep.set()
            if emitted.is_set():
                recovery_completed.set()

    def start_reconciler(registry, relay, *, claim_recovery=None, trace_callback=None):
        if release_after_sweep:
            original_recovery = claim_recovery

            def claim_recovery():
                result = original_recovery()
                if release_waiting.is_set():
                    sweep_returned.set()
                return result

        callbacks.append(claim_recovery)
        reconciler = claude_wake.ClaudeWakeReconciler(
            registry, relay, claim_recovery=claim_recovery, trace_callback=trace_callback,
            interval_seconds=.01, claim_interval_seconds=.01,
        )
        reconcilers.append(reconciler)
        reconciler.start()
        return reconciler

    def observe_schedule(*args, **kwargs):
        worker = schedule(*args, **kwargs)
        if worker is not None:
            workers.append(worker)
        return worker

    monkeypatch.setattr(main, "recover_expired_relay_wakes", observe_recovery)
    monkeypatch.setattr(main, "start_claude_wake_reconciler", start_reconciler)
    monkeypatch.setattr(codex_wake, "_schedule_reserved_codex_relay_wake", observe_schedule)
    async with _prebuilt_production_inner(monkeypatch, lambda: main.create_app(config)) as inner:
        storage = inner.state.pallium_service._storage
        registry = inner.state.codex_wake_registry
        initialize_empty_wake_registry(
            registry, registry._relay, storage,
            expected_database=tmp_path / "test-relay.db", legacy=registry._path, monkeypatch=monkeypatch,
        )
        close_storage = storage.close
        transition, turn = registry._relay.codex_wake_transition, storage.relay_turn

        def observed_transition(operation, **kwargs):
            if fault != "release-twice" or operation != "release":
                return transition(operation, **kwargs)
            expected = kwargs["reservations"]
            release_attempts.append(expected)
            if len(release_attempts) <= 2:
                if len(release_attempts) == 2:
                    twice_refused.set()
                raise ImmediateTransactionBusyError(
                    "controlled release refusal", acquisition_stage="setup_deadline",
                )
            result = transition(operation, **kwargs)
            if result:
                assert result == expected
                released.set()
            return result

        def observed_turn(**kwargs):
            if fault == "claim-once" and proof_ready.is_set() and not claim_refusals:
                assert kwargs["runtime"] == "codex" and kwargs["session_ref"] == TARGET
                claim_refusals.append(dict(kwargs))
                raise ImmediateTransactionBusyError(
                    "controlled preclaim refusal", acquisition_stage="setup_deadline",
                )
            return turn(**kwargs)

        monkeypatch.setattr(registry._relay, "codex_wake_transition", observed_transition)
        monkeypatch.setattr(storage, "relay_turn", observed_turn)

        if release_after_sweep:
            assert fault == "release-twice"
            release_generation = registry.release_generation

            def release_after_callback(reservation):
                if len(release_attempts) == 2:
                    release_waiting.set()
                    assert sweep_returned.wait(5), "Recovery callback did not return before release"
                    result = release_generation(reservation)
                    assert result
                    initialized, reservations = registry._relay.codex_wake_snapshot()
                    assert initialized and reservation not in reservations
                    release_committed.set()
                    return result
                return release_generation(reservation)

            monkeypatch.setattr(registry, "release_generation", release_after_callback)

        def close():
            close_storage()
            closed.append(True)

        monkeypatch.setattr(storage, "close", close)
        try:
            with TestClient(main.app()) as http:
                startup_deadline = time.monotonic() + 5
                while http.get("/health").json().get("initialized") is not True:
                    assert time.monotonic() < startup_deadline, "Production lifespan did not become initialized"
                    time.sleep(.01)
                assert inner.state._claude_wake_reconciler is reconcilers[0]
                assert registry.retained_service is service
                for runtime, session in (("claude-code", "sender"), ("codex", TARGET)):
                    response = http.post("/relay/turn", json={"runtime": runtime, "session_ref": session, **_own(runtime), **SCOPE})
                    assert response.status_code == 200, response.text
                if fault == "release-twice":
                    desktop.unresolved = True
                sent = http.post("/relay/messages", json={
                    "sender_runtime": "claude-code", "sender_session_ref": "sender",
                    "recipient": f"codex:{TARGET}", "message_id": "production-recovery",
                    "payload": "autonomous payload — 東京", **SCOPE,
                })
                assert sent.status_code == 200, sent.text
                for worker in workers:
                    worker.join(5)
                assert all(not worker.is_alive() for worker in workers)
                first, = sent.json()["deliveries"]
                fence = registry.snapshot(first["recipient_endpoint_id"])
                assert fence is not None
                assert fence.outcome == ("prepared" if fault == "release-twice" else "uncertain")
                assert fence.correlated_claim_attempts is None
                assert (fence.retry_not_before is None) == (fault == "release-twice")
                if fault != "release-twice":
                    assert fence.retry_not_before > now[0].timestamp()
                state = http.get("/relay/messages/production-recovery", params=SCOPE).json()["deliveries"][0]
                assert (state["state"], state["attempts"]) == ("pending", 0)
                assert len(desktop.owners) == (0 if fault == "release-twice" else 1)
                # A lost backlog notification is a fixture prerequisite; recovery must find stored work.
                from app import dependencies
                with monkeypatch.context() as setup:
                    setup.setattr(dependencies, "dispatch_relay_wake", lambda *a, **k: None)
                    backlog = http.post("/relay/messages", json={
                        "sender_runtime": "claude-code", "sender_session_ref": "sender",
                        "recipient": f"codex:{TARGET}", "message_id": "production-backlog",
                        "payload": "backlog payload — 東京", **SCOPE,
                    })
                assert backlog.status_code == 200, backlog.text
                second, = backlog.json()["deliveries"]
                hook = _hook_runner(http, monkeypatch, "notLoaded", events, tmp_path,
                                    allow_preclaim_refusal=fault == "claim-once")

                def owner(request):
                    recovered_fences.append(registry.snapshot(first["recipient_endpoint_id"]))
                    hook(request["params"]["arguments"]["prompt"])
                    if fault == "claim-once" and not any(event[0] == "ack" for event in events):
                        assert len(claim_refusals) == 1
                        failed_at_sweep.append(len(recovery_threads))
                        claim_failed.set()
                    else:
                        emitted.set()

                desktop.on_owner = owner
                previous_writes = len(desktop.writes)
                assert registry.snapshot(first["recipient_endpoint_id"]) == fence
                if fault == "release-twice":
                    proof_ready.set()
                    assert twice_refused.wait(5), "Periodic recovery did not revisit refused release"
                    assert release_attempts == [(fence,), (fence,)]
                    assert registry.snapshot(first["recipient_endpoint_id"]) == fence
                    assert desktop.owners == [] and service.retained_registration is None
                    assert http.get("/relay/messages/production-recovery", params=SCOPE).json()["deliveries"][0] == state
                    release_faults_cleared.set()
                    if release_after_sweep:
                        assert release_committed.wait(5), "Late native release did not commit"
                        initialized, reservations = registry._relay.codex_wake_snapshot()
                        assert initialized and fence not in reservations
                    # The wake worker can release after its recovery callback has returned.
                    assert released.wait(5), "Periodic release did not settle after refusal cleared"
                    for worker in workers:
                        worker.join(5)
                    assert release_attempts.count((fence,)) == 3
                    current = registry.snapshot(first["recipient_endpoint_id"])
                    if current is not None:
                        assert current.generation > fence.generation and current.outcome == "prepared"
                        assert current.delivery_id in {first["delivery_id"], second["delivery_id"]}
                        assert (current.recipient_endpoint_id, current.container_ref) == (
                            fence.recipient_endpoint_id, fence.container_ref,
                        )
                    assert original_desktop.owners == [] and service.retained_registration is None
                    # An unresolved channel grants no new wake. A natural hook is the explicit prerequisite.
                    hook()
                    emitted.set()
                else:
                    now[0] = datetime.fromtimestamp(fence.retry_not_before, timezone.utc) + timedelta(seconds=1)
                    proof_ready.set()
                if fault == "claim-once":
                    assert claim_failed.wait(5), "Expected real hook preclaim503 was not observed"
                    for worker in workers:
                        worker.join(5)
                    current = registry.snapshot(first["recipient_endpoint_id"])
                    assert current.outcome == "uncertain" and current.generation > fence.generation
                    assert current.correlated_claim_attempts is None
                    assert current.retry_not_before > now[0].timestamp()
                    assert current.delivery_id == first["delivery_id"] and current.container_ref == SCOPE["container_ref"]
                    scope_events = tuple(events)
                    assert len(desktop.owners) == 2 and len(scope_events) == 1
                    assert scope_events[0][0] == "emit" and "[Pallium Relay" not in scope_events[0][2]
                    assert first["delivery_id"] not in scope_events[0][2]
                    assert second["delivery_id"] not in scope_events[0][2]
                    assert early_sweep.wait(5), "No actual production sweep ran before cooldown"
                    assert registry.snapshot(first["recipient_endpoint_id"]) == current
                    assert len(desktop.owners) == 2 and tuple(events) == scope_events
                    for message_id in ("production-recovery", "production-backlog"):
                        pending = http.get(f"/relay/messages/{message_id}", params=SCOPE).json()["deliveries"][0]
                        assert (pending["state"], pending["attempts"]) == ("pending", 0)
                    now[0] = datetime.fromtimestamp(current.retry_not_before, timezone.utc) + timedelta(seconds=1)
                assert emitted.wait(5), json.dumps({
                    "reason": "Recovery did not complete emission and acknowledgement",
                    "original_payload_emitted": any(
                        entry[0] == "emit" and first["delivery_id"] in entry[2] for entry in events
                    ),
                    "backlog_payload_emitted": any(
                        entry[0] == "emit" and second["delivery_id"] in entry[2] for entry in events
                    ),
                    "ack_events": sum(entry[0] == "ack" for entry in events),
                    "ack_responses": hook.ack_responses[-4:],
                    "observed_fence_phase": "before_last_clock_advance" if fault == "claim-once" else "initial",
                    "observed_generation": (current if fault == "claim-once" else fence).generation,
                    "observed_outcome": (current if fault == "claim-once" else fence).outcome,
                    "observed_delivery_matches": (current if fault == "claim-once" else fence).delivery_id == first["delivery_id"],
                    "durable_state": "unknown; original final readback not reached",
                })[:1400]
                if fault != "release-twice":
                    assert recovery_completed.wait(5), "Natural recovery callback did not settle"
                for worker in workers:
                    worker.join(5)
                assert all(not worker.is_alive() for worker in workers)
                if fault == "release-twice":
                    assert original_desktop.owners == [] and recovered_fences == []
                else:
                    assert len(desktop.owners) == (3 if fault == "claim-once" else 2)
                    assert len(recovered_fences) == (2 if fault == "claim-once" else 1)
                    assert len({item.generation for item in recovered_fences}) == len(recovered_fences)
                    recovered = recovered_fences[-1]
                    assert recovered is not None and recovered.generation > fence.generation
                    assert (recovered.recipient_endpoint_id, recovered.delivery_id) == (
                        fence.recipient_endpoint_id, fence.delivery_id,
                    )
                    assert recovered.outcome == "uncertain" and recovered.correlated_claim_attempts is None
                    tools = [request["params"]["tool"] for request in desktop.writes[previous_writes:]]
                    assert tools[:2] == ["read_thread", "send_message_to_thread"]
                    if fault == "none":
                        assert tools[2:] in ([], ["read_thread"])
                    else:
                        assert tools.count("send_message_to_thread") == 2
                        assert all(tool in {"read_thread", "send_message_to_thread"} for tool in tools)
                    assert desktop.owners[-1]["params"]["arguments"]["prompt"] == codex_wake._wake_prompt(first["delivery_id"])
                assert [entry[0] for entry in events] == (["emit", "emit", "ack"] if fault == "claim-once" else ["emit", "ack"])
                assert "autonomous payload — 東京" in events[-2][2]
                delivered = http.get("/relay/messages/production-recovery", params=SCOPE).json()["deliveries"][0]
                assert (delivered["state"], delivered["attempts"]) == ("delivered", 1)
                backlog_state = http.get("/relay/messages/production-backlog", params=SCOPE).json()["deliveries"][0]
                assert backlog_state["delivery_id"] == second["delivery_id"]
                assert (backlog_state["state"], backlog_state["attempts"]) == ("delivered", 1)
                assert "backlog payload — 東京" in events[-2][2]
                assert registry.reservations() == ()
                assert callbacks[0] is reconcilers[0]._claim_recovery
                assert recovery_threads and set(recovery_threads) == {reconcilers[0]._thread.ident}
                assert sqlite_queue.time is native_queue_time and time.monotonic is native_monotonic
                outputs = [json.loads(line)["hookSpecificOutput"]["additionalContext"]
                           for line in capsys.readouterr().out.splitlines() if line]
                payload_outputs = [value for value in outputs if first["delivery_id"] in value]
                assert len(payload_outputs) == 1
                output, = payload_outputs
                assert output.count(first["delivery_id"]) == 1 and "autonomous payload — 東京" in output
                assert output.count(second["delivery_id"]) == 1 and "backlog payload — 東京" in output
        finally:
            proof_ready.set()
            release_faults_cleared.set()
            for worker in workers:
                worker.join(5)
            assert all(not worker.is_alive() for worker in workers)
            assert reconcilers and all(not item._thread.is_alive() for item in reconcilers)
            assert service.stop_event.is_set() and service.retained_registration is None
            assert closed == [True]


@pytest.mark.asyncio
async def test_committed_release_after_recovery_callback_is_observed(
    retained, monkeypatch, tmp_path, test_db_url, capsys,
):
    await test_production_lifespan_automatically_recovers_spent_retained_wake(
        retained, monkeypatch, tmp_path, test_db_url, capsys, "release-twice",
        release_after_sweep=True,
    )


@pytest.mark.parametrize("first_outcome", ["accepted", "uncertain"])
@pytest.mark.parametrize("restart", [False, True])
def test_spent_wake_retries_after_cooldown_and_real_hook_acks_backlog(
    client, http_wake, monkeypatch, capsys, tmp_path, first_outcome, restart,
):
    from datetime import datetime, timedelta, timezone

    import storage.sqlite_relay as sqlite_relay

    http, relay, registry, service, desktop, send, workers = http_wake
    now = [datetime(2030, 9, 5, tzinfo=timezone.utc)]

    def controlled_now(value=None):
        current = value or now[0]
        return current if current.tzinfo is not None else current.replace(tzinfo=timezone.utc)

    monkeypatch.setattr(sqlite_relay, "_now", controlled_now)
    desktop.state = "idle"
    events, prompts = [], []
    hook = _hook_runner(http, monkeypatch, "idle", events, tmp_path)

    class Process:
        returncode = 0

        def communicate(self, **kwargs):
            hook(prompts[-1])
            return None, ""

    def launch(session, prompt):
        assert session == TARGET
        prompts.append(prompt)
        if len(prompts) == 1 and first_outcome == "uncertain":
            return None, ("ambiguous", "timeout", None)
        if len(prompts) == 1:
            process = type("Accepted", (), {
                "returncode": 0,
                "communicate": lambda self, **kwargs: (None, ""),
            })()
            return process, None
        return Process(), None

    monkeypatch.setattr(codex_wake, "_start_launch", launch)
    first = send()
    first_fence = registry.snapshot(first["recipient_endpoint_id"])
    assert first_fence is not None and first_fence.outcome == first_outcome
    assert http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"][0]["state"] == "pending"

    response = http.post("/relay/messages", json={
        "sender_runtime": "claude-code", "sender_session_ref": "sender",
        "recipient": f"codex:{TARGET}", "message_id": "retained-followup",
        "payload": "later-payload-東京", **SCOPE,
    })
    assert response.status_code == 200, response.text
    later = response.json()
    now[0] += timedelta(seconds=59)

    restarted = registry
    if restart:
        restarted = CodexWakeRegistry(relay_service=relay)
        assert restarted.initialize(old_owner_drained=True)
        restarted.retained_service = service
        app = FastAPI()
        app.include_router(build_router(
            client.app.state.pallium_service,
            relay_storage=client.app.state.pallium_service._storage,
            codex_wake_registry=restarted,
            relay_trace_enqueue=lambda writer, event: client.app.state.relay_trace_writer.enqueue(writer, event),
        ))
        http.close()
        http = TestClient(app)
        events.clear()
        hook = _hook_runner(http, monkeypatch, "idle", events, tmp_path)

    recover_expired_relay_wakes(relay, ClaudeWakeRegistry(), codex_registry=restarted)
    for worker in workers:
        worker.join(5)
        assert not worker.is_alive()
    assert len(prompts) == 1
    now[0] += timedelta(seconds=2)
    recover_expired_relay_wakes(relay, ClaudeWakeRegistry(), codex_registry=restarted)
    for worker in workers:
        worker.join(5)
        assert not worker.is_alive()
    # The bare router has no periodic recovery loop to revisit a refused admission.
    recover_expired_relay_wakes(relay, ClaudeWakeRegistry(), codex_registry=restarted)
    for worker in workers:
        worker.join(5)
        assert not worker.is_alive()

    assert len(prompts) == 2  # Initial wake, then one recovered hook batch for both messages.
    assert prompts == [codex_wake._wake_prompt(first["delivery_id"])] * 2
    assert [event[0] for event in events] == ["emit", "ack"]
    assert events[0][1] == "UserPromptSubmit"
    packet = events[0][2]
    assert packet.count("[Pallium Relay message from ") == 2
    assert [line for line in packet.splitlines() if line.startswith("message_id: ")] == [
        "message_id: retained-journey", f"message_id: {later['message_id']}",
    ]
    later_id = later["deliveries"][0]["delivery_id"]
    assert [line for line in packet.splitlines() if line.startswith("delivery_id: ")] == [
        f"delivery_id: {first['delivery_id']}", f"delivery_id: {later_id}",
    ]
    assert packet.count("private-payload-東京") == 1
    assert packet.count("later-payload-東京") == 1
    first_status = http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"][0]
    later_status = http.get(f"/relay/messages/{later['message_id']}", params=SCOPE).json()["deliveries"][0]
    assert (first_status["delivery_id"], first_status["state"], first_status["attempts"]) == (first["delivery_id"], "delivered", 1)
    assert (later_status["delivery_id"], later_status["state"], later_status["attempts"]) == (later_id, "delivered", 1)
    assert restarted.reservations() == ()
    assert not codex_wake._scheduled_delivery_ids
    assert not codex_wake._scheduled_session_generations
    assert not codex_wake._scheduled_session_delivery_ids
    assert not codex_wake._scheduled_session_attempt_ids
    capsys.readouterr()


def test_busy_target_does_not_slide_due_retry_deadline(http_wake, monkeypatch):
    from datetime import datetime, timedelta, timezone

    import storage.sqlite_relay as sqlite_relay

    http, relay, registry, _, desktop, send, workers = http_wake
    now = [datetime(2030, 9, 5, tzinfo=timezone.utc)]

    def controlled_now(value=None):
        current = value or now[0]
        return current if current.tzinfo is not None else current.replace(tzinfo=timezone.utc)

    monkeypatch.setattr(sqlite_relay, "_now", controlled_now)
    launches = []
    def launch(*args):
        launches.append(args)
        return SimpleNamespace(returncode=0, communicate=lambda **_kwargs: (None, "")), None
    monkeypatch.setattr(codex_wake, "_start_launch", launch)
    desktop.state = "idle"
    delivery = send()
    for worker in workers:
        worker.join(2)
        assert not worker.is_alive()
    initial = registry.snapshot(delivery["recipient_endpoint_id"])
    assert initial is not None and initial.outcome == "accepted"
    original_deadline = initial.retry_not_before
    assert original_deadline is not None
    assert len(launches) == 1

    now[0] += timedelta(seconds=61)
    desktop.state = "working"
    recover(http_wake)
    assert len(launches) == 1
    busy = registry.snapshot(delivery["recipient_endpoint_id"])
    assert busy is not None and busy.generation == initial.generation
    assert busy.outcome == "accepted" and busy.retry_not_before == original_deadline

    desktop.state = "idle"
    recover(http_wake)
    recovered = registry.snapshot(delivery["recipient_endpoint_id"])
    assert recovered is not None and recovered.generation > initial.generation
    assert recovered.outcome == "accepted" and recovered.retry_not_before > original_deadline
    assert len(launches) == 2

    now[0] += timedelta(seconds=61)
    claim = http.post("/relay/turn", json={
        "runtime": "codex", "session_ref": TARGET, **OWN, **SCOPE,
    })
    assert claim.status_code == 200, claim.text
    assert claim.json()["deliveries"][0]["delivery_id"] == delivery["delivery_id"]
    recover(http_wake)
    active = registry.snapshot(delivery["recipient_endpoint_id"])
    assert active == recovered and len(launches) == 2


@pytest.mark.parametrize("claim_mode", ["active", "acked"])
def test_retry_cas_loses_to_hook_claim_after_fresh_native_read(http_wake, client, monkeypatch, claim_mode):
    from datetime import datetime, timedelta, timezone
    from itertools import count

    import storage.sqlite_relay as sqlite_relay
    from storage import sqlite_queue

    http, relay, registry, _, desktop, send, workers = http_wake
    now = [datetime(2030, 9, 5, tzinfo=timezone.utc)]

    def controlled_now(value=None):
        current = value or now[0]
        return current if current.tzinfo is not None else current.replace(tzinfo=timezone.utc)

    monkeypatch.setattr(sqlite_relay, "_now", controlled_now)
    launches = []
    monkeypatch.setattr(codex_wake, "_start_launch", lambda *args: (
        launches.append(args) or SimpleNamespace(
            returncode=0, communicate=lambda **_kwargs: (None, ""),
        ), None,
    ))
    # This CAS contract does not depend on diagnostics contending with native admission.
    service = client.app.state.pallium_service
    original_enqueue = client.app.state.relay_trace_writer.enqueue

    def settled_enqueue(writer, event):
        accepted = original_enqueue(writer, event)
        client.app.state.relay_trace_writer._executor.submit(lambda: None).result(timeout=2)
        return accepted

    monkeypatch.setattr(client.app.state.relay_trace_writer, "enqueue", settled_enqueue)
    desktop.state = "idle"
    delivery = send()
    for worker in workers:
        worker.join(2)
        assert not worker.is_alive()
    spent = registry.snapshot(delivery["recipient_endpoint_id"])
    assert spent is not None and spent.outcome == "accepted"
    now[0] += timedelta(seconds=61)
    native_queue_time, native_monotonic = sqlite_queue.time, time.monotonic
    original_transition = relay.codex_wake_transition
    qualified, callback = [], []

    def transition(operation, **kwargs):
        if operation != "retry_target" or qualified:
            return original_transition(operation, **kwargs)
        qualified.append(True)
        owner = threading.get_ident()
        ticks = count(step=.001).__next__
        retry_time = SimpleNamespace(**vars(native_queue_time))
        retry_time.monotonic = lambda: ticks() if threading.get_ident() == owner else native_monotonic()
        try:
            with monkeypatch.context() as admission:
                admission.setattr(sqlite_queue, "time", retry_time)
                return original_transition(operation, **kwargs)
        finally:
            assert sqlite_queue.time is native_queue_time
            assert time.monotonic is native_monotonic

    monkeypatch.setattr(relay, "codex_wake_transition", transition)

    def claim_before_rearm():
        assert sqlite_queue.time is native_queue_time
        assert time.monotonic is native_monotonic
        callback.append("entered")
        desktop.on_state = None
        response = http.post("/relay/turn", json={
            "runtime": "codex", "session_ref": TARGET, **OWN, **SCOPE,
        })
        assert response.status_code == 200, response.text
        claimed = response.json()["deliveries"][0]
        assert claimed["delivery_id"] == delivery["delivery_id"]
        if claim_mode == "acked":
            ack = http.post("/relay/deliveries/ack", json={
                "delivery_id": claimed["delivery_id"],
                "claim_token": claimed["claim_token"], **SCOPE,
            })
            assert ack.status_code == 200, ack.text
        callback.append("completed")

    desktop.on_state = claim_before_rearm
    recover(http_wake)
    assert qualified == [True] and callback == ["entered", "completed"]
    assert sqlite_queue.time is native_queue_time
    assert len(launches) == 1
    if claim_mode == "active":
        current = registry.snapshot(delivery["recipient_endpoint_id"])
        assert current == spent
        assert http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"][0]["state"] == "claimed"
    else:
        assert registry.snapshot(delivery["recipient_endpoint_id"]) is None
        assert http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"][0]["state"] == "delivered"


def test_concurrent_spent_retry_rearm_spends_one_new_generation(http_wake, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from core.claude_wake import ClaudeWakeRegistry
    import storage.sqlite_relay as sqlite_relay

    _, relay, registry, _, desktop, send, workers = http_wake
    now = [datetime(2030, 9, 5, tzinfo=timezone.utc)]

    def controlled_now(value=None):
        current = value or now[0]
        return current if current.tzinfo is not None else current.replace(tzinfo=timezone.utc)

    monkeypatch.setattr(sqlite_relay, "_now", controlled_now)
    launches = []
    def launch(*args):
        launches.append(args)
        return SimpleNamespace(returncode=0, communicate=lambda **_kwargs: (None, "")), None
    monkeypatch.setattr(codex_wake, "_start_launch", launch)
    desktop.state = "idle"
    delivery = send()
    for worker in workers:
        worker.join(2)
        assert not worker.is_alive()
    spent = registry.snapshot(delivery["recipient_endpoint_id"])
    assert spent is not None and spent.outcome == "accepted"
    now[0] += timedelta(seconds=61)
    start = threading.Barrier(3)
    errors = []
    def recover_concurrently():
        start.wait(timeout=2)
        try:
            recover_expired_relay_wakes(relay, ClaudeWakeRegistry(), codex_registry=registry)
        except Exception as exc:
            errors.append(exc)
    threads = [threading.Thread(target=recover_concurrently) for _ in range(2)]
    for thread in threads:
        thread.start()
    start.wait(timeout=2)
    for thread in threads:
        thread.join(2)
        assert not thread.is_alive()
    for worker in workers:
        worker.join(2)
        assert not worker.is_alive()

    assert errors == []
    assert len(launches) == 2  # One initial notification and exactly one concurrent recovery write.
    replacement = registry.snapshot(delivery["recipient_endpoint_id"])
    assert replacement is not None and replacement.generation > spent.generation
    assert replacement.outcome == "accepted"
    assert registry.begin_native_attempt(spent) is None
    assert registry.run_if_current(spent, lambda: pytest.fail("stale spent generation submitted")) == (False, None)


@pytest.mark.parametrize("contention", ["released", "held", "exhausted"])
@pytest.mark.parametrize("script", ["session_start", "user_prompt_submit"])
def test_session_start_lock_budget_claims_emits_and_acks_once(
    http_wake, monkeypatch, capsys, tmp_path, contention, script,
):
    http, _, _, _, desktop, send, _ = http_wake
    desktop.state = "working"  # Enqueue without a native wake in this hook test.
    sent = send()
    monkeypatch.setitem(sys.modules, "codex_common", sys.modules.get("codex_common"))
    hook = _load("lock_budget_" + script, "integrations/codex/hooks/" + script + ".py")
    common = hook._common
    monkeypatch.setattr(common, "SESSIONS_DIR", tmp_path / "lock-budget-sessions")
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": ".", "session_id": TARGET, "source": "resume",
        "prompt": codex_wake._wake_prompt(sent["delivery_id"])})
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *a: "actor")
    if script == "session_start":
        monkeypatch.setattr(hook, "derive_container_ref", lambda *a: SCOPE["container_ref"])
        monkeypatch.setattr(hook, "pin_container", lambda *a, **k: None)
        monkeypatch.setattr(hook, "_fetch_retrieval_fallback", lambda *a: [])
    else:
        monkeypatch.setattr(hook, "resolve_container_ref", lambda *a: SCOPE["container_ref"])
        monkeypatch.setattr(hook, "discover_work_refs", lambda *a: common.WorkRefDiscovery())
        monkeypatch.setattr(hook, "record_codex_hook_execution", lambda **k: None)
        monkeypatch.setattr(hook, "record_codex_wake_event", lambda **k: None)
    calls = []
    timeouts = []

    def request(method, path, body, **kwargs):
        calls.append(path)
        if path == "/relay/turn":
            timeouts.append(kwargs["timeout"])
        response = http.request(method, path, json=body)
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setattr(hook, "relay_request", request)
    monkeypatch.setattr(common, "relay_request", request)  # Real ACK helper.
    if contention != "released":
        # Exhaust the request allowance, not the independent suppression output.
        clock = (lambda: 10.0) if contention == "exhausted" else time.monotonic
        monkeypatch.setattr(hook, "start_hook_deadline", lambda *a, **k:
            common.start_hook_deadline(1.4 if contention == "held" else 0.5, clock=clock))
    lock = common._acquire_session_lock(TARGET)
    assert lock is not None
    release = threading.Timer(0.3, common._release_session_lock, args=(lock,))
    if contention == "released":
        acquire = common._acquire_session_lock
        def start_release_on_wait(*args, **kwargs):
            if release.ident is None:
                release.start()
            return acquire(*args, **kwargs)
        monkeypatch.setattr(common, "_acquire_session_lock", start_release_on_wait)
    started = time.monotonic()
    try:
        with pytest.raises(SystemExit) as exited:
            hook.main()
        assert exited.value.code == 0
    finally:
        if contention == "released":
            release.join(2)
            assert not release.is_alive()
        else:
            common._release_session_lock(lock)
    assert time.monotonic() - started < 2
    emitted = json.loads(capsys.readouterr().out)
    if script == "user_prompt_submit" and contention == "exhausted":
        assert emitted["decision"] == "block"
        output = ""
    else:
        output = emitted["hookSpecificOutput"]["additionalContext"]
        assert SCOPE["container_ref"] in output
    delivery = http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"][0]
    if contention != "exhausted":
        assert "private-payload-東京" in output
        assert calls == ["/relay/turn", "/relay/deliveries/ack"]
        if script == "user_prompt_submit":
            assert 0 < timeouts[0] <= 2
        assert delivery["state"] == "delivered" and delivery["attempts"] == 1
        with pytest.raises(SystemExit):
            hook.main()
        assert "private-payload-東京" not in capsys.readouterr().out
        assert calls == ["/relay/turn", "/relay/deliveries/ack", "/relay/turn"]
        assert http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"][0]["attempts"] == 1
    else:
        assert calls == [] and "private-payload-東京" not in output
        assert delivery["state"] == "pending" and delivery["attempts"] == 0


@pytest.mark.parametrize("limit", ["global", "provided"])
def test_session_lock_does_not_rebase_sampled_deadline(monkeypatch, tmp_path, limit):
    common = _load("absolute_lock_budget_common", "integrations/codex/hooks/common.py")
    monkeypatch.setattr(common, "SESSIONS_DIR", tmp_path)
    native_monotonic, native_sleep = time.monotonic, time.sleep
    now = [10.0]
    global_clock = lambda: now[0] + 1000.0
    caller_clock = lambda: now[0] - 1000.0
    monkeypatch.setattr(common, "_HOOK_DEADLINE", common.HookDeadline(
        1011.0 if limit == "global" else 1100.0, reserve=0.25, clock=global_clock,
    ))
    deadline = common.HookDeadline(
        -989.0 if limit == "provided" else -900.0, reserve=0.25, clock=caller_clock,
    )
    remaining = common.remaining_safe_time
    samples, attempts, opened = [], [], []

    def sample_then_deschedule(selected=None):
        value = remaining(selected)
        samples.append(value)
        if len(samples) == 2:
            now[0] += 2.0  # After sampling, before the old rebased endpoint.
        return value

    def tracked_open(*args, **kwargs):
        handle = open(*args, **kwargs)
        opened.append(handle)
        return handle

    def native_attempt(*args):
        attempts.append(now[0])

    monkeypatch.setattr(common, "remaining_safe_time", sample_then_deschedule)
    monkeypatch.setattr(common, "open", tracked_open, raising=False)
    if os.name == "nt":
        import msvcrt
        monkeypatch.setattr(msvcrt, "locking", native_attempt)
    else:
        import fcntl
        monkeypatch.setattr(fcntl, "flock", native_attempt)
    lock = common._acquire_session_lock(TARGET, timeout=5, deadline=deadline)
    try:
        assert lock is None
        assert attempts == []  # Never enter the native lock after either expiry.
        assert len(opened) == 1 and opened[0].closed
        assert time.monotonic is native_monotonic and time.sleep is native_sleep
    finally:
        if lock is not None:
            common._release_session_lock(lock)


@pytest.mark.parametrize("limit", ["timeout", "global", "provided"])
@pytest.mark.parametrize("exhausted", [False, True])
def test_a_turn_and_the_move_saved_before_it_share_one_deadline(monkeypatch, tmp_path, limit, exhausted):
    common = _load("lock_budget_common", "integrations/codex/hooks/common.py")
    monkeypatch.setattr(common, "SESSIONS_DIR", tmp_path)
    now = [10.0]
    clock = lambda: now[0]
    common.start_hook_deadline(1 if limit == "global" else 5, clock=clock)
    deadline = common.HookDeadline(11, clock=clock) if limit == "provided" else None
    endpoint, old = "relay-session-" + "1" * 32, "git:example.test/old"
    state = tmp_path / (TARGET + ".json")
    state.write_text(json.dumps({
        "container_ref": SCOPE["container_ref"], "last_confirmed_container_ref": old,
        "last_confirmed_endpoint_id": endpoint, "last_confirmed_scope_generation": 0,
        "relay_turn_intent": {
            "runtime": "codex", "source_container_ref": old, "destination_container_ref": SCOPE["container_ref"],
            "endpoint_id": endpoint, "scope_generation": 0},
    }), encoding="utf-8")
    calls = []

    def request(method, path, body, *, timeout, **kwargs):
        calls.append((body, timeout, method, path))
        now[0] += 1 if exhausted else 0.25
        moved = "previous_endpoint_id" in body
        return {"session": {"endpoint_id": endpoint, "container_ref": SCOPE["container_ref"] if moved else old,
                            "scope_generation": int(moved)}, "deliveries": []}

    assert common.relay_turn("codex", TARGET, SCOPE["container_ref"],
        timeout=1 if limit == "timeout" else 5, deadline=deadline, request=request)["session"]
    assert [call[2:] for call in calls] == [("POST", "/relay/turn")] * (1 if exhausted else 2)
    assert calls[0][1] == pytest.approx(1)
    if not exhausted:
        assert calls[1][1] == pytest.approx(0.75)
        assert calls[1][0]["previous_container_ref"] == old
        assert json.loads(state.read_text(encoding="utf-8"))["last_confirmed_scope_generation"] == 1
    # The turn that ran out of time leaves the move for the next one, and nobody holds the lock.
    assert ("relay_turn_intent" in json.loads(state.read_text(encoding="utf-8"))) is exhausted
    common.start_hook_deadline(1, clock=time.monotonic)
    lock = common._acquire_session_lock(TARGET)
    assert lock is not None
    common._release_session_lock(lock)


def test_natural_hook_overtakes_state_check_without_owner_attempt(http_wake, monkeypatch, capsys, tmp_path):
    http, _, registry, _, desktop, send, workers = http_wake
    events = []
    hook = _hook_runner(http, monkeypatch, "notLoaded", events, tmp_path)
    completed = threading.Event()
    def natural_hook():
        try:
            hook()
        finally:
            completed.set()
    desktop.on_state = natural_hook
    try:
        send(dispatch_completed=completed)
        assert [e[0] for e in events] == ["emit", "ack"]
        assert desktop.owners == [] and registry.reservations() == ()
        assert http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"][0]["state"] == "delivered"
        capsys.readouterr()
    finally:
        for worker in workers:
            worker.join()


def test_queue_wait_allows_fresh_registration_and_disconnect(http_wake, retained, monkeypatch):
    from dataclasses import replace

    http, relay, registry, service, desktop, send, workers = http_wake
    desktop.state = "idle"
    queues, checks, callback_errors = [], [], []
    class Process:
        returncode = 0
        def communicate(self, **kwargs):
            # Exercise registration while queue completion is still pending.
            try:
                request = {**retained[1], "sequence": 2, "turn_ref": "fresh-turn"}
                registered = []
                check = threading.Thread(target=lambda: registered.append(service._process(request, service.source, 1, float("inf"))))
                checks.append(check)
                check.start()
                check.join(.5)
                assert not check.is_alive() and registered[0]["status"] == "registered"
                service._drop()
                assert service.custody is None
                assert registry.reservations()[0].outcome == "uncertain"
            except Exception as exc:
                callback_errors.append(exc)
            return None, ""
    def launch(*args):
        queues.append(args)
        return Process(), None
    monkeypatch.setattr(codex_wake, "_start_launch", launch)
    try:
        # Admission can refuse before queue-wait coverage; recovery requires proven no-attempt state.
        with monkeypatch.context() as admission:
            attempts = _observe_transition_attempts(http_wake, admission, "begin_native_attempt")
            releases = _observe_transition_attempts(http_wake, admission, "release")
            first = send()
            if _single_typed_transition_refusal(attempts):
                prepared = attempts[0]["reservation"]
                assert prepared.outcome == "prepared"
                assert len(releases) == 1 and releases[0]["reservations"] == (prepared,)
                assert "error_type" not in releases[0] and releases[0].get("result") == (prepared,)
                assert relay.codex_wake_snapshot() == (True, ())
                assert prepared.delivery_id == first["delivery_id"]
                assert queues == checks == desktop.owners == []
                assert all(not worker.is_alive() for worker in workers)
                pending, = http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"]
                assert pending["delivery_id"] == prepared.delivery_id
                assert pending["state"] == "pending" and pending["attempts"] == 0
                recover(http_wake)
                assert len(attempts) == 2 and attempts[1]["reservation"] == replace(
                    prepared, generation=prepared.generation + 1,
                )
            else:
                assert len(attempts) == 1 and "error_type" not in attempts[0]
                assert releases == []
            assert "error_type" not in attempts[-1]
            spent = attempts[-1].get("result")
            assert spent is not None and spent == replace(
                attempts[-1]["reservation"], outcome="uncertain",
                retry_not_before=spent.retry_not_before,
            )
            assert type(spent.retry_not_before) is float
    finally:
        for worker in workers:
            worker.join()
        for check in checks:
            check.join(3)
            check.join()
    assert not callback_errors, callback_errors
    assert len(checks) == 1 and not checks[0].is_alive()
    assert len(queues) == 1 and desktop.owners == []


@pytest.mark.parametrize("result", [("ambiguous", "timeout", None), ("failed", "os_error", None)])
def test_idle_queue_uncertainty_never_falls_back(http_wake, monkeypatch, result):
    _, _, registry, _, desktop, send, _ = http_wake
    desktop.state = "idle"
    queues = []
    def launch(*args):
        queues.append(args)
        return None, result
    monkeypatch.setattr(codex_wake, "_start_launch", launch)
    send()
    recover(http_wake)
    assert len(queues) == 1 and desktop.owners == [] and registry.reservations()[0].outcome == "uncertain"


@pytest.mark.asyncio
async def test_fresh_runtime_request_reenrolls_after_service_epoch_change(monkeypatch, tmp_path):
    from app.mcp import codex_desktop_bridge as lifecycle
    epoch = [1]
    calls, disposed = [], threading.Event()
    workers = []
    original_worker = lifecycle.InventoryWorker

    class CapturingWorker(original_worker):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            workers.append(self)

    monkeypatch.setattr(lifecycle, "InventoryWorker", CapturingWorker)
    class Native:
        def __init__(self, path, stop, *, retained):
            assert retained
            self.epoch = epoch[0]
            calls.append(("connect", self.epoch))
        def ready(self):
            return {"status": "ready", "reason": "ready"}
        def register(self, metadata):
            if self.epoch != epoch[0]:
                return {"status": "unavailable", "reason": "closed"}
            calls.append(("register", dict(metadata)))
            return {"status": "registered", "reason": "ok"}
        def dispose(self):
            disposed.set()
    monkeypatch.setattr(bridge, "NativeInventoryClient", Native)
    monkeypatch.setattr(bridge, "native_available", lambda: True)
    monkeypatch.setattr(bridge, "retained_directory", lambda **kwargs: tmp_path)
    monkeypatch.setenv("CODEX_APP_TOOLS_PIPE_PATH", "private")
    monkeypatch.setenv("PALLIUM_AGENT_REF", "codex")
    monkeypatch.setenv("PALLIUM_BASE_URL", "http://localhost:19836")
    monkeypatch.setenv("PALLIUM_CONTAINER_REF", SCOPE["container_ref"])
    class Client:
        def __init__(self, ctx): pass
        async def relay_status(self, *args, **kwargs):
            return {"payload": "", "deliveries": [], "payload_offset": 0,
                    "payload_total_chars": 0, "content_truncated": False, "next_offset": None}
    monkeypatch.setattr(mcp_server, "PalliumMcpClient", Client)
    server = mcp_server.create_server(lifespan=mcp_server._codex_retained_lifespan, codex_retained=True)
    async def exercise(session):
        async def call(turn):
            result = await session.call_tool("pallium_relay_status", {"message_id": "message"},
                meta={"threadId": "actual-runtime", "turnId": turn})
            assert not result.isError
        await call("first")
        epoch[0] = 2
        await call("expired")
        for _ in range(100):
            if disposed.is_set(): break
            await asyncio.sleep(.01)
        assert disposed.is_set()
        worker, = workers
        await asyncio.to_thread(worker._thread.join, 3)
        assert not worker._thread.is_alive()
        assert worker._restart_allowed and not worker._closed
        await call("fresh")
    await _serve_protocol(server, exercise)
    assert calls == [("connect", 1), ("register", {"thread_ref": "actual-runtime", "turn_ref": "first"}),
                     ("connect", 2), ("register", {"thread_ref": "actual-runtime", "turn_ref": "fresh"})]
    assert disposed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("busy_stage", ["ready", "register"])
async def test_accepted_mcp_worker_recovers_pending_http_wake_after_service_replacement(
    client, monkeypatch, tmp_path, http_wake, capsys, busy_stage,
):
    from app.mcp import codex_desktop_bridge as lifecycle

    http, relay, registry, template, _, send, wake_workers = http_wake
    monkeypatch.setattr(bridge, "native_available", lambda: True)
    monkeypatch.setattr(bridge, "retained_directory", lambda **_kwargs: tmp_path)
    monkeypatch.setattr(lifecycle, "RECONNECT_IDLE_POLL_SECONDS", 0.01)
    monkeypatch.setattr(lifecycle, "RECONNECT_INITIAL_BACKOFF_SECONDS", 0.001)
    monkeypatch.setenv("PALLIUM_AGENT_REF", "codex")
    monkeypatch.setenv("CODEX_APP_TOOLS_PIPE_PATH", r"\\.\pipe\desktop-private")
    monkeypatch.setenv("PALLIUM_BASE_URL", "http://localhost:19836")
    monkeypatch.setenv("PALLIUM_CONTAINER_REF", SCOPE["container_ref"])

    def fresh_service(source):
        result = bridge.RetainedService(source.directory)
        result.w, result.sid = source.w, source.sid
        result.current, result.source = source.current, source.source
        return result

    original = fresh_service(template)
    active = [original]
    client.app.state.codex_wake_registry.retained_service = original
    clients, actual_calls = [], []
    re_registered = threading.Event()
    idle_ready_observed = threading.Event()
    idle_ready_responses = []
    busy_sent = set()
    public_status = bridge.NativeInventoryClient._public

    class Native:
        def __init__(self, *_args, **_kwargs):
            self.service = active[0]
            self.continuity = None
            self.sequence = 0
            self.unresolved = False
            self.disposals = 0
            clients.append(self)

        def _exchange(self, verb, metadata=None):
            self.sequence += 1
            request = {"version": 1, "verb": verb, "epoch": self.service.epoch,
                       "sequence": self.sequence}
            if verb == "register":
                request.update(metadata, endpoint=os.environ["CODEX_APP_TOOLS_PIPE_PATH"],
                               continuity=self.continuity)
            try:
                result = self.service._process(
                    request, self.service.source, self.sequence - 1, float("inf"))
            except bridge.ShadowUnavailable as exc:
                if exc.category == "busy":
                    return {"status": "unavailable", "reason": "busy"}
                raise
            if verb == "register" and result["status"] == "registered":
                self.continuity = result["continuity"]
                if self.service is not original:
                    re_registered.set()
            response = public_status(result)
            if "continuity" in result:
                response["continuity"] = result["continuity"]
            if verb == "ready" and self.service is original and self.continuity is not None:
                idle_ready_responses.append(response)
                idle_ready_observed.set()
            return response

        def _busy_once(self, verb, metadata=None):
            locked, release, finished = threading.Event(), threading.Event(), threading.Event()
            failures = []

            def hold_lock():
                with self.service._custody_lock:
                    locked.set()
                    if not release.wait(2):
                        failures.append("custody lock was not released")
                finished.set()

            holder = threading.Thread(target=hold_lock, daemon=True)
            holder.start()
            try:
                assert locked.wait(1), "test did not acquire the replacement custody lock"
                return self._exchange(verb, metadata)
            finally:
                release.set()
                holder.join(1)
                assert finished.is_set() and not holder.is_alive() and not failures

        def ready(self):
            if self.service is not original and busy_stage == "ready" and self.service not in busy_sent:
                busy_sent.add(self.service)
                return self._busy_once("ready")
            return self._exchange("ready")

        def register(self, metadata):
            if self.service is not original and busy_stage == "register" and self.service not in busy_sent:
                busy_sent.add(self.service)
                return self._busy_once("register", dict(metadata))
            return self._exchange("register", dict(metadata))

        def service_current(self):
            return self.service is active[0]

        def dispose(self):
            self.disposals += 1

    monkeypatch.setattr(bridge, "NativeInventoryClient", Native)

    class Client:
        def __init__(self, _ctx):
            pass

        async def relay_status(self, *args, **kwargs):
            actual_calls.append((args, kwargs))
            return {"payload": "", "deliveries": [], "payload_offset": 0,
                    "payload_total_chars": 0, "content_truncated": False, "next_offset": None}

    monkeypatch.setattr(mcp_server, "PalliumMcpClient", Client)
    server = mcp_server.create_server(
        lifespan=mcp_server._codex_retained_lifespan, codex_retained=True)
    replacement = None

    async def exercise(session):
        result = await session.call_tool("pallium_relay_status", {"message_id": "pending"},
            meta={"threadId": TARGET, "turnId": "accepted"})
        assert not result.isError
        assert len(clients) == 1 and len(actual_calls) == 1
        assert original.enrollment_diagnostics()["accepted"]
        assert await asyncio.to_thread(idle_ready_observed.wait, 1), "accepted source was not observed idle"
        assert idle_ready_responses
        assert all((response.get("connected"), response.get("source_exited"),
                    response.get("inventory_ok")) == (True, False, False)
                   for response in idle_ready_responses), idle_ready_responses

        # Leave one HTTP delivery pending on the accepted service before replacing its API.
        registered_desktop = original.custody
        assert registered_desktop is not None
        registered_desktop.state = "working"
        registry.retained_service = original
        delivery = send()
        pending = http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"][0]
        assert pending["delivery_id"] == delivery["delivery_id"] and pending["state"] == "pending"
        assert registered_desktop.owners == []

        nonlocal replacement
        replacement = fresh_service(original)
        assert replacement.enrollment_diagnostics()["accepted"] is False
        registry.retained_service = replacement
        client.app.state.codex_wake_registry.retained_service = replacement
        original._drop()
        assert client.get("/status").json()["relay_wake"]["native_enrollment"]["state"] == "never_registered"
        active[0] = replacement

        assert await asyncio.to_thread(re_registered.wait, 3), "replacement enrollment did not recover"
        assert replacement.enrollment_diagnostics()["accepted"]
        assert client.get("/status").json()["relay_wake"]["native_enrollment"]["state"] == "registered"
        assert len(actual_calls) == 1, "recovery required another MCP call"
        assert any(client.service is replacement and client.disposals == 1 for client in clients)

        desktop = replacement.custody
        assert desktop is not None
        events = []
        hook = _hook_runner(http, monkeypatch, "notLoaded", events, tmp_path)
        hook_completed = threading.Event()

        def on_owner(request):
            try:
                return hook(request["params"]["arguments"]["prompt"])
            finally:
                hook_completed.set()

        desktop.on_owner = on_owner
        recover((http, relay, registry, replacement, desktop, send, wake_workers),
                hook_completed=hook_completed)

        delivered = http.get("/relay/messages/retained-journey", params=SCOPE).json()["deliveries"][0]
        assert delivered["delivery_id"] == pending["delivery_id"] and delivered["state"] == "delivered"
        assert [event[0] for event in events] == ["emit", "ack"]
        assert "private-payload-東京" in json.loads(capsys.readouterr().out)[
            "hookSpecificOutput"]["additionalContext"]
        assert len(desktop.owners) == 1
        recover((http, relay, registry, replacement, desktop, send, wake_workers))
        assert len(desktop.owners) == 1 and [event[0] for event in events] == ["emit", "ack"]
        assert len(actual_calls) == 1

    try:
        await _serve_protocol(server, exercise)
    finally:
        for worker in wake_workers:
            await asyncio.to_thread(worker.join)
        original._drop()
        if replacement is not None:
            replacement._drop()
    capsys.readouterr()


@pytest.mark.asyncio
async def test_accepted_mcp_worker_recovers_pending_http_wake_after_idle_retirement(
    client, monkeypatch, tmp_path, http_wake, capsys,
):
    from app.mcp import codex_desktop_bridge as lifecycle

    http, relay, registry, template, _, send, wake_workers = http_wake
    monkeypatch.setattr(bridge, "native_available", lambda: True)
    monkeypatch.setattr(bridge, "retained_directory", lambda **_kwargs: tmp_path)
    monkeypatch.setenv("PALLIUM_HOME", str(tmp_path))
    monkeypatch.setenv("PALLIUM_AGENT_REF", "codex")
    monkeypatch.setenv("CODEX_APP_TOOLS_PIPE_PATH", r"\\.\pipe\desktop-private")
    monkeypatch.setenv("PALLIUM_BASE_URL", "http://localhost:19836")
    monkeypatch.setenv("PALLIUM_CONTAINER_REF", SCOPE["container_ref"])
    service = bridge.RetainedService(template.directory)
    service.w, service.sid, service.current = template.w, template.sid, template.current
    registry.retained_service = service
    client.app.state.codex_wake_registry.retained_service = service
    epoch = service.epoch
    clients, workers, actual_calls, registrations = [], [], [], []
    enrolled = [threading.Event() for _ in range(4)]
    acquiring = [threading.Event() for _ in range(4)]
    release_acquisition = [threading.Event() for _ in range(4)]
    original_worker, native_client = lifecycle.InventoryWorker, bridge.NativeInventoryClient

    class Worker(original_worker):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            workers.append(self)

    class Handle(Peer):
        closes = 0

        def close(self):
            if self.handle is not None:
                self.closes += 1
                self.handle = None
                super().close()

    class SourceIO:
        unresolved = False
        closes = 0

        def __init__(self, source):
            self.source = source
            self.closed = threading.Event()

        def close(self):
            self.closes += 1
            assert service.source is self.source
            service._drop()
            self.source.close()
            service.source = None
            self.closed.set()

    class Native:
        retire = native_client.retire
        retired_service_exited = native_client.retired_service_exited
        dispose = native_client.dispose

        def __init__(self, _path, stop, *, retained, previous_manifest=None):
            assert retained and previous_manifest is None
            assert service.source is None, "old source channel was not settled"
            self.index, self.stop, self.w = len(clients), stop, service.w
            assert self.index < len(enrolled), "recovery created an extra candidate"
            if self.index:
                acquiring[self.index].set()
                assert release_acquisition[self.index].wait(5), "test did not release fresh acquisition"
            self.manifest = {"epoch": epoch, "pid": 30, "creation": "030"}
            self.peer, self.source = Handle(self.w, 30), Handle(self.w, 42)
            self.owner_handle, self.source_handle = self.peer, self.source
            self.server_source = Handle(self.w, 42)
            service.source = self.server_source
            self.io = self.source_io = SourceIO(self.server_source)
            self.unresolved, self.continuity, self.sequence = False, None, 0
            self.idle_entered, self.release_idle = threading.Event(), threading.Event()
            self.fail_idle = self.registered = False
            clients.append(self)

        def bootstrap_unchanged(self):
            return service.epoch == self.manifest["epoch"] and not service.stop_event.is_set()

        def service_current(self):
            assert self.peer is not None and self.peer.handle is not None
            return self.bootstrap_unchanged()

        def _exchange(self, verb, metadata=None):
            assert self.io is not None and not self.source_handle.closed
            self.sequence += 1
            request = {"version": 1, "verb": verb, "epoch": epoch, "sequence": self.sequence}
            if verb == "register":
                request.update(metadata, endpoint=os.environ["CODEX_APP_TOOLS_PIPE_PATH"],
                               continuity=self.continuity)
            result = service._process(request, self.server_source, self.sequence - 1, float("inf"))
            response = native_client._public(result)
            if "continuity" in result:
                response["continuity"] = result["continuity"]
            return response

        def ready(self):
            if self.registered:
                self.idle_entered.set()
                assert self.release_idle.wait(5), "test did not release idle readiness"
                if self.fail_idle:
                    raise bridge.ShadowUnavailable("deadline")
                if self.stop.is_set():
                    return {"status": "unavailable", "reason": "stopped"}
            return self._exchange("ready")

        def register(self, metadata):
            registrations.append((self.index, dict(metadata), self.continuity))
            result = self._exchange("register", dict(metadata))
            assert result["status"] == "registered"
            self.continuity = result["continuity"]
            self.registered = True
            enrolled[self.index].set()
            return result

    monkeypatch.setattr(lifecycle, "InventoryWorker", Worker)
    monkeypatch.setattr(bridge, "NativeInventoryClient", Native)

    class Client:
        def __init__(self, _ctx):
            pass

        async def relay_status(self, *args, **kwargs):
            actual_calls.append((args, kwargs))
            return {"payload": "", "deliveries": [], "payload_offset": 0,
                    "payload_total_chars": 0, "content_truncated": False, "next_offset": None}

    monkeypatch.setattr(mcp_server, "PalliumMcpClient", Client)
    server = mcp_server.create_server(
        lifespan=mcp_server._codex_retained_lifespan, codex_retained=True)
    events, desktops = [], []
    hook = _hook_runner(http, monkeypatch, "notLoaded", events, tmp_path)
    journey = http, relay, registry, service, None, send, wake_workers

    async def exercise(session):
        try:
            result = await session.call_tool("pallium_relay_status", {"message_id": "pending"},
                meta={"threadId": TARGET, "turnId": "accepted"})
            assert not result.isError and len(actual_calls) == 1
            assert await asyncio.to_thread(clients[0].idle_entered.wait, 3)
            proof = clients[0].continuity
            for cycle in range(3):
                retired = clients[cycle]
                desktop = service.custody
                assert desktop is not None and service.enrollment_diagnostics()["accepted"]
                desktops.append(desktop)
                # Fail the already-entered idle observation, after real caller admission.
                retired.fail_idle = True
                retired.release_idle.set()
                assert await asyncio.to_thread(retired.source_io.closed.wait, 3)
                assert service.custody is None and service.retained_registration is None
                assert desktop.closed
                message_id, payload = f"retained-idle-{cycle}", f"private-payload-東京-שלום-{cycle}"
                response = http.post("/relay/messages", json={
                    "sender_runtime": "claude-code", "sender_session_ref": "sender",
                    "recipient": f"codex:{TARGET}", "message_id": message_id, "payload": payload, **SCOPE})
                assert response.status_code == 200, response.text
                delivery_id = response.json()["deliveries"][0]["delivery_id"]
                recover(journey)
                pending, = http.get(f"/relay/messages/{message_id}", params=SCOPE).json()["deliveries"]
                assert pending["delivery_id"] == delivery_id
                assert pending["state"] == "pending" and pending["attempts"] == 0
                assert len(desktop.owners) == (0 if cycle == 0 else 1)
                assert [event[0] for event in events] == ["emit", "ack"] * cycle
                assert service.custody is None and service.retained_registration is None

                assert await asyncio.to_thread(acquiring[cycle + 1].wait, 3), "idle source did not reacquire"
                release_acquisition[cycle + 1].set()
                assert await asyncio.to_thread(enrolled[cycle + 1].wait, 3), "idle source did not reenroll"
                successor = clients[cycle + 1]
                assert await asyncio.to_thread(successor.idle_entered.wait, 3)
                assert len(clients) == cycle + 2 and len(actual_calls) == 1
                assert service.epoch == epoch and successor.continuity == proof
                assert retired.io is retired.source is retired.peer is None
                assert retired.source_io.closes == retired.source_handle.closes == 1
                assert retired.owner_handle.closes == retired.server_source.closes == 1
                assert desktop.closed and not retired.unresolved
                assert client.get("/status").json()["relay_wake"]["native_enrollment"]["state"] == "registered"

                desktop = service.custody
                assert desktop is not None
                completed = threading.Event()

                def on_owner(request):
                    try:
                        return hook(request["params"]["arguments"]["prompt"])
                    finally:
                        completed.set()

                desktop.on_owner = on_owner
                recover(journey, hook_completed=completed)
                delivered, = http.get(f"/relay/messages/{message_id}", params=SCOPE).json()["deliveries"]
                assert delivered["delivery_id"] == delivery_id
                assert delivered["state"] == "delivered" and delivered["attempts"] == 1
                assert [event[0] for event in events] == ["emit", "ack"] * (cycle + 1)
                assert payload in events[-2][2]
                assert payload in json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
                assert len(desktop.owners) == 1
                assert desktop.owners[0]["params"]["threadId"] == TARGET
                assert desktop.owners[0]["params"]["turnId"] == "accepted"
                recover(journey)
                assert len(desktop.owners) == 1 and len(events) == 2 * (cycle + 1)
                assert registry.reservations() == () and len(actual_calls) == 1
            assert registrations == [(index, {"thread_ref": TARGET, "turn_ref": "accepted"},
                                      None if index == 0 else proof) for index in range(4)]
        finally:
            for worker in workers:
                worker.stop_event.set()
            for native in clients:
                native.release_idle.set()
            for release in release_acquisition:
                release.set()
            for worker in workers:
                await asyncio.to_thread(worker._thread.join, 3)
                assert not worker._thread.is_alive(), "retained source worker did not settle"

    try:
        await _serve_protocol(server, exercise)
    finally:
        for worker in wake_workers:
            await asyncio.to_thread(worker.join, 5)
            assert not worker.is_alive(), "HTTP wake worker did not settle"
        service._drop()
    assert service.custody is None and not service.unresolved
    assert all(native.io is native.source is native.peer is None for native in clients)
    assert all(native.source_io.closes == native.source_handle.closes == native.owner_handle.closes == 1
               for native in clients)
    assert all(desktop.closed for desktop in desktops)
    capsys.readouterr()


@pytest.mark.asyncio
@pytest.mark.parametrize("restart_order", ["service-before-mcp", "mcp-before-service"])
async def test_fresh_mcp_request_enrolls_replacement_service_without_background_admission(
    monkeypatch, tmp_path, retained, restart_order,
):
    from app.mcp import codex_desktop_bridge as lifecycle

    template, _, _ = retained
    monkeypatch.setattr(bridge, "native_available", lambda: True)
    monkeypatch.setattr(bridge, "retained_directory", lambda **_kwargs: tmp_path)
    monkeypatch.setenv("PALLIUM_AGENT_REF", "codex")
    monkeypatch.setenv("CODEX_APP_TOOLS_PIPE_PATH", r"\\.\pipe\desktop-private")
    monkeypatch.setenv("PALLIUM_BASE_URL", "http://localhost:19836")
    monkeypatch.setenv("PALLIUM_CONTAINER_REF", SCOPE["container_ref"])

    def fresh_service(source):
        result = bridge.RetainedService(source.directory)
        result.w, result.sid = source.w, source.sid
        result.current, result.source = source.current, source.source
        return result

    original, replacement = fresh_service(template), fresh_service(template)
    active = [original]
    clients, exchanges, actual_calls, workers = [], [], [], []
    original_worker = lifecycle.InventoryWorker
    public_status = bridge.NativeInventoryClient._public

    class CapturingWorker(original_worker):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            workers.append(self)

    monkeypatch.setattr(lifecycle, "InventoryWorker", CapturingWorker)

    class Native:
        def __init__(self, *_args, **_kwargs):
            self.service = active[0]
            self.continuity = None
            self.sequence = 0
            self.unresolved = False
            self.disposals = 0
            clients.append(self)

        def _exchange(self, verb, metadata=None):
            self.sequence += 1
            request = {"version": 1, "verb": verb, "epoch": self.service.epoch,
                       "sequence": self.sequence}
            if verb == "register":
                request.update(metadata, endpoint=os.environ["CODEX_APP_TOOLS_PIPE_PATH"],
                               continuity=self.continuity)
            result = self.service._process(
                request, self.service.source, self.sequence - 1, float("inf"))
            exchanges.append((verb, metadata))
            if verb == "register" and result["status"] == "registered":
                self.continuity = result["continuity"]
            response = public_status(result)
            if "continuity" in result:
                response["continuity"] = result["continuity"]
            return response

        def ready(self):
            return self._exchange("ready")

        def register(self, metadata):
            return self._exchange("register", dict(metadata))

        def service_current(self):
            return self.service is active[0]

        def dispose(self):
            self.disposals += 1

    monkeypatch.setattr(bridge, "NativeInventoryClient", Native)

    class Client:
        def __init__(self, _ctx):
            pass

        async def relay_status(self, *args, **kwargs):
            actual_calls.append((args, kwargs))
            return {"payload": "", "deliveries": [], "payload_offset": 0,
                    "payload_total_chars": 0, "content_truncated": False, "next_offset": None}

    monkeypatch.setattr(mcp_server, "PalliumMcpClient", Client)
    if restart_order == "service-before-mcp":
        original._drop()
        active[0] = replacement
    server = mcp_server.create_server(
        lifespan=mcp_server._codex_retained_lifespan, codex_retained=True)

    async def exercise(session):
        assert workers and clients == []
        assert replacement.enrollment_diagnostics()["accepted"] is False
        if restart_order == "mcp-before-service":
            original._drop()
            active[0] = replacement
        assert clients == [], "a replacement service was enrolled before an actual MCP request"
        result = await session.call_tool("pallium_relay_status", {"message_id": "fresh"},
            meta={"threadId": TARGET, "turnId": "fresh-request"})
        assert not result.isError
        assert replacement.enrollment_diagnostics()["accepted"]
        assert replacement.custody is not None

    try:
        await _serve_protocol(server, exercise)
    finally:
        original._drop()
        replacement._drop()

    assert len(clients) == 1 and clients[0].service is replacement
    assert exchanges[:2] == [("ready", None), ("register", {
        "thread_ref": TARGET, "turn_ref": "fresh-request"})]
    assert all(exchange == ("ready", None) for exchange in exchanges[2:])
    assert len(actual_calls) == 1
@pytest.mark.parametrize("fault", ["start", "stop", None])
def test_retained_service_failure_keeps_existing_http_lifecycle_live(monkeypatch, request, caplog, fault):
    calls = []
    class Worker:
        def stop(self):
            calls.append("stop")
            if fault == "stop":
                raise RuntimeError("private-shutdown-sentinel")
    def start():
        calls.append("start")
        if fault == "start":
            raise RuntimeError("private-startup-sentinel")
        return Worker()
    monkeypatch.setattr(bridge, "start_retained_service", start)
    with request.getfixturevalue("client") as http:
        for path in ("/health", "/status", "/debug/queue/health"):
            assert http.get(path).status_code == 200
        registry = http.app.state.codex_wake_registry
    assert registry.retained_service is None
    assert calls == (["start"] if fault == "start" else ["start", "stop"])
    assert "private-" not in caplog.text


@pytest.mark.parametrize("explicit_stop", [False, True])
@pytest.mark.parametrize("escape_cleanup", [False, True])
@pytest.mark.parametrize("broken_callback", [False, True])
def test_terminal_listener_notifies_only_after_unwind(
    tmp_path, monkeypatch, explicit_stop, escape_cleanup, broken_callback,
):
    events = []
    fault = RuntimeError("private-source-loop-fault")
    close_fault = RuntimeError("private-cleanup-fault")
    service = bridge.RetainedService(tmp_path)
    retained_resources = []
    notification_states = []
    monkeypatch.setattr(bridge, "_retained", retained_resources)

    def native():
        events.append("native")
        raise fault

    def drop():
        events.append("drop")
        if escape_cleanup:
            raise close_fault

    def notify():
        notification_states.append((events[-1], service._terminal_failure))
        events.append("notify")
        if broken_callback:
            raise RuntimeError("private-callback-fault")

    monkeypatch.setattr(bridge, "_native", native)
    monkeypatch.setattr(service, "_drop", drop)
    service._on_terminal = notify
    if explicit_stop:
        service.stop()
        assert service._explicit_stop.is_set() and service.stop_event.is_set()
        events.clear()
    for _ in range(2):
        if escape_cleanup:
            with pytest.raises(RuntimeError) as caught:
                service._run()
            assert caught.value is close_fault
        else:
            service._run()
    assert events.count("notify") == (0 if explicit_stop else 1)
    assert notification_states == ([] if explicit_stop else [("drop", True)])
    assert service._terminal_failure
    if escape_cleanup:
        assert service.unresolved
        assert retained_resources == [(service, close_fault), (service, close_fault)]
        assert close_fault.__traceback__ is not None


def test_terminal_notification_survives_diagnostic_invalidation_failure(tmp_path, monkeypatch):
    service = bridge.RetainedService(tmp_path)
    fault = RuntimeError("private-cleanup-fault")
    notifications = []
    monkeypatch.setattr(bridge, "_retained", [])
    monkeypatch.setattr(bridge, "_native", lambda: (_ for _ in ()).throw(fault))
    monkeypatch.setattr(service, "_drop", lambda: (_ for _ in ()).throw(fault))
    monkeypatch.setattr(service, "_invalidate_enrollment_diagnostics",
                        lambda: (_ for _ in ()).throw(ValueError("private-diagnostic-fault")))
    service._on_terminal = lambda: notifications.append(True)
    with pytest.raises(RuntimeError) as caught:
        service._run()
    assert caught.value is fault and service.unresolved and notifications == [True]



@pytest.mark.parametrize("base_url,port", [("http://localhost:19836", 19836),
    ("http://127.0.0.1:19837/", 19837), ("http://[::1]:24680", 24680)])
def test_configured_local_port_selects_exact_private_service(base_url, port):
    path = bridge.retained_bootstrap_path(base_url)
    assert path == bridge.retained_directory(port=port) / "active.json"
    assert path != bridge.retained_directory(port=port + 1) / "active.json"


@pytest.mark.parametrize("base_url", [None, "", "http://localhost", "https://localhost:19836",
    "http://remote.example:19836", "http://localhost.remote.example:19836",
    "http://user@localhost:19836", "http://localhost:19836/api", "http://localhost:19836?x=1",
    "http://localhost:19836#x", "http://localhost:0", "http://localhost:65536",
    " http://localhost:19836", "http://localhost:invalid",
    "http://local\nhost:19836", "http://local\thost:19836", "http://local\rhost:19836"])
def test_unbound_or_remote_mcp_cannot_enroll_local_custody(base_url):
    with pytest.raises(bridge.ShadowUnavailable):
        bridge.retained_bootstrap_path(base_url)


@pytest.mark.parametrize("port", [None, True, 0, 65536, "19836"])
def test_invalid_actual_service_port_never_publishes_custody(port):
    with pytest.raises(bridge.ShadowUnavailable):
        bridge.retained_directory(port=port)

@pytest.mark.asyncio
@pytest.mark.parametrize("request_metadata", [False, True])
async def test_retained_lifespan_waits_for_fresh_caller_before_acquiring_source_slot(monkeypatch, tmp_path, request_metadata):
    from app.mcp import codex_desktop_bridge as lifecycle
    calls = []
    connected = threading.Event()
    class Native:
        def __init__(self, path, stop, *, retained):
            assert retained
            calls.append("connect")
            connected.set()
        def ready(self):
            calls.append("ready")
            return {"status": "ready", "reason": "ready"}
        def register(self, metadata):
            calls.append(("register", dict(metadata)))
            return {"status": "registered", "reason": "ok"}
        def dispose(self):
            calls.append("dispose")
    monkeypatch.setattr(bridge, "NativeInventoryClient", Native)
    monkeypatch.setattr(bridge, "retained_directory", lambda **kwargs: tmp_path)
    monkeypatch.setenv("PALLIUM_BASE_URL", "http://localhost:19836")
    monkeypatch.setenv("CODEX_APP_TOOLS_PIPE_PATH", "private")
    metadata = {"thread_ref": "actual-source", "turn_ref": "fresh-turn"}
    async with lifecycle.retained_lifespan(None) as state:
        worker = state["codex_retained"]
        assert not await asyncio.to_thread(connected.wait, .15)
        assert calls == []
        if request_metadata:
            result = await asyncio.wait_for(worker.register(metadata), .5)
            assert result["status"] == "registered"
            assert calls == ["connect", "ready", ("register", metadata)]
    assert not worker._thread.is_alive()
    assert calls == (["connect", "ready", ("register", metadata), "dispose"] if request_metadata else [])

@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["open", "ready"])
async def test_retained_first_caller_completes_when_native_startup_fails(monkeypatch, failure):
    from app.mcp import codex_desktop_bridge as lifecycle
    calls = []
    class Native:
        def __init__(self, path, stop, *, retained):
            calls.append("connect")
            if failure == "open":
                raise RuntimeError("private-native-failure")
        def ready(self):
            return {"status": "unavailable"}
        def register(self, metadata):
            pytest.fail("failed startup must not register")
        def dispose(self):
            calls.append("dispose")
    monkeypatch.setattr(bridge, "NativeInventoryClient", Native)
    monkeypatch.setenv("CODEX_APP_TOOLS_PIPE_PATH", "private")
    worker = lifecycle.InventoryWorker(Path("private-bootstrap"), retained=True)
    try:
        result = await asyncio.wait_for(worker.register({"thread_ref": "source", "turn_ref": "actual-turn"}), .5)
        assert result["status"] == "unavailable"
    finally:
        await worker.stop()
    assert not worker._thread.is_alive()
    assert calls == (["connect"] if failure == "open" else ["connect", "dispose"])

@pytest.mark.parametrize("wake", [None, "1"])
@pytest.mark.parametrize("capability", [False, True])
@pytest.mark.parametrize("transport", ["stdio", "streamable-http"])
def test_retained_startup_diagnostic_reports_gate_without_private_values(monkeypatch, capsys, wake, capability, transport):
    monkeypatch.setattr(mcp_server.sys, "platform", "win32")
    monkeypatch.setenv("PALLIUM_AGENT_REF", "codex")
    monkeypatch.setenv("PALLIUM_MCP_TRANSPORT", transport)
    monkeypatch.delenv("PALLIUM_CODEX_BRIDGE_MODE", raising=False)
    if wake:
        monkeypatch.setenv("PALLIUM_CODEX_AUTOMATIC_WAKE", wake)
    else:
        monkeypatch.delenv("PALLIUM_CODEX_AUTOMATIC_WAKE", raising=False)
    if capability:
        monkeypatch.setenv("CODEX_APP_TOOLS_PIPE_PATH", "private-capability-sentinel")
    else:
        monkeypatch.delenv("CODEX_APP_TOOLS_PIPE_PATH", raising=False)
    options = {}
    monkeypatch.setattr(mcp_server, "create_server", lambda **kwargs: (
        options.update(kwargs) or SimpleNamespace(run=lambda **kwargs: None)))
    mcp_server.main()
    diagnostic = capsys.readouterr().err
    enabled = transport == "stdio" and capability
    assert options.get("codex_retained", False) == enabled
    expected = (f"Pallium Codex bridge inert: retained-{'enabled' if enabled else 'disabled'}\n" if transport == "stdio" else "")
    if transport == "stdio" and not capability:
        expected += "Pallium Codex bridge inert: retained-no-host-pipe\n"
    assert diagnostic == expected
    assert "private-capability-sentinel" not in diagnostic


@pytest.mark.parametrize("mode", ["inert", "shadow", "inventory"])
def test_default_retained_detection_preserves_explicit_finite_modes(monkeypatch, mode):
    monkeypatch.setattr(mcp_server.sys, "platform", "win32")
    monkeypatch.setenv("PALLIUM_AGENT_REF", "codex")
    monkeypatch.setenv("CODEX_APP_TOOLS_PIPE_PATH", "private-capability-sentinel")
    monkeypatch.setenv("PALLIUM_CODEX_BRIDGE_MODE", mode)
    assert not mcp_server._codex_retained_enabled("stdio")


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_retained_service_default_is_windows_only_without_enablement_flag(monkeypatch, platform):
    monkeypatch.setattr(bridge.sys, "platform", platform)
    monkeypatch.delenv("PALLIUM_CODEX_AUTOMATIC_WAKE", raising=False)
    assert bridge.retained_wake_enabled() == (platform == "win32")


@pytest.mark.parametrize("image", ["Codex.exe", "ChatGPT.exe"])
def test_registration_accepts_supported_actual_pipe_server_ancestor_image(retained, monkeypatch, image):
    checked = []
    def process_image(w, handle):
        checked.append(handle)
        return str(Path("C:/Apps") / image), "1.2.3.4"
    monkeypatch.setattr(bridge, "_process_image", process_image)
    service, desktop = register(retained)
    assert service.custody is desktop and service.read_tool and service.owner_tool_before
    assert checked == [40]
    assert desktop.owners == []


@pytest.mark.parametrize("image", ["Other.exe", "Codex.exe.bak", "ChatGPT.exe.bak"])
def test_registration_rejects_wrong_or_spoofed_pipe_server_image(retained, monkeypatch, image):
    service, request, natives = retained
    monkeypatch.setattr(bridge, "_process_image", lambda *args: (str(Path("C:/Apps") / image), "1.2.3.4"))
    with pytest.raises(bridge.ShadowUnavailable):
        service._process(request, service.source, 0, float("inf"))
    assert service.custody is None and service.ancestors == []
    assert natives[0].closed and natives[0].owners == []


@pytest.mark.parametrize(
    ("fault", "force_release_refusal"),
    [(fault, False) for fault in (
        "success-int", "missing-success", "old-mcp", "old-mcp-error",
        "failed-missing-items", "failed-empty-items", "failed-extra-items", "failed-wrong-item",
        "failed-nonstring-text", "failed-public-content", "failed-public-iserror-false",
        "failed-wrong-id", "failed-wrong-version", "empty-items",
        "extra-items", "wrong-item", "nonstring-text", "rpc-error", "wrong-id", "wrong-version",
    )] + [("wrong-version", True)],
)
def test_native_state_read_contract_failure_releases_without_transport(
    http_wake, monkeypatch, fault, force_release_refusal, client,
):
    import traceback
    from tests.codex_wake_setup import relay_prerequisite_clock

    http, relay, registry, service, desktop, send, _ = http_wake
    pallium_service = client.app.state.pallium_service
    executor = client.app.state.relay_trace_writer._executor
    original_trace_job = client.app.state.relay_trace_writer._run
    trace_jobs = []

    def observed_trace_job(writer, event):
        job = {"stage": event.get("stage"), "state": "running"}
        trace_jobs.append(job)
        def observed_writer(actual_event):
            try:
                return writer(actual_event)
            except Exception as exc:
                job["error_type"] = type(exc).__name__
                raise
        try:
            return original_trace_job(observed_writer, event)
        finally:
            job["state"] = "finished"

    monkeypatch.setattr(client.app.state.relay_trace_writer, "_run", observed_trace_job)
    original_read = desktop.read
    def read(deadline):
        envelope = original_read(deadline)
        if desktop.writes[-1].get("params", {}).get("tool") != "read_thread":
            return envelope
        result = envelope["result"]
        item = result["contentItems"][0]
        results = {
            "success-int": {**result, "success": 1},
            "missing-success": {"contentItems": [item]},
            "old-mcp": {"success": True, "content": [{"type": "text", "text": item["text"]}]},
            "old-mcp-error": {"success": False, "isError": True,
                              "content": [{"type": "text", "text": "private native failure"}]},
            "failed-missing-items": {"success": False},
            "failed-empty-items": {"success": False, "contentItems": []},
            "failed-extra-items": {"success": False, "contentItems": [item, item]},
            "failed-wrong-item": {"success": False, "contentItems": [{**item, "type": "text"}]},
            "failed-nonstring-text": {"success": False, "contentItems": [{**item, "text": {}}]},
            "failed-public-content": {"success": False, "contentItems": [item], "content": []},
            "failed-public-iserror-false": {"success": False, "contentItems": [item], "isError": False},
            "empty-items": {"success": True, "contentItems": []},
            "extra-items": {"success": True, "contentItems": [item, item]},
            "wrong-item": {"success": True, "contentItems": [{**item, "type": "text"}]},
            "nonstring-text": {"success": True, "contentItems": [{**item, "text": {}}]},
        }
        if fault in {"wrong-id", "failed-wrong-id"}:
            if fault == "failed-wrong-id":
                envelope["result"] = {**result, "success": False}
            envelope["id"] += 1
        elif fault in {"wrong-version", "failed-wrong-version"}:
            if fault == "failed-wrong-version":
                envelope["result"] = {**result, "success": False}
            envelope["jsonrpc"] = "1.0"
        elif fault in results:
            envelope["result"] = results[fault]
        elif fault == "rpc-error":
            envelope["error"] = {"code": -1}
        elif fault == "wrong-id":
            envelope["id"] += 1
        else:
            envelope["jsonrpc"] = "1.0"
        return envelope
    monkeypatch.setattr(desktop, "read", read)
    release_results, release_errors, release_attempts = [], [], []
    original_transition = relay.codex_wake_transition
    original_release = registry.release_generation
    refusal_injected = [False]
    reserved = False

    def transition(operation, **kwargs):
        nonlocal reserved
        if operation == "reserve":
            assert not reserved and kwargs["values"]["session_ref"] == TARGET
            reserved = True
            with relay_prerequisite_clock(monkeypatch):
                return original_transition(operation, **kwargs)
        if operation == "release" and force_release_refusal and not refusal_injected[0]:
            refusal_injected[0] = True
            error = ImmediateTransactionBusyError(
                "database is locked (immediate transaction retry exhausted)",
                acquisition_stage="setup_deadline",
            )
            release_errors.append(type(error))
            raise error
        try:
            return original_transition(operation, **kwargs)
        except Exception as exc:
            if operation == "release":
                release_errors.append(type(exc))
            raise

    def release(reservation):
        release_attempts.append(reservation)
        result = original_release(reservation)
        release_results.append(result)
        return result

    monkeypatch.setattr(relay, "codex_wake_transition", transition)
    monkeypatch.setattr(registry, "release_generation", release)
    delivery = send()
    assert reserved
    assert not force_release_refusal or refusal_injected[0]
    assert service.retained_registration is None
    if (
        release_results == [False]
        and release_errors
        and all(error_type is ImmediateTransactionBusyError for error_type in release_errors)
    ):
        reservations = registry.reservations()
        assert len(release_attempts) == 1 and reservations == (release_attempts[0],)
        assert reservations[0].outcome == "prepared"
        assert reservations[0].delivery_id == delivery["delivery_id"]
        assert desktop.owners == []
        response = http.get("/relay/messages/retained-journey", params=SCOPE)
        assert response.status_code == 200, response.text
        pending = response.json()["deliveries"][0]
        assert pending["delivery_id"] == delivery["delivery_id"]
        assert pending["state"] == "pending" and pending["attempts"] == 0
        recover(http_wake)
        assert registry.reservations() == () and desktop.owners == []
    else:
        assert release_results == [True] and release_errors == []
        assert desktop.owners == [] and registry.reservations() == ()
    sentinel = executor.submit(lambda: None)
    try:
        sentinel.result(timeout=2)
    except TimeoutError as exc:
        frames = sys._current_frames()
        diagnostics = {
            "sentinel_running": sentinel.running(), "sentinel_done": sentinel.done(),
            "queued": executor._work_queue.qsize(), "jobs": [job.copy() for job in trace_jobs[-8:]],
            "alive_trace_threads": sum(thread.is_alive() and thread.name.startswith("relay-trace")
                                       for thread in threading.enumerate()),
            "owned_threads": [{
                "name": thread.name, "ident": thread.ident, "alive": thread.is_alive(),
                "stack": traceback.format_stack(frames[thread.ident], limit=12)
                if thread.ident in frames else [],
            } for thread in tuple(executor._threads)],
        }
        raise TimeoutError(diagnostics) from exc
    response = http.get("/relay/messages/retained-journey", params=SCOPE)
    assert response.status_code == 200, (response.status_code, response.text, dict(response.headers))
    delivery = response.json()["deliveries"][0]
    assert delivery["state"] == "pending" and delivery["attempts"] == 0
