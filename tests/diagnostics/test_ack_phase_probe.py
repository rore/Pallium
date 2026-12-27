"""Timing-only pytest plugin for the hosted ACK capacity diagnostic."""

import gc
import json
import os
import time
from collections import deque
from pathlib import Path
from threading import get_ident

import pytest


TARGET = (
    "tests/test_relay_capacity_isolation.py::"
    "test_shared_wake_admission_preserves_ack_under_poll_and_projection[False-poll-semantic]"
)


@pytest.fixture(autouse=True)
def capture_ack_phases(request):
    if request.node.nodeid != TARGET:
        yield
        return

    monkeypatch = request.getfixturevalue("monkeypatch")
    from anyio import to_thread
    from fastapi import routing
    from integrations.codex.hooks import common
    from scripts.live_funnel_smoke import ScratchServer

    stamps = {}
    collections = deque(maxlen=32)
    collection_count = 0
    endpoint = routing.run_endpoint_function
    init = ScratchServer.__init__
    run_sync = to_thread.run_sync
    acknowledge = common.acknowledge_relay

    def sample():
        return time.perf_counter_ns(), time.thread_time_ns(), get_ident()

    def observe_gc(phase, info):
        nonlocal collection_count
        if info["generation"] == 2:
            collection_count += 1
            collections.append((phase, sample()))

    def traced_server(self, app, host, port):
        assert host == "127.0.0.1" and port not in {0, 19836}

        async def traced_app(scope, receive, send):
            if scope["type"] != "http" or scope["path"] != "/relay/deliveries/ack":
                return await app(scope, receive, send)
            stamps["http_entry"] = sample()

            async def traced_receive():
                if "body_read_started" not in stamps:
                    stamps["body_read_started"] = sample()
                message = await receive()
                if message["type"] == "http.request" and not message.get("more_body"):
                    stamps["body_complete"] = sample()
                return message

            async def traced_send(message):
                if message["type"] == "http.response.start":
                    stamps["response_start"] = sample()
                await send(message)

            return await app(scope, traced_receive, traced_send)

        init(self, traced_app, host, port)

    async def traced_endpoint(*args, **kwargs):
        if kwargs["dependant"].call.__name__ == "relay_ack":
            stamps["endpoint_entry"] = sample()
        return await endpoint(*args, **kwargs)

    async def traced_run_sync(function, *args, **kwargs):
        if (
            "endpoint_entry" in stamps
            and "runner_submission" not in stamps
            and function.__qualname__.endswith(".runner.<locals>.entered")
            and get_ident() == stamps["endpoint_entry"][2]
        ):
            stamps["runner_submission"] = sample()
        return await run_sync(function, *args, **kwargs)

    def traced_acknowledge(*args, **kwargs):
        stamps["client_ack_started"] = sample()
        try:
            return acknowledge(*args, **kwargs)
        finally:
            stamps["client_ack_returned"] = sample()

    monkeypatch.setattr(ScratchServer, "__init__", traced_server)
    monkeypatch.setattr(routing, "run_endpoint_function", traced_endpoint)
    monkeypatch.setattr(to_thread, "run_sync", traced_run_sync)
    monkeypatch.setattr(common, "acknowledge_relay", traced_acknowledge)
    gc.callbacks.append(observe_gc)
    try:
        yield
    finally:
        gc.callbacks.remove(observe_gc)
        Path(os.environ["ACK_PHASE_REPORT"]).write_text(
            json.dumps({
                "node": TARGET,
                "clock_fields": ["wall_ns", "thread_cpu_ns", "thread"],
                "phases": stamps,
                "gen2": list(collections),
                "gen2_truncated": collection_count > len(collections),
            }, indent=2) + "\n",
            encoding="utf-8",
        )
