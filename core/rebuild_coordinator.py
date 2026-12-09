"""Background vector index rebuild with checkpoint/resume and hot-swap."""
from __future__ import annotations

import json
import logging
import shutil
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from sqlalchemy.exc import IntegrityError

from core.indexing import (
    SOURCE_ITEM_CONTENT_TEXT_VIEW, SOURCE_ITEM_VECTOR_TEXT_VIEW,
    VECTOR_EMBEDDING_PROVIDER_NAME, VECTOR_EMBEDDING_PROVIDER_VERSION,
    VECTOR_INDEX_TYPE, build_index_entry, source_item_embedding_text,
)
from core.vector_index_holder import VectorIndexHolder
from core.vector_rebuild import _recompute_embedding_text
from providers.embedding.base import EmbeddingProvider
from storage.base import StorageProvider
from storage.vector_index import VectorIndex, _atomic_write_json, _replace_with_retry

logger = logging.getLogger(__name__)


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


@dataclass
class RebuildCheckpoint:
    status: str  # "in_progress" | "completed" | "failed"
    reason: str
    model_name: str
    dimensions: int
    embedding_schema_version: int
    temp_index_dir: str
    last_processed_entry_id: str | None
    entry_count_total: int
    entry_count_processed: int
    batch_size: int
    started_at: str = ""
    updated_at: str = ""

    def save(self, path: Path) -> None:
        self.updated_at = datetime.now(timezone.utc).isoformat()
        _atomic_write_json(path, asdict(self))

    @classmethod
    def load(cls, path: Path) -> RebuildCheckpoint | None:
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        # Only pass fields that exist in the dataclass
        valid_fields = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in valid_fields})


SHADOW_SAVE_INTERVAL = 1024


class RebuildCoordinator:
    """Background vector index rebuild with checkpoint/resume and hot-swap.

    Flow:
    1. Build shadow index at {index_path}.rebuild/ (sibling directory)
    2. Page through SQLite entries in batches (ID-ordered)
    3. After each batch: save checkpoint JSON. Save shadow binary every ~1024 entries.
    4. On completion: validate shadow, atomic file swap, holder.swap()
    5. On crash/restart: read checkpoint, resume from last_processed_entry_id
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
        shadow_save_interval: int = SHADOW_SAVE_INTERVAL,
        on_swap_callback: Callable[[], None] | None = None,
    ) -> None:
        self._storage = storage
        self._embedding_provider = embedding_provider
        self._index_holder = index_holder
        self._index_path = Path(index_path)
        self._target_model_name = target_model_name
        self._target_dimensions = target_dimensions
        self._target_schema_version = target_schema_version
        self._reason = reason
        self._batch_size = batch_size
        self._shadow_save_interval = shadow_save_interval
        self._on_swap_callback = on_swap_callback
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._checkpoint: RebuildCheckpoint | None = None
        self._terminal_status: str | None = None
        self._shadow_index: VectorIndex | None = None
        self._state_path = Path(f"{self._index_path}.rebuild_state.json")
        self._shadow_dir = Path(f"{self._index_path}.rebuild")

    # --- Public API ---

    def start(self) -> None:
        """Start rebuild in a background daemon thread."""
        self._thread = threading.Thread(
            target=self._run_safe, daemon=True, name="vector-rebuild",
        )
        self._thread.start()

    def stop(self, timeout: float | None = 5.0) -> None:
        """Signal stop and wait for thread to finish."""
        self._stop_event.set()
        if self._thread is not None and self._thread.ident is not None:
            self._thread.join(timeout=timeout)

    def run_sync(self) -> None:
        """Run rebuild synchronously (for tests and CLI)."""
        self._run_safe()

    def status(self) -> dict | None:
        """Return current rebuild status for /status endpoint."""
        if self._checkpoint is None:
            if self._terminal_status is None:
                return None
            return {
                "active": False,
                "status": self._terminal_status,
                "reason": self._reason,
                "progress_percent": 0.0,
                "entries_processed": 0,
                "entries_total": 0,
                "started_at": "",
            }
        return {
            "active": self._terminal_status is None and self._checkpoint.status == "in_progress",
            "status": self._terminal_status or self._checkpoint.status,
            "reason": self._reason,
            "progress_percent": round(
                self._checkpoint.entry_count_processed / max(self._checkpoint.entry_count_total, 1) * 100, 1
            ),
            "entries_processed": self._checkpoint.entry_count_processed,
            "entries_total": self._checkpoint.entry_count_total,
            "started_at": self._checkpoint.started_at,
        }

    @staticmethod
    def cleanup_orphaned_rebuild(index_path: Path) -> bool:
        """Remove orphaned rebuild artifacts (shadow dir without state file)."""
        shadow_dir = Path(f"{index_path}.rebuild")
        state_path = Path(f"{index_path}.rebuild_state.json")
        if shadow_dir.exists() and not state_path.exists():
            shutil.rmtree(shadow_dir, ignore_errors=True)
            logger.info("Cleaned orphaned rebuild dir: %s", shadow_dir)
            return True
        return False

    @staticmethod
    def has_pending_rebuild(index_path: Path) -> RebuildCheckpoint | None:
        """Check if there's a resumable rebuild from a prior crash."""
        state_path = Path(f"{index_path}.rebuild_state.json")
        return RebuildCheckpoint.load(state_path)

    # --- Internal ---

    def _run_safe(self) -> None:
        try:
            if self._stop_event.is_set():
                self._terminal_status = "interrupted"
                return
            self._start_or_resume()
            if self._stop_event.is_set():
                self._terminal_status = "interrupted"
                return
            self._rebuild_loop()
        except Exception:
            logger.error("Rebuild failed", exc_info=True)
            self._terminal_status = "failed"
            if self._checkpoint is not None:
                self._checkpoint.status = "failed"
                try:
                    self._checkpoint.save(self._state_path)
                except Exception:
                    logger.error("Could not persist failed rebuild checkpoint", exc_info=True)

    def _start_or_resume(self) -> None:
        """Initialize or resume from checkpoint."""
        existing = RebuildCheckpoint.load(self._state_path)
        if existing is not None and existing.status == "in_progress":
            logger.info(
                "Resuming rebuild from checkpoint: %d/%d entries processed",
                existing.entry_count_processed, existing.entry_count_total,
            )
            added = self._inventory_raw_source_vectors()
            if self._stop_event.is_set():
                return
            self._checkpoint = existing
            total = self._storage.count_index_entries_by_type(VECTOR_INDEX_TYPE)
            reset_needed = bool(added) or total != existing.entry_count_total
            if reset_needed:
                self._checkpoint.last_processed_entry_id = None
                self._checkpoint.entry_count_processed = 0
                self._checkpoint.entry_count_total = total
                self._create_shadow_index()
            shadow_index_path = self._shadow_dir / "index.usearch"
            if not reset_needed and shadow_index_path.exists() and Path(f"{shadow_index_path}.meta.json").exists():
                self._shadow_index = VectorIndex.load(shadow_index_path)
            elif not reset_needed:
                self._checkpoint.last_processed_entry_id = None
                self._checkpoint.entry_count_processed = 0
                self._create_shadow_index()
        else:
            self._inventory_raw_source_vectors()
            if self._stop_event.is_set():
                return
            total = self._storage.count_index_entries_by_type(VECTOR_INDEX_TYPE)
            self._checkpoint = RebuildCheckpoint(
                status="in_progress",
                reason=self._reason,
                model_name=self._target_model_name,
                dimensions=self._target_dimensions,
                embedding_schema_version=self._target_schema_version,
                temp_index_dir=str(self._shadow_dir),
                last_processed_entry_id=None,
                entry_count_total=total,
                entry_count_processed=0,
                batch_size=self._batch_size,
                started_at=datetime.now(timezone.utc).isoformat(),
            )
            self._create_shadow_index()
            self._checkpoint.save(self._state_path)
            logger.info("Starting rebuild: %d entries, reason=%s", total, self._reason)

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
    def _create_shadow_index(self) -> None:
        """Create a fresh shadow VectorIndex in the rebuild directory."""
        self._shadow_dir.mkdir(parents=True, exist_ok=True)
        shadow_index_path = self._shadow_dir / "index.usearch"
        self._shadow_index = VectorIndex(
            shadow_index_path,
            dimensions=self._target_dimensions,
            model_name=self._target_model_name,
            embedding_schema_version=self._target_schema_version,
        )

    def _rebuild_loop(self) -> None:
        """Process batches until done or stopped."""
        while not self._stop_event.is_set():
            processed = self._process_one_batch()
            if processed == 0:
                self._finalize()
                return
            if self._stop_event.wait(0.01):
                logger.info("Rebuild stopped by signal at %d entries", self._checkpoint.entry_count_processed)
                self._terminal_status = "interrupted"
                return
        if self._stop_event.is_set() and self._checkpoint.status == "in_progress":
            self._terminal_status = "interrupted"

    def _process_one_batch(self) -> int:
        """Process one batch of entries. Returns count processed (0 = done)."""
        batch = self._storage.list_index_entries_by_type_page(
            "vector",
            after_id=self._checkpoint.last_processed_entry_id,
            limit=self._batch_size,
        )
        if not batch:
            return 0

        texts = []
        valid_entries = []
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
            vectors = self._embedding_provider.embed(texts, mode="passage")
            for entry, vector in zip(valid_entries, vectors):
                self._shadow_index.add(entry.id, vector)

        self._checkpoint.last_processed_entry_id = batch[-1].id
        self._checkpoint.entry_count_processed += len(batch)
        self._checkpoint.save(self._state_path)

        if self._checkpoint.entry_count_processed % self._shadow_save_interval < self._batch_size:
            self._shadow_index.save()

        logger.info(
            "Rebuild progress: %d/%d entries (%.1f%%)",
            self._checkpoint.entry_count_processed,
            self._checkpoint.entry_count_total,
            self._checkpoint.entry_count_processed / max(self._checkpoint.entry_count_total, 1) * 100,
        )
        return len(batch)

    def _finalize(self) -> None:
        """Validate shadow index and perform atomic swap."""
        self._shadow_index.save()

        shadow_index_path = self._shadow_dir / "index.usearch"
        try:
            validated = VectorIndex.load(shadow_index_path)
        except Exception as exc:
            logger.error("Shadow index validation failed: %s. Rebuild marked failed.", exc)
            self._checkpoint.status = "failed"
            self._checkpoint.save(self._state_path)
            return

        if validated.entry_count() == 0 and self._checkpoint.entry_count_total > 0:
            logger.error(
                "Shadow index is empty but expected %d entries. Rebuild marked failed.",
                self._checkpoint.entry_count_total,
            )
            self._checkpoint.status = "failed"
            self._checkpoint.save(self._state_path)
            return

        with self._index_holder.publish_lock:  # No live-index save may land between these.
            try:
                self._atomic_swap_files(shadow_index_path)
                new_index = VectorIndex.load(self._index_path)
                old_index = self._index_holder.swap(new_index)
            except BaseException:
                # The live files may already be the new index while the holder is not:
                # no save may overwrite them. A restart reloads and reconciles them.
                self._index_holder.publication_uncertain = True
                raise

        if self._on_swap_callback is not None:
            self._on_swap_callback()

        shutil.rmtree(self._shadow_dir, ignore_errors=True)
        self._state_path.unlink(missing_ok=True)
        self._checkpoint.status = "completed"

        logger.info(
            "Rebuild complete: swapped live index (%d entries). Old had %d entries.",
            new_index.entry_count(),
            old_index.entry_count() if old_index else 0,
        )

    def _atomic_swap_files(self, shadow_index_path: Path) -> None:
        """Move shadow index files to the live path."""
        live = self._index_path
        shadow_dir = shadow_index_path.parent
        suffixes = ["", ".meta.json", ".idmap.json"]

        # Backup live files to .old
        for suffix in suffixes:
            src = Path(f"{live}{suffix}") if suffix else live
            dst = Path(f"{live}{suffix}.old")
            if src.exists():
                _replace_with_retry(str(src), str(dst))

        # Move shadow files to live
        for suffix in suffixes:
            src = shadow_dir / (f"index.usearch{suffix}" if suffix else "index.usearch")
            dst = Path(f"{live}{suffix}") if suffix else live
            if src.exists():
                _replace_with_retry(str(src), str(dst))

        # Remove .old backups
        for suffix in suffixes:
            old_path = Path(f"{live}{suffix}.old")
            old_path.unlink(missing_ok=True)
