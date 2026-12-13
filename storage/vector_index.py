from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

try:  # The vector extra; configuration imports this module without it.
    import numpy as np
except ImportError:
    np = None


@dataclass(frozen=True)
class VectorIndexConfig:
    enabled: bool = True
    index_path: str = "./vector_index"
    embedding_provider: str = "onnx"  # key into embedding_providers
    min_similarity: float | None = None  # None = use model's recommended value


def _require_usearch():
    """Lazy import of usearch, used only to read a pre-generation index once."""
    try:
        from usearch.index import Index
    except ImportError:
        raise ImportError(
            "usearch is required to read a pre-generation vector index but is not installed. "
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


def _atomic_write_json(path: Path, data: dict) -> None:
    """Write JSON to a file atomically via temp file + os.replace."""
    tmp = path.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(data), encoding="utf-8")
        _replace_with_retry(str(tmp), str(path))
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


GENERATION_FORMAT = 3
_fsync = os.fsync  # Module seam: the cost harness times each flush.
_CHUNK_ROWS = 8192  # Streaming unit for hash and load: about 25 MB at 768 dimensions.
# Generation files are written in pieces of this size, each flushed and then followed by an idle
# pause as long as the flush took. This paces the writer so other commits interleave with small
# flushes; it is not a bound on their wait (the device and other writers decide that).
_FLUSH_BYTES = 8 << 20


class _View(NamedTuple):
    """What one search reads. Rows below ``count`` never change in ``matrix``; removal only clears ``valid``."""

    matrix: np.ndarray  # capacity x dimensions, float32, unit-length rows (zero rows stay zero)
    count: int
    ids: list[str]  # Row -> entry ID; append-only for this matrix.
    valid: np.ndarray  # Row -> live flag.
    rows: dict[str, int]  # Entry ID -> row; replaced with the matrix on compaction.


@dataclass(frozen=True)
class Snapshot:
    """A consistent capture: the shared rows below ``count`` plus a copied live mask and ID list."""

    matrix: np.ndarray
    count: int
    valid: np.ndarray
    ids: list[str]

    @property
    def entry_count(self) -> int:
        return int(np.count_nonzero(self.valid))


def generation_dir(index_path: Path) -> Path:
    """Directory of immutable generations; SQLite names the one in use."""
    return Path(f"{index_path}.generations")


def generation_files(directory: Path, gen: str) -> tuple[Path, Path]:
    return Path(directory) / f"{gen}.f32", Path(directory) / f"{gen}.ids.json"


def write_generation(directory: Path, gen: str, snapshot: Snapshot) -> tuple[str, str]:
    """Stream live rows and IDs to new files, flush them, and return their SHA-256 digests.

    Nothing reads the files until SQLite names them. NumPy slicing, file writes
    and hashing of large buffers release the GIL, so other threads keep running.
    """
    Path(directory).mkdir(parents=True, exist_ok=True)
    index_file, ids_file = generation_files(directory, gen)
    rows_hash, live_ids = hashlib.sha256(), []
    created = []
    try:
        step = max(1, _FLUSH_BYTES // max(1, snapshot.matrix.shape[1] * 4))
        with open(index_file, "xb") as handle:
            created.append(index_file)
            for start in range(0, snapshot.count, step):
                stop = min(start + step, snapshot.count)
                keep = snapshot.valid[start:stop]
                block = np.ascontiguousarray(snapshot.matrix[start:stop][keep])
                _paced_write(handle, block)
                rows_hash.update(block)
                live_ids.extend(snapshot.ids[start + int(i)] for i in np.flatnonzero(keep))
            handle.flush()
            _fsync(handle.fileno())
        ids_bytes = json.dumps(live_ids, separators=(",", ":")).encode()
        with open(ids_file, "xb") as handle:
            created.append(ids_file)
            _paced_write(handle, ids_bytes)
    except BaseException:
        for path in created:
            with suppress(OSError):  # Keep the original write error even if cleanup fails.
                path.unlink(missing_ok=True)
        raise
    return rows_hash.hexdigest(), hashlib.sha256(ids_bytes).hexdigest()


def _paced_write(handle, data) -> None:
    view = memoryview(data)
    if view.nbytes == 0:
        return
    view = view.cast("B")
    for start in range(0, len(view), _FLUSH_BYTES):
        handle.write(view[start:start + _FLUSH_BYTES])
        handle.flush()
        flushed = time.perf_counter()
        _fsync(handle.fileno())
        time.sleep(time.perf_counter() - flushed)


def delete_generation(directory: Path, gen: str | None) -> None:
    if gen:
        for path in generation_files(directory, gen):
            path.unlink(missing_ok=True)


def _unit(vector, dimensions: int) -> np.ndarray:
    row = np.asarray(vector, dtype=np.float32).reshape(-1)
    if row.shape != (dimensions,) or not np.all(np.isfinite(row)):
        raise ValueError(f"expected {dimensions} finite values, got shape {row.shape}")
    # Squaring finite float32 values can overflow or underflow in float32.
    wide = row.astype(np.float64)
    norm = np.linalg.norm(wide)
    return (wide / norm).astype(np.float32) if norm > 0.0 else row


class VectorIndex:
    """In-process exact cosine vector index on a NumPy float32 matrix.

    Rows are unit-length (zero vectors stay zero and score 0 in search).
    Mutations serialize on a per-instance lock; searches take no lock and read
    one immutable view, so score-to-ID mapping stays coherent while NumPy
    releases the GIL. A search concurrent with a removal may still see the
    removed entry once.
    """

    def __init__(self, index_path: Path, dimensions: int, model_name: str, embedding_schema_version: int = 1) -> None:
        self._index_path = Path(index_path)
        self._dimensions = dimensions
        self._model_name = model_name
        self._embedding_schema_version = embedding_schema_version
        self._mutation_lock = threading.RLock()
        self._view = _View(np.zeros((0, dimensions), dtype=np.float32), 0, [], np.zeros(0, dtype=bool), {})
        self._dead = 0
        # Checkpoint position, owned by the index owner: generation, epoch and replayed revision.
        self.generation: str | None = None
        self.epoch: int | None = None
        self.applied_rev: int = 0
        self.covered_rev: int = 0
        # When the named generation was committed (load or creation until then): checkpoint pacing anchor.
        self.committed_at: float = time.monotonic()

    # --- Mutation (serialized) ---

    def add(self, entry_id: str, vector: list[float]) -> None:
        """Add or replace a vector for the given entry_id."""
        row = _unit(vector, self._dimensions)  # Validate before any mutation.
        with self._mutation_lock:
            view = self._view
            previous = view.rows.get(entry_id)
            if view.count == len(view.matrix):
                view = self._resize(view, max(1024, view.count + view.count // 8))
            view.matrix[view.count] = row
            updated = view._replace(count=view.count + 1)
            view.ids.append(entry_id)
            try:
                view.rows[entry_id] = view.count
            except BaseException:
                view.ids.pop()
                raise
            view.valid[view.count] = True
            if previous is not None:
                view.valid[previous] = False
                self._dead += 1
            self._view = updated  # Publish the row last.
            if previous is not None and self._dead > max(1024, view.count // 4):
                self._compact()

    def reserve(self, rows: int) -> None:
        """Make room for ``rows`` entries up front, so a known-size build never copies the matrix to grow."""
        with self._mutation_lock:
            if rows > len(self._view.matrix):
                self._resize(self._view, rows)

    def remove(self, entry_id: str) -> None:
        """Remove a vector by entry_id. Raises KeyError if not found."""
        with self._mutation_lock:
            view = self._view
            row = view.rows.pop(entry_id)
            view.valid[row] = False
            self._dead += 1
            if self._dead > max(1024, view.count // 4):
                self._compact()

    def _resize(self, view: _View, capacity: int) -> _View:
        matrix = np.empty((capacity, self._dimensions), dtype=np.float32)
        matrix[:view.count] = view.matrix[:view.count]
        valid = np.zeros(capacity, dtype=bool)
        valid[:view.count] = view.valid[:view.count]
        view = view._replace(matrix=matrix, valid=valid)
        self._view = view  # Earlier views keep the old arrays for searches in flight.
        return view

    def _compact(self) -> None:
        view = self._view
        live = np.flatnonzero(view.valid[:view.count])
        matrix = np.empty((max(1024, len(live) + len(live) // 8), self._dimensions), dtype=np.float32)
        for start in range(0, len(live), _CHUNK_ROWS):
            chunk = live[start:start + _CHUNK_ROWS]
            matrix[start:start + len(chunk)] = view.matrix[chunk]
        ids = [view.ids[int(i)] for i in live]
        valid = np.zeros(len(matrix), dtype=bool)
        valid[:len(live)] = True
        self._view = _View(matrix, len(live), ids, valid, {entry_id: row for row, entry_id in enumerate(ids)})
        self._dead = 0

    # --- Reads (lock-free) ---

    def search(self, query_vector: list[float], k: int) -> list[tuple[str, float]]:
        """Returns (entry_id, cosine_similarity) sorted by similarity, then ID."""
        view = self._view
        query = _unit(query_vector, self._dimensions)
        if view.count == 0 or k <= 0:
            return []
        scores = view.matrix[:view.count] @ query
        scores[~view.valid[:view.count]] = -np.inf
        top = min(k, view.count)
        cutoff = scores[np.argpartition(-scores, top - 1)[top - 1]]
        rows = np.flatnonzero(scores >= cutoff)  # Every tie at the cutoff, so ID order decides it.
        hits = [(view.ids[int(row)], float(scores[row])) for row in rows if np.isfinite(scores[row])]
        hits.sort(key=lambda item: (-item[1], item[0]))
        return hits[:top]

    def score_subset(self, query_vector: list[float], entry_ids: list[str]) -> list[tuple[str, float]]:
        view = self._view
        query = _unit(query_vector, self._dimensions)
        query_zero = not query.any()
        hits: list[tuple[str, float]] = []
        for entry_id in dict.fromkeys(entry_ids):
            row = view.rows.get(entry_id)
            if row is None or row >= view.count or not view.valid[row]:
                continue
            vector = view.matrix[row]
            vector_zero = not vector.any()
            similarity = (
                1.0 if query_zero and vector_zero
                else 0.0 if query_zero or vector_zero
                else float(np.dot(query, vector))
            )
            hits.append((entry_id, similarity))
        hits.sort(key=lambda item: (-item[1], item[0]))
        return hits

    def vector(self, entry_id: str) -> np.ndarray | None:
        """Return the stored unit-length vector for entry_id, or None."""
        view = self._view
        row = view.rows.get(entry_id)
        return None if row is None or row >= view.count else view.matrix[row].copy()

    def contains(self, entry_id: str) -> bool:
        """Return whether a vector exists for entry_id."""
        return entry_id in self._view.rows

    def known_entry_ids(self) -> frozenset[str]:
        """Return the set of entry IDs currently in the index."""
        return frozenset(self._view.rows)

    def entry_count(self) -> int:
        """Return the number of entries currently in the index."""
        return len(self._view.rows)

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def dimensions(self) -> int:
        return self._dimensions

    @property
    def embedding_schema_version(self) -> int:
        return self._embedding_schema_version

    # --- Persistence ---

    def capture(self) -> Snapshot:
        """Capture a consistent snapshot without copying vectors: rows below the count never change."""
        with self._mutation_lock:
            view = self._view
            return Snapshot(view.matrix, view.count, view.valid[:view.count].copy(), view.ids[:view.count])

    def generation_meta(self, snapshot: Snapshot, digests: tuple[str, str]) -> dict:
        return {
            "format": GENERATION_FORMAT,
            "model_name": self._model_name,
            "dimensions": self._dimensions,
            "embedding_schema_version": self._embedding_schema_version,
            "entry_count": snapshot.entry_count,
            "index_sha256": digests[0],
            "ids_sha256": digests[1],
        }

    @classmethod
    def load_generation(cls, directory: Path, gen: str, meta: dict) -> VectorIndex:
        """Load a generation named by SQLite after verifying it; raises ValueError on any mismatch."""
        if not isinstance(meta, dict):
            raise ValueError("generation metadata is not an object")
        if meta.get("format") != GENERATION_FORMAT:
            raise ValueError(f"unsupported generation format {meta.get('format')!r}")
        index_file, ids_file = generation_files(directory, gen)
        count, dimensions = int(meta["entry_count"]), int(meta["dimensions"])
        try:
            ids_bytes = ids_file.read_bytes()
            size = index_file.stat().st_size
        except OSError as exc:
            raise ValueError(f"generation files unreadable: {exc}") from None
        if hashlib.sha256(ids_bytes).hexdigest() != meta["ids_sha256"]:
            raise ValueError("ID list hash mismatch")
        ids = json.loads(ids_bytes)
        if not isinstance(ids, list) or len(ids) != count or len(set(ids)) != count:
            raise ValueError("ID list does not match the recorded count or has duplicates")
        if size != count * dimensions * 4:
            raise ValueError("vector file size does not match the recorded count")
        instance = cls(Path(directory) / gen, dimensions, meta["model_name"],
                       embedding_schema_version=meta["embedding_schema_version"])
        matrix = np.empty((max(1024, count + count // 8), dimensions), dtype=np.float32)
        rows_hash = hashlib.sha256()
        with open(index_file, "rb") as handle:
            for start in range(0, count, _CHUNK_ROWS):
                block = matrix[start:min(start + _CHUNK_ROWS, count)]
                if handle.readinto(memoryview(block).cast("B")) != block.nbytes:
                    raise ValueError("vector file is truncated")
                rows_hash.update(block)
        if rows_hash.hexdigest() != meta["index_sha256"]:
            raise ValueError("vector file hash mismatch")
        valid = np.zeros(len(matrix), dtype=bool)
        valid[:count] = True
        instance._view = _View(matrix, count, ids, valid, {entry_id: row for row, entry_id in enumerate(ids)})
        instance.generation = gen
        return instance

    @classmethod
    def load_checkpoint(cls, connection, index_path: Path) -> VectorIndex:
        """Load the named generation, retrying once if a publisher retired it during the read."""
        query = "SELECT gen, gen_meta FROM vector_state WHERE id = 1"
        row = connection.execute(query).fetchone()
        if not row or not row[0]:
            raise FileNotFoundError("no vector checkpoint is named in SQLite")
        directory = generation_dir(index_path)
        try:
            return cls.load_generation(directory, row[0], json.loads(row[1]))
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            replacement = connection.execute(query).fetchone()
            if not replacement or not replacement[0] or replacement[0] == row[0]:
                raise
        return cls.load_generation(directory, replacement[0], json.loads(replacement[1]))

    @classmethod
    def load(cls, index_path: Path) -> VectorIndex:
        """Read a pre-generation usearch index once, as the interim index during the bootstrap rebuild."""
        index_path = Path(index_path)
        meta = json.loads(Path(f"{index_path}.meta.json").read_text(encoding="utf-8"))
        idmap = json.loads(Path(f"{index_path}.idmap.json").read_text(encoding="utf-8"))
        instance = cls(index_path, meta["dimensions"], meta["model_name"],
                       embedding_schema_version=meta.get("embedding_schema_version", 1))
        id_to_key = {entry_id: int(key) for entry_id, key in idmap["id_to_key"].items()}
        # Loading an empty usearch index can crash the Windows native runtime.
        if id_to_key and index_path.exists() and index_path.stat().st_size > 0:
            native = _require_usearch()(ndim=meta["dimensions"], metric="cos", dtype="f32")
            native.load(str(index_path))
            keys = np.fromiter(id_to_key.values(), dtype=np.uint64, count=len(id_to_key))
            vectors = native.get(keys)
            for entry_id, vector in zip(id_to_key, vectors):
                if vector is not None:
                    instance.add(entry_id, vector)
        return instance

    @classmethod
    def create_empty(cls, index_path: Path, dimensions: int, model_name: str,
                     embedding_schema_version: int = 1) -> VectorIndex:
        """Create a new empty in-memory index."""
        return cls(index_path, dimensions, model_name, embedding_schema_version=embedding_schema_version)
