# Batch vector index saves

<!-- agent-workflow:start -->
**Outcome:** The service stops rewriting the whole vector index file after every processed item. Index changes are persisted at most once per save interval and on shutdown, and leaked save temp files are removed at startup, which cuts runtime disk writes by roughly an order of magnitude.
**Target:** `core/vector_embed.py` (`save_vector_index`, new `flush_vector_index`), `core/service.py` (`flush_vector_index`, `close`), `app/main.py` (reconcile loop), `storage/vector_index.py` (`sweep_stale_temp_files`), `app/dependencies.py` (index load).
**Scope:** `save_vector_index` marks the in-memory index dirty and saves only when the interval (30 min) has passed since the last save. The existing 2 s reconcile loop flushes when due and forces a final flush when it stops. `PalliumService.close` forces a flush. A failed save stays pending. At index load, exact `<index>[.idmap|.meta].<8 hex>.tmp` siblings older than 10 minutes are removed.
**Constraints:** SQLite stays the source of truth: no change to index entries, reconciliation or the save format. No new thread, timer or polling loop. No deletion beyond the exact save-temp pattern. No live change.
**Completion criteria:** Processing many items within an interval rewrites the index once; a forced flush persists pending changes and is a no-op when clean; a failed save is retried; the reconcile loop flushes when due and on stop; the startup sweep removes only old exact save-temp files; existing vector, reconcile and self-healing suites pass.
**Requirement baseline:**
{"source": "2026-12-09 owner report of runtime file I/O overhead on a host with per-file-access security scanning; owner assignment through the Pallium manager", "outcome": "The service stops rewriting the whole vector index file after every processed item. Index changes are persisted at most once per save interval and on shutdown, and leaked save temp files are removed at startup, which cuts runtime disk writes by roughly an order of magnitude.", "scope": "`save_vector_index` marks the in-memory index dirty and saves only when the interval (30 min) has passed since the last save. The existing 2 s reconcile loop flushes when due and forces a final flush when it stops. `PalliumService.close` forces a flush. A failed save stays pending. At index load, exact `<index>[.idmap|.meta].<8 hex>.tmp` siblings older than 10 minutes are removed.", "constraints": "SQLite stays the source of truth: no change to index entries, reconciliation or the save format. No new thread, timer or polling loop. No deletion beyond the exact save-temp pattern. No live change.", "completion_criteria": "Processing many items within an interval rewrites the index once; a forced flush persists pending changes and is a no-op when clean; a failed save is retried; the reconcile loop flushes when due and on stop; the startup sweep removes only old exact save-temp files; existing vector, reconcile and self-healing suites pass."}
**Relationships:**
{"schema_version": 1, "sources": null, "pull_requests": ["https://github.com/rore/Pallium/pull/475"]}
**Risk:** Elevated
**Complexity:** Simple
**Reason:** It changes when the derived vector index reaches disk; a crash can lose up to one interval of index changes, which reconciliation restores from SQLite.
**Discovery:** `core/processing.py` calls `save_vector_index()` after every processed item that adds a vector. `VectorIndex.save` writes the full index (about 60 MB on the installed host) plus its ID map to a fresh temp file and replaces the live file. The temp file is unlinked only on an exception, so a killed process leaks it. The service already runs a reconcile loop every 2 s that embeds SQLite vector entries missing from the index and removes index entries missing from SQLite.
**Material assumptions:** Reconciliation runs at startup and periodically, and it covers both directions (missing and stale entries). If it stops doing so, a crash could leave the index incomplete until a rebuild.
**Plan:** Dirty flag plus last-save time in `VectorEmbedder`, guarded by a lock. `save_vector_index` marks dirty and calls `flush_vector_index`. The flush saves only when due, or always when forced. The reconcile loop calls the flush after each cycle and forces one when stopped. Shutdown joins that thread before storage closes. `PalliumService.close` forces a flush. The startup sweep runs before the index loads.
**Verification plan:**
- Batching, forced flush, retry, loop flush and sweep → `tests/test_vector_batched_save.py`.
- Updated save-frequency contract → `tests/test_source_item_embedding.py`, `tests/test_w3_memory_writes_e2e.py`.
- Crash catch-up in both directions → existing `tests/test_vector_self_healing.py` (`test_reconcile_forward_embeds_missing_entries`, `test_reconcile_reverse_removes_stale_entries`).
- Existing vector suites stay green → `tests/test_vector_index.py`, `tests/test_vector_index_lifecycle.py`, `tests/test_vector_rebuild.py`, `tests/test_vector_startup.py`.
**Plan review:** Pending: Pallium manager technical review in the combined fix batch.
**Approvals:** —
**Exceptions:** —
**State:** Ready for review
<!-- agent-workflow:end -->

## Evidence

- Measured on the installed store, read-only, over the last 24 h: 376 source items. Per-item saves: about 23 GB/day of index rewrites. With saves at most once per interval, the number of rewrites is the number of intervals containing at least one item:
  - 5 min: 116 saves, about 7.1 GB/day;
  - 30 min: 45 saves, about 2.7 GB/day (chosen);
  - 60 min: 24 saves, about 1.5 GB/day.
- Crash bound: at most one interval of index changes is lost. At the measured rate that is about 8 items, which reconciliation re-embeds from SQLite at startup. A normal shutdown flushes.
- At measurement time the installed data directory held 17 leaked save temp files, about 276 MB in total. The sweep removes only that exact pattern, and only when older than 10 minutes.
- New tests: 5 passed. Vector suites: 175 passed, 1 skipped. Affected suites after the contract update: 91 passed. A full local run before the contract update showed only those 7 contract tests beyond the failures it shares with a branch without this change.
