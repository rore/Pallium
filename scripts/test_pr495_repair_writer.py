"""Dispatch-only load probe; installed into a disposable copy of the candidate."""
from collections import Counter
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import threading
import time

import httpx
import pytest
import uvicorn

from tests.test_opencode_relay_wake_e2e import SCOPE

BURSTS = 40
CONTROL_CYCLES = 5


def summarize(samples):
    times = sorted((row["end"] - row["start"]) * 1000 for row in samples)
    return {"cycles": len(times), "failed": sum("error" in row["statuses"] for row in samples),
            "p95_ms": times[(len(times) * 95 + 99) // 100 - 1] if times else None}


@pytest.mark.parametrize("burst", range(1, BURSTS + 1))
def test_synchronized_repairs_against_real_writer(client, tmp_path, burst):
    store = client.app.state.pallium_service._storage
    relay_db = tmp_path / "test-relay.db"
    assert Path(store._engine.url.database).resolve() == (tmp_path / "test.db").resolve()
    assert Path(store._relay_engine.url.database).resolve() == relay_db.resolve()
    assert Path(os.environ["PALLIUM_HOME"]).resolve() == Path.home()

    active = peak = 0
    enrollments, cycles, worker_errors = [], [], []
    repair_started, ready, stop = threading.Event(), threading.Event(), threading.Event()

    async def observe(scope, receive, send):
        nonlocal active, peak
        if scope["type"] != "http" or scope["path"] != "/relay/opencode/wake" or \
                (b"x-pr495-repair", b"1") not in scope["headers"]:
            return await client.app(scope, receive, send)
        sample = {"start": time.monotonic(), "status": None}
        enrollments.append(sample)
        active += 1
        peak = max(peak, active)
        repair_started.set()

        async def capture(message):
            if message["type"] == "http.response.start":
                sample["status"] = message["status"]
            await send(message)

        try:
            await client.app(scope, receive, capture)
        finally:
            sample["end"] = time.monotonic()
            active -= 1

    def foreground(origin):
        try:
            with httpx.Client(base_url=origin, timeout=6, trust_env=False) as http:
                source, target = "repair-control-source", "repair-control-target"

                def post(route, **body):
                    return http.post("/relay/" + route, json={**SCOPE, **body})

                def turn(session):
                    return post("turn", runtime="codex", session_ref=session)

                for session in (source, target):
                    turn(session).raise_for_status()

                def cycle(phase):
                    began = time.monotonic()
                    statuses = {}

                    def observe_step(step, response):
                        statuses[step] = response.status_code
                        response.raise_for_status()
                        return response.json()

                    try:
                        sent = observe_step("send", post("messages", sender_runtime="codex",
                            sender_session_ref=source, recipient=f"codex:{target}", payload="foreground control"))
                        claimed, = [row for row in observe_step("claim", turn(target))["deliveries"]
                                    if row["delivery_id"] == sent["deliveries"][0]["delivery_id"]]
                        observe_step("ack", post("deliveries/ack", delivery_id=claimed["delivery_id"],
                                                 claim_token=claimed["claim_token"]))
                        observe_step("reply", post("replies", delivery_id=claimed["delivery_id"],
                                                   payload="foreground reply"))
                    except (httpx.HTTPStatusError, httpx.RequestError, ValueError) as error:
                        statuses["error"] = type(error).__name__
                    cycles.append({"phase": phase, "start": began, "end": time.monotonic(), "statuses": statuses})

                for _ in range(CONTROL_CYCLES):
                    cycle("before")
                ready.set()
                assert repair_started.wait(35), "no due enrollment reached HTTP"
                while not stop.is_set():
                    cycle("during")
                for _ in range(CONTROL_CYCLES):
                    cycle("after")
        except Exception as error:
            worker_errors.append(repr(error))
            ready.set()

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        assert port not in (0, 19836)
        origin = f"http://127.0.0.1:{port}"
        server = uvicorn.Server(uvicorn.Config(observe, lifespan="off", log_level="error"))
        runner = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        runner.start()
        deadline = time.monotonic() + 5
        while not server.started and runner.is_alive() and time.monotonic() < deadline:
            time.sleep(.01)
        assert server.started
        worker = threading.Thread(target=foreground, args=(origin,), daemon=True)
        worker.start()
        try:
            assert ready.wait(15) and not worker_errors, worker_errors
            try:
                node = subprocess.run(
                    ["node", "--test", "--test-name-pattern=PR495 resource: real writer repair$",
                     "--test-reporter=tap", "integrations/opencode/tests/v2-plugin.test.mjs"],
                    env={**os.environ, "PR495_RELAY_ORIGIN": origin}, capture_output=True, text=True, timeout=50,
                )
                print(node.stdout, node.stderr, sep="\n")
                node_exit = node.returncode
            except subprocess.TimeoutExpired as error:
                print("Node repair probe timed out", error.stdout, error.stderr, sep="\n")
                node_exit = 124
        finally:
            stop.set()
            worker.join(timeout=40)
            server.should_exit = True
            runner.join(timeout=10)
        assert not worker.is_alive() and not runner.is_alive()

    with sqlite3.connect(relay_db.as_uri() + "?mode=ro", uri=True) as db:
        rows = db.execute(
            "SELECT s.session_ref, w.owner_id FROM relay_sessions s JOIN relay_opencode_wakes w "
            "ON w.endpoint_id=s.id WHERE s.runtime='opencode' AND w.owner_id IS NOT NULL"
        ).fetchall()
    expected = {f"ses_resource_real_{index}" for index in range(101)}
    settled = {name for name, _ in rows}

    for row in cycles:
        row["overlap"] = any(e["start"] < row["end"] and e.get("end", row["end"]) > row["start"]
                             for e in enrollments)

    dispositions = Counter(str(e["status"]) for e in enrollments)
    print("writer_metrics", json.dumps({
        "burst": burst,
        "peakASGI": peak, "responses": dispositions, "durableRepairs": len(settled & (expected - {"ses_resource_real_0"})),
        "controlBefore": summarize([row for row in cycles if row["phase"] == "before"]),
        "writerOverlap": summarize([row for row in cycles if row["overlap"]]),
        "controlAfter": summarize([row for row in cycles if row["phase"] == "after"]),
        "serverSpanMs": (max(e["end"] for e in enrollments) - min(e["start"] for e in enrollments)) * 1000
        if enrollments else None,
        "workerErrors": worker_errors, "rawForeground": cycles, "rawEnrollment": enrollments,
    }))
    assert not worker_errors, worker_errors
    assert node_exit == 0, f"caller repair probe exited {node_exit}"
    assert settled == expected and len({owner for _, owner in rows}) == 1
    assert dispositions["200"] == 100
    assert any(row["overlap"] for row in cycles), "no foreground sample overlapped the writer"


def compare_foreground(log_path):
    records = [json.loads(line.removeprefix("writer_metrics ")) for line in log_path.read_text().splitlines()
               if line.startswith("writer_metrics {")]
    bursts = [row["burst"] for row in records]
    overlaps = [[sample for sample in row["rawForeground"] if sample["overlap"]] for row in records]
    primary = summarize([samples[0] for samples in overlaps if samples])
    foreground = [sample for row in records for sample in row["rawForeground"]]
    before = [row for row in foreground if row["phase"] == "before"]
    after = [row for row in foreground if row["phase"] == "after"]
    before_stats, after_stats = summarize(before), summarize(after)
    controls = summarize(before + after)
    counts_valid = all(
        sum(sample["phase"] == phase and not sample["overlap"] for sample in row["rawForeground"]) == CONTROL_CYCLES
        for row in records for phase in ("before", "after")
    )
    complete = (sorted(bursts) == list(range(1, BURSTS + 1)) and counts_valid
                and primary["cycles"] == BURSTS)
    control_p95 = controls["p95_ms"]
    tolerance = max(control_p95 * .10, 10) if control_p95 is not None else None
    limit = control_p95 + tolerance if tolerance is not None else None
    drift = abs(before_stats["p95_ms"] - after_stats["p95_ms"]) if before and after else None
    errors = sum("error" in row["statuses"] for row in foreground)
    verdict = "incomplete"
    if errors:
        verdict = "fail"
    elif complete and drift <= tolerance:
        verdict = "pass" if primary["p95_ms"] <= limit else "fail"
    print("paired_p95", json.dumps({
        "bursts": len(bursts), "withoutOverlap": sum(not samples for samples in overlaps),
        "controls": controls, "before": before_stats, "after": after_stats, "controlDriftMs": drift,
        "firstOverlapPerBurst": primary, "allOverlaps": summarize([row for wave in overlaps for row in wave]),
        "foregroundFailures": errors, "limitMs": limit, "relativeTarget": verdict,
    }))
    return verdict == "pass"


if __name__ == "__main__":
    sys.exit(0 if compare_foreground(Path(sys.argv[1])) else 1)
