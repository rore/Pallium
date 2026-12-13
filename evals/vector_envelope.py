"""Growth-envelope benchmark for the vector index on disposable stores (never the installed service).

Usage:
  python evals/vector_envelope.py c1 --main-src DIR --candidate-src DIR --output FILE [--entries 26000]
  python evals/vector_envelope.py c23 --output FILE [--entries 260000]

c1: matched main-vs-candidate segments (M P P M) on one runner. Each segment is a fresh
process importing one head from its source folder, on a fresh store seeded with the same
deterministic IDs and text, with a quiet control and snapshot windows: in main an ordinary
vector write, which saves the index; in the candidate the same write followed by the
explicit checkpoint (the real generation write and commit).

c23: candidate only, one seeded store: baseline rate with snapshot windows, drain, steady
10x with backlog accounting, an overload burst and drain, quiescence, an immediate
correction check, idle cost, then a crash arm in child processes: a kill inside a
checkpoint write and inside a shadow progress save, each verified after restart.

Workload: synthetic proxy rates per hour (PROXY_PER_HOUR, times a load factor) of Relay
exchanges (send, exact pickup, ACK), explicit memory writes (vector additions), supersedes
and the normal retention pass, run with its clock past the superseded TTL (labelled), which
deletes them (vector removals), and searches. Probes are amplified sampling for latency
percentiles, compared with a quiet control at the same probe rate, and reported apart from
the workload. Every report carries ``valid`` and ``problems``; an invalid run exits 2.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zlib
from collections import Counter
from pathlib import Path

SRC_ENV = "VECTOR_ENVELOPE_SRC"
# Import the head under test (default: this checkout), ahead of any installed copy.
sys.path.insert(0, os.environ.get(SRC_ENV) or str(Path(__file__).resolve().parents[1]))
sys.path.insert(1, str(Path(__file__).resolve().parent))  # Shared helpers come from this script's folder.

import numpy as np  # noqa: E402

import vector_checkpoint_cost as cost  # noqa: E402

PROXY_PER_HOUR = {"relay": 120, "adds": 12, "removals": 8, "searches": 60}  # Synthetic proxy baseline.
REFS = {"container_ref": "git:example.test/envelope", "actor_ref": "envelope", "thread_ref": "envelope-thread",
        "agent_ref": "envelope-agent", "visibility": "private"}
SCOPE = {"container_ref": REFS["container_ref"]}
RETENTION_ADVANCE = dt.timedelta(days=8)  # Past the 7-day superseded TTL.
GRACE_S = 5.0  # A call counts as completed on time if it finishes within this of its due time.
BATCH = 64
P99_MIN_SAMPLES = 100  # Successful samples per side before a p99 is judged; fewer reports the delta as inconclusive.
REQUIRED = {"c1": ["comparison", "checkpoint_candidate_1", "checkpoint_candidate_2", "idle_candidate_1",
                   "idle_candidate_2", *[f"no_5xx_segment_{i}" for i in range(1, 5)]],
            "c23": ["checkpoint_baseline", "steady_10x", "checkpoint_10x", "burst", "immediate_correction", "idle",
                    "no_5xx"]}


def log(message: str) -> None:
    print(f"[envelope {time.strftime('%H:%M:%S')}] {message}", file=sys.stderr, flush=True)


def isolate(root: Path) -> None:
    """Disposable home; no inherited Pallium launch or service overrides."""
    for key in [key for key in os.environ if key.startswith("PALLIUM_")]:
        del os.environ[key]
    home = root / "home"
    home.mkdir(parents=True, exist_ok=True)
    os.environ.update(HOME=str(home), USERPROFILE=str(home), PALLIUM_HOME=str(home / ".pallium"))


def error_category(text: str, returncode: int | None = None) -> str:
    """A safe label for a failure: the exception class, never paths or raw output."""
    names = re.findall(r"^([A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt))\b", text or "", re.MULTILINE)
    return names[-1].rsplit(".", 1)[-1] if names else f"exit {returncode}"


def entry_id(n: int) -> str:
    """Deterministic, but spread like real IDs (main's reconcile walks rows in ID order)."""
    return str(uuid.UUID(bytes=hashlib.md5(str(n).encode()).digest(), version=4))


class Texts:
    """Deterministic workload text, so matched segments embed the same strings."""

    def __init__(self) -> None:
        self.counters: Counter[str] = Counter()
        self.lock = threading.Lock()

    def __call__(self, kind: str) -> str:
        with self.lock:
            self.counters[kind] += 1
            return f"{kind} {self.counters[kind]:07d}"


def written_bytes() -> int:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class Io(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.GetProcessIoCounters.argtypes = [wintypes.HANDLE, ctypes.POINTER(Io)]
        io = Io()
        if not kernel32.GetProcessIoCounters(kernel32.GetCurrentProcess(), ctypes.byref(io)):
            raise ctypes.WinError(ctypes.get_last_error())
        return io.WriteTransferCount
    with open("/proc/self/io") as handle:
        return next(int(line.split()[1]) for line in handle if line.startswith("write_bytes:"))


class Usage:
    """Wall time, process CPU, sampled peak RSS and bytes written over one phase."""

    def __enter__(self) -> Usage:
        self.stop = threading.Event()
        self.base = self.peak = cost.rss_bytes()
        self.cpu, self.wall, self.written = time.process_time(), time.perf_counter(), written_bytes()
        self.thread = threading.Thread(target=self._sample, daemon=True)
        self.thread.start()
        return self

    def _sample(self) -> None:
        while not self.stop.wait(0.05):
            self.peak = max(self.peak, cost.rss_bytes())

    def __exit__(self, *exc) -> None:
        self.stop.set()
        self.thread.join()
        wall = time.perf_counter() - self.wall
        self.result = {"seconds": round(wall, 1), "cores_used": round((time.process_time() - self.cpu) / max(wall, 1e-9), 2),
                       "rss_start_mb": round(self.base / 2**20, 1), "peak_rss_mb": round(self.peak / 2**20, 1),
                       "written_mb": round((written_bytes() - self.written) / 2**20, 1)}


class Load:
    """Calls ``call`` at fixed times t0 + k*period, one at a time; latency counts from the due time.

    The schedule is independent of completions, so a stalled call shows as missing due work.
    """

    def __init__(self, name: str, call, per_second: float) -> None:
        self.name, self.call, self.period = name, call, 1.0 / per_second
        self.samples: list[tuple[int, float, float, bool]] = []  # (k, start, done, ok)
        self.t0: float | None = None
        self.halted_at: float | None = None
        self.stuck = False
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def start(self) -> Load:
        self.t0 = time.perf_counter()
        self.thread.start()
        return self

    def due(self, k: int) -> float:
        return self.t0 + k * self.period

    def run(self) -> None:
        k = 0
        while True:
            delay = self.due(k) - time.perf_counter()
            if delay > 0:
                self.stop.wait(delay)
            if self.stop.is_set() and self.due(k) >= self.halted_at:  # Work due before the halt still runs.
                break
            started = time.perf_counter()
            try:
                ok = bool(self.call())
            except Exception:
                ok = False
            self.samples.append((k, started, time.perf_counter(), ok))
            k += 1

    def lag(self) -> float:
        """Age of the oldest due call that has not completed."""
        return max(0.0, time.perf_counter() - self.due(len(self.samples)))

    def halt(self, timeout: float = 120.0) -> None:
        self.halted_at = self.halted_at or time.perf_counter()  # Set before stop: run() reads it.
        self.stop.set()
        self.thread.join(timeout)
        if self.thread.is_alive():
            import faulthandler

            self.stuck = True
            log(f"load {self.name} still in a call {timeout:.0f} s after halt")
            faulthandler.dump_traceback(file=sys.stderr, all_threads=True)

    def window(self, spans: list[tuple[float, float]]) -> dict:
        scheduled = started = completed = ok = 0
        latency, service = [], []
        by_k = {s[0]: s for s in self.samples}
        boundary_only = True  # Every miss is the final due call, not yet finished when the window was read.
        for a, b in spans:
            end = min(b, self.halted_at or b)
            first = max(0, math.ceil((a - self.t0) / self.period))
            last = max(first, math.ceil((end - self.t0) / self.period))
            scheduled += last - first
            for k in range(first, last):
                sample = by_k.get(k)
                on_time = sample is not None and sample[2] - self.due(k) <= GRACE_S
                if not on_time and (k != last - 1 or sample is not None):
                    boundary_only = False  # An earlier miss, or a final call that finished late.
                if sample is None:
                    continue
                started += 1
                completed += sample[2] - self.due(k) <= GRACE_S
                ok += sample[3]
                latency.append((sample[2] - self.due(k)) * 1000)
                service.append((sample[2] - sample[1]) * 1000)
        return {"scheduled": scheduled, "started": started, "completed": completed, "ok": ok,
                # Completions equal offered, allowing only a final call still in flight at the cutoff; every
                # started call succeeded and the caller is not stuck.
                "sustained": not self.stuck and ok == started and (completed == scheduled or (
                    boundary_only and scheduled - completed == 1)),
                "latency": cost.percentiles(latency) if latency else {"n": 0},
                "service": cost.percentiles(service) if service else {"n": 0}}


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


def digest(ids) -> str:
    return hashlib.sha256("\n".join(sorted(ids)).encode()).hexdigest()[:16]


# ---------------------------------------------------------------- one head, in process

class Head:
    def __init__(self, root: Path, dims: int, *, model: str = "envelope-model") -> None:
        from app.config import AppConfig, EmbeddingProviderConfig, RetentionConfig, SemanticPackageConfig
        from storage.vector_index import VectorIndexConfig

        self.root, self.dims, self.model = root, dims, model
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
        self.client = None
        self.status: Counter[str] = Counter()
        self.status_lock = threading.Lock()
        self.retention_lock = threading.Lock()
        self.text = Texts()
        self.write_spans: list[tuple[float, float]] = []
        self.write_bytes: list[int] = []
        self.convergence_timeout = 600.0

    def file_sizes(self) -> dict:
        """Main DB, Relay DB and their WALs, and the generation directory, in MB."""
        def size(path: Path) -> float:
            files = path.rglob("*") if path.is_dir() else [path] if path.exists() else []
            return round(sum(f.stat().st_size for f in files if f.is_file()) / 2**20, 1)
        root = self.root
        return {"db": size(root / "db.sqlite"), "db_wal": size(root / "db.sqlite-wal"),
                "relay_db": size(root / "db-relay.sqlite"), "relay_wal": size(root / "db-relay.sqlite-wal"),
                "generations": size(Path(f"{self.config.vector_index.index_path}.generations"))}

    def disposable(self) -> dict:
        """Every path the app may write resolves inside this run's root."""
        inside = lambda path: Path(path).resolve().is_relative_to(self.root.resolve())  # noqa: E731
        checks = {"home": inside(Path.home()), "db": inside(self.config.sqlite_url[len("sqlite:///"):]),
                  "relay_db": inside(self.config.resolved_relay_sqlite_url[len("sqlite:///"):]),
                  "index": inside(self.config.vector_index.index_path),
                  "no_inherited_overrides": not [k for k in os.environ if k.startswith("PALLIUM_") and k != "PALLIUM_HOME"]}
        try:
            from app.claude_wake_binding import binding_for_relay_database

            checks["wake_dir"] = inside(binding_for_relay_database(self.config.resolved_relay_sqlite_url)["wake_dir"])
        except ImportError:
            pass
        return checks

    def seed(self, count: int) -> dict:
        import storage.vector_index as vim
        from semantic.agent_conversation_memory_embedding import EMBEDDING_SCHEMA_VERSION
        from storage.sqlite import SQLiteStorageProvider

        started = time.perf_counter()
        stub = Stub(self.dims, self.model)
        # main serves a saved usearch index at steady state; build it as such instead of a slow backfill.
        legacy = None if hasattr(vim, "write_generation") else vim.VectorIndex(
            Path(self.config.vector_index.index_path), self.dims, self.model,
            embedding_schema_version=EMBEDDING_SCHEMA_VERSION)
        storage = SQLiteStorageProvider(self.config.sqlite_url, self.config.resolved_relay_sqlite_url)
        raw = storage._engine.raw_connection()
        now = time.strftime("%Y-%m-%d %H:%M:%S")  # Fresh, so the advanced retention clock keeps seed rows.
        try:
            for start in range(0, count, 20000):
                rows = [(entry_id(n), f"seed {entry_id(n)} " + "x" * 560) for n in range(start, min(count, start + 20000))]
                raw.executemany(
                    "INSERT INTO source_items (id, source_type, source_id, content_type, content, role, container_ref, "
                    "visibility, processing_status, processing_attempts, created_at, occurred_at) "
                    "VALUES (?, 'agent_conversation', ?, 'text/plain', ?, 'user', ?, 'private', 'completed', 0, ?, ?)",
                    [(i, i, text, SCOPE["container_ref"], now, now) for i, text in rows])
                raw.executemany(
                    "INSERT INTO index_entries (id, target_kind, target_id, index_type, text_view, text_view_name, "
                    "provider_name, provider_version) VALUES (?, 'source_item', ?, 'vector', ?, 'v', 'p', '1')",
                    [(i, i, text) for i, text in rows])
                raw.commit()
                for i, text in rows if legacy else ():
                    legacy.add(i, stub.embed([text])[0])
        finally:
            raw.close()
            storage._engine.dispose()
        if legacy:
            legacy.save()
        return {"seconds": round(time.perf_counter() - started, 1), "ids_digest": digest(entry_id(n) for n in range(count))}

    def start(self, timeout: float = 3600) -> float:
        import app.dependencies as dependencies
        from starlette.testclient import TestClient

        stub = Stub(self.dims, self.model)
        dependencies.build_embedding_provider = lambda config, *, provider_name: stub
        if hasattr(dependencies, "schedule_codex_relay_wake"):
            dependencies.schedule_codex_relay_wake = lambda *args, **kwargs: None
        from app.main import create_app

        self._time_writes()
        started = time.perf_counter()
        self.client = TestClient(create_app(self.config))
        self.client.__enter__()
        try:
            self.service = self.client.app.state.pallium_service
            self.storage = self.service._storage
            log(f"app started; waiting for {len(self.sql_vector_ids())} vector rows in the index")
            if not self.wait_quiescent(timeout):
                raise RuntimeError("vector index did not reach the SQLite rows before the timeout")
            for session in ("sender", "receiver", "probe-sink"):
                self.post("/relay/turn", {"runtime": "codex", "session_ref": f"envelope-{session}", **SCOPE})
        except BaseException:
            self.stop()
            raise
        return round(time.perf_counter() - started, 1)

    def _time_writes(self) -> None:
        """Record each actual persistence: the candidate's generation write and commit, main's save."""
        spans = self.write_spans

        def timed(function):
            def wrapper(*args, **kwargs):
                started, written = time.perf_counter(), written_bytes()
                try:
                    return function(*args, **kwargs)
                finally:
                    # Process-wide write-transfer bytes over the span: other threads' writes are included.
                    self.write_bytes.append(written_bytes() - written)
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
        cleaner = getattr(self, "_cleaner", None)
        if cleaner is not None:  # Release the store's files so the run folder can be removed.
            for engine in {cleaner._storage._engine, getattr(cleaner._storage, "_relay_engine", None)} - {None}:
                engine.dispose()
            del self._cleaner

    def post(self, path: str, body) -> dict | None:
        response = self.client.post(path, json=body)
        with self.status_lock:
            self.status[f"{path} {response.status_code}"] += 1
        return response.json() if response.status_code == 200 else None

    def sql_vector_ids(self) -> set[str]:
        from sqlalchemy import text

        with self.storage._engine.connect() as connection:
            return {row[0] for row in connection.execute(text("SELECT id FROM index_entries WHERE index_type = 'vector'"))}

    def vector_ids_of(self, *memory_ids: str) -> set[str]:
        from sqlalchemy import bindparam, text

        if not memory_ids:
            return set()
        query = text("SELECT id FROM index_entries WHERE index_type = 'vector' AND target_id IN :m").bindparams(
            bindparam("m", expanding=True))
        with self.storage._engine.connect() as connection:
            return {row[0] for row in connection.execute(query, {"m": list(memory_ids)})}

    def memory_vector_ids(self) -> set[str]:
        """Every memory vector row. A memory superseded after this read is still in it, so the pass's deletes
        are counted exactly; while workloads run, only the retention pass deletes these rows."""
        from sqlalchemy import text

        with self.storage._engine.connect() as connection:
            return {row[0] for row in connection.execute(text(
                "SELECT id FROM index_entries WHERE index_type = 'vector' AND target_kind = 'memory_object'"))}

    def index_count(self) -> int:
        index = self.service._vector_index
        return -1 if index is None else index.entry_count()

    def counters(self) -> tuple[int, int] | None:
        """(dirty revision, applied revision); candidate only."""
        index = self.service._vector_index
        if not hasattr(self.storage, "vector_state") or index is None or not hasattr(index, "applied_rev"):
            return None
        applied = index.applied_rev  # Read first: the revision read after it can only be newer.
        return self.storage.vector_state()["rev"], applied

    def residual(self) -> int | None:
        pair = self.counters()
        return None if pair is None else max(0, pair[0] - pair[1])

    def wait_quiescent(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.index_count() == len(self.sql_vector_ids()) and self.residual() in (None, 0):
                return True
            time.sleep(0.5)
        return False

    def quiescence_check(self, timeout: float | None = None) -> dict:
        """At quiescence, the served IDs equal the eligible SQLite rows exactly."""
        started = time.perf_counter()
        timeout = self.convergence_timeout if timeout is None else timeout
        ok = self.wait_quiescent(timeout)
        sql = self.sql_vector_ids()
        served = set(self.service._vector_index.known_entry_ids())
        return {"quiescent": ok, "seconds": round(time.perf_counter() - started, 1), "rows": len(sql),
                "ids_equal": served == sql, "ids_digest": digest(sql)}

    # Workload calls.
    def remember(self, text: str) -> str | None:
        result = self.post("/memory/remember", {"text": text, "type": "decision", **REFS})
        return result and result.get("memory_object_id")

    def supersede(self, memory_id: str, text: str) -> str | None:
        result = self.post("/memory/supersede", {"new_text": text, "supersedes_id": memory_id, **REFS})
        return result and result.get("new_memory_object_id")

    def search(self, text: str) -> bool:
        result = self.post("/query", {"text": text, "limit": 5, "visibility": "private", **SCOPE})
        if result is not None and not result.get("results"):
            with self.status_lock:
                self.status["/query empty results"] += 1  # Answered, with no hits: counted, not a failure.
        return result is not None

    def send(self, recipient: str) -> str | None:
        sent = self.post("/relay/messages", {"sender_runtime": "codex", "sender_session_ref": "envelope-sender",
                                             "recipient": f"codex:{recipient}", "payload": "envelope", **SCOPE})
        ids = [d["delivery_id"] for d in (sent or {}).get("deliveries", [])]
        return ids[0] if len(ids) == 1 else None

    def relay_exchange(self) -> bool:
        """Send, then the recipient picks up exactly that delivery with a claim and ACKs it as delivered."""
        delivery_id = self.send("envelope-receiver")
        if delivery_id is None:
            return False
        turn = self.post("/relay/turn", {"runtime": "codex", "session_ref": "envelope-receiver", "max_messages": 10,
                                         **SCOPE}) or {}
        matched = False
        for delivery in turn.get("deliveries", []):
            if not delivery.get("claim_token"):
                continue
            ack = self.post("/relay/deliveries/ack", {"delivery_id": delivery["delivery_id"],
                                                      "claim_token": delivery["claim_token"], **SCOPE}) or {}
            if delivery["delivery_id"] == delivery_id:
                matched = (ack.get("delivery_id") == delivery_id and ack.get("state") == "delivered"
                           and not ack.get("already_delivered"))
        return matched

    def relay_probe(self) -> bool:
        return self.send("envelope-probe-sink") is not None

    def retention_pass(self) -> dict:
        """The cleaner's entry point (vectors disabled), with its clock past the superseded TTL."""
        from app.dependencies import build_service

        with self.retention_lock:  # One pass at a time, so each counts only its own deletes.
            if not hasattr(self, "_cleaner"):
                self._cleaner = build_service(self.config, enable_vector=False).service
            candidates = self.memory_vector_ids()
            stats = self._cleaner.run_retention_pass(worker_id="envelope-cleaner",
                                                     now=dt.datetime.now(dt.timezone.utc) + RETENTION_ADVANCE)
            remaining = self.memory_vector_ids()
        return {"deleted_memory_objects": getattr(stats, "deleted_memory_objects", 0),
                "deleted_index_entries": getattr(stats, "deleted_index_entries", 0),
                "vector_rows_deleted": len(candidates - remaining)}

    def wait_applied_past_checkpoint(self, timeout: float = 60.0) -> bool:
        """Candidate: wait until the index holds changes its last generation does not cover."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            index = self.service._vector_index
            if index is not None and index.applied_rev > index.covered_rev:
                return True
            time.sleep(0.01)
        return False

    def correct(self) -> bool:
        """An ordinary vector write on both heads: correcting a memory replaces its vector."""
        if getattr(self, "_correct_target", None) is None:
            self._correct_target = self.remember(self.text("snapshot"))
        result = self.post(f"/memory/{self._correct_target}/correct",
                           {"corrected_text": self.text("snapshot"), "reason": "envelope snapshot event"})
        return bool(result and result.get("corrected"))

    def snapshot_event(self) -> dict:
        """One correction that persists the index: main saves inside the request; the candidate checkpoints."""
        if getattr(self, "_correct_target", None) is None:
            self.correct()  # Create the target outside the measured event.
        started = time.perf_counter()
        if hasattr(self.service, "checkpoint_vector_index"):
            before = self.storage.vector_state()["gen"]
            self.correct()
            self.wait_applied_past_checkpoint()
            published = self.service.checkpoint_vector_index()
            after = self.storage.vector_state()["gen"]
            files = list(Path(f"{self.config.vector_index.index_path}.generations").glob(f"{after}.*"))
            proof = {"kind": "checkpoint", "published": bool(published and after != before),
                     "bytes": sum(p.stat().st_size for p in files)}
        else:
            path = Path(self.config.vector_index.index_path)
            before = path.stat().st_mtime_ns if path.exists() else 0
            self.correct()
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
        """The normal surfaces must add and remove vector rows on this head."""
        before = self.sql_vector_ids()
        first = self.remember(self.text("preflight"))
        added = self.sql_vector_ids() - before
        replacement = first and self.supersede(first, self.text("preflight"))
        removed = self.retention_pass()
        after = self.sql_vector_ids()
        result = {"remember_ok": bool(first), "vector_rows_added": len(added), "supersede_ok": bool(replacement),
                  **removed, "added_row_deleted": bool(added) and not (added & after),
                  "relay_exchange_ok": self.relay_exchange(), **self.quiescence_check()}
        result["passed"] = bool(first and replacement and len(added) == 1 and result["added_row_deleted"]
                                and removed["vector_rows_deleted"] >= 1
                                and result["relay_exchange_ok"] and result["ids_equal"])
        return result


class Workload:
    """Background traffic at a per-hour rate, plus the retention pass that deletes superseded memories."""

    def __init__(self, head: Head, factor: float, pool: list[str] | None = None) -> None:
        self.head, self.lock = head, threading.Lock()
        self.pool = pool if pool is not None else [m for m in (head.remember(head.text("decision")) for _ in range(10)) if m]
        self.deleted: Counter[str] = Counter()
        rate = {k: v * factor / 3600 for k, v in PROXY_PER_HOUR.items()}
        self.loads = {
            "relay": Load("relay", head.relay_exchange, rate["relay"]),
            "adds": Load("adds", self.add, rate["adds"]),
            "supersedes": Load("supersedes", self.supersede, rate["removals"]),
            "searches": Load("searches", lambda: head.search(head.text("decision")), rate["searches"]),
            "retention": Load("retention", self.retention, 1 / 60),
        }

    def add(self) -> bool:
        memory_id = self.head.remember(self.head.text("decision"))
        if memory_id:
            with self.lock:
                self.pool.append(memory_id)
        return bool(memory_id)

    def supersede(self) -> bool:
        with self.lock:
            target = self.pool.pop(0) if self.pool else None
        replacement = target and self.head.supersede(target, self.head.text("decision"))
        if replacement:
            with self.lock:
                self.pool.append(replacement)
        return bool(replacement)

    def retention(self) -> bool:
        stats = self.head.retention_pass()
        with self.lock:
            self.deleted.update(stats)
        return True

    def start(self) -> Workload:
        for load in self.loads.values():
            load.start()
        return self

    def halt(self) -> None:
        for load in self.loads.values():
            load.halt()

    def max_lag(self) -> float:
        return max(load.lag() for load in self.loads.values())

    def report(self, spans) -> dict:
        return {name: {k: v for k, v in load.window(spans).items() if k not in ("latency", "service")}
                for name, load in self.loads.items()} | {"retention_deleted": dict(self.deleted)}


def probes(head: Head, relay_per_s: float, search_per_s: float) -> dict[str, Load]:
    count = Counter()

    def search() -> bool:
        count["n"] += 1
        return head.search(f"seed {entry_id(count['n'] * 7919 % 1000)}")
    return {"relay_probe": Load("relay_probe", head.relay_probe, relay_per_s).start(),
            "search_probe": Load("search_probe", search, search_per_s).start()}


def windows(head: Head, count: int, gap: float, tail: float = 1.0) -> dict:
    """Snapshot events: in-write spans (actual save, or write and commit) and the wider matched wall spans."""
    wall, in_write, proofs = [], [], []
    with Usage() as usage:
        for _ in range(count):
            event = head.snapshot_event()
            wall.append((event["start"], event["end"] + tail))
            if event["write"]:
                in_write.append(event["write"])
            proofs.append({k: event[k] for k in ("kind", "published", "bytes")} | {
                "wall_seconds": round(event["end"] - event["start"], 3),
                "write_seconds": round(event["write"][1] - event["write"][0], 3) if event["write"] else None})
            time.sleep(gap)  # Drain between windows.
    return {"wall": wall, "in_write": in_write, "proofs": proofs, "usage": usage.result}


def event_report(probe: dict[str, Load], events: dict, problems: list[str], label: str) -> dict:
    """Probe outcomes in actual writes and in the wider wall windows; thin tails are counted, not judged."""
    proofs = events["proofs"]
    if not proofs or not all(p["published"] and p["write_seconds"] is not None for p in proofs):
        problems.append(f"{label}: a snapshot window has no published write")
    return {"in_write": phase_report(probe, events["in_write"]), "wall": phase_report(probe, events["wall"]),
            "proofs": proofs, "usage": events["usage"], "written_mb": round(sum(p["bytes"] for p in proofs) / 2**20, 1)}


def phase_report(loads: dict[str, Load], spans) -> dict:
    return {name: load.window(spans) for name, load in loads.items()}


def halt_all(loads, problems: list[str], label: str) -> float:
    """Stop every load at one instant (no call due after it starts), then join; returns that instant."""
    loads, end = list(loads), time.perf_counter()
    for load in loads:
        load.halted_at = load.halted_at or end
        load.stop.set()
    for load in loads:
        load.halt()
        if load.stuck:
            problems.append(f"{label}: {load.name} still in flight after halt")
    return end


def write_report(path: str | None, report: dict) -> None:
    if path:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(report, indent=1), encoding="utf-8")


# ---------------------------------------------------------------- c1 segment and orchestration

def segment(args) -> dict:
    root = Path(args.root)
    isolate(root)
    head = Head(root, args.dims)
    problems: list[str] = []
    imported = Path(__import__("app").__file__).resolve().is_relative_to(Path(os.environ[SRC_ENV]).resolve())
    result = {"head": args.label, "imported_from_src": imported, "disposable": head.disposable(), "problems": problems}
    if not imported or not all(result["disposable"].values()):
        problems.append("head import or disposable paths")
        return result
    result["seed"] = head.seed(args.entries)
    result["ready_seconds"] = head.start(timeout=args.ready_timeout)
    if not hasattr(head.service, "checkpoint_vector_index"):  # C1 main only: its reconcile walk sets convergence.
        head.convergence_timeout = main_walk_timeout(args.entries)
    result["convergence_timeout_seconds"] = head.convergence_timeout
    try:
        result["preflight"] = head.preflight()
        if not result["preflight"]["passed"]:
            problems.append("preflight failed")
            return result
        work = Workload(head, 1.0)
        started = time.perf_counter()
        work.start()
        probe = probes(head, 4.0, 1.0)
        with Usage() as quiet_usage:
            quiet = (time.perf_counter(), time.perf_counter() + args.quiet)
            time.sleep(args.quiet)
        control = phase_report(probe, [quiet])
        if not all(r["sustained"] for r in control.values()):
            halt_all([*probe.values(), *work.loads.values()], problems, "segment")
            problems.append("quiet control did not keep its schedule")
            return result | {"quiet_control": control}
        events = windows(head, args.events, gap=10.0)
        end = halt_all([*probe.values(), *work.loads.values()], problems, "segment")
        result.update({
            "quiet_control": control | {"usage": quiet_usage.result},
            "events": event_report(probe, events, problems, "segment"),
            "workload": work.report([(started, end)]),
            "quiescence": head.quiescence_check(), "idle": idle_verdict(head.idle_cost()), "http_status": dict(head.status),
            "no_5xx": status_verdict(head.status),
        })
        if hasattr(head.service, "checkpoint_vector_index"):  # The existing gate applies to the candidate.
            result["checkpoint"] = checkpoint_verdict(control, phase_report(probe, events["in_write"]), list(probe),
                                                      events["in_write"])
        if not drained(result["quiescence"]):
            problems.append("quiescence not exact")
    finally:
        head.stop()
    return result


def run_child(src: str | None, argv: list[str], timeout: float) -> tuple[int | None, str]:
    env = {**os.environ}
    if src:
        env[SRC_ENV] = str(Path(src).resolve())
    try:
        proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), *argv], env=env, timeout=timeout,
                              capture_output=True, text=True)
    except subprocess.TimeoutExpired:
        return None, "timeout"
    if proc.returncode not in (0, 137):
        sys.stderr.write(proc.stderr[-6000:])  # The job log keeps the detail; the report keeps a category.
    return proc.returncode, error_category(proc.stderr, proc.returncode)


def git_sha(src: str) -> str | None:
    proc = subprocess.run(["git", "-C", src, "rev-parse", "HEAD"], capture_output=True, text=True)
    return proc.stdout.strip() or None


def c1(args) -> dict:
    shas = {"main": git_sha(args.main_src), "candidate": git_sha(args.candidate_src)}
    problems: list[str] = []
    if not all(shas.values()) or shas["main"] == shas["candidate"]:
        problems.append("head SHAs missing or equal")
    parts = []
    for label in ("main", "candidate", "candidate", "main"):
        src = args.main_src if label == "main" else args.candidate_src
        with tempfile.TemporaryDirectory(prefix="envelope-", ignore_cleanup_errors=True) as tmp:
            out = Path(tmp) / "part.json"
            log(f"segment {label}")
            code, category = run_child(src, ["segment", "--label", label, "--root", tmp, "--output", str(out),
                                             "--entries", str(args.entries), "--dims", str(args.dims),
                                             "--events", str(args.events), "--quiet", str(args.quiet),
                                             "--ready-timeout", str(args.ready_timeout)], timeout=3600)
            part = json.loads(out.read_text()) if out.exists() else {"head": label, "error": category}
            parts.append(part | {"sha": shas[label]})
            if code not in (0, 1) or "error" in part or part.get("problems"):  # 1 is a measured miss, not broken.
                problems.append(f"{label} segment: {part.get('error') or '; '.join(part.get('problems', [])) or category}")
    seeds = {p.get("seed", {}).get("ids_digest") for p in parts}
    if len(seeds) != 1:
        problems.append("segments were not seeded identically")
    report = {"case": "c1", "entries": args.entries, "shas": shas, "segments": parts, "problems": problems}
    if not problems:
        report |= c1_verdicts(parts)
    return report


def c1_verdicts(parts: list[dict]) -> dict:
    """Candidate segments keep the existing same-run checkpoint gate; candidate versus main p99 is reported
    against the proposed 50 ms margin, which is not approved, so it is never a pass."""
    verdicts = {}
    for i, part in enumerate((p for p in parts if p["head"] == "candidate"), 1):
        verdicts |= {f"checkpoint_candidate_{i}": part["checkpoint"], f"idle_candidate_{i}": part["idle"]}
    for i, part in enumerate(parts, 1):
        verdicts[f"no_5xx_segment_{i}"] = part["no_5xx"]
    delta = {}
    for name in ("relay_probe", "search_probe"):
        p99 = {head: [p["events"]["in_write"][name]["latency"].get("p99_ms") for p in parts if p["head"] == head]
               for head in ("main", "candidate")}
        n = {head: [p["events"]["in_write"][name]["latency"]["n"] for p in parts if p["head"] == head]
             for head in ("main", "candidate")}
        delta[name] = {"main_p99_ms": p99["main"], "candidate_p99_ms": p99["candidate"], "in_write_n": n}
    verdicts["comparison"] = {"probes": delta, "margin_ms": 50, "verdict": "inconclusive",
                              "why": ["proposed_margin_not_approved"]}
    return verdicts


# ---------------------------------------------------------------- c23 and its crash arm

def main_walk_timeout(rows: int) -> float:
    """main reaches a new row by walking 50 rows per 2 s cycle in ID order; allow the full walk plus half."""
    return max(600.0, rows / 50 * 2 * 1.5)


def judge(phase: dict, **checks: dict[str, bool]) -> dict:
    """Set the phase verdict from named checks: invalid (evidence broken) > miss (capacity) > inconclusive."""
    failed = {level: [name for name, ok in named.items() if not ok] for level, named in checks.items()}
    phase["verdict"] = next((level for level in ("invalid", "miss", "inconclusive") if failed.get(level)), "pass")
    phase["why"] = failed.get(phase["verdict"], [])
    return phase


def drained(check: dict) -> bool:
    return check["quiescent"] and check["ids_equal"]


def net_rows(rows: int, workload: dict, extra_adds: int = 0, extra_supersedes: int = 0) -> dict:
    """Vector rows: +1 per add or supersede (its new memory), -1 per row the retention pass deleted."""
    adds = workload["adds"]["ok"] + extra_adds
    supersedes = workload["supersedes"]["ok"] + extra_supersedes
    deleted = workload["retention_deleted"].get("vector_rows_deleted", 0)
    return {"adds_ok": adds, "supersedes_ok": supersedes, "vector_rows_deleted": deleted, "net_vector_rows": rows,
            "net_rows_match": rows == adds + supersedes - deleted}


def steady(head: Head, probe: dict[str, Load], factor: float, seconds: float, every: float, lag_limit: float,
           problems: list[str]) -> dict:
    """Capacity at ``factor``: counters and trace over one window; stops early when the schedule slips."""
    work = Workload(head, factor)
    if not head.wait_quiescent(600):  # The pool seed is drained before the window opens.
        return judge({"factor": factor, "precondition": "not quiescent"}, invalid={"quiescent_before": False})
    rows0, (rev0, applied0) = len(head.sql_vector_ids()), head.counters()
    start, trace, stopped = time.perf_counter(), [], None
    work.start()
    with Usage() as usage:
        while time.perf_counter() - start < seconds:
            trace.append((round(time.perf_counter() - start, 1), head.residual()))
            if work.max_lag() > lag_limit:
                stopped = f"schedule slipped past {lag_limit:.0f} s"
                break
            time.sleep(every)
        end = halt_all(work.loads.values(), problems, f"steady {factor}x")  # Counts below are then final.
        rev1, applied1 = head.counters()
        rows1 = len(head.sql_vector_ids())
    loads = work.report([(start, end)])
    drain = head.quiescence_check()
    xs, ys = [t for t, r in trace], [r for t, r in trace]
    slope = statistics.linear_regression(xs, ys).slope * 60 if len(trace) >= 3 and len(set(xs)) > 1 else None
    ops = net_rows(rows1 - rows0, loads)
    result = {
        "factor": factor, "usage": usage.result, "stopped_early": stopped, "residual_trace": trace,
        "residual_slope_per_min": None if slope is None else round(slope, 2),
        # Revisions count every row change (a superseded row counts its insert and its delete); one ID
        # changed twice before it is applied is applied once, at the later revision.
        "revisions": {"dirty": rev1 - rev0, "applied": applied1 - applied0, "residual_start": rev0 - applied0,
                      "residual_end": rev1 - applied1},
        "operations": ops, "workload": loads, "probes": phase_report(probe, [(start, end)]), "final_drain": drain,
    }
    growing = slope is not None and slope * (end - start) / 60 > BATCH
    return judge(result,
                 invalid={"net_rows_match": ops["net_rows_match"], "final_drain_exact": drained(drain)},
                 miss={"schedule_kept": not stopped, "backlog_not_growing": not growing,
                       **{f"{name}_sustained": r["sustained"] for name, r in loads.items() if name != "retention_deleted"}},
                 inconclusive={"adds_observed": ops["adds_ok"] > 0, "deletes_observed": ops["vector_rows_deleted"] > 0})


def burst(head: Head, probe: dict[str, Load], t: float, problems: list[str]) -> dict:
    """Overload on top of the planned 10x mix (Relay included). One deadline, 10 minutes from the last burst
    mutation, covers deleting what the burst superseded and draining the replay of those deletes."""
    work = Workload(head, 10.0)
    if not head.wait_quiescent(600):
        return judge({"precondition": "not quiescent"}, invalid={"quiescent_before": False})
    rows0, before, target_vectors = len(head.sql_vector_ids()), head.residual(), set()

    def burst_supersede() -> bool:
        with work.lock:
            target = work.pool.pop(0) if work.pool else None
        vectors = head.vector_ids_of(target) if target else set()  # Captured before any pass can delete them.
        replacement = target and head.supersede(target, head.text("decision"))
        if replacement:
            target_vectors.update(vectors)
            with work.lock:
                work.pool.append(replacement)
        return bool(replacement)
    planned = {"burst_adds": round(1000 * t), "burst_supersedes": round(500 * t)}  # 1000 + 500 over 300 s.
    extra = [Load("burst_adds", work.add, 1000 / 300), Load("burst_supersedes", burst_supersede, 500 / 300)]
    start = time.perf_counter()
    work.start()
    with Usage() as usage:
        for load in extra:
            load.start()
        time.sleep(300 * t)
        end = halt_all(extra, problems, "burst")
        deadline = end + 600 * max(t, 0.1)
        for _ in range(20):  # Retention deletes in batches; run passes until one deletes nothing.
            stats = head.retention_pass()
            with work.lock:
                work.deleted.update(stats)
            if not stats["vector_rows_deleted"]:
                break
        target_deleted = len(target_vectors - head.sql_vector_ids())
        drain, milestone_at, drained_at = [], None, None
        while time.perf_counter() < deadline:  # Drain starts after the last burst-driven delete; no reset.
            residual = head.residual()
            drain.append((round(time.perf_counter() - end, 1), residual))
            if residual is not None and milestone_at is None and residual <= (before or 0) + BATCH:
                milestone_at = drain[-1][0]  # Intermediate: within one replay batch of the pre-burst residual.
            if residual is not None and residual <= (before or 0):
                drained_at = drain[-1][0]  # Back to the pre-burst residual.
                break
            time.sleep(5 * max(t, 0.1))
        background_end = halt_all(work.loads.values(), problems, "burst background")
        rows1 = len(head.sql_vector_ids())
    offered = {load.name: load.window([(start, end)]) | {"planned": planned[load.name],
                                                          "shortfall": max(0, planned[load.name] - load.window([(start, end)])["ok"])}
               for load in extra}
    background = work.report([(start, background_end)])
    ops = net_rows(rows1 - rows0, background, offered["burst_adds"]["ok"], offered["burst_supersedes"]["ok"])
    final = head.quiescence_check()  # After stopping the background load; its own time is recorded.
    result = {"before": before, "offered": offered, "background": background, "operations": ops,
              "burst_target_vectors": len(target_vectors), "burst_target_vectors_deleted": target_deleted,
              "drain_trace": drain, "within_batch_seconds": milestone_at, "drained_seconds": drained_at,
              "deadline_seconds": round(deadline - end, 1),
              "exact_quiescence_seconds_after_background_stop": final["seconds"], "final_drain": final,
              "usage": usage.result,
              "probes": phase_report(probe, [(start, background_end)])}
    return judge(result,
                 invalid={"net_rows_match": ops["net_rows_match"], "final_drain_exact": drained(final)},
                 miss={"planned_adds_ran": not offered["burst_adds"]["shortfall"] and offered["burst_adds"]["sustained"],
                       "planned_supersedes_ran": not offered["burst_supersedes"]["shortfall"]
                       and offered["burst_supersedes"]["sustained"],
                       "relay_10x_sustained": background["relay"]["sustained"],
                       "burst_targets_deleted": target_deleted == len(target_vectors),
                       "drained_within_bound": drained_at is not None},
                 inconclusive={"burst_targets_observed": len(target_vectors) > 0})


def immediate_correction(head: Head) -> dict:
    """/memory/{id}/correct swaps the memory's vector in the served index within the request.

    Periodic replay is disabled for the witness (test seam), so membership can only change in the request.
    """
    import core.vector_embed as ve

    memory_id = head.remember(head.text("correction"))
    if not head.wait_quiescent(60):
        return judge({"precondition": "not quiescent"}, invalid={"quiescent_before": False})
    before = head.vector_ids_of(memory_id)
    corrected_text = head.text("correction")
    replay = ve.replay_dirty
    ve.replay_dirty = lambda *args, **kwargs: 0
    try:
        response = head.post(f"/memory/{memory_id}/correct", {"corrected_text": corrected_text, "reason": "envelope"})
        known = head.service._vector_index.known_entry_ids()
        after = head.vector_ids_of(memory_id)
        found = head.post("/query", {"text": corrected_text, "limit": 5, "visibility": "private", **SCOPE}) or {}
    finally:
        ve.replay_dirty = replay
    result = {"replay_disabled": True, "corrected": bool(response and response.get("corrected")),
              "vector_replaced": bool(after) and after != before,
              "new_vector_served": bool(after) and after <= known, "old_vector_gone": not ((before - after) & known),
              "returned_by_search": any(r.get("memory_object_id") == memory_id for r in found.get("results", []))}
    return judge(result, invalid={"corrected": result["corrected"], "vector_replaced": result["vector_replaced"]},
                 miss={k: result[k] for k in ("new_vector_served", "old_vector_gone", "returned_by_search")})


def checkpoint_verdict(control: dict, in_write: dict, probes_: list[str], spans: list[tuple[float, float]],
                       *, control_sustained: bool = True, context: dict | None = None) -> dict:
    """Existing gate: probe p99 during the actual writes within 50 ms of a sustained same-rate control.

    Deltas are always reported. With fewer than P99_MIN_SAMPLES successful samples on either side, or an
    unsustained control, the verdict is inconclusive whatever the delta.
    """
    rows = {}
    for name in probes_:
        ctl, hit = control[name], in_write[name]
        rows[name] = {"control_ok": ctl["ok"], "in_write_ok": hit["ok"], "control_p99_ms": ctl["latency"].get("p99_ms"),
                      "in_write_p99_ms": hit["latency"].get("p99_ms"),
                      "delta_ms": round(hit["latency"]["p99_ms"] - ctl["latency"]["p99_ms"], 2)
                      if ctl["latency"]["n"] and hit["latency"]["n"] else None}
    result = {"probes": rows, "in_write_seconds": round(sum(b - a for a, b in spans), 3), "windows": len(spans),
              "min_samples": P99_MIN_SAMPLES, "control_sustained": control_sustained} | ({"context": context} if context else {})
    enough = {f"{n}_samples": min(r["control_ok"], r["in_write_ok"]) >= P99_MIN_SAMPLES for n, r in rows.items()}
    within = {f"{n}_within_50ms": r["delta_ms"] is None or r["delta_ms"] <= 50 for n, r in rows.items()}
    if not (control_sustained and all(enough.values())):
        return judge(result, inconclusive={"sustained_control": control_sustained, **enough})
    return judge(result, miss=within)


def idle_verdict(idle: dict) -> dict:
    """Existing bar: idle cycle under 0.1 ms, median and p99."""
    return judge(dict(idle), miss={"median_under_0.1ms": idle["median_ms"] < 0.1, "p99_under_0.1ms": idle["p99_ms"] < 0.1})


def status_verdict(status: dict) -> dict:
    errors = {route: n for route, n in status.items() if route.rsplit(" ", 1)[-1][:1] == "5"}
    return judge({"5xx": errors}, miss={"no_5xx": not errors})


def normal_load(head: Head, seconds: float, problems: list[str]) -> dict:
    from app.main import RECONCILE_INTERVAL_SECONDS

    work = Workload(head, 1.0)
    before = head.quiescence_check()
    if not drained(before):
        return judge({"before": before}, invalid={"exact_start": False})
    rows0 = before["rows"]
    index = head.service._vector_index
    trace = []
    start = time.perf_counter()
    phase = "load"

    def sample() -> dict:
        rev, applied = head.counters()
        state = head.storage.vector_state()
        row = {"utc": dt.datetime.now(dt.timezone.utc).isoformat(), "seconds": time.perf_counter() - start,
               "phase": phase, "epoch": state["epoch"], "rev": rev, "applied_rev": applied,
               "same_holder": head.service._vector_index is index, "generation": state["gen"]}
        trace.append(row)
        return row

    first = sample()
    checkpoint = None
    probe = {}
    loads = []
    try:
        work.start()
        probe = probes(head, 1.0, 0.25)
        loads = [*work.loads.values(), *probe.values()]
        while time.perf_counter() < start + seconds:
            sample()
            if checkpoint is None and time.perf_counter() >= start + seconds / 2:
                checkpoint = head.service.checkpoint_vector_index()
                sample()
            time.sleep(RECONCILE_INTERVAL_SECONDS)
    finally:
        end = halt_all(loads, problems, "normal load")
    phase = "drain"
    last = sample()
    while last["rev"] != last["applied_rev"] and time.perf_counter() < end + 60:
        time.sleep(RECONCILE_INTERVAL_SECONDS)
        last = sample()
    exact = head.quiescence_check()
    last = sample()
    workload = work.report([(start, end)])
    foreground = phase_report(probe, [(start, end)])
    operations = net_rows(exact["rows"] - rows0, workload)
    load_lag = [r["rev"] - r["applied_rev"] for r in trace if r["phase"] == "load"]
    final_third = [r["rev"] - r["applied_rev"] for r in trace
                   if r["phase"] == "load" and r["seconds"] >= seconds * 2 / 3]
    return judge(
        {"before": before, "trace": trace, "checkpoint_published": checkpoint, "operations": operations,
         "workload": workload, "probes": foreground, "final_drain": exact},
        invalid={"stable_epoch_and_holder": all(r["same_holder"] and r["epoch"] == first["epoch"] for r in trace),
                 "net_rows_match": operations["net_rows_match"]},
        miss={"bounded_lag_under_load": bool(final_third) and min(load_lag) >= 0
              and max(load_lag) <= BATCH and min(final_third) == 0,
              "exact_drain": last["rev"] == last["applied_rev"] and drained(exact),
               **{name: value["sustained"] and 0 < value["scheduled"] == value["completed"] == value["ok"]
                 for name, value in (workload | foreground).items() if name != "retention_deleted"}},
        inconclusive={"published_during_load": checkpoint and last["generation"] != first["generation"],
                      "adds_observed": operations["adds_ok"] > 0,
                      "deletes_observed": operations["vector_rows_deleted"] > 0},
    )


def c23(args) -> dict:
    root = Path(tempfile.mkdtemp(prefix="envelope-c23-"))
    try:
        isolate(root)
        result = c23_foreground(root, args)
        if result["problems"] or args.startup_only or args.normal_load_only:
            return result
        write_report(args.output, result | {"crash": "pending"})  # Foreground evidence survives a failed crash arm.
        log("crash arm")
        result["crash"] = {kill: crash_case(root, args, kill) for kill in ("checkpoint", "shadow")}
        for kill, case in result["crash"].items():
            if not case["qualified"]:
                result["problems"].append(f"crash {kill}: {', '.join(case['failed'])}")
        return result
    finally:
        shutil.rmtree(root, ignore_errors=True)
        if root.exists():
            log("run folder could not be removed")


def c23_foreground(root: Path, args) -> dict:
    head = Head(root, args.dims)
    t, problems = args.time_scale, []
    result = {"case": "c23", "entries": args.entries, "time_scale": args.time_scale, "disposable": head.disposable(),
              "problems": problems}
    if not all(result["disposable"].values()):
        problems.append("disposable paths")
        return result
    with Usage() as seed_usage:
        result["seed"] = head.seed(args.entries)
    files_after_seed = head.file_sizes()
    with Usage() as build_usage:
        result["ready_seconds"] = head.start()
    # Process write-transfer bytes (all writes, not physical disk), split by phase, with file evidence.
    # Build includes the three Relay turns start() registers. Publication-window bytes are process-wide over each
    # generation write, so concurrent writers are included: not physical disk or exact snapshot bytes.
    result["startup_split"] = {"seed": seed_usage.result, "files_after_seed": files_after_seed,
                               "build": build_usage.result, "files_after_build": head.file_sizes(),
                               "publications_in_build": len(head.write_bytes),
                               "publication_window_process_written_mb_inclusive": round(sum(head.write_bytes) / 2**20, 1)}
    if args.startup_only:
        result |= {"case": "c23-startup", "mode": "startup write attribution only; not envelope qualification",
                   "build_committed": build_committed(head)}
        if not all(v for k, v in result["build_committed"].items() if isinstance(v, bool)):
            problems.append("build did not reach its committed generation")
        head.stop()
        return result
    probe: dict[str, Load] = {}
    try:
        result["preflight"] = head.preflight()
        if not result["preflight"]["passed"]:
            problems.append("preflight failed")
            return result
        if args.normal_load_only:
            result["case"] = "c23-normal-load"
            result["normal_load"] = normal_load(head, 300 * t, problems)
            result["http_status"] = dict(head.status)
            result["no_5xx"] = status_verdict(head.status)
            return result
        log("baseline rate")
        probe = probes(head, 1.0, 0.25)
        work = Workload(head, 1.0)
        base_start = time.perf_counter()
        work.start()
        with Usage() as quiet_usage:
            quiet = (time.perf_counter(), time.perf_counter() + 300 * t)
            time.sleep(300 * t)
        control = phase_report(probe, [quiet]) | {"usage": quiet_usage.result}
        result["baseline"] = {"quiet_control": control}
        if not all(control[name]["sustained"] for name in probe):
            halt_all(work.loads.values(), problems, "baseline")
            problems.append("quiet control did not keep its schedule")
            return result
        events = windows(head, args.windows, gap=20.0)
        base_end = halt_all(work.loads.values(), problems, "baseline")
        result["checkpoint_baseline"] = checkpoint_verdict(control, phase_report(probe, events["in_write"]), list(probe),
                                                           events["in_write"])
        result["baseline"] |= {"events": event_report(probe, events, problems, "baseline"),
                               "workload": work.report([(base_start, base_end)]), "drain": head.quiescence_check()}
        if not drained(result["baseline"]["drain"]):
            problems.append("baseline drain not exact")
        if problems:
            return result
        log("steady 10x")
        result["steady_10x"] = steady(head, probe, 10.0, 900 * t, 10 * t, max(2.0, 60 * t), problems)
        log("forced windows at 10x")
        work = Workload(head, 10.0).start()
        events = windows(head, max(1, args.windows // 2), gap=20.0)
        halt_all(work.loads.values(), problems, "10x windows")
        result["windows_10x"] = event_report(probe, events, problems, "10x windows") | {"drain": head.quiescence_check()}
        in_write_10x = phase_report(probe, events["in_write"])
        steady_control = result["steady_10x"].get("probes", {})
        sustained_10x = bool(steady_control) and all(
            r["sustained"] for k, r in result["steady_10x"].get("workload", {}).items() if k != "retention_deleted"
        ) and not result["steady_10x"].get("stopped_early") and all(steady_control[n]["sustained"] for n in probe)
        result["checkpoint_10x"] = checkpoint_verdict(  # Judged against the 10x steady control; 1x is context only.
            steady_control if sustained_10x else control, in_write_10x, list(probe), events["in_write"],
            control_sustained=sustained_10x,
            context={"versus_1x_quiet_control": checkpoint_verdict(control, in_write_10x, list(probe), events["in_write"])["probes"]})
        if not drained(result["windows_10x"]["drain"]):
            problems.append("10x windows drain not exact")
        log("burst")
        result["burst"] = burst(head, probe, t, problems)
        halt_all(probe.values(), problems, "probes")
        result["quiescence"] = head.quiescence_check()
        if not drained(result["quiescence"]):
            problems.append("final quiescence not exact")
        result["immediate_correction"] = immediate_correction(head)
        result["idle"] = idle_verdict(head.idle_cost())
        result["http_status"] = dict(head.status)
        result["no_5xx"] = status_verdict(head.status)
        for name in ("steady_10x", "burst", "immediate_correction"):
            if result[name]["verdict"] == "invalid":
                problems.append(f"{name}: {', '.join(result[name]['why'])}")
    finally:
        halt_all(probe.values(), [], "probes")
        head.stop()
    return result


def build_committed(head: Head) -> dict:
    """The first build is committed: SQLite names the served generation, its files exist and IDs match exactly."""
    from storage.vector_index import generation_dir, generation_files

    state, index = committed_state(head.storage), head.service._vector_index
    vectors, ids = generation_files(generation_dir(Path(head.config.vector_index.index_path)), state["gen"]) \
        if state["gen"] else (Path(), Path())
    check = head.quiescence_check()
    return {"committed_gen": state["gen"], "served_gen": index.generation,
            "gen_committed": bool(state["gen"]) and state["gen"] == index.generation,
            "generation_files": vectors.is_file() and ids.is_file(), "no_rebuild_pending": not state["rebuild_op"],
            "ids_equal": check["ids_equal"], "rows": check["rows"]}


def committed_state(storage) -> dict:
    """The committed pointer and progress, plus the dirty rows still untrimmed."""
    from sqlalchemy import text

    state = storage.vector_state()
    with storage._engine.connect() as connection:
        dirty = connection.execute(text("SELECT count(*) FROM vector_dirty")).scalar()
    return {k: state.get(k) for k in ("gen", "rev", "rebuild_op", "rebuild_gen", "rebuild_cursor")} | {"dirty_rows": dirty}


def sql_ids(storage) -> set[str]:
    from sqlalchemy import text

    with storage._engine.connect() as connection:
        return {row[0] for row in connection.execute(text("SELECT id FROM index_entries WHERE index_type = 'vector'"))}


def crash_child(args) -> int:
    """Run the candidate on an existing store and exit abruptly inside the named stage's generation write."""
    import core.rebuild_coordinator as rc
    import core.vector_embed as ve
    import storage.vector_index as vim
    from storage.sqlite import SQLiteStorageProvider

    isolate(Path(args.root))
    model = "envelope-model-2" if args.kill == "shadow" else "envelope-model"
    stage = {"active": False, "writing": None}

    def staged(function):  # Marks the stage whose write the seam may kill.
        def wrapper(*a, **k):
            stage["active"] = True
            try:
                return function(*a, **k)
            finally:
                stage["active"] = False
        return wrapper

    write_generation = ve.write_generation

    def recording_write(directory, gen, snapshot):
        stage["writing"] = gen
        return write_generation(directory, gen, snapshot)
    ve.write_generation = recording_write
    if args.kill == "shadow":
        rc.RebuildCoordinator._save_progress = staged(rc.RebuildCoordinator._save_progress)
        # Labelled seam-only settings: progress saves often enough that one commits before the kill.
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
    else:
        ve.VectorEmbedder.checkpoint = staged(ve.VectorEmbedder.checkpoint)
    head = Head(Path(args.root), args.dims, model=model)
    if not all(head.disposable().values()):
        return 3
    witness = SQLiteStorageProvider(head.config.sqlite_url, head.config.resolved_relay_sqlite_url)
    real_fsync = vim._fsync
    extra: dict = {}
    no_write = Path(args.root, f"nowrite-{args.kill}.json")

    def killing_fsync(fd):
        state = committed_state(witness)
        ready = stage["active"] and stage["writing"] and stage["writing"] not in (state["gen"], state["rebuild_gen"])
        if ready and (args.kill == "checkpoint" or state["rebuild_cursor"]):  # Shadow: after one committed save.
            ids = sql_ids(witness)
            Path(args.root, f"crash-{args.kill}.json").write_text(json.dumps(
                {"stage": args.kill, "committed": state, "writing_gen": stage["writing"], "rows": len(ids),
                 "ids_digest": digest(ids), **extra}))
            os._exit(137)
        real_fsync(fd)

    if args.kill == "shadow":
        vim._fsync = killing_fsync
        head.start(timeout=3600)  # The old index serves while the shadow rebuild runs; the seam exits.
        deadline = time.monotonic() + 3600
        while time.monotonic() < deadline:
            time.sleep(1)
            if not committed_state(witness)["rebuild_op"]:  # Finished without a committed save to kill.
                log("shadow rebuild finished before a progress save; no kill")
                return 1
        return 1
    head.start()
    before = sql_ids(witness)
    for _ in range(20):
        head.remember(head.text("pre-crash"))
    extra["new_vector_ids"] = sorted(sql_ids(witness) - before)
    ready = head.wait_applied_past_checkpoint()
    index = head.service._vector_index
    extra["precondition"] = {"applied_rev": index.applied_rev, "covered_rev": index.covered_rev,
                             "generation": index.generation}
    if not ready:
        no_write.write_text(json.dumps({"reason": "applied_rev <= covered_rev before the checkpoint", **extra}))
        return 1
    vim._fsync = killing_fsync
    returned = head.service.checkpoint_vector_index()
    no_write.write_text(json.dumps({"reason": "checkpoint returned without reaching the write seam",
                                    "returned": returned, "writing_gen": stage["writing"], **extra,
                                    "after": {"applied_rev": index.applied_rev, "covered_rev": index.covered_rev,
                                              "generation": index.generation}}))
    return 1


def verify_child(args) -> int:
    """Restart on the crashed store: committed state kept, resume (not rescan), exact IDs at quiescence."""
    import core.rebuild_coordinator as rc
    from storage.sqlite import SQLiteStorageProvider

    isolate(Path(args.root))
    model = "envelope-model-2" if args.kill == "shadow" else "envelope-model"
    head = Head(Path(args.root), args.dims, model=model)
    if not all(head.disposable().values()):
        return 3
    marker = json.loads(Path(args.root, f"crash-{args.kill}.json").read_text())
    storage = SQLiteStorageProvider(head.config.sqlite_url, head.config.resolved_relay_sqlite_url)
    at_restart, ids_at_restart = committed_state(storage), sql_ids(storage)
    storage._engine.dispose()
    gen_dir = Path(f"{head.config.vector_index.index_path}.generations")
    named = {at_restart["gen"], at_restart["rebuild_gen"]}
    orphans = {p: p.stat().st_size for p in gen_dir.glob("*") if p.name.split(".")[0] not in named}
    scan = {"first_after": "none", "rows": 0}
    process_one = rc.RebuildCoordinator._process_one_batch

    def witnessed(self):
        if scan["first_after"] == "none":
            scan["first_after"] = self._cursor
        rows = process_one(self)
        scan["rows"] += rows
        return rows
    rc.RebuildCoordinator._process_one_batch = witnessed
    started = time.perf_counter()
    head.start(timeout=3600)
    deadline = time.monotonic() + 3600
    while head.storage.vector_state()["rebuild_op"] and time.monotonic() < deadline:
        time.sleep(1)
    quiescence = head.quiescence_check()
    report = {
        "stage": marker["stage"], "committed_unchanged": at_restart == marker["committed"],
        "sql_ids_unchanged": digest(ids_at_restart) == marker["ids_digest"],
        "uncommitted_output_orphaned": any(p.name.startswith(marker["writing_gen"]) for p in orphans),
        "orphan_mb_before_start": round(sum(orphans.values()) / 2**20, 1),
        "orphan_mb_after_start": round(sum(p.stat().st_size for p in orphans if p.exists()) / 2**20, 1),
        "restart_seconds": round(time.perf_counter() - started, 1),
        "rebuild_finished": not head.storage.vector_state()["rebuild_op"],
        "scan_rows": scan["rows"], "total_rows": marker["rows"], **quiescence,
    }
    if marker.get("new_vector_ids"):  # The exact rows written after the accepted generation replay on restart.
        report["new_ids_served"] = set(marker["new_vector_ids"]) <= head.service._vector_index.known_entry_ids()
    if args.kill == "shadow":  # Resumed from the committed cursor, not rescanned from the start.
        report["resumed_from_cursor"] = (scan["first_after"] == marker["committed"]["rebuild_cursor"] is not None
                                         and scan["rows"] < marker["rows"])
    else:  # The committed generation served the restart; no rebuild ran.
        report["no_rebuild"] = scan["first_after"] == "none"
    head.stop()
    Path(args.output).write_text(json.dumps(report))
    return 0


def crash_case(root: Path, args, kill: str) -> dict:
    common = ["--root", str(root), "--dims", str(args.dims), "--kill", kill]
    marker = root / f"crash-{kill}.json"
    marker.unlink(missing_ok=True)
    code, category = run_child(None, ["crash-child", *common], timeout=7200)
    case = {"child_exit": code if code is not None else category}
    if code != 137 or not marker.exists() or json.loads(marker.read_text())["stage"] != kill:
        no_write = root / f"nowrite-{kill}.json"
        reason = json.loads(no_write.read_text()) if no_write.exists() else {"reason": "unrecorded"}
        return case | {"qualified": False, "failed": ["not killed inside the intended write"], "no_write": reason}
    out = root / f"verify-{kill}.json"
    code, category = run_child(None, ["verify-child", *common, "--output", str(out)], timeout=7200)
    if code != 0 or not out.exists():
        return case | {"qualified": False, "failed": [f"verify child {category}"]}
    case |= json.loads(out.read_text())
    gates = ["committed_unchanged", "sql_ids_unchanged", "uncommitted_output_orphaned", "rebuild_finished",
             "quiescent", "ids_equal", *(["resumed_from_cursor"] if kill == "shadow" else ["no_rebuild", "new_ids_served"])]
    case["failed"] = [gate for gate in gates if not case.get(gate)]
    case["qualified"] = not case["failed"]
    return case


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    c1p = sub.add_parser("c1")
    c1p.add_argument("--main-src", required=True)
    c1p.add_argument("--candidate-src", required=True)
    seg = sub.add_parser("segment")
    seg.add_argument("--label", required=True)
    seg.add_argument("--root", required=True)
    for p in (c1p, seg):
        p.add_argument("--entries", type=int, default=26000)
        p.add_argument("--events", type=int, default=25)
        p.add_argument("--quiet", type=float, default=120.0)
        p.add_argument("--ready-timeout", type=float, default=1800.0)
    c23p = sub.add_parser("c23")
    c23p.add_argument("--entries", type=int, default=260000)
    c23mode = c23p.add_mutually_exclusive_group()
    c23mode.add_argument("--startup-only", action="store_true", help="Stop after seed and first build (write attribution)")
    c23mode.add_argument("--normal-load-only", action="store_true", help="Run only sustained 1x load and exact drain")
    c23p.add_argument("--time-scale", type=float, default=1.0, help="Phase durations; below 1 only for plumbing checks")
    c23p.add_argument("--windows", type=int, default=6, help="Forced checkpoint windows at the baseline rate (half at 10x)")
    children = [sub.add_parser(name) for name in ("crash-child", "verify-child")]
    for child in children:
        child.add_argument("--root", required=True)
        child.add_argument("--kill", choices=["checkpoint", "shadow"], required=True)
    for p in (c1p, seg, c23p, *children):
        p.add_argument("--dims", type=int, default=768)
        p.add_argument("--output")
    args = parser.parse_args(argv)
    if args.command == "crash-child":
        return crash_child(args)
    if args.command == "verify-child":
        return verify_child(args)
    report = {"segment": segment, "c1": c1, "c23": c23}[args.command](args)
    verdicts = {name: phase["verdict"] for name, phase in report.items() if isinstance(phase, dict) and "verdict" in phase}
    if getattr(args, "normal_load_only", False):
        required = ["normal_load", "no_5xx"]
        if verdicts.get("normal_load") == "invalid":
            report["problems"].append("normal load: invalid evidence")
    else:
        required = [] if getattr(args, "startup_only", False) else REQUIRED.get(args.command, [])
    for name in required:  # An omitted required phase can never read as a pass.
        verdicts.setdefault(name, "missing")
    report |= {"valid": not report["problems"], "verdicts": verdicts, "platform": sys.platform,
               "python": sys.version.split()[0], "cpus": os.cpu_count()}
    write_report(args.output, report)
    if not report["valid"]:
        return 2  # Broken evidence.
    return 1 if set(verdicts.values()) - {"pass"} else 0  # 1: a measured miss or an inconclusive phase.


if __name__ == "__main__":
    raise SystemExit(main())
