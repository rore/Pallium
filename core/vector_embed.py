from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from core.contracts import ProcessResult
from core.indexing import (
    SOURCE_ITEM_VECTOR_TEXT_VIEW, VECTOR_EMBEDDING_PROVIDER_NAME,
    VECTOR_EMBEDDING_PROVIDER_VERSION, VECTOR_INDEX_TYPE,
    build_index_entry, source_item_embedding_text,
)
from core.models import IndexEntry, SourceItem
from core.vector_index_holder import VectorIndexHolder
from providers.embedding.base import EmbeddingProvider
from storage.base import StorageProvider
from storage.vector_index import Snapshot, VectorIndex, delete_generation, write_generation

logger = logging.getLogger(__name__)

SYNC_BATCH_SIZE = 256
CHECKPOINT_INTERVAL_SECONDS = 1800.0  # Age that makes a checkpoint due when anything changed.
CHECKPOINT_PENDING_CHANGES = 2000  # Pending revisions that make a checkpoint due sooner.
# Snapshot writes stay within 20% of the measured 23 GB/day full-rewrite baseline.
DAILY_WRITE_BUDGET_BYTES = 4.6e9


def write_spacing_seconds(snapshot_bytes: int, daily_write_budget: float = DAILY_WRITE_BUDGET_BYTES) -> float:
    """Minimum seconds between full snapshot writes of this size that keeps them within the daily budget."""
    return snapshot_bytes * 86400 / daily_write_budget


class VectorStateInvalidated(RuntimeError):
    """The SQLite epoch moved: this index can no longer publish or replay."""


class VectorPublicationPending(RuntimeError):
    """SQLite could not confirm whether a generation was committed."""


def record_provider(storage: StorageProvider, provider: EmbeddingProvider, entry_ids: list[str]) -> None:
    if entry_ids:
        storage.vector_record_provider(entry_ids, provider.model_name(), f"dim={provider.dimensions()}")


def embed_passages(provider: EmbeddingProvider, texts: list[str]) -> list[list[float]]:
    """Embed one vector per text; a short or long result raises before any index or watermark change."""
    vectors = provider.embed(texts, mode="passage") if texts else []
    if len(vectors) != len(texts):
        raise ValueError(f"embedding provider returned {len(vectors)} vectors for {len(texts)} texts")
    return vectors


def replay_dirty(
    storage: StorageProvider,
    provider: EmbeddingProvider,
    index: VectorIndex,
    *,
    lock,
    is_current: Callable[[], bool],
    until_rev: int | None = None,
    batch_size: int = SYNC_BATCH_SIZE,
    should_stop: Callable[[], bool] = lambda: False,
    on_batch: Callable[[], None] | None = None,
) -> int:
    """Apply dirty IDs above ``index.applied_rev`` by current SQLite presence.

    Embedding runs outside ``lock``; membership is rechecked under it so stale
    work cannot re-add a removed vector. The watermark advances only after a
    whole batch is applied; a stop leaves the rest dirty. Returns the number of index changes.
    """
    changed = 0
    while not should_stop():
        epoch, dirty, rows = storage.vector_dirty_after(index.applied_rev, batch_size)
        if epoch != index.epoch:
            raise VectorStateInvalidated(f"vector epoch {index.epoch} -> {epoch}")
        more = len(dirty) == batch_size
        if until_rev is not None and any(rev > until_rev for _entry_id, rev in dirty):
            dirty, more = [item for item in dirty if item[1] <= until_rev], False
        if not dirty:
            return changed
        pending = [(entry_id, rows[entry_id]) for entry_id, _rev in dirty
                   if entry_id in rows and not index.contains(entry_id)]
        vectors = embed_passages(provider, [text for _entry_id, text in pending])
        with lock:
            if not is_current():
                return changed
            present = storage.vector_present_ids([entry_id for entry_id, _rev in dirty])
            for entry_id, _rev in dirty:
                if entry_id not in present and index.contains(entry_id):
                    index.remove(entry_id)
                    changed += 1
            added = []
            for (entry_id, _text), vector in zip(pending, vectors):
                if entry_id in present:
                    index.add(entry_id, vector)
                    added.append(entry_id)
            changed += len(added)
            index.applied_rev = dirty[-1][1]
        record_provider(storage, provider, added)
        if on_batch is not None:
            on_batch()
        if not more:
            return changed
    return changed


def remove_superseded_generation(directory: Path, generation: str | None) -> None:
    try:
        delete_generation(directory, generation)
    except OSError:
        logger.warning("Superseded vector generation not removed", exc_info=True)


@dataclass(frozen=True)
class PendingVectorPublication:
    directory: Path
    generation: str
    expected: dict
    settle: Callable[[str | None], None]

    def finish(self, landed: bool, *, still_named: bool = False) -> None:
        self.settle(self.generation if landed else None)
        if not landed and not still_named:
            remove_superseded_generation(self.directory, self.generation)

    def readback(self, storage: StorageProvider) -> tuple[bool, bool]:
        state = storage.vector_state()
        landed = all(state[key] == value for key, value in self.expected.items())
        return landed, self.generation in (state["gen"], state["rebuild_gen"])


def write_and_publish(
    holder: VectorIndexHolder,
    storage: StorageProvider,
    directory: Path,
    index: VectorIndex,
    snapshot: Snapshot,
    commit: Callable[[str, dict], bool],
    *,
    fence: dict,
    settle: Callable[[str | None], None],
    on_pending: Callable[[], None] | None = None,
    pointer: str = "gen",
) -> str | None:
    """Publish under holder.publication, preserving one uncertain result for later readback."""
    if holder.pending is not None:
        raise VectorPublicationPending("an earlier vector publication is unresolved")
    gen = uuid.uuid4().hex
    meta = index.generation_meta(snapshot, write_generation(directory, gen, snapshot))
    attempt = PendingVectorPublication(directory, gen, {pointer: gen, **fence}, settle)
    try:
        ok = commit(gen, meta)
    except Exception as commit_error:
        try:
            ok, still_named = attempt.readback(storage)
        except Exception as read_error:
            holder.pending = attempt
            if on_pending is not None:
                on_pending()
            raise VectorPublicationPending(f"could not confirm vector generation {gen}") from read_error
        attempt.finish(ok, still_named=still_named)
        if not ok:
            raise
        logger.warning("Vector commit raised after naming generation %s; adopting it", gen, exc_info=commit_error)
    else:
        attempt.finish(ok)
    return gen if ok else None


class VectorEmbedder:
    """Keeps the in-memory vector index in step with SQLite and checkpoints it.

    The reconcile cycle replays dirty IDs and publishes generations. Foreground
    adds and removals stay immediate; adds verify the holder and SQLite
    membership at the owner boundary and never move the replay watermark.
    """

    def __init__(
        self,
        storage: StorageProvider,
        embedding_provider: EmbeddingProvider | None = None,
        *,
        index_holder: VectorIndexHolder,
        enabled: bool | None = None,
        checkpoint_interval: float = CHECKPOINT_INTERVAL_SECONDS,
        daily_write_budget: float = DAILY_WRITE_BUDGET_BYTES,
    ) -> None:
        self._storage = storage
        self._embedding_provider = embedding_provider
        self._holder = index_holder
        self._enabled = bool(embedding_provider or index_holder.index) if enabled is None else enabled
        self._logger = logger
        self._checkpoint_interval = checkpoint_interval
        self._daily_write_budget = daily_write_budget
        self._refused_at = float("-inf")  # A failed publication wrote its bytes too; retries are spaced.
        self._degraded_reason: str | None = None

    @property
    def publication_pending(self) -> bool:
        return self._holder.pending is not None

    @property
    def degraded_reason(self) -> str | None:
        if self.publication_pending:
            return "vector publication outcome unresolved"
        return self._degraded_reason

    @property
    def _vector_index(self) -> VectorIndex | None:
        return self._holder.index

    def _add_current(self, entries: list[IndexEntry]) -> bool:
        holder = self._holder
        original = holder.index
        provider = self._embedding_provider
        if provider is None or not entries or (original is None and holder.shadow is None):
            return False
        vectors = embed_passages(provider, [entry.text_view for entry in entries])
        model = provider.model_name(), provider.dimensions()
        with holder.mutation:
            targets = [index for index in (holder.index, holder.shadow) if index is not None and (
                index is original or (index.model_name, index.dimensions) == model
            )]
            if not targets:
                return False
            current = self._storage.vector_text_views([entry.id for entry in entries])
            added = []
            for entry, vector in zip(entries, vectors):
                if current.get(entry.id) == entry.text_view:
                    for index in targets:
                        index.add(entry.id, vector)
                    added.append(entry.id)
        record_provider(self._storage, provider, added)
        return bool(added)

    def embed_process_result(self, process_result: ProcessResult) -> bool:
        """Add committed vector entries to the live index; the dirty set covers any failure."""
        vector_entries = [e for e in process_result.index_entries if e.index_type == VECTOR_INDEX_TYPE]
        try:
            return self._add_current(vector_entries)
        except Exception:
            self._logger.warning("Vector embedding failed after commit; replay will catch gaps", exc_info=True)
            return False

    def build_source_item_vector_entry(self, source_item: SourceItem) -> IndexEntry | None:
        """Create and persist the eligible raw-source vector entry.

        The entry is persisted even when embedding is temporarily unavailable;
        reconciliation can embed it later.
        """
        if not self._enabled:
            return None
        try:
            embedding_text = source_item_embedding_text(source_item)
            if embedding_text is None:
                return None
            existing = self._storage.find_index_entry(
                target_kind="source_item",
                target_id=source_item.id,
                index_type=VECTOR_INDEX_TYPE,
                text_view_name=SOURCE_ITEM_VECTOR_TEXT_VIEW,
            )
            if existing is not None:
                return existing
            source_vector_entry = build_index_entry(
                target_kind="source_item",
                target_id=source_item.id,
                index_type=VECTOR_INDEX_TYPE,
                text_view=embedding_text,
                text_view_name=SOURCE_ITEM_VECTOR_TEXT_VIEW,
                provider_name=(
                    self._embedding_provider.model_name()
                    if self._embedding_provider is not None
                    else VECTOR_EMBEDDING_PROVIDER_NAME
                ),
                provider_version=(
                    f"dim={self._embedding_provider.dimensions()}"
                    if self._embedding_provider is not None
                    else VECTOR_EMBEDDING_PROVIDER_VERSION
                ),
            )
            self._storage.create_index_entry(source_vector_entry)
            return source_vector_entry
        except Exception:
            self._logger.warning("Source item vector entry creation failed", exc_info=True)
            return None

    def embed_and_persist_vector_entry(self, index_entry: IndexEntry) -> bool:
        """Embed one committed entry into the live index. Returns True if added."""
        with self._holder.mutation:
            index, shadow = self._holder.index, self._holder.shadow
            if shadow is None and (index is None or index.contains(index_entry.id)):
                return False
        try:
            return self._add_current([index_entry])
        except Exception:
            self._logger.warning("Source item vector embedding failed", exc_info=True)
            return False

    def remove_vector_entries(self, entry_ids: list[str]) -> bool:
        """Remove deleted entries from the live index now; their dirty rows also remove them."""
        if not entry_ids:
            return False
        removed = False
        with self._holder.mutation:
            present = self._storage.vector_present_ids(entry_ids)
            for index in (self._holder.index, self._holder.shadow):
                if index is not None:
                    for entry_id in entry_ids:
                        if entry_id not in present and index.contains(entry_id):
                            index.remove(entry_id)
                            removed = True
        return removed

    def _resolve_publication(self) -> None:
        holder = self._holder
        if not holder.publication.acquire(blocking=False):
            return
        try:
            pending = holder.pending
            if pending is not None:
                try:
                    landed, still_named = pending.readback(self._storage)
                except Exception:
                    self._logger.warning("Vector publication readback still unavailable", exc_info=True)
                    return
                pending.finish(landed, still_named=still_named)
                holder.pending = None
        finally:
            holder.publication.release()

    def reconcile(
        self, batch_size: int = SYNC_BATCH_SIZE, *, raise_errors: bool = False,
        should_stop: Callable[[], bool] = lambda: False,
        on_replayed: Callable[[], None] | None = None,
    ) -> int:
        """Replay dirty IDs into the live index, then checkpoint when due; a stop leaves the rest dirty."""
        index = self._holder.index
        try:
            if self.publication_pending and not should_stop():
                self._resolve_publication()
                index = self._holder.index  # Resolution may have installed the rebuilt holder.
            if self.publication_pending or self._embedding_provider is None or index is None or index.epoch is None:
                return 0
            changed = replay_dirty(
                self._storage, self._embedding_provider, index, lock=self._holder.mutation,
                is_current=lambda: self._holder.index is index, batch_size=batch_size, should_stop=should_stop,
            )
            if not should_stop():
                self.checkpoint()
            if on_replayed is not None:
                with self._holder.mutation:
                    if self._holder.index is index and not self.publication_pending and not should_stop():
                        on_replayed()
            return changed
        except VectorStateInvalidated as exc:
            self._degrade(index, f"vector checkpoint invalidated ({exc}); rebuild at next start")
            return 0
        except VectorPublicationPending:
            self._logger.warning("Vector publication unresolved; retaining both generations", exc_info=True)
            return 0
        except Exception:
            self._logger.warning("Vector replay failed; will retry next cycle", exc_info=True)
            if raise_errors:
                raise
            return 0

    def checkpoint_due(self, index: VectorIndex) -> bool:
        """Age or pending changes make a checkpoint due; the byte budget's spacing always applies.

        Both run from the index's last committed generation, so a rebuild's final publication
        counts; a refused attempt never does, but the next attempt waits a full interval.
        """
        now = time.monotonic()
        spacing = write_spacing_seconds(index.entry_count() * index.dimensions * 4, self._daily_write_budget)
        if now - self._refused_at < max(spacing, self._checkpoint_interval):
            return False
        since = now - index.committed_at
        if since < spacing:
            return False
        pending = index.applied_rev - index.covered_rev
        return since >= self._checkpoint_interval or pending >= CHECKPOINT_PENDING_CHANGES

    def checkpoint(self, *, force: bool = False) -> bool:
        """Publish the live index as a new generation when due and changed (always when forced)."""
        holder = self._holder
        if not holder.publication.acquire(blocking=False):
            return False
        try:
            if holder.pending is not None:  # Includes forced shutdown checkpoints.
                return False
            return self._checkpoint(force=force)
        finally:
            holder.publication.release()

    def _checkpoint(self, *, force: bool) -> bool:
        holder = self._holder
        index, directory = holder.index, holder.generation_dir
        if index is None or index.epoch is None or directory is None:
            return False
        if index.generation is not None and index.applied_rev <= index.covered_rev:
            return False
        if not force and not self.checkpoint_due(index):
            return False
        with holder.mutation:
            if holder.index is not index:
                return False
            snapshot, rev, prev_gen = index.capture(), index.applied_rev, index.generation

        def settle(gen: str | None) -> None:
            if gen is None:
                return
            with holder.mutation:
                index.generation, index.covered_rev, index.committed_at = gen, rev, time.monotonic()
            remove_superseded_generation(directory, prev_gen)

        try:
            gen = write_and_publish(
                holder, self._storage, directory, index, snapshot,
                lambda gen, meta: self._storage.vector_publish(
                    epoch=index.epoch, prev_gen=prev_gen, gen=gen, rev=rev, meta=meta,
                ),
                fence={"epoch": index.epoch, "gen_rev": rev}, settle=settle,
            )
        except Exception:  # A failed write or commit is spaced like a refusal.
            self._refused_at = time.monotonic()
            raise
        if gen is None:
            self._refused_at = time.monotonic()
            self._logger.warning("Vector checkpoint refused: epoch, pointer or rebuild authority changed")
            return False
        return True

    def _degrade(self, index: VectorIndex | None, reason: str) -> None:
        self._logger.error("Vector index degraded: %s", reason)
        self._degraded_reason = reason
        with self._holder.mutation:
            if self._holder.index is index:
                self._holder.swap(None)
