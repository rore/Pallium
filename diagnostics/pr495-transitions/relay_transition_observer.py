"""Test-only trace for the two matched Relay transition probes."""

import json
import os
import time
from pathlib import Path


_events = []
_MAX_EVENTS = 256


def record(stage, **fields):
    if len(_events) < _MAX_EVENTS:
        _events.append({"t": time.monotonic(), "stage": stage, **fields})
    elif len(_events) == _MAX_EVENTS:
        _events.append({"stage": "overflow"})


def pytest_sessionfinish():
    if not _events:
        return
    result = Path(os.environ["RELAY_TRANSITION_RESULTS"])
    worker = os.getenv("PYTEST_XDIST_WORKER", "serial")
    result.mkdir(parents=True, exist_ok=True)
    with (result / f"transitions-{worker}.jsonl").open("w", encoding="utf-8") as stream:
        for event in _events:
            stream.write(json.dumps(event) + "\n")
