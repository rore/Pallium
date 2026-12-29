"""Hosted comparison: fail on incorrect outcomes, review timing across matched blocks."""
import asyncio
import json
import math
import socket
import subprocess
import sys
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
BLOCKS = (False, True, True, False, False, True, True, False)
ROUNDS = 16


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


def send_tags(index):
    return [f"{index}:{i}" for i in range(2 * ROUNDS)]


async def block(http, browsers, active, rounds, index=None):
    samples = defaultdict(list)
    gets = []
    sends = []
    tags = iter(send_tags(index)) if index is not None else None
    phase = "burst"

    async def request(operation, method, path, **kwargs):
        tag = None
        if tags is not None and phase == "burst" and operation == "send":
            tag = next(tags)
            kwargs["headers"] = {"x-pallium-performance": tag}
        start = time.perf_counter()
        response = await http.request(method, path, **kwargs)
        end = time.perf_counter()
        assert response.status_code == 200, (phase, operation, response.status_code)
        samples[f"{phase}_{operation}"].append((end - start) * 1000)
        if tag is not None:
            sends.append((tag, start, end))
        if method == "GET" and phase != "burst":
            gets.append((operation, start, end))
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

    cpu = time.process_time()
    began = time.perf_counter()
    traffic = [asyncio.create_task(browse(browser, paths))
               for browser, paths in zip(browsers, (OPERATIONS, RELAY))] if active else []
    first, _ = await asyncio.gather(journeys("first", rounds), journeys("second", rounds))
    elapsed = time.perf_counter() - began
    await asyncio.gather(*traffic)
    burst_end = time.perf_counter()
    # Interleave exchanges and status lookups. Do not wait for the browser
    # before sending the next message or require SQL to run during a write.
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
    mixed_end = time.perf_counter()

    phase = "read_only"
    probe = asyncio.create_task(browse(browsers[1], (TIMELINE, DIRECTORY, SUMMARY))) if active else None
    await lookups(first, rounds)
    if probe:
        await probe
    return dict(active=active, bounds=[began, burst_end, mixed_end, time.perf_counter()],
                cpu=time.process_time() - cpu, elapsed=elapsed, mixed_elapsed=mixed_elapsed,
                samples=samples, gets=gets, sends=sends)


def options(port):
    return dict(base_url=f"http://127.0.0.1:{port}", trust_env=False, follow_redirects=False, timeout=10)


async def clients(port):
    config = options(port)
    async with httpx.AsyncClient(**config) as http, httpx.AsyncClient(**config) as ops, \
            httpx.AsyncClient(**config) as relay:
        for peer in ("sender", "first", "second"):
            response = await http.post("/relay/turn", json={
                **SCOPE, "runtime": "opencode", "session_ref": peer,
            })
            assert response.status_code == 200
        for path in (*OPERATIONS, *RELAY):
            assert await read_dashboard(ops, path) == "ok"
        await block(http, (ops, relay), False, 2)
        return [await block(http, (ops, relay), active, ROUNDS, i) for i, active in enumerate(BLOCKS)]


def run_clients(port):
    # Keep the server and test clients in separate interpreters. Never relay raw
    # child output (including HTTP assertion failures) to the hosted job log.
    try:
        result = subprocess.run(
            [sys.executable, "-m", "tests.test_dashboard_relay_load", str(port)],
            cwd=Path(__file__).resolve().parents[1], timeout=240, capture_output=True,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("HTTP client process timed out", pytrace=False)
    if result.returncode:
        pytest.fail(f"HTTP client process failed (exit {result.returncode})")
    try:
        blocks = json.loads(result.stdout)
        if len(blocks) != len(BLOCKS):
            raise ValueError
        for index, (data, active) in enumerate(zip(blocks, BLOCKS, strict=True)):
            if data["active"] is not active:
                raise ValueError
            sends = data["sends"]
            if Counter(tag for tag, _, _ in sends) != Counter(send_tags(index)):
                raise ValueError
            if not all(data["bounds"][0] <= a < b <= data["bounds"][1] for _, a, b in sends):
                raise ValueError
            expected = {f"{phase}_{op}": count for phase, count in (("burst", 2 * ROUNDS), ("mixed", 4))
                        for op in ("send", "turn", "ack", "read", "journey")}
            expected.update(mixed_lookup=96, read_only_lookup=ROUNDS)
            if {key: len(values) for key, values in data["samples"].items()} != expected:
                raise ValueError
            for values in [data["bounds"], [data["cpu"], data["elapsed"], data["mixed_elapsed"]],
                           *data["samples"].values()]:
                if not all(math.isfinite(v) and v >= 0 for v in values):
                    raise ValueError
    except (AttributeError, IndexError, KeyError, ValueError, TypeError, OverflowError):
        pytest.fail("Invalid or incomplete HTTP measurements", pytrace=False)
    return blocks


def lookup_samples(gets, spans, phase):
    # Mixed traffic is serial on the foreground client. Pair *all* message
    # GETs, then exclude the readback that finishes each delivery journey.
    server = sorted((a, b) for a, b, path, _ in spans if path.startswith("/relay/messages/"))
    dashboard = [(a, b, path) for a, b, path, _ in spans if path.startswith("/dashboard/")]
    assert len(server) == len(gets)
    samples = defaultdict(list)
    previous = 0
    for (operation, start, end), (a, b) in zip(gets, server, strict=True):
        assert previous <= start <= a < b <= end
        previous = end
        if operation == "read":
            continue
        assert operation == "lookup"
        routes = {path for left, right, path in dashboard if left < b and a < right}
        for suffix in ["all", *(routes or {"no_overlap"})]:
            samples[f"{phase}_client:{suffix}"].append((end - start) * 1000)
            samples[f"{phase}_server:{suffix}"].append((b - a) * 1000)
    return samples


def burst_sends(index, data, server_sends, window):
    # Both clients send concurrently. Pair by synthetic tag, never by completion order.
    left, right = data["bounds"][:2]
    server = [(tag, a, b) for tag, a, b in server_sends if left <= a < b <= right]
    clients = data["sends"]
    expected = Counter(send_tags(index))
    assert Counter(tag for tag, _, _ in server) == Counter(tag for tag, _, _ in clients) == expected
    intervals = {tag: (a, b) for tag, a, b in server}
    browser = [(a, b, f"{path} {status}") for a, b, path, status in window if not path.startswith("/relay/")]

    def overlap(start, end):
        return sorted(route for a, b, route in browser if a < end and start < b) or ["none"]

    pairs = []
    for tag, start, end in clients:
        a, b = intervals[tag]
        assert left <= start <= a < b <= end <= right
        pairs.append(dict(client_ms=(end - start) * 1000, server_ms=(b - a) * 1000,
                          client_overlap=overlap(start, end), server_overlap=overlap(a, b)))
    samples = data["samples"]
    assert sorted(row["client_ms"] for row in pairs) == sorted(samples["burst_send"])
    samples["burst_send_server"] = [row["server_ms"] for row in pairs]
    # For 32 sends the two longest durations are p95 and p99, in that order.
    result = {}
    for side in ("client", "server"):
        slowest = sorted(pairs, key=lambda row: row[side + "_ms"])[-2:]
        result[side + "_p95_p99"] = [
            {key: round(value, 2) if key.endswith("_ms") else value for key, value in row.items()}
            for row in slowest
        ]
        result[side + "_overlaps"] = Counter(route for row in pairs for route in row[side + "_overlap"])
    return result


def report(data, spans, checkouts, cpu_samples, index, server_sends):
    began, burst_end, mixed_end, end = data["bounds"]
    assert began < burst_end < mixed_end < end
    active = data["active"]
    samples = data["samples"]
    gets = data["gets"]
    expected = (["read"] + ["lookup"] * 32) * 3 + ["read"] + ["lookup"] * ROUNDS
    assert [op for op, _, _ in gets] == expected
    phases = {}
    for phase, left, right, count, paths in (
        ("burst", began, burst_end, ROUNDS * 8, OPERATIONS + RELAY),
        ("mixed", burst_end, mixed_end, 112, (TIMELINE, DIRECTORY, TIMELINE)),
        ("read_only", mixed_end, end, ROUNDS, (TIMELINE, DIRECTORY, SUMMARY)),
    ):
        window = [s for s in spans if left <= s[0] < s[1] <= right]
        assert Counter(p for _, _, p, _ in window if not p.startswith("/relay/")) == Counter(
            path.split("?")[0] for path in paths if active
        )
        phases[phase] = traffic_report(window, count)
        if phase == "burst":
            phases[phase]["sends"] = burst_sends(index, data, server_sends, window)
        else:
            intervals = gets[:-ROUNDS] if phase == "mixed" else gets[-ROUNDS:]
            assert all(left <= a < b <= right for _, a, b in intervals)
            samples.update(lookup_samples(intervals, window, phase))
    samples["pool_checkout"] = [ms for at, ms in checkouts if began <= at <= end]
    cpu = [value for at, value in cpu_samples if began <= at <= end]
    tails = {}
    for name, values in samples.items():
        values.sort()
        tails[name] = [round(values[math.ceil(len(values) * p) - 1], 2) for p in (.5, .95, .99)]
    print("dashboard-load", json.dumps(dict(
        active=active, burst_journeys=2 * ROUNDS, burst_per_second=round(2 * ROUNDS / data["elapsed"], 2),
        mixed_journeys=4, mixed_requests_per_second=round(112 / data["mixed_elapsed"], 2),
        server_cpu_first_entry_to_last_body=round(cpu[-1] - cpu[0], 3), client_cpu_seconds=round(data["cpu"], 3),
        sample_counts={name: len(values) for name, values in samples.items()}, p50_p95_p99_ms=tails, **phases,
    )), flush=True)
    return phases


def test_relay_progress_during_dashboard_reads_and_disconnect(client, monkeypatch):
    app = client.app
    storage = app.state.pallium_service._storage
    seed(storage)
    wal = Path(storage._relay_engine.url.database + "-wal")
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    checkout_ms = []
    spans = []
    server_sends = []
    cpu_samples = []
    errors = []
    pool = storage._relay_engine.pool
    connect = pool.connect

    def timed_checkout():
        start = time.perf_counter()
        connection = connect()
        end = time.perf_counter()
        checkout_ms.append((end, (end - start) * 1000))
        return connection

    monkeypatch.setattr(pool, "connect", timed_checkout)

    async def observed(scope, receive, send):
        # A client can still be receiving a response after the app is done.
        # Measure application overlap at the server's final ASGI body send.
        start = time.perf_counter()
        cpu_samples.append((start, time.process_time()))
        status = None

        async def observe_send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            if message["type"] == "http.response.body" and not message.get("more_body"):
                end = time.perf_counter()
                cpu_samples.append((end, time.process_time()))
                spans.append((start, end, scope["path"], status))
                if scope["path"] == "/relay/messages" and scope["method"] == "POST":
                    for name, value in scope["headers"]:
                        if name == b"x-pallium-performance":
                            assert status == 200
                            server_sends.append((value.decode("ascii"), start, end))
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

    async def disconnect(port):
        async with httpx.AsyncClient(**options(port)) as http:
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
            assert await read_dashboard(http, TIMELINE) == "ok"
            assert await read_dashboard(http, SUMMARY) == "ok"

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
            port = listener.getsockname()[1]
            before = wal.stat().st_size if wal.exists() else 0
            blocks = run_clients(port)
            print("dashboard-wal-bytes-before-and-after-client-including-warmup",
                  before, wal.stat().st_size if wal.exists() else 0)
            reports = []
            previous = 0
            assert len(server_sends) == len(BLOCKS) * 2 * ROUNDS
            for index, data in enumerate(blocks):
                assert previous <= data["bounds"][0]
                reports.append(report(data, spans, checkout_ms, cpu_samples, index, server_sends))
                previous = data["bounds"][-1]
            asyncio.run(asyncio.wait_for(disconnect(port), 45))
            assert any(r["burst"]["overlaps"] for r in reports), "no dashboard overlap in foreground bursts"
            for phase in ("mixed", "read_only"):
                assert any(TIMELINE.split("?")[0] in r[phase]["concurrent"] for r in reports), (
                    f"no useful timeline during {phase} traffic"
                )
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


def test_burst_send_pairing():
    tags = send_tags(2)
    clients = [(tags[0], 1, 11), (tags[1], 2, 10)]
    server = [(tags[0], 4, 6), (tags[1], 3, 9)]
    for i, tag in enumerate(tags[2:], 2):
        clients.append((tag, 10 * i, 10 * i + 5))
        server.append((tag, 10 * i + 1, 10 * i + 4))
    window = [(0, 1, "/status", 200), (1, 3, "/status", 200), (3, 4, "/debug/queue/health", 200),
              (3, 6, "/dashboard/timeline", 503), (6, 9, "/dashboard/directory", 200)]
    data = {"bounds": [0, 320], "sends": clients[::-1],
            "samples": {"burst_send": [(b - a) * 1000 for _, a, b in clients]}}
    result = burst_sends(2, data, server, window)
    client, maximum = result["client_p95_p99"]
    assert (maximum["client_ms"], maximum["server_ms"]) == (10000, 2000)
    assert maximum["server_overlap"] == ["/dashboard/timeline 503"]
    assert maximum["client_overlap"] == [
        "/dashboard/directory 200", "/dashboard/timeline 503", "/debug/queue/health 200", "/status 200",
    ]
    assert result["server_p95_p99"][1] == client
    assert client["server_ms"] == 6000 and client["server_overlap"] == maximum["client_overlap"][:-1]
    assert result["server_p95_p99"][0]["server_overlap"] == ["none"]
    assert result["client_overlaps"]["none"] == result["server_overlaps"]["none"] == 30
    for side in ("client", "server"):
        rows = clients if side == "client" else server
        for first in ([], [rows[1]], [("3:0", 4, 6)], [(tags[0], 0, 2)], [(tags[0], 320, 321)]):
            broken = first + rows[1:]
            with pytest.raises(AssertionError):
                if side == "client":
                    burst_sends(2, dict(data, sends=broken), server, window)
                else:
                    burst_sends(2, data, broken, window)


def test_lookup_intervals():
    gets = [("read", 1, 4), ("lookup", 5, 10), ("lookup", 11, 15)]
    spans = [(a, b, "/relay/messages/test", 200) for a, b in [(2, 3), (6, 9), (12, 14)]]
    spans += [(3, 6, DIRECTORY, 200), (8, 12, TIMELINE, 200), (14, 16, SUMMARY, 200)]
    samples = lookup_samples(gets, spans, "test")
    assert samples["test_server:all"] == [3000, 2000]
    assert samples["test_client:" + TIMELINE] == [5000]
    assert samples["test_server:no_overlap"] == [2000]
    assert len(samples) == 6
    for broken in (spans[1:], spans + [spans[0]], [spans[0], spans[0], *spans[2:]]):
        with pytest.raises(AssertionError):
            lookup_samples(gets, broken, "test")


def test_client_failures_are_bounded_and_private(monkeypatch):
    def child(command, *, cwd, timeout, capture_output):
        assert command == [sys.executable, "-m", "tests.test_dashboard_relay_load", "12345"]
        assert cwd == Path(__file__).resolve().parents[1] and timeout == 240 and capture_output
        if code is None:
            raise subprocess.TimeoutExpired(command, timeout, output=output)
        return subprocess.CompletedProcess(command, code, output, b"private")

    monkeypatch.setattr(subprocess, "run", child)
    for code, output in ((None, b"private"), (1, b"private"), (0, b"private"), (0, b"[]"),
                         (0, json.dumps([{"active": a} for a in BLOCKS]).encode())):
        with pytest.raises(pytest.fail.Exception) as failure:
            run_clients(12345)
        assert "private" not in str(failure.value)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Measurements require enabled assertions")
    print(json.dumps(asyncio.run(clients(int(sys.argv[1]))), allow_nan=False))
