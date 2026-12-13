"""NumPy exact vector store: parity with usearch, edge cases, persistence and concurrent coherence."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from storage.vector_index import VectorIndex, generation_dir, generation_files, write_generation

D = 32


def vectors(n: int, seed: int = 0) -> np.ndarray:
    return np.random.default_rng(seed).standard_normal((n, D)).astype(np.float32)


def filled(n: int, seed: int = 0) -> tuple[VectorIndex, dict[str, np.ndarray]]:
    index = VectorIndex(Path("unused"), D, "m")
    data = {f"id-{i:05d}": v for i, v in enumerate(vectors(n, seed))}
    for entry_id, vector in data.items():
        index.add(entry_id, vector.tolist())
    return index, data


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))


def test_full_top_k_matches_usearch_exact_within_float32_tolerance():
    usearch = pytest.importorskip("usearch.index")
    index, data = filled(2000)
    native = usearch.Index(ndim=D, metric="cos", dtype="f32")
    keys = np.arange(len(data), dtype=np.uint64)
    native.add(keys, np.stack(list(data.values())))
    ids = list(data)
    for query in vectors(25, seed=1):
        ours = index.search(query.tolist(), 10)
        theirs = native.search(query, 10, exact=True)
        expected = [(ids[int(key)], 1.0 - float(dist)) for key, dist in zip(theirs.keys, theirs.distances)]
        assert [entry_id for entry_id, _ in ours] == [entry_id for entry_id, _ in expected]
        assert np.allclose([s for _, s in ours], [s for _, s in expected], atol=1e-5)


def test_zero_vectors_ties_and_dimension_errors():
    index = VectorIndex(Path("unused"), D, "m")
    index.add("zero", [0.0] * D)
    index.add("b", [1.0] + [0.0] * (D - 1))
    index.add("a", [2.0] + [0.0] * (D - 1))  # Same direction as "b": a tie.
    hits = index.search([1.0] + [0.0] * (D - 1), 3)
    assert [h[0] for h in hits] == ["a", "b", "zero"] and hits[2][1] == 0.0
    assert index.search([0.0] * D, 2) == [("a", 0.0), ("b", 0.0)]
    assert index.score_subset([0.0] * D, ["zero", "a"]) == [("zero", 1.0), ("a", 0.0)]
    for bad in ([1.0] * (D + 1), [float("nan")] * D):
        with pytest.raises(ValueError):
            index.add("bad", bad)
        with pytest.raises(ValueError):
            index.search(bad, 1)
    assert index.entry_count() == 3 and not index.contains("bad")


def test_exact_cosine_for_large_tiny_and_zero_vectors():
    index = VectorIndex(Path("unused"), 2, "m")
    vectors_by_id = {"large": [1e20, 0.0], "tiny": [1e-30, 0.0], "zero": [0.0, 0.0]}
    for entry_id, vector in vectors_by_id.items():
        index.add(entry_id, vector)

    aligned = [("large", 1.0), ("tiny", 1.0), ("zero", 0.0)]
    for entry_id in ("large", "tiny"):
        query = vectors_by_id[entry_id]
        assert index.search(query, 3) == aligned
        assert index.score_subset(query, list(vectors_by_id)) == aligned
        assert index.vector(entry_id).dtype == np.float32

    zero = vectors_by_id["zero"]
    assert index.search(zero, 3) == [("large", 0.0), ("tiny", 0.0), ("zero", 0.0)]
    assert index.score_subset(zero, list(vectors_by_id)) == [("zero", 1.0), ("large", 0.0), ("tiny", 0.0)]


def test_duplicates_replace_and_deletes_compact():
    index, data = filled(3000)
    index.add("id-00000", (-data["id-00001"]).tolist())  # Replace: only the new vector remains.
    assert index.entry_count() == 3000
    assert index.score_subset(data["id-00001"].tolist(), ["id-00000"])[0][1] == pytest.approx(-1.0, abs=1e-5)
    for i in range(1, 1500):
        index.remove(f"id-{i:05d}")
    assert index._dead < 1500 and index.entry_count() == 1501  # Compacted on the way.
    query = data["id-02999"]
    assert index.search(query.tolist(), 1)[0][0] == "id-02999"
    with pytest.raises(KeyError):
        index.remove("id-00001")


@pytest.mark.parametrize("replace_existing", [False, True])
def test_failed_registration_keeps_vector_and_id_mapping_coherent(tmp_path, replace_existing):
    class FailOnce(dict):
        def __setitem__(self, key, value):
            if not self.failed:
                self.failed = True
                raise MemoryError("row registration failed")
            super().__setitem__(key, value)

        failed = False

    index = VectorIndex(tmp_path / "index", 2, "m")
    index.add("first", [1.0, 0.0])
    index._view = index._view._replace(rows=FailOnce(index._view.rows))
    entry_id = "first" if replace_existing else "new"
    with pytest.raises(MemoryError):
        index.add(entry_id, [0.0, 1.0])
    assert index.search([1.0, 0.0], 3) == [("first", 1.0)]
    assert index.capture().ids == ["first"]

    index.add(entry_id, [0.0, 1.0])
    index.add("last", [-1.0, 0.0])
    snapshot = index.capture()
    meta = index.generation_meta(snapshot, write_generation(tmp_path, "g", snapshot))
    reloaded = VectorIndex.load_generation(tmp_path, "g", meta)
    assert reloaded.search([0.0, 1.0], 3)[0] == (entry_id, 1.0)
    assert reloaded.search([-1.0, 0.0], 3)[0] == ("last", 1.0)


def test_generation_round_trip_preserves_scores(tmp_path):
    index, data = filled(1500)
    for i in range(0, 1500, 3):
        index.remove(f"id-{i:05d}")
    snapshot = index.capture()
    meta = index.generation_meta(snapshot, write_generation(tmp_path, "g", snapshot))
    loaded = VectorIndex.load_generation(tmp_path, "g", meta)
    assert loaded.known_entry_ids() == index.known_entry_ids()
    query = vectors(1, seed=5)[0].tolist()
    assert loaded.search(query, 20) == index.search(query, 20)


def test_generation_with_empty_first_block_preserves_later_rows(tmp_path, monkeypatch):
    index, _ = filled(2)
    index.remove("id-00000")
    monkeypatch.setattr("storage.vector_index._FLUSH_BYTES", D * 4)
    snapshot = index.capture()
    meta = index.generation_meta(snapshot, write_generation(tmp_path, "g", snapshot))
    loaded = VectorIndex.load_generation(tmp_path, "g", meta)
    assert loaded.known_entry_ids() == {"id-00001"}


@pytest.mark.parametrize("collision", [0, 1])
def test_exclusive_write_collision_preserves_unowned_files(tmp_path, collision):
    index, _ = filled(1)
    files = generation_files(tmp_path, "g")
    files[collision].write_bytes(b"previous generation")
    if collision == 0:  # Failing the first open must not remove either file.
        files[1].write_bytes(b"previous IDs")
    with pytest.raises(FileExistsError):
        write_generation(tmp_path, "g", index.capture())
    assert files[collision].read_bytes() == b"previous generation"
    if collision == 0:
        assert files[1].read_bytes() == b"previous IDs"
    else:
        assert not files[0].exists()


def test_legacy_usearch_files_load_once_as_interim(tmp_path):
    usearch = pytest.importorskip("usearch.index")
    data = vectors(50)
    path = tmp_path / "legacy.usearch"
    native = usearch.Index(ndim=D, metric="cos", dtype="f32")
    keys = np.arange(3, 53, dtype=np.uint64)  # Sparse, non-zero-based keys as left by removals.
    native.add(keys, data)
    native.save(str(path))
    Path(f"{path}.idmap.json").write_text(json.dumps(
        {"id_to_key": {f"id-{k}": int(k) for k in keys}, "next_key": 60}), encoding="utf-8")
    Path(f"{path}.meta.json").write_text(json.dumps(
        {"model_name": "m", "dimensions": D, "entry_count": 50, "embedding_schema_version": 1}), encoding="utf-8")
    loaded = VectorIndex.load(path)
    assert loaded.entry_count() == 50 and loaded.generation is None
    assert loaded.search(data[7].tolist(), 1)[0][0] == "id-10"


def test_concurrent_searches_stay_coherent_during_mutation_growth_and_capture(tmp_path):
    index, data = filled(2000)
    lock = threading.Lock()
    stop = threading.Event()
    errors: list[str] = []
    queries = vectors(8, seed=9)

    def searcher():
        while not stop.is_set():
            query = queries[np.random.default_rng().integers(8)]
            for entry_id, score in index.search(query.tolist(), 15):
                with lock:
                    vector = data.get(entry_id)
                if vector is not None and abs(score - cosine(query, vector)) > 1e-4:
                    errors.append(f"{entry_id}: {score} vs {cosine(query, vector)}")

    threads = [threading.Thread(target=searcher) for _ in range(3)]
    for thread in threads:
        thread.start()
    rng = np.random.default_rng(3)
    try:
        for step in range(6000):  # Growth, removals (compaction), replacements and captures.
            entry_id = f"new-{step:05d}"
            vector = rng.standard_normal(D).astype(np.float32)
            with lock:
                data[entry_id] = vector
            index.add(entry_id, vector.tolist())
            if step % 3 == 0:
                victim = f"id-{step % 2000:05d}"
                if index.contains(victim):
                    index.remove(victim)
            if step % 1000 == 0:
                snapshot = index.capture()
                write_generation(generation_dir(tmp_path / "x"), f"g{step}", snapshot)
    finally:
        stop.set()
        for thread in threads:
            thread.join()
    assert errors == []


def test_checkpoint_gate_byte_budget_spacing_controls_age_and_pending():
    from core.vector_embed import CHECKPOINT_PENDING_CHANGES, VectorEmbedder
    from core.vector_index_holder import VectorIndexHolder

    index, _ = filled(1000)  # 1000 x 32 x 4 bytes = 128 KB per snapshot.
    embedder = VectorEmbedder(None, index_holder=VectorIndexHolder(index), checkpoint_interval=60.0,
                              daily_write_budget=128_000 * 86400 / 600)  # Spacing: 600 s.
    now = index.committed_at
    index.applied_rev, index.covered_rev = CHECKPOINT_PENDING_CHANGES, 0
    index.committed_at = now - 300
    assert not embedder.checkpoint_due(index)  # Pending pressure, but inside the byte-budget spacing.
    index.committed_at = now - 601
    assert embedder.checkpoint_due(index)
    index.applied_rev = 1
    assert embedder.checkpoint_due(index)  # Age makes it due once the spacing has passed.
    embedder._checkpoint_interval = 3600.0
    assert not embedder.checkpoint_due(index)  # Neither old enough nor enough pending changes.
    embedder._checkpoint_interval = 60.0
    embedder._refused_at = time.monotonic()
    assert not embedder.checkpoint_due(index)  # A refused attempt's bytes count: the retry waits a full spacing.


def test_rebuild_progress_saves_are_spaced_by_shadow_size(tmp_path):
    from core.rebuild_coordinator import RebuildCoordinator
    from core.vector_embed import write_spacing_seconds
    from core.vector_index_holder import VectorIndexHolder

    assert write_spacing_seconds(4_600_000_000 // 86400 * 600, 4.6e9) == pytest.approx(600, rel=1e-3)

    class Storage:
        pass

    coordinator = RebuildCoordinator(
        storage=Storage(), embedding_provider=None, index_holder=VectorIndexHolder(None), index_path=tmp_path / "i",
        target_model_name="m", target_dimensions=D, target_schema_version=1, reason="t",
        progress_interval=0, daily_write_budget=1.0,  # One byte a day: never due while the shadow is non-empty.
    )
    coordinator._shadow, _ = filled(10)
    batches = iter([1, 1, 0])
    saves = []
    coordinator._process_one_batch = lambda: next(batches)
    coordinator._save_progress = lambda: saves.append(1)
    coordinator._finalize = lambda: None
    coordinator._check_authority = lambda: None
    coordinator._rebuild_loop()
    assert saves == []
