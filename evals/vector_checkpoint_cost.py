"""Measure vector dirty-set and checkpoint costs through the application on a disposable store.

Usage: python -m evals.vector_checkpoint_cost --entries 26000 260000 [--dims 768] [--output FILE]
       python -m evals.vector_checkpoint_cost --provider onnx --entries 1000  # real-model spot check

Per size: seeds a throwaway SQLite store, starts the application in-process
with a deterministic embedding provider (model cost excluded), and keeps two
scheduled foreground loads running through the HTTP entry points: Relay sends
(``POST /relay/messages``) and history searches (``POST /query``). Latency
counts from each request's scheduled start, so a stall before a request starts
still counts. Phases: bootstrap rebuild, idle baseline, growth replay, forced
checkpoint and replay under extra concurrent searches. Reports samples,
p50/p95/p99/max per phase, CPU, peak RSS, idle reconcile cycle, insert trigger
overhead, verified load, replay throughput and disk writes. Never touches the
installed service or its data.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import statistics
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import numpy as np

# Busier than observed use, but below service time under load, so a queue cannot grow without bound.
CHECKPOINT_REPEATS = 6
RELAY_PERIOD_S = 0.25
SEARCH_PERIOD_S = 0.5
SCOPE = {"container_ref": "git:example.test/vector-cost"}


def rss_bytes() -> int:
    if sys.platform == "win32":
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                (name, ctypes.c_size_t) for name in (
                    "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                    "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE  # A pointer-sized pseudo-handle.
        kernel32.GetCurrentProcess.argtypes = []
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        counters = Counters(cb=ctypes.sizeof(Counters))
        if not psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            raise ctypes.WinError(ctypes.get_last_error())
        return counters.WorkingSetSize
    with open("/proc/self/statm") as handle:
        return int(handle.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")


class Provider:
    def __init__(self, dims: int) -> None:
        self.dims = dims

    def embed(self, texts, **kwargs):
        rng = np.random.default_rng(len(texts))
        return rng.random((len(texts), self.dims), dtype=np.float32).tolist()

    def dimensions(self) -> int:
        return self.dims

    def model_name(self) -> str:
        return "cost-model"


def percentiles(samples: list[float]) -> dict:
    data = sorted(samples) or [0.0]
    pick = lambda q: round(data[min(len(data) - 1, int(q * len(data)))], 2)  # noqa: E731
    return {"n": len(samples), "p50_ms": pick(0.5), "p95_ms": pick(0.95), "p99_ms": pick(0.99),
            "max_ms": round(data[-1], 2)}


class Scheduled:
    """Run ``call`` at fixed times; latency counts from the scheduled start, service from the actual start."""

    def __init__(self, call, period: float) -> None:
        self.call, self.period = call, period
        self.samples: list[tuple[float, float, float]] = []  # (scheduled time, latency ms, service ms)
        self.failures = 0
        self.busy = False  # A call is in flight.
        self.stop, self.paused, self.restart = threading.Event(), threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self) -> None:
        due = time.perf_counter()
        while not self.stop.is_set():
            if self.restart.is_set():  # A new phase starts its schedule fresh: no backlog carried over.
                self.restart.clear()
                due = max(due, time.perf_counter())
            delay = due - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            if not self.paused.is_set():
                self.busy = True
                started = time.perf_counter()
                try:
                    ok = self.call()
                except Exception:
                    ok = False
                done = time.perf_counter()
                self.busy = False
                self.failures += not ok
                self.samples.append((due, (done - due) * 1000, (done - started) * 1000))
            due += self.period

    def window(self, start: float, end: float) -> dict:
        """Requests whose scheduled-to-done span overlaps the window."""
        return self.windows([(start, end)])

    def windows(self, spans: list[tuple[float, float]]) -> dict:
        """Requests whose scheduled-to-done span overlaps any of the windows."""
        hits = [(ms, service) for due, ms, service in self.samples
                if any(due < end and due + ms / 1000 >= start for start, end in spans)]
        return {**percentiles([ms for ms, _ in hits]),
                "service": percentiles([service for _, service in hits])}


class Phase:
    """Record a window's wall time, process CPU and peak RSS while the scheduled loads run."""

    def __init__(self, loads: dict[str, Scheduled]) -> None:
        self.loads = loads
        self.stop = threading.Event()

    def __enter__(self):
        for load in self.loads.values():
            load.restart.set()
        self.base_rss = self.peak = rss_bytes()
        self.sampler = threading.Thread(target=self.sample, daemon=True)
        self.sampler.start()
        self.cpu, self.start = time.process_time(), time.perf_counter()
        return self

    def sample(self) -> None:
        while not self.stop.is_set():
            self.peak = max(self.peak, rss_bytes())
            time.sleep(0.005)

    def __exit__(self, *exc):
        self.end = time.perf_counter()
        cpu = time.process_time() - self.cpu
        self.stop.set()
        self.sampler.join()
        self.result = {
            "seconds": round(self.end - self.start, 3), "cpu_seconds": round(cpu, 3),
            "cores_used": round(cpu / max(self.end - self.start, 1e-9), 2),
            "peak_rss_delta_mb": round(max(0, self.peak - self.base_rss) / 2**20, 1),
            **{name: load.window(self.start, self.end) for name, load in self.loads.items()},
        }


def insert_rows(storage, count: int, *, prefix: str, per_commit: int = 50000) -> None:
    """Insert history items and their vector rows, so searches hydrate real results.

    Seeding uses large transactions; measured phases use small ones, like real writers.
    """
    raw = storage._engine.raw_connection()
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        for start in range(0, count, per_commit):
            ids = [str(uuid.uuid4()) for _ in range(min(per_commit, count - start))]
            raw.executemany(
                "INSERT INTO source_items (id, source_type, source_id, content_type, content, role, container_ref, "
                "visibility, processing_status, processing_attempts, created_at, occurred_at) "
                "VALUES (?, 'agent_conversation', ?, 'text/plain', ?, 'user', ?, 'private', 'completed', 0, ?, ?)",
                [(entry_id, entry_id, f"{prefix} {entry_id} " + "x" * 560, SCOPE["container_ref"], now, now)
                 for entry_id in ids],
            )
            raw.executemany(
                "INSERT INTO index_entries (id, target_kind, target_id, index_type, text_view, text_view_name, "
                "provider_name, provider_version) VALUES (?, 'source_item', ?, 'vector', ?, 'v', 'p', '1')",
                [(entry_id, entry_id, f"{prefix} {entry_id} " + "x" * 560) for entry_id in ids],
            )
            raw.commit()
    finally:
        raw.close()


def paired_trigger_cost(root: Path, entries: int, dims: int) -> dict:
    """Insert cost with and without the vector triggers on two matched disposable stores.

    Both stores get the same seed; the trigger store's dirty set is then trimmed as a
    checkpoint would leave it, and the other store's triggers are dropped. Samples
    alternate order (A,B then B,A), with the same transaction shape and durability.
    """
    from sqlalchemy import text

    from storage.sqlite import SQLiteStorageProvider

    stores = {}
    for name in ("with_trigger", "without_trigger"):
        (root / name).mkdir(parents=True)
        config = build_config(f"sqlite:///{root / name / 'cost.db'}", root / name / "index", dims, "deterministic")
        stores[name] = SQLiteStorageProvider(database_url=config.sqlite_url,
                                             relay_database_url=config.resolved_relay_sqlite_url)
        insert_rows(stores[name], entries, prefix="seed")
    with stores["with_trigger"]._engine.begin() as connection:
        connection.execute(text("DELETE FROM vector_dirty"))  # As a checkpoint leaves it.
    with stores["without_trigger"]._engine.begin() as connection:
        connection.execute(text("DROP TRIGGER trg_vector_dirty_insert"))
        connection.execute(text("DROP TRIGGER trg_vector_dirty_delete"))
    result = {}
    try:
        for shape, rows, rounds in (("single_row_txn", 1, 300), ("batch_100_txn", 100, 30)):
            samples = {name: [] for name in stores}
            for name in stores:  # Warm-up.
                insert_rows(stores[name], rows, prefix="warm", per_commit=rows)
            for i in range(rounds):
                for name in (("with_trigger", "without_trigger") if i % 2 == 0 else ("without_trigger", "with_trigger")):
                    started = time.perf_counter()
                    insert_rows(stores[name], rows, prefix="probe", per_commit=rows)
                    samples[name].append((time.perf_counter() - started) * 1000)
            stats = {name: {"median_ms": round(statistics.median(v), 4),
                            "p95_ms": round(sorted(v)[int(0.95 * len(v))], 4), "n": len(v)}
                     for name, v in samples.items()}
            stats["median_delta_ms"] = round(stats["with_trigger"]["median_ms"]
                                             - stats["without_trigger"]["median_ms"], 4)
            stats["median_delta_ms_per_row"] = round(stats["median_delta_ms"] / rows, 4)
            result[shape] = stats
    finally:
        for store in stores.values():
            store._engine.dispose()
    return result


def wait_until(predicate, timeout: float) -> float:
    started = time.perf_counter()
    while not predicate():
        if time.perf_counter() - started > timeout:
            raise TimeoutError("condition not reached")
        time.sleep(0.02)
    return time.perf_counter() - started


def build_config(db_url: str, index_path: Path, dims: int, provider: str):
    from app.config import AppConfig, EmbeddingProviderConfig, SemanticPackageConfig
    from storage.vector_index import VectorIndexConfig

    return AppConfig(
        storage_backend="sqlite", sqlite_url=db_url, default_use_case="demo_agent_memory",
        semantic_packages={"demo_agent_memory": SemanticPackageConfig(
            name="demo_agent_memory", implementation="demo_agent_memory", enabled=True)},
        vector_index=VectorIndexConfig(enabled=True, index_path=str(index_path), embedding_provider="cost",
                                       min_similarity=0.0),
        # "onnx" is the production provider and model (downloaded once into the Hugging Face cache).
        embedding_providers={"cost": EmbeddingProviderConfig(
            name="cost", kind="onnx", model="" if provider == "onnx" else "cost-model", dimensions=dims)},
    )


def build_app(config, dims: int, provider: str):
    import app.dependencies as dependencies
    from app.main import create_app

    if provider == "deterministic":
        stub = Provider(dims)
        dependencies.build_embedding_provider = lambda config, *, provider_name: stub
    dependencies.schedule_codex_relay_wake = lambda *args, **kwargs: None
    return create_app(config)


DIAG_RELAY_PERIOD_S, DIAG_SEARCH_PERIOD_S = 1.0, 4.0  # Sustainable on a hosted Windows runner.
DIAG_EXCESS_MS, DIAG_EXCESS_RATIO, DIAG_MIN_BLOCKS = 25.0, 0.5, 5  # Prespecified meaningful excess.
DIAG_MIN_OVERLAP = 20  # Relay calls overlapping a flush needed for the overlap test.


def _drain(loads: dict) -> None:
    """Pause the loads and wait until no call is in flight: windows start and end with nothing pending."""
    for load in loads.values():
        load.paused.set()
    while any(load.busy for load in loads.values()):
        time.sleep(0.01)


def _resume(loads: dict) -> None:
    for load in loads.values():
        load.restart.set()
        load.paused.clear()


def _calls(load: Scheduled, start: float, end: float) -> list[tuple[float, float, float]]:
    """(started, done, service ms) for calls due inside the window."""
    return [(due + (ms - service) / 1000, due + ms / 1000, service)
            for due, ms, service in load.samples if start <= due < end]


def _fsync_probe(path: Path) -> float:
    started = time.perf_counter()
    with open(path, "wb") as handle:
        handle.write(b"x" * 4096)
        handle.flush()
        os.fsync(handle.fileno())
    return (time.perf_counter() - started) * 1000


def diagnose_checkpoint(index, loads: dict, scratch: Path) -> dict:
    """Paired no-write (A) / buffered-write (B) / paced-fsync (C) windows in all six orders.

    A reference paced write sets every window's duration and B's sleep pattern. Loads drain
    at each boundary; after each window a 4 KiB fsync probe must return to its reference
    level before the next one (carry-over control), else attribution is inconclusive.
    """
    import itertools

    import storage.vector_index as vim

    scratch.mkdir(parents=True, exist_ok=True)
    probe_file = scratch / "probe.bin"
    real_fsync = vim._fsync
    flushes: list[tuple[float, float]] = []  # (start, end) of each fsync in the current window

    def timed_fsync(fd):
        started = time.perf_counter()
        real_fsync(fd)
        flushes.append((started, time.perf_counter()))

    def paced_write(name: str) -> float:
        snapshot = index.capture()
        started = time.perf_counter()
        vim.write_generation(scratch, name, snapshot)
        return time.perf_counter() - started

    def settle(files: list[Path]) -> dict:
        started, probes = time.perf_counter(), []
        while time.perf_counter() - started < 60.0:
            probes.append(_fsync_probe(probe_file))
            if len(probes) >= 5 and statistics.median(probes[-5:]) <= 1.5 * probe_ref:
                break
            time.sleep(0.2)
        for path in files:
            path.unlink(missing_ok=True)
        return {"seconds": round(time.perf_counter() - started, 2), "first_probe_ms": round(probes[0], 2),
                "settled": statistics.median(probes[-5:]) <= 1.5 * probe_ref}

    _drain(loads)
    probe_ref = statistics.median(_fsync_probe(probe_file) for _ in range(20))
    # Reference paced write (loads paused): sets the A duration and B's sleep pattern.
    vim._fsync = timed_fsync
    try:
        reference_seconds = paced_write("reference")
    finally:
        vim._fsync = real_fsync
    reference_flushes = [end - start for start, end in flushes]
    reference_settle = settle(list(scratch.glob("reference.*")))

    # Calibration: 60 s no-write at the diagnostic schedule; offered = due events in the window.
    _resume(loads)
    start = time.perf_counter()
    time.sleep(60.0)
    end = time.perf_counter()
    _drain(loads)
    calibration = {}
    for name, load in loads.items():
        calls = _calls(load, start, end)
        offered = len(calls)  # Every due event runs (one caller thread); drained, so all completed.
        on_time = sum(done <= end for _, done, _ in calls)
        lat = [ms for due, ms, _ in load.samples if start <= due < end]
        calibration[name] = {"offered": offered, "completed_in_window": on_time,
                             "latency": percentiles(lat), "service": percentiles([c[2] for c in calls])}
    relay_cal = calibration["relay"]
    sustainable = (relay_cal["completed_in_window"] >= relay_cal["offered"] - 1
                   and relay_cal["latency"]["p95_ms"] <= 1.5 * max(relay_cal["service"]["p95_ms"], 1.0)
                   and calibration["search"]["completed_in_window"] >= calibration["search"]["offered"] - 1)
    result = {"schedule": {"relay_period_s": DIAG_RELAY_PERIOD_S, "search_period_s": DIAG_SEARCH_PERIOD_S},
              "probe_reference_ms": round(probe_ref, 2), "reference_write_seconds": round(reference_seconds, 2),
              "reference_flush_ms": percentiles([f * 1000 for f in reference_flushes]),
              "reference_settle": reference_settle, "calibration": calibration, "sustainable": sustainable}
    if not sustainable:
        result["verdict"] = "runner not sustainable at the diagnostic schedule; no attribution"
        return result

    windows = []
    for block, order in enumerate(itertools.permutations("ABC")):
        for arm in order:
            flushes.clear()
            name = f"w{block}{arm}"
            if arm == "B":
                durations = itertools.cycle(reference_flushes)
                vim._fsync = lambda fd: time.sleep(next(durations))  # Same pacing, no flush.
            elif arm == "C":
                vim._fsync = timed_fsync
            _resume(loads)
            start = time.perf_counter()
            try:
                if arm == "A":
                    time.sleep(reference_seconds)
                else:
                    paced_write(name)
            finally:
                vim._fsync = real_fsync
            end = time.perf_counter()
            _drain(loads)
            entry = {"block": block, "arm": arm, "start": start, "end": end, "seconds": round(end - start, 2),
                     "flushes": list(flushes) if arm == "C" else []}
            entry["settle"] = settle(list(scratch.glob(f"{name}.*")))
            for load_name, load in loads.items():
                calls = _calls(load, start, end)
                entry[load_name] = {"n": len(calls), "service_ms": [round(c[2], 2) for c in calls],
                                    "calls": [(round(a - start, 4), round(b - start, 4)) for a, b, _ in calls]}
            windows.append(entry)

    def mean(values):
        return statistics.fmean(values) if values else float("nan")

    by_block = {}
    for w in windows:
        by_block.setdefault(w["block"], {})[w["arm"]] = mean(w["relay"]["service_ms"])
    def excess(arm):
        valid = [b for b in by_block.values() if b[arm] == b[arm] and b["A"] == b["A"]]  # Both arms have calls.
        hits = [b[arm] - b["A"] >= max(DIAG_EXCESS_MS, DIAG_EXCESS_RATIO * b["A"]) for b in valid]
        return {"blocks_with_excess": sum(hits), "blocks_with_calls": len(valid),
                "repeatable": sum(hits) >= DIAG_MIN_BLOCKS,
                "per_block_mean_ms": [(round(b["A"], 2), round(b[arm], 2)) for b in by_block.values()]}
    paired = {"C_vs_A": excess("C"), "B_vs_A": excess("B")}

    overlap, clear = [], []
    for w in windows:
        if w["arm"] != "C":
            continue
        spans = [(a - w["start"], b - w["start"]) for a, b in w["flushes"]]
        for (a, b), service in zip(w["relay"]["calls"], w["relay"]["service_ms"]):
            (overlap if any(a < fe and b > fs for fs, fe in spans) else clear).append(service)
    overlap_test = {"overlapping": percentiles(overlap), "not_overlapping": percentiles(clear)}
    overlap_test["meaningful"] = (len(overlap) >= DIAG_MIN_OVERLAP and len(clear) >= DIAG_MIN_OVERLAP
                                  and statistics.median(overlap) - statistics.median(clear) >= DIAG_EXCESS_MS)
    overlap_test["sufficient"] = len(overlap) >= DIAG_MIN_OVERLAP and len(clear) >= DIAG_MIN_OVERLAP

    pooled = {}
    for arm in "ABC":
        arm_windows = [w for w in windows if w["arm"] == arm]
        pooled[arm] = {name: {"service": percentiles([s for w in arm_windows for s in w[name]["service_ms"]]),
                              "per_window_n": [w[name]["n"] for w in arm_windows],
                              "per_window_max_ms": [max(w[name]["service_ms"], default=0) for w in arm_windows]}
                       for name in loads}
    carry_over_ok = all(w["settle"]["settled"] for w in windows)
    if not carry_over_ok:
        verdict = "inconclusive: carry-over control failed (a probe did not return to reference)"
    elif min(paired["C_vs_A"]["blocks_with_calls"], paired["B_vs_A"]["blocks_with_calls"]) < 6:
        verdict = "inconclusive: a paired block has a window without Relay calls"
    elif not overlap_test["sufficient"]:
        verdict = "inconclusive: too few Relay calls overlapping or clear of flushes"
    elif paired["C_vs_A"]["repeatable"] and not paired["B_vs_A"]["repeatable"] and overlap_test["meaningful"]:
        verdict = "fsync of full-file writes repeatably implicated"
    elif paired["C_vs_A"]["repeatable"] and paired["B_vs_A"]["repeatable"]:
        verdict = "write volume or page cache implicated (buffered writes also slow Relay)"
    elif not paired["C_vs_A"]["repeatable"] and not paired["B_vs_A"]["repeatable"]:
        verdict = "no repeatable Relay excess from checkpoint writes at this schedule"
    else:
        verdict = "inconclusive: inconsistent evidence"
    result.update({"windows": windows, "paired_relay": paired, "relay_flush_overlap": overlap_test,
                   "pooled_by_arm": pooled, "carry_over_ok": carry_over_ok, "verdict": verdict})
    return result


def measure(entries: int, dims: int, root: Path, provider: str = "deterministic", diagnose: bool = False) -> dict:
    from starlette.testclient import TestClient

    from storage.sqlite import SQLiteStorageProvider
    from storage.vector_index import VectorIndex, generation_dir

    result: dict = {"entries": entries, "dims": dims, "provider": provider}
    index_path = root / "index"
    config = build_config(f"sqlite:///{root / 'cost.db'}", index_path, dims, provider)
    seed = SQLiteStorageProvider(database_url=config.sqlite_url,
                                 relay_database_url=config.resolved_relay_sqlite_url)
    started = time.perf_counter()
    insert_rows(seed, entries, prefix="seed")
    result["seed_seconds"] = round(time.perf_counter() - started, 2)
    seed._engine.dispose()
    result["insert_txn_ms"] = paired_trigger_cost(root / "trigger-pair", entries, dims)

    rng = np.random.default_rng(1)
    with TestClient(build_app(config, dims, provider)) as client:
        service = client.app.state.pallium_service
        storage, holder = service._storage, service._index_holder
        for runtime, session in (("codex", "cost-sender"), ("claude-code", "cost-receiver")):
            client.post("/relay/turn", json={"runtime": runtime, "session_ref": session, **SCOPE})

        def relay() -> bool:
            return client.post("/relay/messages", json={
                "sender_runtime": "codex", "sender_session_ref": "cost-sender",
                "recipient": "claude-code:cost-receiver", "payload": "cost probe", **SCOPE,
            }).status_code == 200

        def search() -> bool:
            response = client.post("/query", json={
                "text": f"seed probe {rng.integers(10**6)}", "limit": 5, "source_only": True, "visibility": "private",
                **SCOPE,
            })
            return response.status_code == 200 and bool(response.json().get("results"))

        periods = (DIAG_RELAY_PERIOD_S, DIAG_SEARCH_PERIOD_S) if diagnose else (RELAY_PERIOD_S, SEARCH_PERIOD_S)
        loads = {"relay": Scheduled(relay, periods[0]), "search": Scheduled(search, periods[1])}
        for load in loads.values():
            load.thread.start()
        try:
            coordinator = client.app.state._rebuild_coordinator
            with Phase(loads) as phase:
                wait_until(lambda: (coordinator.status() or {}).get("status") == "completed", 3600)
            result["rebuild"] = phase.result
            index = holder.index
            base = index.entry_count()
            assert base == entries, base
            if diagnose:
                result["diagnostic"] = diagnose_checkpoint(index, loads, root / "diagnostic")
                return result

            with Phase(loads) as phase:
                time.sleep(20.0)  # Long enough for a sample count comparable to the checkpoint windows.
            result["baseline"] = phase.result

            embedder = service._vector_embedder
            for load in loads.values():
                load.paused.set()
            time.sleep(1.0)
            idle, idle_cpu = [], []
            for _ in range(300):
                started, cpu = time.perf_counter(), time.thread_time()
                embedder.reconcile()
                idle.append((time.perf_counter() - started) * 1000)
                idle_cpu.append((time.thread_time() - cpu) * 1000)
            # Wall time includes waiting for other threads; thread CPU time is the cycle's own cost.
            result["idle_cycle_ms"] = {"median": round(statistics.median(idle), 4),
                                       "p99": round(sorted(idle)[296], 4),
                                       "thread_cpu_median": round(statistics.median(idle_cpu), 4)}
            for load in loads.values():
                load.paused.clear()

            growth = entries // 8 + 1000  # Crosses the matrix's growth step.
            capacity = len(index._view.matrix)
            with Phase(loads) as phase:
                insert_rows(storage, growth, prefix="growth", per_commit=100)
                wait_until(lambda: index.entry_count() == base + growth, 3600)
            assert len(index._view.matrix) > capacity, "growth step not exercised"
            result["growth_replay"] = {**phase.result, "rows": growth,
                                       "rows_per_second": round(growth / phase.result["seconds"], 1)}

            import storage.vector_index as vector_index_module
            flushes, real_fsync = [], vector_index_module._fsync

            def timed_fsync(fd):
                started = time.perf_counter()
                real_fsync(fd)
                flushes.append((time.perf_counter() - started) * 1000)

            vector_index_module._fsync = timed_fsync
            spans, windows = [], []
            try:
                for repeat in range(CHECKPOINT_REPEATS):  # Bounded windows, one change before each.
                    before = index.entry_count()
                    insert_rows(storage, 1, prefix=f"checkpoint{repeat}", per_commit=1)
                    wait_until(lambda: index.entry_count() > before, 600)
                    with Phase(loads) as phase:
                        published = service.checkpoint_vector_index()
                    assert published
                    spans.append((phase.start, phase.end))
                    windows.append(phase.result)
                    time.sleep(2.0)
            finally:
                vector_index_module._fsync = real_fsync
            gen_files = list(generation_dir(index_path).glob(f"{index.generation}.*"))
            snapshot_bytes = sum(path.stat().st_size for path in gen_files)
            result["checkpoint"] = {
                "repeats": CHECKPOINT_REPEATS, "seconds": [w["seconds"] for w in windows],
                "cpu_seconds": [w["cpu_seconds"] for w in windows],
                "peak_rss_delta_mb": max(w["peak_rss_delta_mb"] for w in windows),
                **{name: load.windows(spans) for name, load in loads.items()},
                "snapshot_mb": round(snapshot_bytes / 2**20, 1),
                "fsync_ms": {**percentiles(flushes), "total": round(sum(flushes), 1)},
            }

            # Provider tax alone: the same embedding load with no index work, to separate it from replay.
            # Real model only: the deterministic stub's cost is Python list building, not representative.
            model, texts = embedder._embedding_provider, [f"seed tax {i} " + "x" * 560 for i in range(256)]
            with Phase(loads if provider == "onnx" else {}) as phase:
                embedded, deadline = 0, time.perf_counter() + min(60.0, result["growth_replay"]["seconds"])
                while time.perf_counter() < deadline:
                    model.embed(texts, mode="passage")
                    embedded += len(texts)
            result["provider_only"] = {**phase.result, "rows": embedded,
                                       "rows_per_second": round(embedded / phase.result["seconds"], 1)}

            stop_extra = threading.Event()

            def hammer() -> None:
                while not stop_extra.is_set():
                    search()

            extra = [threading.Thread(target=hammer, daemon=True) for _ in range(2)]
            lock_waits = []
            real_lock = index._mutation_lock

            class TimedLock:
                def __enter__(self):
                    started = time.perf_counter()
                    real_lock.acquire()
                    lock_waits.append((time.perf_counter() - started) * 1000)

                def __exit__(self, *exc):
                    real_lock.release()

            index._mutation_lock = TimedLock()
            for thread in extra:
                thread.start()
            try:
                with Phase(loads) as quiet:
                    time.sleep(5.0)
                before = index.entry_count()
                with Phase(loads) as phase:
                    insert_rows(storage, 1000, prefix="concurrent", per_commit=100)
                    wait_until(lambda: index.entry_count() == before + 1000, 3600)
                    published = service.checkpoint_vector_index()
            finally:
                stop_extra.set()
                for thread in extra:
                    thread.join()
                index._mutation_lock = real_lock
            assert published
            result["concurrent_search_baseline"] = quiet.result
            result["concurrent_search"] = {**phase.result, "extra_search_threads": 2,
                                           "mutation_lock_wait": percentiles(lock_waits)}
        finally:
            for load in loads.values():
                load.stop.set()
                load.thread.join()
        result["foreground_failures"] = {name: load.failures for name, load in loads.items()}
        state = storage.vector_state()

    with Phase({}) as phase:
        loaded = VectorIndex.load_generation(generation_dir(index_path), state["gen"], state["gen_meta"])
    result["verified_load"] = {key: phase.result[key] for key in ("seconds", "cpu_seconds", "peak_rss_delta_mb")}
    del loaded

    from core.vector_embed import CHECKPOINT_INTERVAL_SECONDS, DAILY_WRITE_BUDGET_BYTES
    spacing = max(CHECKPOINT_INTERVAL_SECONDS, snapshot_bytes * 86400 / DAILY_WRITE_BUDGET_BYTES)
    rate = result["growth_replay"]["rows_per_second"]
    result["disk_and_backlog"] = {
        "snapshot_mb": round(snapshot_bytes / 2**20, 1),
        "min_checkpoint_spacing_seconds": round(spacing),
        "checkpoint_writes_per_day_max_mb": round(snapshot_bytes / 2**20 * 86400 / spacing, 1),
        "per_clean_shutdown_mb": round(snapshot_bytes / 2**20, 1),
        "per_rebuild_mb_progress_plus_publish": round(
            snapshot_bytes / 2**20 * (1 + result["rebuild"]["seconds"] // 600), 1),
        # Rows written during one spacing that a forced kill leaves to replay, and the replay time.
        "replay_backlog_at": {f"{per_hour}_rows_per_hour": {
            "rows": round(per_hour * spacing / 3600), "replay_seconds": round(per_hour * spacing / 3600 / rate, 1),
        } for per_hour in (100, 1000, 10000)},
    }
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--entries", type=int, nargs="+", default=[26000, 260000])
    parser.add_argument("--dims", type=int, default=768)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--provider", choices=["deterministic", "onnx"], default="deterministic")
    parser.add_argument("--diagnose-checkpoint", action="store_true",
                        help="Paired no-write / buffered / paced-fsync windows instead of the cost phases")
    args = parser.parse_args(argv)
    results = []
    for entries in args.entries:
        with tempfile.TemporaryDirectory(prefix="vector-cost-", ignore_cleanup_errors=True) as tmp:
            results.append(measure(entries, args.dims, Path(tmp), args.provider, args.diagnose_checkpoint))
            print(json.dumps(results[-1]), flush=True)
    report = {"platform": sys.platform, "python": sys.version.split()[0], "cpus": os.cpu_count(),
              "results": results}
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
