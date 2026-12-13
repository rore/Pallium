from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

try:
    import usearch  # noqa: F401
    HAS_USEARCH = True
except ImportError:
    HAS_USEARCH = False

requires_usearch = pytest.mark.skipif(not HAS_USEARCH, reason="usearch not installed")


def _reload(idx, tmp_path: Path):
    """Persist through capture/write_generation/generation_meta and load the generation back."""
    from storage.vector_index import VectorIndex, write_generation
    snapshot = idx.capture()
    digests = write_generation(tmp_path / "gens", "g1", snapshot)
    meta = idx.generation_meta(snapshot, digests)
    return VectorIndex.load_generation(tmp_path / "gens", "g1", meta), meta


def _write_legacy(index_path: Path, ids_vectors: dict, dimensions: int = 3, model_name: str = "test-model") -> None:
    """Create a pre-generation usearch index (binary + idmap + meta) directly."""
    from usearch.index import Index
    native = Index(ndim=dimensions, metric="cos", dtype="f32")
    id_to_key = {}
    for key, (entry_id, vector) in enumerate(ids_vectors.items()):
        native.add(key, np.asarray(vector, dtype=np.float32))
        id_to_key[entry_id] = key
    if ids_vectors:
        native.save(str(index_path))
    Path(f"{index_path}.idmap.json").write_text(json.dumps({"id_to_key": id_to_key}), encoding="utf-8")
    Path(f"{index_path}.meta.json").write_text(json.dumps({
        "model_name": model_name, "dimensions": dimensions,
        "entry_count": len(ids_vectors), "embedding_schema_version": 1,
    }), encoding="utf-8")


def test_import_guard_when_usearch_missing():
    """When usearch is not installed, _require_usearch raises ImportError with a clear message."""
    with patch.dict("sys.modules", {"usearch": None, "usearch.index": None}):
        from storage.vector_index import _require_usearch

        # Force re-import to pick up patched modules
        with pytest.raises(ImportError, match="usearch is required"):
            _require_usearch()


def test_create_empty_and_entry_count(tmp_path: Path):
    from storage.vector_index import VectorIndex

    index_path = tmp_path / "test.index"
    idx = VectorIndex.create_empty(index_path, dimensions=3, model_name="test-model")
    assert idx.entry_count() == 0
    assert idx.model_name == "test-model" and idx.dimensions == 3
    # In-memory only: nothing is written
    assert list(tmp_path.iterdir()) == []


def test_load_empty_legacy_index_skips_native_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from storage.vector_index import VectorIndex

    index_path = tmp_path / "test.index"
    Path(f"{index_path}.idmap.json").write_text(json.dumps({"id_to_key": {}}), encoding="utf-8")
    Path(f"{index_path}.meta.json").write_text(json.dumps(
        {"model_name": "test-model", "dimensions": 3, "entry_count": 0, "embedding_schema_version": 1}
    ), encoding="utf-8")

    def _unexpected(*_args):
        raise AssertionError("empty vector index should not touch the native library")

    monkeypatch.setattr("storage.vector_index._require_usearch", _unexpected)

    loaded = VectorIndex.load(index_path)

    assert loaded.entry_count() == 0
    assert loaded.model_name == "test-model"
    assert loaded.dimensions == 3


@requires_usearch
def test_load_reads_legacy_usearch_files(tmp_path: Path):
    from storage.vector_index import VectorIndex

    index_path = tmp_path / "legacy.index"
    _write_legacy(index_path, {"é-שלום": [1.0, 0.0, 0.0], "other": [0.0, 1.0, 0.0]})

    loaded = VectorIndex.load(index_path)

    assert loaded.known_entry_ids() == frozenset({"é-שלום", "other"})
    assert loaded.search([1.0, 0.0, 0.0], 1)[0] == ("é-שלום", pytest.approx(1.0, abs=1e-5))


def test_add_and_search(tmp_path: Path):
    from storage.vector_index import VectorIndex

    index_path = tmp_path / "test.index"
    idx = VectorIndex(index_path, dimensions=3, model_name="test-model")

    idx.add("entry-1", [1.0, 0.0, 0.0])
    idx.add("entry-2", [0.0, 1.0, 0.0])
    idx.add("entry-3", [1.0, 1.0, 0.0])
    assert idx.entry_count() == 3

    # Search for vector close to entry-1
    results = idx.search([1.0, 0.0, 0.0], k=2)
    assert len(results) == 2
    assert results[0][0] == "entry-1"
    assert results[0][1] == pytest.approx(1.0, abs=0.01)


def test_score_subset_uses_keyed_vectors_and_deterministic_cosine(tmp_path: Path):
    from storage.vector_index import VectorIndex

    idx = VectorIndex(tmp_path / "test.index", dimensions=2, model_name="test-model")
    idx.add("b", [1.0, 0.0])
    idx.add("a", [1.0, 0.0])
    idx.add("zero", [0.0, 0.0])
    assert idx.score_subset([1.0, 0.0], ["missing", "zero", "b", "a"]) == [
        ("a", pytest.approx(1.0)),
        ("b", pytest.approx(1.0)),
        ("zero", pytest.approx(0.0)),
    ]

    assert idx.score_subset([0.0, 0.0], ["b", "zero"]) == [
        ("zero", pytest.approx(1.0)),
        ("b", pytest.approx(0.0)),
    ]


def test_score_subset_handles_negative_missing_duplicates_and_dimension_errors(tmp_path: Path):
    from storage.vector_index import VectorIndex

    idx = VectorIndex(tmp_path / "test.index", dimensions=2, model_name="test-model")
    idx.add("positive", [2.0, 0.0])
    idx.add("negative", [-3.0, 0.0])
    assert idx.score_subset([1.0, 0.0], ["missing", "negative", "positive", "positive"]) == [
        ("positive", pytest.approx(1.0)),
        ("negative", pytest.approx(-1.0)),
    ]
    with pytest.raises(ValueError):
        idx.score_subset([1.0], ["positive"])


def test_score_subset_matches_real_usearch_zero_and_cosine_semantics(tmp_path: Path):
    from storage.vector_index import VectorIndex

    idx = VectorIndex(tmp_path / "real.index", dimensions=2, model_name="real-usearch")
    idx.add("both-zero", [0.0, 0.0])
    idx.add("one-zero", [1.0, 0.0])
    idx.add("opposite", [-2.0, 0.0])
    idx.add("non-unit", [3.0, 4.0])
    idx.add("tie-b", [0.6, 0.8])
    idx.add("tie-a", [0.6, 0.8])

    assert idx.score_subset([0.0, 0.0], [
        "missing", "both-zero", "one-zero", "opposite", "non-unit", "tie-b", "tie-a"
    ]) == [
        ("both-zero", pytest.approx(1.0)),
        ("non-unit", pytest.approx(0.0)),
        ("one-zero", pytest.approx(0.0)),
        ("opposite", pytest.approx(0.0)),
        ("tie-a", pytest.approx(0.0)),
        ("tie-b", pytest.approx(0.0)),
    ]
    assert idx.score_subset([1.0, 0.0], [
        "missing", "both-zero", "one-zero", "opposite", "non-unit", "tie-b", "tie-a"
    ]) == [
        ("one-zero", pytest.approx(1.0)),
        ("non-unit", pytest.approx(0.6)),
        ("tie-a", pytest.approx(0.6)),
        ("tie-b", pytest.approx(0.6)),
        ("both-zero", pytest.approx(0.0)),
        ("opposite", pytest.approx(-1.0)),
    ]
    query = [1.0, 0.0]
    entry_ids = ["both-zero", "one-zero", "opposite", "non-unit", "tie-b", "tie-a"]
    subset_scores = dict(idx.score_subset(query, entry_ids))
    native_scores = dict(idx.search(query, idx.entry_count()))
    assert subset_scores == pytest.approx(native_scores, abs=1e-6)


def test_add_replaces_existing(tmp_path: Path):
    from storage.vector_index import VectorIndex

    index_path = tmp_path / "test.index"
    idx = VectorIndex(index_path, dimensions=3, model_name="test-model")

    idx.add("entry-1", [1.0, 0.0, 0.0])
    idx.add("entry-1", [0.0, 1.0, 0.0])  # Replace
    assert idx.entry_count() == 1

    results = idx.search([0.0, 1.0, 0.0], k=1)
    assert results[0][0] == "entry-1"
    assert results[0][1] == pytest.approx(1.0, abs=0.01)


def test_remove(tmp_path: Path):
    from storage.vector_index import VectorIndex

    index_path = tmp_path / "test.index"
    idx = VectorIndex(index_path, dimensions=3, model_name="test-model")

    idx.add("entry-1", [1.0, 0.0, 0.0])
    idx.add("entry-2", [0.0, 1.0, 0.0])
    assert idx.entry_count() == 2

    idx.remove("entry-1")
    assert idx.entry_count() == 1

    results = idx.search([1.0, 0.0, 0.0], k=5)
    assert len(results) == 1
    assert results[0][0] == "entry-2"


def test_remove_nonexistent_raises(tmp_path: Path):
    from storage.vector_index import VectorIndex

    index_path = tmp_path / "test.index"
    idx = VectorIndex(index_path, dimensions=3, model_name="test-model")

    with pytest.raises(KeyError):
        idx.remove("nonexistent")


def test_search_empty_index(tmp_path: Path):
    from storage.vector_index import VectorIndex

    index_path = tmp_path / "test.index"
    idx = VectorIndex(index_path, dimensions=3, model_name="test-model")

    results = idx.search([1.0, 0.0, 0.0], k=5)
    assert results == []


def test_generation_round_trip(tmp_path: Path):
    from storage.vector_index import VectorIndex

    idx = VectorIndex(tmp_path / "test.index", dimensions=3, model_name="test-model")
    idx.add("entry-1", [1.0, 0.0, 0.0])
    idx.add("entry-2", [0.0, 1.0, 0.0])
    idx.add("entry-3", [0.0, 0.0, 1.0])

    loaded, _meta = _reload(idx, tmp_path)
    assert loaded.entry_count() == 3
    assert loaded.model_name == "test-model"
    assert loaded.dimensions == 3

    results = loaded.search([1.0, 0.0, 0.0], k=2)
    assert len(results) == 2
    assert results[0][0] == "entry-1"
    assert results[0][1] == pytest.approx(1.0, abs=0.01)


def test_generation_round_trip_after_remove(tmp_path: Path):
    from storage.vector_index import VectorIndex

    idx = VectorIndex(tmp_path / "test.index", dimensions=3, model_name="test-model")
    idx.add("entry-1", [1.0, 0.0, 0.0])
    idx.add("entry-2", [0.0, 1.0, 0.0])
    idx.remove("entry-1")

    loaded, _meta = _reload(idx, tmp_path)
    assert loaded.entry_count() == 1

    results = loaded.search([1.0, 0.0, 0.0], k=5)
    assert len(results) == 1
    assert results[0][0] == "entry-2"


def test_generation_meta_contents(tmp_path: Path):
    from storage.vector_index import GENERATION_FORMAT, VectorIndex

    idx = VectorIndex(tmp_path / "test.index", dimensions=128, model_name="text-embedding-ada-002")
    idx.add("a", [0.1] * 128)
    idx.add("b", [0.2] * 128)

    _loaded, meta = _reload(idx, tmp_path)
    assert {key: value for key, value in meta.items() if not key.endswith("sha256")} == {
        "format": GENERATION_FORMAT,
        "model_name": "text-embedding-ada-002",
        "dimensions": 128,
        "entry_count": 2,
        "embedding_schema_version": 1,
    }
    assert set(meta) >= {"index_sha256", "ids_sha256"}


def test_vector_index_config_defaults():
    from storage.vector_index import VectorIndexConfig

    config = VectorIndexConfig()
    assert config.enabled is True
    assert config.index_path == "./vector_index"
    assert config.embedding_provider == "onnx"
    assert config.min_similarity is None  # None = use model's recommended value


def test_vector_index_config_custom():
    from storage.vector_index import VectorIndexConfig

    config = VectorIndexConfig(
        enabled=True,
        index_path="/tmp/custom.index",
        embedding_provider="openai",
        min_similarity=0.5,
    )
    assert config.enabled is True
    assert config.index_path == "/tmp/custom.index"
    assert config.embedding_provider == "openai"
    assert config.min_similarity == 0.5


def test_search_k_larger_than_entries(tmp_path: Path):
    from storage.vector_index import VectorIndex

    index_path = tmp_path / "test.index"
    idx = VectorIndex(index_path, dimensions=3, model_name="test-model")
    idx.add("only-one", [1.0, 0.0, 0.0])

    results = idx.search([1.0, 0.0, 0.0], k=100)
    assert len(results) == 1
    assert results[0][0] == "only-one"


def test_search_results_sorted_by_similarity_descending(tmp_path: Path):
    from storage.vector_index import VectorIndex

    index_path = tmp_path / "test.index"
    idx = VectorIndex(index_path, dimensions=3, model_name="test-model")
    idx.add("exact", [1.0, 0.0, 0.0])
    idx.add("partial", [0.7, 0.7, 0.0])
    idx.add("orthogonal", [0.0, 1.0, 0.0])

    results = idx.search([1.0, 0.0, 0.0], k=3)
    assert len(results) == 3
    # Similarities should be in descending order
    similarities = [r[1] for r in results]
    assert similarities == sorted(similarities, reverse=True)
    assert results[0][0] == "exact"


@pytest.mark.parametrize("populated", [False, True])
def test_generation_round_trip_unicode_ids_and_empty(populated, tmp_path):
    from storage.vector_index import VectorIndex
    index = VectorIndex.create_empty(tmp_path / "native.index", 2, "generic")
    if populated:
        index.add("é-שלום", [1., 0.])
        index.add("removed", [0., 1.])
        index.remove("removed")
    loaded, _meta = _reload(index, tmp_path)
    assert loaded.entry_count() == int(populated)
    assert (loaded.search([1., 0.], 1)[0][0] if populated else loaded.search([1., 0.], 1)) == ("é-שלום" if populated else [])
