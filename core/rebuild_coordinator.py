"""Background vector index rebuild with SQLite-fenced progress and publication."""
from __future__ import annotations

import logging
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.exc import IntegrityError

from core.indexing import (
    SOURCE_ITEM_CONTENT_TEXT_VIEW, SOURCE_ITEM_VECTOR_TEXT_VIEW,
    VECTOR_EMBEDDING_PROVIDER_NAME, VECTOR_EMBEDDING_PROVIDER_VERSION,
    VECTOR_INDEX_TYPE, build_index_entry, source_item_embedding_text,
)
from core.vector_embed import (
    DAILY_WRITE_BUDGET_BYTES, VectorPublicationPending, VectorStateInvalidated, embed_passages,
    remove_superseded_generation, replay_dirty, write_and_publish, write_spacing_seconds,
)
from core.vector_index_holder import VectorIndexHolder
from core.vector_rebuild import _recompute_embedding_text
from providers.embedding.base import EmbeddingProvider
from storage.base import StorageProvider
from storage.sqlite_vector_state import DIRTY_BUDGET_ROWS, valid_vector_revision
from storage.vector_index import VectorIndex, delete_generation, generation_dir

logger = logging.getLogger(__name__)

PROGRESS_INTERVAL_SECONDS = 600.0
STALL_SECONDS = 1800.0


def raw_source_vector_backfill_needed(
    storage: StorageProvider, *, batch_size: int = 128,
) -> bool:
    """Return whether any eligible lexical source lacks its vector row."""
    optimized = getattr(storage, "raw_source_vector_backfill_needed", None)
    if callable(optimized):
        result = optimized(
            lexical_text_view_name=SOURCE_ITEM_CONTENT_TEXT_VIEW,
            vector_text_view_name=SOURCE_ITEM_VECTOR_TEXT_VIEW,
        )
        if isinstance(result, bool):
            return result
    after_id: str | None = None
    while True:
        batch = storage.list_index_entries_by_type_page(
            "lexical", after_id=after_id, limit=batch_size,
        )
        if not isinstance(batch, list):
            return False
        if not batch:
            return False
        for entry in batch:
            if (
                entry.target_kind != "source_item"
                or entry.text_view_name != SOURCE_ITEM_CONTENT_TEXT_VIEW
            ):
                continue
            try:
                source_item = storage.get_source_item(entry.target_id)
            except KeyError:
                continue
            if source_item_embedding_text(source_item) is None:
                continue
            if storage.find_index_entry(
                target_kind="source_item",
                target_id=source_item.id,
                index_type=VECTOR_INDEX_TYPE,
                text_view_name=SOURCE_ITEM_VECTOR_TEXT_VIEW,
            ) is None:
                return True
        after_id = batch[-1].id


class _Revoked(RuntimeError):
    """This rebuild lost its authority to publish."""


def remove_legacy_index_files(index_path: Path) -> None:
    """Delete the pre-generation index files once a generation is published."""
    for path in (Path(index_path), Path(f"{index_path}.idmap.json"), Path(f"{index_path}.meta.json"),
                 Path(f"{index_path}.rebuild_state.json")):
        path.unlink(missing_ok=True)
    shutil.rmtree(Path(f"{index_path}.rebuild"), ignore_errors=True)


class RebuildCoordinator:
    """Rebuild the vector index from SQLite in a background thread.

    1. Take rebuild authority in SQLite (operation ID, epoch, R0); later dirty rows stay replayable.
    2. Embed vector rows in ID-ordered pages into a private shadow index.
    3. Periodically write the shadow as a generation and commit it with the scan cursor.
    4. Replay dirty rows up to a fixed fence, then publish and swap under the owner boundary.
    Losing authority (stall, invalidation) stops publication and removes this rebuild's files.
    """

    BATCH_SIZE_DEFAULT = 128

    def __init__(
        self,
        *,
        storage: StorageProvider,
        embedding_provider: EmbeddingProvider,
        index_holder: VectorIndexHolder,
        index_path: Path,
        target_model_name: str,
        target_dimensions: int,
        target_schema_version: int,
        reason: str,
        batch_size: int = BATCH_SIZE_DEFAULT,
        progress_interval: float = PROGRESS_INTERVAL_SECONDS,
        stall_seconds: float = STALL_SECONDS,
        dirty_budget: int = DIRTY_BUDGET_ROWS,
        daily_write_budget: float = DAILY_WRITE_BUDGET_BYTES,
    ) -> None:
        self._storage = storage
        self._embedding_provider = embedding_provider
        self._index_holder = index_holder
        self._index_path = Path(index_path)
        self._dir = generation_dir(self._index_path)
        self._target_model_name = target_model_name
        self._target_dimensions = target_dimensions
        self._target_schema_version = target_schema_version
        self._reason = reason
        self._batch_size = batch_size
        self._progress_interval = progress_interval
        self._stall_seconds = stall_seconds
        self._dirty_budget = dirty_budget
        self._daily_write_budget = daily_write_budget
        self._stop_event = threading.Event()
        self._revoked = threading.Event()
        self._decision = threading.Lock()
        self._publishing = False
        self._revoke_pending = False
        self._thread: threading.Thread | None = None
        self._status: str | None = None
        self._op: str | None = None
        self._epoch = 0
        self._shadow: VectorIndex | None = None
        self._cursor: str | None = None
        self._progress_gen: str | None = None
        self._processed = 0
        self._total = 0
        self._started_at = ""
        self._last_progress = time.monotonic()

    # --- Public API ---

    def start(self) -> None:
        """Start rebuild in a background daemon thread."""
        self._thread = threading.Thread(target=self._run_safe, daemon=True, name="vector-rebuild")
        self._thread.start()

    def stop(self, timeout: float | None = 5.0) -> None:
        """Signal stop and wait for thread to finish; serialized with the final publication."""
        with self._decision:
            self._stop_event.set()
        if self._thread is not None and self._thread.ident is not None:
            self._thread.join(timeout=timeout)

    def run_sync(self) -> None:
        """Run rebuild synchronously (for tests and CLI)."""
        self._run_safe()

    def check_stall(self) -> bool:
        """Revoke a stalled rebuild or retry an earlier failed revoke.

        The local fence applies at once; a durable revoke that fails is retried
        on the next call instead of raising into the reconcile loop.
        """
        with self._decision:
            if self._op is None or self._publishing:
                return False
            if not self._revoked.is_set():
                if self._status != "in_progress" or not self._stall_expired():
                    return False
                logger.error("Vector rebuild stalled for over %.0fs; revoking its authority", self._stall_seconds)
                self._revoked.set()
                self._status = "failed"
                self._revoke_pending = True
        return self._release_failed_authority()

    def _release_failed_authority(self) -> bool:
        with self._decision:
            op = self._op
            if op is None or not self._revoke_pending:
                return False
            self._revoke_pending = False
        try:
            revoked = self._storage.vector_rebuild_revoke(op)
            progress = self._progress_gen
            if progress is not None and not revoked:
                state = self._storage.vector_state()
                if progress in (state["rebuild_gen"], state["gen"]):
                    return True
        except Exception:
            with self._decision:
                self._revoke_pending = True
            logger.error("Could not release vector rebuild authority; retrying next cycle", exc_info=True)
            return False
        remove_superseded_generation(self._dir, progress)
        self._progress_gen = None
        return True

    def status(self) -> dict | None:
        """Return current rebuild status for /status endpoint."""
        if self._status is None:
            return None
        return {
            "active": self._status == "in_progress",
            "status": self._status,
            "reason": self._reason,
            "progress_percent": round(self._processed / max(self._total, 1) * 100, 1),
            "entries_processed": self._processed,
            "entries_total": self._total,
            "started_at": self._started_at,
        }

    # --- Internal ---

    def _run_safe(self) -> None:
        try:
            if self._stop_event.is_set():
                self._status = "interrupted"
                return
            self._status = "in_progress"
            self._start_or_resume()
            self._rebuild_loop()
        except (_Revoked, VectorStateInvalidated) as exc:
            logger.error("Vector rebuild lost its authority: %s", exc)
            self._fail()
        except VectorPublicationPending:
            logger.warning("Vector rebuild publication unresolved; retaining its files", exc_info=True)
        except Exception:
            logger.error("Rebuild failed", exc_info=True)
            self._fail()

    def _fail(self) -> None:
        """Release authority and remove this rebuild's files; the next owner start may try again."""
        holder = self._index_holder
        with holder.mutation:
            if holder.shadow is self._shadow:
                holder.shadow = None
        with self._decision:
            self._status = "failed"
            self._publishing = False
            if not self._revoked.is_set():
                self._revoked.set()
                self._revoke_pending = True
        self._release_failed_authority()

    def _stall_expired(self) -> bool:
        return time.monotonic() - self._last_progress > self._stall_seconds

    def _admit_publication(self, *, allow_stop: bool = False) -> bool:
        with self._decision:
            if self._revoked.is_set() or self._stall_expired():
                self._revoked.set()
                self._revoke_pending = True
                return False
            if self._stop_event.is_set() and not allow_stop:
                return False
            self._publishing = True
            return True

    def _progress(self) -> None:
        with self._decision:
            self._last_progress = time.monotonic()

    def _check_authority(self) -> None:
        if self._revoked.is_set():
            raise _Revoked("revoked")

    def _start_or_resume(self) -> None:
        state = self._storage.vector_state()
        self._total = self._storage.count_index_entries_by_type(VECTOR_INDEX_TYPE)
        self._started_at = datetime.now(timezone.utc).isoformat()
        self._shadow = None
        r0 = state["rebuild_r0"]
        if state["rebuild_op"] and valid_vector_revision(r0, state["rev"]):
            self._op, self._epoch = state["rebuild_op"], state["epoch"]
            self._progress_gen = state["rebuild_gen"]
            meta = state["rebuild_meta"] or {}
            target = (self._target_model_name, self._target_dimensions, self._target_schema_version)
            if self._progress_gen and (
                meta.get("model_name"), meta.get("dimensions"), meta.get("embedding_schema_version")
            ) == target:
                try:
                    self._shadow = VectorIndex.load_generation(self._dir, self._progress_gen, meta)
                    self._cursor = state["rebuild_cursor"]
                except Exception as exc:  # Unusable progress: rescan from SQLite.
                    logger.warning("Rebuild progress rejected (%s); restarting the scan", exc)
            logger.info("Resuming vector rebuild (%s)", "from saved progress" if self._shadow else "from the start")
        else:
            if state["rebuild_op"]:
                logger.warning("Invalid saved rebuild revision %r; restarting the scan", r0)
            op = uuid.uuid4().hex
            self._epoch, r0 = self._storage.vector_rebuild_begin(op)
            self._op = op
            logger.info("Starting vector rebuild: %d entries, reason=%s", self._total, self._reason)
        if self._shadow is None:
            self._cursor = None
            self._shadow = VectorIndex(
                self._dir / "shadow", dimensions=self._target_dimensions,
                model_name=self._target_model_name, embedding_schema_version=self._target_schema_version,
            )
        self._shadow.reserve(self._total + self._total // 64)  # Room for writes during the scan, without copies.
        self._shadow.epoch, self._shadow.applied_rev = self._epoch, r0
        self._processed = self._shadow.entry_count()
        self._progress()
        self._inventory_raw_source_vectors()

    def _inventory_raw_source_vectors(self) -> int:
        """Backfill missing eligible raw-source vector rows from lexical pages."""
        after_id: str | None = None
        created = 0
        while True:
            if self._stop_event.is_set():
                return created
            optimized = getattr(self._storage, "list_raw_source_vector_backfill_page", None)
            if callable(optimized):
                batch = optimized(
                    lexical_text_view_name=SOURCE_ITEM_CONTENT_TEXT_VIEW,
                    vector_text_view_name=SOURCE_ITEM_VECTOR_TEXT_VIEW,
                    after_id=after_id, limit=self._batch_size,
                )
                if not isinstance(batch, list):
                    raise TypeError("Raw-source vector inventory page must be a list")
            else:
                batch = self._storage.list_index_entries_by_type_page(
                    "lexical", after_id=after_id, limit=self._batch_size,
                )
            if not batch:
                return created
            self._progress()
            for lexical_entry in batch:
                if self._stop_event.is_set():
                    return created
                if (
                    lexical_entry.target_kind != "source_item"
                    or lexical_entry.text_view_name != SOURCE_ITEM_CONTENT_TEXT_VIEW
                ):
                    continue
                try:
                    source_item = self._storage.get_source_item(lexical_entry.target_id)
                except KeyError:
                    continue
                if self._stop_event.is_set():
                    return created
                text = source_item_embedding_text(source_item)
                if text is None or self._storage.find_index_entry(
                    target_kind="source_item",
                    target_id=source_item.id,
                    index_type=VECTOR_INDEX_TYPE,
                    text_view_name=SOURCE_ITEM_VECTOR_TEXT_VIEW,
                ) is not None:
                    continue
                if self._stop_event.is_set():
                    return created
                entry = build_index_entry(
                    target_kind="source_item",
                    target_id=source_item.id,
                    index_type=VECTOR_INDEX_TYPE,
                    text_view=text,
                    text_view_name=SOURCE_ITEM_VECTOR_TEXT_VIEW,
                    provider_name=VECTOR_EMBEDDING_PROVIDER_NAME,
                    provider_version=VECTOR_EMBEDDING_PROVIDER_VERSION,
                )
                try:
                    self._storage.create_index_entry(entry)
                except IntegrityError:
                    logger.debug("Raw source vector backfill raced", exc_info=True)
                    continue
                created += 1
            after_id = batch[-1].id

    def _rebuild_loop(self) -> None:
        last_save = time.monotonic()
        while not self._stop_event.is_set():
            self._check_authority()
            if self._process_one_batch() == 0:
                self._finalize()
                return
            # Saves rewrite the whole shadow: space them by its size so a long rebuild stays in the
            # daily write budget. Stall detection follows batches (_last_progress), not saves.
            shadow_bytes = self._shadow.entry_count() * self._shadow.dimensions * 4
            spacing = max(self._progress_interval, write_spacing_seconds(shadow_bytes, self._daily_write_budget))
            if time.monotonic() - last_save >= spacing:
                self._save_progress()
                last_save = time.monotonic()
        # Stopped: keep authority and saved progress so the next owner start resumes.
        self._status = "interrupted"

    def _process_one_batch(self) -> int:
        batch = self._storage.list_index_entries_by_type_page(
            VECTOR_INDEX_TYPE, after_id=self._cursor, limit=self._batch_size,
        )
        if not batch:
            return 0
        texts, valid_entries = [], []
        for entry in batch:
            text = _recompute_embedding_text(self._storage, entry)
            if text is None:
                text = entry.text_view
            elif text != entry.text_view:
                self._storage.update_index_entry_text_view(entry.id, text)
            if text:
                texts.append(text)
                valid_entries.append(entry)
        if texts:
            vectors = embed_passages(self._embedding_provider, texts)
            for entry, vector in zip(valid_entries, vectors):
                self._shadow.add(entry.id, vector)
        self._cursor = batch[-1].id
        self._processed += len(batch)
        self._progress()
        logger.info("Rebuild progress: %d/%d entries (%.1f%%)", self._processed, self._total,
                    self._processed / max(self._total, 1) * 100)
        return len(batch)

    def _save_progress(self) -> None:
        """Commit the shadow generation and its cursor together."""
        cursor = self._cursor
        holder = self._index_holder

        def settled(gen: str | None) -> None:
            previous = None
            if gen is not None:
                previous, self._progress_gen = self._progress_gen, gen
            remove_superseded_generation(self._dir, previous)
            if self._status == "publication_pending" and not self._stop_event.is_set():
                self._fail()  # The scan exited when readback failed; no worker can resume it.
            elif self._status == "publication_pending":
                self._interrupt()
            else:
                with self._decision:
                    self._publishing = False

        def pending() -> None:
            with self._decision:
                self._status = "publication_pending"

        with holder.publication:
            if holder.pending is not None:
                if not self._stop_event.is_set():
                    raise _Revoked("another vector publication is unresolved")
                return
            gen = write_and_publish(
                holder, self._storage, self._dir, self._shadow, self._shadow.capture(),
                lambda gen, meta: self._storage.vector_rebuild_progress(
                    op=self._op, epoch=self._epoch, gen=gen, meta=meta, cursor=cursor,
                    admit=lambda: self._admit_publication(allow_stop=True),
                ),
                pointer="rebuild_gen", fence={"epoch": self._epoch, "rebuild_op": self._op, "rebuild_cursor": cursor},
                settle=settled, on_pending=pending,
            )
        if gen is None and (self._revoked.is_set() or not self._stop_event.is_set()):
            raise _Revoked("progress commit refused")

    def _finalize(self) -> None:
        """Catch up to a fixed fence, then publish and swap under the owner boundary."""
        if (self._storage.vector_dirty_exceeds(self._dirty_budget)
                and self._storage.vector_invalidate(self._dirty_budget)):
            raise _Revoked("dirty-row budget exceeded")
        shadow = self._shadow
        holder = self._index_holder
        with holder.mutation:
            holder.shadow = shadow  # Start mirroring before capturing the durable fence.
        state = self._storage.vector_state()
        fence, prev_live = state["rev"], state["gen"]
        replay_dirty(
            self._storage, self._embedding_provider, shadow, lock=holder.mutation,
            is_current=lambda: holder.shadow is shadow and not self._revoked.is_set() and not self._stop_event.is_set(),
            until_rev=fence,
            should_stop=lambda: self._stop_event.is_set() or self._revoked.is_set(), on_batch=self._progress,
        )
        self._check_authority()
        if self._stop_event.is_set():
            self._interrupt()
            return

        def settled(gen: str | None) -> None:
            if gen is None:
                if self._stop_event.is_set() and not self._revoked.is_set():
                    self._interrupt()
                elif self._status == "publication_pending":
                    self._fail()  # The worker has exited; resolution owns this transition.
                else:
                    with self._decision:
                        self._publishing = False
                return
            with holder.mutation:
                shadow.generation, shadow.covered_rev, shadow.committed_at = gen, fence, time.monotonic()
                holder.swap(shadow)
                holder.shadow = None
            with self._decision:
                self._op = None
                self._status = "completed"
                self._publishing = False
            old_progress, self._progress_gen = self._progress_gen, None
            for old in (prev_live, old_progress):
                if old != gen:
                    remove_superseded_generation(self._dir, old)
            try:
                remove_legacy_index_files(self._index_path)
            except OSError:
                logger.warning("Legacy vector index files not removed", exc_info=True)
            logger.info("Rebuild complete: published generation %s with %d entries", gen, shadow.entry_count())

        def pending() -> None:
            with self._decision:
                self._status = "publication_pending"

        with holder.publication:
            if holder.pending is not None:
                if not self._stop_event.is_set():
                    raise _Revoked("another vector publication is unresolved")
                self._interrupt()
                return
            with holder.mutation:
                shadow.applied_rev = fence  # A coalesced revision above the fence stays dirty.
                snapshot = shadow.capture()
            gen = write_and_publish(
                holder, self._storage, self._dir, shadow, snapshot,
                lambda gen, meta: self._storage.vector_publish(
                    epoch=self._epoch, prev_gen=None, gen=gen, rev=fence, meta=meta,
                    rebuild_op=self._op, admit=self._admit_publication,
                ),
                fence={"epoch": self._epoch, "gen_rev": fence, "rebuild_op": None},
                settle=settled, on_pending=pending,
            )
        if gen is None:
            if self._status != "interrupted":
                raise _Revoked("publication refused")

    def _interrupt(self) -> None:
        """Leave the last committed progress for the next owner."""
        with self._index_holder.mutation:
            if self._index_holder.shadow is self._shadow:
                self._index_holder.shadow = None
        with self._decision:
            self._status = "interrupted"
            self._publishing = False
