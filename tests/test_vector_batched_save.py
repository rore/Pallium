"""Batched vector index saves: deferred per-item writes, immediate rare writes, publication safety."""

from __future__ import annotations

import threading

import core.vector_embed as vector_embed
from app.main import _start_reconcile_thread
from core.vector_embed import VectorEmbedder
from core.vector_index_holder import VectorIndexHolder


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
    holder = VectorIndexHolder(index)
    return VectorEmbedder(storage=None, index_holder=holder, enabled=True, save_interval_seconds=300.0), holder


def test_per_item_marks_are_batched_to_one_save_per_interval(monkeypatch):
    clock, index = [1000.0], _CountingIndex()
    embedder, _ = _embedder(monkeypatch, index, clock)
    for _ in range(25):  # A burst of captured items rewrites nothing inside the interval.
        embedder.mark_vector_index_changed()
    embedder.flush_vector_index()
    assert index.saves == 0
    clock[0] += 301
    embedder.flush_vector_index()  # The reconcile loop's due flush.
    assert index.saves == 1
    clock[0] += 301
    embedder.flush_vector_index()  # Nothing pending: no rewrite.
    assert index.saves == 1
    embedder.mark_vector_index_changed()  # Due at once after a quiet interval.
    assert index.saves == 2


def test_immediate_save_keeps_its_contract_and_clears_pending(monkeypatch):
    clock, index = [1000.0], _CountingIndex()
    embedder, _ = _embedder(monkeypatch, index, clock)
    embedder.mark_vector_index_changed()
    embedder.save_vector_index()  # Rare writers (corrections) persist now.
    assert index.saves == 1
    embedder.flush_vector_index(force=True)  # The pending mark was covered by that save.
    assert index.saves == 1


def test_a_failed_save_retries_once_per_interval_not_every_cycle(monkeypatch):
    clock, index = [1000.0], _CountingIndex(fail=True)
    embedder, _ = _embedder(monkeypatch, index, clock)
    clock[0] += 301
    embedder.mark_vector_index_changed()  # Due: attempts and fails.
    index.fail = False
    for _ in range(5):
        clock[0] += 2  # Reconcile cycles inside the interval.
        embedder.mark_vector_index_changed()
        embedder.flush_vector_index()
    assert index.saves == 0
    clock[0] += 301
    embedder.flush_vector_index()
    assert index.saves == 1
    embedder.flush_vector_index(force=True)  # Shutdown with nothing pending.
    assert index.saves == 1


def test_an_index_replaced_by_a_published_rebuild_is_never_saved(monkeypatch):
    clock, old = [1000.0], _CountingIndex()
    embedder, holder = _embedder(monkeypatch, old, clock)
    embedder.mark_vector_index_changed()
    new = _CountingIndex()
    with holder.publish_lock:  # As the rebuild coordinator publishes.
        holder.swap(new)
    embedder.flush_vector_index(force=True)
    embedder.save_vector_index()
    assert old.saves == 0 and new.saves == 1


def test_publication_and_save_are_serialized(monkeypatch):
    clock, index = [1000.0], _CountingIndex()
    embedder, holder = _embedder(monkeypatch, index, clock)
    embedder.mark_vector_index_changed()
    done = threading.Event()
    with holder.publish_lock:
        worker = threading.Thread(target=lambda: (embedder.flush_vector_index(force=True), done.set()))
        worker.start()
        assert not done.wait(0.2) and index.saves == 0  # Waits for the publication.
    worker.join(5)
    assert index.saves == 1


def test_reconcile_loop_flushes_when_due_without_forcing():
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
    assert calls and not any(calls)  # The one forced flush is service.close, after writers quiesce.


def test_real_burst_defers_the_file_then_crash_catch_up_and_shutdown_reopen(test_db_url, tmp_path):
    """Real path: SQLite storage, a usearch index on disk and the per-item processing writer."""
    import pytest
    pytest.importorskip("usearch")
    from storage.vector_index import VectorIndex
    from tests.test_source_item_embedding import FakeEmbeddingProvider, VectorProducingPlugin, _build_service

    embedding = FakeEmbeddingProvider()
    path = tmp_path / "vector_index"
    index = VectorIndex.create_empty(path, dimensions=embedding.dimensions(), model_name=embedding.model_name())
    index.save()
    on_disk = path.stat().st_mtime_ns, path.stat().st_size
    service = _build_service(test_db_url, plugins={"vector_producing": VectorProducingPlugin()},
                             default_use_case="vector_producing", embedding_provider=embedding, vector_index=index)
    for i in range(5):
        service.ingest_item(source_type="chat_message", source_id=f"burst-{i}", content_type="text/plain",
                            content=f"Burst message number {i} that is definitely over forty characters long.",
                            metadata=None, use_case="vector_producing", artifact_kind="message")
    service.drain_processing_queue(worker_id="test")
    live = index.entry_count()
    assert live == 10  # 5 items x (memory object + source item) vectors
    assert (path.stat().st_mtime_ns, path.stat().st_size) == on_disk  # the burst rewrote nothing

    # Crash before the batched save: reopen the file, then reconciliation restores from SQLite.
    reopened = VectorIndex.load(path)
    assert reopened.entry_count() == 0
    recovered = VectorEmbedder(service._storage, embedding, index_holder=VectorIndexHolder(reopened))
    while recovered.reconcile(batch_size=50):
        pass
    assert reopened.known_entry_ids() == index.known_entry_ids()

    # Clean shutdown: the forced flush at service.close persists the burst once.
    service.close()
    assert VectorIndex.load(path).known_entry_ids() == index.known_entry_ids()


def test_a_mark_paused_across_a_publication_cannot_replace_the_new_index_mark(monkeypatch):
    clock, old, new = [1000.0], _CountingIndex(), _CountingIndex()
    reading, resume = threading.Event(), threading.Event()

    class _PausingHolder(VectorIndexHolder):
        pause_next_read = False

        @property
        def index(self):
            current = super().index
            if self.pause_next_read:
                self.pause_next_read = False
                reading.set()
                resume.wait(5)  # The old writer stalls between reading the live index and marking.
            return current

    monkeypatch.setattr(vector_embed.time, "monotonic", lambda: clock[0])
    holder = _PausingHolder(old)
    embedder = VectorEmbedder(storage=None, index_holder=holder, enabled=True, save_interval_seconds=300.0)
    holder.pause_next_read = True
    old_writer = threading.Thread(target=embedder.mark_vector_index_changed)
    old_writer.start()
    assert reading.wait(5)

    def publish_then_mark_new():
        with holder.publish_lock:
            holder.swap(new)
        embedder.mark_vector_index_changed()

    new_writer = threading.Thread(target=publish_then_mark_new)
    new_writer.start()
    new_writer.join(0.2)
    resume.set()
    old_writer.join(5)
    new_writer.join(5)
    embedder.flush_vector_index(force=True)  # Shutdown.
    assert (old.saves, new.saves) == (0, 1)  # The new index's pending change is saved.


def test_saves_stop_after_a_publication_failed_past_the_file_swap(tmp_path, monkeypatch):
    from core import rebuild_coordinator
    from storage.vector_index import VectorIndex
    from tests.test_rebuild_coordinator import _make_coordinator, _make_entry

    coordinator, holder, _, _ = _make_coordinator(tmp_path, [_make_entry("e-0", "hello")])
    live = tmp_path / "live.usearch"
    real_load = VectorIndex.load

    def load(path, *args, **kwargs):
        if str(path) == str(live):
            raise OSError("load failed after the swap")
        return real_load(path, *args, **kwargs)

    monkeypatch.setattr(rebuild_coordinator.VectorIndex, "load", staticmethod(load))
    old = _CountingIndex()
    holder.swap(old)
    embedder = VectorEmbedder(storage=None, index_holder=holder, enabled=True, save_interval_seconds=300.0)
    embedder.mark_vector_index_changed()
    coordinator.run_sync()
    assert holder.publication_uncertain and holder.index is old and live.exists()
    embedder.flush_vector_index(force=True)
    embedder.save_vector_index()
    assert old.saves == 0  # The new files on the live path are left for the restart to load.


def test_restart_audit_heals_a_stale_and_an_unsaved_entry_at_equal_counts(test_db_url, tmp_path):
    """Crash after a SQLite row was removed and a new one added, before the batched save."""
    import pytest
    pytest.importorskip("usearch")
    from core.indexing import build_index_entry
    from storage.sqlite import SQLiteStorageProvider
    from storage.vector_index import VectorIndex
    from tests.test_source_item_embedding import FakeEmbeddingProvider

    storage, embedding = SQLiteStorageProvider(test_db_url), FakeEmbeddingProvider()
    path = tmp_path / "vector_index"
    saved = VectorIndex.create_empty(path, dimensions=embedding.dimensions(), model_name=embedding.model_name())
    saved.add("stale-entry", [0.1] * embedding.dimensions())  # Persisted; its SQLite row is gone.
    saved.save()
    fresh = build_index_entry(target_kind="source_item", target_id="fresh", index_type="vector",
                              text_view="A new vector whose save was still batched", text_view_name="source_content.embedding")
    storage.create_index_entry(fresh)  # Its vector was only in memory when the process died.

    reopened = VectorIndex.load(path)
    assert reopened.entry_count() == storage.count_index_entries_by_type("vector") == 1
    embedder = VectorEmbedder(storage, embedding, index_holder=VectorIndexHolder(reopened))
    cycles = 0
    while embedder.reconcile(batch_size=50) or cycles == 0:
        cycles += 1
        assert cycles < 10
    assert reopened.known_entry_ids() == {fresh.id}
    # The audit runs once per start: afterwards equal counts short-circuit again.
    reopened.add("another-stale", [0.1] * embedding.dimensions())
    storage.create_index_entry(build_index_entry(target_kind="source_item", target_id="f2", index_type="vector",
                               text_view="Another new vector entry for the steady state", text_view_name="source_content.embedding"))
    reopened.remove(fresh.id)
    reopened.add(fresh.id, [0.1] * embedding.dimensions())
    assert embedder.reconcile(batch_size=50) == 0  # 2 == 2: no scan every cycle.
