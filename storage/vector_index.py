from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class VectorIndexConfig:
    enabled: bool = True
    index_path: str = "./vector_index"
    embedding_provider: str = "onnx"  # key into embedding_providers
    min_similarity: float | None = None  # None = use model's recommended value


def _require_usearch():
    """Lazy import guard for usearch. Raises a clear error when not installed."""
    try:
        from usearch.index import Index
    except ImportError:
        raise ImportError(
            "usearch is required for vector indexing but is not installed. "
            "Install it with: pip install usearch"
        ) from None
    return Index


def _replace_with_retry(src: str, dst: str, retries: int = 5, delay: float = 0.2) -> None:
    """os.replace with retry for Windows transient file locks (WinError 5 / WinError 32)."""
    for attempt in range(retries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == retries - 1 or sys.platform != "win32":
                raise
            time.sleep(delay * (attempt + 1))


GENERATION_FORMAT = 2


@dataclass(frozen=True)
class Snapshot:
    index_bytes: bytes | bytearray
    idmap_bytes: bytes
    entry_count: int
    next_key: int


def generation_dir(index_path: Path) -> Path:
    """Directory of immutable generations; SQLite names the one in use."""
    return Path(f"{index_path}.generations")


def generation_files(directory: Path, gen: str) -> tuple[Path, Path]:
    return Path(directory) / f"{gen}.usearch", Path(directory) / f"{gen}.idmap.json"


def write_generation(directory: Path, gen: str, snapshot: Snapshot) -> None:
    """Write and flush a new generation's files; nothing reads them until SQLite names them."""
    Path(directory).mkdir(parents=True, exist_ok=True)
    try:
        for path, data in zip(generation_files(directory, gen), (snapshot.index_bytes, snapshot.idmap_bytes)):
            with open(path, "xb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
    except BaseException:
        delete_generation(directory, gen)
        raise


def delete_generation(directory: Path, gen: str | None) -> None:
    if gen:
        for path in generation_files(directory, gen):
            path.unlink(missing_ok=True)


def _atomic_write_json(path: Path, data: dict) -> None:
    """Write JSON to a file atomically via temp file + os.replace."""
    tmp = path.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(data), encoding="utf-8")
        _replace_with_retry(str(tmp), str(path))
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


class VectorIndex:
    """In-process vector index backed by usearch.

    Wraps usearch.index.Index(ndim=dims, metric='cos', dtype='f32').
    Uses exact=True for search (brute-force cosine at current scale).

    Entry ID mapping: bidirectional dict between string UUIDs and usearch
    integer keys, persisted as {index_path}.idmap.json.

    Metadata file {index_path}.meta.json stores model_name, dimensions,
    and entry_count.

    Mutations and saves share a per-instance reentrant lock so persistence
    cannot mix generations while file writes release the GIL. Searches remain
    concurrent and may briefly miss an entry during an add or remove. Separate
    instances writing the same path require external coordination.
    """

    def __init__(self, index_path: Path, dimensions: int, model_name: str, embedding_schema_version: int = 1) -> None:
        Index = _require_usearch()
        self._index_path = Path(index_path)
        self._dimensions = dimensions
        self._model_name = model_name
        self._embedding_schema_version = embedding_schema_version
        self._index = Index(ndim=dimensions, metric="cos", dtype="f32")
        self._mutation_lock = threading.RLock()
        self._id_to_key: dict[str, int] = {}
        self._key_to_id: dict[int, str] = {}
        self._next_key: int = 0
        # Checkpoint position, owned by the index owner: generation, epoch and replayed revision.
        self.generation: str | None = None
        self.epoch: int | None = None
        self.applied_rev: int = 0
        self.covered_rev: int = 0

    def capture(self) -> Snapshot:
        """Copy a consistent binary and ID map; file work happens outside the lock."""
        with self._mutation_lock:
            index_bytes = self._index.save()  # One native copy; no second bytes() copy.
            ids, keys = list(self._id_to_key), list(self._id_to_key.values())
            next_key = self._next_key
        idmap = json.dumps({"ids": ids, "keys": keys, "next_key": next_key}, separators=(",", ":")).encode()
        return Snapshot(index_bytes, idmap, len(ids), next_key)

    def add(self, entry_id: str, vector: list[float]) -> None:
        """Add or replace a vector for the given entry_id."""
        import numpy as np

        with self._mutation_lock:
            if entry_id in self._id_to_key:
                self.remove(entry_id)
            key = self._next_key
            # Native first: a failed native call leaves the map and index consistent.
            self._index.add(key, np.array(vector, dtype=np.float32))
            self._next_key += 1
            self._id_to_key[entry_id] = key
            self._key_to_id[key] = entry_id

    def remove(self, entry_id: str) -> None:
        """Remove a vector by entry_id. Raises KeyError if not found."""
        with self._mutation_lock:
            if entry_id not in self._id_to_key:
                raise KeyError(entry_id)
            key = self._id_to_key[entry_id]
            self._index.remove(key)
            del self._id_to_key[entry_id], self._key_to_id[key]

    def search(self, query_vector: list[float], k: int) -> list[tuple[str, float]]:
        """Returns (entry_id, cosine_similarity) sorted descending by similarity.

        Uses exact=True for brute-force cosine search at current scale.
        """
        if not self._id_to_key:
            return []
        import numpy as np

        effective_k = min(k, len(self._id_to_key))
        results = self._index.search(np.array(query_vector, dtype=np.float32), effective_k, exact=True)
        hits: list[tuple[str, float]] = []
        for i in range(len(results.keys)):
            key = int(results.keys[i])
            if key in self._key_to_id:
                # usearch cosine metric returns distance; similarity = 1 - distance
                distance = float(results.distances[i])
                similarity = 1.0 - distance
                hits.append((self._key_to_id[key], similarity))
        hits.sort(key=lambda x: x[1], reverse=True)
        return hits

    def score_subset(
        self, query_vector: list[float], entry_ids: list[str]
    ) -> list[tuple[str, float]]:
        import math
        import numpy as np

        get = getattr(self._index, "get", None)
        if get is None:
            raise NotImplementedError("native vector index does not support keyed reads")
        unique_ids = list(dict.fromkeys(entry_ids))
        keys = [self._id_to_key.get(entry_id) for entry_id in unique_ids]
        present = [(entry_id, key) for entry_id, key in zip(unique_ids, keys) if key is not None]
        if not present:
            return []
        vectors = get([key for _entry_id, key in present])
        if vectors is None:
            return []
        if isinstance(vectors, tuple):
            vectors = vectors if len(vectors) == len(present) else vectors[0]
        query = np.asarray(query_vector, dtype=np.float32)
        query_norm = math.sqrt(float(np.dot(query, query)))
        hits: list[tuple[str, float]] = []
        for (entry_id, _key), vector in zip(present, vectors):
            if vector is None:
                continue
            vector = np.asarray(vector, dtype=np.float32)
            vector_norm = math.sqrt(float(np.dot(vector, vector)))
            similarity = (
                1.0
                if query_norm == 0.0 and vector_norm == 0.0
                else 0.0
                if query_norm == 0.0 or vector_norm == 0.0
                else float(np.dot(query, vector) / (query_norm * vector_norm))
            )
            hits.append((entry_id, similarity))
        hits.sort(key=lambda item: (-item[1], item[0]))
        return hits

    def save(self) -> None:
        """Persist the index, ID map, and metadata to disk.

        JSON sidecar files are written atomically via temp file + os.replace.
        meta.json is written LAST so its mtime serves as the change indicator.
        """
        with self._mutation_lock:
            self._index_path.parent.mkdir(parents=True, exist_ok=True)
            # 1. Binary index (atomic via temp + replace)
            tmp_index = self._index_path.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
            try:
                # Native path saving holds the GIL during disk I/O; Python writing releases it.
                tmp_index.write_bytes(self._index.save())
                _replace_with_retry(str(tmp_index), str(self._index_path))
            except BaseException:
                tmp_index.unlink(missing_ok=True)
                raise
            # 2. ID map (atomic)
            idmap_path = Path(f"{self._index_path}.idmap.json")
            idmap_data = {
                "id_to_key": self._id_to_key,
                "next_key": self._next_key,
            }
            _atomic_write_json(idmap_path, idmap_data)
            # 3. Meta LAST (atomic — its mtime is the freshness signal)
            meta_path = Path(f"{self._index_path}.meta.json")
            meta_data = {
                "model_name": self._model_name,
                "dimensions": self._dimensions,
                "entry_count": len(self._id_to_key),
                "embedding_schema_version": self._embedding_schema_version,
            }
            _atomic_write_json(meta_path, meta_data)

    @classmethod
    def load(cls, index_path: Path) -> VectorIndex:
        """Load a previously saved index from disk."""
        meta_path = Path(f"{index_path}.meta.json")
        meta_data = json.loads(meta_path.read_text(encoding="utf-8"))
        model_name = meta_data["model_name"]
        dimensions = meta_data["dimensions"]
        embedding_schema_version = meta_data.get("embedding_schema_version", 1)

        instance = cls(index_path, dimensions, model_name, embedding_schema_version=embedding_schema_version)

        idmap_path = Path(f"{index_path}.idmap.json")
        idmap_data = json.loads(idmap_path.read_text(encoding="utf-8"))
        instance._id_to_key = {k: int(v) for k, v in idmap_data["id_to_key"].items()}
        instance._key_to_id = {v: k for k, v in instance._id_to_key.items()}
        instance._next_key = idmap_data["next_key"]

        # Loading an empty persisted usearch index can crash the Windows native runtime.
        if meta_data.get("entry_count", 0) > 0 and index_path.exists() and index_path.stat().st_size > 0:
            instance._index.load(str(index_path))

        return instance

    @classmethod
    def create_empty(cls, index_path: Path, dimensions: int, model_name: str, embedding_schema_version: int = 1) -> VectorIndex:
        """Create a new empty index and persist it immediately."""
        instance = cls(index_path, dimensions, model_name, embedding_schema_version=embedding_schema_version)
        instance.save()
        return instance

    def entry_count(self) -> int:
        """Return the number of entries currently in the index."""
        return len(self._id_to_key)

    @property
    def model_name(self) -> str:
        """Return the model name this index was built with."""
        return self._model_name

    @property
    def dimensions(self) -> int:
        """Return the dimensionality of the vectors in this index."""
        return self._dimensions

    @property
    def embedding_schema_version(self) -> int:
        """Return the embedding schema version this index was built with."""
        return self._embedding_schema_version

    def generation_meta(self, snapshot: Snapshot) -> dict:
        return {
            "format": GENERATION_FORMAT,
            "model_name": self._model_name,
            "dimensions": self._dimensions,
            "embedding_schema_version": self._embedding_schema_version,
            "entry_count": snapshot.entry_count,
            "next_key": snapshot.next_key,
            "index_sha256": hashlib.sha256(snapshot.index_bytes).hexdigest(),
            "idmap_sha256": hashlib.sha256(snapshot.idmap_bytes).hexdigest(),
        }

    @classmethod
    def load_generation(cls, directory: Path, gen: str, meta: dict) -> VectorIndex:
        """Load a generation named by SQLite after verifying it; raises ValueError on any mismatch."""
        index_file, idmap_file = generation_files(directory, gen)
        if meta.get("format") != GENERATION_FORMAT:
            raise ValueError(f"unsupported generation format {meta.get('format')!r}")
        try:
            index_bytes, idmap_bytes = index_file.read_bytes(), idmap_file.read_bytes()
        except OSError as exc:
            raise ValueError(f"generation files unreadable: {exc}") from None
        if hashlib.sha256(index_bytes).hexdigest() != meta["index_sha256"]:
            raise ValueError("index file hash mismatch")
        if hashlib.sha256(idmap_bytes).hexdigest() != meta["idmap_sha256"]:
            raise ValueError("ID map hash mismatch")
        idmap = json.loads(idmap_bytes)
        ids, keys, next_key = idmap["ids"], [int(key) for key in idmap["keys"]], int(idmap["next_key"])
        count = meta["entry_count"]
        if len(ids) != count or len(keys) != count or next_key != meta["next_key"]:
            raise ValueError("ID map does not match the recorded count or next key")
        if len(set(ids)) != count or len(set(keys)) != count or any(key < 0 or key >= next_key for key in keys):
            raise ValueError("ID map has duplicate or out-of-range keys")
        instance = cls(Path(directory) / gen, meta["dimensions"], meta["model_name"],
                       embedding_schema_version=meta["embedding_schema_version"])
        if count:  # Loading an empty native index can crash the Windows native runtime.
            import numpy as np

            instance._index.load(index_bytes)
            if len(instance._index) != count or not bool(np.all(instance._index.contains(np.array(keys, dtype=np.uint64)))):
                raise ValueError("native index keys do not match the ID map")
        instance._id_to_key = dict(zip(ids, keys))
        instance._key_to_id = dict(zip(keys, ids))
        instance._next_key = next_key
        instance.generation = gen
        return instance

    def contains(self, entry_id: str) -> bool:
        """Return whether a vector exists for entry_id."""
        return entry_id in self._id_to_key

    def known_entry_ids(self) -> frozenset[str]:
        """Return the set of entry IDs currently in the index."""
        return frozenset(self._id_to_key.keys())