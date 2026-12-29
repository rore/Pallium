"""Hosted comparison: fail on incorrect outcomes, review timing across matched blocks."""
import asyncio
import json
import math
import socket
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import uvicorn
from sqlalchemy import Engine, event
from sqlalchemy.pool import NullPool

from storage.sqlite_schema import RelayDeliveryRecord, RelayMessageRecord, RelaySessionRecord

pytestmark = pytest.mark.slow
SCOPE = {"container_ref": "git:example.test/dashboard"}
TIMELINE = "/dashboard/api/relay/messages?limit=25"
DIRECTORY = "/dashboard/api/relay/sessions?limit=100&lifecycle=recent"
SUMMARY = "/dashboard/api/relay/summary"
OPERATIONS = ("/status?include_relay_wake=false", "/debug/queue/health", SUMMARY)
RELAY = (TIMELINE, DIRECTORY, "/dashboard/api/relay/overview?include_summary=false")
BACKGROUND = {"X-Pallium-Dashboard": "background"}


def seed(storage):
    now = datetime.now(timezone.utc) - timedelta(minutes=1)
    with storage._relay_engine.begin() as db:
        db.execute(RelaySessionRecord.__table__.insert(), [
            dict(id=f"relay-session-{i:032x}", runtime="opencode", session_ref=f"peer-{i}",
                 container_ref=f"project-{i % 50}", first_seen_at=now, last_seen_at=now)
            for i in range(12000)
        ])
        for start in range(0, 20000, 1000):
            rows = range(start, start + 1000)
            db.execute(RelayMessageRecord.__table__.insert(), [
                dict(id=f"message-{i}", sender_runtime="opencode", sender_session_ref="peer-0",
                     sender_endpoint_id=f"relay-session-{0:032x}", recipient_selector=f"relay-session-{1+i%99:032x}",
                     container_ref="project-0", payload="sample " * 150,
                     created_at=now - timedelta(seconds=i), expires_at=now + timedelta(days=1))
                for i in rows
            ])
            db.execute(RelayDeliveryRecord.__table__.insert(), [
                dict(id=f"delivery-{i}", message_id=f"message-{i}", recipient_runtime="opencode",
                     recipient_session_ref=f"peer-{1+i%99}", recipient_endpoint_id=f"relay-session-{1+i%99:032x}",
                     recipient_container_ref=f"project-{(1+i%99)%50}", state="delivered", attempts=1,
                     claimed_at=now - timedelta(seconds=i), delivered_at=now - timedelta(seconds=i))
                for i in rows
            ])


async def read_dashboard(http, path):
    headers = BACKGROUND if path.startswith("/dashboard/") else {}
    response = await http.get(path, headers=headers)
    if response.status_code == 503:
        assert headers and response.headers.get("Retry-After") == "1"
        assert response.json()["detail"] == "Dashboard read deferred"
        return "deferred"
    assert response.status_code == 200, (path, response.status_code)
    data = response.json()
    if path == TIMELINE:
        assert len(data["messages"]) == 25 and data["total"] >= 20000
    elif path == DIRECTORY:
        assert len(data["sessions"]) == 100 and data["total"] >= 12000
    elif path == SUMMARY:
        assert data["deliveries"]["delivered_total"] >= 20000
    elif path == RELAY[2]:
        assert data["containers"]
    return "ok"


def traffic_report(spans, expected):
    foreground = [(start, end) for start, end, path, _ in spans if path.startswith("/relay/")]
    assert len(foreground) == expected
    outcomes, concurrent = Counter(), Counter()
    overlaps = 0
    for start, end, path, status in spans:
        if path.startswith("/relay/"):
            continue
        outcomes[f"{path} {status}"] += 1
        if path.startswith("/dashboard/"):
            overlaps += any(a < end and start < b for a, b in foreground)
            if status == 200 and any(start < t < end for _, t in foreground):
                concurrent[path] += 1
    return dict(outcomes=outcomes, overlaps=overlaps, concurrent=concurrent)


async def block(http, browsers, wal, active, rounds, checkout_ms, spans):
    samples = defaultdict(list)
    spans.clear()
    phase = "burst"

    async def request(operation, method, path, **kwargs):
        start = time.perf_counter()
        response = await http.request(method, path, **kwargs)
        end = time.perf_counter()
        assert response.status_code == 200, (phase, operation, response.status_code)
        samples[f"{phase}_{operation}"].append((end - start) * 1000)
        return response.json()

    async def journeys(peer, count):
        for i in range(count):
            start = time.perf_counter()
            payload = f"Review 東京 {peer} {i}"
            sent = await request("send", "POST", "/relay/messages", json={
                **SCOPE, "sender_runtime": "opencode", "sender_session_ref": "sender",
                "recipient": f"opencode:{peer}", "payload": payload,
            })
            expected, = sent["deliveries"]
            turn = await request("turn", "POST", "/relay/turn", json={
                **SCOPE, "runtime": "opencode", "session_ref": peer,
            })
            claim, = turn["deliveries"]
            assert claim["delivery_id"] == expected["delivery_id"]
            await request("ack", "POST", "/relay/deliveries/ack", json={
                **SCOPE, "delivery_id": claim["delivery_id"], "claim_token": claim["claim_token"],
            })
            result = await request("read", "GET", "/relay/messages/" + sent["message_id"], params=SCOPE)
            delivery, = result["deliveries"]
            assert result["message_id"] == sent["message_id"] and result["payload"] == payload
            assert delivery["delivery_id"] == expected["delivery_id"]
            assert delivery["state"] == "delivered" and delivery["attempts"] == 1
            samples[f"{phase}_journey"].append((time.perf_counter() - start) * 1000)
        return sent["message_id"]

    async def browse(browser, paths):
        for path in paths:
            await read_dashboard(browser, path)

    async def lookups(message_id, count):
        for _ in range(count):
            result = await request("lookup", "GET", "/relay/messages/" + message_id, params=SCOPE)
            assert result["deliveries"][0]["state"] == "delivered"

    checkout_ms.clear()
    cpu = time.process_time()
    began = time.perf_counter()
    traffic = [asyncio.create_task(browse(browser, paths))
               for browser, paths in zip(browsers, (OPERATIONS, RELAY))] if active else []
    first, _ = await asyncio.gather(journeys("first", rounds), journeys("second", rounds))
    elapsed = time.perf_counter() - began
    await asyncio.gather(*traffic)
    burst = traffic_report(spans, rounds * 8)
    # Interleave exchanges and status lookups. Do not wait for the browser
    # before sending the next message or require SQL to run during a write.
    spans.clear()
    phase = "mixed"
    mixed_start = time.perf_counter()
    browsing = []
    for path in (TIMELINE, DIRECTORY, TIMELINE):
        message_id = await journeys("first", 1)
        if active:
            browsing.append(asyncio.create_task(browse(browsers[1], (path,))))
        await lookups(message_id, 32)
    await journeys("second", 1)
    mixed_elapsed = time.perf_counter() - mixed_start
    await asyncio.gather(*browsing)
    mixed = traffic_report(spans, 4 * 4 + 3 * 32)

    spans.clear()
    phase = "read_only"
    probe = asyncio.create_task(browse(browsers[1], (TIMELINE, DIRECTORY, SUMMARY))) if active else None
    await lookups(first, rounds)
    if probe:
        await probe
    cpu = time.process_time() - cpu
    read_only = traffic_report(spans, rounds)
    samples["pool_checkout"] = checkout_ms.copy()
    tails = {}
    for phase, values in samples.items():
        values.sort()
        tails[phase] = [round(values[math.ceil(len(values) * p) - 1], 2) for p in (.5, .95, .99)]
    print("dashboard-load", json.dumps(dict(
        active=active, burst_journeys=2 * rounds, burst_per_second=round(2 * rounds / elapsed, 2),
        mixed_journeys=4, mixed_requests_per_second=round(112 / mixed_elapsed, 2),
        cpu_seconds=round(cpu, 3), wal_bytes=wal.stat().st_size if wal.exists() else 0,
        p50_p95_p99_ms=tails, burst=burst, mixed=mixed, read_only=read_only,
    )), flush=True)
    return burst, mixed, read_only


def test_relay_progress_during_dashboard_reads_and_disconnect(client, monkeypatch):
    app = client.app
    storage = app.state.pallium_service._storage
    seed(storage)
    wal = Path(storage._relay_engine.url.database + "-wal")
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    checkout_ms = []
    spans = []
    errors = []
    pool = storage._relay_engine.pool
    connect = pool.connect

    def timed_checkout():
        start = time.perf_counter()
        connection = connect()
        checkout_ms.append((time.perf_counter() - start) * 1000)
        return connection

    monkeypatch.setattr(pool, "connect", timed_checkout)

    async def observed(scope, receive, send):
        # A client can still be receiving a response after the app is done.
        # Measure application overlap at the server's final ASGI body send.
        start = time.perf_counter()
        status = None

        async def observe_send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            if message["type"] == "http.response.body" and not message.get("more_body"):
                spans.append((start, time.perf_counter(), scope["path"], status))
            await send(message)

        try:
            await app(scope, receive, observe_send)
        except Exception as error:
            errors.append(error)
            raise

    def hold_page(conn, cursor, sql, *args):
        if isinstance(conn.engine.pool, NullPool) and "matching_keys" in sql and not entered.is_set():
            event.listen(conn.engine, "close", lambda *_: closed.set(), once=True)
            entered.set()
            if not release.wait(10):
                errors.append(TimeoutError("disconnect gate was not released"))

    async def exercise(port):
        options = dict(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=10)
        async with httpx.AsyncClient(**options) as http, httpx.AsyncClient(**options) as ops, \
                httpx.AsyncClient(**options) as relay:
            for peer in ("sender", "first", "second"):
                response = await http.post("/relay/turn", json={
                    **SCOPE, "runtime": "opencode", "session_ref": peer,
                })
                assert response.status_code == 200
            for path in (*OPERATIONS, *RELAY):
                assert await read_dashboard(ops, path) == "ok"
            await block(http, (ops, relay), wal, False, 2, checkout_ms, spans)
            mixed_reads, lookup_reads, burst_overlaps = Counter(), Counter(), 0
            for active in (False, True, True, False, False, True, True, False):
                burst, mixed, read_only = await block(http, (ops, relay), wal, active, 16, checkout_ms, spans)
                burst_overlaps += burst["overlaps"]
                mixed_reads.update(mixed["concurrent"])
                lookup_reads.update(read_only["concurrent"])

            # Disconnect after SQLite starts, then prove a real turn can finish
            # while the abandoned reader still owns its worker and snapshot.
            event.listen(Engine, "after_cursor_execute", hold_page)
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", port)
                try:
                    writer.write(f"GET {TIMELINE} HTTP/1.1\r\nHost: localhost\r\n"
                                 "X-Pallium-Dashboard: background\r\n\r\n".encode())
                    await writer.drain()
                    assert await asyncio.to_thread(entered.wait, 5)
                finally:
                    writer.close()
                    await writer.wait_closed()
                response = await http.post("/relay/turn", json={
                    **SCOPE, "runtime": "opencode", "session_ref": "first",
                })
                assert response.status_code == 200 and not closed.is_set()
            finally:
                release.set()
            assert await asyncio.to_thread(closed.wait, 5)
            assert await read_dashboard(relay, TIMELINE) == "ok"
            assert await read_dashboard(ops, SUMMARY) == "ok"
            assert burst_overlaps, "no dashboard request overlapped a foreground burst"
            assert TIMELINE.split("?")[0] in mixed_reads, "no useful timeline during mixed traffic"
            assert TIMELINE.split("?")[0] in lookup_reads, "no useful timeline during read-only traffic"

    with socket.socket() as listener:
        # Match asyncio's TCP defaults on a pre-bound loopback socket.
        listener.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        server = uvicorn.Server(uvicorn.Config(observed, log_level="error", access_log=False, lifespan="off"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(.01)
            assert server.started
            asyncio.run(asyncio.wait_for(exercise(listener.getsockname()[1]), 240))
        finally:
            release.set()
            server.should_exit = True
            thread.join(15)
            assert not thread.is_alive()
            assert app.state._wait_for_operations(5)
            if event.contains(Engine, "after_cursor_execute", hold_page):
                event.remove(Engine, "after_cursor_execute", hold_page)
            if errors:
                raise ExceptionGroup("server errors during dashboard traffic", errors)
