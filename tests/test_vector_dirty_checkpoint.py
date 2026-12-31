"""Recovery invariants for the vector dirty set, SQLite-named generations and rebuild."""
from __future__ import annotations

import shutil
import sqlite3
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import event, text

from app.dependencies import _load_vector_index
from core.indexing import build_index_entry
from core.rebuild_coordinator import RebuildCoordinator
from core.vector_embed import VectorEmbedder
from core.vector_index_holder import VectorIndexHolder
from providers.embedding.base import EmbeddingProvider
from semantic.agent_conversation_memory_embedding import EMBEDDING_SCHEMA_VERSION
from storage.sqlite import SQLiteStorageProvider
from storage.vector_index import VectorIndex, VectorIndexConfig, generation_dir, generation_files

DIMS = 4


class Provider(EmbeddingProvider):
    def __init__(self, model: str = "test-model") -> None:
        self.model, self.calls, self.hook, self.fail, self.short = model, 0, None, False, False

    def embed(self, texts, **kwargs):
        self.calls += 1
        if self.fail:
            raise RuntimeError("embedding unavailable")
        if self.hook is not None:
            self.hook()
        vectors = [[float(len(t) % 7 + 1), 1.0, 0.5, float(i + 1)] for i, t in enumerate(texts)]
        return vectors[:-1] if self.short else vectors  # A provider breaking its one-vector-per-input contract.

    def dimensions(self) -> int:
        return DIMS

    def model_name(self) -> str:
        return self.model


@pytest.fixture()
def env(tmp_path: Path):
    storage = SQLiteStorageProvider(f"sqlite:///{tmp_path / 'db.sqlite'}")
    yield storage, tmp_path / "index.usearch"
    storage._engine.dispose()


def add_row(storage, text_view="vector text", index_type="vector", *, entry_id=None) -> str:
    entry = build_index_entry(target_kind="source_item", target_id=text_view, index_type=index_type,
                              text_view=text_view, text_view_name="v", provider_name="p", provider_version="1")
    if entry_id is not None:
        entry = replace(entry, id=entry_id)
    storage.create_index_entry(entry)
    return entry.id


def delete_row(storage, entry_id: str) -> None:
    with storage._engine.begin() as connection:
        connection.execute(text("DELETE FROM index_entries WHERE id = :id"), {"id": entry_id})


def sqlite_ids(storage) -> set[str]:
    with storage._engine.connect() as connection:
        return {row[0] for row in connection.execute(text("SELECT id FROM index_entries WHERE index_type = 'vector'"))}


def assert_exact(index: VectorIndex, storage) -> None:
    assert set(index.known_entry_ids()) == sqlite_ids(storage)
    view = index._view
    assert all(row < view.count and view.valid[row] and view.ids[row] == entry_id
               for entry_id, row in view.rows.items())
    assert int(view.valid[:view.count].sum()) == len(view.rows)


def start(storage, index_path, provider):
    """Normal startup: load the named generation or rebuild, then replay."""
    index, reason = _load_vector_index(VectorIndexConfig(index_path=str(index_path)), provider, storage)
    holder = VectorIndexHolder(index, generation_dir=generation_dir(index_path))
    if reason:
        RebuildCoordinator(storage=storage, embedding_provider=provider, index_holder=holder,
                           index_path=index_path, target_model_name=provider.model_name(),
                           target_dimensions=DIMS, target_schema_version=EMBEDDING_SCHEMA_VERSION,
                           reason=reason, batch_size=2).run_sync()
    embedder = VectorEmbedder(storage, provider, index_holder=holder, checkpoint_interval=0)
    embedder.reconcile()
    return holder, embedder, reason


def test_triggers_track_vector_writes_only_and_roll_back(env):
    storage, _ = env
    a = add_row(storage)
    add_row(storage, index_type="lexical")
    assert [entry_id for entry_id, _ in storage.vector_dirty_after(0, 10)[1]] == [a]
    with pytest.raises(RuntimeError), storage._engine.begin() as connection:
        connection.execute(text("DELETE FROM index_entries WHERE id = :id"), {"id": a})
        raise RuntimeError("rollback")
    assert storage.vector_state()["rev"] == 1 and len(storage.vector_dirty_after(0, 10)[1]) == 1
    delete_row(storage, a)
    assert storage.vector_dirty_after(0, 10)[1] == [(a, 2)]  # Coalesced to the latest revision.


def test_bootstrap_publishes_and_restart_replays_only_changes(env):
    storage, path = env
    ids = [add_row(storage, f"row {i}") for i in range(5)]
    provider = Provider()
    holder, embedder, reason = start(storage, path, provider)
    assert reason == "no vector checkpoint"
    state = storage.vector_state()
    assert state["gen"] == holder.index.generation and storage.vector_dirty_after(0, 10)[1] == []
    assert_exact(holder.index, storage)

    delete_row(storage, ids[0])
    new = add_row(storage, "row new")
    coalesced = add_row(storage, "row gone")
    delete_row(storage, coalesced)
    provider.calls = 0
    holder2, _, reason2 = start(storage, path, provider)  # Restart without a checkpoint of these changes.
    assert reason2 == "" and new in holder2.index.known_entry_ids()
    assert provider.calls == 1  # Only the one surviving insert is embedded.
    assert_exact(holder2.index, storage)


def test_checkpoint_trims_covered_rows_and_deletes_previous_generation(env):
    storage, path = env
    add_row(storage, "a")
    holder, embedder, _ = start(storage, path, Provider())
    first = holder.index.generation
    add_row(storage, "b")
    embedder.reconcile()
    second = holder.index.generation
    assert second != first and storage.vector_state()["gen"] == second
    assert not any(p.exists() for p in generation_files(generation_dir(path), first))
    assert storage.vector_dirty_after(0, 10)[1] == []


def test_refused_publication_keeps_rows_and_removes_its_files(env):
    storage, path = env
    add_row(storage, "a")
    holder, embedder, _ = start(storage, path, Provider())
    add_row(storage, "b")
    storage.vector_rebuild_begin("other-op")  # Rebuild authority blocks live checkpoints.
    embedder.reconcile()
    assert storage.vector_state()["gen"] == holder.index.generation
    assert len(storage.vector_dirty_after(0, 10)[1]) == 1
    assert sorted(p.name for p in generation_dir(path).iterdir()) == sorted(
        p.name for p in generation_files(generation_dir(path), holder.index.generation))


def test_kill_before_commit_leaves_orphan_and_recovers(env, monkeypatch):
    storage, path = env
    add_row(storage, "a")
    holder, embedder, _ = start(storage, path, Provider())
    add_row(storage, "b")
    monkeypatch.setattr(storage, "vector_publish", lambda **kwargs: (_ for _ in ()).throw(SystemExit("killed")))
    with pytest.raises(SystemExit):
        embedder.reconcile()  # Files written, commit never happened.
    monkeypatch.undo()
    assert len(list(generation_dir(path).iterdir())) == 4  # Orphan generation left behind.
    holder2, _, reason = start(storage, path, Provider())
    assert reason == ""
    assert_exact(holder2.index, storage)


def test_commit_that_raises_after_landing_is_adopted(env, monkeypatch):
    storage, path = env
    add_row(storage, "a")
    holder, embedder, _ = start(storage, path, Provider())
    first = holder.index.generation
    add_row(storage, "b")
    real = storage.vector_publish

    def committed_then_lost(**kwargs):
        real(**kwargs)
        raise OSError("connection lost after commit")

    monkeypatch.setattr(storage, "vector_publish", committed_then_lost)
    embedder.reconcile(raise_errors=True)
    gen = storage.vector_state()["gen"]
    assert holder.index.generation == gen != first  # Adopted: later checkpoints name it as prev_gen.
    assert all(p.exists() for p in generation_files(generation_dir(path), gen))
    monkeypatch.setattr(storage, "vector_publish", real)
    add_row(storage, "c")
    embedder.reconcile(raise_errors=True)
    assert storage.vector_state()["gen"] == holder.index.generation != gen


def test_commit_that_raises_without_landing_deletes_its_files(env, monkeypatch):
    storage, path = env
    add_row(storage, "a")
    holder, embedder, _ = start(storage, path, Provider())
    add_row(storage, "b")
    monkeypatch.setattr(storage, "vector_publish", lambda **kwargs: (_ for _ in ()).throw(OSError("lost")))
    with pytest.raises(OSError):
        embedder.reconcile(raise_errors=True)
    assert {p.stem.split(".")[0] for p in generation_dir(path).iterdir()} == {holder.index.generation}
    embedder._checkpoint_interval, holder.index.committed_at = 3600, holder.index.committed_at - 7200
    assert not embedder.checkpoint_due(holder.index)  # The failed write's bytes count: no immediate retry.


def test_rebuild_publish_that_raises_after_landing_still_swaps(env, monkeypatch):
    storage, path = env
    add_row(storage, "a")
    real = storage.vector_publish

    def committed_then_lost(**kwargs):
        real(**kwargs)
        raise OSError("connection lost after commit")

    monkeypatch.setattr(storage, "vector_publish", committed_then_lost)
    holder, _, _ = start(storage, path, Provider())
    assert holder.index is not None and holder.index.generation == storage.vector_state()["gen"]
    assert_exact(holder.index, storage)


@pytest.mark.parametrize("damage", ["index-bytes", "idmap-bytes", "missing", "map-disagrees"])
def test_invalid_generation_is_rebuilt(env, damage):
    storage, path = env
    for i in range(3):
        add_row(storage, f"row {i}")
    holder, _, _ = start(storage, path, Provider())
    gen = holder.index.generation
    index_file, idmap_file = generation_files(generation_dir(path), gen)
    if damage == "index-bytes":
        data = bytearray(index_file.read_bytes())
        data[len(data) // 2] ^= 0xFF
        index_file.write_bytes(bytes(data))
    elif damage == "idmap-bytes":
        idmap_file.write_bytes(idmap_file.read_bytes() + b" ")
    elif damage == "missing":
        index_file.unlink()
    else:  # Hashes match, but the recorded count disagrees with the files.
        state = storage.vector_state()
        meta = dict(state["gen_meta"], entry_count=state["gen_meta"]["entry_count"] + 1)
        with pytest.raises(ValueError):
            VectorIndex.load_generation(generation_dir(path), gen, meta)
        return
    holder2, _, reason = start(storage, path, Provider())
    assert reason.startswith("vector checkpoint rejected")
    assert holder2.index.generation != gen
    assert_exact(holder2.index, storage)


def test_model_change_rebuilds(env):
    storage, path = env
    add_row(storage, "a")
    start(storage, path, Provider("old-model"))
    holder, _, reason = start(storage, path, Provider("new-model"))
    assert reason.startswith("model changed") and holder.index.model_name == "new-model"
    assert_exact(holder.index, storage)


def test_empty_generation_round_trips(env):
    storage, path = env
    holder, embedder, _ = start(storage, path, Provider())
    assert holder.index.entry_count() == 0 and storage.vector_state()["gen"]
    holder2, _, reason = start(storage, path, Provider())
    assert reason == "" and holder2.index.entry_count() == 0


def test_checkpoint_after_deleting_last_vector_reloads_empty(env):
    storage, path = env
    entry = add_row(storage)
    holder, embedder, _ = start(storage, path, Provider())
    original = holder.index.generation
    delete_row(storage, entry)
    embedder.reconcile(raise_errors=True)
    assert storage.vector_state()["gen"] != original
    reloaded, _, reason = start(storage, path, Provider())
    assert reason == "" and reloaded.index.known_entry_ids() == set()


@pytest.mark.parametrize("invalid_revision", [-1, "not a revision", 100])
def test_checkpoint_with_impossible_revision_rebuilds_then_replays(env, invalid_revision):
    storage, path = env
    add_row(storage, "before")
    original, _, _ = start(storage, path, Provider())
    original_generation = original.index.generation
    # Keep the files and hashes valid; only SQLite's checkpoint revision is damaged.
    with storage._engine.begin() as connection:
        connection.execute(text("UPDATE vector_state SET gen_rev = :revision"), {"revision": invalid_revision})
    holder, embedder, reason = start(storage, path, Provider())
    assert reason.startswith("vector checkpoint rejected")
    assert holder.index.generation != original_generation
    late = add_row(storage, "after recovery")
    embedder.reconcile(raise_errors=True)
    assert late in holder.index.known_entry_ids()
    assert_exact(holder.index, storage)


def test_write_gate_replay_reads_coverage_from_named_generation(env):
    from contextlib import closing

    from evals.write_gate_replay.replay import MemRow, attach_vectors

    storage, path = env
    entry = build_index_entry(target_kind="memory_object", target_id="memory", index_type="vector",
                              text_view="fixture text", text_view_name="v", provider_name="p", provider_version="1")
    storage.create_index_entry(entry)
    start(storage, path, Provider())
    memory = MemRow("memory", "decision", "fixture", "subject", "", "active")
    with closing(sqlite3.connect(Path(storage._engine.url.database).as_uri() + "?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        coverage = attach_vectors(con, [memory], path)
    assert coverage == {
        "total": 1, "with_vector": 1, "without_vector": 0, "multi_entry_memories": 0,
        "ndim": DIMS, "model": "test-model", "index_entry_count": 1,
    }
    assert memory.vec is not None and memory.vec.shape == (DIMS,)


def test_restore_to_before_checkpoint_rebuilds_or_replays(env, tmp_path):
    storage, path = env
    add_row(storage, "a")
    holder, embedder, _ = start(storage, path, Provider())
    db = tmp_path / "db.sqlite"
    storage._engine.dispose()
    shutil.copy(db, tmp_path / "backup.sqlite")
    add_row(storage, "b")
    embedder.reconcile()  # New generation; the backup's generation files are deleted.
    storage._engine.dispose()
    shutil.copy(tmp_path / "backup.sqlite", db)
    restored = SQLiteStorageProvider(f"sqlite:///{db}")
    holder2, _, reason = start(restored, path, Provider())
    assert reason.startswith("vector checkpoint rejected")
    assert_exact(holder2.index, restored)
    restored._engine.dispose()


def test_foreground_add_is_refused_for_deleted_rows_and_incompatible_holders(env):
    storage, path = env
    holder, embedder, _ = start(storage, path, Provider())
    gone = add_row(storage, "gone")
    entry = storage.get_index_entries([gone])[gone]
    delete_row(storage, gone)
    assert embedder.embed_and_persist_vector_entry(entry) is False
    live = add_row(storage, "live")
    provider = embedder._embedding_provider
    provider.hook = lambda: holder.swap(VectorIndex(path, DIMS, "other-model"))
    assert embedder.embed_and_persist_vector_entry(storage.get_index_entries([live])[live]) is False


def test_foreground_embedding_does_not_overwrite_rebuilt_text(env):
    storage, path = env
    provider = Provider()
    holder, embedder, _ = start(storage, path, provider)
    entry_id = add_row(storage, "old wording")
    entry = storage.get_index_entries([entry_id])[entry_id]
    shadow = VectorIndex(path, DIMS, provider.model_name())
    holder.shadow = shadow

    def rewrite_during_embedding():
        storage.update_index_entry_text_view(entry_id, "rebuilt wording")
        shadow.add(entry_id, [1.0, 0.0, 0.0, 0.0])

    provider.hook = rewrite_during_embedding
    assert not embedder.embed_and_persist_vector_entry(entry)
    assert shadow.search([1.0, 0.0, 0.0, 0.0], 1) == [(entry_id, 1.0)]
    assert not holder.index.contains(entry_id)
    provider.hook = None
    assert embedder.embed_and_persist_vector_entry(storage.get_index_entries([entry_id])[entry_id])
    assert holder.index.contains(entry_id) and shadow.contains(entry_id)


def test_embedding_failure_does_not_advance_watermark(env):
    storage, path = env
    holder, embedder, _ = start(storage, path, Provider())
    add_row(storage, "a")
    embedder._embedding_provider.fail = True
    before = holder.index.applied_rev
    assert embedder.reconcile() == 0 and holder.index.applied_rev == before
    embedder._embedding_provider.fail = False
    assert embedder.reconcile() == 1
    assert_exact(holder.index, storage)


def test_short_provider_output_never_advances_replay_or_rebuild(env):
    storage, path = env
    holder, embedder, _ = start(storage, path, Provider())
    add_row(storage, "a"), add_row(storage, "bb")
    embedder._embedding_provider.short = True
    before = holder.index.applied_rev
    assert embedder.reconcile() == 0 and holder.index.applied_rev == before
    embedder._embedding_provider.short = False
    assert embedder.reconcile() == 2
    assert_exact(holder.index, storage)
    # A rebuild fed short output fails instead of publishing a generation with silent holes.
    provider, rebuild_holder = Provider(), VectorIndexHolder(None, generation_dir=generation_dir(path))
    provider.short = True
    coordinator = RebuildCoordinator(
        storage=storage, embedding_provider=provider, index_holder=rebuild_holder, index_path=path,
        target_model_name="test-model", target_dimensions=DIMS, target_schema_version=EMBEDDING_SCHEMA_VERSION,
        reason="test", batch_size=2)
    coordinator.run_sync()
    assert coordinator.status()["status"] == "failed" and rebuild_holder.index is None


def test_rebuild_catches_writes_behind_cursor_and_deletes_already_scanned(env):
    storage, path = env
    ids = [add_row(storage, f"row {i}", entry_id=f"row-{i}") for i in range(6)]
    provider = Provider()
    state = {"done": False, "behind": None}

    def during_scan():
        if provider.calls == 2 and not state["done"]:
            state["done"] = True
            delete_row(storage, sorted(ids)[0])  # Already scanned.
            state["behind"] = add_row(storage, "inserted during rebuild", entry_id="before-cursor")
            assert state["behind"] < ids[1]  # Cannot appear on any later scan page.

    provider.hook = during_scan
    holder = VectorIndexHolder()
    coordinator = coordinator_for(storage, path, provider, holder)
    coordinator.run_sync()  # Do not let ordinary replay mask a missing rebuild catch-up.
    assert coordinator.status()["status"] == "completed"
    assert state["behind"] in holder.index.known_entry_ids()
    assert_exact(holder.index, storage)


def test_rebuild_resumes_only_from_committed_progress(env):
    storage, path = env
    for i in range(6):
        add_row(storage, f"row {i}")
    provider = Provider()
    holder = VectorIndexHolder(None, generation_dir=generation_dir(path))
    coordinator = RebuildCoordinator(
        storage=storage, embedding_provider=provider, index_holder=holder, index_path=path,
        target_model_name="test-model", target_dimensions=DIMS, target_schema_version=EMBEDDING_SCHEMA_VERSION,
        reason="test", batch_size=2, progress_interval=0, daily_write_budget=float("inf"),
    )
    provider.hook = lambda: coordinator._stop_event.set() if provider.calls == 2 else None
    coordinator.run_sync()  # Two progress commits, then interrupted.
    state = storage.vector_state()
    assert coordinator.status()["status"] == "interrupted" and state["rebuild_op"]
    assert state["rebuild_meta"]["entry_count"] == 4 and state["rebuild_cursor"]
    provider.hook = None
    holder2, _, reason = start(storage, path, provider)
    assert reason == "no vector checkpoint" and storage.vector_state()["rebuild_op"] is None
    assert_exact(holder2.index, storage)
    assert len(list(generation_dir(path).iterdir())) == 2  # Only the published generation remains.


def test_stalled_rebuild_cannot_publish_and_removes_its_files(env, monkeypatch):
    import core.rebuild_coordinator as rebuild

    storage, path = env
    for i in range(4):
        add_row(storage, f"row {i}")
    provider = Provider()
    release = threading.Event()
    clock = [100.0]
    monkeypatch.setattr(rebuild, "time", type("Clock", (), {"monotonic": lambda: clock[0]}))
    holder = VectorIndexHolder(None, generation_dir=generation_dir(path))
    coordinator = RebuildCoordinator(
        storage=storage, embedding_provider=provider, index_holder=holder, index_path=path,
        target_model_name="test-model", target_dimensions=DIMS, target_schema_version=EMBEDDING_SCHEMA_VERSION,
        reason="test", batch_size=2, progress_interval=0, daily_write_budget=float("inf"), stall_seconds=0.05,
    )
    second = threading.Event()
    provider.hook = lambda: (second.set(), release.wait()) if provider.calls == 2 else None
    coordinator.start()
    try:
        assert second.wait(10), "rebuild never reached its second batch"
        progress = storage.vector_state()["rebuild_gen"]
        assert progress and all(p.exists() for p in generation_files(generation_dir(path), progress))
        clock[0] += 0.1
        assert coordinator.check_stall() and storage.vector_state()["rebuild_op"] is None
    finally:
        release.set()
        coordinator._thread.join(10)
    assert not coordinator._thread.is_alive()
    assert coordinator.status()["status"] == "failed" and holder.index is None
    assert not generation_dir(path).exists() or not any(generation_dir(path).iterdir())


def test_budget_overflow_invalidates_checkpoint_and_rebuild(env):
    storage, path = env
    add_row(storage, "a")
    holder, embedder, _ = start(storage, path, Provider())
    op = "op"
    storage.vector_rebuild_begin(op)
    add_row(storage, "b")
    assert storage.vector_dirty_exceeds(0)
    storage.vector_invalidate()
    state = storage.vector_state()
    assert state["gen"] is None and state["rebuild_op"] is None and storage.vector_dirty_after(0, 10)[1] == []
    assert embedder.reconcile() == 0 and holder.index is None and embedder.degraded_reason
    holder2, _, reason = start(storage, path, Provider())
    assert reason == "no vector checkpoint"
    assert_exact(holder2.index, storage)


def test_epoch_change_between_capture_and_commit_refuses_publication(env):
    storage, path = env
    add_row(storage, "a")
    holder, embedder, _ = start(storage, path, Provider())
    gen = holder.index.generation
    add_row(storage, "b")
    real_capture = holder.index.capture

    def capture_then_invalidate():
        snapshot = real_capture()
        storage.vector_invalidate()
        return snapshot

    holder.index.capture = capture_then_invalidate
    embedder.reconcile()
    assert storage.vector_state()["gen"] is None and holder.index.generation == gen
    assert not generation_dir(path).exists() or len(list(generation_dir(path).iterdir())) == 2


def test_write_between_capture_and_commit_stays_replayable(env):
    storage, path = env
    add_row(storage, "a")
    holder, embedder, _ = start(storage, path, Provider())
    add_row(storage, "b")
    real_capture = holder.index.capture
    late = []

    def capture_then_write():
        snapshot = real_capture()
        late.append(add_row(storage, "late"))
        return snapshot

    holder.index.capture = capture_then_write
    embedder.reconcile()
    assert [entry_id for entry_id, _ in storage.vector_dirty_after(0, 10)[1]] == late
    holder2, _, reason = start(storage, path, Provider())
    assert reason == ""
    assert_exact(holder2.index, storage)


def test_row_deleted_during_replay_embedding_is_not_added(env):
    storage, path = env
    holder, embedder, _ = start(storage, path, Provider())
    doomed = add_row(storage, "doomed")
    provider = embedder._embedding_provider
    provider.hook = lambda: delete_row(storage, doomed)
    embedder.reconcile()
    provider.hook = None
    assert doomed not in holder.index.known_entry_ids()
    assert_exact(holder.index, storage)


def test_resume_never_pairs_an_older_shadow_with_a_newer_cursor(env):
    storage, path = env
    for i in range(8):
        add_row(storage, f"row {i}")
    provider = Provider()
    holder = VectorIndexHolder(None, generation_dir=generation_dir(path))
    coordinator = RebuildCoordinator(
        storage=storage, embedding_provider=provider, index_holder=holder, index_path=path,
        target_model_name="test-model", target_dimensions=DIMS, target_schema_version=EMBEDDING_SCHEMA_VERSION,
        reason="test", batch_size=2, progress_interval=10**9,
    )

    def hook():
        if provider.calls == 2:
            coordinator._save_progress()  # Shadow and cursor after batch 1 only.
        elif provider.calls == 3:
            coordinator._stop_event.set()  # Batches 2 and 3 scanned but never saved.

    provider.hook = hook
    coordinator.run_sync()
    assert storage.vector_state()["rebuild_meta"]["entry_count"] == 2
    provider.hook = None
    holder2, _, _ = start(storage, path, provider)
    assert_exact(holder2.index, storage)


def coordinator_for(storage, path, provider, holder, **kwargs):
    return RebuildCoordinator(
        storage=storage, embedding_provider=provider, index_holder=holder, index_path=path,
        target_model_name=provider.model_name(), target_dimensions=DIMS,
        target_schema_version=EMBEDDING_SCHEMA_VERSION, reason="test", batch_size=2, **kwargs,
    )


@pytest.mark.parametrize("invalid_base", [None, -1, 1.5, "invalid", 100])
def test_invalid_rebuild_base_starts_new_scan(env, monkeypatch, invalid_base):
    storage, path = env
    for i in range(6):
        add_row(storage, f"row {i}")
    holder = VectorIndexHolder(None, generation_dir=generation_dir(path))
    provider = Provider()
    original = coordinator_for(storage, path, provider, holder, progress_interval=0, daily_write_budget=float("inf"))
    provider.hook = lambda: original._stop_event.set() if provider.calls == 2 else None
    original.run_sync()
    with storage._engine.begin() as connection:
        connection.execute(text("UPDATE vector_state SET rebuild_r0 = :base"), {"base": invalid_base})
    saved = storage.vector_state()
    files = generation_files(generation_dir(path), saved["rebuild_gen"])

    provider.hook = None
    with monkeypatch.context() as patch:
        def failed_begin(op):
            raise OSError("fresh authority is unavailable")

        patch.setattr(storage, "vector_rebuild_begin", failed_begin)
        failed = coordinator_for(storage, path, provider, holder)
        failed.run_sync()
        assert failed.status()["status"] == "failed"
    assert storage.vector_state() == saved
    assert all(file.exists() for file in files)

    def record_first_batch():
        state = storage.vector_state()
        assert state["rebuild_op"] != saved["rebuild_op"]
        assert state["rebuild_r0"] == saved["rev"]
        assert state["rebuild_cursor"] is None

    provider.calls, provider.hook = 0, record_first_batch
    recovered = coordinator_for(storage, path, provider, holder)
    recovered.run_sync()
    assert recovered.status()["status"] == "completed"
    assert provider.calls == 3  # All six rows were embedded, not just the unscanned tail.
    assert_exact(holder.index, storage)


@pytest.mark.parametrize("kind", ["live", "progress", "progress_shutdown", "final"])
@pytest.mark.parametrize("committed", [True, False])
def test_unresolved_publication_retains_exact_attempt_until_readback(env, monkeypatch, kind, committed):
    storage, path = env
    add_row(storage, "first")
    provider = Provider()
    holder, embedder, _ = start(storage, path, provider)
    old_holder = holder.index
    old = old_holder.generation
    add_row(storage, "new")
    coordinator = coordinator_for(
        storage, path, provider, holder, progress_interval=0 if kind.startswith("progress") else 3600,
        daily_write_budget=float("inf"),
    )
    method = "vector_rebuild_progress" if kind.startswith("progress") else "vector_publish"
    original, real_state = getattr(storage, method), storage.vector_state
    attempts, reads = [], []
    unavailable = False

    def publish(**kwargs):
        nonlocal unavailable
        attempts.append(kwargs["gen"])
        if committed:
            assert original(**kwargs)
        unavailable = True
        raise OSError("publication response lost")

    def state():
        if unavailable:
            reads.append(1)
            raise OSError("cannot read pointer")
        return real_state()

    monkeypatch.setattr(storage, method, publish)
    monkeypatch.setattr(storage, "vector_state", state)
    if kind == "live":
        embedder.reconcile()
    else:
        coordinator.run_sync()
    assert len(attempts) == len(reads) == 1
    generation = attempts[0]
    directory = generation_dir(path)
    assert all(p.exists() for gen in (old, generation) for p in generation_files(directory, gen))
    assert holder.index is old_holder and old_holder.generation == old
    assert embedder.publication_pending and embedder.degraded_reason
    assert coordinator.status() is None or coordinator.status()["status"] != "completed"
    assert not embedder.checkpoint(force=True)
    assert len(attempts) == len(reads) == 1
    embedder.reconcile(raise_errors=True)
    assert len(reads) == 2 and len(attempts) == 1 and embedder.publication_pending

    unavailable = False
    if kind == "progress_shutdown":
        coordinator.stop()
    monkeypatch.setattr(storage, method, original)
    embedder._checkpoint_interval = 3600
    embedder.reconcile(raise_errors=True)
    assert not embedder.publication_pending
    state = real_state()
    if kind == "progress_shutdown":
        assert state["rebuild_gen"] == (generation if committed else None)
        if committed:
            assert coordinator._progress_gen == generation
            assert state["rebuild_cursor"] == sorted(sqlite_ids(storage))[-1]
        assert coordinator.status()["status"] == "interrupted"
        assert holder.index is old_holder
    elif kind == "progress":
        assert state["rebuild_op"] is None and state["rebuild_gen"] is None
        assert coordinator.status()["status"] == "failed"
        assert holder.index is old_holder
    else:
        assert state["gen"] == holder.index.generation == (generation if committed else old)
        if kind == "final":
            assert coordinator.status()["status"] == ("completed" if committed else "failed")
            assert holder.shadow is None
            assert (holder.index is not old_holder) == committed
    assert all(p.exists() == (committed and kind != "progress") for p in generation_files(directory, generation))
    assert_exact(holder.index, storage)
    if kind != "progress_shutdown":
        add_row(storage, "after readback")
        embedder.reconcile(raise_errors=True)
        assert embedder.checkpoint(force=True)
        assert holder.index.generation == real_state()["gen"] != generation


def test_ambiguous_final_commit_cannot_adopt_invalidated_epoch(env, monkeypatch):
    storage, path = env
    add_row(storage, "first")
    provider = Provider()
    holder, embedder, _ = start(storage, path, provider)
    old = holder.index
    coordinator = coordinator_for(storage, path, provider, holder)
    real_publish = storage.vector_publish

    def invalidate_after_commit(**kwargs):
        assert real_publish(**kwargs)
        assert storage.vector_invalidate()
        raise OSError("final publication response lost after invalidation")

    monkeypatch.setattr(storage, "vector_publish", invalidate_after_commit)
    coordinator.run_sync()
    assert coordinator.status()["status"] == "failed"
    assert holder.index is old and not embedder.publication_pending and holder.shadow is None
    embedder.reconcile(raise_errors=True)
    assert holder.index is None and embedder.degraded_reason
    assert storage.vector_state()["gen"] is None


@pytest.mark.parametrize("replacement", ["none", "verified", "corrupt"])
def test_read_only_checkpoint_retries_only_a_replaced_generation(env, monkeypatch, replacement):
    from contextlib import closing

    storage, path = env
    add_row(storage, "first")
    holder, embedder, _ = start(storage, path, Provider())
    old = holder.index.generation
    directory = generation_dir(path)
    load = VectorIndex.load_generation
    reads = []

    def load_with_publication(cls, directory, generation, meta):
        reads.append(generation)
        if generation == old:
            if replacement == "none":
                generation_files(directory, old)[0].unlink()
            else:
                add_row(storage, "later")
                embedder.reconcile(raise_errors=True)
                assert holder.index.generation != old
                if replacement == "corrupt":
                    generation_files(directory, holder.index.generation)[1].write_bytes(b"[]")
        return load(directory, generation, meta)

    db = Path(storage._engine.url.database)
    monkeypatch.setattr(VectorIndex, "load_generation", classmethod(load_with_publication))
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as connection:
        if replacement == "verified":
            loaded = VectorIndex.load_checkpoint(connection, path)
            assert loaded.generation == holder.index.generation
            assert_exact(loaded, storage)
        else:
            error = "ID list hash mismatch" if replacement == "corrupt" else "generation files unreadable"
            with pytest.raises(ValueError, match=error):
                VectorIndex.load_checkpoint(connection, path)
    assert reads == ([old] if replacement == "none" else [old, holder.index.generation])


def test_failed_durable_revoke_does_not_unlink_named_progress(env, monkeypatch):
    storage, path = env
    add_row(storage, "initial")
    holder, embedder, _ = start(storage, path, Provider())
    old = holder.index.generation
    for i in range(4):
        add_row(storage, f"row {i}")
    provider = Provider()
    coordinator = coordinator_for(
        storage, path, provider, holder, progress_interval=0, daily_write_budget=float("inf"),
    )

    def fail_in_second_batch():
        if provider.calls == 2:
            raise OSError("embedding failed")

    def failed_revoke(op):
        raise OSError("revoke transaction failed")

    provider.hook = fail_in_second_batch
    monkeypatch.setattr(storage, "vector_rebuild_revoke", failed_revoke)
    coordinator.run_sync()
    state = storage.vector_state()
    assert coordinator.status()["status"] == "failed" and holder.index.generation == old
    assert state["rebuild_cursor"] and state["rebuild_op"]
    progress = generation_files(generation_dir(path), state["rebuild_gen"])
    assert all(file.exists() for file in progress)
    monkeypatch.undo()
    assert coordinator.check_stall()
    assert storage.vector_state()["rebuild_op"] is None
    assert not any(file.exists() for file in progress)
    embedder._checkpoint_interval = 3600
    embedder.reconcile(raise_errors=True)
    assert embedder.checkpoint(force=True)
    assert holder.index.generation != old


@pytest.mark.parametrize("winner", ["stall", "publish"])
def test_rebuild_publication_orders_stall_after_sqlite_writer_admission(env, monkeypatch, winner):
    storage, path = env
    add_row(storage, "initial")
    holder, _, _ = start(storage, path, Provider())
    old = holder.index
    new_row = add_row(storage, "must stay dirty if revoked")
    coordinator = coordinator_for(storage, path, Provider(), holder, stall_seconds=float("inf"))
    entered, release, decision_reached, allow_commit = (threading.Event() for _ in range(4))
    real_publish, real_revoke = storage.vector_publish, storage.vector_rebuild_revoke
    revokes = []

    def revoke(op):
        revokes.append(op)
        raise OSError("revoker cannot get the writer")

    def publish(**kwargs):
        entered.set()
        assert release.wait(10)
        if winner == "publish":
            admit = kwargs["admit"]

            def gate_after_admission():
                won = admit()
                decision_reached.set()
                assert allow_commit.wait(10)
                return won

            kwargs["admit"] = gate_after_admission
        return real_publish(**kwargs)

    def before_statement(conn, cursor, statement, parameters, context, executemany):
        if winner == "stall" and threading.current_thread().name == "vector-rebuild" and statement == "BEGIN IMMEDIATE":
            if release.is_set():
                decision_reached.set()

    monkeypatch.setattr(storage, "vector_publish", publish)
    monkeypatch.setattr(storage, "vector_rebuild_revoke", revoke)
    event.listen(storage._engine, "before_cursor_execute", before_statement)
    coordinator.start()
    try:
        assert entered.wait(10)
        if winner == "stall":
            coordinator._stall_seconds = -1
            with storage._vector_txn():
                release.set()
                assert decision_reached.wait(10)
                assert not coordinator.check_stall() and coordinator._revoked.is_set()
                assert revokes
        else:
            release.set()
            assert decision_reached.wait(10)
            coordinator._stall_seconds = -1
            assert not coordinator.check_stall() and not coordinator._revoked.is_set()
            assert revokes == []
    finally:
        release.set()
        allow_commit.set()
        coordinator._thread.join(10)
        event.remove(storage._engine, "before_cursor_execute", before_statement)
    assert not coordinator._thread.is_alive()
    if winner == "stall":
        assert coordinator.status()["status"] == "failed" and holder.index is old and holder.shadow is None
        assert storage.vector_state()["gen"] == old.generation
        assert storage.vector_dirty_after(old.covered_rev, 10)[1][0][0] == new_row
        monkeypatch.setattr(storage, "vector_rebuild_revoke", real_revoke)
        assert coordinator.check_stall() and storage.vector_state()["rebuild_op"] is None
    else:
        assert coordinator.status()["status"] == "completed" and holder.index is not old
        assert storage.vector_state()["gen"] == holder.index.generation
        assert storage.vector_dirty_after(old.covered_rev, 10)[1] == []


def test_expired_rebuild_cannot_publish_before_watchdog_runs(env, monkeypatch):
    storage, path = env
    add_row(storage, "initial")
    holder, _, _ = start(storage, path, Provider())
    old = holder.index
    later = add_row(storage, "later")
    coordinator = coordinator_for(storage, path, Provider(), holder)
    real_publish = storage.vector_publish

    def publish(**kwargs):
        coordinator._stall_seconds = -1
        return real_publish(**kwargs)

    monkeypatch.setattr(storage, "vector_publish", publish)
    coordinator.run_sync()
    assert coordinator.status()["status"] == "failed"
    assert holder.index is old and holder.shadow is None
    assert storage.vector_state()["gen"] == old.generation
    assert storage.vector_dirty_after(old.covered_rev, 10)[1][0][0] == later


def test_rebuild_catchup_batches_extend_stall_deadline_until_progress_stops(env, monkeypatch):
    import core.rebuild_coordinator as rebuild
    import core.vector_embed as vector_embed

    storage, path = env
    add_row(storage, "first")
    holder, _, _ = start(storage, path, Provider())
    provider = Provider()
    coordinator = coordinator_for(storage, path, provider, holder, stall_seconds=10)
    coordinator._start_or_resume()
    assert coordinator._process_one_batch() == 1
    for i in range(4):
        add_row(storage, f"dirty row {i}")
    clock = [100]
    monkeypatch.setattr(rebuild, "time", type("Clock", (), {"monotonic": lambda: clock[0]}))
    coordinator._last_progress = clock[0]
    coordinator._status = "in_progress"

    def replay(*args, **kwargs):
        return vector_embed.replay_dirty(*args, **kwargs, batch_size=1)

    monkeypatch.setattr(rebuild, "replay_dirty", replay)
    real_after = storage.vector_dirty_after

    def next_batch(after_rev, limit):
        result = real_after(after_rev, limit)
        clock[0] += 6
        assert not coordinator.check_stall()
        if not result[1]:
            last_progress = coordinator._last_progress
            assert last_progress < clock[0]
            clock[0] += 5
            assert coordinator.check_stall()
        return result

    monkeypatch.setattr(storage, "vector_dirty_after", next_batch)
    with pytest.raises(rebuild._Revoked):
        coordinator._finalize()
    assert coordinator._last_progress == 124
    assert coordinator.status()["status"] == "failed"
    assert storage.vector_state()["rebuild_op"] is None
    assert real_after(0, 10)[1]


def test_failed_stall_revoke_is_retried_without_raising(env, monkeypatch):
    storage, path = env
    add_row(storage, "a")
    holder = VectorIndexHolder(None, generation_dir=generation_dir(path))
    coordinator = coordinator_for(storage, path, Provider(), holder, stall_seconds=0)
    coordinator._status, coordinator._op = "in_progress", "op"
    storage.vector_rebuild_begin("op")
    real = storage.vector_rebuild_revoke
    monkeypatch.setattr(storage, "vector_rebuild_revoke", lambda op: (_ for _ in ()).throw(OSError("busy")))
    threading.Event().wait(0.01)
    assert coordinator.check_stall() is False and coordinator._revoked.is_set()  # Fenced locally.
    assert storage.vector_state()["rebuild_op"] == "op"
    monkeypatch.setattr(storage, "vector_rebuild_revoke", real)
    assert coordinator.check_stall() is True and storage.vector_state()["rebuild_op"] is None
    assert coordinator.check_stall() is False


@pytest.mark.parametrize("damage", [
    "gen_meta-not-json", "gen_meta-array", "gen_meta-deep", "rebuild_meta-not-json", "rebuild_meta-deep",
])
def test_damaged_metadata_rebuilds_instead_of_failing_startup(env, damage):
    storage, path = env
    add_row(storage, "a")
    initial, _, _ = start(storage, path, Provider())
    column = damage.split("-")[0]
    if column == "rebuild_meta":
        storage.vector_rebuild_begin("op")
        with storage._engine.begin() as connection:
            connection.execute(text("UPDATE vector_state SET rebuild_gen = 'x', rebuild_cursor = 'z'"))
    invalid_json = {"array": "[]", "deep": "[" * 10_000 + "0" + "]" * 10_000, "json": "{not json"}
    with storage._engine.begin() as connection:
        connection.execute(text(f"UPDATE vector_state SET {column} = :v"), {"v": invalid_json[damage.rsplit("-", 1)[1]]})
    if column == "rebuild_meta":
        interim, _ = _load_vector_index(VectorIndexConfig(index_path=str(path)), Provider(), storage)
        assert interim.generation == initial.index.generation
        assert_exact(interim, storage)
    holder, _, reason = start(storage, path, Provider())
    assert reason.startswith("vector checkpoint rejected" if column == "gen_meta" else "resuming")
    assert storage.vector_state()["gen"] == holder.index.generation
    assert_exact(holder.index, storage)


def test_model_change_with_same_dimensions_serves_no_old_vectors(env):
    storage, path = env
    add_row(storage, "a")
    start(storage, path, Provider())
    index, reason = _load_vector_index(VectorIndexConfig(index_path=str(path)), Provider("other-model"), storage)
    assert reason.startswith("model changed") and index.model_name == "other-model" and index.entry_count() == 0


def test_stop_during_catch_up_does_not_publish_and_keeps_progress(env):
    storage, path = env
    for i in range(4):
        add_row(storage, f"row {i}")
    provider = Provider()
    holder = VectorIndexHolder(None, generation_dir=generation_dir(path))
    coordinator = coordinator_for(storage, path, provider, holder, progress_interval=0, daily_write_budget=float("inf"))
    real_finalize = coordinator._finalize

    def finalize_after_stop():
        add_row(storage, "late")  # Something to catch up on.
        coordinator._stop_event.set()
        real_finalize()

    coordinator._finalize = finalize_after_stop
    coordinator.run_sync()
    state = storage.vector_state()
    assert coordinator.status()["status"] == "interrupted" and holder.index is None
    assert state["gen"] is None and state["rebuild_op"] and state["rebuild_gen"]


def test_cleanup_failure_after_publication_keeps_rebuild_completed(env, monkeypatch):
    storage, path = env
    add_row(storage, "a")
    monkeypatch.setattr("core.rebuild_coordinator.remove_legacy_index_files",
                        lambda path: (_ for _ in ()).throw(PermissionError("locked")))
    holder = VectorIndexHolder(None, generation_dir=generation_dir(path))
    coordinator = coordinator_for(storage, path, Provider(), holder)
    coordinator.run_sync()
    assert coordinator.status()["status"] == "completed" and holder.index is not None


def test_replay_stops_between_batches_and_leaves_the_rest_dirty(env):
    storage, path = env
    add_row(storage, "a")
    holder, embedder, _ = start(storage, path, Provider())
    for i in range(5):
        add_row(storage, f"row {i}")
    checks = []

    def stop_after_first_batch() -> bool:
        checks.append(1)
        return len(checks) > 1

    assert embedder.reconcile(batch_size=2, should_stop=stop_after_first_batch, raise_errors=True) == 2
    assert len(storage.vector_dirty_after(holder.index.applied_rev, 10)[1]) == 3


def test_invalidate_rechecks_the_budget_under_the_writer_lock(env):
    storage, path = env
    add_row(storage, "a")
    holder, embedder, _ = start(storage, path, Provider())
    add_row(storage, "b")
    assert storage.vector_dirty_exceeds(0)
    embedder.reconcile(raise_errors=True)  # Replays and checkpoints: trims the backlog after the probe.
    assert storage.vector_invalidate(0) is False and storage.vector_state()["gen"] == holder.index.generation


def test_resume_after_a_skipped_save_restores_the_last_committed_shadow_and_cursor(env):
    storage, path = env
    for i in range(6):
        add_row(storage, f"row {i}")
    provider = Provider()
    holder = VectorIndexHolder(None, generation_dir=generation_dir(path))
    coordinator = coordinator_for(storage, path, provider, holder, progress_interval=0, daily_write_budget=float("inf"))

    def hook():
        if provider.calls == 2:  # The first save has committed; the byte spacing now skips later saves.
            coordinator._daily_write_budget = 1.0
        elif provider.calls == 3:
            coordinator._stop_event.set()

    provider.hook = hook
    coordinator.run_sync()
    state = storage.vector_state()
    assert coordinator.status()["status"] == "interrupted" and provider.calls == 3
    assert state["rebuild_meta"]["entry_count"] == 2  # Only batch one was saved.
    saved_cursor = state["rebuild_cursor"]
    assert saved_cursor == sorted(sqlite_ids(storage))[1]

    provider.hook, provider.calls = None, 0
    holder2, _, reason = start(storage, path, provider)
    assert reason == "no vector checkpoint"
    assert provider.calls == 2  # Batches two and three re-embedded from the saved cursor; batch one reused.
    assert_exact(holder2.index, storage)


def test_progress_cleanup_failure_preserves_new_cursor_for_resume(env, monkeypatch):
    storage, path = env
    for i in range(6):
        add_row(storage, f"row {i}")
    provider = Provider()
    holder = VectorIndexHolder(None, generation_dir=generation_dir(path))
    coordinator = coordinator_for(storage, path, provider, holder, progress_interval=0, daily_write_budget=float("inf"))
    locked = []
    original_unlink = Path.unlink

    def unlink(file, *args, **kwargs):
        if file.parent == generation_dir(path) and not locked:
            locked.append(file)
            raise PermissionError("superseded file is locked")
        return original_unlink(file, *args, **kwargs)

    def stop_after_second_save():
        if provider.calls == 2:
            coordinator._stop_event.set()

    monkeypatch.setattr(Path, "unlink", unlink)
    provider.hook = stop_after_second_save
    coordinator.run_sync()
    assert coordinator.status()["status"] == "interrupted"
    state = storage.vector_state()
    assert locked and locked[0].exists()
    assert state["rebuild_gen"] == coordinator._progress_gen
    assert state["rebuild_gen"] != locked[0].stem
    assert state["rebuild_cursor"] == sorted(sqlite_ids(storage))[3]
    assert state["rebuild_meta"]["entry_count"] == 4

    provider.hook, provider.calls = None, 0
    resumed, _, _ = start(storage, path, provider)
    assert provider.calls == 1
    assert_exact(resumed.index, storage)


def test_rebuild_publication_anchors_checkpoint_pacing(env, monkeypatch):
    """A long rebuild's final generation counts as the holder's checkpoint: no duplicate right after."""
    import time

    storage, path = env
    add_row(storage, "a")
    add_row(storage, "b")
    provider = Provider()
    index, reason = _load_vector_index(VectorIndexConfig(index_path=str(path)), provider, storage)
    holder = VectorIndexHolder(index, generation_dir=generation_dir(path))
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    # Spacing 900 s for three 4-dim rows; the 60 s age interval alone would make it due.
    embedder = VectorEmbedder(storage, provider, index_holder=holder, checkpoint_interval=60,
                              daily_write_budget=3 * DIMS * 4 * 86400 / 900)
    provider.hook = lambda: clock.__setitem__(0, clock[0] + 3600)  # Each rebuild batch takes an hour.
    coordinator_for(storage, path, provider, holder).run_sync()
    provider.hook = None
    published = holder.index.generation
    assert published and storage.vector_state()["gen"] == published

    change = add_row(storage, "c")
    clock[0] += 1
    embedder.reconcile()
    assert change in holder.index.known_entry_ids()  # Visible immediately...
    assert holder.index.generation == published  # ...without a redundant checkpoint before the spacing...
    assert [entry_id for entry_id, _ in storage.vector_dirty_after(holder.index.covered_rev, 10)[1]] == [change]

    clock[0] += 900
    embedder.reconcile()
    later = holder.index.generation
    assert later != published and storage.vector_state()["gen"] == later  # ...and the due one includes it.
    assert storage.vector_dirty_after(0, 10)[1] == []
    stored = VectorIndex.load_generation(generation_dir(path), later, storage.vector_state()["gen_meta"])
    assert change in stored.known_entry_ids()
    assert_exact(holder.index, storage)
