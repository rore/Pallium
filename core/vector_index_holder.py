"""Thread-safe mutable slot for the active VectorIndex.

All consumers (VectorEmbedder, VectorRetrievalProvider) hold a reference to the
holder, not the index directly. The holder's .index property returns the current
live index. Swap is atomic under a lock.
"""
from __future__ import annotations

import threading

from storage.vector_index import VectorIndex


class VectorIndexHolder:
    def __init__(self, index: VectorIndex | None = None) -> None:
        self._lock = threading.Lock()
        self._index = index
        # Held while a rebuild publishes new files and swaps, and while an index is saved.
        self.publish_lock = threading.Lock()
        # Set when a publication failed after touching the live files; saves stop until restart.
        self.publication_uncertain = False

    @property
    def index(self) -> VectorIndex | None:
        with self._lock:
            return self._index

    def swap(self, new_index: VectorIndex) -> VectorIndex | None:
        """Atomically replace the live index. Returns the previous index."""
        with self._lock:
            old = self._index
            self._index = new_index
            return old

    @property
    def is_available(self) -> bool:
        with self._lock:
            return self._index is not None
