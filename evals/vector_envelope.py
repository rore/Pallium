"""Growth-envelope benchmark for the vector index on disposable stores (never the installed service).

Usage:
  python evals/vector_envelope.py c1 --main-src DIR --candidate-src DIR --output FILE [--entries 26000]
  python evals/vector_envelope.py c23 --output FILE [--entries 260000]

c1: matched main-vs-candidate segments (M P P M) on one runner. Each segment is a fresh
process importing one head (``--src`` first on ``sys.path``), with a fresh seeded store,
a quiet baseline and matched snapshot windows: in main an ordinary vector write, which
saves the index; in the candidate the same write followed by the explicit checkpoint
path (the real generation write and commit). Each window records proof of the write.

c23: candidate only, one seeded store and app: quiet baseline, size-only snapshot windows,
drain, steady 10x load with residual tracing, an overload burst and drain, a quiescence
check, idle cost, then a crash arm in child processes (kill during a checkpoint write and
during shadow progress, each verified after restart).

Workload: a synthetic proxy rate per hour (PROXY_PER_HOUR, times --load-factor) of Relay
sends with recipient pickup and ACK, explicit memory writes (vector additions), supersedes
removed by the normal retention pass (vector removals; the pass runs with its clock
advanced past the superseded TTL, labelled), and searches. Probes are amplified sampling
for latency percentiles and are reported separately from the workload.
"""
from __future__ import annotations

import argparse
import ctypes
import datetime as dt
import json
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zlib
from pathlib import Path

SRC_ENV = "VECTOR_ENVELOPE_SRC"
# Import the head under test (default: this checkout), ahead of any installed copy.
sys.path.insert(0, os.environ.get(SRC_ENV) or str(Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402

PROXY_PER_HOUR = {"relay": 120, "adds": 12, "removals": 8, "searches": 60}  # Synthetic proxy baseline.
REFS = {"container_ref": "git:example.test/envelope", "actor_ref": "envelope", "thread_ref": "envelope-thread",
        "agent_ref": "envelope-agent", "visibility": "private"}
SCOPE = {"container_ref": REFS["container_ref"]}
RETENTION_ADVANCE = dt.timedelta(days=8)  # Past the 7-day superseded TTL.


# ---------------------------------------------------------------- measurement helpers

def log(message: str) -> None:
    print(f"[envelope {time.strftime('%H:%M:%S')}] {message}", file=sys.stderr, flush=True)


def percentiles(values: list[float]) -> dict:
    data = sorted(values)
    if not data:
        return {"n": 0}
    pick = lambda q: round(data[min(len(data) - 1, int(q * len(data)))], 2)  # noqa: E731
    return {"n": len(data), "p50_ms": pick(0.5), "p95_ms": pick(0.95), "p99_ms": pick(0.99),
            "max_ms": round(data[-1], 2)}


def process_counters() -> dict:
    """Peak working set / RSS and bytes written by this process."""
    if sys.platform == "win32":
        from ctypes import wintypes

        class Memory(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                (name, ctypes.c_size_t) for name in (
                    "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                    "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]

        class Io(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.GetProcessIoCounters.argtypes = [wintypes.HANDLE, ctypes.POINTER(Io)]
        kernel32.GetProcessIoCounters.restype = wintypes.BOOL
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Memory), wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        memory, io = Memory(cb=ctypes.sizeof(Memory)), Io()
        handle = kernel32.GetCurrentProcess()
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(memory), memory.cb):
            raise ctypes.WinError(ctypes.get_last_error())
        if not kernel32.GetProcessIoCounters(handle, ctypes.byref(io)):
            raise ctypes.WinError(ctypes.get_last_error())
        return {"peak_rss_mb": round(memory.PeakWorkingSetSize / 2**20, 1),
                "written_mb": round(io.WriteTransferCount / 2**20, 1)}
    import resource
    written = 0
    with open("/proc/self/io") as handle:
        for line in handle:
            if line.startswith("write_bytes:"):
                written = int(line.split()[1])
    return {"peak_rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
            "written_mb": round(written / 2**20, 1)}


class Load:
    """Calls ``call`` at fixed times on one thread; latency counts from the scheduled time."""

    def __init__(self, name: str, call, per_second: float) -> None:
        self.name, self.call, self.period = name, call, 1.0 / per_second if per_second else None
        self.samples: list[tuple[float, float, float, bool]] = []  # (due, start, done, ok)
        self.busy = False
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def start(self) -> Load:
        if self.period:
            self.thread.start()
        return self

    def run(self) -> None:
        due = time.perf_counter()
        while not self.stop.is_set():
            delay = due - time.perf_counter()
            if delay > 0 and self.stop.wait(delay):  # Stop promptly, even mid-wait for a slow schedule.
                break
            if self.stop.is_set():
                break
            self.busy = True
            started = time.perf_counter()
            try:
                ok = bool(self.call())
            except Exception:
                ok = False
            done = time.perf_counter()
            self.busy = False
            self.samples.append((due, started, done, ok))
            due += self.period

    def halt(self, timeout: float = 120.0) -> None:
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join(timeout)
            if self.thread.is_alive():  # A call is stuck: record where, and move on.
                import faulthandler

                log(f"load {self.name} still in a call after {timeout:.0f} s")
                faulthandler.dump_traceback(file=sys.stderr, all_threads=True)

    def window(self, spans: list[tuple[float, float]]) -> dict:
        """Due events inside the spans: offered, completed by span end, successes, latency and service."""
        hits = [s for s in self.samples if any(a <= s[0] < b for a, b in spans)]
        on_time = [s for s in hits if any(a <= s[0] < b and s[2] <= b for a, b in spans)]
        expected = sum(int((b - a) / self.period) for a, b in spans) if self.period else 0
        return {"expected_by_schedule": expected, "offered": len(hits), "completed_in_span": len(on_time),
                "ok": sum(s[3] for s in hits),
                "latency": percentiles([(s[2] - s[0]) * 1000 for s in hits]),
                "service": percentiles([(s[2] - s[1]) * 1000 for s in hits])}


class Stub:
    """Deterministic embedding: the same text gets the same vector on every head."""

    def __init__(self, dims: int, model: str = "envelope-model") -> None:
        self.dims, self.model = dims, model

    def embed(self, texts, **kwargs):
        return [np.random.default_rng(zlib.crc32(t.encode())).random(self.dims, dtype=np.float32).tolist()
                for t in texts]

    def dimensions(self) -> int:
        return self.dims

    def model_name(self) -> str:
        return self.model


# ---------------------------------------------------------------- one head, in process

class Head:
    def __init__(self, root: Path, dims: int, *, model: str = "envelope-model") -> None:
        from app.config import AppConfig, EmbeddingProviderConfig, RetentionConfig, SemanticPackageConfig
        from storage.vector_index import VectorIndexConfig

        self.root, self.dims = root, dims
        self.config = AppConfig(
            storage_backend="sqlite", sqlite_url=f"sqlite:///{root / 'db.sqlite'}", default_use_case="demo_agent_memory",
            semantic_packages={"demo_agent_memory": SemanticPackageConfig(
                name="demo_agent_memory", implementation="demo_agent_memory", enabled=True)},
            vector_index=VectorIndexConfig(enabled=True, index_path=str(root / "index"), embedding_provider="bench",
                                           min_similarity=0.0),
            embedding_providers={"bench": EmbeddingProviderConfig(name="bench", kind="onnx", model=model,
                                                                  dimensions=dims)},
            retention=RetentionConfig(enabled=True),
        )
        self.model = model
        self.client = None

    def seed(self, count: int) -> float:
        from storage.sqlite import SQLiteStorageProvider

        import storage.vector_index as vim
        from semantic.agent_conversation_memory_embedding import EMBEDDING_SCHEMA_VERSION

        started = time.perf_counter()
        stub = Stub(self.dims, self.model)
        # main serves a saved usearch index at steady state; build it as such instead of a slow backfill.
        legacy = None if hasattr(vim, "write_generation") else vim.VectorIndex(
            Path(self.config.vector_index.index_path), self.dims, self.model,
            embedding_schema_version=EMBEDDING_SCHEMA_VERSION)
        storage = SQLiteStorageProvider(self.config.sqlite_url, self.config.resolved_relay_sqlite_url)
        raw = storage._engine.raw_connection()
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            for start in range(0, count, 20000):
                ids = [str(uuid.uuid4()) for _ in range(min(20000, count - start))]
                raw.executemany(
                    "INSERT INTO source_items (id, source_type, source_id, content_type, content, role, container_ref, "
                    "visibility, processing_status, processing_attempts, created_at, occurred_at) "
                    "VALUES (?, 'agent_conversation', ?, 'text/plain', ?, 'user', ?, 'private', 'completed', 0, ?, ?)",
                    [(i, i, f"seed {i} " + "x" * 560, SCOPE["container_ref"], now, now) for i in ids])
                raw.executemany(
                    "INSERT INTO index_entries (id, target_kind, target_id, index_type, text_view, text_view_name, "
                    "provider_name, provider_version) VALUES (?, 'source_item', ?, 'vector', ?, 'v', 'p', '1')",
                    [(i, i, f"seed {i} " + "x" * 560) for i in ids])
                raw.commit()
                if not legacy:
                    continue
                for i in ids:
                    legacy.add(i, stub.embed([f"seed {i} " + "x" * 560])[0])
        finally:
            raw.close()
            storage._engine.dispose()
        if legacy:
            legacy.save()
        return round(time.perf_counter() - started, 1)

    def start(self, timeout: float = 3600) -> float:
        import app.dependencies as dependencies
        from starlette.testclient import TestClient

        stub = Stub(self.dims, self.model)
        dependencies.build_embedding_provider = lambda config, *, provider_name: stub
        if hasattr(dependencies, "schedule_codex_relay_wake"):
            dependencies.schedule_codex_relay_wake = lambda *args, **kwargs: None
        from app.main import create_app

        self.write_spans: list[tuple[float, float]] = []
        self._time_writes()
        started = time.perf_counter()
        self.client = TestClient(create_app(self.config))
        self.client.__enter__()
        self.service = self.client.app.state.pallium_service
        self.storage = self.service._storage
        log(f"app started; waiting for {len(self.sql_vector_ids())} vector rows in the index")
        if not self.wait_quiescent(timeout):
            raise RuntimeError(f"vector index has {self.index_count()} of {len(self.sql_vector_ids())} rows "
                               f"after {timeout:.0f} s (residual {self.residual()})")
        for session in ("sender", "receiver", "probe-sink"):
            self.post("/relay/turn", {"runtime": "codex", "session_ref": f"envelope-{session}", **SCOPE})
        return round(time.perf_counter() - started, 1)

    def _time_writes(self) -> None:
        """Record each actual index persistence: the candidate's generation write and commit, main's save."""
        spans = self.write_spans

        def timed(function):
            def wrapper(*args, **kwargs):
                started = time.perf_counter()
                try:
                    return function(*args, **kwargs)
                finally:
                    spans.append((started, time.perf_counter()))
            return wrapper

        try:
            import core.vector_embed as embed
            if hasattr(embed, "write_and_publish"):
                embed.write_and_publish = timed(embed.write_and_publish)
                return
        except ImportError:
            pass
        from storage.vector_index import VectorIndex
        VectorIndex.save = timed(VectorIndex.save)

    def stop(self) -> None:
        if self.client is not None:
            self.client.__exit__(None, None, None)
            self.client = None

    def post(self, path: str, body) -> dict | None:
        response = self.client.post(path, json=body)
        return response.json() if response.status_code == 200 else None

    def sql_vector_ids(self) -> set[str]:
        from sqlalchemy import text

        with self.storage._engine.connect() as connection:
            return {row[0] for row in connection.execute(text("SELECT id FROM index_entries WHERE index_type = 'vector'"))}

    def index_count(self) -> int:
        index = self.service._vector_index
        return -1 if index is None else index.entry_count()

    def residual(self) -> int | None:
        """Dirty changes not yet applied (candidate only)."""
        index = self.service._vector_index
        if not hasattr(self.storage, "vector_state") or index is None or not hasattr(index, "applied_rev"):
            return None
        return max(0, self.storage.vector_state()["rev"] - index.applied_rev)

    def wait_quiescent(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.index_count() == len(self.sql_vector_ids()) and self.residual() in (None, 0):
                return True
            time.sleep(0.5)
        return False

    def quiescence_check(self) -> dict:
        """At quiescence, served vectors equal the eligible SQLite rows."""
        ok = self.wait_quiescent(600)
        index, sql = self.service._vector_index, self.sql_vector_ids()
        served = set(index.known_entry_ids()) if hasattr(index, "known_entry_ids") else None
        return {"quiescent": ok, "sql_rows": len(sql), "served": self.index_count(),
                "ids_equal": served == sql if served is not None else self.index_count() == len(sql)}

    # Workload calls.
    def remember(self, text: str) -> str | None:
        result = self.post("/memory/remember", {"text": text, "type": "decision", **REFS})
        return result and result.get("memory_object_id")

    def supersede(self, memory_id: str, text: str) -> str | None:
        result = self.post("/memory/supersede", {"new_text": text, "supersedes_id": memory_id, **REFS})
        return result and result.get("new_memory_object_id")

    def search(self, text: str) -> bool:
        result = self.post("/query", {"text": text, "limit": 5, "visibility": "private", **SCOPE})
        return result is not None and bool(result.get("results"))

    def relay_exchange(self) -> bool:
        sent = self.post("/relay/messages", {"sender_runtime": "codex", "sender_session_ref": "envelope-sender",
                                             "recipient": "codex:envelope-receiver", "payload": "envelope", **SCOPE})
        turn = self.post("/relay/turn", {"runtime": "codex", "session_ref": "envelope-receiver", **SCOPE})
        acked = True
        for delivery in (turn or {}).get("deliveries", []):
            if delivery.get("claim_token"):
                acked &= self.post("/relay/deliveries/ack", {"delivery_id": delivery["delivery_id"],
                                                             "claim_token": delivery["claim_token"], **SCOPE}) is not None
        return sent is not None and turn is not None and acked

    def relay_probe(self) -> bool:
        return self.post("/relay/messages", {"sender_runtime": "codex", "sender_session_ref": "envelope-sender",
                                             "recipient": "codex:envelope-probe-sink", "payload": "probe",
                                             **SCOPE}) is not None

    def retention_pass(self) -> dict:
        """The cleaner's entry point (vectors disabled), with its clock past the superseded TTL."""
        from app.dependencies import build_service

        if not hasattr(self, "_cleaner"):
            self._cleaner = build_service(self.config, enable_vector=False).service
        stats = self._cleaner.run_retention_pass(worker_id="envelope-cleaner",
                                                 now=dt.datetime.now(dt.timezone.utc) + RETENTION_ADVANCE)
        return {"deleted_memory_objects": getattr(stats, "deleted_memory_objects", 0),
                "deleted_index_entries": getattr(stats, "deleted_index_entries", 0)}

    def wait_applied_past_checkpoint(self, timeout: float = 60.0) -> bool:
        """Candidate: wait until the index holds changes its last generation does not cover."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            index = self.service._vector_index
            if index is not None and index.applied_rev > index.covered_rev:
                return True
            time.sleep(0.01)
        return False

    def snapshot_event(self) -> dict:
        """One vector write that persists the index: main saves on write; the candidate checkpoints."""
        started = time.perf_counter()
        text = f"snapshot event {uuid.uuid4()}"
        if hasattr(self.service, "checkpoint_vector_index"):
            before = self.storage.vector_state()["gen"]
            self.remember(text)
            self.wait_applied_past_checkpoint()
            published = self.service.checkpoint_vector_index()
            after = self.storage.vector_state()["gen"]
            files = list(Path(f"{self.config.vector_index.index_path}.generations").glob(f"{after}.*"))
            proof = {"kind": "checkpoint", "published": bool(published and after != before),
                     "bytes": sum(p.stat().st_size for p in files)}
        else:
            path = Path(self.config.vector_index.index_path)
            before = path.stat().st_mtime_ns if path.exists() else 0
            self.remember(text)
            deadline = time.perf_counter() + 30
            while time.perf_counter() < deadline and (not path.exists() or path.stat().st_mtime_ns == before):
                time.sleep(0.005)
            proof = {"kind": "save_on_write", "published": path.exists() and path.stat().st_mtime_ns != before,
                     "bytes": path.stat().st_size if path.exists() else 0}
        writes = [span for span in self.write_spans if span[0] >= started]
        return {**proof, "start": started, "end": time.perf_counter(), "write": writes[0] if writes else None}

    def idle_cost(self, cycles: int = 300, budget_s: float = 30.0) -> dict:
        """Reconcile cycles with no changes pending, capped in time (a slow head reports fewer cycles)."""
        times, deadline = [], time.perf_counter() + budget_s
        while len(times) < cycles and time.perf_counter() < deadline:
            started = time.perf_counter()
            self.service.reconcile_vector_index()
            times.append((time.perf_counter() - started) * 1000)
        ordered = sorted(times)
        return {"cycles": len(times), "median_ms": round(statistics.median(times), 4),
                "p99_ms": round(ordered[min(len(ordered) - 1, int(len(ordered) * 0.99))], 4)}

    def preflight(self) -> dict:
        """Normal surfaces must add and remove vector rows on this head."""
        rows = len(self.sql_vector_ids())
        first = self.remember(f"preflight decision {uuid.uuid4()}")
        added = len(self.sql_vector_ids()) - rows
        replacement = first and self.supersede(first, f"preflight replacement {uuid.uuid4()}")
        removed = self.retention_pass()
        result = {"remember_ok": bool(first), "vector_rows_added": added, "supersede_ok": bool(replacement),
                  **removed, **self.quiescence_check()}
        result["passed"] = bool(first and replacement and added >= 1 and removed["deleted_index_entries"] >= 1
                                and result["ids_equal"])
        return result


class Workload:
    """Background traffic at a per-hour rate, plus the retention pass that turns supersedes into removals."""

    def __init__(self, head: Head, factor: float) -> None:
        self.head, self.pool, self.lock = head, [], threading.Lock()
        rate = {k: v * factor / 3600 for k, v in PROXY_PER_HOUR.items()}
        self.loads = {
            "relay": Load("relay", head.relay_exchange, rate["relay"]),
            "adds": Load("adds", self.add, rate["adds"]),
            "removals": Load("removals", self.remove, rate["removals"]),
            "searches": Load("searches", lambda: head.search(f"decision {uuid.uuid4().hex[:6]}"), rate["searches"]),
            "retention": Load("retention", lambda: head.retention_pass() is not None, 1 / 60),
        }
        for _ in range(10):
            self.add()

    def add(self) -> bool:
        memory_id = self.head.remember(f"decision {uuid.uuid4()}")
        if memory_id:
            with self.lock:
                self.pool.append(memory_id)
        return bool(memory_id)

    def remove(self) -> bool:
        with self.lock:
            target = self.pool.pop(0) if self.pool else None
        if target is None:
            return False
        replacement = self.head.supersede(target, f"decision {uuid.uuid4()}")
        if replacement:
            with self.lock:
                self.pool.append(replacement)
        return bool(replacement)

    def start(self) -> Workload:
        for load in self.loads.values():
            load.start()
        return self

    def halt(self) -> None:
        for load in self.loads.values():
            load.halt()

    def report(self, spans) -> dict:
        return {name: {k: v for k, v in load.window(spans).items() if k in ("expected_by_schedule", "offered", "ok")}
                for name, load in self.loads.items()}


def probes(head: Head, relay_per_s: float, search_per_s: float) -> dict[str, Load]:
    return {"relay_probe": Load("relay_probe", head.relay_probe, relay_per_s).start(),
            "search_probe": Load("search_probe", lambda: head.search(f"seed {uuid.uuid4().hex[:4]}"),
                                 search_per_s).start()}


def windows(head: Head, count: int, gap: float, tail: float = 1.0) -> dict:
    """Snapshot events: in-write spans (actual save or write-and-commit) and the wider matched wall spans."""
    wall, in_write, proofs = [], [], []
    for _ in range(count):
        event = head.snapshot_event()
        wall.append((event["start"], event["end"] + tail))
        if event["write"]:
            in_write.append(event["write"])
        proofs.append({k: event[k] for k in ("kind", "published", "bytes")} | {
            "wall_seconds": round(event["end"] - event["start"], 3),
            "write_seconds": round(event["write"][1] - event["write"][0], 3) if event["write"] else None,
            "residual_after": head.residual()})
        time.sleep(gap)  # Drain between windows.
    return {"wall": wall, "in_write": in_write, "proofs": proofs}


def event_report(probe: dict[str, Load], events: dict) -> dict:
    """Probe outcomes in actual writes and in the wider wall windows; thin tails are reported, not judged."""
    return {"in_write": phase_report(probe, events["in_write"]), "wall": phase_report(probe, events["wall"]),
            "proofs": events["proofs"], "written_mb_per_window": [round(p["bytes"] / 2**20, 1) for p in events["proofs"]]}


def phase_report(loads: dict[str, Load], spans) -> dict:
    return {name: load.window(spans) for name, load in loads.items()}


# ---------------------------------------------------------------- c1 segment and orchestration

def segment(args) -> dict:
    head = Head(Path(args.root), args.dims)
    app_module = __import__("app").__file__
    if not Path(app_module).resolve().is_relative_to(Path(os.environ[SRC_ENV]).resolve()):
        raise RuntimeError(f"{args.label} imported app from outside its source folder")
    result = {"head": args.label, "src": os.environ.get(SRC_ENV), "app_module": app_module,
              "seed_seconds": head.seed(args.entries)}
    result["ready_seconds"] = head.start(timeout=args.ready_timeout)
    try:
        log("ready; preflight")
        result["preflight"] = head.preflight()
        log(f"preflight {result['preflight']}; workload and quiet control")
        work = Workload(head, 1.0).start()
        probe = probes(head, 4.0, 1.0)
        cpu, started = time.process_time(), time.perf_counter()
        quiet = (time.perf_counter(), time.perf_counter() + args.quiet)
        time.sleep(args.quiet)
        log("snapshot windows")
        events = windows(head, args.events, gap=10.0)
        elapsed = time.perf_counter() - started
        log("stopping loads")
        for load in probe.values():
            load.halt()
        work.halt()
        log("quiescence and idle cost")
        quiescence = head.quiescence_check()
        result.update({
            "quiet_control": phase_report(probe, [quiet]), "events": event_report(probe, events),
            "workload": work.report([(started, time.perf_counter())]),
            "cores_used": round((time.process_time() - cpu) / elapsed, 2), **process_counters(),
            "quiescence": quiescence, "idle": head.idle_cost(),
        })
        log("segment done")
    finally:
        head.stop()
    return result


def run_child(src: str | None, argv: list[str], timeout: float) -> subprocess.CompletedProcess:
    env = {**os.environ}
    if src:
        env[SRC_ENV] = str(Path(src).resolve())
    return subprocess.run([sys.executable, str(Path(__file__).resolve()), *argv], env=env, timeout=timeout,
                          capture_output=True, text=True)


def c1(args) -> dict:
    parts = []
    for label in ("main", "candidate", "candidate", "main"):
        src = args.main_src if label == "main" else args.candidate_src
        with tempfile.TemporaryDirectory(prefix="envelope-", ignore_cleanup_errors=True) as tmp:
            out = Path(tmp) / "part.json"
            log(f"segment {label}")
            proc = run_child(src, ["segment", "--label", label, "--ready-timeout", str(args.ready_timeout), "--root", tmp, "--output", str(out),
                                   "--entries", str(args.entries), "--dims", str(args.dims),
                                   "--events", str(args.events), "--quiet", str(args.quiet)], timeout=3600)
            parts.append(json.loads(out.read_text()) if out.exists() else
                         {"head": label, "error": proc.stderr[-4000:], "returncode": proc.returncode})
    return {"case": "c1", "entries": args.entries, "segments": parts}


# ---------------------------------------------------------------- c23 and its crash arm

def trace_residual(head: Head, seconds: float, every: float = 10.0) -> list[tuple[float, int | None]]:
    points, started = [], time.perf_counter()
    while time.perf_counter() - started < seconds:
        points.append((round(time.perf_counter() - started, 1), head.residual()))
        time.sleep(every)
    return points


def c23(args) -> dict:
    root = Path(tempfile.mkdtemp(prefix="envelope-c23-"))
    head = Head(root, args.dims)
    result = {"case": "c23", "entries": args.entries, "time_scale": args.time_scale, "seed_seconds": head.seed(args.entries)}
    result["ready_seconds"] = head.start()
    batch, t = 64, args.time_scale
    try:
        result["preflight"] = head.preflight()
        log(f"preflight {result['preflight']}; baseline rate")
        # Size effect at the baseline rate.
        work = Workload(head, 1.0).start()
        probe = probes(head, 1.0, 0.25)
        quiet = (time.perf_counter(), time.perf_counter() + 300 * t)
        time.sleep(300 * t)
        events = windows(head, args.windows, gap=20.0)
        result["baseline"] = {"quiet_control": phase_report(probe, [quiet]), "events": event_report(probe, events),
                              "workload": work.report([(quiet[0], time.perf_counter())])}
        work.halt()
        result["drain_after_baseline"] = head.quiescence_check()
        log("steady 10x")
        # Steady 10x: capacity, with residual traced at fixed points.
        rev0, applied0 = head.storage.vector_state()["rev"], head.service._vector_index.applied_rev  # Before the pool seeds.
        work = Workload(head, 10.0).start()
        steady_start = time.perf_counter()
        trace = trace_residual(head, 900 * t, every=10 * t)
        steady_probes = phase_report(probe, [(steady_start, time.perf_counter())])
        events = windows(head, max(1, args.windows // 2), gap=20.0)
        index = head.service._vector_index
        result["steady_10x"] = {
            "residual_trace": trace, "probes": steady_probes, "events": event_report(probe, events),
            "workload": work.report([(steady_start, time.perf_counter())]),
            # Dirty revisions count every row change; a coalesced ID is applied once.
            "dirty_revisions": head.storage.vector_state()["rev"] - rev0, "applied_revisions": index.applied_rev - applied0}
        ends = [r for at, r in trace if r is not None and at > 0 and (at % (300 * t)) < 10 * t]
        result["steady_10x"]["interval_end_residuals"] = ends
        result["steady_10x"]["no_growth"] = bool(ends) and all(r <= ends[0] + batch for r in ends)
        log("burst")
        # Overload burst, then drain to the pre-burst residual (deterministic-fixture bound 10 min).
        before = head.residual()
        burst_start = time.perf_counter()
        burst = [Load("burst_adds", work.add, 1000 / 300).start(), Load("burst_removals", work.remove, 500 / 300).start()]
        time.sleep(300 * t)
        for load in burst:
            load.halt()
        drain, drained_at, started = [], None, time.perf_counter()
        while time.perf_counter() - started < 600 * max(t, 0.1):
            residual = head.residual()
            drain.append((round(time.perf_counter() - started, 1), residual))
            if residual is not None and residual <= (before or 0) + batch:
                drained_at = round(time.perf_counter() - started, 1)
                break
            time.sleep(5)
        result["burst"] = {"before": before, "burst_ops": {b.name: b.window([(burst_start, burst_start + 300 * t)]) for b in burst},
                           "drain_trace": drain, "drained_seconds": drained_at,
                           "probes": phase_report(probe, [(burst_start, time.perf_counter())])}
        work.halt()
        for load in probe.values():
            load.halt()
        result["quiescence"] = head.quiescence_check()
        old = head.remember(f"correction target {uuid.uuid4()}")
        new_text = f"corrected decision {uuid.uuid4()}"
        replacement = head.supersede(old, new_text)
        found = head.post("/query", {"text": new_text, "limit": 3, "visibility": "private", **SCOPE}) or {}
        result["immediate_correction"] = {"replacement_returned": any(
            replacement in json.dumps(r) for r in found.get("results", []))}
        result["idle"] = head.idle_cost()
        result.update(process_counters())
    finally:
        head.stop()
    log("crash arm")
    result["crash"] = {kill: crash_case(root, args, kill) for kill in ("checkpoint", "shadow")}
    return result


def committed_state(storage) -> dict:
    state = storage.vector_state()
    return {k: state.get(k) for k in ("gen", "rev", "rebuild_op", "rebuild_gen", "rebuild_cursor")}


def crash_child(args) -> int:
    """Run the candidate on an existing store and exit abruptly inside a generation write."""
    import storage.vector_index as vim

    model = "envelope-model-2" if args.kill == "shadow" else "envelope-model"
    if args.kill == "shadow":  # Progress saves every few seconds so one commits before the kill (labelled).
        import core.rebuild_coordinator as rc

        rc.write_spacing_seconds = lambda *a, **k: 0.0
        init = rc.RebuildCoordinator.__init__

        def fast_init(self, *a, **k):
            k["progress_interval"] = 0.5
            init(self, *a, **k)
        rc.RebuildCoordinator.__init__ = fast_init
        embed = Stub.embed

        def slow_embed(self, texts, **kwargs):  # Keeps a small rebuild running past its first progress save.
            time.sleep(0.05)
            return embed(self, texts, **kwargs)
        Stub.embed = slow_embed
    head = Head(Path(args.root), args.dims, model=model)
    marker = Path(args.root) / f"crash-{args.kill}.json"
    real_fsync = vim._fsync
    from storage.sqlite import SQLiteStorageProvider

    witness = SQLiteStorageProvider(head.config.sqlite_url, head.config.resolved_relay_sqlite_url)

    def killing_fsync(fd):
        state = committed_state(witness)
        if args.kill == "checkpoint" or state["rebuild_gen"]:  # Shadow: only after one committed progress save.
            from sqlalchemy import text

            with witness._engine.connect() as connection:
                rows = connection.execute(text("SELECT count(*) FROM index_entries WHERE index_type = 'vector'")).scalar()
            marker.write_text(json.dumps({"committed": state, "sql_rows": rows}))
            os._exit(137)
        real_fsync(fd)

    if args.kill == "shadow":
        vim._fsync = killing_fsync
        head.start(timeout=3600)  # The old index serves while the shadow rebuild runs; the seam exits.
        deadline = time.monotonic() + 3600
        while time.monotonic() < deadline:
            time.sleep(1)
        log(f"no kill: {committed_state(witness)}")
        return 1
    head.start()
    for _ in range(20):
        head.remember(f"pre-crash decision {uuid.uuid4()}")
    if not head.wait_applied_past_checkpoint():
        log("no pending changes to checkpoint")
        return 1
    vim._fsync = killing_fsync
    head.service.checkpoint_vector_index()
    return 1


def verify_child(args) -> int:
    model = "envelope-model-2" if args.kill == "shadow" else "envelope-model"
    head = Head(Path(args.root), args.dims, model=model)
    marker = json.loads((Path(args.root) / f"crash-{args.kill}.json").read_text())
    from storage.sqlite import SQLiteStorageProvider

    storage = SQLiteStorageProvider(head.config.sqlite_url, head.config.resolved_relay_sqlite_url)
    at_restart = committed_state(storage)
    storage._engine.dispose()
    gen_dir = Path(f"{head.config.vector_index.index_path}.generations")
    named = {at_restart["gen"], at_restart["rebuild_gen"]}
    orphans = [p for p in gen_dir.glob("*") if p.name.split(".")[0] not in named]
    started = time.perf_counter()
    head.start(timeout=3600)
    deadline = time.monotonic() + 3600
    while args.kill == "shadow" and head.storage.vector_state()["rebuild_op"] and time.monotonic() < deadline:
        time.sleep(1)
    report = {"kill": args.kill, "rebuild_finished": not head.storage.vector_state()["rebuild_op"], "committed_at_kill": marker["committed"], "committed_at_restart": at_restart,
              "progress_survived": at_restart == marker["committed"] if args.kill == "checkpoint" else
              (at_restart["rebuild_gen"], at_restart["rebuild_cursor"]) ==
              (marker["committed"]["rebuild_gen"], marker["committed"]["rebuild_cursor"]),
              "orphan_mb": round(sum(p.stat().st_size for p in orphans) / 2**20, 1),
              "restart_seconds": round(time.perf_counter() - started, 1),
              "sql_rows_kept": len(head.sql_vector_ids()) >= marker["sql_rows"], **head.quiescence_check()}
    head.stop()
    Path(args.output).write_text(json.dumps(report))
    return 0


def crash_case(root: Path, args, kill: str) -> dict:
    common = ["--root", str(root), "--dims", str(args.dims), "--kill", kill]
    killed = run_child(None, ["crash-child", *common], timeout=7200)
    out = root / f"verify-{kill}.json"
    verified = run_child(None, ["verify-child", *common, "--output", str(out)], timeout=7200)
    report = json.loads(out.read_text()) if out.exists() else {"error": verified.stderr[-4000:]}
    return {"child_exit": killed.returncode, "killed_in_write": killed.returncode == 137, **report}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    c1p = sub.add_parser("c1")
    c1p.add_argument("--main-src", required=True)
    c1p.add_argument("--candidate-src", required=True)
    c1p.add_argument("--entries", type=int, default=26000)
    c1p.add_argument("--events", type=int, default=25)
    c1p.add_argument("--quiet", type=float, default=120.0)
    c1p.add_argument("--ready-timeout", type=float, default=1800.0)
    seg = sub.add_parser("segment")
    seg.add_argument("--label", required=True)
    seg.add_argument("--root", required=True)
    seg.add_argument("--entries", type=int, default=26000)
    seg.add_argument("--events", type=int, default=25)
    seg.add_argument("--quiet", type=float, default=120.0)
    seg.add_argument("--ready-timeout", type=float, default=1800.0)
    c23p = sub.add_parser("c23")
    c23p.add_argument("--entries", type=int, default=260000)
    c23p.add_argument("--time-scale", type=float, default=1.0, help="Phase durations; below 1 only for plumbing checks")
    c23p.add_argument("--windows", type=int, default=6, help="Forced checkpoint windows at the baseline rate (half at 10x)")
    for name in ("crash-child", "verify-child"):
        child = sub.add_parser(name)
        child.add_argument("--root", required=True)
        child.add_argument("--kill", choices=["checkpoint", "shadow"], required=True)
    for p in (c1p, seg, c23p, *[sub.choices[n] for n in ("crash-child", "verify-child")]):
        p.add_argument("--dims", type=int, default=768)
        p.add_argument("--output")
    args = parser.parse_args(argv)
    if args.command == "crash-child":
        return crash_child(args)
    if args.command == "verify-child":
        return verify_child(args)
    report = {"segment": segment, "c1": c1, "c23": c23}[args.command](args)
    report.update({"platform": sys.platform, "python": sys.version.split()[0], "cpus": os.cpu_count()})
    if args.output:
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(json.dumps(report, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
