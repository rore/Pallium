from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.config import AppConfig
from app.main import create_app
from core.codex_wake import CodexWakeRegistry
from core.models import MemoryObject, SourceItem
from storage.sqlite_schema import HistoricalLookupReuseEventRecord, HistoricalLookupReuseLabelRecord, MemoryFlagRecord, RelayDeliveryRecord, RelayDeliveryTraceRecord, RelayMessageRecord, RelaySessionRecord, SourceItemRecord
from storage.vector_index import VectorIndexConfig
from tests.config_helpers import DEMO_SEMANTIC_PACKAGES


def _test_config(tmp_path: Path) -> AppConfig:
    db_path = tmp_path / "test-dashboard.db"
    return AppConfig(
        storage_backend="sqlite",
        sqlite_url=f"sqlite:///{db_path}",
        default_use_case="demo_agent_memory",
        semantic_packages=DEMO_SEMANTIC_PACKAGES,
        vector_index=VectorIndexConfig(enabled=False),
    )


def _roi_config(tmp_path: Path) -> AppConfig:
    config = _test_config(tmp_path)
    return replace(config, features=replace(config.features, dashboard_roi=True))


def _seed_memory(app, *, type: str = "decision", lifecycle: str = "active", container_ref: str = "test-container") -> MemoryObject:
    service = app.state.pallium_service
    mo = MemoryObject(
        type=type,
        schema_id="test",
        schema_version="1.0",
        payload={"summary": f"Test {type} memory"},
        lifecycle=lifecycle,
        container_ref=container_ref,
        created_at=datetime(2026, 4, 28, 10, 0, 0, tzinfo=timezone.utc),
    )
    service._storage.create_memory_object(mo)
    return mo


class TestDashboardMemoriesEndpoint:

    def test_returns_empty_list_when_no_memories(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            resp = client.get("/dashboard/api/memories")
        assert resp.status_code == 200
        body = resp.json()
        assert body["memories"] == []
        assert body["total"] == 0
        assert body["offset"] == 0
        assert body["limit"] == 50

    def test_returns_seeded_memories(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            _seed_memory(app, type="decision")
            _seed_memory(app, type="atomic_fact")
            resp = client.get("/dashboard/api/memories")
        body = resp.json()
        assert body["total"] == 2
        assert len(body["memories"]) == 2
        mem = body["memories"][0]
        assert "id" in mem
        assert "type" in mem
        assert "display_text" in mem
        assert "created_at" in mem

    def test_filters_by_type(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            _seed_memory(app, type="decision")
            _seed_memory(app, type="atomic_fact")
            resp = client.get("/dashboard/api/memories?type=decision")
        body = resp.json()
        assert body["total"] == 1
        assert body["memories"][0]["type"] == "decision"

    def test_filters_by_lifecycle(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            _seed_memory(app, type="decision", lifecycle="active")
            _seed_memory(app, type="decision", lifecycle="suppressed")
            resp = client.get("/dashboard/api/memories?lifecycle=suppressed")
        body = resp.json()
        assert body["total"] == 1
        assert body["memories"][0]["lifecycle"] == "suppressed"

    def test_filters_by_flagged_lifecycle(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            mo_flagged = _seed_memory(app, type="decision", lifecycle="active")
            _seed_memory(app, type="decision", lifecycle="active")
            # Insert a flag record for the first memory
            storage = app.state.pallium_service._storage
            with storage._session_factory() as session:
                flag = MemoryFlagRecord(
                    id="test-flag-1",
                    memory_object_id=mo_flagged.id,
                    reason="test flag",
                    source_ref="test",
                    flagged_at=datetime(2026, 4, 28, 10, 0, 0, tzinfo=timezone.utc),
                )
                session.add(flag)
                session.commit()
            resp = client.get("/dashboard/api/memories?lifecycle=flagged")
        body = resp.json()
        assert body["total"] == 1
        assert body["memories"][0]["id"] == mo_flagged.id

    def test_pagination_limit_and_offset(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            for i in range(5):
                _seed_memory(app, type="decision")
            resp = client.get("/dashboard/api/memories?limit=2&offset=2")
        body = resp.json()
        assert body["total"] == 5
        assert len(body["memories"]) == 2
        assert body["offset"] == 2
        assert body["limit"] == 2

    def test_limit_capped_at_200(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            resp = client.get("/dashboard/api/memories?limit=999")
        body = resp.json()
        assert body["limit"] == 200


_BACKGROUND = {"X-Pallium-Dashboard": "background"}


@pytest.mark.asyncio
async def test_dashboard_priority_waits_for_quiet_then_reads_fresh_data(client, monkeypatch):
    import asyncio
    import httpx
    from app import main

    # Complete a real write entirely between two observations, before the first read.
    first, release = asyncio.Event(), asyncio.Event()
    waits = []

    async def pause(seconds):
        waits.append(seconds)
        first.set()
        await release.wait()

    monkeypatch.setattr(main, "_dashboard_sleep", pause)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url="http://test") as http:
        path = "/dashboard/api/relay/sessions"
        page = asyncio.create_task(http.get(path, headers=_BACKGROUND))
        try:
            await asyncio.wait_for(first.wait(), 2)
            assert client.app.state._wait_for_operations(0)
            async with asyncio.timeout(3):
                assert (await http.get(path)).json()["total"] == 0
                assert (await http.get(path, headers={"X-Pallium-Dashboard": "other"})).status_code == 200
                assert (await http.get("/dashboard/api/actors", headers=_BACKGROUND)).status_code == 200
                assert (await http.get("/health", headers=_BACKGROUND)).status_code in (200, 503)
                turn = await http.post("/relay/turn", headers=_BACKGROUND, json={
                    "runtime": "opencode", "session_ref": "東京", "container_ref": "workspace",
                })
            assert turn.status_code == 200 and not page.done()
        finally:
            release.set()
        assert (await page).json()["total"] == 1
        assert waits == [.015, .015]
        for url in ("/status?include_relay_wake=false", "/debug/queue/health",
                    "/dashboard/api/relay/summary", "/dashboard/api/relay/overview",
                    "/dashboard/api/relay/messages?limit=0"):
            waits.clear()
            response = await http.get(url, headers=_BACKGROUND)
            assert response.status_code == (422 if "limit=0" in url else 200)
            assert waits == [.015]


@pytest.mark.asyncio
async def test_dashboard_priority_tracks_queued_wakes_and_cancelled_workers(client, tmp_path, monkeypatch):
    import asyncio
    import threading
    import httpx
    from app import main

    runners = {}
    build = main.build_router
    limiter = main.anyio.CapacityLimiter
    admission = limiter(3)

    def capture(*args, **kwargs):
        runners.update(kwargs)
        return build(*args, **kwargs)

    monkeypatch.setattr(main, "build_router", capture)
    with monkeypatch.context() as setup:
        setup.setattr(main.anyio, "CapacityLimiter", lambda n: admission if n == 3 else limiter(n))
        app = create_app(_test_config(tmp_path))
    entered, release = threading.Barrier(4), threading.Event()
    queued_started = threading.Event()

    def hold():
        entered.wait(5)
        assert release.wait(8)

    wake = runners["relay_wake_runner"]
    workers = []
    url = "/debug/queue/health"
    try:
        # Occupy only the admission gate. No worker is running yet.
        borrowers = [object() for _ in range(3)]
        for borrower in borrowers:
            admission.acquire_on_behalf_of_nowait(borrower)
        queued = asyncio.create_task(wake(queued_started.set))
        workers.append(queued)
        await asyncio.sleep(0)
        assert admission.statistics().tasks_waiting == 1
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            with monkeypatch.context() as setup:
                pauses = []

                async def cancel_queued(seconds):
                    pauses.append(seconds)
                    if len(pauses) == 2:
                        queued.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await queued
                    assert len(pauses) <= 3

                setup.setattr(main, "_dashboard_sleep", cancel_queued)
                assert (await http.get(url, headers=_BACKGROUND)).status_code == 200
                assert pauses == [.015] * 3
        for borrower in borrowers:
            admission.release_on_behalf_of(borrower)
        running_wakes = [asyncio.create_task(wake(hold)) for _ in range(3)]
        workers.extend(running_wakes)
        await asyncio.to_thread(entered.wait, 5)
        assert not queued_started.is_set()
        for task in running_wakes:
            task.cancel()
        # Let cancellation reach the wake tasks. AnyIO may wait for workers
        # before returning cancellation, so join the tasks after release.
        await asyncio.sleep(0)
        assert not app.state._wait_for_operations(0)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            # The workers are still running after cancellation was requested. The cap lets
            # fresh health data through even when wake work never goes idle.
            start = asyncio.get_running_loop().time()
            reading = asyncio.create_task(http.get(url, headers=_BACKGROUND))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url="http://test") as other:
                assert (await other.get(url, headers=_BACKGROUND)).status_code == 200
            assert (await http.get(url)).status_code == 200
            assert not reading.done()
            assert (await asyncio.wait_for(reading, 3)).status_code == 200
            assert asyncio.get_running_loop().time() - start >= 1
            assert not queued_started.is_set()
            release.set()
            for task in running_wakes:
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert await asyncio.to_thread(app.state._wait_for_operations, 3)
            # A held read-only operation does not extend the quiet interval.
            release.clear()
            started = threading.Event()
            read = asyncio.create_task(runners["relay_read_runner"](lambda: (started.set(), release.wait(5))))
            workers.append(read)
            assert await asyncio.to_thread(started.wait, 2)
            pauses = []

            async def once(seconds):
                pauses.append(seconds)
                assert len(pauses) == 1

            monkeypatch.setattr(main, "_dashboard_sleep", once)
            assert (await http.get(url, headers=_BACKGROUND)).status_code == 200
            assert pauses == [.015]
    finally:
        release.set()
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        await asyncio.to_thread(app.state._wait_for_operations)
        app.state._close_constructed()


@pytest.mark.asyncio
async def test_dashboard_priority_disconnect_and_cancel_before_dispatch(client, monkeypatch):
    import asyncio
    import httpx
    from app import main

    app = client.app
    started, release = asyncio.Event(), asyncio.Event()

    async def pause(seconds):
        started.set()
        await release.wait()

    monkeypatch.setattr(main, "_dashboard_sleep", pause)
    monkeypatch.setattr(app.state.pallium_service, "get_queue_health", lambda: pytest.fail("dispatched"))
    path = "/debug/queue/health"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        task = asyncio.create_task(http.get(path, headers=_BACKGROUND))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    started.clear()
    incoming = asyncio.Queue()
    outgoing = asyncio.Queue()
    incoming.put_nowait({"type": "http.request", "body": b""})
    scope = {"type": "http", "method": "GET", "path": path, "query_string": b"",
             "headers": [(b"x-pallium-dashboard", b"background")]}
    task = asyncio.create_task(app(scope, incoming.get, outgoing.put))
    await asyncio.wait_for(started.wait(), 2)
    incoming.put_nowait({"type": "http.disconnect"})
    release.set()
    await asyncio.wait_for(task, 2)
    assert outgoing.get_nowait()["status"] == 503
    assert app.state._wait_for_operations(0)


@pytest.mark.asyncio
async def test_dashboard_priority_production_status_shutdown(tmp_path, monkeypatch):
    import asyncio
    import httpx
    from app import main
    from tests.test_health import _prebuilt_production_inner, _wait_for_health

    started, release = asyncio.Event(), asyncio.Event()
    waits = []

    async def pause(seconds):
        waits.append(seconds)
        started.set()
        await release.wait()

    monkeypatch.setattr(main, "_dashboard_sleep", pause)
    url = "/status?include_relay_wake=false"
    async with _prebuilt_production_inner(monkeypatch, lambda: create_app(_test_config(tmp_path))) as inner:
        production = main.app()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=production), base_url="http://test") as http:
            unavailable = await http.get(url, headers=_BACKGROUND)
            assert unavailable.status_code == 503 and unavailable.json()["initialized"] is False
            assert not waits
            async with production.router.lifespan_context(production):
                await _wait_for_health(http, lambda body: body.get("initialized") is True)
                release.set()
                body = (await http.get(url, headers=_BACKGROUND)).json()
                assert body["initialized"] and "ready" in body and body["relay_wake"] is None
                assert waits == [.015]
                release.clear()
                started.clear()
                monkeypatch.setattr(inner.state, "_status_response", lambda *_: pytest.fail("late dispatch"))
                pending = asyncio.create_task(http.get(url, headers=_BACKGROUND))
                await asyncio.wait_for(started.wait(), 2)
                assert inner.state._wait_for_operations(0)
            release.set()
            response = await asyncio.wait_for(pending, 2)
            assert response.status_code == 503 and response.json() == unavailable.json()
            assert waits == [.015, .015]


def test_browser_reader_yields_to_relay_and_recovers(client):
    import sqlite3
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from sqlalchemy import event, Engine

    storage = client.app.state.pallium_service._storage
    path = "/dashboard/api/relay/sessions"
    now = datetime.now(timezone.utc)
    with storage._relay_session_factory.begin() as session:
        session.add_all(RelaySessionRecord(
            id=f"relay-session-{n:032x}", session_ref=f"peer-{n}", runtime="hermes",
            container_ref="workspace", first_seen_at=now, last_seen_at=now,
        ) for n in range(200))
    opened, closed, errors = [], [], []
    reading, writing, release = threading.Event(), threading.Event(), threading.Event()

    def overlap(conn, cursor, statement, *args):
        if "ORDER BY relay_sessions.last_seen_at" in statement and not opened:
            assert storage._relay_engine.pool.checkedout() == 0
            opened.append(conn.connection.driver_connection)
            event.listen(conn.engine, "close", lambda db, record: closed.append(db), once=True)
            event.listen(conn.engine, "handle_error", lambda ctx: errors.append(ctx.original_exception), once=True)
            reading.set()
            assert writing.wait(5)
        # Hold the actual turn inside its transaction, after time-limited admission.
        if (conn.engine is storage._relay_engine and conn.connection.driver_connection.in_transaction
                and storage._relay_writer_lock.locked() and reading.is_set() and not writing.is_set()):
            writing.set()
            assert release.wait(10)

    event.listen(Engine, "before_cursor_execute", overlap)
    try:
        with ThreadPoolExecutor(2) as pool:
            page = pool.submit(client.get, path, headers=_BACKGROUND)
            assert reading.wait(5)
            turn = pool.submit(client.post, "/relay/turn", json={
                "runtime": "opencode", "session_ref": "reader-recovery", "container_ref": "workspace",
            })
            try:
                deferred = page.result(timeout=5)
                assert writing.is_set() and not turn.done()
                assert deferred.status_code == 503 and deferred.headers["retry-after"] == "1"
                assert "sessions" not in deferred.json()
                assert [e.sqlite_errorcode for e in errors] == [sqlite3.SQLITE_INTERRUPT]
                assert len(opened) == 1 and closed == opened
                for route in ("relay/summary", "relay/messages", "relay/overview", "actors", "memories", "metrics/totals?category=query"):
                    assert client.get("/dashboard/api/" + route, headers=_BACKGROUND).status_code == 503
                assert client.get(path, params={"compact": True}).status_code == 200
            finally:
                release.set()
        assert turn.result().status_code == 200
    finally:
        event.remove(Engine, "before_cursor_execute", overlap)
    assert client.get(path, headers=_BACKGROUND).json()["total"] == 201


def test_admitted_relay_summary_reads_committed_data_during_a_write(client):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from sqlalchemy import Engine, event

    storage = client.app.state.pallium_service._storage
    path = "/dashboard/api/relay/summary"
    reading, writing, release = threading.Event(), threading.Event(), threading.Event()
    reader_connections = []

    def overlap(conn, cursor, statement, *args):
        if "FROM relay_messages" in statement and not reader_connections:
            assert conn.engine is not storage._relay_engine
            reader_connections.append(conn.connection.driver_connection)
            reading.set()
            assert writing.wait(5)
        if (conn.engine is storage._relay_engine and conn.connection.driver_connection.in_transaction
                and storage._relay_writer_lock.locked() and not writing.is_set()
                and statement.lstrip().upper().startswith("INSERT INTO RELAY_SESSIONS")):
            writing.set()
            assert release.wait(10)

    event.listen(Engine, "after_cursor_execute", overlap)
    try:
        with ThreadPoolExecutor(2) as pool:
            summary = pool.submit(client.get, path, headers=_BACKGROUND)
            assert reading.wait(5)
            turn = pool.submit(client.post, "/relay/turn", json={
                "runtime": "opencode", "session_ref": "summary-writer", "container_ref": "workspace",
            })
            try:
                response = summary.result(timeout=5)
                assert writing.is_set() and not turn.done()
                assert response.status_code == 200
                assert response.json()["sessions"]["opencode"]["recent"] == 0
                deferred = client.get(path, headers=_BACKGROUND)
                assert deferred.status_code == 503 and deferred.headers["retry-after"] == "1"
            finally:
                release.set()
            assert turn.result(timeout=5).status_code == 200
    finally:
        event.remove(Engine, "after_cursor_execute", overlap)
    assert client.get(path, headers=_BACKGROUND).json()["sessions"]["opencode"]["recent"] == 1


@pytest.mark.parametrize("path", ["/dashboard/api/metrics/totals?category=query", "/dashboard/api/relay/summary"])
def test_browser_budget_applies_across_queries_then_resets(client, monkeypatch, path):
    from app import dashboard
    from sqlalchemy import Engine, event

    if path.endswith("/summary"):
        # Make the second SELECT large enough to invoke SQLite's progress
        # callback after the first SELECT exhausts the shared deadline.
        storage = client.app.state.pallium_service._storage
        with storage._relay_session_factory.begin() as session:
            session.add_all(RelayDeliveryRecord(
                id=f"historical-{n}", message_id=f"historical-{n}",
                state="delivered", attempts=1, recipient_runtime="opencode",
                recipient_session_ref="peer",
            ) for n in range(512))

    now = 0
    monkeypatch.setattr(dashboard, "monotonic", lambda: now)
    reads = []

    def advance(conn, cursor, statement, *args):
        nonlocal now
        if statement.lstrip().upper().startswith(("SELECT", "WITH")):
            reads.append(statement)
            now = 3

    event.listen(Engine, "after_cursor_execute", advance)
    try:
        response = client.get(path, headers=_BACKGROUND)
        assert response.status_code == 503 and response.headers["retry-after"] == "1"
        assert len(reads) == 1
    finally:
        event.remove(Engine, "after_cursor_execute", advance)
    assert client.get(path, headers=_BACKGROUND).status_code == 200


def test_background_cancellation_keeps_one_reader_and_relay_progress(client, monkeypatch):
    import asyncio
    import threading
    import httpx

    app = client.app
    entered, release = threading.Event(), threading.Event()
    path = "/dashboard/api/relay/messages"
    from app import dashboard
    original = dashboard._dashboard_page

    def hold(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(dashboard, "_dashboard_page", hold)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            first = asyncio.create_task(http.get(path, headers=_BACKGROUND))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                assert (await http.get("/status?include_relay_wake=false")).status_code == 200
                queued = asyncio.create_task(http.get("/dashboard/api/actors", headers=_BACKGROUND))
                await asyncio.sleep(0)
                assert not queued.done()
                queued.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await queued
                assert (await http.get("/dashboard/api/actors", headers=_BACKGROUND)).status_code == 503
                first.cancel()
                # The reader keeps its slot until its worker exits, even if the
                # cancellation itself does not return until then.
                await asyncio.sleep(0)
                assert (await http.get("/dashboard/api/actors", headers=_BACKGROUND)).status_code == 503
                turn = await http.post("/relay/turn", json={
                    "runtime": "opencode", "session_ref": "peer", "container_ref": "workspace",
                })
                assert turn.status_code == 200
                assert not app.state._wait_for_operations(0)
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await first
            finally:
                release.set()
                await asyncio.gather(first, return_exceptions=True)
            assert await asyncio.to_thread(app.state._wait_for_operations, 5)
            assert (await http.get(path, headers=_BACKGROUND)).status_code == 200

    asyncio.run(exercise())


@pytest.mark.parametrize("sort", ["newest", "most_negative"])
def test_memory_search_pages_keep_scope_and_visibility(client, sort):
    from storage.sqlite_schema import MemoryFeedbackRecord

    storage = client.app.state.pallium_service._storage
    for scope in ("here", "elsewhere"):
        _seed_memory(client.app, container_ref=scope)
    first = _seed_memory(client.app, container_ref="here")
    deleted = _seed_memory(client.app, container_ref="here")
    storage.soft_delete_memory(deleted.id, reason="test")
    with storage._session_factory.begin() as session:
        session.add(MemoryFeedbackRecord(id="negative", memory_object_id=first.id,
                                         rating="not_relevant", created_at=first.created_at))
    params = {"search": "decision", "container_ref": "here", "sort": sort, "limit": 1}
    pages = [client.get("/dashboard/api/memories", params={**params, "offset": offset}, headers=_BACKGROUND).json()
             for offset in range(3)]
    assert [p["total"] for p in pages] == [2, 2, 2]
    assert pages[-1]["memories"] == []
    ids = [row["id"] for p in pages for row in p["memories"]]
    assert len(set(ids)) == 2 and first.id in ids and deleted.id not in ids
    if sort == "most_negative":
        assert ids[0] == first.id
    candidate = _seed_memory(client.app, container_ref="here", lifecycle="candidate")
    with storage._session_factory.begin() as session:
        session.add(MemoryFlagRecord(id="flag", memory_object_id=first.id, reason="review",
                                     source_ref="test", flagged_at=first.created_at))
    for filters, expected in [
        ({}, set(ids)), ({"include_candidates": True}, {*ids, candidate.id}),
        ({"include_soft_deleted": True}, {*ids, deleted.id}),
        ({"lifecycle": "candidate"}, {candidate.id}), ({"lifecycle": "flagged"}, {first.id}),
        ({"type": "other"}, set()),
    ]:
        result = client.get("/dashboard/api/memories", headers=_BACKGROUND,
                            params={**params, "limit": 10, **filters}).json()
        assert result["total"] == len(expected)
        assert {row["id"] for row in result["memories"]} == expected


def test_background_metrics_and_workspace_filters_skip_shared_pools(client):
    from sqlalchemy import Engine, event

    storage = client.app.state.pallium_service._storage
    reads = []

    def capture(conn, cursor, statement, *args):
        if "relay_sessions" in statement or "relay_messages" in statement or "metrics" in statement:
            assert conn.engine not in (storage._engine, storage._relay_engine)
            reads.append(statement)

    event.listen(Engine, "before_cursor_execute", capture)
    try:
        response = client.get("/dashboard/api/relay/overview?include_summary=false", headers=_BACKGROUND)
        assert response.status_code == 200 and "summary" not in response.json()
        assert len(reads) == 1 and "relay_messages" not in reads[0]
        for endpoint in ("query", "aggregate", "totals"):
            reads.clear()
            response = client.get(f"/dashboard/api/metrics/{endpoint}?category=query&group_by=hour", headers=_BACKGROUND)
            assert response.status_code == 200 and reads
    finally:
        event.remove(Engine, "before_cursor_execute", capture)


def test_summary_excludes_missing_messages_from_age_expiry_and_latency(client, monkeypatch):
    from app import dashboard

    storage = client.app.state.pallium_service._storage
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=24)

    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is not None else now.replace(tzinfo=None)

    monkeypatch.setattr(dashboard, "datetime", FixedTime)
    with storage._relay_session_factory.begin() as session:
        for state in ("pending", "claimed", "expired"):
            session.add(RelayDeliveryRecord(
                id=state, message_id=state, state=state, attempts=2, recipient_runtime="opencode",
                recipient_session_ref="peer", claimed_at=now,
            ))
        for label, delivered_at in (
            ("exact", cutoff), ("old", cutoff - timedelta(microseconds=1)), ("unknown", None),
        ):
            session.add(RelayDeliveryRecord(
                id=label, message_id=label, state="delivered", attempts=2, recipient_runtime="opencode",
                recipient_session_ref="peer", delivered_at=delivered_at,
            ))
    summary = client.get("/dashboard/api/relay/summary", headers=_BACKGROUND).json()
    counts = summary["deliveries"]
    assert (counts["total"], counts["delivered_total"], counts["last_24h"]) == (6, 3, 1)
    assert counts["expired_total"] == counts["expired_last_24h"] == counts["pending_now"] == 0
    assert counts["oldest_pending_age_seconds"] is None
    assert counts["redeliveries_last_24h"] == summary["latency_seconds"]["sample_size"] == 0


@pytest.mark.parametrize("headers", [{}, _BACKGROUND])
def test_timeline_ack_between_page_and_deliveries_uses_one_snapshot(client, monkeypatch, headers):
    from app import dashboard

    scope = {"container_ref": "workspace"}
    for peer in ("sender", "target"):
        assert client.post("/relay/turn", json={
            **scope, "runtime": "opencode", "session_ref": peer,
        }).status_code == 200
    sent = client.post("/relay/messages", json={
        **scope, "sender_runtime": "opencode", "sender_session_ref": "sender",
        "recipient": "opencode:target", "payload": "hello",
    })
    assert sent.status_code == 200
    claim, = client.post("/relay/turn", json={
        **scope, "runtime": "opencode", "session_ref": "target",
    }).json()["deliveries"]
    page = dashboard._dashboard_page

    def ack_after_page(*args, **kwargs):
        result = page(*args, **kwargs)
        assert client.post("/relay/deliveries/ack", json={
            **scope, "delivery_id": claim["delivery_id"], "claim_token": claim["claim_token"],
        }).status_code == 200
        return result

    path = "/dashboard/api/relay/messages"
    with monkeypatch.context() as patch:
        patch.setattr(dashboard, "_dashboard_page", ack_after_page)
        snapshot = client.get(path, params={"delivery_state": "claimed"}, headers=headers).json()
    assert snapshot["total"] == len(snapshot["messages"]) == 1
    assert snapshot["messages"][0]["deliveries"][0]["state"] == "claimed"
    assert client.get(path, params={"delivery_state": "claimed"}, headers=headers).json()["total"] == 0
    assert client.get(path, headers=headers).json()["messages"][0]["deliveries"][0]["state"] == "delivered"


def test_browser_does_not_qualify_an_old_page_with_a_new_owner(client):
    from sqlalchemy import Engine, event
    from storage.sqlite_schema import RelayEndpointGenerationRecord, RelayOpenCodeWakeRecord

    storage = client.app.state.pallium_service._storage
    endpoint = client.post("/relay/turn", json={
        "runtime": "opencode", "session_ref": "peer", "container_ref": "before",
    }).json()["session"]["endpoint_id"]

    def move_before_owner_read(conn, cursor, statement, *args):
        if conn.engine is storage._relay_engine or "relay_opencode_wakes" not in statement:
            return
        with storage._relay_session_factory.begin() as writer:
            writer.get(RelaySessionRecord, endpoint).container_ref = "after"
            writer.merge(RelayEndpointGenerationRecord(endpoint_id=endpoint, generation=1))
            writer.merge(RelayOpenCodeWakeRecord(
                endpoint_id=endpoint, scope_generation=1, native_location="private",
                owner_id="new", owner_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            ))

    path = "/dashboard/api/relay/sessions"
    event.listen(Engine, "before_cursor_execute", move_before_owner_read)
    try:
        previous, = client.get(path, headers=_BACKGROUND).json()["sessions"]
    finally:
        event.remove(Engine, "before_cursor_execute", move_before_owner_read)
    current, = client.get(path, headers=_BACKGROUND).json()["sessions"]
    assert previous["container_ref"] == "before" and previous["activation"]["qualification"] != "qualified"
    assert current["container_ref"] == "after" and current["activation"]["qualification"] == "qualified"


def test_browser_uses_separate_readers_and_batches_registrations(tmp_path, monkeypatch):
    from contextvars import ContextVar

    from sqlalchemy import Engine, event
    from storage.sqlite_schema import RelayOpenCodeWakeRecord

    app = create_app(replace(_test_config(tmp_path), relay_sqlite_url=f"sqlite:///{tmp_path / 'relay #雪.db'}"))
    storage = app.state.pallium_service._storage
    now = datetime.now(timezone.utc)
    with TestClient(app) as client:
        with storage._relay_session_factory.begin() as session:
            for n, kind in enumerate(("active", "missing", "expired", "live", "moved", "closed", "dormant", "unreachable", "no-owner")):
                endpoint = f"relay-session-{n:032x}"
                session.add(RelaySessionRecord(
                    id=endpoint, runtime="opencode", session_ref=kind, container_ref="test",
                    state=kind if kind in {"closed", "unreachable"} else "active",
                    last_seen_at=now - timedelta(days=2) if kind == "dormant" else now, first_seen_at=now,
                ))
                if kind != "missing":
                    session.add(RelayOpenCodeWakeRecord(
                        endpoint_id=endpoint, native_location="private", scope_generation=int(kind == "moved"),
                        owner_id=None if kind == "no-owner" else kind,
                        owner_expires_at=now + timedelta(hours=-1 if kind in {"expired", "live"} else 1),
                    ))
        seen = []
        observing_request = ContextVar("observing_dashboard_request", default=False)

        def capture(conn, cursor, statement, *args):
            if observing_request.get() and ("relay_opencode_wakes" in statement or "relay_sessions" in statement):
                seen.append(statement)
                assert conn.engine not in (storage._engine, storage._relay_engine)

        monkeypatch.setattr("core.opencode_wake_hub.OpenCodeWakeHub.live", lambda self, owner: owner == "live")
        event.listen(Engine, "before_cursor_execute", capture)
        token = observing_request.set(True)
        try:
            response = client.get("/dashboard/api/relay/sessions", headers=_BACKGROUND)
        finally:
            observing_request.reset(token)
            event.remove(Engine, "before_cursor_execute", capture)
        assert response.status_code == 200
        assert sum("relay_opencode_wakes" in sql for sql in seen) == 1
        assert len(seen) == 4
        assert {s["session_ref"] for s in response.json()["sessions"]
                if s["activation"]["qualification"] == "qualified"} == {"active", "live"}
        assert "native_location" not in response.text and "owner_id" not in response.text


class TestDashboardRelaySummary:

    def test_dashboard_observes_wake_once_per_page_outside_reader(self, tmp_path: Path, monkeypatch) -> None:
        from types import SimpleNamespace

        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            endpoints = []
            for i in range(3):
                turn = client.post("/relay/turn", json={
                    "runtime": "codex", "session_ref": f"peer-{i}", "container_ref": "project",
                })
                assert turn.status_code == 200
                endpoints.append(turn.json()["session"]["endpoint_id"])
            for recipient in (1, 1, 2):
                assert client.post("/relay/messages", json={
                    "sender_runtime": "codex", "sender_session_ref": "peer-0", "container_ref": "project",
                    "recipient": endpoints[recipient], "payload": "hello",
                }).status_code == 200
            registry = app.state.codex_wake_registry
            pool = app.state.pallium_service._storage._relay_engine.pool
            calls = []

            def observe():
                calls.append(pool.checkedout())
                return (SimpleNamespace(recipient_endpoint_id=endpoints[1]),) if len(calls) == 1 else ()

            monkeypatch.setattr(registry, "reservations_if_usable", observe)
            monkeypatch.setattr(registry, "snapshot", lambda *_: pytest.fail("per-row native action lock"))
            monkeypatch.setattr("app.dashboard.current_platform", lambda: "windows")
            page = client.get("/dashboard/api/relay/messages").json()
            assert calls == [0]
            views = {row["id"]: row["activation"] for row in page["endpoint_sessions"]}
            assert views[endpoints[1]]["availability"] == "attempt_inflight"
            assert len(page["messages"]) == 3
            for message in page["messages"]:
                delivery = message["deliveries"][0]
                assert delivery["activation"] == views[delivery["recipient_endpoint_id"]]
            directory = client.get("/dashboard/api/relay/sessions").json()
            assert calls == [0, 0]
            assert all(row["activation"]["availability"] != "attempt_inflight" for row in directory["sessions"])
            for params in ({"compact": True}, {"runtime": "opencode"}):
                assert client.get("/dashboard/api/relay/sessions", params=params).status_code == 200
            assert calls == [0, 0]

    def test_compact_session_page_count_uses_same_sqlite_snapshot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from sqlalchemy.orm import Session

        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            assert client.post("/relay/turn", json={
                "runtime": "codex", "session_ref": "snapshot", "container_ref": "before",
            }).status_code == 200
            storage = app.state.pallium_service._storage
            original_scalar = Session.scalar
            inserted = False

            def scalar_after_count(session, statement, *args, **kwargs):
                nonlocal inserted
                result = original_scalar(session, statement, *args, **kwargs)
                sql = str(statement).lower()
                if not inserted and "count(" in sql and "relay_sessions" in sql:
                    inserted = True
                    now = datetime.now(timezone.utc)
                    with storage._relay_session_factory() as writer:
                        writer.add(RelaySessionRecord(
                            id="relay-session-" + "f" * 32, runtime="codex", session_ref="snapshot",
                            container_ref="after", state="active", first_seen_at=now, last_seen_at=now,
                        ))
                        writer.commit()
                return result

            with monkeypatch.context() as patch:
                patch.setattr(Session, "scalar", scalar_after_count)
                response = client.get("/dashboard/api/relay/sessions", params={
                    "runtime": "codex", "session_ref": "snapshot", "compact": "true",
                })

            assert inserted
            assert response.status_code == 200
            body = response.json()
            assert body["total"] == len(body["sessions"]) == 1
            assert body["sessions"][0]["container_ref"] == "before"
            with storage._relay_session_factory() as session:
                assert session.execute(text("SELECT COUNT(*) FROM relay_sessions")).scalar_one() == 2

    def test_global_exact_session_filter_and_compact_projection(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            for runtime, session_ref, container in (
                ("codex", "shared-雪", "container-a"),
                ("codex", "shared-雪", "container-b"),
                ("claude-code", "shared-雪", "container-c"),
                ("codex", "other", "container-d"),
            ):
                response = client.post("/relay/turn", json={
                    "runtime": runtime, "session_ref": session_ref, "container_ref": container,
                })
                assert response.status_code == 200
            now = datetime.now(timezone.utc)
            with app.state.pallium_service._storage._relay_session_factory() as session:
                session.add(RelaySessionRecord(
                    id="relay-session-" + "e" * 32, runtime="codex", session_ref="s" * 255,
                    container_ref="container-e", state="active", first_seen_at=now, last_seen_at=now,
                ))
                session.commit()

            with monkeypatch.context() as patch:
                patch.setattr(
                    "app.dashboard._dashboard_relay_identity_collisions",
                    lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("compact lookup ran collision analysis")),
                )
                response = client.get("/dashboard/api/relay/sessions", params={
                    "runtime": "codex", "session_ref": "shared-雪", "compact": "true",
                })
            assert response.status_code == 200
            body = response.json()
            assert body["total"] == 2
            assert {row["container_ref"] for row in body["sessions"]} == {"container-a", "container-b"}
            assert all(row["runtime"] == "codex" and row["session_ref"] == "shared-雪" for row in body["sessions"])
            assert set(body["sessions"][0]) == {
                "id", "runtime", "session_ref", "container_ref", "title", "alias",
                "lifecycle", "destination_health", "last_seen_at",
            }
            assert client.get("/dashboard/api/relay/sessions", params={
                "runtime": "codex", "session_ref": "missing", "compact": "true",
            }).json()["total"] == 0
            assert client.get("/dashboard/api/relay/sessions", params={
                "runtime": "codex", "session_ref": "s" * 255, "compact": "true",
            }).json()["total"] == 1

            assert client.get("/dashboard/api/relay/sessions", params={
                "session_ref": "shared-雪",
            }).status_code == 422
            assert client.get("/dashboard/api/relay/sessions", params={
                "runtime": "r" * 33,
            }).status_code == 422
            assert client.get("/dashboard/api/relay/sessions", params={
                "runtime": "codex", "session_ref": "x" * 256,
            }).status_code == 422
            for filters in (
                {"runtime": "codex", "session_ref": ""},
                {"runtime": "", "session_ref": "valid"},
                {"runtime": "unknown", "session_ref": "valid"},
                {"runtime": " codex", "session_ref": "valid"},
                {"runtime": "codex", "session_ref": " valid"},
                {"runtime": "codex", "session_ref": "\tbad"},
            ):
                assert client.get("/dashboard/api/relay/sessions", params=filters).status_code == 422

            default = client.get("/dashboard/api/relay/sessions", params={
                "runtime": "codex", "session_ref": "shared-雪",
            }).json()
            assert "as_of" in default
            assert "activation" in default["sessions"][0]


    def test_empty_relay_is_ready_and_names_all_supported_runtimes(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            response = client.get("/dashboard/api/relay/summary")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "idle"
        assert body["messages"] == {"last_24h": 0, "total": 0, "replies_last_24h": 0}
        assert set(body["sessions"]) == {"claude-code", "codex", "opencode"}
        assert body["deliveries"]["live_unacknowledged_total"] == 0
        assert body["deliveries"]["durable_unacknowledged_total"] == 0
        assert body["deliveries"]["unacknowledged_over_24h"] == 0
        assert body["deliveries"]["unacknowledged_over_7d"] == 0

    def test_relay_summary_reports_live_unacknowledged_ages_and_durable_count(self, tmp_path: Path, monkeypatch) -> None:
        import app.dashboard as dashboard

        as_of = datetime(2026, 9, 29, 12, tzinfo=timezone.utc)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return as_of if tz else as_of.replace(tzinfo=None)

        app = create_app(_test_config(tmp_path))
        monkeypatch.setattr(dashboard, "datetime", FixedDateTime)
        storage = app.state.pallium_service._storage
        durable_expiry = datetime.max.replace(tzinfo=timezone.utc)
        future_expiry = as_of + timedelta(days=2)
        rows = [
            ("recent", "pending", as_of - timedelta(hours=1), future_expiry, "c1"),
            ("exact-24h", "pending", as_of - timedelta(hours=24), future_expiry, "c1"),
            ("older-24h", "claimed", as_of - timedelta(hours=25), future_expiry, "c1"),
            ("exact-7d", "pending", as_of - timedelta(days=7), future_expiry, "c2"),
            ("durable-old", "claimed", as_of - timedelta(days=8), durable_expiry, "c2"),
            ("expired-by-time", "pending", as_of - timedelta(days=2), as_of, "c1"),
            ("delivered", "delivered", as_of - timedelta(days=8), future_expiry, "c2"),
            ("suppressed", "suppressed", as_of - timedelta(days=8), future_expiry, "c2"),
            ("terminal-expired", "expired", as_of - timedelta(days=8), future_expiry, "c1"),
        ]
        with storage._relay_session_factory() as session:
            for name, state, created_at, expires_at, container in rows:
                message_id = f"age-message-{name}"
                session.add(RelayMessageRecord(
                    id=message_id, sender_runtime="codex", sender_session_ref="sender",
                    recipient_selector="codex:target", container_ref="sender-container",
                    payload="not returned by summary", redacted=0, created_at=created_at,
                    expires_at=expires_at,
                ))
                session.add(RelayDeliveryRecord(
                    id=f"age-delivery-{name}", message_id=message_id,
                    recipient_runtime="codex", recipient_session_ref="target",
                    recipient_container_ref=container, state=state, attempts=1,
                ))
            session.commit()

        def relay_state_snapshot():
            with storage._relay_session_factory() as session:
                return tuple(
                    session.execute(text(query)).all()
                    for query in (
                        "SELECT id, created_at, expires_at FROM relay_messages ORDER BY id",
                        "SELECT id, state, attempts, claimed_at, delivered_at FROM relay_deliveries ORDER BY id",
                        "SELECT id, state, last_seen_at FROM relay_sessions ORDER BY id",
                        "SELECT delivery_id, stage, outcome FROM relay_delivery_trace ORDER BY recorded_sequence",
                    )
                )

        before = relay_state_snapshot()
        with TestClient(app) as client:
            response = client.get("/dashboard/api/relay/summary")
        assert response.status_code == 200
        summary = response.json()["deliveries"]
        assert summary["live_unacknowledged_total"] == 5
        assert summary["durable_unacknowledged_total"] == 1
        assert summary["unacknowledged_over_24h"] == 3
        assert summary["unacknowledged_over_7d"] == 1
        assert summary["pending_now"] == 5
        assert "not returned by summary" not in str(response.json())
        assert relay_state_snapshot() == before

    @pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
    def test_relay_summary_reports_pending_delivery_expiry_and_latency_without_content(self, tmp_path: Path, relay_admission_clock) -> None:
        app = create_app(_test_config(tmp_path))
        scope = {"container_ref": "git:example.test/team/dashboard"}
        with TestClient(app) as client:
            storage = app.state.pallium_service._storage
            with relay_admission_clock(storage, expected_admissions=2):
                for runtime, session_ref in (("claude-code", "sender"), ("codex", "target")):
                    response = client.post(
                        "/relay/turn",
                        json={"runtime": runtime, "session_ref": session_ref, **scope},
                    )
                    assert response.status_code == 200
            sent = client.post(
                "/relay/messages",
                json={
                    "sender_runtime": "claude-code",
                    "sender_session_ref": "sender",
                    "recipient": "codex:target",
                    "payload": "private-secret-payload",
                    "expires_in_seconds": None,
                    **scope,
                },
            ).json()

            assert sent["expires_at"] is None
            pending = client.get("/dashboard/api/relay/summary").json()
            assert pending["status"] == "active"
            assert pending["deliveries"]["pending_now"] == 1
            assert "private-secret-payload" not in str(pending)

            claimed = client.post(
                "/relay/turn",
                json={"runtime": "codex", "session_ref": "target", **scope},
            ).json()["deliveries"][0]
            ack = client.post(
                "/relay/deliveries/ack",
                json={
                    "delivery_id": claimed["delivery_id"],
                    "claim_token": claimed["claim_token"],
                    **scope,
                },
            )
            assert ack.status_code == 200
            delivered = client.get("/dashboard/api/relay/summary").json()
            assert delivered["deliveries"]["delivered_total"] == 1
            assert delivered["latency_seconds"]["sample_size"] == 1

            expiring = client.post(
                "/relay/messages",
                json={
                    "sender_runtime": "claude-code",
                    "sender_session_ref": "sender",
                    "recipient": "codex:target",
                    "payload": "expires",
                    "expires_in_seconds": 60,
                    **scope,
                },
            ).json()
            assert expiring["expires_at"] is not None
            with storage._relay_session_factory() as session:
                session.execute(
                    text("UPDATE relay_messages SET expires_at=:past WHERE id=:id"),
                    {"past": datetime.now(timezone.utc) - timedelta(seconds=1), "id": expiring["message_id"]},
                )
                session.commit()

            expired = client.get("/dashboard/api/relay/summary").json()
            assert expired["status"] == "attention"
            assert expired["deliveries"]["pending_now"] == 0
            assert expired["deliveries"]["expired_total"] == 1
            assert sent["message_id"] != expiring["message_id"]


    def test_possible_identity_collision_is_complete_bounded_and_read_only(self, tmp_path: Path) -> None:
        """The diagnostic is conservative, delivery-scoped, and independent of page filters."""
        config = replace(_test_config(tmp_path), relay_sqlite_url=f"sqlite:///{tmp_path / 'relay.db'}")
        app = create_app(config)
        now = datetime.now(timezone.utc).replace(microsecond=0)
        with TestClient(app) as client:
            endpoint_ids = {}
            for container, session_ref in (("c1", "same"), ("c2", "same"), ("c3", "same"), ("other", "other")):
                response = client.post("/relay/turn", json={"runtime": "codex", "session_ref": session_ref, "container_ref": container})
                assert response.status_code == 200
            endpoint_ids = {
                item["container_ref"]: item["id"]
                for item in client.get("/dashboard/api/relay/sessions").json()["sessions"]
            }
            storage = app.state.pallium_service._storage
            with storage._relay_session_factory() as session:
                session.execute(text("UPDATE relay_sessions SET last_seen_at=:at WHERE id=:id"), {"at": now - timedelta(minutes=5), "id": endpoint_ids["c1"]})
                session.execute(text("UPDATE relay_sessions SET last_seen_at=:at, state='closed', closed_at=:at WHERE id=:id"), {"at": now - timedelta(minutes=4), "id": endpoint_ids["c2"]})
                session.execute(text("UPDATE relay_sessions SET last_seen_at=:at WHERE id=:id"), {"at": now, "id": endpoint_ids["c3"]})
                session.commit()
                def add_delivery(name: str, state: str, *, expires_at: datetime, lease_expires_at: datetime | None = None) -> None:
                    message_id = f"message-{name}"
                    session.add(RelayMessageRecord(id=message_id, sender_runtime="codex", sender_session_ref="sender", sender_endpoint_id=None, recipient_selector="codex:same", container_ref="sender", payload=name, redacted=0, created_at=now - timedelta(minutes=1), expires_at=expires_at))
                    session.add(RelayDeliveryRecord(id=f"delivery-{name}", message_id=message_id, recipient_runtime="codex", recipient_session_ref="same", recipient_endpoint_id=endpoint_ids["c1"], recipient_container_ref="c1", state=state, attempts=1, lease_expires_at=lease_expires_at))
                future = now + timedelta(hours=1)
                add_delivery("pending", "pending", expires_at=future)
                add_delivery("elapsed", "claimed", expires_at=future, lease_expires_at=now - timedelta(seconds=1))
                add_delivery("live", "claimed", expires_at=future, lease_expires_at=now + timedelta(minutes=5))
                add_delivery("null-lease", "claimed", expires_at=future)
                add_delivery("exact-expiry", "pending", expires_at=now)
                add_delivery("delivered", "delivered", expires_at=future)
                add_delivery("suppressed", "suppressed", expires_at=future)
                add_delivery("stored-expired", "expired", expires_at=future)
                session.commit()
            before = client.get("/dashboard/api/relay/summary").json()
            sessions = client.get("/dashboard/api/relay/sessions?limit=1&container_ref=c1").json()
            messages = client.get("/dashboard/api/relay/messages?limit=1").json()
            after = client.get("/dashboard/api/relay/summary").json()
        diagnostic = before["possible_identity_collisions"]
        assert diagnostic["group_count"] == 1
        assert diagnostic["endpoint_count"] == 3
        assert diagnostic["claimable_delivery_count"] == 2
        group = next(item for item in diagnostic["groups"] if item["most_recent_endpoint_id"] == endpoint_ids["c3"])
        assert group["claimable_delivery_count"] == 2
        assert any(item["is_most_recent_candidate"] for item in group["endpoints"])
        assert sessions["sessions"][0]["possible_identity_collision"]["endpoint_claimable_delivery_count"] == 2
        assert messages["endpoint_sessions"]
        assert before["deliveries"]["pending_now"] == after["deliveries"]["pending_now"]
        def without_live_ages(value):
            if isinstance(value, dict):
                return {
                    key: without_live_ages(item)
                    for key, item in value.items()
                    if not key.endswith("age_seconds") and key != "observed_at"
                }
            if isinstance(value, list):
                return [without_live_ages(item) for item in value]
            return value

        assert without_live_ages(before) == without_live_ages(after)

    def test_possible_identity_collision_evaluates_hidden_siblings_and_separate_relay_store(self, tmp_path: Path) -> None:
        config = replace(_test_config(tmp_path), relay_sqlite_url=f"sqlite:///{tmp_path / 'relay.db'}")
        app = create_app(config)
        with TestClient(app) as client:
            for container in ("c1", "c2", "c3"):
                assert client.post("/relay/turn", json={"runtime": "codex", "session_ref": "hidden", "container_ref": container}).status_code == 200
            endpoint_id = next(
                item["id"]
                for item in client.get("/dashboard/api/relay/sessions").json()["sessions"]
                if item["container_ref"] == "c1"
            )
            now = datetime.now(timezone.utc)
            with app.state.pallium_service._storage._relay_session_factory() as session:
                session.execute(text(
                    "UPDATE relay_sessions SET state='closed', closed_at=:at "
                    "WHERE container_ref='c2'"
                ), {"at": now})
                session.execute(text(
                    "UPDATE relay_sessions SET last_seen_at=:at "
                    "WHERE container_ref='c3'"
                ), {"at": now - timedelta(days=2)})
                session.commit()
            assert client.post("/relay/messages", json={
                "sender_runtime": "codex", "sender_session_ref": "hidden",
                "recipient": endpoint_id, "container_ref": "c1", "payload": "waiting",
            }).status_code == 200
            visible = client.get("/dashboard/api/relay/sessions?lifecycle=recent&limit=1").json()
            summary = client.get("/dashboard/api/relay/summary").json()
            assert visible["total"] == 1
            visible_collision = visible["sessions"][0]["possible_identity_collision"]
            assert visible_collision["group_endpoint_count"] == 3
            assert visible_collision["group_claimable_delivery_count"] == 1
            assert summary["possible_identity_collisions"]["endpoint_count"] == 3
            assert summary["possible_identity_collisions"]["details_truncated"] is False
            assert client.get("/dashboard/api/relay/sessions?container_ref=missing").json()["total"] == 0

class TestDashboardRelayIdentityCollisionBoundaries:
    def test_collision_details_are_whole_group_bounded_with_complete_totals(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        now = datetime.now(timezone.utc).replace(microsecond=0)
        with TestClient(app) as client:
            with app.state.pallium_service._storage._relay_session_factory() as session:
                for index in range(101):
                    session.add(RelaySessionRecord(
                        id=f"bound-{index}", runtime="codex", session_ref="bounded",
                        container_ref=f"container-{index}", state="active",
                        first_seen_at=now, last_seen_at=now,
                    ))
                for index in range(100):
                    session.add(RelaySessionRecord(
                        id=f"exact-{index}", runtime="codex", session_ref="exact",
                        container_ref=f"exact-container-{index}", state="active",
                        first_seen_at=now, last_seen_at=now,
                    ))
                for name, endpoint_id in (("bounded", "bound-0"), ("exact", "exact-0")):
                    session.add(RelayMessageRecord(
                        id=f"{name}-message", sender_runtime="codex", sender_session_ref="sender",
                        recipient_selector=endpoint_id, container_ref="sender", payload=name,
                        created_at=now - timedelta(minutes=1), expires_at=now + timedelta(hours=1),
                    ))
                    session.add(RelayDeliveryRecord(
                        id=f"{name}-delivery", message_id=f"{name}-message",
                        recipient_runtime="codex", recipient_session_ref=name,
                        recipient_endpoint_id=endpoint_id, recipient_container_ref=name,
                        state="pending", attempts=0,
                    ))
                session.commit()
            body = client.get("/dashboard/api/relay/summary").json()["possible_identity_collisions"]
            oversized = client.get("/dashboard/api/relay/sessions", params={
                "container_ref": "container-0", "limit": 1,
            }).json()["sessions"][0]["possible_identity_collision"]
        assert oversized["group_endpoint_count"] == 101
        assert oversized["group_claimable_delivery_count"] == 1
        assert body["group_count"] == 2
        assert body["endpoint_count"] == 201
        assert body["detail_group_limit"] == 20
        assert body["detail_endpoint_limit"] == 100
        assert body["details_truncated"] is True
        assert {group["session_ref"] for group in body["groups"]} == {"exact"}
        assert len(body["groups"][0]["endpoints"]) == 100

    def test_candidate_requires_unique_latest_active_recent_endpoint(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        now = datetime.now(timezone.utc).replace(microsecond=0)
        with TestClient(app) as client:
            for index, state in enumerate(("active", "active", "closed", "unreachable")):
                response = client.post("/relay/turn", json={"runtime": "codex", "session_ref": "candidate", "container_ref": f"cand-{index}"})
                assert response.status_code == 200
            endpoints = client.get("/dashboard/api/relay/sessions?limit=10").json()["sessions"]
            target_id = next(row["id"] for row in endpoints if row["container_ref"] == "cand-0")
            assert client.post("/relay/messages", json={
                "sender_runtime": "codex", "sender_session_ref": "candidate",
                "recipient": target_id, "container_ref": "cand-0", "payload": "candidate",
            }).status_code == 200
            with app.state.pallium_service._storage._relay_session_factory() as session:
                for index, row in enumerate(endpoints):
                    session.execute(text("UPDATE relay_sessions SET state=:state, last_seen_at=:at, closed_at=:closed WHERE id=:id"), {
                        "state": "active", "at": now - timedelta(minutes=index), "closed": None, "id": row["id"],
                    })
                session.execute(text("UPDATE relay_sessions SET state='closed', last_seen_at=:at, closed_at=:at WHERE container_ref='cand-2'"), {"at": now - timedelta(minutes=2)})
                session.execute(text("UPDATE relay_sessions SET state='unreachable', last_seen_at=:at WHERE container_ref='cand-3'"), {"at": now - timedelta(minutes=1)})
                session.commit()
            diagnostic = client.get("/dashboard/api/relay/summary").json()["possible_identity_collisions"]
            group = next(item for item in diagnostic["groups"] if item["session_ref"] == "candidate")
            assert group["most_recent_endpoint_id"] is None
            with app.state.pallium_service._storage._relay_session_factory() as session:
                session.execute(text("UPDATE relay_sessions SET state='active', last_seen_at=:at WHERE container_ref='cand-3'"), {"at": now - timedelta(seconds=1)})
                session.commit()
            diagnostic = client.get("/dashboard/api/relay/summary").json()["possible_identity_collisions"]
            group = next(item for item in diagnostic["groups"] if item["session_ref"] == "candidate")
            assert group["most_recent_endpoint_id"] == next(row["id"] for row in endpoints if row["container_ref"] == "cand-3")
            anchor = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=1)

            def frozen_candidate() -> str | None:
                page = client.get("/dashboard/api/relay/messages", params={"until": anchor.isoformat()}).json()
                endpoint = next(row for row in page["endpoint_sessions"] if row["id"] == target_id)
                return endpoint["possible_identity_collision"]["most_recent_endpoint_id"]

            with app.state.pallium_service._storage._relay_session_factory() as session:
                session.execute(text("UPDATE relay_sessions SET state='active', closed_at=NULL, last_seen_at=:at WHERE session_ref='candidate'"), {"at": anchor - timedelta(hours=26)})
                session.execute(text("UPDATE relay_sessions SET state='closed', closed_at=:at, last_seen_at=:at WHERE container_ref='cand-2'"), {"at": anchor - timedelta(hours=1)})
                session.commit()
            assert frozen_candidate() is None
            with app.state.pallium_service._storage._relay_session_factory() as session:
                session.execute(text("UPDATE relay_sessions SET state='active', closed_at=NULL, last_seen_at=:at WHERE container_ref IN ('cand-2', 'cand-3')"), {"at": anchor - timedelta(hours=1)})
                session.commit()
            assert frozen_candidate() is None
            with app.state.pallium_service._storage._relay_session_factory() as session:
                session.execute(text("UPDATE relay_sessions SET state='active', closed_at=NULL, last_seen_at=:at WHERE session_ref='candidate'"), {"at": anchor - timedelta(hours=26)})
                session.execute(text("UPDATE relay_sessions SET last_seen_at=:at WHERE container_ref='cand-3'"), {"at": anchor - timedelta(hours=24, seconds=1)})
                session.commit()
            assert frozen_candidate() is None
            with app.state.pallium_service._storage._relay_session_factory() as session:
                session.execute(text("UPDATE relay_sessions SET last_seen_at=:at WHERE container_ref='cand-3'"), {"at": anchor - timedelta(hours=24)})
                session.commit()
            assert frozen_candidate() == next(row["id"] for row in endpoints if row["container_ref"] == "cand-3")

    def test_identity_key_is_runtime_scoped_and_missing_endpoint_metadata_is_safe(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            for runtime in ("codex", "claude-code"):
                assert client.post("/relay/turn", json={"runtime": runtime, "session_ref": "same", "container_ref": runtime}).status_code == 200
            with app.state.pallium_service._storage._relay_session_factory() as session:
                session.add(RelayDeliveryRecord(id="missing-endpoint-delivery", message_id="missing-endpoint-message", recipient_runtime="codex", recipient_session_ref="same", recipient_endpoint_id=None, recipient_container_ref=None, state="pending", attempts=0))
                session.add(RelayMessageRecord(id="missing-endpoint-message", sender_runtime="codex", sender_session_ref="sender", recipient_selector="codex:same", container_ref="sender", payload="<safe>", created_at=datetime.now(timezone.utc), expires_at=datetime.now(timezone.utc) + timedelta(hours=1)))
                session.commit()
            body = client.get("/dashboard/api/relay/summary").json()["possible_identity_collisions"]
        assert body["group_count"] == 0

    def test_collision_group_detail_limit_preserves_complete_totals(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        now = datetime.now(timezone.utc).replace(microsecond=0)

        def add_group(session, index: int) -> None:
            session_ref = f"group-{index:02d}"
            for sibling in range(2):
                session.add(RelaySessionRecord(
                    id=f"{session_ref}-{sibling}", runtime="codex", session_ref=session_ref,
                    container_ref=f"{session_ref}-container-{sibling}", state="active",
                    first_seen_at=now, last_seen_at=now,
                ))
            session.add(RelayMessageRecord(
                id=f"{session_ref}-message", sender_runtime="codex", sender_session_ref="sender",
                recipient_selector=f"{session_ref}-0", container_ref="sender", payload=session_ref,
                created_at=now - timedelta(minutes=1), expires_at=now + timedelta(hours=1),
            ))
            session.add(RelayDeliveryRecord(
                id=f"{session_ref}-delivery", message_id=f"{session_ref}-message",
                recipient_runtime="codex", recipient_session_ref=session_ref,
                recipient_endpoint_id=f"{session_ref}-0", recipient_container_ref=session_ref,
                state="pending", attempts=0,
            ))

        with TestClient(app) as client:
            with app.state.pallium_service._storage._relay_session_factory() as session:
                for index in range(20):
                    add_group(session, index)
                session.commit()
            exact = client.get("/dashboard/api/relay/summary").json()["possible_identity_collisions"]
            assert exact["group_count"] == exact["detail_group_limit"] == 20
            assert len(exact["groups"]) == 20
            assert exact["details_truncated"] is False
            with app.state.pallium_service._storage._relay_session_factory() as session:
                add_group(session, 20)
                session.commit()
            body = client.get("/dashboard/api/relay/summary").json()["possible_identity_collisions"]
        assert body["group_count"] == 21
        assert body["endpoint_count"] == 42
        assert body["claimable_delivery_count"] == 21
        assert len(body["groups"]) == body["detail_group_limit"] == 20
        assert sum(len(group["endpoints"]) for group in body["groups"]) == 40
        assert body["details_truncated"] is True
    def test_collision_diagnostic_tracks_send_ack_move_close_and_reopen_lifecycle(
        self, tmp_path: Path,
    ) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            sender = client.post("/relay/turn", json={
                "runtime": "claude-code", "session_ref": "sender",
                "container_ref": "journey-sender",
            }).json()["session"]
            first = client.post("/relay/turn", json={
                "runtime": "codex", "session_ref": "journey",
                "container_ref": "journey-a",
            }).json()["session"]
            client.post("/relay/turn", json={
                "runtime": "codex", "session_ref": "journey",
                "container_ref": "journey-b",
            }).raise_for_status()

            def send(payload: str) -> dict:
                return client.post("/relay/messages", json={
                    "sender_runtime": "claude-code",
                    "sender_session_ref": sender["session_ref"],
                    "recipient": first["endpoint_id"],
                    "container_ref": "journey-sender",
                    "payload": payload,
                }).json()

            sent = send("lifecycle")
            group = next(
                row for row in client.get(
                    "/dashboard/api/relay/summary"
                ).json()["possible_identity_collisions"]["groups"]
                if row["session_ref"] == "journey"
            )
            assert group["claimable_delivery_count"] == 1

            claimed = client.post("/relay/turn", json={
                "runtime": "codex", "session_ref": "journey",
                "container_ref": "journey-a",
            }).json()["deliveries"][0]
            live_claim = client.get(
                "/dashboard/api/relay/summary"
            ).json()["possible_identity_collisions"]
            assert live_claim["group_count"] == 0
            assert live_claim["claimable_delivery_count"] == 0
            client.post("/relay/deliveries/ack", json={
                "delivery_id": claimed["delivery_id"],
                "claim_token": claimed["claim_token"],
                "container_ref": "journey-a",
            }).raise_for_status()
            assert client.get(
                "/dashboard/api/relay/summary"
            ).json()["possible_identity_collisions"]["group_count"] == 0

            historical = send("pending across move")
            moved = client.post("/relay/turn", json={
                "runtime": "codex", "session_ref": "journey",
                "container_ref": "journey-c",
                "previous_container_ref": "journey-a",
                "previous_endpoint_id": first["endpoint_id"],
                "previous_scope_generation": first["scope_generation"],
                "max_chars": 1,
            })
            assert moved.status_code == 200
            moved_session = moved.json()["session"]
            assert moved_session["endpoint_id"] == first["endpoint_id"]
            independent = client.post("/relay/turn", json={
                "runtime": "codex", "session_ref": "journey",
                "container_ref": "journey-b",
            }).json()
            assert independent["deliveries"] == []
            retained = client.get(
                "/dashboard/api/relay/summary"
            ).json()["possible_identity_collisions"]
            retained_group = next(
                row for row in retained["groups"] if row["session_ref"] == "journey"
            )
            assert retained_group["claimable_delivery_count"] == 1

            page = client.get("/dashboard/api/relay/messages").json()
            message = next(row for row in page["messages"] if row["id"] == historical["message_id"])
            delivery = message["deliveries"][0]
            assert delivery["state"] == "pending"
            assert delivery["recipient_endpoint_id"] == first["endpoint_id"]
            assert delivery["recipient_container_ref"] == "journey-a"
            current = next(row for row in page["endpoint_sessions"] if row["id"] == first["endpoint_id"])
            assert current["container_ref"] == "journey-c"
            assert current["possible_identity_collision"]["endpoint_claimable_delivery_count"] == 1

            moved_claim = client.post("/relay/turn", json={
                "runtime": "codex", "session_ref": "journey",
                "container_ref": "journey-c",
            }).json()["deliveries"][0]
            client.post("/relay/deliveries/ack", json={
                "delivery_id": moved_claim["delivery_id"],
                "claim_token": moved_claim["claim_token"],
                "container_ref": "journey-c",
            }).raise_for_status()
            assert client.get(
                "/dashboard/api/relay/summary"
            ).json()["possible_identity_collisions"]["group_count"] == 0

            client.post("/relay/sessions/close", json={
                "runtime": "codex", "session_ref": "journey",
                "container_ref": "journey-c",
            }).raise_for_status()
            closed = client.get("/dashboard/api/relay/sessions", params={
                "endpoint_id": first["endpoint_id"],
            }).json()["sessions"][0]
            assert closed["lifecycle"] == "closed"
            assert "possible_identity_collision" not in closed
            reopened = client.post("/relay/turn", json={
                "runtime": "codex", "session_ref": "journey",
                "container_ref": "journey-c",
            }).json()["session"]
            assert reopened["endpoint_id"] == moved_session["endpoint_id"]
            assert reopened["state"] == "recent"
            recent = client.get("/dashboard/api/relay/sessions", params={
                "endpoint_id": first["endpoint_id"],
            }).json()["sessions"][0]
            assert recent["lifecycle"] == "recent"
            assert "possible_identity_collision" not in recent
            delivered = next(
                row for row in client.get("/dashboard/api/relay/messages").json()["messages"]
                if row["id"] == sent["message_id"]
            )
            assert delivered["deliveries"][0]["state"] == "delivered"
    def test_collision_aggregate_and_details_share_one_sqlite_snapshot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        app = create_app(_test_config(tmp_path))
        now = datetime.now(timezone.utc).replace(microsecond=0)
        storage = app.state.pallium_service._storage
        factory = storage._relay_session_factory
        with factory.begin() as session:
            for index in range(100):
                session.add(RelaySessionRecord(
                    id=f"snapshot-{index}", runtime="codex", session_ref="snapshot",
                    container_ref=f"snapshot-container-{index}", state="active",
                    first_seen_at=now, last_seen_at=now,
                ))
            session.add(RelayMessageRecord(
                id="snapshot-message", sender_runtime="codex", sender_session_ref="sender",
                recipient_selector="snapshot-0", container_ref="sender", payload="snapshot",
                created_at=now - timedelta(minutes=1), expires_at=now + timedelta(hours=1),
            ))
            session.add(RelayDeliveryRecord(
                id="snapshot-delivery", message_id="snapshot-message",
                recipient_runtime="codex", recipient_session_ref="snapshot",
                recipient_endpoint_id="snapshot-0", recipient_container_ref="snapshot",
                state="pending", attempts=0,
            ))
        original_execute = factory.class_.execute
        inserted = False

        def interleave(session, statement, *args, **kwargs):
            nonlocal inserted
            result = original_execute(session, statement, *args, **kwargs)
            sql = str(statement)
            if not inserted and "group_count" in sql and "dashboard_relay_collision_groups" in sql:
                inserted = True
                with factory.begin() as writer:
                    writer.add(RelaySessionRecord(
                        id="snapshot-100", runtime="codex", session_ref="snapshot",
                        container_ref="snapshot-container-100", state="active",
                        first_seen_at=now, last_seen_at=now,
                    ))
            return result

        monkeypatch.setattr(factory.class_, "execute", interleave)
        with TestClient(app) as client:
            first = client.get("/dashboard/api/relay/summary").json()["possible_identity_collisions"]
            assert inserted is True
            assert first["endpoint_count"] == 100
            assert len(first["groups"][0]["endpoints"]) == 100
            assert first["details_truncated"] is False
            monkeypatch.setattr(factory.class_, "execute", original_execute)
            second = client.get("/dashboard/api/relay/summary").json()["possible_identity_collisions"]
        assert second["endpoint_count"] == 101
        assert second["groups"] == []
        assert second["details_truncated"] is True

    def test_unicode_identity_exact_time_boundaries_and_reads_are_non_mutating(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        identity = "<東京&>"
        with TestClient(app) as client:
            for container in ("unicode-a", "unicode-b"):
                assert client.post("/relay/turn", json={
                    "runtime": "codex", "session_ref": identity, "container_ref": container,
                }).status_code == 200
            endpoints = client.get("/dashboard/api/relay/sessions").json()["sessions"]
            endpoint_id = next(row["id"] for row in endpoints if row["container_ref"] == "unicode-a")
            anchor = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=1)
            storage = app.state.pallium_service._storage
            with storage._relay_session_factory() as session:
                for name, expires_at, state, lease in (
                    ("lease", anchor + timedelta(hours=1), "claimed", anchor),
                    ("expiry", anchor, "pending", None),
                ):
                    session.add(RelayMessageRecord(
                        id=f"boundary-{name}-message", sender_runtime="codex", sender_session_ref="sender",
                        recipient_selector=endpoint_id, container_ref="sender", payload=name,
                        created_at=anchor - timedelta(minutes=1), expires_at=expires_at,
                    ))
                    session.add(RelayDeliveryRecord(
                        id=f"boundary-{name}-delivery", message_id=f"boundary-{name}-message",
                        recipient_runtime="codex", recipient_session_ref=identity,
                        recipient_endpoint_id=endpoint_id, recipient_container_ref="unicode-a",
                        state=state, attempts=3, claim_token="secret-token" if state == "claimed" else None,
                        claimed_at=anchor - timedelta(minutes=2) if state == "claimed" else None,
                        lease_expires_at=lease,
                    ))
                session.commit()
                before = session.execute(text(
                    "SELECT d.state, d.attempts, d.claim_token, d.claimed_at, d.lease_expires_at, m.expires_at "
                    "FROM relay_deliveries d JOIN relay_messages m ON m.id=d.message_id "
                    "WHERE d.id='boundary-lease-delivery'"
                )).one()
            page = client.get("/dashboard/api/relay/messages", params={"until": anchor.isoformat()}).json()
            endpoint = next(row for row in page["endpoint_sessions"] if row["id"] == endpoint_id)
            collision = endpoint["possible_identity_collision"]
            assert collision["group_endpoint_count"] == 2
            assert collision["group_claimable_delivery_count"] == 1
            assert collision["endpoint_claimable_delivery_count"] == 1
            assert identity in str(page)
            assert "secret-token" not in str(page)
            with storage._relay_session_factory() as session:
                after = session.execute(text(
                    "SELECT d.state, d.attempts, d.claim_token, d.claimed_at, d.lease_expires_at, m.expires_at "
                    "FROM relay_deliveries d JOIN relay_messages m ON m.id=d.message_id "
                    "WHERE d.id='boundary-lease-delivery'"
                )).one()
            assert before == after
            def relay_state():
                with storage._relay_session_factory() as session:
                    return tuple(
                        tuple(session.execute(text(
                            f"SELECT * FROM {table} ORDER BY id"
                        )).all())
                        for table in ("relay_sessions", "relay_messages", "relay_deliveries")
                    )
            before_read = relay_state()
            frozen_again = client.get("/dashboard/api/relay/messages", params={"until": anchor.isoformat()}).json()
            assert frozen_again == page
            assert relay_state() == before_read
            with storage._relay_session_factory() as session:
                session.add(RelayMessageRecord(
                    id="after-anchor-message", sender_runtime="codex", sender_session_ref="sender",
                    recipient_selector=endpoint_id, container_ref="sender", payload="after-anchor",
                    created_at=anchor + timedelta(seconds=1), expires_at=anchor + timedelta(hours=1),
                ))
                session.add(RelayDeliveryRecord(
                    id="after-anchor-delivery", message_id="after-anchor-message", recipient_runtime="codex",
                    recipient_session_ref=identity, recipient_endpoint_id=endpoint_id,
                    recipient_container_ref="unicode-a", state="pending", attempts=0,
                ))
                session.commit()
            before_frozen_read = relay_state()
            frozen_page = client.get("/dashboard/api/relay/messages", params={"until": anchor.isoformat()}).json()
            frozen_endpoint = next(row for row in frozen_page["endpoint_sessions"] if row["id"] == endpoint_id)
            assert not any(row["id"] == "after-anchor-message" for row in frozen_page["messages"])
            assert frozen_endpoint["possible_identity_collision"]["group_claimable_delivery_count"] == 1
            assert relay_state() == before_frozen_read

class TestDashboardPage:

    def test_dashboard_returns_html(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            resp = client.get("/dashboard")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]

    def test_static_logo_served(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            resp = client.get("/static/logo/pallium_header.png")
        assert resp.status_code == 200
        assert "image" in resp.headers["content-type"]


class TestDashboardIntegration:

    def test_dashboard_html_contains_key_elements(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            resp = client.get("/dashboard")
        html = resp.text
        assert "Pallium Dashboard" in html
        assert "Pallium" in html
        assert "fetchStatus" in html
        assert "/dashboard/api/memories" in html
        assert "/dashboard/api/relay/summary" in html
        assert '<section id="operational-summary"' in html
        assert "summary.hidden = false" in html
        assert "Agent Relay" in html
        assert 'class="table-scroll"' in html
        assert "@media (max-width: 600px)" in html
        assert 'id="relay-work-ref-panel"' in html
        assert 'id="relay-work-ref-clear"' in html
        assert "workRefGeneration" in html
        assert "Load more sessions" in html
        assert "params.set('container_ref',lookup.container)" in html
        assert '/dashboard/api/relay/sessions/' in html

    def test_dashboard_html_has_dual_time_endpoints_wired(self, tmp_path: Path) -> None:
        """Regression guard: the dashboard must call the new /metrics/totals
        endpoint and render the dual-time tiles + hourly stacked bar that
        depend on it. If a refactor accidentally removes any of these, the
        UI silently falls back to since-restart counters and loses the
        24h vs all-time comparison the user explicitly asked for."""
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            resp = client.get("/dashboard")
        html = resp.text
        # New endpoint wiring
        assert "/dashboard/api/metrics/totals" in html
        assert "fetchMetricsTotals" in html
        # Dual-time atom + sparkline + stacked-bar renderers
        assert "renderQueryTiles" in html
        assert "qa-derived-mode" in html
        assert "automatic injection: " in html
        assert "Pallium does not search derived memory automatically" in html
        assert "renderSparkline" in html
        assert "renderStackedBars" in html
        # Skip-reason trend (24h + 7d + delta)
        assert "fetchSkipReasonStats" in html
        assert "renderSkipReasonsTable" in html
        # Extraction Health card backed by queue/health.recent_failures
        assert "fetchExtractionFailures" in html
        assert "extraction-fail-list" in html

    def test_memories_display_text_extraction(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            service = app.state.pallium_service
            mo = MemoryObject(
                type="investigation_outcome",
                schema_id="test",
                schema_version="1.0",
                payload={"investigation_outcome": "Found root cause in parser", "other": "data"},
                lifecycle="active",
                created_at=datetime(2026, 4, 28, 10, 0, 0, tzinfo=timezone.utc),
            )
            service._storage.create_memory_object(mo)
            resp = client.get("/dashboard/api/memories")
        body = resp.json()
        assert body["memories"][0]["display_text"] == "Found root cause in parser"

    def test_memories_operational_fact_renders_subject(self, tmp_path: Path) -> None:
        """Regression: operational_fact rows must NOT render as '<no summary>'.

        The type's payload uses ``subject`` (and ``artifact``) rather than
        ``summary``/``statement``. The dashboard endpoint must surface
        those via the shared ``subject_text_for_payload`` helper + the
        ``subject`` key in ``_DISPLAY_TEXT_KEYS``.
        """
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            service = app.state.pallium_service
            mo = MemoryObject(
                type="operational_fact",
                schema_id="agent_work_trace.operational_fact",
                schema_version="v1",
                payload={
                    "command_family": "python",
                    "artifact_role": "interpreter",
                    "scope_kind": "machine_repo",
                    "scope_ref": "test@machine:hash",
                    "subject": "python: .venv/Scripts/python.exe",
                    "artifact": ".venv/Scripts/python.exe",
                    "artifact_normalized": ".venv/scripts/python.exe",
                    "origin": "agent_inferred",
                    "use_counters": {
                        "reuse_count": 1,
                        "success_count": 0,
                        "failure_count": 0,
                        "last_used_at": None,
                        "last_confirmed_at": None,
                    },
                },
                lifecycle="active",
                created_at=datetime(2026, 7, 2, 10, 0, 0, tzinfo=timezone.utc),
            )
            service._storage.create_memory_object(mo)
            resp = client.get("/dashboard/api/memories")
        body = resp.json()
        assert len(body["memories"]) == 1
        m = body["memories"][0]
        # display_text (SUMMARY column) must have content, not empty.
        assert m["display_text"], (
            f"operational_fact display_text was empty: {m!r}"
        )
        assert "python" in m["display_text"].lower()
        # subject field is also populated so tooltips / details work.
        assert m["subject"], "operational_fact subject was empty"

    def test_memories_subject_falls_back_when_column_null(self, tmp_path: Path) -> None:
        """The dashboard falls back to subject_text_for_payload when the
        DB column is NULL (older rows written before the subject writer
        landed). Applies to any type whose payload has 'subject'.
        """
        from sqlalchemy import text as _text

        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            service = app.state.pallium_service
            mo = MemoryObject(
                type="operational_fact",
                schema_id="agent_work_trace.operational_fact",
                schema_version="v1",
                payload={
                    "subject": "shell: uv sync",
                    "artifact": "uv sync",
                    "command_family": "uv",
                    "artifact_role": "runner",
                    "scope_kind": "repo",
                    "scope_ref": "test",
                    "origin": "agent_inferred",
                },
                lifecycle="active",
                created_at=datetime(2026, 7, 2, 10, 0, 0, tzinfo=timezone.utc),
            )
            service._storage.create_memory_object(mo)
            # Simulate an older row: null the subject column directly.
            with service._storage._engine.begin() as conn:
                conn.execute(_text("UPDATE memory_objects SET subject=NULL"))
            resp = client.get("/dashboard/api/memories")
        body = resp.json()
        m = body["memories"][0]
        assert m["subject"] == "shell: uv sync"
        assert m["display_text"] == "shell: uv sync"

    def test_memories_default_lifecycle_shows_all(self, tmp_path: Path) -> None:
        """When no lifecycle filter is passed, all lifecycles are returned."""
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            _seed_memory(app, type="decision", lifecycle="active")
            _seed_memory(app, type="decision", lifecycle="suppressed")
            _seed_memory(app, type="decision", lifecycle="superseded")
            resp = client.get("/dashboard/api/memories")
        body = resp.json()
        assert body["total"] == 3

    def test_search_filters_by_payload(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            service = app.state.pallium_service
            from core.models import MemoryObject, SourceItem
            mo1 = MemoryObject(
                type="decision", schema_id="test", schema_version="1.0",
                payload={"summary": "Use PostgreSQL for the database"},
                lifecycle="active",
                created_at=datetime(2026, 4, 28, 10, 0, 0, tzinfo=timezone.utc),
            )
            mo2 = MemoryObject(
                type="decision", schema_id="test", schema_version="1.0",
                payload={"summary": "Deploy to Kubernetes"},
                lifecycle="active",
                created_at=datetime(2026, 4, 28, 11, 0, 0, tzinfo=timezone.utc),
            )
            service._storage.create_memory_object(mo1)
            service._storage.create_memory_object(mo2)
            resp = client.get("/dashboard/api/memories?search=PostgreSQL")
        body = resp.json()
        assert body["total"] == 1
        assert "PostgreSQL" in body["memories"][0]["display_text"]


class TestDashboardTwoViewShell:
    """The dashboard HTML must ship the two-view shell markers so the
    Operations / Relay switch is covered by the substring guard."""

    def test_html_contains_two_view_switch(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            resp = client.get("/dashboard")
        html = resp.text
        # Tab buttons + switch function
        assert 'id="tab-operational"' in html
        assert 'id="tab-relay"' in html
        assert "switchView(" in html
        # Both view containers present (CSS display toggle, both in DOM)
        assert 'id="view-operational"' in html
        assert 'id="view-how-it-helps"' in html
        # The "How memory helps" label + the funnel pill + report wiring
        assert "How memory helps" in html
        assert 'id="funnel-pill"' in html
        assert "fetchEffectivenessReports" in html
        assert "Functional outcome evidence" in html
        assert "We do not know yet whether pulled-up history helped." in html
        assert "does not show that Pallium improved real work." in html
        assert "hand-reviewed examples" in html
        # Derivation research leads with human conclusions; jargon stays secondary.
        assert "Are compact memories helping?" in html
        assert "Can it find the right past information?" in html
        assert "Are compact memories created faithfully?" in html
        assert "Original conversation history found the expected evidence" in html
        assert "Accuracy was not checked in this run." in html
        assert "This is not a success rate." in html
        assert "Technical details" in html
        assert ">Raw / Derived / Hybrid<" not in html
        assert "recovery ·" not in html

    def test_plain_language_renderers_execute(self) -> None:
        """Execute the shipped JS against present, missing, null, and judged reports."""
        import shutil
        import subprocess

        node = shutil.which("node")
        if node is None:
            pytest.skip("Node.js is required for the dashboard renderer contract test")
        repo_root = Path(__file__).resolve().parents[1]
        result = subprocess.run(
            [
                node,
                str(Path(__file__).with_name("dashboard_plain_language_renderer.mjs")),
                str(repo_root / "app" / "dashboard.html"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "all cases passed" in result.stdout


class TestDashboardEffectivenessReports:
    """The read-only report endpoint: empty-safe 200 when absent, parsed
    JSON + last_modified when present, and traversal-proof (fixed keys only)."""

    def test_empty_state_when_dir_absent(self, tmp_path: Path, monkeypatch) -> None:
        # cwd where .local/research/ does not exist → present-but-empty 200
        monkeypatch.chdir(tmp_path)
        app = create_app(_roi_config(tmp_path))
        with TestClient(app) as client:
            resp = client.get("/dashboard/api/effectiveness/reports")
        assert resp.status_code == 200
        body = resp.json()
        assert set(body["reports"].keys()) == {"raw_derived_hybrid", "derivation_fidelity", "reuse_judge_calibration", "historical_lookup_measurement", "historical_lookup_judge"}
        for entry in body["reports"].values():
            assert entry["available"] is False
            assert entry["last_modified"] is None

    def test_serves_parsed_report_and_mtime_when_present(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.chdir(tmp_path)
        research = tmp_path / ".local" / "research"
        research.mkdir(parents=True)
        payload = {"eval": "raw_derived_hybrid.v1", "query_count": 7}
        (research / "raw_derived_hybrid_report.json").write_text(
            __import__("json").dumps(payload), encoding="utf-8"
        )
        app = create_app(_roi_config(tmp_path))
        with TestClient(app) as client:
            resp = client.get("/dashboard/api/effectiveness/reports")
        assert resp.status_code == 200
        body = resp.json()
        rdh = body["reports"]["raw_derived_hybrid"]
        assert rdh["available"] is True
        assert rdh["report"] == payload
        assert rdh["last_modified"] is not None
        # The other, unwritten report stays empty-safe
        assert body["reports"]["derivation_fidelity"]["available"] is False

    def test_non_finite_floats_are_sanitized(self, tmp_path: Path, monkeypatch) -> None:
        """A report with NaN/Infinity (json.loads accepts them) must be coerced
        to null so the HTTP response is strictly valid JSON — otherwise a
        browser fetch().json() would reject bare NaN and break the panel."""
        import json as _json
        monkeypatch.chdir(tmp_path)
        research = tmp_path / ".local" / "research"
        research.mkdir(parents=True)
        # allow_nan=True (default) writes literal NaN/Infinity into the file.
        payload = {"coverage": {"item_extraction": {"coverage_rate": float("nan")}},
                   "fidelity": {"misleading_rate": float("inf")}, "query_count": 3}
        (research / "derivation_fidelity_report.json").write_text(
            _json.dumps(payload), encoding="utf-8"
        )
        app = create_app(_roi_config(tmp_path))
        with TestClient(app) as client:
            resp = client.get("/dashboard/api/effectiveness/reports")
        assert resp.status_code == 200
        # Response body must be strictly-parseable JSON (no bare NaN/Infinity).
        raw = resp.text
        assert "NaN" not in raw and "Infinity" not in raw
        rep = resp.json()["reports"]["derivation_fidelity"]["report"]
        assert rep["coverage"]["item_extraction"]["coverage_rate"] is None
        assert rep["fidelity"]["misleading_rate"] is None
        assert rep["query_count"] == 3

    def test_route_ignores_arbitrary_path_param(self, tmp_path: Path, monkeypatch) -> None:
        """Traversal-proof: there is no filename/path param — an arbitrary
        query string resolves the same fixed keys, never an outside file."""
        monkeypatch.chdir(tmp_path)
        app = create_app(_roi_config(tmp_path))
        with TestClient(app) as client:
            resp = client.get(
                "/dashboard/api/effectiveness/reports?report=../../../../etc/passwd"
            )
        assert resp.status_code == 200
        body = resp.json()
        assert set(body["reports"].keys()) == {"raw_derived_hybrid", "derivation_fidelity", "reuse_judge_calibration", "historical_lookup_measurement", "historical_lookup_judge"}

    def test_reports_endpoint_does_not_require_sqlite(self, tmp_path: Path, monkeypatch) -> None:
        """Unlike other /dashboard/api/* routes, the file-backed report
        endpoint returns 200 (not 501) even without a SQLite backend."""
        monkeypatch.chdir(tmp_path)
        app = create_app(_roi_config(tmp_path))
        with TestClient(app) as client:
            resp = client.get("/dashboard/api/effectiveness/reports")
        assert resp.status_code == 200


class TestDashboardContainersEndpoint:

    def test_returns_distinct_containers(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            _seed_memory(app, container_ref="container-a")
            _seed_memory(app, container_ref="container-b")
            _seed_memory(app, container_ref="container-a")
            resp = client.get("/dashboard/api/containers")
        body = resp.json()
        assert body == {"containers": ["container-a", "container-b"]}

    def test_empty_when_no_containers(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            resp = client.get("/dashboard/api/containers")
            history = client.get("/dashboard/api/containers", params={"history": True})
        body = resp.json()
        assert body["containers"] == []
        assert history.json() == {"containers": [], "history_suggestions": []}

    def test_history_suggestions_mix_recency_and_active_days(self, client) -> None:
        now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
        records = []

        # Use past UTC days so the fixture works regardless of time of day.
        def prompt(container, days, **changes):
            occurred = now - timedelta(days=days)
            source_id = f"{container}:{days}:{len(records)}"
            fields = dict(
                id=source_id, source_id=source_id, source_type="chat", content_type="text/plain",
                content="example", container_ref=container, role="user",
                occurred_at=occurred, created_at=occurred,
            )
            records.append(SourceItemRecord(**(fields | changes)))

        for rank, container in enumerate(("newest", "newer", "new", "recent"), 1):
            prompt(container, rank)
        for day in (8, 9, 10):
            prompt("東京-active", day)
        for container in ("active-b", "active-a"):
            for day in (7, 10):
                prompt(container, day)
        for _ in range(6):
            prompt("one-busy-day", 6)
        prompt("legacy", 5, occurred_at=None, role=None, artifact_kind="user_prompt")
        prompt("archived", 40, created_at=now)
        prompt("assistant-only", 1, role="assistant")
        prompt("forgotten-only", 1, forgotten_at=now)
        prompt("global-only", 1, visibility="global")
        prompt("future", -1)
        prompt(None, 1)
        containers = {record.container_ref for record in records if record.container_ref} | {"memory-only"}
        storage = client.app.state.pallium_service._storage
        with storage._session_factory.begin() as session:
            session.add_all(records)
        _seed_memory(client.app, container_ref="memory-only")

        url = "/dashboard/api/containers"
        response = client.get(url, params={"history": True}, headers=_BACKGROUND)
        assert response.status_code == 200
        assert response.json() == {
            "containers": sorted(containers),
            "history_suggestions": [
                "newest", "newer", "new", "recent", "東京-active", "active-a", "active-b", "legacy",
            ],
        }
        assert client.get(url, params={"history": "invalid"}).status_code == 422


class TestDashboardActivityEndpoint:

    def test_returns_recent_memories(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            _seed_memory(app, type="decision")
            _seed_memory(app, type="atomic_fact")
            resp = client.get("/dashboard/api/activity?limit=5")
        body = resp.json()
        assert len(body["items"]) == 2
        assert body["items"][0]["event"] == "memory_created"
        assert "type" in body["items"][0]
        assert "display_text" in body["items"][0]


class TestDashboardFlagsEndpoint:

    def test_returns_flags_for_memory(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            mo = _seed_memory(app, type="decision")
            storage = app.state.pallium_service._storage
            with storage._session_factory() as session:
                session.add(MemoryFlagRecord(
                    id="flag-test-1",
                    memory_object_id=mo.id,
                    reason="incorrect decision",
                    source_ref="test-agent",
                    flagged_at=datetime(2026, 4, 28, 10, 0, 0, tzinfo=timezone.utc),
                ))
                session.commit()
            resp = client.get(f"/dashboard/api/memories/{mo.id}/flags")
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["items"]) == 1
        assert body["items"][0]["reason"] == "incorrect decision"
        assert body["items"][0]["source_ref"] == "test-agent"
        assert body["items"][0]["flagged_at"] is not None

    def test_returns_empty_when_no_flags(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            mo = _seed_memory(app, type="decision")
            resp = client.get(f"/dashboard/api/memories/{mo.id}/flags")
        assert resp.status_code == 200
        assert resp.json()["items"] == []

class TestDashboardSourceAndRelayProjections:
    def test_sources_require_scope_and_apply_optional_exact_actor_filter_forget_and_redaction(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        now = datetime(2026, 9, 7, 12, 0, tzinfo=timezone.utc)
        visible = SourceItem(source_type="turn", source_id="visible", content_type="text/plain",
            content="api_key=AKIA1234567890ABCDEF", metadata={"secret": "AKIA1234567890ABCDEF"},
            container_ref="c1", actor_ref="a1", agent_ref="α-agent", visibility="private", created_at=now)
        other_actor = SourceItem(source_type="turn", source_id="other", content_type="text/plain", content="nope",
            container_ref="c1", actor_ref="a2", visibility="private", created_at=now + timedelta(seconds=1))
        actorless = SourceItem(source_type="turn", source_id="actorless", content_type="text/plain", content="shared",
            container_ref="c1", agent_ref="α-agent", visibility="private", created_at=now + timedelta(seconds=4))
        forgotten = SourceItem(source_type="turn", source_id="forgotten", content_type="text/plain", content="gone",
            container_ref="c1", actor_ref="a1", visibility="private", forgotten_at=now, created_at=now + timedelta(seconds=2))
        note = SourceItem(source_type="turn", source_id="note", content_type="text/plain", content="AKIA1234567890ABCDEF",
            artifact_kind="note", container_ref="c1", actor_ref="a1", agent_ref="α-agent", visibility="private", created_at=now + timedelta(seconds=3))
        app.state.pallium_service._storage.create_source_item(visible)
        app.state.pallium_service._storage.create_source_item(other_actor)
        app.state.pallium_service._storage.create_source_item(actorless)
        app.state.pallium_service._storage.create_source_item(forgotten)
        app.state.pallium_service._storage.create_source_item(note)
        with app.state.pallium_service._storage._session_factory() as session:
            session.execute(text("UPDATE source_items SET forgotten_at=:now WHERE id=:id"), {"now": now, "id": forgotten.id})
            session.commit()
        with TestClient(app) as client:
            assert client.get("/dashboard/api/sources").status_code == 422
            assert client.get("/dashboard/api/sources?container_ref=c1&actor_ref=a1&query_visibility=nope").status_code == 422
            assert client.get("/dashboard/api/sources?container_ref=c1&actor_ref=&query_visibility=private").status_code == 422
            unfiltered = client.get("/dashboard/api/sources?container_ref=c1&query_visibility=private").json()
            assert unfiltered["total"] == 4
            assert [item["id"] for item in unfiltered["sources"]] == [actorless.id, note.id, other_actor.id, visible.id]
            response = client.get("/dashboard/api/sources?container_ref=c1&actor_ref=a1&query_visibility=private&agent_ref=%CE%B1-agent")
            assert response.status_code == 200
            body = response.json()
            assert [item["id"] for item in body["sources"]] == [note.id, visible.id]
            assert "AKIA1234567890ABCDEF" not in body["sources"][1]["content"]
            assert "AKIA1234567890ABCDEF" not in str(body["sources"][1]["metadata"])
            assert body["sources"][0]["content"] == "AKIA1234567890ABCDEF"  # intentional note carve-out
            assert client.get(f"/dashboard/api/sources/{other_actor.id}?container_ref=c1&actor_ref=a1&query_visibility=private").status_code == 404
            assert client.get(f"/dashboard/api/sources/{actorless.id}?container_ref=c1&actor_ref=a1&query_visibility=private").status_code == 404
            assert client.get(f"/dashboard/api/sources/{other_actor.id}?container_ref=c1&query_visibility=private").status_code == 200
            assert client.get(f"/dashboard/api/sources/{forgotten.id}?container_ref=c1&actor_ref=a1&query_visibility=private").status_code == 404
            assert "AKIA1234567890ABCDEF" not in str(client.get("/dashboard/api/activity").json())

    def test_reuse_events_apply_optional_exact_actor_metadata_filter(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        storage = app.state.pallium_service._storage
        now = datetime.now(timezone.utc)
        with storage._session_factory() as session:
            for event_id, actor_ref, visibility in (
                ("event-a", "操作员甲", "private"),
                ("event-b", "操作员乙", "private"),
                ("event-none", None, "private"),
                ("event-global", "操作员甲", "global"),
            ):
                session.add(HistoricalLookupReuseEventRecord(
                    id=event_id, created_at=now, event_type="lookup",
                    container_ref="c1", actor_ref=actor_ref, visibility=visibility,
                ))
            session.commit()

        with TestClient(app) as client:
            base = "/dashboard/api/history/reuse-events?container_ref=c1&query_visibility=private"
            unfiltered = client.get(base).json()
            actor_a = client.get(base + "&actor_ref=%E6%93%8D%E4%BD%9C%E5%91%98%E7%94%B2").json()
            actor_b = client.get(base + "&actor_ref=%E6%93%8D%E4%BD%9C%E5%91%98%E4%B9%99").json()
            assert client.get(base + "&actor_ref=").status_code == 422

        assert unfiltered["total"] == 3
        assert {event["id"] for event in unfiltered["events"]} == {
            "event-a", "event-b", "event-none",
        }
        assert actor_a["total"] == 2
        assert {event["id"] for event in actor_a["events"]} == {"event-a", "event-global"}
        assert actor_b["total"] == 1
        assert actor_b["events"][0]["id"] == "event-b"


    def test_history_projection_never_returns_cached_source_text(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        storage = app.state.pallium_service._storage
        source = SourceItem(source_type="turn", source_id="s", content_type="text/plain", content="private body",
            container_ref="c1", actor_ref="a1", visibility="private")
        storage.create_source_item(source)
        with storage._session_factory() as session:
            session.add(HistoricalLookupReuseEventRecord(id="event", created_at=datetime.now(timezone.utc), event_type="lookup",
                container_ref="c1", actor_ref="a1", visibility="private", query_text="AKIA1234567890ABCDEF",
                request_source_item_id=source.id, exposed_json='[{"source_item_id":"%s","role":"anchor","raw_rank":1,"score":0.9}]' % source.id))
            session.add(HistoricalLookupReuseLabelRecord(id="label", lookup_event_id="event", rater_seed="r", rung="influence",
                rationale="AKIA1234567890ABCDEF", created_at=datetime.now(timezone.utc)))
            session.commit()
        with TestClient(app) as client:
            response = client.get("/dashboard/api/history/reuse-events?container_ref=c1&actor_ref=a1&query_visibility=private")
        assert response.status_code == 200
        item = response.json()["events"][0]
        assert item["request_source_item"] == {"id": source.id, "available": True}
        assert item["exposed"][0]["source_item_id"] == source.id
        assert item["exposed"][0]["role"] == "anchor"
        assert "private body" not in str(item)
        assert "AKIA1234567890ABCDEF" not in str(item)

    def test_relay_global_projection_is_paginated_read_only_and_secret_free(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        scope = {"container_ref": "c1"}
        with TestClient(app) as client:
            for runtime, session_ref in (("codex", "one"), ("claude-code", "two")):
                assert client.post("/relay/turn", json={"runtime": runtime, "session_ref": session_ref, **scope}).status_code == 200
            sent = client.post("/relay/messages", json={"sender_runtime": "codex", "sender_session_ref": "one",
                "recipient": "claude-code:two", "payload": "AKIA1234567890ABCDEF", "expires_in_seconds": None, **scope}).json()
            session_page = client.get("/dashboard/api/relay/sessions?limit=1").json()
            sessions = client.get("/dashboard/api/relay/sessions").json()["sessions"]
            assert session_page["total"] == 2 and len(session_page["sessions"]) == 1
            assert {session["session_ref"] for session in sessions} == {"one", "two"}

            assert all(
                session["activation"]["contract"] == "relay-activation/v1"
                for session in sessions
            )
            assert all(
                session["activation"]["fallback"] == "next_natural_turn"
                for session in sessions
            )
            assert "turn_started" not in str(sessions)
            page = client.get("/dashboard/api/relay/messages?limit=1").json()
            assert page["total"] == 1 and page["messages"][0]["id"] == sent["message_id"]

            delivery_activation = page["messages"][0]["deliveries"][0]["activation"]
            assert delivery_activation["contract"] == "relay-activation/v1"
            assert delivery_activation["behavior"] == "idle_wake"
            assert "turn_started" not in str(delivery_activation)
            endpoints = {page["messages"][0]["sender_endpoint_id"], page["messages"][0]["deliveries"][0]["recipient_endpoint_id"]}
            assert {session["id"] for session in page["endpoint_sessions"]} == endpoints
            assert "claim_token" not in str(page) and "receipt" not in str(page)
            assert "AKIA1234567890ABCDEF" not in str(page)
            assert page["messages"][0]["expires_at"] is None
            assert len(client.get("/dashboard/api/relay/messages?").json()["messages"]) == 1

    def test_relay_session_filters_and_message_window_filters(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            for runtime, session_ref, container_ref in (("codex", "sender", "c1"), ("claude-code", "peer", "c2"), ("codex", "dormant", "c2")):
                assert client.post("/relay/turn", json={"runtime": runtime, "session_ref": session_ref,
                    "container_ref": container_ref}).status_code == 200
            sessions = client.get("/dashboard/api/relay/sessions?").json()
            assert sessions["total"] == 3
            endpoints = {item["session_ref"]: item["id"] for item in sessions["sessions"]}
            storage = app.state.pallium_service._storage
            with storage._relay_session_factory() as session:
                session.execute(text("UPDATE relay_sessions SET state='unreachable', last_seen_at=:old WHERE session_ref='dormant'"),
                    {"old": datetime.now(timezone.utc) - timedelta(days=2)})
                session.commit()
            filtered = client.get("/dashboard/api/relay/sessions?container_ref=c2&runtime=codex&lifecycle=dormant&destination_health=unreachable").json()
            assert filtered["total"] == 1
            assert filtered["sessions"][0]["lifecycle"] == "dormant"
            assert filtered["sessions"][0]["destination_health"] == "unreachable"
            assert client.post("/relay/messages", json={"sender_runtime": "codex", "sender_session_ref": "sender",
                "recipient": "claude-code:peer", "container_ref": "c1", "payload": "one"}).status_code == 200
            assert client.post("/relay/messages", json={"sender_runtime": "claude-code", "sender_session_ref": "peer",
                "recipient": "codex:sender", "container_ref": "c2", "payload": "two"}).status_code == 200
            query = f"/dashboard/api/relay/messages?endpoint_id={endpoints['sender']}&peer_endpoint_id={endpoints['peer']}&delivery_state=pending&limit=1"
            first = client.get(query).json()
            assert first["total"] == 2 and first["has_more"] is True and first["as_of"] == first["until"]
            assert all("claim_token" not in str(item) and "receipt" not in str(item) for item in first["messages"])
            assert all(endpoints["sender"] in {item["sender_endpoint_id"], *[d["recipient_endpoint_id"] for d in item["deliveries"]]} for item in first["messages"])
            second = client.get(query + f"&until={first['until'].replace('+', '%2B')}&before_created_at={first['next_before_created_at'].replace('+', '%2B')}&before_id={first['next_before_id']}").json()
            assert second["has_more"] is False and len(second["messages"]) == 1
            assert second["total"] == 2 and second["messages"][0]["id"] != first["messages"][0]["id"]
            last = second["messages"][0]
            empty = client.get(query + "&before_created_at=" + last["created_at"].replace("+", "%2B")
                               + "&before_id=" + last["id"], headers=_BACKGROUND).json()
            assert empty["total"] == 2 and empty["messages"] == [] and not empty["has_more"]
            assert client.get("/dashboard/api/relay/messages?peer_endpoint_id=x").status_code == 422
            assert client.get("/dashboard/api/relay/messages?runtime=codex&container_ref=c1").json()["total"] == 1

    def test_source_scope_pagination_unicode_filters_and_reads_are_telemetry_free(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        storage = app.state.pallium_service._storage
        at = datetime(2026, 9, 7, 13, tzinfo=timezone.utc)
        rows = [
            SourceItem(id="page-a", source_type="chat", source_id="a", content_type="text", content="東京", role="user", artifact_kind="message", thread_ref="t", agent_ref="agent", container_ref="c1", actor_ref="a1", visibility="private", occurred_at=at, created_at=at),
            SourceItem(id="page-b", source_type="chat", source_id="b", content_type="text", content="東京", role="user", artifact_kind="message", thread_ref="t", agent_ref="agent", container_ref="c1", actor_ref="a1", visibility="private", occurred_at=at, created_at=at),
            SourceItem(id="container", source_type="chat", source_id="c", content_type="text", content="container", container_ref="c1", actor_ref="a1", visibility="container", created_at=at),
            SourceItem(id="public", source_type="chat", source_id="p", content_type="text", content="public", container_ref="c2", visibility="public", created_at=at),
            SourceItem(id="global", source_type="chat", source_id="g", content_type="text", content="global", container_ref="c2", actor_ref="a1", visibility="global", created_at=at),
        ]
        for row in rows:
            storage.create_source_item(row)
        with storage._session_factory() as session:
            before = session.query(HistoricalLookupReuseEventRecord).count()
        params = {"container_ref": "c1", "actor_ref": "a1", "query_visibility": "private", "source_type": "chat", "role": "user", "artifact_kind": "message", "thread_ref": "t", "agent_ref": "agent", "search": "東京", "limit": 1}
        with TestClient(app) as client:
            first = client.get("/dashboard/api/sources", params=params).json()
            second = client.get("/dashboard/api/sources", params={**params, "offset": 1}).json()
            assert first["total"] == 2 and [item["id"] for item in first["sources"]] == ["page-b"]
            assert [item["id"] for item in second["sources"]] == ["page-a"]
            end = client.get("/dashboard/api/sources", params={**params, "offset": 2}, headers=_BACKGROUND).json()
            assert end["total"] == 2 and end["sources"] == []
            assert client.get("/dashboard/api/sources/public", params={"container_ref": "c1", "actor_ref": "a1", "query_visibility": "public"}).status_code == 404
            assert client.get("/dashboard/api/sources/public", params={"container_ref": "c1", "query_visibility": "public"}).status_code == 200
            assert client.get("/dashboard/api/sources/global", params={"container_ref": "c1", "actor_ref": "a1", "query_visibility": "public"}).status_code == 200
            unfiltered_public = client.get("/dashboard/api/sources", params={"container_ref": "c1", "query_visibility": "public"}).json()
            assert unfiltered_public["total"] == 1
            assert [item["id"] for item in unfiltered_public["sources"]] == ["public"]
            assert client.get("/dashboard/api/sources/page-a", params={"container_ref": "c1", "actor_ref": "a1", "query_visibility": "public"}).status_code == 404
            container = client.get("/dashboard/api/sources", params={"container_ref": "c1", "actor_ref": "a1", "query_visibility": "container"}).json()
            assert "container" in {item["id"] for item in container["sources"]} and "page-a" not in {item["id"] for item in container["sources"]}
        with storage._session_factory() as session:
            assert session.query(HistoricalLookupReuseEventRecord).count() == before

    def test_reuse_events_hide_forgotten_and_missing_ids_and_tolerate_bad_json(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        storage = app.state.pallium_service._storage
        source = SourceItem(id="forgotten", source_type="chat", source_id="f", content_type="text", content="gone", container_ref="c", actor_ref="a", visibility="private")
        storage.create_source_item(source)
        with storage._session_factory() as session:
            session.execute(text("UPDATE source_items SET forgotten_at=:now WHERE id='forgotten'"), {"now": datetime.now(timezone.utc)})
            session.add(HistoricalLookupReuseEventRecord(id="bad", created_at=datetime.now(timezone.utc), event_type="lookup", container_ref="c", actor_ref="a", visibility="private", request_source_item_id="missing", exposed_json="not-json"))
            session.add(HistoricalLookupReuseEventRecord(id="hidden", created_at=datetime.now(timezone.utc), event_type="lookup", container_ref="c", actor_ref="a", visibility="private", request_source_item_id="forgotten", exposed_json='[{"source_item_id":"forgotten"},{"source_item_id":"missing"}]'))
            session.commit()
        with TestClient(app) as client:
            items = client.get("/dashboard/api/history/reuse-events?container_ref=c&actor_ref=a&query_visibility=private").json()["events"]
        hidden = next(item for item in items if item["id"] == "hidden")
        assert hidden["request_source_item"] == {"id": None, "available": False}
        assert all(entry["source_item_id"] is None and entry["available"] is False for entry in hidden["exposed"])
        assert next(item for item in items if item["id"] == "bad")["exposed"] == []

    def test_relay_split_store_and_multi_delivery_projection_boundaries(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # The seeded registry models queue qualification without a Desktop source.
        monkeypatch.setattr("app.codex_bridge_pipe.retained_wake_enabled", lambda: False)
        config = replace(_test_config(tmp_path), relay_sqlite_url=f"sqlite:///{tmp_path / 'relay.db'}")
        registry = CodexWakeRegistry()
        monkeypatch.setattr("app.codex_wake.get_codex_wake_registry_for_relay_database", lambda _url, **_kwargs: registry)
        app = create_app(config)
        assert app.state.codex_wake_registry is registry
        with TestClient(app) as client:
            for runtime, session_ref, container in (("codex", "sender", "c1"), ("claude-code", "first", "c2"), ("codex", "second", "c2"), ("codex", "other", "c3")):
                assert client.post("/relay/turn", json={"runtime": runtime, "session_ref": session_ref, "container_ref": container}).status_code == 200
            sessions = client.get("/dashboard/api/relay/sessions?").json()
            assert {item["container_ref"] for item in sessions["sessions"]} == {"c1", "c2", "c3"}
            assert client.get("/dashboard/api/relay/sessions?").json()["total"] == 4
            assert client.get("/dashboard/api/relay/messages").json()["messages"] == []
            sent = client.post("/relay/messages", json={"sender_runtime": "codex", "sender_session_ref": "sender", "recipient": "claude-code:first", "container_ref": "c1", "payload": "fanout"}).json()
            ids = {item["session_ref"]: item["id"] for item in sessions["sessions"]}
            storage = app.state.pallium_service._storage
            with storage._relay_session_factory() as session:
                session.add(RelayDeliveryRecord(id="second-delivery", message_id=sent["message_id"], recipient_runtime="codex", recipient_session_ref="second", recipient_endpoint_id=ids["second"], recipient_container_ref="c2", state="pending", attempts=0))
                session.add(RelayDeliveryRecord(id="active-delivery", message_id=sent["message_id"], recipient_runtime="codex", recipient_session_ref="other", recipient_endpoint_id=ids["other"], recipient_container_ref="c3", state="pending", attempts=0))
                session.execute(text("UPDATE relay_sessions SET state='closed' WHERE id=:id"), {"id": ids["second"]})
                session.commit()
            assert registry.reserve(
                recipient_endpoint_id=ids["other"], delivery_id="active-delivery",
                session_ref="other", container_ref="c3",
            ) is not None
            moved = client.post("/relay/turn", json={
                "runtime": "codex", "session_ref": "other", "container_ref": "c4",
                "max_chars": 1, "max_messages": 1,
                "previous_container_ref": "c3", "previous_endpoint_id": ids["other"],
                "previous_scope_generation": 0,
            })
            assert moved.status_code == 200 and moved.json()["deliveries"] == []
            page = client.get("/dashboard/api/relay/messages", params={"endpoint_id": ids["sender"], "peer_endpoint_id": ids["second"], "delivery_state": "pending"}).json()
            assert page["total"] == 1 and len(page["messages"][0]["deliveries"]) == 3
            activations = {
                item["id"]: item["activation"]
                for item in page["messages"][0]["deliveries"]
            }
            active = next(
                item for item in page["messages"][0]["deliveries"]
                if item["id"] == "active-delivery"
            )
            assert active["recipient_endpoint_id"] == ids["other"]
            assert active["recipient_session_ref"] == "other"
            assert active["recipient_container_ref"] == "c3"
            assert activations["active-delivery"]["availability"] == "attempt_inflight"
            assert activations["active-delivery"]["qualification"] == "qualified"
            assert activations["active-delivery"]["fallback"] == "next_natural_turn"
            assert activations["second-delivery"]["availability"] == "closed"
            assert activations["second-delivery"]["qualification"] == "unknown"
            assert client.get("/dashboard/api/relay/messages?limit=201").status_code == 422
            assert client.get("/dashboard/api/relay/messages?delivery_state=nope").status_code == 422
            assert client.get("/dashboard/api/relay/sessions?destination_health=nope").status_code == 422
            assert client.get("/dashboard/api/relay/messages?before_id=only").status_code == 422
            closed = client.get("/dashboard/api/relay/sessions?lifecycle=closed").json()["sessions"]
            assert closed[0]["session_ref"] == "second" and closed[0]["destination_health"] is None

    def test_reuse_event_free_text_is_suppressed_when_source_is_forgotten(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        storage = app.state.pallium_service._storage
        source = SourceItem(id="forgotten-text", source_type="chat", source_id="f", content_type="text", content="private source content", container_ref="c", actor_ref="a", visibility="private")
        storage.create_source_item(source)
        with storage._session_factory() as session:
            session.execute(text("UPDATE source_items SET forgotten_at=:now WHERE id=:id"), {"now": datetime.now(timezone.utc), "id": source.id})
            session.add(HistoricalLookupReuseEventRecord(id="hidden-text", created_at=datetime.now(timezone.utc), event_type="lookup", container_ref="c", actor_ref="a", visibility="private", query_text="private source content", request_source_item_id=source.id, exposed_json='[{"source_item_id":"forgotten-text"}]'))
            session.add(HistoricalLookupReuseLabelRecord(id="hidden-text-label", lookup_event_id="hidden-text", rater_seed="r", rung="influence", rationale="private source content", created_at=datetime.now(timezone.utc)))
            session.commit()
        with TestClient(app) as client:
            event = next(item for item in client.get("/dashboard/api/history/reuse-events?container_ref=c&actor_ref=a&query_visibility=private").json()["events"] if item["id"] == "hidden-text")
        assert event["text_available"] is False and event["query_text"] is None and event["labels"][0]["rationale"] is None

    def test_relay_effective_delivery_state_and_naive_times_are_read_only(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            for runtime, session_ref in (("codex", "sender"), ("claude-code", "target")):
                assert client.post("/relay/turn", json={"runtime": runtime, "session_ref": session_ref, "container_ref": "c"}).status_code == 200
            sent = client.post("/relay/messages", json={"sender_runtime": "codex", "sender_session_ref": "sender", "recipient": "claude-code:target", "container_ref": "c", "payload": "expiring", "expires_in_seconds": 60}).json()
            storage = app.state.pallium_service._storage
            with storage._relay_session_factory() as session:
                session.execute(text("UPDATE relay_messages SET expires_at=:past WHERE id=:id"), {"past": datetime.now(timezone.utc) - timedelta(seconds=1), "id": sent["message_id"]})
                session.commit()
            expired = client.get("/dashboard/api/relay/messages", params={"delivery_state": "expired"}).json()
            assert expired["total"] == 1 and expired["messages"][0]["deliveries"][0]["state"] == "expired"
            assert client.get("/dashboard/api/relay/messages", params={"delivery_state": "pending"}).json()["total"] == 0
            with storage._relay_session_factory() as session:
                assert session.scalar(text("SELECT state FROM relay_deliveries WHERE message_id=:id"), {"id": sent["message_id"]}) == "pending"
            assert client.get("/dashboard/api/relay/messages", params={"until": "2026-09-07T12:00:00", "since": "2026-09-07T11:00:00"}).status_code == 200
            future_utc = datetime.now(timezone.utc) + timedelta(minutes=5)
            future_offset = future_utc.astimezone(timezone(timedelta(hours=2)))
            utc_bound = client.get("/dashboard/api/relay/messages", params={"until": future_utc.isoformat()}).json()
            offset_bound = client.get("/dashboard/api/relay/messages", params={"until": future_offset.isoformat()}).json()
            assert [item["id"] for item in utc_bound["messages"]] == [sent["message_id"]]
            assert [item["id"] for item in offset_bound["messages"]] == [sent["message_id"]]
            assert client.get("/dashboard/api/relay/messages", params={"before_created_at": "2026-09-07T12:00:00", "before_id": "x"}).status_code == 200

    def test_relay_fixed_window_excludes_concurrent_insert(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        with TestClient(app) as client:
            for runtime, session_ref in (("codex", "sender"), ("claude-code", "target")):
                client.post("/relay/turn", json={"runtime": runtime, "session_ref": session_ref, "container_ref": "c"})
            first_id = client.post("/relay/messages", json={"sender_runtime": "codex", "sender_session_ref": "sender", "recipient": "claude-code:target", "container_ref": "c", "payload": "first"}).json()["message_id"]
            second_id = client.post("/relay/messages", json={"sender_runtime": "codex", "sender_session_ref": "sender", "recipient": "claude-code:target", "container_ref": "c", "payload": "second"}).json()["message_id"]
            first = client.get("/dashboard/api/relay/messages", params={"limit": 1}).json()
            inserted_id = client.post("/relay/messages", json={"sender_runtime": "codex", "sender_session_ref": "sender", "recipient": "claude-code:target", "container_ref": "c", "payload": "new"}).json()["message_id"]
            second = client.get("/dashboard/api/relay/messages", params={"limit": 1, "until": first["until"], "before_created_at": first["next_before_created_at"], "before_id": first["next_before_id"]}).json()
        assert first["messages"][0]["id"] == second_id
        assert second["messages"][0]["id"] == first_id
        assert inserted_id not in {first["messages"][0]["id"], second["messages"][0]["id"]}

class TestDashboardRelayOverview:
    def test_overview_global_summary_facets_and_read_only_split_store(self, tmp_path: Path) -> None:
        app = create_app(replace(_test_config(tmp_path), relay_sqlite_url=f"sqlite:///{tmp_path / 'relay-overview.db'}"))
        now = datetime.now(timezone.utc)
        with TestClient(app) as client:
            for runtime, session_ref, container in (
                ("codex", "alpha-one", "git:alpha"),
                ("claude-code", "alpha-two", "git:alpha"),
                ("codex", "dormant", "git:zeta"),
                ("codex", "recent-unreachable", "git:omega"),
                ("opencode", "closed", "git:東京"),
            ):
                assert client.post("/relay/turn", json={"runtime": runtime, "session_ref": session_ref,
                    "container_ref": container}).status_code == 200
            sent = client.post("/relay/messages", json={"sender_runtime": "codex", "sender_session_ref": "alpha-one",
                "recipient": "claude-code:alpha-two", "container_ref": "git:alpha",
                "payload": "overview-secret"}).json()
            storage = app.state.pallium_service._storage
            with storage._relay_session_factory() as session:
                rows = {row.session_ref: row for row in session.query(RelaySessionRecord)}
                rows["dormant"].last_seen_at = now - timedelta(days=2)
                rows["dormant"].state = "unreachable"
                rows["recent-unreachable"].state = "unreachable"
                rows["closed"].state = "closed"
                session.add(RelayDeliveryRecord(id="fanout-overview", message_id=sent["message_id"], recipient_runtime="codex",
                    recipient_session_ref="alpha-one", recipient_endpoint_id=rows["alpha-one"].id,
                    recipient_container_ref="git:alpha", state="pending", attempts=0))
                session.commit()
                before = [(row.id, row.state, row.last_seen_at) for row in session.query(RelaySessionRecord).all()]
            overview = client.get("/dashboard/api/relay/overview", params={"limit": 1}).json()
            assert set(overview) == {"as_of", "summary", "containers", "offset", "limit", "has_more", "next_offset"}
            summary = overview["summary"]
            assert set(summary) == {"session_count", "message_count", "last_seen_at", "last_message_at", "active_session_count", "recent_session_count", "dormant_session_count", "closed_session_count", "unreachable_session_count"}
            assert summary["session_count"] == 5 and summary["message_count"] == 1
            assert summary["active_session_count"] == 2 and summary["recent_session_count"] == 3
            assert summary["unreachable_session_count"] == 2 and "overview-secret" not in str(overview)
            assert overview["containers"][0]["container_ref"] == "git:alpha"
            assert overview["has_more"] is True and overview["next_offset"] == 1
            facets = client.get("/dashboard/api/relay/overview?limit=1&include_summary=false", headers=_BACKGROUND).json()
            assert {k: v for k, v in overview.items() if k not in ("as_of", "summary")} == {
                k: v for k, v in facets.items() if k != "as_of"
            }
            next_page = client.get("/dashboard/api/relay/overview", params={"limit": 1, "offset": 1}).json()
            assert next_page["containers"][0]["container_ref"] != overview["containers"][0]["container_ref"]
            search = client.get("/dashboard/api/relay/overview", params={"container_search": "東京"}).json()
            assert [row["container_ref"] for row in search["containers"]] == ["git:東京"]
            assert search["containers"][0]["closed_session_count"] == 1
            dormant = next(row for row in client.get("/dashboard/api/relay/overview").json()["containers"] if row["container_ref"] == "git:zeta")
            assert dormant["dormant_session_count"] == 1 and dormant["unreachable_session_count"] == 1
            assert client.get("/dashboard/api/relay/overview?limit=201").status_code == 422
            assert client.get("/dashboard/api/relay/overview?limit=200").status_code == 200
            assert client.get("/dashboard/api/relay/sessions").status_code == 200
            assert client.get("/dashboard/api/relay/messages").status_code == 200
            client.get("/dashboard/api/relay/overview")
            with storage._relay_session_factory() as session:
                after = [(row.id, row.state, row.last_seen_at) for row in session.query(RelaySessionRecord).all()]
            normalize = lambda value: value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
            assert [(row_id, state, normalize(last_seen_at)) for row_id, state, last_seen_at in before] == [(row_id, state, normalize(last_seen_at)) for row_id, state, last_seen_at in after]


    def test_overview_container_ties_are_deterministic(self, tmp_path: Path) -> None:
        app = create_app(_test_config(tmp_path))
        at = datetime.now(timezone.utc)
        with TestClient(app) as client:
            for container in ("git:tie-b", "git:tie-a"):
                assert client.post("/relay/turn", json={"runtime": "codex", "session_ref": "same", "container_ref": container}).status_code == 200
            storage = app.state.pallium_service._storage
            with storage._relay_session_factory() as session:
                session.execute(text("UPDATE relay_sessions SET last_seen_at=:at"), {"at": at})
                session.commit()
            first = client.get("/dashboard/api/relay/overview", params={"limit": 1}).json()
            second = client.get("/dashboard/api/relay/overview", params={"limit": 1, "offset": 1}).json()
        assert first["containers"][0]["container_ref"] == "git:tie-a"
        assert second["containers"][0]["container_ref"] == "git:tie-b"


def test_dashboard_exact_endpoint_work_ref_correction_includes_closed(tmp_path: Path) -> None:
    app = create_app(_test_config(tmp_path))
    feature = {
        "scope_ref": "roadmap:v1:git:example.test/team/relay#roadmap",
        "local_ref": "feature:dashboard-correction",
    }
    with TestClient(app) as client:
        turn = client.post(
            "/relay/turn",
            json={
                "runtime": "codex",
                "session_ref": "closed-admin",
                "container_ref": "git:example.test/team/relay",
                "structural_work_refs": [feature],
            },
        ).json()
        endpoint_id = turn["session"]["endpoint_id"]
        assert client.post(
            "/relay/sessions/close",
            json={
                "runtime": "codex",
                "session_ref": "closed-admin",
                "container_ref": "git:example.test/team/relay",
            },
        ).status_code == 200
        attached = client.post(
            f"/dashboard/api/relay/sessions/{endpoint_id}/work-refs",
            json={"action": "attach", **feature},
        )
        assert attached.status_code == 200, attached.text
        assert {row["origin"] for row in attached.json()["work_refs"]} == {
            "explicit", "structural"
        }
        detached = client.post(
            f"/dashboard/api/relay/sessions/{endpoint_id}/work-refs",
            json={"action": "detach", **feature},
        )
        assert detached.status_code == 200, detached.text
        assert detached.json()["structural_remains"] is True
        assert client.post(
            "/dashboard/api/relay/sessions/relay-session-00000000000000000000000000000000/work-refs",
            json={"action": "attach", **feature},
        ).status_code == 404

def test_work_reference_ui_executes_shipped_javascript() -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the dashboard work-reference UI contract test")
    repo_root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [node, str(Path(__file__).with_name("dashboard_work_ref_ui.mjs")), str(repo_root / "app" / "dashboard.html")],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "all cases passed" in result.stdout


def test_dashboard_relay_exact_session_lookup_is_validated_and_read_only(tmp_path: Path) -> None:
    app = create_app(_test_config(tmp_path))
    now = datetime.now(timezone.utc)
    with TestClient(app) as client:
        storage = app.state.pallium_service._storage
        ids = {}
        with storage._relay_session_factory.begin() as session:
            for index, session_ref in enumerate(("recent", "dormant", "closed", "page-tail"), 1):
                endpoint_id = "relay-session-" + f"{index:032x}"
                ids[session_ref] = endpoint_id
                session.add(RelaySessionRecord(
                    id=endpoint_id, runtime="codex", session_ref=session_ref,
                    container_ref="git:deep-link", state="active",
                    first_seen_at=now, last_seen_at=now,
                ))
        alias_target = "relay-session-" + "e" * 32
        with storage._relay_session_factory() as session:
            rows = {row.session_ref: row for row in session.query(RelaySessionRecord)}
            rows["dormant"].last_seen_at = now - timedelta(days=2)
            rows["closed"].state = "closed"
            rows["recent"].alias = alias_target
            session.commit()
            before = [(row.id, row.state, row.last_seen_at.replace(tzinfo=None), row.alias) for row in session.query(RelaySessionRecord)]

        first_page = client.get("/dashboard/api/relay/sessions", params={"limit": 1}).json()["sessions"]
        assert any(endpoint_id not in {row["id"] for row in first_page} for endpoint_id in ids.values())
        for session_ref in ("recent", "dormant", "closed", "page-tail"):
            exact = client.get(
                "/dashboard/api/relay/sessions",
                params={"endpoint_id": ids[session_ref], "limit": 1},
            )
            assert exact.status_code == 200
            assert [row["id"] for row in exact.json()["sessions"]] == [ids[session_ref]]
        matching = client.get(
            "/dashboard/api/relay/sessions",
            params={"endpoint_id": ids["closed"], "runtime": "codex", "lifecycle": "closed", "limit": 1},
        ).json()
        assert matching["total"] == 1 and [row["id"] for row in matching["sessions"]] == [ids["closed"]]
        contradictory = client.get(
            "/dashboard/api/relay/sessions",
            params={"endpoint_id": ids["closed"], "runtime": "claude-code", "lifecycle": "recent"},
        ).json()
        assert contradictory["total"] == 0 and contradictory["sessions"] == []
        offset = client.get(
            "/dashboard/api/relay/sessions",
            params={"endpoint_id": ids["closed"], "offset": 1, "limit": 1},
        ).json()
        assert offset["total"] == 1 and offset["sessions"] == []

        missing = "relay-session-" + "f" * 32
        assert client.get("/dashboard/api/relay/sessions", params={"endpoint_id": missing}).json()["sessions"] == []
        assert client.get("/dashboard/api/relay/sessions", params={"endpoint_id": alias_target}).json()["sessions"] == []
        for malformed in ("@recent", ids["recent"][:-1], ids["recent"] + "0"):
            assert client.get("/dashboard/api/relay/sessions", params={"endpoint_id": malformed}).status_code == 422

        with storage._relay_session_factory() as session:
            after = [(row.id, row.state, row.last_seen_at.replace(tzinfo=None), row.alias) for row in session.query(RelaySessionRecord)]
        assert before == after


def test_relay_deep_link_ui_executes_shipped_javascript() -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the Relay deep-link UI contract test")
    repo_root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [node, str(Path(__file__).with_name("dashboard_relay_deep_link_ui.mjs")), str(repo_root / "app" / "dashboard.html")],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "all cases passed" in result.stdout


def test_codex_awaiting_set_is_materialized_and_capped_in_sql(tmp_path: Path) -> None:
    """Inlined, SQLite drove this join from every Codex session x every newer trace (285M row
    pairs at ~12k sessions): each dashboard poll held a diagnostic slot for minutes and starved
    /status. One statement computes the set first, totals it, and returns at most 25 rows."""
    from sqlalchemy import event

    app = create_app(_test_config(tmp_path))
    scope = {"container_ref": "codex-awaiting-cap"}
    with TestClient(app) as client:
        empty = client.get("/dashboard/api/relay/summary").json()["awaiting_recipient_checkin"]
        assert (empty["count"], empty["failure_count"], empty["oldest_age_seconds"], empty["details"]) == (0, 0, None, [])
        assert empty["details_truncated"] is False
        client.post("/relay/turn", json={"runtime": "codex", "session_ref": "target", **scope}).raise_for_status()
        client.post("/relay/turn", json={"runtime": "claude-code", "session_ref": "sender", **scope}).raise_for_status()
        sent = [client.post("/relay/messages", json={
            "sender_runtime": "claude-code", "sender_session_ref": "sender",
            "recipient": "codex:target", "payload": f"wake {n}", **scope}).json() for n in range(27)]
        storage = app.state.pallium_service._storage
        now = datetime.now(timezone.utc).replace(microsecond=0)
        with storage._relay_session_factory() as session:
            session.execute(text("UPDATE relay_sessions SET last_seen_at=:at WHERE runtime='codex'"),
                            {"at": now - timedelta(minutes=5)})
            delivery_ids = []
            for n, message in enumerate(sent):
                delivery_id = session.execute(text("SELECT id FROM relay_deliveries WHERE message_id=:m"),
                                              {"m": message["message_id"]}).scalar_one()
                delivery_ids.append(delivery_id)
                session.add(RelayDeliveryTraceRecord(
                    id=f"cap-trace-{n}", attempt_id=f"cap-attempt-{n}", delivery_id=delivery_id,
                    message_id=message["message_id"], stage="completed",
                    outcome="failed" if n == 26 else "accepted", recorded_at=now - timedelta(seconds=60 - n)))
            session.commit()

        engine = storage._relay_engine
        awaiting = []

        @event.listens_for(engine, "before_cursor_execute")
        def capture(conn, cursor, statement, params, context, executemany):
            if "awaiting" in statement:
                awaiting.append((statement, params))

        summary = client.get("/dashboard/api/relay/summary").json()["awaiting_recipient_checkin"]
        event.remove(engine, "before_cursor_execute", capture)
        # Totals span all 27; the only failure is the newest trace, outside the 25 details.
        assert (summary["count"], summary["failure_count"], summary["details_truncated"]) == (27, 1, True)
        assert 60 <= summary["oldest_age_seconds"] < 120  # the oldest trace, not the oldest detail row
        assert [row["delivery_id"] for row in summary["details"]] == delivery_ids[:25]  # oldest trace first
        assert all(row["trace_outcome"] == "accepted" for row in summary["details"])
        assert len(awaiting) == 1
        statement, params = awaiting[0]
        assert "LIMIT" in statement.upper()
        with engine.connect() as conn:
            plan = [row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, params)]
        assert "MATERIALIZE awaiting" in plan


def test_codex_awaiting_recipient_checkin_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.dashboard.codex_readiness.read",
        lambda: {
            "state": "verified",
            "hook_trust": "unknown",
            "mcp_tool_exposure": "unknown",
        },
    )
    app = create_app(_test_config(tmp_path))
    scope = {"container_ref": "codex-awaiting"}
    with TestClient(app) as client:
        client.post(
            "/relay/turn",
            json={"runtime": "codex", "session_ref": "target", **scope},
        ).raise_for_status()
        client.post(
            "/relay/turn",
            json={"runtime": "claude-code", "session_ref": "sender", **scope},
        ).raise_for_status()
        sent = client.post(
            "/relay/messages",
            json={
                "sender_runtime": "claude-code",
                "sender_session_ref": "sender",
                "recipient": "codex:target",
                "payload": "wake",
                **scope,
            },
        ).json()
        endpoint = next(
            row
            for row in client.get("/dashboard/api/relay/sessions").json()["sessions"]
            if row["runtime"] == "codex"
        )
        storage = app.state.pallium_service._storage
        now = datetime.now(timezone.utc).replace(microsecond=0)
        with storage._relay_session_factory() as session:
            session.execute(
                text("UPDATE relay_sessions SET last_seen_at=:at WHERE id=:id"),
                {"at": now - timedelta(minutes=1), "id": endpoint["id"]},
            )
            delivery_id = session.execute(
                text("SELECT id FROM relay_deliveries WHERE message_id=:message_id"),
                {"message_id": sent["message_id"]},
            ).scalar_one()
            session.add(
                RelayDeliveryTraceRecord(
                    id="awaiting-trace",
                    attempt_id="awaiting-attempt",
                    delivery_id=delivery_id,
                    message_id=sent["message_id"],
                    stage="completed",
                    outcome="accepted",
                    recorded_at=now,
                )
            )
            session.commit()

        summary = client.get("/dashboard/api/relay/summary").json()
        neutral = summary["awaiting_recipient_checkin"]
        assert summary["codex_readiness"]["state"] == "verified"
        assert neutral["status"] == "neutral"
        assert neutral["actionable"] is False
        assert neutral["count"] == 1
        assert neutral["failure_count"] == 0
        assert neutral["unknown_count"] == 0

        monkeypatch.setattr(
            "app.dashboard.codex_readiness.read",
            lambda: {
                "state": "review_required",
                "hook_trust": "unknown",
                "mcp_tool_exposure": "unknown",
            },
        )
        review_required = client.get("/dashboard/api/relay/summary").json()
        assert review_required["status"] == "attention"
        assert review_required["awaiting_recipient_checkin"]["actionable"] is True
        assert "hook_review_required" in review_required["awaiting_recipient_checkin"]["causes"]

        monkeypatch.setattr(
            "app.dashboard.codex_readiness.read",
            lambda: {
                "state": "verified",
                "hook_trust": "unknown",
                "mcp_tool_exposure": "unknown",
            },
        )
        with storage._relay_session_factory() as session:
            session.add_all([
                RelayDeliveryTraceRecord(
                    id="awaiting-associated",
                    attempt_id="awaiting-attempt",
                    delivery_id=delivery_id,
                    message_id=sent["message_id"],
                    stage="associated",
                    recorded_at=now + timedelta(seconds=1),
                ),
                RelayDeliveryTraceRecord(
                    id="awaiting-failure",
                    attempt_id="awaiting-attempt-2",
                    delivery_id=delivery_id,
                    message_id=sent["message_id"],
                    stage="completed",
                    outcome="deferred",
                    recorded_at=now + timedelta(seconds=2),
                ),
            ])
            session.commit()
        failed = client.get("/dashboard/api/relay/summary").json()[
            "awaiting_recipient_checkin"
        ]
        assert failed["status"] == "actionable"
        assert failed["count"] == 1
        assert failed["failure_count"] == 1
        assert "explicit_failure" in failed["causes"]

        with storage._relay_session_factory() as session:
            session.execute(
                text("UPDATE relay_deliveries SET trace_pruned=1 WHERE id=:id"),
                {"id": delivery_id},
            )
            session.commit()
        unknown = client.get("/dashboard/api/relay/summary").json()[
            "awaiting_recipient_checkin"
        ]
        assert unknown["status"] == "unknown"
        assert unknown["unknown_count"] == 1

        with storage._relay_session_factory() as session:
            session.execute(
                text("UPDATE relay_messages SET expires_at=:at WHERE id=:id"),
                {
                    "at": now - timedelta(seconds=1),
                    "id": sent["message_id"],
                },
            )
            session.commit()
        expired = client.get("/dashboard/api/relay/summary").json()[
            "awaiting_recipient_checkin"
        ]
        assert expired["status"] == "clear"
        assert expired["unknown_count"] == 0

        with storage._relay_session_factory() as session:
            session.execute(
                text("UPDATE relay_messages SET expires_at=:at WHERE id=:id"),
                {
                    "at": now + timedelta(hours=1),
                    "id": sent["message_id"],
                },
            )
            session.execute(
                text("UPDATE relay_deliveries SET trace_pruned=0 WHERE id=:id"),
                {"id": delivery_id},
            )
            session.commit()
        assert client.get("/dashboard/api/relay/summary").json()[
            "awaiting_recipient_checkin"
        ]["status"] == "actionable"

        client.post(
            "/relay/turn",
            json={"runtime": "codex", "session_ref": "target", **scope},
        ).raise_for_status()
        cleared = client.get("/dashboard/api/relay/summary").json()
        assert cleared["awaiting_recipient_checkin"]["status"] == "clear"
        assert cleared["awaiting_recipient_checkin"]["count"] == 0
        assert cleared["deliveries"]["pending_now"] == 1
