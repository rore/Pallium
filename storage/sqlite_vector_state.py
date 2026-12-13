"""SQLite state for the vector index: change revisions, dirty set and checkpoint pointer.

Triggers on vector index entries assign a monotonic revision and record the
changed entry ID in ``vector_dirty`` inside the writing transaction. The index
owner replays dirty IDs above its covered revision. One SQLite commit names a
written snapshot generation and trims the dirty rows it covers; ``epoch`` fences
that commit against invalidation, and ``rebuild_op`` gives one rebuild the right
to publish.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Callable

# Retained dirty rows are about 70 bytes each; past this the checkpoint is invalidated and rebuilt.
DIRTY_BUDGET_ROWS = 1_000_000

VECTOR_STATE_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS vector_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        rev INTEGER NOT NULL DEFAULT 0,
        epoch INTEGER NOT NULL DEFAULT 0,
        gen TEXT, gen_rev INTEGER, gen_meta TEXT,
        rebuild_op TEXT, rebuild_r0 INTEGER, rebuild_gen TEXT, rebuild_meta TEXT,
        rebuild_cursor TEXT, rebuild_at TEXT
    )""",
    "INSERT OR IGNORE INTO vector_state (id) VALUES (1)",
    "CREATE TABLE IF NOT EXISTS vector_dirty (entry_id TEXT PRIMARY KEY, rev INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_vector_dirty_rev ON vector_dirty (rev)",
    """CREATE TRIGGER IF NOT EXISTS trg_vector_dirty_insert AFTER INSERT ON index_entries
        WHEN NEW.index_type = 'vector'
        BEGIN
            UPDATE vector_state SET rev = rev + 1 WHERE id = 1;
            INSERT OR REPLACE INTO vector_dirty (entry_id, rev)
                VALUES (NEW.id, (SELECT rev FROM vector_state WHERE id = 1));
        END""",
    """CREATE TRIGGER IF NOT EXISTS trg_vector_dirty_delete AFTER DELETE ON index_entries
        WHEN OLD.index_type = 'vector'
        BEGIN
            UPDATE vector_state SET rev = rev + 1 WHERE id = 1;
            INSERT OR REPLACE INTO vector_dirty (entry_id, rev)
                VALUES (OLD.id, (SELECT rev FROM vector_state WHERE id = 1));
        END""",
)

VECTOR_DIRTY_BATCH_SQL = (
    "SELECT s.epoch, d.entry_id, d.rev, e.id, e.text_view FROM vector_state AS s "
    "LEFT JOIN (SELECT entry_id, rev FROM vector_dirty WHERE rev > ? ORDER BY rev LIMIT ?) AS d ON 1 "
    "LEFT JOIN index_entries AS e ON e.id = d.entry_id AND e.index_type = 'vector' "
    "WHERE s.id = 1 ORDER BY d.rev"
)

_REBUILD_CLEAR = ("rebuild_op = NULL, rebuild_r0 = NULL, rebuild_gen = NULL, rebuild_meta = NULL, "
                  "rebuild_cursor = NULL, rebuild_at = NULL")


class SQLiteVectorStateMixin:
    """Vector change-tracking and checkpoint state on the main database."""

    def _ensure_vector_state(self) -> None:
        with self._engine.connect() as connection:  # Read first: no writer lock on an existing store.
            present = {row[0] for row in connection.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE name IN "
                "('vector_state', 'vector_dirty', 'trg_vector_dirty_insert', 'trg_vector_dirty_delete')",
            )}
        if len(present) == 4:
            return
        with self._vector_txn() as connection:
            for statement in VECTOR_STATE_SCHEMA:
                connection.exec_driver_sql(statement)

    @contextmanager
    def _vector_txn(self, *, write: bool = True):
        # The legacy driver begins only before DML; an explicit BEGIN gives one snapshot or writer.
        with self._engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield connection
            except BaseException:
                connection.exec_driver_sql("ROLLBACK")
                raise
            connection.exec_driver_sql("COMMIT")

    def vector_state(self) -> dict:
        with self._engine.connect() as connection:  # One statement: one snapshot.
            row = connection.exec_driver_sql("SELECT * FROM vector_state WHERE id = 1").mappings().one()
        state = dict(row)
        for key in ("gen_meta", "rebuild_meta"):  # Damaged metadata reads as absent: callers rebuild or rescan.
            try:
                value = json.loads(state[key]) if state[key] else None
            except (TypeError, ValueError, RecursionError):
                value = None
            state[key] = value if isinstance(value, dict) else None
        return state

    def vector_dirty_after(self, after_rev: int, limit: int) -> tuple[int, list[tuple[str, int]], dict]:
        """Return the epoch, the next dirty rows and their current vector rows.

        One statement, so one read snapshot; an empty batch still returns the
        epoch, and an absent row (deleted) comes back with a NULL entry.
        """
        with self._engine.connect() as connection:
            result = connection.exec_driver_sql(VECTOR_DIRTY_BATCH_SQL, (after_rev, limit)).all()
        dirty = [(entry_id, rev) for _epoch, entry_id, rev, _present, _text in result if entry_id is not None]
        rows = {entry_id: text for _epoch, entry_id, _rev, present, text in result if present is not None}
        return result[0][0], dirty, rows

    def vector_present_ids(self, entry_ids: list[str]) -> set[str]:
        """Return the IDs that are current vector rows."""
        return set(self.vector_text_views(entry_ids))

    def vector_text_views(self, entry_ids: list[str]) -> dict[str, str]:
        """Return the current text for these vector rows, omitting deleted IDs."""
        with self._engine.connect() as connection:
            return self._vector_rows(connection, entry_ids)

    def _vector_rows(self, connection, entry_ids: list[str]) -> dict[str, str]:
        rows: dict[str, str] = {}
        for start in range(0, len(entry_ids), 500):
            chunk = entry_ids[start:start + 500]
            marks = ",".join("?" * len(chunk))
            rows.update(connection.exec_driver_sql(
                f"SELECT id, text_view FROM index_entries WHERE index_type = 'vector' AND id IN ({marks})",
                tuple(chunk),
            ).all())
        return rows

    def vector_record_provider(self, entry_ids: list[str], provider_name: str, provider_version: str) -> None:
        """Record the embedding provider on embedded rows in one write; deleted rows are skipped."""
        with self._vector_txn() as connection:
            for start in range(0, len(entry_ids), 500):
                chunk = entry_ids[start:start + 500]
                connection.exec_driver_sql(
                    f"UPDATE index_entries SET provider_name = ?, provider_version = ? "
                    f"WHERE id IN ({','.join('?' * len(chunk))})",
                    (provider_name, provider_version, *chunk),
                )

    def vector_publish(self, *, epoch: int, prev_gen: str | None, gen: str, rev: int, meta: dict,
                       rebuild_op: str | None = None, admit: Callable[[], bool] | None = None) -> bool:
        """Name a written generation as the checkpoint and trim the dirty rows it covers.

        Fails closed when the epoch moved, another checkpoint was published, or
        rebuild authority does not match: no rebuild may be active for a live
        checkpoint, and a rebuild must still own the authority it started with.
        """
        with self._vector_txn() as connection:
            if rebuild_op is None:
                result = connection.exec_driver_sql(
                    "UPDATE vector_state SET gen = ?, gen_rev = ?, gen_meta = ? "
                    "WHERE id = 1 AND epoch = ? AND gen IS ? AND rebuild_op IS NULL",
                    (gen, rev, json.dumps(meta), epoch, prev_gen),
                )
            else:
                if not self._vector_rebuild_admitted(connection, epoch, rebuild_op, admit):
                    return False
                result = connection.exec_driver_sql(
                    f"UPDATE vector_state SET gen = ?, gen_rev = ?, gen_meta = ?, {_REBUILD_CLEAR} "
                    "WHERE id = 1 AND epoch = ? AND rebuild_op = ?",
                    (gen, rev, json.dumps(meta), epoch, rebuild_op),
                )
            if result.rowcount != 1:
                return False
            connection.exec_driver_sql("DELETE FROM vector_dirty WHERE rev <= ?", (rev,))
        return True

    def vector_rebuild_begin(self, op: str) -> tuple[int, int]:
        """Give ``op`` rebuild authority and return (epoch, R0); dirty rows above R0 stay replayable."""
        with self._vector_txn() as connection:
            connection.exec_driver_sql(
                f"UPDATE vector_state SET {_REBUILD_CLEAR}, rebuild_op = ?, rebuild_r0 = rev, rebuild_at = ? "
                "WHERE id = 1", (op, _now()),
            )
            epoch, r0 = connection.exec_driver_sql(
                "SELECT epoch, rebuild_r0 FROM vector_state WHERE id = 1",
            ).one()
        return epoch, r0

    def vector_rebuild_progress(self, *, op: str, epoch: int, gen: str, meta: dict, cursor: str | None,
                                admit: Callable[[], bool] | None = None) -> bool:
        """Pair a written shadow generation with its scan cursor, if ``op`` still has authority."""
        with self._vector_txn() as connection:
            if not self._vector_rebuild_admitted(connection, epoch, op, admit):
                return False
            result = connection.exec_driver_sql(
                "UPDATE vector_state SET rebuild_gen = ?, rebuild_meta = ?, rebuild_cursor = ?, rebuild_at = ? "
                "WHERE id = 1 AND epoch = ? AND rebuild_op = ?",
                (gen, json.dumps(meta), cursor, _now(), epoch, op),
            )
            return result.rowcount == 1

    @staticmethod
    def _vector_rebuild_admitted(connection, epoch: int, op: str, admit: Callable[[], bool] | None) -> bool:
        """Let the owning process decide only after the SQLite writer and durable fence are held."""
        if admit is None:
            return True
        return connection.exec_driver_sql(
            "SELECT 1 FROM vector_state WHERE id = 1 AND epoch = ? AND rebuild_op = ?", (epoch, op),
        ).scalar_one_or_none() is not None and admit()

    def vector_rebuild_revoke(self, op: str) -> bool:
        with self._vector_txn() as connection:
            result = connection.exec_driver_sql(
                f"UPDATE vector_state SET {_REBUILD_CLEAR} WHERE id = 1 AND rebuild_op = ?", (op,),
            )
            return result.rowcount == 1

    def vector_dirty_exceeds(self, limit: int) -> bool:
        """Bounded probe: whether more than ``limit`` dirty rows are retained."""
        with self._vector_txn(write=False) as connection:
            return connection.exec_driver_sql(
                "SELECT COUNT(*) FROM (SELECT 1 FROM vector_dirty LIMIT ?)", (limit + 1,),
            ).scalar_one() > limit

    def vector_invalidate(self, over_limit: int | None = None) -> bool:
        """Revoke the checkpoint and rebuild authority, then drop replay evidence, in one commit.

        With ``over_limit``, only if more dirty rows than that remain under the
        same writer lock (a checkpoint may have trimmed them since the probe).
        """
        with self._vector_txn() as connection:
            if over_limit is not None and connection.exec_driver_sql(
                "SELECT COUNT(*) FROM (SELECT 1 FROM vector_dirty LIMIT ?)", (over_limit + 1,),
            ).scalar_one() <= over_limit:
                return False
            connection.exec_driver_sql(
                f"UPDATE vector_state SET epoch = epoch + 1, gen = NULL, gen_rev = NULL, gen_meta = NULL, "
                f"{_REBUILD_CLEAR} WHERE id = 1",
            )
            connection.exec_driver_sql("DELETE FROM vector_dirty")
        return True


def valid_vector_revision(revision: object, current_rev: int) -> bool:
    """A persisted watermark must be an integer within the same SQLite snapshot."""
    return type(revision) is int and 0 <= revision <= current_rev


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
