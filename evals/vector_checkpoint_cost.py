"""Measure the vector dirty-set and checkpoint costs on a disposable store.

Usage: python -m evals.vector_checkpoint_cost --entries 26000 260000 [--dims 768]

Builds a throwaway SQLite store and index per size with a deterministic
provider (embedding model cost excluded), then reports JSON with: trigger
overhead per insert, idle replay cycle, checkpoint time/CPU/bytes/peak memory,
lock hold during capture, foreground probe latency (p50/p95/p99) at baseline
and during checkpoint and rebuild, verified load time, replay of 1k/10k dirty
rows, and rebuild time. Never touches the installed service or its data.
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


def rss_bytes() -> int:
    if sys.platform == "win32":
        class Counters(ctypes.Structure):
            _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong)] + [
                (name, ctypes.c_size_t) for name in (
                    "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                    "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]
        counters = Counters(cb=ctypes.sizeof(Counters))
        ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.windll.kernel32.GetCurrentProcess(),
                                                 ctypes.byref(counters), counters.cb)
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


class Probe:
    """Foreground stand-in: a tiny search plus Python work every millisecond."""

    def __init__(self, holder, dims: int) -> None:
        self.holder, self.query = holder, np.random.default_rng(1).random(dims, dtype=np.float32).tolist()
        self.samples: list[float] = []
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self) -> None:
        while not self.stop.is_set():
            started = time.perf_counter()
            index = self.holder.index
            if index is not None:
                index.search(self.query, 5)
            self.samples.append((time.perf_counter() - started) * 1000)
            time.sleep(0.001)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join()

    def summary(self) -> dict:
        data = sorted(self.samples) or [0.0]
        pick = lambda q: round(data[min(len(data) - 1, int(q * len(data)))], 3)  # noqa: E731
        return {"n": len(self.samples), "p50_ms": pick(0.5), "p95_ms": pick(0.95), "p99_ms": pick(0.99),
                "max_ms": round(data[-1], 3)}


def peak_rss_during(fn):
    peak, stop = [rss_bytes()], threading.Event()

    def sample():
        while not stop.is_set():
            peak[0] = max(peak[0], rss_bytes())
            time.sleep(0.005)

    sampler = threading.Thread(target=sample, daemon=True)
    base = rss_bytes()
    sampler.start()
    try:
        result = fn()
    finally:
        stop.set()
        sampler.join()
    return result, max(0, peak[0] - base)


def insert_rows(storage, count: int, *, prefix: str) -> list[str]:
    ids = [str(uuid.uuid4()) for _ in range(count)]
    raw = storage._engine.raw_connection()
    try:
        raw.executemany(
            "INSERT INTO index_entries (id, target_kind, target_id, index_type, text_view, text_view_name, "
            "provider_name, provider_version) VALUES (?, 'source_item', ?, 'vector', ?, 'v', 'p', '1')",
            [(entry_id, entry_id, f"{prefix} {entry_id} " + "x" * 560) for entry_id in ids],
        )
        raw.commit()
    finally:
        raw.close()
    return ids


def single_insert_ms(storage, samples: int = 300) -> float:
    raw = storage._engine.raw_connection()
    times = []
    try:
        for _ in range(samples):
            entry_id = str(uuid.uuid4())
            started = time.perf_counter()
            raw.execute(
                "INSERT INTO index_entries (id, target_kind, target_id, index_type, text_view, text_view_name, "
                "provider_name, provider_version) VALUES (?, 'source_item', ?, 'vector', ?, 'v', 'p', '1')",
                (entry_id, entry_id, "probe " + "x" * 590),
            )
            raw.commit()
            times.append((time.perf_counter() - started) * 1000)
    finally:
        raw.close()
    return statistics.median(times)


def measure(entries: int, dims: int, root: Path) -> dict:
    from core.rebuild_coordinator import RebuildCoordinator
    from core.vector_embed import VectorEmbedder
    from core.vector_index_holder import VectorIndexHolder
    from storage.sqlite import SQLiteStorageProvider
    from storage.vector_index import VectorIndex, generation_dir

    result: dict = {"entries": entries, "dims": dims}
    storage = SQLiteStorageProvider(f"sqlite:///{root / 'cost.db'}")
    provider = Provider(dims)
    index_path = root / "index.usearch"
    holder = VectorIndexHolder(None, generation_dir=generation_dir(index_path))

    started = time.perf_counter()
    insert_rows(storage, entries, prefix="seed")
    result["seed_seconds"] = round(time.perf_counter() - started, 2)
    with_trigger = single_insert_ms(storage)
    with storage._engine.begin() as connection:
        connection.exec_driver_sql("DROP TRIGGER trg_vector_dirty_insert")
    without_trigger = single_insert_ms(storage)
    storage._ensure_vector_state()
    result["insert_txn_ms"] = {"with_trigger": round(with_trigger, 4), "without_trigger": round(without_trigger, 4),
                               "trigger_overhead_ms": round(with_trigger - without_trigger, 4)}

    # Rebuild from SQLite (bootstrap path), with the foreground probe running.
    coordinator = RebuildCoordinator(
        storage=storage, embedding_provider=provider, index_holder=holder, index_path=index_path,
        target_model_name=provider.model_name(), target_dimensions=dims, target_schema_version=1,
        reason="cost", batch_size=512,
    )
    with Probe(holder, dims) as probe:
        cpu = time.process_time()
        started = time.perf_counter()
        _, rss = peak_rss_during(coordinator.run_sync)
        result["rebuild"] = {"seconds": round(time.perf_counter() - started, 2),
                             "cpu_seconds": round(time.process_time() - cpu, 2),
                             "peak_rss_delta_mb": round(rss / 2**20, 1), "probe": probe.summary()}
    assert coordinator.status()["status"] == "completed", coordinator.status()
    index = holder.index
    embedder = VectorEmbedder(storage, provider, index_holder=holder, checkpoint_interval=10**9)

    idle = []
    for _ in range(300):
        started = time.perf_counter()
        embedder.reconcile()
        idle.append((time.perf_counter() - started) * 1000)
    result["idle_cycle_ms"] = {"median": round(statistics.median(idle), 4), "p99": round(sorted(idle)[296], 4)}

    with Probe(holder, dims) as probe:
        time.sleep(1.0)
    baseline = probe.summary()

    insert_rows(storage, 1, prefix="change")
    embedder.reconcile()
    lock_hold = []
    real_capture = index.capture

    def timed_capture():
        started = time.perf_counter()
        snapshot = real_capture()
        lock_hold.append((time.perf_counter() - started) * 1000)
        return snapshot

    index.capture = timed_capture
    with Probe(holder, dims) as probe:
        cpu = time.process_time()
        started = time.perf_counter()
        published, rss = peak_rss_during(lambda: embedder.checkpoint(force=True))
        elapsed = time.perf_counter() - started
    assert published
    gen_files = list(generation_dir(index_path).glob(f"{index.generation}.*"))
    snapshot_bytes = sum(path.stat().st_size for path in gen_files)
    result["checkpoint"] = {
        "seconds": round(elapsed, 3), "cpu_seconds": round(time.process_time() - cpu, 3),
        "capture_ms_incl_idmap": round(lock_hold[0], 1), "snapshot_mb": round(snapshot_bytes / 2**20, 1),
        "peak_rss_delta_mb": round(rss / 2**20, 1), "probe_baseline": baseline, "probe_during": probe.summary(),
    }
    state = storage.vector_state()
    started = time.perf_counter()
    loaded, rss = peak_rss_during(lambda: VectorIndex.load_generation(generation_dir(index_path), state["gen"],
                                                                      state["gen_meta"]))
    result["verified_load"] = {"seconds": round(time.perf_counter() - started, 2),
                               "peak_rss_delta_mb": round(rss / 2**20, 1)}
    del loaded

    for changes in (1000, 10000):
        insert_rows(storage, changes, prefix=f"replay{changes}")
        started = time.perf_counter()
        applied = embedder.reconcile()
        result[f"replay_{changes}_seconds"] = round(time.perf_counter() - started, 2)
        assert applied == changes, applied

    # Forced-kill orphan exposure: a kill lands in a write window with this probability per kill.
    interval = 1800.0
    result["orphan_per_forced_kill"] = {
        "checkpoint_write_window_fraction": round(elapsed / interval, 6),
        "expected_orphan_mb": round(snapshot_bytes / 2**20 * elapsed / interval, 3),
        "worst_case_orphan_mb": round(snapshot_bytes / 2**20, 1),
    }
    result["disk_writes_per_day_max_mb"] = round(snapshot_bytes / 2**20 * 86400 / interval, 1)
    storage._engine.dispose()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--entries", type=int, nargs="+", default=[26000, 260000])
    parser.add_argument("--dims", type=int, default=768)
    args = parser.parse_args(argv)
    results = []
    for entries in args.entries:
        with tempfile.TemporaryDirectory(prefix="vector-cost-") as tmp:
            results.append(measure(entries, args.dims, Path(tmp)))
            print(json.dumps(results[-1]), flush=True)
    print("VECTOR_COST_RESULTS " + json.dumps({"platform": sys.platform, "python": sys.version.split()[0],
                                                "results": results}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
