"""Batched vector index saves and the startup sweep of leaked save temp files."""

from __future__ import annotations

import os
import threading
import time

import core.vector_embed as vector_embed
from app.main import _start_reconcile_thread
from core.vector_embed import VectorEmbedder
from core.vector_index_holder import VectorIndexHolder
from storage.vector_index import sweep_stale_temp_files


class _CountingIndex:
    def __init__(self, fail: bool = False) -> None:
        self.saves = 0
        self.fail = fail

    def save(self) -> None:
        if self.fail:
            raise OSError("disk full")
        self.saves += 1


def _embedder(monkeypatch, index, clock):
    monkeypatch.setattr(vector_embed.time, "monotonic", lambda: clock[0])
    return VectorEmbedder(storage=None, index_holder=VectorIndexHolder(index), enabled=True,
                          save_interval_seconds=300.0)


def test_saves_are_batched_to_one_per_interval_and_flushed_when_due(monkeypatch):
    clock, index = [1000.0], _CountingIndex()
    embedder = _embedder(monkeypatch, index, clock)

    for _ in range(25):  # One captured turn each: none may rewrite the index inside the interval.
        embedder.save_vector_index()
    embedder.flush_vector_index()
    assert index.saves == 0

    clock[0] += 301
    embedder.flush_vector_index()  # The periodic loop's flush once due.
    assert index.saves == 1
    embedder.flush_vector_index()  # Nothing pending: no rewrite.
    clock[0] += 301
    embedder.flush_vector_index()
    assert index.saves == 1

    embedder.save_vector_index()  # Due immediately after a quiet interval.
    assert index.saves == 2


def test_force_flush_persists_pending_changes_and_is_a_noop_when_clean(monkeypatch):
    clock, index = [1000.0], _CountingIndex()
    embedder = _embedder(monkeypatch, index, clock)
    embedder.flush_vector_index(force=True)
    assert index.saves == 0
    embedder.save_vector_index()
    embedder.flush_vector_index(force=True)
    assert index.saves == 1


def test_a_failed_save_stays_pending_and_is_retried(monkeypatch):
    clock, index = [1000.0], _CountingIndex(fail=True)
    embedder = _embedder(monkeypatch, index, clock)
    embedder.save_vector_index()
    embedder.flush_vector_index(force=True)
    assert index.saves == 0
    index.fail = False
    embedder.flush_vector_index(force=True)
    assert index.saves == 1


def test_reconcile_loop_flushes_when_due_and_forces_a_final_flush_on_stop():
    calls: list[bool] = []
    reconciled = threading.Event()

    class _Service:
        def reconcile_vector_index(self, *, raise_errors=False):
            reconciled.set()
            return 0

        def flush_vector_index(self, *, force=False):
            calls.append(force)

    threads: list[threading.Thread] = []
    stop = _start_reconcile_thread(_Service(), interval=0.01, owned_threads=threads)
    assert reconciled.wait(5)
    stop.set()
    threads[0].join(5)
    assert not threads[0].is_alive()
    assert False in calls and calls[-1] is True


def test_startup_sweep_removes_only_old_exact_save_temp_files(tmp_path):
    index_path = tmp_path / "vector_index"
    old = time.time() - 3600
    stale = ["vector_index.abcdef12.tmp", "vector_index.idmap.0123abcd.tmp", "vector_index.meta.89abcdef.tmp"]
    kept = [
        "vector_index", "vector_index.meta.json", "vector_index.idmap.json",
        "vector_index.ABCDEF99.tmp", "vector_index.abcdef123.tmp", "other.abcdef12.tmp",
        "vector_index.shadow.abcdef12.tmp",
    ]
    for name in stale + kept:
        (tmp_path / name).write_bytes(b"x")
        os.utime(tmp_path / name, (old, old))
    (tmp_path / "vector_index.fedcba98.tmp").write_bytes(b"x")  # A save in progress: recent.

    assert sweep_stale_temp_files(index_path) == len(stale)
    remaining = {p.name for p in tmp_path.iterdir()}
    assert remaining == set(kept) | {"vector_index.fedcba98.tmp"}
