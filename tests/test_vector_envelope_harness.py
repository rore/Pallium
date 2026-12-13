"""Deterministic checks that the envelope harness cannot report success without exercising its gates."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from evals import vector_envelope as envelope


def test_schedule_counts_stalled_and_failed_calls(monkeypatch) -> None:
    monkeypatch.setattr(envelope, "GRACE_S", 0.1)
    stalled = envelope.Load("stalled", lambda: time.sleep(0.2) or True, 20).start()
    failing = envelope.Load("failing", lambda: False, 20).start()
    time.sleep(0.5)
    end = time.perf_counter()
    for load in (stalled, failing):
        load.halt()
    slow = stalled.window([(stalled.t0, end)])
    assert slow["scheduled"] >= 9 and slow["completed"] <= 4 and not slow["sustained"]  # Late, even if run.
    bad = failing.window([(failing.t0, end)])
    assert bad["started"] == bad["scheduled"] and bad["ok"] == 0 and not bad["sustained"]


def test_halt_flags_a_call_still_in_flight() -> None:
    entered = threading.Event()
    release = threading.Event()

    def block() -> bool:
        entered.set()
        return release.wait()

    load = envelope.Load("blocked", block, 50).start()
    try:
        assert entered.wait(timeout=2)
        load.halt(timeout=0.1)
        assert load.stuck and not load.window([(load.t0, time.perf_counter())])["sustained"]
    finally:
        release.set()
        load.halt()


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


def test_work_due_before_halt_still_runs() -> None:
    load = envelope.Load("edge", lambda: True, 10).start()
    time.sleep(0.25)
    end = envelope.halt_all([load], [], "edge")
    assert load.window([(load.t0, end)])["sustained"]


def test_relay_ack_must_name_the_sent_delivery() -> None:
    wrong = {"delivery_id": "other", "state": "delivered", "already_delivered": False}
    assert not exchange([{"delivery_id": "d1", "claim_token": "c"}], wrong)


def test_judge_orders_invalid_over_miss_over_inconclusive() -> None:
    def verdict(invalid=True, miss=True, inconclusive=True):
        return envelope.judge({}, invalid={"i": invalid}, miss={"m": miss}, inconclusive={"n": inconclusive})
    assert verdict()["verdict"] == "pass"
    assert verdict(inconclusive=False)["verdict"] == "inconclusive"
    assert verdict(miss=False, inconclusive=False) == {"verdict": "miss", "why": ["m"]}
    assert verdict(invalid=False, miss=False)["verdict"] == "invalid"


def test_net_rows_counts_real_vector_deletions() -> None:
    workload = {"adds": {"ok": 3}, "supersedes": {"ok": 2}, "retention_deleted": {"vector_rows_deleted": 1,
                                                                                  "deleted_memory_objects": 4}}
    assert envelope.net_rows(4, workload)["net_rows_match"]
    assert not envelope.net_rows(1, workload)["net_rows_match"]  # Memory-object count is not a vector count.


def run_c23(monkeypatch, tmp_path: Path, foreground: dict, *args: str) -> tuple[int, dict, list]:
    crashed = []
    monkeypatch.setattr(envelope, "isolate", lambda root: None)
    monkeypatch.setattr(envelope, "c23_foreground", lambda root, args: foreground)
    monkeypatch.setattr(envelope, "crash_case", lambda root, args, kill: crashed.append(kill) or
                        {"qualified": True, "failed": []})
    out = tmp_path / "report.json"
    code = envelope.main(["c23", "--output", str(out), *args])
    return code, json.loads(out.read_text()), crashed


def test_a_failed_phase_cannot_yield_a_valid_report(monkeypatch, tmp_path: Path) -> None:
    code, report, crashed = run_c23(monkeypatch, tmp_path, {"problems": ["preflight failed"]})
    assert code == 2 and not report["valid"] and crashed == []  # No crash children on invalid evidence.
    code, report, crashed = run_c23(monkeypatch, tmp_path, {"problems": [], "steady_10x": {"verdict": "miss"}})
    assert code == 1 and report["valid"] and report["verdicts"]["steady_10x"] == "miss" and len(crashed) == 2
    code, report, _ = run_c23(monkeypatch, tmp_path, {"problems": [], "steady_10x": {"verdict": "pass"}})
    assert code == 1 and report["verdicts"]["burst"] == "missing"  # Omitted required phases are not a pass.
    every = {name: {"verdict": "pass"} for name in envelope.REQUIRED["c23"]}
    code, report, _ = run_c23(monkeypatch, tmp_path, {"problems": [], **every})
    assert code == 0 and report["valid"]


def test_c1_without_verdicts_is_not_a_pass(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(envelope, "c1", lambda args: {"problems": []})
    out = tmp_path / "c1.json"
    code = envelope.main(["c1", "--main-src", ".", "--candidate-src", ".", "--output", str(out)])
    report = json.loads(out.read_text())
    assert code == 1 and set(report["verdicts"].values()) == {"missing"}


def test_normal_load_distinguishes_invalid_evidence_from_a_miss(monkeypatch, tmp_path: Path) -> None:
    for verdict, exit_code in (("invalid", 2), ("miss", 1), ("pass", 0)):
        code, report, crashed = run_c23(
            monkeypatch, tmp_path,
            {"problems": [], "normal_load": {"verdict": verdict}, "no_5xx": {"verdict": "pass"}},
            "--normal-load-only",
        )
        assert code == exit_code and report["valid"] is (verdict != "invalid")
        assert crashed == []


def test_replay_resolves_a_migrated_extensionless_basename(monkeypatch, tmp_path: Path) -> None:
    from evals.write_gate_replay.replay import _resolve_index_basename_path

    monkeypatch.delenv("PALLIUM_VECTOR_INDEX_PATH", raising=False)
    basename = tmp_path / "vector_index"
    basename.with_name("vector_index.generations").mkdir()
    assert _resolve_index_basename_path(str(basename), "vector_index") == basename.resolve()
    assert _resolve_index_basename_path(str(tmp_path), "vector_index") == basename.resolve()


def probe_latency(n: int, p99: float) -> dict:
    return {"ok": n, "latency": {"n": n, "p99_ms": p99}}


def test_checkpoint_gate_thin_tails_unsustained_control_over_limit_and_within() -> None:
    control = {"relay_probe": probe_latency(500, 20.0)}

    def gate(n, p99, sustained=True):
        return envelope.checkpoint_verdict(control, {"relay_probe": probe_latency(n, p99)}, ["relay_probe"],
                                           [(0.0, 1.5)], control_sustained=sustained)
    thin = gate(40, 25.0)  # A thin tail is inconclusive even when its delta looks fine.
    assert thin["verdict"] == "inconclusive" and thin["probes"]["relay_probe"]["delta_ms"] == 5.0
    assert thin["in_write_seconds"] == 1.5
    assert gate(150, 25.0, sustained=False)["verdict"] == "inconclusive"
    assert gate(150, 80.0)["verdict"] == "miss"
    assert gate(150, 60.0)["verdict"] == "pass"


class FakeStore:
    """Vector rows and a replay residual; a retention pass deletes superseded rows and leaves replay work."""

    def __init__(self) -> None:
        self.rows, self.superseded, self.pending, self.n = set(), set(), 0, 0
        self.lock = threading.Lock()
        self.text = envelope.Texts()

    def _new(self) -> str:
        with self.lock:
            self.n += 1
            self.rows.add(f"m{self.n}")
            return f"m{self.n}"

    def remember(self, text):
        return self._new()

    def supersede(self, memory_id, text):
        self.superseded.add(memory_id)
        return self._new()

    def search(self, text):
        return True

    def relay_exchange(self):
        return True

    def retention_pass(self):
        with self.lock:
            gone = self.superseded & self.rows
            self.rows -= gone
            self.superseded -= gone
            self.pending += 100 * len(gone)  # Each delete is replayed later.
        return {"vector_rows_deleted": len(gone)}

    def residual(self):
        with self.lock:
            self.pending = max(0, self.pending - 60)
            return self.pending

    def sql_vector_ids(self):
        with self.lock:
            return set(self.rows)

    def vector_ids_of(self, *ids):
        return set(ids)

    def wait_quiescent(self, timeout):
        return True

    def quiescence_check(self, timeout=600):
        return {"quiescent": True, "ids_equal": True, "seconds": 0.0}


def test_burst_drain_covers_replay_after_its_last_retention_delete() -> None:
    result = envelope.burst(FakeStore(), {}, 0.01, [])
    assert result["burst_target_vectors"] > 0 and result["burst_target_vectors_deleted"] == result["burst_target_vectors"]
    assert max(r for _, r in result["drain_trace"]) > envelope.BATCH  # The drain saw the deletes' replay.
    assert result["within_batch_seconds"] is not None and result["drained_seconds"] >= result["within_batch_seconds"]
    assert result["drain_trace"][-1][1] == 0  # Back to the pre-burst residual, not just within one batch.
    assert result["verdict"] == "pass", result["why"]


def test_only_a_final_call_in_flight_at_the_cutoff_is_tolerated() -> None:
    load = envelope.Load("tick", lambda: True, 10)
    load.t0 = 0.0
    window = lambda samples: (setattr(load, "samples", samples), load.window([(0.0, 1.0)])["sustained"])[1]  # noqa: E731
    on_time = lambda k, ok=True: (k, k / 10, k / 10 + 0.01, ok)  # noqa: E731
    assert window([on_time(k) for k in range(10)])
    assert window([on_time(k) for k in range(9)])  # Final due call still in flight at the cutoff.
    assert not window([on_time(k) for k in range(10) if k != 4])  # An earlier call missing.
    assert not window([on_time(k) for k in range(9)] + [(9, 0.9, 9.0, True)])  # Final call finished late.
    assert not window([on_time(k, ok=k != 3) for k in range(10)])  # A failed call.


def test_walk_timeout_is_scoped_to_main_c1_convergence(monkeypatch) -> None:
    head = envelope.Head.__new__(envelope.Head)
    head.convergence_timeout, seen = 600.0, []
    monkeypatch.setattr(head, "wait_quiescent", lambda timeout: seen.append(timeout) or True, raising=False)
    monkeypatch.setattr(head, "sql_vector_ids", lambda: set(), raising=False)
    head.service = type("S", (), {"_vector_index": type("I", (), {"known_entry_ids": lambda self: frozenset()})()})()
    head.quiescence_check()
    assert seen == [600.0]  # The common default stays bounded, at 260k too.
    assert envelope.main_walk_timeout(26000) == 1560.0 and envelope.main_walk_timeout(1000) == 600.0


class RacingStore(FakeStore):
    """Background retention deletes each superseded row at once, before any post-burst read."""

    def supersede(self, memory_id, text):
        replacement = super().supersede(memory_id, text)
        with self.lock:
            self.rows.discard(memory_id)
            self.superseded.discard(memory_id)
            self.raced = getattr(self, "raced", 0) + 1
        return replacement

    def vector_ids_of(self, *ids):
        with self.lock:
            return {i for i in ids if i in self.rows}


def test_burst_targets_are_captured_before_any_pass_can_delete_them() -> None:
    result = envelope.burst(RacingStore(), {}, 0.01, [])
    supersedes = result["offered"]["burst_supersedes"]["ok"]
    assert supersedes > 0 and result["burst_target_vectors"] == supersedes
    assert result["burst_target_vectors_deleted"] == supersedes
