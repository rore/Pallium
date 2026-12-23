"""Attach bounded GC correlation to the existing first-failure reporter."""

import gc
import threading
import time
from collections import deque
from contextlib import ExitStack, contextmanager

import pytest

from core.errors import ImmediateTransactionBusyError
from relay_first_failure_observer import (
    _TRACE,
    observe,
    pytest_runtest_makereport as report_first_failure,
    pytest_runtest_protocol,
)


def watch_acquisition(storage, patch, trace, fixture):
    lock = threading.RLock()
    recent = deque(maxlen=32)
    current = None
    evictions = unmatched_stops = attempts = 0
    samples = deque(maxlen=12)
    result = {"fixture": fixture, "attempts": 0, "refusals": 0}
    trace.setdefault("acquisition", []).append(result)

    def collect(phase, info):
        nonlocal current, evictions, unmatched_stops
        with lock:
            if phase == "start":
                current = (time.perf_counter_ns(), time.thread_time_ns(),
                           threading.get_ident(), info["generation"])
            elif current is None:
                unmatched_stops += 1
            else:
                wall, cpu, thread, generation = current
                evictions += len(recent) == recent.maxlen
                recent.append((wall, time.perf_counter_ns(), thread, generation,
                               time.thread_time_ns() - cpu))
                current = None

    def record(attempt, thread, start, end, cpu, failure):
        with lock:
            events = list(recent)
            active = current
            lost = evictions
            unmatched = unmatched_stops
        if active is not None:
            wall, _, gc_thread, generation = active
            events.append((wall, None, gc_thread, generation, None))
        row = {
            "attempt": attempt, "thread": thread, "start_ns": start, "end_ns": end,
            "thread_cpu_ns": cpu, "failure": failure, "gc_ring_evictions": lost,
            "gc_unmatched_stops": unmatched,
            "gc_history_may_be_truncated": bool(lost and events and events[0][0] > start),
            "gc": [
                {"start_ns": a, "end_ns": b, "thread": t, "generation": g,
                 "same_thread": t == thread, "partial": b is None,
                 "overlap_ns": min(b if b is not None else end, end) - max(a, start),
                 "whole_collection_cpu_ns": used}
                for a, b, t, g, used in events if a < end and (b is None or b > start)
            ],
        }
        with lock:
            if failure is not None:
                result["refusals"] += 1
                result.setdefault("first_refusal", row)
                samples.append(row)
                result["recent_refusals"] = list(samples)
            old = result.get("slowest")
            if old is None or end - start > old["end_ns"] - old["start_ns"]:
                result["slowest"] = row

    original = storage._begin_relay_immediate

    @contextmanager
    def observed(*args, **kwargs):
        nonlocal attempts
        with ExitStack() as stack:
            with lock:
                attempts += 1
                attempt = result["attempts"] = attempts
            failure = None
            thread = threading.get_ident()
            start, cpu = time.perf_counter_ns(), time.thread_time_ns()
            try:
                session = stack.enter_context(original(*args, **kwargs))
            except BaseException as exc:
                failure = "acquisition_error"
                try:
                    stage = getattr(exc, "acquisition_stage", None)
                    if type(stage) is str and stage in ImmediateTransactionBusyError.ACQUISITION_STAGES:
                        failure = stage
                except BaseException:
                    pass
                raise
            finally:
                try:
                    end = time.perf_counter_ns()
                    if failure is not None or end - start >= 100_000_000:
                        record(attempt, thread, start, end, time.thread_time_ns() - cpu, failure)
                except Exception as exc:
                    result["observer_error"] = type(exc).__name__
            yield session

    patch.setattr(storage, "_begin_relay_immediate", observed)
    gc.callbacks.append(collect)
    return collect


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup(fixturedef, request):
    client = yield
    trace = request.node.stash.get(_TRACE, None)
    if fixturedef.argname != "client" or trace is None:
        return client
    patch = pytest.MonkeyPatch()
    request.addfinalizer(patch.undo)
    try:
        storage = client.app.state.pallium_service._storage
        if hasattr(storage, "_relay_engine"):
            observe(storage, patch, trace)
            fixture = trace["attached"] + 1
            callback = watch_acquisition(storage, patch, trace, fixture)
            request.addfinalizer(lambda: gc.callbacks.remove(callback))
            trace["attached"] = fixture
    except Exception as exc:
        patch.undo()
        trace["observer_error"] = type(exc).__name__
    return client


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    trace = item.stash.get(_TRACE, None)
    if trace is not None:
        trace["nodeid"] = item.nodeid
        trace["worker"] = item.config.workerinput["workerid"] if hasattr(item.config, "workerinput") else "serial"
        trace["coverage"] = "client body" if trace["attached"] else "client not observed"
    return (yield from report_first_failure(item, call))
