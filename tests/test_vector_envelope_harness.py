"""Deterministic checks that the envelope harness cannot report success without exercising its gates."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from evals import vector_envelope as envelope


def test_schedule_counts_stalled_and_failed_calls() -> None:
    stalled = envelope.Load("stalled", lambda: time.sleep(0.2) or True, 20).start()
    failing = envelope.Load("failing", lambda: False, 20).start()
    time.sleep(0.5)
    end = time.perf_counter()
    for load in (stalled, failing):
        load.halt()
    slow = stalled.window([(stalled.t0, end)])
    assert slow["scheduled"] >= 9 and slow["started"] <= 4 and not slow["sustained"]
    bad = failing.window([(failing.t0, end)])
    assert bad["started"] == bad["scheduled"] and bad["ok"] == 0 and not bad["sustained"]


def test_halt_flags_a_call_still_in_flight() -> None:
    release = threading.Event()
    load = envelope.Load("blocked", release.wait, 50).start()
    time.sleep(0.05)
    load.halt(timeout=0.1)
    try:
        assert load.stuck and not load.window([(load.t0, time.perf_counter())])["sustained"]
    finally:
        release.set()


class FakeRelay:
    """Scripted responses for one exchange: send, pickup, ACK."""

    def __init__(self, deliveries: list[dict], ack: dict | None) -> None:
        self.deliveries, self.ack = deliveries, ack

    def post(self, path: str, body):
        if path == "/relay/messages":
            return {"deliveries": [{"delivery_id": "d1"}]}
        if path == "/relay/turn":
            return {"deliveries": self.deliveries}
        return self.ack

    send = envelope.Head.send


def exchange(deliveries: list[dict], ack: dict | None) -> bool:
    return envelope.Head.relay_exchange(FakeRelay(deliveries, ack))


def test_relay_exchange_requires_exact_pickup_claim_and_ack() -> None:
    delivered = {"delivery_id": "d1", "state": "delivered", "already_delivered": False}
    assert exchange([{"delivery_id": "d1", "claim_token": "c"}], delivered)
    assert not exchange([], delivered)  # No pickup.
    assert not exchange([{"delivery_id": "other", "claim_token": "c"}], delivered)  # Someone else's delivery.
    assert not exchange([{"delivery_id": "d1"}], delivered)  # No claim.
    assert not exchange([{"delivery_id": "d1", "claim_token": "c"}], None)  # ACK refused.
    assert not exchange([{"delivery_id": "d1", "claim_token": "c"}], delivered | {"already_delivered": True})


def crash(tmp_path: Path, monkeypatch, *, exit_code: int, stage: str, verify: dict) -> dict:
    def fake_child(src, argv, timeout):
        if argv[0] == "crash-child":
            (tmp_path / "crash-shadow.json").write_text(json.dumps({"stage": stage}))
            return exit_code, "x"
        Path(argv[argv.index("--output") + 1]).write_text(json.dumps(verify))
        return 0, "exit 0"

    monkeypatch.setattr(envelope, "run_child", fake_child)
    args = type("Args", (), {"dims": 8})()
    return envelope.crash_case(tmp_path, args, "shadow")


def test_crash_case_qualifies_only_a_resume_from_the_committed_cursor(tmp_path: Path, monkeypatch) -> None:
    good = {gate: True for gate in ("committed_unchanged", "sql_ids_unchanged", "uncommitted_output_orphaned",
                                    "rebuild_finished", "quiescent", "ids_equal", "resumed_from_cursor")}
    assert crash(tmp_path, monkeypatch, exit_code=137, stage="shadow", verify=good)["qualified"]
    rescan = crash(tmp_path, monkeypatch, exit_code=137, stage="shadow", verify=good | {"resumed_from_cursor": False})
    assert not rescan["qualified"] and rescan["failed"] == ["resumed_from_cursor"]
    assert not crash(tmp_path, monkeypatch, exit_code=1, stage="shadow", verify=good)["qualified"]  # No kill.
    assert not crash(tmp_path, monkeypatch, exit_code=137, stage="checkpoint", verify=good)["qualified"]  # Wrong stage.


def test_error_category_keeps_the_class_and_drops_paths() -> None:
    text = 'Traceback:\n  File "C:\\private\\x.py", line 1\nRuntimeError: index under C:\\private failed'
    assert envelope.error_category(text) == "RuntimeError"
    assert envelope.error_category("no exception here", 3) == "exit 3"
