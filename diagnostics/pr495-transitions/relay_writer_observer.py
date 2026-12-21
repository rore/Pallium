"""Diagnostic-only timing for the two original required-CI failure nodes."""

import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest


SETUP = (
    "tests/test_opencode_wake_on_send.py::"
    "test_a_quiet_chat_can_pass_to_another_window_and_the_old_owner_is_then_refused"
)
BINDING = (
    "tests/test_relay_capacity_isolation.py::"
    "test_shared_wake_admission_preserves_ack_under_poll_and_projection[True-projection-semantic]"
)


@pytest.fixture(autouse=True)
def observe_original_writer_failure(request):
    if request.node.nodeid not in (SETUP, BINDING):
        yield
        return

    client = request.getfixturevalue("client")
    storage = client.app.state.pallium_service._storage
    monkeypatch = request.getfixturevalue("monkeypatch")
    engine = storage._relay_engine
    dialect = engine.dialect
    session_class = storage._relay_session_factory.class_
    active = threading.local()
    observations = []
    overflow = False

    @contextmanager
    def measure(phase, *, root=False):
        nonlocal overflow
        parent = getattr(active, "event", None)
        if parent is None and not root:
            yield
            return
        if len(observations) >= 128:
            overflow = True
            yield
            return
        event = {"phase": phase, "index": len(observations),
                 "parent": None if parent is None else parent["index"]}
        observations.append(event)
        active.event = event
        wall, cpu = time.perf_counter_ns(), time.thread_time_ns()
        try:
            yield
        finally:
            event["wall_ns"] = time.perf_counter_ns() - wall
            event["thread_cpu_ns"] = time.thread_time_ns() - cpu
            active.event = parent

    if request.node.nodeid == SETUP:
        connection, checkout, connect = session_class.connection, engine.pool.connect, dialect.connect

        def observe_connection(session, *args, **kwargs):
            if session.bind is engine:
                with measure("session_connection", root=True):
                    return connection(session, *args, **kwargs)
            return connection(session, *args, **kwargs)

        def observe_checkout(*args, **kwargs):
            with measure("pool_checkout"):
                return checkout(*args, **kwargs)

        def observe_connect(*args, **kwargs):
            with measure("driver_connect"):
                return connect(*args, **kwargs)

        monkeypatch.setattr(session_class, "connection", observe_connection)
        monkeypatch.setattr(engine.pool, "connect", observe_checkout)
        monkeypatch.setattr(dialect, "connect", observe_connect)
    else:
        from sqlalchemy.engine import Result

        binding, execute = storage._opencode_binding, session_class.execute
        driver, materialize = dialect.do_execute, Result.one_or_none

        def observe_binding(session, *args, **kwargs):
            operation = "other"
            if kwargs.get("enrollment"):
                operation = "enroll"
            elif kwargs.get("reacquire"):
                operation = "poll"
            with measure(f"binding_{operation}", root=True):
                return binding(session, *args, **kwargs)

        def observe_execute(session, *args, **kwargs):
            with measure("orm_execute"):
                return execute(session, *args, **kwargs)

        def observe_driver(*args, **kwargs):
            with measure("driver_execute"):
                return driver(*args, **kwargs)

        def observe_materialize(result):
            with measure("row_materialization"):
                return materialize(result)

        monkeypatch.setattr(storage, "_opencode_binding", observe_binding)
        monkeypatch.setattr(session_class, "execute", observe_execute)
        monkeypatch.setattr(dialect, "do_execute", observe_driver)
        monkeypatch.setattr(Result, "one_or_none", observe_materialize)
    try:
        yield
    finally:
        result = Path(os.environ["RELAY_WRITER_RESULTS"])
        result.mkdir(parents=True, exist_ok=True)
        arm = "connection" if request.node.nodeid == SETUP else "binding"
        worker = os.environ.get("PYTEST_XDIST_WORKER", "serial")
        (result / f"{arm}-{worker}.json").write_text(
            json.dumps({"python": sys.version.split()[0], "overflow": overflow,
                        "spans": observations}), encoding="utf-8"
        )
