from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
import gc
from itertools import count
import os
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.dependencies import models as fastapi_models
from fastapi.testclient import TestClient

from app.config import AppConfig, SemanticPackageConfig
from app.main import create_app
from tests.config_helpers import DEMO_SEMANTIC_PACKAGES


class _FullCollectionsBetweenTests:
    """A full collection walks every live object of the worker: seconds, late in a hosted run.

    Started inside a test it stops a Relay request past its deadline, so none starts there.
    """

    def __init__(self):
        self.started = count(1)

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_protocol(self, item):
        number = next(self.started)
        if number == 1:  # Here, so a process that only hands tests to workers keeps its own setting.
            native = gc.get_threshold()
            gc.set_threshold(*native[:2], 2**31 - 1)
            item.config.add_cleanup(lambda: gc.set_threshold(*native))
        if number % 50 == 0:
            gc.collect()
        return (yield)


def pytest_configure(config: pytest.Config) -> None:
    # Only the hosted suites run long enough to need this, and only these versions were measured.
    if os.environ.get("GITHUB_ACTIONS") == "true" and sys.version_info[:2] in ((3, 12), (3, 13)):
        config.pluginmanager.register(_FullCollectionsBetweenTests())


@pytest.fixture()
def test_db_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'test.db'}"


@pytest.fixture()
def client(test_db_url: str, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Iterator[TestClient]:
    from app import main as app_main

    monkeypatch.setattr("app.dependencies.schedule_codex_relay_wake", lambda *_args, **_kwargs: None)
    from storage.vector_index import VectorIndexConfig
    from storage.sqlite import SQLiteStorageProvider
    storages = []
    original_storage = app_main.build_storage_provider

    def owned_storage(*args, **kwargs):
        storage = original_storage(*args, **kwargs)
        storages.append(storage)
        return storage

    # Capture early metrics storage without starting the application's lifespan.
    with monkeypatch.context() as construction:
        construction.setattr(app_main, "build_storage_provider", owned_storage)
        app = create_app(
            AppConfig(
                storage_backend="sqlite",
                sqlite_url=test_db_url,
                default_use_case="demo_agent_memory",
                semantic_packages=DEMO_SEMANTIC_PACKAGES,
                vector_index=VectorIndexConfig(enabled=False),
            )
        )
    service = app.state.pallium_service
    if os.environ.get("GITHUB_ACTIONS") == "true" and isinstance(service._storage, SQLiteStorageProvider):
        from tests.codex_wake_setup import observe_relay_acquisition_failures, relay_acquisition_split_enabled

        split = relay_acquisition_split_enabled(request.node.nodeid)
        observe_relay_acquisition_failures(service._storage, monkeypatch, split=split)
        if split:
            request.node.user_properties.append(("relay_acquisition_split", "armed"))
    if all(storage is not service._storage for storage in storages):
        storages.append(service._storage)
    http = TestClient(app)
    with ExitStack() as cleanup:
        # FastAPI's classifier caches can retain route closures and their apps.
        # Register first so the caches are cleared after the app closes.
        for name in (
            "_is_gen_callable_cached",
            "_is_async_gen_callable_cached",
            "_is_coroutine_callable_cached",
        ):
            cache_clear = getattr(getattr(fastapi_models, name, None), "cache_clear", None)
            if callable(cache_clear):
                cleanup.callback(cache_clear)
        for storage in reversed(storages):
            cleanup.callback(storage.close)
        cleanup.callback(service.close)
        trace_writer = getattr(app.state, "relay_trace_writer", None)
        if trace_writer is not None:
            cleanup.callback(trace_writer.close)
        cleanup.callback(app.state._wait_for_operations)
        cleanup.callback(http.close)
        yield http


@pytest.fixture()
def drain_queue():
    def _drain(client: TestClient, **kwargs):
        return client.app.state.pallium_service.drain_processing_queue(worker_id="test-worker", **kwargs)

    return _drain

@pytest.fixture()
def relay_admission_clock(request, monkeypatch):
    """Model explicit prerequisites; optionally audit their known admission count."""
    from storage import sqlite_queue

    native_time = sqlite_queue.time
    owner = threading.get_ident()
    active = False
    mode = getattr(request, "param", None)

    @contextmanager
    def admission_scope(storage, *, expected_admissions=None):
        nonlocal active
        assert threading.get_ident() == owner
        assert not active, "semantic admission scopes must not overlap"
        assert sqlite_queue.time is native_time
        if mode == "native":
            assert expected_admissions is None
            yield
            assert sqlite_queue.time is native_time
            return
        assert mode == "semantic" or (mode is None and expected_admissions is not None)
        guarded = expected_admissions is not None
        if guarded:
            assert type(expected_admissions) is int and expected_admissions > 0
        audit_lock = threading.Lock()
        started = inflight = 0
        violation = closed = False
        local = threading.local()
        policy_time = SimpleNamespace(**vars(native_time))

        def monotonic():
            clock = getattr(local, "clock", None)
            return clock() if clock is not None else native_time.monotonic()

        policy_time.monotonic = monotonic
        original_begin = storage._begin_relay_immediate
        missing = object()
        original_attribute = vars(storage).get("_begin_relay_immediate", missing) if guarded else missing

        @contextmanager
        def begin():
            nonlocal started, inflight, violation
            if guarded:
                with audit_lock:
                    if closed or inflight or started >= expected_admissions:
                        violation = True
                        raise AssertionError("unexpected prerequisite writer")
                    started += 1
                    inflight += 1
            previous = getattr(local, "clock", None)
            local.clock = count(step=.001).__next__
            try:
                # Enter before the original creates its deadline; native IO still runs.
                with original_begin() as session:
                    yield session
            finally:
                local.clock = previous
                if guarded:
                    with audit_lock:
                        inflight -= 1

        active = True
        try:
            with monkeypatch.context() as policy:
                policy.setattr(sqlite_queue, "time", policy_time)
                policy.setattr(storage, "_begin_relay_immediate", begin)
                try:
                    yield
                    assert sqlite_queue.time is policy_time
                    if guarded:
                        assert storage._begin_relay_immediate is begin
                finally:
                    if guarded:
                        with audit_lock:
                            closed = True
        finally:
            active = False
            if guarded:
                with audit_lock:
                    closed = True
                if original_attribute is missing:
                    vars(storage).pop("_begin_relay_immediate", None)
                else:
                    storage._begin_relay_immediate = original_attribute
                assert sqlite_queue.time is native_time
                assert vars(storage).get("_begin_relay_immediate", missing) is original_attribute
                assert storage._begin_relay_immediate == original_begin
                with audit_lock:
                    assert not violation and not inflight and started == expected_admissions, (
                        "prerequisite admission audit failed"
                    )
        assert sqlite_queue.time is native_time

    return admission_scope


@pytest.fixture
def claude_setup_session_lock(monkeypatch):
    """Keep uncontended fixture lock setup independent of filesystem latency."""
    @contextmanager
    def setup_lock(hook, session_id, *, path=None):
        common = hook.relay_turn.__globals__
        native_acquire, native_time = common["_acquire_file_lock"], common["time"]
        expected = path or common["SESSIONS_DIR"] / f"{session_id}.lock"
        acquisitions = []

        def acquire(path, budget):
            assert path == expected and not acquisitions
            # First attempt only; a native refusal still closes the handle and fails.
            ticks = iter((0.0, 0.0))
            clock = SimpleNamespace(**dict(vars(native_time), monotonic=lambda: next(ticks, budget)))
            with monkeypatch.context() as lock_clock:
                lock_clock.setitem(common, "time", clock)
                handle = native_acquire(path, budget)
            assert common["time"] is native_time
            assert handle is not None, f"fixture lock was refused: {path.name}"
            acquisitions.append(path)
            return handle

        with monkeypatch.context() as lock_setup:
            lock_setup.setitem(common, "_acquire_file_lock", acquire)
            yield
        assert acquisitions == [expected]

    return setup_lock


@pytest.fixture(autouse=True)
def isolated_claude_wake_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Keep trusted-local capability tests out of the developer profile."""
    from app import codex_wake

    # Clock mocks must not disable SQLite backoff or unrelated worker timing.
    monkeypatch.setattr(codex_wake, "time", SimpleNamespace(**vars(time)))
    if request.node.path.name.startswith("test_claude_"):
        monkeypatch.setenv("PALLIUM_CLAUDE_WAKE_DIR", str(tmp_path / "claude-wake"))
    else:
        monkeypatch.delenv("PALLIUM_CLAUDE_WAKE_DIR", raising=False)
    monkeypatch.setenv("PALLIUM_CODEX_WAKE_DIR", str(tmp_path / "codex-wake"))
    monkeypatch.delenv("PALLIUM_HOOK_ACTOR_REF", raising=False)
    # A developer running tests inside Claude Code must not leak live wake credentials.
    monkeypatch.delenv("CLAUDE_CODE_MESSAGING_SOCKET", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_MESSAGING_TOKEN", raising=False)
