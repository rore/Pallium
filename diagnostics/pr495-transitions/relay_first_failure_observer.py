"""Bounded, test-only timing retained for failures in the full CI selection."""

import json
import os
import threading
import time
from collections import deque
from contextlib import contextmanager
from itertools import count
from pathlib import Path

import pytest


_TRACE = pytest.StashKey()
_REPORTS = count()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item):
    trace = {"attached": 0, "last": deque(maxlen=24), "slowest": {}, "failures": []}
    item.stash[_TRACE] = trace
    try:
        return (yield)
    finally:
        del item.stash[_TRACE]
        if trace["failures"]:
            try:
                result = Path(os.environ["RELAY_WRITER_RESULTS"])
                result.mkdir(parents=True, exist_ok=True)
                output = result / trace["artifact"]
                output.write_text(json.dumps({**trace, "last": list(trace["last"])}), encoding="utf-8")
            except (KeyError, OSError) as error:
                terminal = item.config.pluginmanager.get_plugin("terminalreporter")
                if terminal is not None:
                    terminal.write_line(f"Bounded Relay observer could not save the artifact: {type(error).__name__}")


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup(fixturedef, request):
    client = yield
    trace = request.node.stash.get(_TRACE, None)
    if fixturedef.argname != "client" or trace is None:
        return client
    patch = pytest.MonkeyPatch()
    try:
        storage = client.app.state.pallium_service._storage
        if hasattr(storage, "_relay_engine"):
            observe(storage, patch, trace)
            trace["attached"] += 1
            request.addfinalizer(patch.undo)
    except Exception as error:
        patch.undo()
        trace["observer_error"] = type(error).__name__
    return client


def observe(storage, patch, trace):
    from sqlalchemy.engine import Connection, Result
    from sqlalchemy.sql.elements import TextClause

    engine = storage._relay_engine
    session_class = storage._relay_session_factory.class_
    active = threading.local()
    update_lock = threading.Lock()

    @contextmanager
    def measure(phase):
        parent = getattr(active, "phase", None)
        active.phase = phase
        wall, cpu = time.perf_counter_ns(), time.thread_time_ns()
        try:
            yield
        finally:
            end = time.perf_counter_ns()
            row = {"phase": phase, "parent": parent, "end_ns": end,
                   "wall_ns": end - wall, "thread_cpu_ns": time.thread_time_ns() - cpu}
            active.phase = parent
            key = f"{parent or 'root'}/{phase}"
            with update_lock:
                trace["last"].append(row)
                if row["wall_ns"] > trace["slowest"].get(key, {"wall_ns": -1})["wall_ns"]:
                    trace["slowest"][key] = row

    def wrap(owner, name, phase, enabled=lambda *_a, **_k: True):
        original = getattr(owner, name)

        def observed(*args, **kwargs):
            if enabled(*args, **kwargs):
                with measure(phase):
                    return original(*args, **kwargs)
            return original(*args, **kwargs)

        patch.setattr(owner, name, observed)

    def inside_observed_call(*_args, **_kwargs):
        return getattr(active, "phase", None) is not None

    def relay_setup_pragma(conn, statement, *_args, **_kwargs):
        return (conn.engine is engine and type(statement) is TextClause
                and statement.text.startswith("PRAGMA busy_timeout="))

    wrap(session_class, "connection", "session_connection", lambda session, *_a, **_k: session.bind is engine)
    wrap(engine.pool, "connect", "pool_checkout", inside_observed_call)
    wrap(engine.dialect, "connect", "driver_connect", inside_observed_call)
    wrap(Connection, "execute", "busy_timeout_pragma", relay_setup_pragma)
    wrap(storage, "_opencode_binding", "opencode_binding")
    wrap(storage, "relay_pending_candidate", "pending_candidate")
    wrap(session_class, "execute", "orm_execute", inside_observed_call)
    wrap(engine.dialect, "do_execute", "driver_execute", inside_observed_call)
    wrap(Result, "one_or_none", "row_materialization", inside_observed_call)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    if report.failed:
        trace = item.stash.get(_TRACE, None)
        if trace is not None:
            if "artifact" not in trace:
                worker = os.environ.get("PYTEST_XDIST_WORKER", "serial")
                trace["artifact"] = f"first-failure-{worker}-{next(_REPORTS)}.json"
            trace["failures"].append(report.when)
            report.sections.append(("bounded Relay observer", trace["artifact"]))
    return report
