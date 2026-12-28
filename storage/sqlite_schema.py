from __future__ import annotations

import errno
import json
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Column, DateTime, Float, Integer, MetaData, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Session, declarative_base
from sqlalchemy.schema import CreateTable

from core.work_ref import work_refs_from_metadata


Base = declarative_base()

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None


class SourceItemRecord(Base):
    __tablename__ = "source_items"

    id = Column(String, primary_key=True)
    source_type = Column(String, nullable=False)
    source_id = Column(String, nullable=False)
    content_type = Column(String, nullable=False)
    content = Column(Text, nullable=False)
    metadata_json = Column(Text, nullable=True)
    occurred_at = Column(DateTime(timezone=True), nullable=True)
    actor_ref = Column(String, nullable=True)
    role = Column(String, nullable=True)
    container_ref = Column(String, nullable=True)
    thread_ref = Column(String, nullable=True)
    source_ref = Column(String, nullable=True)
    artifact_kind = Column(String, nullable=True)
    visibility = Column(String, nullable=True, default="private")
    agent_ref = Column(String, nullable=True)
    use_case = Column(String, nullable=True)
    processing_status = Column(String, nullable=False, default="pending")
    processing_attempts = Column(Integer, nullable=False, default=0)
    processing_claimed_by = Column(String, nullable=True)
    processing_claimed_at = Column(DateTime(timezone=True), nullable=True)
    processing_lease_expires_at = Column(DateTime(timezone=True), nullable=True)
    processing_completed_at = Column(DateTime(timezone=True), nullable=True)
    processing_error = Column(Text, nullable=True)
    processing_next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    thread_position = Column(Integer, nullable=True)
    # User-requested raw-turn forgetting (soft + auditable). NULL forgotten_at
    # = not forgotten. Left NULL on create; set only by service.forget_source.
    forgotten_at = Column(DateTime(timezone=True), nullable=True)
    forgotten_by = Column(String, nullable=True)
    forgotten_reason = Column(Text, nullable=True)
    source_turn_id = Column(String, nullable=True)
    relay_name = Column(String, nullable=True)
    # Keep raw SQL writers that predate role attribution compatible.
    relay_attribution_state = Column(
        String, nullable=False, default="unknown", server_default="unknown"
    )
    created_at = Column(DateTime(timezone=True), nullable=False)


class SourceItemWorkRefRecord(Base):
    __tablename__ = "source_item_work_refs"

    source_item_id = Column(String, primary_key=True)
    work_ref = Column(String, primary_key=True)


class MemoryObjectRecord(Base):
    __tablename__ = "memory_objects"

    id = Column(String, primary_key=True)
    type = Column(String, nullable=False)
    schema_id = Column(String, nullable=False)
    schema_version = Column(String, nullable=False)
    payload_json = Column(Text, nullable=False)
    envelope_json = Column(Text, nullable=True)
    lifecycle = Column(String, nullable=False, default="active")
    visibility = Column(String, nullable=True, default="private")
    container_ref = Column(String, nullable=True)
    actor_ref = Column(String, nullable=True)
    freshness_at = Column(DateTime(timezone=True), nullable=True)
    subject = Column(String, nullable=True)
    # W3 explicit memory-write columns (see docs/specs/2026-07-01-milestone-shaped-memory-contract.md §W3).
    # `origin` distinguishes agent-explicit writes from automatic extraction and
    # from user-requested notes. Defaults to 'agent_inferred' so all pre-W3 rows
    # are tagged correctly by the migration, and so fresh-DB rows inserted
    # without an explicit origin also classify correctly. Server-side default
    # matches the ALTER TABLE ADD COLUMN default in _MEMORY_OBJECT_MIGRATIONS.
    origin = Column(String, nullable=True, server_default="agent_inferred")
    origin_session_id = Column(String, nullable=True)
    origin_agent_id = Column(String, nullable=True)
    # `correction_reason` is written when a memory is corrected, superseded, or
    # forgotten via the explicit tools. Provides audit context.
    correction_reason = Column(Text, nullable=True)
    # Explicit supersession chain — populated by pallium_supersede / pallium_correct.
    # If set, this memory has been superseded by the referenced memory_object id.
    # Lifecycle-column supersession already exists; this column adds the pointer
    # so the chain is walkable without a Relation lookup. Both paths coexist.
    superseded_by_id = Column(String, nullable=True)
    # Soft-delete tombstone. `is_soft_deleted=1` hides the row from default
    # retrieval; audit / retrospective queries can opt in. Server-side default
    # of 0 matches the ALTER TABLE default so fresh-DB rows are visible by default.
    is_soft_deleted = Column(Integer, nullable=False, default=0, server_default="0")
    soft_deleted_at = Column(DateTime(timezone=True), nullable=True)
    soft_delete_reason = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)


class RelationRecord(Base):
    __tablename__ = "relations"

    id = Column(String, primary_key=True)
    from_kind = Column(String, nullable=False)
    from_id = Column(String, nullable=False)
    relation_type = Column(String, nullable=False)
    to_kind = Column(String, nullable=False)
    to_id = Column(String, nullable=False)


class IndexEntryRecord(Base):
    __tablename__ = "index_entries"

    id = Column(String, primary_key=True)
    target_kind = Column(String, nullable=False)
    target_id = Column(String, nullable=False)
    index_type = Column(String, nullable=False)
    text_view = Column(Text, nullable=False)
    text_view_name = Column(String, nullable=True)
    provider_name = Column(String, nullable=True)
    provider_version = Column(String, nullable=True)


class ThreadProcessingLeaseRecord(Base):
    __tablename__ = "thread_processing_leases"

    scope_key = Column(String, primary_key=True)
    use_case = Column(String, nullable=False)
    container_ref = Column(String, nullable=False)
    thread_ref = Column(String, nullable=True)
    visibility = Column(String, nullable=True, default="private")
    requested_at = Column(DateTime(timezone=True), nullable=True)
    processing_claimed_by = Column(String, nullable=True)
    processing_claimed_at = Column(DateTime(timezone=True), nullable=True)
    processing_lease_expires_at = Column(DateTime(timezone=True), nullable=True)
    processing_completed_at = Column(DateTime(timezone=True), nullable=True)
    collection_watermark_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)


class PackageProcessingStatusRecord(Base):
    __tablename__ = "package_processing_status"

    id = Column(Integer, primary_key=True, autoincrement=True)
    source_item_id = Column(String, nullable=False)
    package_name = Column(String, nullable=False)
    status = Column(String, nullable=False, default="pending")
    attempts = Column(Integer, nullable=False, default=0)
    error = Column(Text, nullable=True)
    claimed_by = Column(String, nullable=True)
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    lease_expires_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    source_item_created_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("source_item_id", "package_name", name="uq_package_processing_source_package"),
    )


class MaintenanceStateRecord(Base):
    __tablename__ = "maintenance_state"

    key = Column(String, primary_key=True)
    claimed_by = Column(String, nullable=True)
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    lease_expires_at = Column(DateTime(timezone=True), nullable=True)
    last_run_started_at = Column(DateTime(timezone=True), nullable=True)
    last_run_completed_at = Column(DateTime(timezone=True), nullable=True)
    last_run_stats_json = Column(Text, nullable=True)
    source_scan_cursor_created_at = Column(DateTime(timezone=True), nullable=True)
    source_scan_cursor_id = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)


class QueryAuditLogRecord(Base):
    __tablename__ = "query_audit_log"

    id = Column(String, primary_key=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    source_item_id = Column(String, nullable=False)
    source_id = Column(String, nullable=False)
    thread_ref = Column(String, nullable=True)
    container_ref = Column(String, nullable=True)
    actor_ref = Column(String, nullable=True)
    visibility = Column(String, nullable=True)
    query_text = Column(Text, nullable=False)
    should_inject = Column(Integer, nullable=False, default=0)
    decision_reason = Column(String, nullable=False)
    injected_blocks_json = Column(Text, nullable=False, default="[]")
    candidate_scores_json = Column(Text, nullable=True)
    injection_method = Column(String, nullable=True)
    query_workstream_id = Column(String, nullable=True)
    # Phase 4 (2026-06-27): opaque label identifying which deterministic
    # trigger fired this query. Validated server-side as an enum-like
    # token; values include "session_start_orientation",
    # "session_start_checkpoint", "post_tool_failure",
    # "retry_threshold", "user_explicit", "pre_compact", or NULL for
    # legacy / proactive queries. See
    # docs/specs/2026-06-27-injection-policy-abstention.md.
    trigger_origin = Column(String, nullable=True)


class MemoryObjectShadowRecord(Base):
    """W5 PR 1 — shadow-extractor output.

    Mirrors the live memory_objects shape closely enough for the
    comparison eval to join easily, but is NOT foreign-keyed to it.
    Shadow rows must survive live-row supersession/soft-delete, and
    the shadow extractor may produce memories that never get a live
    counterpart (that is the whole point of the shadow).

    Correlation to live rows happens at eval time via source_item_id.
    """

    __tablename__ = "memory_objects_shadow"

    id = Column(String, primary_key=True)
    source_item_id = Column(String, nullable=False)
    package_name = Column(String, nullable=False)
    # Groups all rows produced by one LLM call (one source item → one run).
    shadow_run_id = Column(String, nullable=False)
    shadow_run_at = Column(DateTime(timezone=True), nullable=False)
    prompt_version = Column(String, nullable=False)
    provider_name = Column(String, nullable=False)
    provider_kind = Column(String, nullable=False)
    model = Column(String, nullable=False)

    # Mirrored memory-object shape
    type = Column(String, nullable=False)
    schema_id = Column(String, nullable=False)
    schema_version = Column(String, nullable=False)
    payload_json = Column(Text, nullable=False)
    subject = Column(String, nullable=True)
    container_ref = Column(String, nullable=True)
    actor_ref = Column(String, nullable=True)
    visibility = Column(String, nullable=True, default="private")

    # Shadow-specific
    live_counterpart_ids_json = Column(Text, nullable=True)
    llm_call_metadata_json = Column(Text, nullable=True)
    # "ok" | "schema_failure" | "llm_error"
    parse_status = Column(String, nullable=False, default="ok")
    parse_error = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), nullable=False)


class SubtaskSelectorShadowRecord(Base):
    """Shadow-only sub-task selector experiment (REPORT6 validation).

    One row per qualifying query: work_resumption==strongly_eligible with
    >=2 cross-session candidates. Records the frozen B and C selector
    decisions (pick/NONE), the candidate set they saw, and per-selector
    LLM cost/latency telemetry. This table is WRITE-ONLY from the shadow
    path and is never read by the injection pipeline — deleting the table
    and the runner reverts behaviour with zero live impact.

    Not foreign-keyed to query_audit_log: the shadow write happens inside
    QueryExecutor.query (before the audit row is written by the API layer),
    and audit logging may be disabled independently. Correlation to
    subsequent session behaviour happens at eval time via
    (thread_ref, container_ref, created_at) joined to source_items — the
    same reconstruction REPORT6 used.
    """

    __tablename__ = "subtask_selector_shadow"

    id = Column(String, primary_key=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    # Frozen prompt/version tag so a later prompt change is distinguishable.
    prompt_version = Column(String, nullable=False)
    provider_name = Column(String, nullable=True)
    model = Column(String, nullable=True)

    # Query context (reconstructs query/thread + joins subsequent turns).
    trigger_origin = Column(String, nullable=True)
    query_text = Column(Text, nullable=False)
    container_ref = Column(String, nullable=True)
    thread_ref = Column(String, nullable=True)
    actor_ref = Column(String, nullable=True)
    visibility = Column(String, nullable=True)
    work_resumption_state = Column(String, nullable=True)

    # Candidate set the selectors saw (ordered by routing_rank), with per-
    # candidate id/type/support/scores/cross_session/text/source_task.
    candidate_count = Column(Integer, nullable=False, default=0)
    cross_session_candidate_count = Column(Integer, nullable=False, default=0)
    candidate_set_json = Column(Text, nullable=False, default="[]")

    # Denormalized picks for cheap counting of "actual selector picks".
    # NULL = selector errored; "NONE" = deliberate abstention; else a mid.
    selector_b_pick = Column(String, nullable=True)
    selector_c_pick = Column(String, nullable=True)

    # Full per-selector detail: pick, reason, parse_status, error, latency_ms,
    # model, provider, est_prompt_tokens, est_completion_tokens, est_cost_usd.
    selectors_json = Column(Text, nullable=False, default="{}")

    # Denormalized cost/latency rollups (both selector calls combined).
    total_est_cost_usd = Column(Float, nullable=True)
    total_latency_ms = Column(Float, nullable=True)


class HistoricalLookupReuseEventRecord(Base):
    """Historical-lookup reuse funnel event (write-only telemetry).

    One row per source-only history lookup (``event_type="lookup"``) or per
    source-context expansion (``event_type="expansion"``). Persisted
    UNCONDITIONALLY — NOT gated on ``observability.query_audit_log`` — so the
    Phase-1 reuse KPI is measurable on a fresh install.

    WRITE-ONLY: never mutated in place and never read by the injection
    pipeline. Rung labels live in the separate append-only
    ``historical_lookup_reuse_label`` table, so a double-rated subsample can
    yield Cohen's kappa without mutating this row. A lookup may carry the exact
    user source item that initiated it in ``request_source_item_id``; legacy
    and uninstrumented rows remain NULL and are rejected by direct-link evals
    instead of being paired by timestamp.

    Not foreign-keyed to query_audit_log: the write happens inside the query /
    source-context path (before any API-layer audit row) and audit logging may
    be disabled independently. ``exposed_json`` holds the POST-redaction /
    post-gate exposed source ids (``[{source_item_id, raw_rank, score}]``);
    forbidden/forgotten ids never reach it because the hooks read the
    already-filtered results.
    """

    __tablename__ = "historical_lookup_reuse_event"

    id = Column(String, primary_key=True)  # == lookup_event_id
    created_at = Column(DateTime(timezone=True), nullable=False)
    # "lookup" (source-only search) | "expansion" (source-context expand).
    event_type = Column(String, nullable=False)
    session_id = Column(String, nullable=True)  # == thread_ref
    container_ref = Column(String, nullable=True)
    actor_ref = Column(String, nullable=True)
    trigger_origin = Column(String, nullable=True)
    # For expansions: the lookup_event_id of the lookup that produced the
    # expanded id. NULL for lookups.
    parent_lookup_id = Column(String, nullable=True)
    # Post-redaction / post-gate exposed source ids (stable internal
    # source_item_id, joins to source_items.id):
    # [{"source_item_id", "raw_rank", "score"}].
    exposed_json = Column(Text, nullable=False, default="[]")
    visibility = Column(String, nullable=True, default="private")
    # Attribution: session_id is the ACTIVE (requesting) session. For an
    # expansion, source_session_ref records the historical anchor's session so
    # activity in the requesting session is never mislabeled as the source's.
    # NULL for lookups (a lookup exposes many sources, no single source session).
    source_session_ref = Column(String, nullable=True)
    # Redacted search phrase for a "lookup" event (the always-on population for
    # the RAW/DERIVED/HYBRID evaluator, which otherwise reads the off-by-default
    # query_audit_log). Passed through redact_sensitive at write time — the same
    # scrubbing every stored turn gets. NULL for expansions and legacy rows.
    query_text = Column(Text, nullable=True)
    # Exact user request that initiated this lookup. NULL for expansions,
    # legacy rows, and callers that do not provide direct linkage.
    request_source_item_id = Column(String, nullable=True)


class HistoricalLookupReuseLabelRecord(Base):
    """Per-rater rung label for a historical-lookup reuse event (append-only).

    Kept separate from the event row so multiple raters (``rater_seed``) can
    label the same ``lookup_event_id`` — enabling Cohen's kappa on a
    double-rated subsample. The PR-b judge harness writes these rows; the
    loader computes a consensus rung per event. Never mutated in place — a
    re-label is a new row. No FK — labels are matched by value and survive
    event-table churn.
    """

    __tablename__ = "historical_lookup_reuse_label"

    id = Column(String, primary_key=True)
    lookup_event_id = Column(String, nullable=False)
    rater_seed = Column(String, nullable=False)
    # "incorporation" | "influence" | "downstream" | NULL (no genuine reuse).
    rung = Column(String, nullable=True)
    rationale = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)


class HistoryDiagnosticRecord(Base):
    __tablename__ = "history_diagnostic"
    __table_args__ = (UniqueConstraint("container_ref", "active_session_ref", "visibility", "idempotency_key", name="uq_history_diagnostic_request"),)

    id = Column(String, primary_key=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    container_ref = Column(String, nullable=False)
    active_session_ref = Column(String, nullable=False)
    visibility = Column(String, nullable=False)
    idempotency_key = Column(String, nullable=False)
    request_fingerprint = Column(String, nullable=False)
    saved_filters_json = Column(Text, nullable=False)
    schema_version = Column(Integer, nullable=False)
    snapshot_json = Column(Text, nullable=False)

class MemoryFlagRecord(Base):
    __tablename__ = "memory_flags"

    id = Column(String, primary_key=True)
    memory_object_id = Column(String, nullable=False)
    reason = Column(Text, nullable=False)
    source_ref = Column(String, nullable=False)
    flagged_at = Column(DateTime(timezone=True), nullable=False)


class MemoryFeedbackRecord(Base):
    __tablename__ = "memory_feedback"

    id = Column(String, primary_key=True)
    memory_object_id = Column(String, nullable=False)  # no FK — survives deletion
    rating = Column(String, nullable=False)             # "relevant" | "not_relevant"
    reason = Column(Text, nullable=True)
    query_context = Column(Text, nullable=True)
    query_audit_log_id = Column(String, nullable=True)  # join to audit log for context
    rater_ref = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    memory_type = Column(String, nullable=True)
    memory_text = Column(Text, nullable=True)
    thread_ref = Column(String, nullable=True)
    container_ref = Column(String, nullable=True)


# Phase 5 (2026-06-27): per-injected-block usage telemetry.
# Distinct from memory_feedback — feedback is a *human rating* of whether
# a memory was on-topic; usage_audit is *did the agent actually use the
# memory in its next response* (an integration-side heuristic match).
# See docs/specs/2026-06-27-injection-policy-abstention.md.
class MemoryUsageAuditRecord(Base):
    __tablename__ = "memory_usage_audit"

    id = Column(String, primary_key=True)
    query_audit_log_id = Column(String, nullable=False)
    memory_object_id = Column(String, nullable=False)
    memory_type = Column(String, nullable=True)       # denorm for per-type rollups
    container_ref = Column(String, nullable=True)     # denorm
    thread_ref = Column(String, nullable=True)        # denorm
    # Denorm of query_audit_log.trigger_origin so the Phase 6 metric
    # "proactive-only useful-injection rate" can filter cheaply.
    trigger_origin = Column(String, nullable=True)
    # NULL = not yet populated; 0/1 once the populator hook resolves it.
    referenced_in_next_turn = Column(Integer, nullable=True)
    reference_kind = Column(String, nullable=True)    # id_quote | verbatim_snippet | entity_match | NULL
    observation_window_turns = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    populated_at = Column(DateTime(timezone=True), nullable=True)


class MetricRecord(Base):
    __tablename__ = "metrics"

    id = Column(String, primary_key=True)
    timestamp = Column(DateTime(timezone=True), nullable=False)
    category = Column(String, nullable=False)
    event_type = Column(String, nullable=False)
    container_ref = Column(String, nullable=True)
    thread_ref = Column(String, nullable=True)
    actor_ref = Column(String, nullable=True)
    value = Column(Float, nullable=True)
    payload_json = Column(Text, nullable=True)


class WorkstreamRecord(Base):
    """Workstream registry — see docs/designs/014-workstream-consolidation-rekey.md."""

    __tablename__ = "workstreams"

    id = Column(String, primary_key=True)
    container_ref = Column(String, nullable=False)
    visibility = Column(String, nullable=False)
    kind = Column(String, nullable=False)
    signature_blob = Column(Text, nullable=False)
    opened_at = Column(DateTime(timezone=True), nullable=False)
    last_touched_at = Column(DateTime(timezone=True), nullable=False)
    closed_at = Column(DateTime(timezone=True), nullable=True)
    closed_reason = Column(String, nullable=True)
    canonical_id = Column(String, nullable=True)
    created_by = Column(String, nullable=False, default="thread_rebuild")


class MemoryWorkstreamRecord(Base):
    __tablename__ = "memory_workstreams"

    memory_object_id = Column(String, primary_key=True)
    workstream_id = Column(String, primary_key=True)
    assigned_at = Column(DateTime(timezone=True), nullable=False)


class SourceItemWorkstreamRecord(Base):
    __tablename__ = "source_item_workstreams"

    source_item_id = Column(String, primary_key=True)
    workstream_id = Column(String, primary_key=True)
    watermark = Column(String, primary_key=True)
    assigned_at = Column(DateTime(timezone=True), nullable=False)
    # Cascade stage that produced this assignment (work_refs / file_path /
    # symbol / title / anchor / recency / open_new / self_ref_attach /
    # unknown). Nullable for legacy rows written before this column landed.
    # Diagnostic-only; nothing reads it for behavior decisions.
    stage = Column(String, nullable=True)


class OperationalFactPromotionLogRecord(Base):
    """PR 4 of operational_fact redesign — audit trail for
    ``lifecycle`` transitions of ``operational_fact`` memory objects.

    Every promotion event (``candidate -> active``) writes exactly one
    row per memory that was flipped. Rows are strictly append-only and
    are not read by retrieval / ranking / injection paths. Intended
    consumers are post-hoc debugging, live-DB audits, and metrics.
    """

    __tablename__ = "operational_fact_promotion_log"

    id = Column(String, primary_key=True)
    memory_object_id = Column(String, nullable=False)
    from_lifecycle = Column(String, nullable=False)
    to_lifecycle = Column(String, nullable=False)
    reason = Column(String, nullable=False)
    distinct_threads_count = Column(Integer, nullable=False, default=0)
    promoted_at = Column(DateTime(timezone=True), nullable=False)


class RelayCodexWakeStateRecord(Base):
    __tablename__ = "relay_codex_wake_state"

    id = Column(Integer, primary_key=True)
    generation = Column(Integer, nullable=False)


class RelayOpenCodeWakeRecord(Base):
    """One native scheduling fence per endpoint; Relay retains delivery state."""

    __tablename__ = "relay_opencode_wakes"

    endpoint_id = Column(String, primary_key=True)
    scope_generation = Column(Integer, nullable=False)
    native_location = Column(String, nullable=False)
    owner_id = Column(String, nullable=True)
    owner_expires_at = Column(DateTime(timezone=True), nullable=False)
    generation = Column(Integer, nullable=False, default=0)
    delivery_id = Column(String, nullable=True)
    admitted = Column(Integer, nullable=False, default=0)
    terminal = Column(Integer, nullable=False, default=0)
    claim_attempts = Column(Integer, nullable=True)
    payload_chars = Column(Integer, nullable=True)
    failures = Column(Integer, nullable=False, default=0)
    retry_not_before = Column(DateTime(timezone=True), nullable=True)
    # Submit authority for the current flight: 0 not granted, 1 granted once. NULL is a flight
    # from before this column (unknown), which keeps the old submit behavior and is never skipped.
    issued = Column(Integer, nullable=True)


class RelayCodexWakeReservationRecord(Base):
    __tablename__ = "relay_codex_wake_reservations"

    recipient_endpoint_id = Column(String, primary_key=True)
    delivery_id = Column(String, nullable=False, unique=True)
    session_ref = Column(String, nullable=False)
    container_ref = Column(String, nullable=False)
    generation = Column(Integer, nullable=False)
    outcome = Column(String, nullable=False)
    correlated_claim_attempts = Column(Integer, nullable=True)
    retry_not_before = Column(Float, nullable=True)


class RelayCodexTrialRecord(Base):
    __tablename__ = "relay_codex_trial"

    recipient_endpoint_id = Column(String, primary_key=True)
    trial_id = Column(String, nullable=False, unique=True)
    session_ref = Column(String, nullable=False)
    container_ref = Column(String, nullable=False)
    scope_generation = Column(Integer, nullable=False)
    delivery_id = Column(String, nullable=True, unique=True)
    spent = Column(Integer, nullable=False, default=0)


class RelaySessionRecord(Base):
    __tablename__ = "relay_sessions"

    id = Column(String, primary_key=True)
    runtime = Column(String, nullable=False)
    session_ref = Column(String, nullable=False)
    container_ref = Column(String, nullable=False)
    title = Column(String, nullable=True)
    alias = Column(String, nullable=True)
    state = Column(String, nullable=False, default="active")
    first_seen_at = Column(DateTime(timezone=True), nullable=False)
    last_seen_at = Column(DateTime(timezone=True), nullable=False)
    closed_at = Column(DateTime(timezone=True), nullable=True)
    trial_enrolled = Column(Integer, nullable=False, default=0)
    # The host profile this session belongs to. With a value the session is found by who it is,
    # not by project. NULL: found by project, as before. Uniqueness: idx_relay_sessions_(un)bound.
    session_namespace = Column(String, nullable=True)

    __table_args__ = (
        UniqueConstraint("alias", name="uq_relay_session_alias"),
    )


class RelaySessionWorkRefRecord(Base):
    __tablename__ = "relay_session_work_refs"

    endpoint_id = Column(String, primary_key=True)
    work_ref = Column(String, primary_key=True)
    origin = Column(String, primary_key=True)
    scope_ref = Column(String, nullable=False)
    local_ref = Column(String, nullable=False)
    position = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)

class RelayMessageRecord(Base):
    __tablename__ = "relay_messages"

    id = Column(String, primary_key=True)
    sender_runtime = Column(String, nullable=False)
    sender_session_ref = Column(String, nullable=False)
    sender_endpoint_id = Column(String, nullable=True)
    recipient_selector = Column(String, nullable=False)
    container_ref = Column(String, nullable=False)
    payload = Column(Text, nullable=False)
    redacted = Column(Integer, nullable=False, default=0)
    in_reply_to = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)


class RelayDeliveryRecord(Base):
    __tablename__ = "relay_deliveries"

    id = Column(String, primary_key=True)
    message_id = Column(String, nullable=False)
    recipient_runtime = Column(String, nullable=False)
    recipient_session_ref = Column(String, nullable=False)
    recipient_endpoint_id = Column(String, nullable=True)
    recipient_container_ref = Column(String, nullable=True)
    state = Column(String, nullable=False, default="pending")
    claim_token = Column(String, nullable=True)
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    lease_expires_at = Column(DateTime(timezone=True), nullable=True)
    delivered_at = Column(DateTime(timezone=True), nullable=True)
    attempts = Column(Integer, nullable=False, default=0)
    trace_version = Column(Integer, nullable=True)
    trace_truncated = Column(Integer, nullable=False, default=0)
    trace_pruned = Column(Integer, nullable=False, default=0)
    codex_wake_generation = Column(Integer, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "message_id", "recipient_runtime", "recipient_session_ref",
            name="uq_relay_delivery_recipient",
        ),
    )


class RelayDeliveryTraceRecord(Base):
    """Immutable best-effort activation evidence for one Relay delivery."""

    __tablename__ = "relay_delivery_trace"

    id = Column(String, nullable=False, unique=True)
    recorded_sequence = Column(Integer, primary_key=True, autoincrement=True)
    attempt_id = Column(String, nullable=False)
    delivery_id = Column(String, nullable=False)
    message_id = Column(String, nullable=False)
    stage = Column(String, nullable=False)
    outcome = Column(String, nullable=True)
    reason = Column(String, nullable=True)
    evidence_json = Column(Text, nullable=True)
    native_retry_safe = Column(Integer, nullable=True)
    destination_health_update = Column(String, nullable=True)
    scope_generation = Column(Integer, nullable=True)
    recorded_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "attempt_id", "delivery_id", "stage",
            name="uq_relay_delivery_trace_fact",
        ),
        {"sqlite_autoincrement": True},
    )


class RelayEndpointGenerationRecord(Base):
    __tablename__ = "relay_endpoint_generations"

    endpoint_id = Column(String, primary_key=True)
    generation = Column(Integer, nullable=False, default=0)


class RelayAliasRecord(Base):
    __tablename__ = "relay_aliases"

    alias = Column(String, primary_key=True)
    endpoint_id = Column(String, nullable=True)




class RelayEndpointRepairRecord(Base):
    __tablename__ = "relay_endpoint_repairs"

    manifest_digest = Column(String, primary_key=True)
    manifest_json = Column(Text, nullable=False)
    result_json = Column(Text, nullable=False)
    committed_at = Column(DateTime(timezone=True), nullable=False)


_RELAY_TABLE_NAMES = frozenset({
    RelayCodexWakeReservationRecord.__tablename__,
    RelayCodexTrialRecord.__tablename__,
    RelayCodexWakeStateRecord.__tablename__,
    RelaySessionRecord.__tablename__,
    RelaySessionWorkRefRecord.__tablename__,
    RelayMessageRecord.__tablename__,
    RelayDeliveryRecord.__tablename__,
    RelayDeliveryTraceRecord.__tablename__,
    RelayAliasRecord.__tablename__,
    RelayEndpointGenerationRecord.__tablename__,
    RelayEndpointRepairRecord.__tablename__,
})


class SQLiteSchemaMixin:
    _SOURCE_ITEM_MIGRATIONS = {
        "metadata_json": "ALTER TABLE source_items ADD COLUMN metadata_json TEXT",
        "occurred_at": "ALTER TABLE source_items ADD COLUMN occurred_at DATETIME",
        "actor_ref": "ALTER TABLE source_items ADD COLUMN actor_ref VARCHAR",
        "role": "ALTER TABLE source_items ADD COLUMN role VARCHAR",
        "container_ref": "ALTER TABLE source_items ADD COLUMN container_ref VARCHAR",
        "thread_ref": "ALTER TABLE source_items ADD COLUMN thread_ref VARCHAR",
        "source_ref": "ALTER TABLE source_items ADD COLUMN source_ref VARCHAR",
        "artifact_kind": "ALTER TABLE source_items ADD COLUMN artifact_kind VARCHAR",
        "visibility": "ALTER TABLE source_items ADD COLUMN visibility VARCHAR DEFAULT 'private'",
        "agent_ref": "ALTER TABLE source_items ADD COLUMN agent_ref VARCHAR",
        "use_case": "ALTER TABLE source_items ADD COLUMN use_case VARCHAR",
        "processing_status": "ALTER TABLE source_items ADD COLUMN processing_status VARCHAR DEFAULT 'pending'",
        "processing_attempts": "ALTER TABLE source_items ADD COLUMN processing_attempts INTEGER DEFAULT 0",
        "processing_claimed_by": "ALTER TABLE source_items ADD COLUMN processing_claimed_by VARCHAR",
        "processing_claimed_at": "ALTER TABLE source_items ADD COLUMN processing_claimed_at DATETIME",
        "processing_lease_expires_at": "ALTER TABLE source_items ADD COLUMN processing_lease_expires_at DATETIME",
        "processing_completed_at": "ALTER TABLE source_items ADD COLUMN processing_completed_at DATETIME",
        "processing_error": "ALTER TABLE source_items ADD COLUMN processing_error TEXT",
        "processing_next_attempt_at": "ALTER TABLE source_items ADD COLUMN processing_next_attempt_at DATETIME",
        "thread_position": "ALTER TABLE source_items ADD COLUMN thread_position INTEGER",
        # Raw-turn forgetting columns (nullable / no backfill: existing rows
        # keep forgotten_at NULL = not forgotten, the correct fail-open default
        # for turns that were never forgotten).
        "forgotten_at": "ALTER TABLE source_items ADD COLUMN forgotten_at DATETIME",
        "forgotten_by": "ALTER TABLE source_items ADD COLUMN forgotten_by VARCHAR",
        "forgotten_reason": "ALTER TABLE source_items ADD COLUMN forgotten_reason TEXT",
        "source_turn_id": "ALTER TABLE source_items ADD COLUMN source_turn_id VARCHAR",
        "relay_name": "ALTER TABLE source_items ADD COLUMN relay_name VARCHAR",
        "relay_attribution_state": "ALTER TABLE source_items ADD COLUMN relay_attribution_state VARCHAR NOT NULL DEFAULT 'unknown'",
    }
    _MEMORY_OBJECT_MIGRATIONS = {
        "lifecycle": "ALTER TABLE memory_objects ADD COLUMN lifecycle VARCHAR DEFAULT 'active'",
        "visibility": "ALTER TABLE memory_objects ADD COLUMN visibility VARCHAR DEFAULT 'private'",
        "freshness_at": "ALTER TABLE memory_objects ADD COLUMN freshness_at DATETIME",
        "envelope_json": "ALTER TABLE memory_objects ADD COLUMN envelope_json TEXT",
        "container_ref": "ALTER TABLE memory_objects ADD COLUMN container_ref VARCHAR",
        "actor_ref": "ALTER TABLE memory_objects ADD COLUMN actor_ref VARCHAR",
        "subject": "ALTER TABLE memory_objects ADD COLUMN subject VARCHAR",
        # W3 explicit-write columns. All nullable / default-safe so pre-W3 rows
        # remain valid without a data backfill. `origin` defaults to
        # 'agent_inferred' so existing extraction writes classify correctly.
        "origin": "ALTER TABLE memory_objects ADD COLUMN origin VARCHAR DEFAULT 'agent_inferred'",
        "origin_session_id": "ALTER TABLE memory_objects ADD COLUMN origin_session_id VARCHAR",
        "origin_agent_id": "ALTER TABLE memory_objects ADD COLUMN origin_agent_id VARCHAR",
        "correction_reason": "ALTER TABLE memory_objects ADD COLUMN correction_reason TEXT",
        "superseded_by_id": "ALTER TABLE memory_objects ADD COLUMN superseded_by_id VARCHAR",
        "is_soft_deleted": "ALTER TABLE memory_objects ADD COLUMN is_soft_deleted INTEGER DEFAULT 0",
        "soft_deleted_at": "ALTER TABLE memory_objects ADD COLUMN soft_deleted_at DATETIME",
        "soft_delete_reason": "ALTER TABLE memory_objects ADD COLUMN soft_delete_reason TEXT",
    }
    _INDEX_ENTRY_MIGRATIONS = {
        "text_view_name": "ALTER TABLE index_entries ADD COLUMN text_view_name VARCHAR",
        "provider_name": "ALTER TABLE index_entries ADD COLUMN provider_name VARCHAR",
        "provider_version": "ALTER TABLE index_entries ADD COLUMN provider_version VARCHAR",
    }
    _MAINTENANCE_STATE_MIGRATIONS = {
        "source_scan_cursor_created_at": "ALTER TABLE maintenance_state ADD COLUMN source_scan_cursor_created_at DATETIME",
        "source_scan_cursor_id": "ALTER TABLE maintenance_state ADD COLUMN source_scan_cursor_id VARCHAR",
    }
    _PACKAGE_PROCESSING_MIGRATIONS = {
        "source_item_created_at": (
            "ALTER TABLE package_processing_status ADD COLUMN source_item_created_at DATETIME"
        ),
    }
    _THREAD_PROCESSING_LEASE_MIGRATIONS = {
        "collection_watermark_at": "ALTER TABLE thread_processing_leases ADD COLUMN collection_watermark_at DATETIME",
    }
    _SOURCE_ITEM_WORKSTREAM_MIGRATIONS = {
        "stage": "ALTER TABLE source_item_workstreams ADD COLUMN stage VARCHAR",
    }
    _UNIQUE_INDEX_MIGRATIONS = {
        "uq_source_items_source_type_source_id": (
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_source_items_source_type_source_id "
            "ON source_items(source_type, source_id)"
        ),
    }
    _INDEX_MIGRATIONS = {
        "uq_source_items_user_turn_snapshot": (
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_source_items_user_turn_snapshot "
            "ON source_items(source_type, container_ref, thread_ref, source_turn_id) "
            "WHERE role = 'user' AND source_turn_id IS NOT NULL"
        ),
        "idx_relay_sessions_bound": (
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_relay_sessions_bound "
            "ON relay_sessions(runtime, session_ref, session_namespace) "
            "WHERE session_namespace IS NOT NULL"
        ),
        "idx_relay_sessions_unbound": (
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_relay_sessions_unbound "
            "ON relay_sessions(container_ref, runtime, session_ref) "
            "WHERE session_namespace IS NULL"
        ),
        "idx_relay_sessions_global_exact": (
            "CREATE INDEX IF NOT EXISTS idx_relay_sessions_global_exact "
            "ON relay_sessions(runtime, session_ref)"
        ),
        "idx_relay_sessions_discovery": (
            "CREATE INDEX IF NOT EXISTS idx_relay_sessions_discovery "
            "ON relay_sessions(container_ref, runtime, state, last_seen_at)"
        ),
        "idx_relay_work_refs_lookup": (
            "CREATE INDEX IF NOT EXISTS idx_relay_work_refs_lookup "
            "ON relay_session_work_refs(work_ref, endpoint_id)"
        ),
        "idx_relay_deliveries_claim": (
            "CREATE INDEX IF NOT EXISTS idx_relay_deliveries_claim "
            "ON relay_deliveries(recipient_runtime, recipient_session_ref, state, lease_expires_at)"
        ),
        "idx_relay_deliveries_message": (
            "CREATE INDEX IF NOT EXISTS idx_relay_deliveries_message "
            "ON relay_deliveries(message_id)"
        ),
        "idx_relay_messages_expiry": (
            "CREATE INDEX IF NOT EXISTS idx_relay_messages_expiry "
            "ON relay_messages(expires_at)"
        ),
        "idx_relay_deliveries_runtime_due": (
            "CREATE INDEX IF NOT EXISTS idx_relay_deliveries_runtime_due "
            "ON relay_deliveries(recipient_runtime, state, recipient_endpoint_id, id)"
        ),
        "idx_relay_deliveries_recipient_endpoint": (
            "CREATE INDEX IF NOT EXISTS idx_relay_deliveries_recipient_endpoint "
            "ON relay_deliveries(recipient_endpoint_id, state, lease_expires_at)"
        ),
        "idx_relay_trace_message_sequence": (
            "CREATE INDEX IF NOT EXISTS idx_relay_trace_message_sequence "
            "ON relay_delivery_trace(message_id, recorded_sequence)"
        ),
        "idx_relay_trace_delivery_sequence": (
            "CREATE INDEX IF NOT EXISTS idx_relay_trace_delivery_sequence "
            "ON relay_delivery_trace(delivery_id, recorded_sequence)"
        ),
        "idx_relay_trace_attempt_sequence": (
            "CREATE INDEX IF NOT EXISTS idx_relay_trace_attempt_sequence "
            "ON relay_delivery_trace(attempt_id, recorded_sequence)"
        ),
        "idx_relay_trace_recorded_at": (
            "CREATE INDEX IF NOT EXISTS idx_relay_trace_recorded_at "
            "ON relay_delivery_trace(recorded_at, recorded_sequence)"
        ),
        # General container+lifecycle lookup. The hot retrieval / consolidation
        # / thread-rebuild / work-trace paths all call
        # ``list_memory_objects(container_ref=…, lifecycle="active")`` (often
        # with an additional ``type IN (…)`` filter). Without this index those
        # queries do a full table SCAN of memory_objects, which grows linearly
        # with the table and became the dominant retrieval cost on large DBs
        # (~75 ms → ~15 ms on a 15k-row table). The leading ``container_ref,
        # lifecycle`` prefix serves the type-filtered variants too; the
        # ``is_soft_deleted`` trailing column keeps the default
        # ``is_soft_deleted = 0`` filter inside the index. Not redundant with
        # the partial ``idx_memory_objects_operational_fact_active`` (that one
        # is scoped ``WHERE type = 'operational_fact'``) or with
        # ``idx_memory_objects_subject_lookup`` (that one requires a subject).
        "idx_memory_objects_container_lifecycle": (
            "CREATE INDEX IF NOT EXISTS idx_memory_objects_container_lifecycle "
            "ON memory_objects(container_ref, lifecycle, is_soft_deleted)"
        ),
        # Dashboard memory-browser default view: no container_ref filter, so
        # the leading-container index above can't help. This one covers the
        # browser's WHERE lifecycle IN (...) AND is_soft_deleted=0 ORDER BY
        # created_at DESC pattern (60ms full-scan → <1ms on a 15k-row table).
        "idx_memory_objects_visible_created": (
            "CREATE INDEX IF NOT EXISTS idx_memory_objects_visible_created "
            "ON memory_objects(is_soft_deleted, lifecycle, created_at DESC)"
        ),
        "idx_memory_objects_subject_lookup": (
            "CREATE INDEX IF NOT EXISTS idx_memory_objects_subject_lookup "
            "ON memory_objects(container_ref, subject, type) "
            "WHERE lifecycle = 'active' AND subject IS NOT NULL"
        ),
        # W3 explicit-write indexes. `origin` is queried by the dashboard to
        # distinguish explicit writes from inferred extraction. `superseded_by_id`
        # supports fast supersession-chain traversal without a Relation lookup.
        # `is_soft_deleted` partial index keeps default-retrieval queries cheap
        # (they filter on `is_soft_deleted = 0`, so we only index the small
        # tombstone set).
        "idx_memory_objects_origin": (
            "CREATE INDEX IF NOT EXISTS idx_memory_objects_origin "
            "ON memory_objects(origin, container_ref, created_at) "
            "WHERE origin IS NOT NULL"
        ),
        "idx_memory_objects_superseded_by": (
            "CREATE INDEX IF NOT EXISTS idx_memory_objects_superseded_by "
            "ON memory_objects(superseded_by_id) "
            "WHERE superseded_by_id IS NOT NULL"
        ),
        "idx_memory_objects_soft_deleted": (
            "CREATE INDEX IF NOT EXISTS idx_memory_objects_soft_deleted "
            "ON memory_objects(container_ref, created_at) "
            "WHERE is_soft_deleted = 1"
        ),
        # W4: operational_fact retrieval — active-lookup and supersession-walk
        # partial indexes. Maintenance rule: editing the WHERE clause of these
        # entries in place would leave a stale index on populated DBs; instead
        # pick a new name or add an explicit DROP INDEX migration.
        "idx_memory_objects_operational_fact_active": (
            "CREATE INDEX IF NOT EXISTS idx_memory_objects_operational_fact_active "
            "ON memory_objects(container_ref, lifecycle, created_at DESC) "
            "WHERE type = 'operational_fact'"
        ),
        "idx_memory_objects_operational_fact_supersedes": (
            "CREATE INDEX IF NOT EXISTS idx_memory_objects_operational_fact_supersedes "
            "ON memory_objects(superseded_by_id) "
            "WHERE type = 'operational_fact' AND superseded_by_id IS NOT NULL"
        ),
        # W5 PR 1: memory_objects_shadow indexes. Additive; the shadow
        # table is not on the live retrieval path so these serve the
        # comparison eval and shadow-write throughput only.
        "idx_shadow_source_item": (
            "CREATE INDEX IF NOT EXISTS idx_shadow_source_item "
            "ON memory_objects_shadow(source_item_id, type)"
        ),
        "idx_shadow_run": (
            "CREATE INDEX IF NOT EXISTS idx_shadow_run "
            "ON memory_objects_shadow(shadow_run_id)"
        ),
        "idx_shadow_type_created": (
            "CREATE INDEX IF NOT EXISTS idx_shadow_type_created "
            "ON memory_objects_shadow(type, created_at)"
        ),
        "idx_shadow_parse_status": (
            "CREATE INDEX IF NOT EXISTS idx_shadow_parse_status "
            "ON memory_objects_shadow(parse_status, created_at) "
            "WHERE parse_status != 'ok'"
        ),
        "idx_source_items_thread_lookup": (
            "CREATE INDEX IF NOT EXISTS idx_source_items_thread_lookup "
            "ON source_items(container_ref, thread_ref, created_at, id)"
        ),
        "idx_source_items_thread_stats": (
            "CREATE INDEX IF NOT EXISTS idx_source_items_thread_stats "
            "ON source_items(thread_ref, created_at DESC, id)"
        ),
        "idx_source_item_work_refs_lookup": (
            "CREATE INDEX IF NOT EXISTS idx_source_item_work_refs_lookup "
            "ON source_item_work_refs(work_ref, source_item_id)"
        ),
        "idx_source_items_claim_queue": (
            "CREATE INDEX IF NOT EXISTS idx_source_items_claim_queue "
            "ON source_items(processing_status, processing_next_attempt_at, processing_lease_expires_at, created_at, id) "
            "WHERE use_case IS NOT NULL"
        ),
        "idx_source_items_diagnostic_status": (
            "CREATE INDEX IF NOT EXISTS idx_source_items_diagnostic_status "
            "ON source_items(processing_status, processing_completed_at, id, created_at)"
        ),
        "idx_relations_to_target_lookup": (
            "CREATE INDEX IF NOT EXISTS idx_relations_to_target_lookup "
            "ON relations(to_kind, to_id, relation_type, from_kind, from_id)"
        ),
        "idx_relations_from_target_lookup": (
            "CREATE INDEX IF NOT EXISTS idx_relations_from_target_lookup "
            "ON relations(from_kind, from_id, relation_type, to_kind, to_id)"
        ),
        "idx_index_entries_target_lookup": (
            "CREATE INDEX IF NOT EXISTS idx_index_entries_target_lookup "
            "ON index_entries(target_kind, target_id, index_type, id)"
        ),
        "idx_index_entries_type_lookup": (
            "CREATE INDEX IF NOT EXISTS idx_index_entries_type_lookup "
            "ON index_entries(index_type, id)"
        ),
        "idx_thread_processing_leases_claim_lookup": (
            "CREATE INDEX IF NOT EXISTS idx_thread_processing_leases_claim_lookup "
            "ON thread_processing_leases(requested_at, processing_lease_expires_at, created_at, scope_key)"
        ),
        "idx_package_processing_claim_lookup": (
            "CREATE INDEX IF NOT EXISTS idx_package_processing_claim_lookup "
            "ON package_processing_status(status, source_item_created_at, source_item_id, package_name, next_attempt_at, lease_expires_at)"
        ),
        "idx_source_items_container_top_level": (
            "CREATE INDEX IF NOT EXISTS idx_source_items_container_top_level "
            "ON source_items(container_ref, thread_position, created_at)"
        ),
        "idx_metrics_cat_ts": (
            "CREATE INDEX IF NOT EXISTS idx_metrics_cat_ts "
            "ON metrics(category, timestamp)"
        ),
        "idx_metrics_cat_evt_ts": (
            "CREATE INDEX IF NOT EXISTS idx_metrics_cat_evt_ts "
            "ON metrics(category, event_type, timestamp)"
        ),
        "idx_metrics_container_ts": (
            "CREATE INDEX IF NOT EXISTS idx_metrics_container_ts "
            "ON metrics(container_ref, timestamp)"
        ),
        "idx_workstreams_container_visibility": (
            "CREATE INDEX IF NOT EXISTS idx_workstreams_container_visibility "
            "ON workstreams(container_ref, visibility)"
        ),
        "idx_workstreams_last_touched": (
            "CREATE INDEX IF NOT EXISTS idx_workstreams_last_touched "
            "ON workstreams(last_touched_at)"
        ),
        "idx_memory_workstreams_ws": (
            "CREATE INDEX IF NOT EXISTS idx_memory_workstreams_ws "
            "ON memory_workstreams(workstream_id)"
        ),
        "idx_memory_workstreams_mid": (
            "CREATE INDEX IF NOT EXISTS idx_memory_workstreams_mid "
            "ON memory_workstreams(memory_object_id)"
        ),
        "idx_source_item_workstreams_si": (
            "CREATE INDEX IF NOT EXISTS idx_source_item_workstreams_si "
            "ON source_item_workstreams(source_item_id)"
        ),
        "idx_source_item_workstreams_ws": (
            "CREATE INDEX IF NOT EXISTS idx_source_item_workstreams_ws "
            "ON source_item_workstreams(workstream_id)"
        ),
        "idx_source_item_workstreams_wm": (
            "CREATE INDEX IF NOT EXISTS idx_source_item_workstreams_wm "
            "ON source_item_workstreams(watermark)"
        ),
        # PR 4 of operational_fact redesign: promotion audit rows are
        # append-only and queried by memory_object_id (for a debug
        # lookup) or by promoted_at (for a time-window rollup).
        "idx_operational_fact_promotion_log_memory": (
            "CREATE INDEX IF NOT EXISTS idx_operational_fact_promotion_log_memory "
            "ON operational_fact_promotion_log(memory_object_id, promoted_at)"
        ),
        "idx_operational_fact_promotion_log_promoted_at": (
            "CREATE INDEX IF NOT EXISTS idx_operational_fact_promotion_log_promoted_at "
            "ON operational_fact_promotion_log(promoted_at)"
        ),
    }
    _QUERY_AUDIT_LOG_INDEX_MIGRATIONS = {
        "idx_query_audit_log_thread": (
            "CREATE INDEX IF NOT EXISTS idx_query_audit_log_thread "
            "ON query_audit_log(thread_ref, created_at)"
        ),
        "idx_query_audit_log_actor": (
            "CREATE INDEX IF NOT EXISTS idx_query_audit_log_actor "
            "ON query_audit_log(actor_ref, created_at)"
        ),
        "idx_query_audit_log_container": (
            "CREATE INDEX IF NOT EXISTS idx_query_audit_log_container "
            "ON query_audit_log(container_ref, created_at)"
        ),
    }
    _MEMORY_FLAG_INDEX_MIGRATIONS = {
        "idx_memory_flags_memory_id": (
            "CREATE INDEX IF NOT EXISTS idx_memory_flags_memory_id "
            "ON memory_flags(memory_object_id)"
        ),
    }
    _MEMORY_FEEDBACK_INDEX_MIGRATIONS = {
        "idx_memory_feedback_memory_object_id": (
            "CREATE INDEX IF NOT EXISTS idx_memory_feedback_memory_object_id "
            "ON memory_feedback (memory_object_id)"
        ),
        "idx_memory_feedback_created_at": (
            "CREATE INDEX IF NOT EXISTS idx_memory_feedback_created_at "
            "ON memory_feedback (created_at)"
        ),
    }
    # Phase 5: memory_usage_audit indexes.
    _MEMORY_USAGE_AUDIT_INDEX_MIGRATIONS = {
        "idx_memory_usage_audit_query_audit_log_id": (
            "CREATE INDEX IF NOT EXISTS idx_memory_usage_audit_query_audit_log_id "
            "ON memory_usage_audit (query_audit_log_id)"
        ),
        "idx_memory_usage_audit_memory_object_id": (
            "CREATE INDEX IF NOT EXISTS idx_memory_usage_audit_memory_object_id "
            "ON memory_usage_audit (memory_object_id, created_at DESC)"
        ),
        "idx_memory_usage_audit_type_trigger": (
            "CREATE INDEX IF NOT EXISTS idx_memory_usage_audit_type_trigger "
            "ON memory_usage_audit (memory_type, trigger_origin, created_at)"
        ),
        "idx_memory_usage_audit_container": (
            "CREATE INDEX IF NOT EXISTS idx_memory_usage_audit_container "
            "ON memory_usage_audit (container_ref, created_at)"
        ),
        "idx_memory_usage_audit_pending": (
            "CREATE INDEX IF NOT EXISTS idx_memory_usage_audit_pending "
            "ON memory_usage_audit (populated_at) "
            "WHERE populated_at IS NULL"
        ),
    }
    # Phase 1 historical-lookup reuse funnel indexes.
    _HISTORICAL_LOOKUP_INDEX_MIGRATIONS = {
        "idx_historical_lookup_event_container_session": (
            "CREATE INDEX IF NOT EXISTS idx_historical_lookup_event_container_session "
            "ON historical_lookup_reuse_event (container_ref, session_id, created_at)"
        ),
        "idx_history_diagnostic_idempotency": (
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_history_diagnostic_idempotency "
            "ON history_diagnostic (container_ref, active_session_ref, visibility, idempotency_key)"
        ),
        "idx_historical_lookup_label_event": (
            "CREATE INDEX IF NOT EXISTS idx_historical_lookup_label_event "
            "ON historical_lookup_reuse_label (lookup_event_id)"
        ),
    }
    # Additive event columns shipped after the table (nullable / no backfill:
    # existing rows keep unknown attribution and request linkage as NULL).
    _HISTORICAL_LOOKUP_COLUMN_MIGRATIONS = {
        "source_session_ref": (
            "ALTER TABLE historical_lookup_reuse_event ADD COLUMN source_session_ref VARCHAR"
        ),
        "query_text": (
            "ALTER TABLE historical_lookup_reuse_event ADD COLUMN query_text TEXT"
        ),
        "request_source_item_id": (
            "ALTER TABLE historical_lookup_reuse_event ADD COLUMN request_source_item_id VARCHAR"
        ),
    }
    _MEMORY_FEEDBACK_COLUMN_MIGRATIONS = {
        "memory_type": "ALTER TABLE memory_feedback ADD COLUMN memory_type VARCHAR",
        "memory_text": "ALTER TABLE memory_feedback ADD COLUMN memory_text TEXT",
        "thread_ref": "ALTER TABLE memory_feedback ADD COLUMN thread_ref VARCHAR",
        "container_ref": "ALTER TABLE memory_feedback ADD COLUMN container_ref VARCHAR",
    }
    _QUERY_AUDIT_LOG_MIGRATIONS = {
        "candidate_scores_json": "ALTER TABLE query_audit_log ADD COLUMN candidate_scores_json TEXT",
        "injection_method": "ALTER TABLE query_audit_log ADD COLUMN injection_method VARCHAR",
        "query_workstream_id": "ALTER TABLE query_audit_log ADD COLUMN query_workstream_id VARCHAR",
        "trigger_origin": "ALTER TABLE query_audit_log ADD COLUMN trigger_origin VARCHAR",
    }

    def _initialize_schema(self, *, include_relay: bool = True) -> None:
        with self._schema_initialization_lock():
            with self._engine.connect() as connection:
                self._validate_main_work_ref_state(connection.exec_driver_sql, allow_legacy_columns=True)
            Base.metadata.create_all(
                self._engine,
                tables=[
                    table for name, table in Base.metadata.tables.items()
                    if name != "source_item_work_refs"
                    and (include_relay or name not in _RELAY_TABLE_NAMES)
                ],
            )
            if include_relay:
                self._ensure_relay_delivery_columns(self._engine)
                self._ensure_relay_trial_column(self._engine)
                self._ensure_relay_session_namespace(self._engine)
                self._ensure_relay_wake_columns(self._engine)
            self._ensure_thread_processing_lease_nullable_thread_ref()
            self._ensure_thread_processing_lease_columns()
            self._ensure_source_item_columns()
            self._ensure_source_item_workstream_columns()
            self._ensure_memory_object_columns()
            self._ensure_index_entry_columns()
            self._ensure_vector_state()
            self._ensure_maintenance_state_columns()
            self._ensure_package_processing_columns()
            self._ensure_unique_indexes()
            self._ensure_source_item_work_refs()
            self._ensure_indexes(include_relay=include_relay)
            self._ensure_query_audit_log_indexes()
            self._ensure_query_audit_log_columns()
            self._ensure_memory_flag_indexes()
            self._ensure_memory_feedback_columns()
            self._ensure_memory_feedback_indexes()
            # Phase 5: memory_usage_audit indexes (table is created
            # declaratively by Base.metadata.create_all above).
            self._ensure_memory_usage_audit_indexes()
            self._ensure_historical_lookup_indexes()
            self._ensure_historical_lookup_columns()
            self._ensure_fts5_table()
            self._backfill_legacy_memory_freshness()
            self._backfill_thread_position()
            self._optimize_query_planner_stats()

    def _initialize_relay_schema(self, engine) -> None:
        """Create only the Relay schema on an isolated Relay database."""
        with self._schema_initialization_lock(engine):
            Base.metadata.create_all(
                engine,
                tables=[
                    RelaySessionRecord.__table__,
                    RelaySessionWorkRefRecord.__table__,
                    RelayMessageRecord.__table__,
                    RelayDeliveryRecord.__table__,
                    RelayDeliveryTraceRecord.__table__,
                    RelayAliasRecord.__table__,
                    RelayEndpointGenerationRecord.__table__,
                    RelayEndpointRepairRecord.__table__,
                    RelayCodexWakeStateRecord.__table__,
                    RelayCodexWakeReservationRecord.__table__,
                    RelayOpenCodeWakeRecord.__table__,
                    RelayCodexTrialRecord.__table__,
                ],
            )
            self._ensure_relay_delivery_columns(engine)
            self._ensure_relay_trial_column(engine)
            self._ensure_relay_session_namespace(engine)
            self._ensure_relay_wake_columns(engine)
            with engine.begin() as connection:
                for name, create_sql in self._INDEX_MIGRATIONS.items():
                    if name.startswith("idx_relay_"):
                        connection.execute(text(create_sql))
            self._optimize_query_planner_stats(engine)

    @staticmethod
    def _ensure_relay_trial_column(engine) -> None:
        with engine.begin() as connection:
            columns = {row[1] for row in connection.execute(text("PRAGMA table_info(relay_sessions)"))}
            if "trial_enrolled" not in columns:
                connection.execute(text(
                    "ALTER TABLE relay_sessions ADD COLUMN trial_enrolled INTEGER NOT NULL DEFAULT 0"
                ))

    @classmethod
    def _ensure_relay_session_namespace(cls, engine) -> None:
        """Rebuild relay_sessions once: SQLite cannot drop its old project uniqueness in place."""
        with engine.begin() as connection:
            columns = [row[1] for row in connection.execute(text("PRAGMA table_info(relay_sessions)"))]
            if "session_namespace" in columns:
                return
            # sqlite3 opens no transaction for DDL by itself. A failure must leave the old table.
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            connection.execute(CreateTable(
                RelaySessionRecord.__table__.to_metadata(MetaData(), name="relay_sessions_new")
            ))
            names = ", ".join(columns)
            connection.execute(text(
                f"INSERT INTO relay_sessions_new ({names}) SELECT {names} FROM relay_sessions"
            ))
            before, after = (
                connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()
                for table in ("relay_sessions", "relay_sessions_new")
            )
            if before != after:
                raise RuntimeError(f"Relay session rebuild copied {after} of {before} rows")
            connection.execute(text("DROP TABLE relay_sessions"))
            connection.execute(text("ALTER TABLE relay_sessions_new RENAME TO relay_sessions"))
            for name, create_sql in cls._INDEX_MIGRATIONS.items():
                if name.startswith("idx_relay_sessions_"):
                    connection.execute(text(create_sql))

    @staticmethod
    def _ensure_relay_wake_columns(engine) -> None:
        with engine.begin() as connection:
            columns = {
                row[1]
                for row in connection.execute(
                    text("PRAGMA table_info(relay_codex_wake_reservations)")
                )
            }
            if "retry_not_before" not in columns:
                connection.execute(text(
                    "ALTER TABLE relay_codex_wake_reservations ADD COLUMN retry_not_before FLOAT"
                ))
            opencode = {row[1] for row in connection.execute(text("PRAGMA table_info(relay_opencode_wakes)"))}
            if opencode and "issued" not in opencode:
                connection.execute(text("ALTER TABLE relay_opencode_wakes ADD COLUMN issued INTEGER"))

    @staticmethod
    def _ensure_relay_delivery_columns(engine) -> None:
        with engine.begin() as connection:
            columns = {
                row[1]
                for row in connection.execute(text("PRAGMA table_info(relay_deliveries)"))
            }
            for name, sql in {
                "trace_version": (
                    "ALTER TABLE relay_deliveries ADD COLUMN trace_version INTEGER"
                ),
                "trace_truncated": (
                    "ALTER TABLE relay_deliveries ADD COLUMN "
                    "trace_truncated INTEGER NOT NULL DEFAULT 0"
                ),
                "trace_pruned": (
                    "ALTER TABLE relay_deliveries ADD COLUMN "
                    "trace_pruned INTEGER NOT NULL DEFAULT 0"
                ),
                "codex_wake_generation": (
                    "ALTER TABLE relay_deliveries ADD COLUMN codex_wake_generation INTEGER"
                ),
            }.items():
                if name not in columns:
                    connection.execute(text(sql))

    @contextmanager
    def _schema_initialization_lock(self, engine=None):
        engine = engine or self._engine
        if engine.url.drivername != "sqlite":
            yield
            return

        lock_path = self._schema_lock_path(engine)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as lock_file:
            lock_file.seek(0)
            self._acquire_schema_file_lock(lock_file)
            try:
                yield
            finally:
                self._release_schema_file_lock(lock_file)

    def _schema_lock_path(self, engine=None) -> Path:
        database = (engine or self._engine).url.database
        if not database or database == ":memory:":
            return Path(".pallium-schema-init.lock")
        database_path = Path(database)
        return database_path.with_name(f"{database_path.name}.schema.lock")

    @staticmethod
    def _acquire_schema_file_lock(lock_file) -> None:
        if fcntl is not None:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            return
        if msvcrt is not None:
            # LK_LOCK exhausts its native retry cycle; schema startup still waits for its owner.
            while True:
                try:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError as exc:
                    if exc.errno != errno.EDEADLK:
                        raise
            return
        raise RuntimeError("no supported file-locking implementation available for sqlite schema initialization")

    @staticmethod
    def _release_schema_file_lock(lock_file) -> None:
        if fcntl is not None:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            return
        if msvcrt is not None:
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            return
        raise RuntimeError("no supported file-locking implementation available for sqlite schema initialization")

    def _ensure_thread_processing_lease_nullable_thread_ref(self) -> None:
        """Migrate thread_processing_leases.thread_ref from NOT NULL to nullable."""
        with self._engine.begin() as connection:
            columns = connection.execute(text("PRAGMA table_info(thread_processing_leases)")).fetchall()
            thread_ref_col = next((col for col in columns if col[1] == "thread_ref"), None)
            if thread_ref_col is None:
                return
            notnull = thread_ref_col[3]
            if not notnull:
                return
            connection.execute(text(
                "CREATE TABLE thread_processing_leases_new ("
                "  scope_key VARCHAR PRIMARY KEY,"
                "  use_case VARCHAR NOT NULL,"
                "  container_ref VARCHAR NOT NULL,"
                "  thread_ref VARCHAR,"
                "  visibility VARCHAR DEFAULT 'private',"
                "  requested_at DATETIME,"
                "  processing_claimed_by VARCHAR,"
                "  processing_claimed_at DATETIME,"
                "  processing_lease_expires_at DATETIME,"
                "  processing_completed_at DATETIME,"
                "  collection_watermark_at DATETIME,"
                "  created_at DATETIME NOT NULL,"
                "  updated_at DATETIME NOT NULL"
                ")"
            ))
            connection.execute(text(
                "INSERT INTO thread_processing_leases_new "
                "(scope_key, use_case, container_ref, thread_ref, visibility, "
                " requested_at, processing_claimed_by, processing_claimed_at, "
                " processing_lease_expires_at, processing_completed_at, "
                " created_at, updated_at) "
                "SELECT scope_key, use_case, container_ref, thread_ref, visibility, "
                "  requested_at, processing_claimed_by, processing_claimed_at, "
                "  processing_lease_expires_at, processing_completed_at, "
                "  created_at, updated_at "
                "FROM thread_processing_leases"
            ))
            connection.execute(text("DROP TABLE thread_processing_leases"))
            connection.execute(text(
                "ALTER TABLE thread_processing_leases_new RENAME TO thread_processing_leases"
            ))

    def _ensure_thread_processing_lease_columns(self) -> None:
        with self._engine.begin() as connection:
            existing_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(thread_processing_leases)"))}
            for column_name, migration_sql in self._THREAD_PROCESSING_LEASE_MIGRATIONS.items():
                if column_name not in existing_columns:
                    connection.execute(text(migration_sql))

    def _ensure_source_item_workstream_columns(self) -> None:
        with self._engine.begin() as connection:
            existing_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(source_item_workstreams)"))}
            for column_name, migration_sql in self._SOURCE_ITEM_WORKSTREAM_MIGRATIONS.items():
                if column_name not in existing_columns:
                    connection.execute(text(migration_sql))

    def _ensure_source_item_columns(self) -> None:
        with self._engine.begin() as connection:
            existing_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(source_items)"))}
            for column_name, migration_sql in self._SOURCE_ITEM_MIGRATIONS.items():
                if column_name not in existing_columns:
                    connection.execute(text(migration_sql))

    @staticmethod
    def _validate_main_work_ref_state(execute, *, allow_legacy_columns: bool = False):
        """Read admission state through either SQLite or SQLAlchemy execution."""
        version = execute("PRAGMA main.user_version").fetchone()[0]
        if version not in (0, 1):
            raise RuntimeError(f"Unsupported main database user_version: {version}")
        source_columns = {row[1] for row in execute("PRAGMA main.table_info(source_items)")}
        required = {"id", "metadata_json"}
        # Supported pre-versioned snapshots omitted nullable metadata. Only
        # pre-upgrade admission may defer it to the existing column ensure.
        if allow_legacy_columns and version == 0 and {
            "id", "source_type", "source_id", "content_type", "content", "created_at",
        } <= source_columns:
            required = {"id"}
        if source_columns and not required <= source_columns:
            raise RuntimeError("Incompatible source_items schema: id and metadata_json required")
        columns = list(execute("PRAGMA main.table_info(source_item_work_refs)"))
        if columns:
            expected = {"source_item_id": 1, "work_ref": 2}
            if ({row[1] for row in columns} != set(expected)
                    or any(not row[3] or row[5] != expected.get(row[1])
                           or "INT" in row[2].upper()
                           or not any(kind in row[2].upper() for kind in ("CHAR", "CLOB", "TEXT"))
                           for row in columns)):
                raise RuntimeError("Incompatible source_item_work_refs schema")
        return version, bool(columns), bool(source_columns)

    def _ensure_source_item_work_refs(self) -> None:
        with self._engine.connect() as connection:
            version, present, _source_present = self._validate_main_work_ref_state(connection.exec_driver_sql)
        if version == 1 and present:
            return
        # Explicit BEGIN is required for SQLite's legacy driver's DDL rollback.
        with self._engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            version, present, source_present = self._validate_main_work_ref_state(connection.exec_driver_sql)
            if not source_present:
                raise RuntimeError("source_items must exist before work-reference migration")
            if version == 1 and present:
                return
            SourceItemWorkRefRecord.__table__.create(connection, checkfirst=True)
            connection.execute(text(self._INDEX_MIGRATIONS["idx_source_item_work_refs_lookup"]))
            self._rebuild_source_item_work_refs(connection)
            if version == 0:
                connection.exec_driver_sql("PRAGMA main.user_version=1")

    def _backfill_source_item_work_refs(self) -> None:
        """Explicit private repair; never changes the database version."""
        with self._engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            _version, present, source_present = self._validate_main_work_ref_state(connection.exec_driver_sql)
            if not present or not source_present:
                raise RuntimeError("Initialized source and work-reference tables required for repair")
            self._rebuild_source_item_work_refs(connection)

    @staticmethod
    def _rebuild_source_item_work_refs(connection) -> None:
        connection.execute(text("DELETE FROM source_item_work_refs"))
        rows = []
        for source_item_id, metadata_json in connection.execute(text("SELECT id, metadata_json FROM source_items")):
            try:
                metadata = json.loads(metadata_json) if metadata_json else None
            except (TypeError, ValueError):
                metadata = None
            rows.extend(
                {"source_item_id": source_item_id, "work_ref": work_ref}
                for work_ref in work_refs_from_metadata(metadata)
            )
        if rows:
            connection.execute(
                text("INSERT INTO source_item_work_refs(source_item_id, work_ref) VALUES (:source_item_id, :work_ref)"),
                rows,
            )

    @staticmethod
    def _sync_source_item_work_refs_in_session(
        session: Session, source_item_id: str, metadata: object
    ) -> None:
        refs = work_refs_from_metadata(metadata)
        session.execute(
            text("DELETE FROM source_item_work_refs WHERE source_item_id = :source_item_id"),
            {"source_item_id": source_item_id},
        )
        if refs:
            session.execute(
                text(
                    "INSERT INTO source_item_work_refs(source_item_id, work_ref) "
                    "VALUES (:source_item_id, :work_ref)"
                ),
                [{"source_item_id": source_item_id, "work_ref": ref} for ref in refs],
            )

    def _ensure_memory_object_columns(self) -> None:
        with self._engine.begin() as connection:
            existing_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(memory_objects)"))}
            for column_name, migration_sql in self._MEMORY_OBJECT_MIGRATIONS.items():
                if column_name not in existing_columns:
                    connection.execute(text(migration_sql))

    def _ensure_index_entry_columns(self) -> None:
        with self._engine.begin() as connection:
            existing_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(index_entries)"))}
            for column_name, migration_sql in self._INDEX_ENTRY_MIGRATIONS.items():
                if column_name not in existing_columns:
                    connection.execute(text(migration_sql))

    def _ensure_maintenance_state_columns(self) -> None:
        with self._engine.begin() as connection:
            existing_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(maintenance_state)"))}
            for column_name, migration_sql in self._MAINTENANCE_STATE_MIGRATIONS.items():
                if column_name not in existing_columns:
                    connection.execute(text(migration_sql))

    def _ensure_package_processing_columns(self) -> None:
        with self._engine.begin() as connection:
            existing_columns = {
                row[1] for row in connection.execute(text("PRAGMA table_info(package_processing_status)"))
            }
            for column_name, migration_sql in self._PACKAGE_PROCESSING_MIGRATIONS.items():
                if column_name not in existing_columns:
                    connection.execute(text(migration_sql))
            connection.execute(
                text(
                    "UPDATE package_processing_status "
                    "SET source_item_created_at = ("
                    "  SELECT created_at FROM source_items WHERE source_items.id = package_processing_status.source_item_id"
                    ") "
                    "WHERE source_item_created_at IS NULL"
                )
            )

    def _ensure_unique_indexes(self) -> None:
        with self._engine.begin() as connection:
            existing_indexes = {
                row[1]
                for row in connection.execute(text("PRAGMA index_list(source_items)"))
            }
            for index_name, create_sql in self._UNIQUE_INDEX_MIGRATIONS.items():
                if index_name in existing_indexes:
                    continue
                duplicates = connection.execute(
                    text(
                        "SELECT source_type, source_id, COUNT(*) AS cnt "
                        "FROM source_items "
                        "GROUP BY source_type, source_id "
                        "HAVING cnt > 1"
                    )
                ).fetchall()
                if duplicates:
                    detail = "; ".join(
                        f"({row[0]}, {row[1]}): {row[2]} rows"
                        for row in duplicates[:10]
                    )
                    raise RuntimeError(
                        f"Cannot create unique index {index_name}: "
                        f"duplicate (source_type, source_id) rows exist. "
                        f"Resolve duplicates before restarting. Duplicates: {detail}"
                    )
                connection.execute(text(create_sql))

    def _ensure_indexes(self, *, include_relay: bool = True) -> None:
        with self._engine.begin() as connection:
            for index_name, create_sql in self._INDEX_MIGRATIONS.items():
                if include_relay or not index_name.startswith("idx_relay_"):
                    connection.execute(text(create_sql))

    def _ensure_query_audit_log_indexes(self) -> None:
        with self._engine.begin() as connection:
            for _index_name, create_sql in self._QUERY_AUDIT_LOG_INDEX_MIGRATIONS.items():
                connection.execute(text(create_sql))

    def _ensure_query_audit_log_columns(self) -> None:
        with self._engine.begin() as connection:
            existing_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(query_audit_log)"))}
            for column_name, migration_sql in self._QUERY_AUDIT_LOG_MIGRATIONS.items():
                if column_name not in existing_columns:
                    connection.execute(text(migration_sql))

    def _ensure_memory_flag_indexes(self) -> None:
        with self._engine.begin() as connection:
            for _index_name, create_sql in self._MEMORY_FLAG_INDEX_MIGRATIONS.items():
                connection.execute(text(create_sql))

    def _ensure_memory_feedback_columns(self) -> None:
        with self._engine.begin() as connection:
            existing_columns = {row[1] for row in connection.execute(text("PRAGMA table_info(memory_feedback)"))}
            for column_name, migration_sql in self._MEMORY_FEEDBACK_COLUMN_MIGRATIONS.items():
                if column_name not in existing_columns:
                    connection.execute(text(migration_sql))

    def _ensure_memory_feedback_indexes(self) -> None:
        with self._engine.begin() as connection:
            for _index_name, create_sql in self._MEMORY_FEEDBACK_INDEX_MIGRATIONS.items():
                connection.execute(text(create_sql))

    def _ensure_memory_usage_audit_indexes(self) -> None:
        with self._engine.begin() as connection:
            for _index_name, create_sql in self._MEMORY_USAGE_AUDIT_INDEX_MIGRATIONS.items():
                connection.execute(text(create_sql))

    def _ensure_historical_lookup_indexes(self) -> None:
        with self._engine.begin() as connection:
            for _index_name, create_sql in self._HISTORICAL_LOOKUP_INDEX_MIGRATIONS.items():
                connection.execute(text(create_sql))

    def _ensure_historical_lookup_columns(self) -> None:
        with self._engine.begin() as connection:
            existing_columns = {
                row[1]
                for row in connection.execute(text("PRAGMA table_info(historical_lookup_reuse_event)"))
            }
            for column_name, migration_sql in self._HISTORICAL_LOOKUP_COLUMN_MIGRATIONS.items():
                if column_name not in existing_columns:
                    connection.execute(text(migration_sql))

    def _ensure_fts5_available(self, connection) -> None:
        """Verify FTS5 extension is available. Fail fast with clear message."""
        try:
            connection.execute(text(
                "CREATE VIRTUAL TABLE IF NOT EXISTS _fts5_check USING fts5(x)"
            ))
            connection.execute(text("DROP TABLE IF EXISTS _fts5_check"))
        except Exception as exc:
            raise RuntimeError(
                "SQLite FTS5 extension is not available. "
                "Pallium requires FTS5 for lexical search. "
                "Python 3.9+ bundles SQLite with FTS5 enabled by default."
            ) from exc

    def _ensure_fts5_table(self) -> None:
        with self._engine.begin() as connection:
            self._ensure_fts5_available(connection)
            connection.execute(text(
                "CREATE VIRTUAL TABLE IF NOT EXISTS lexical_fts USING fts5("
                "text_view, "
                "index_entry_id UNINDEXED, "
                "target_kind UNINDEXED, "
                "target_id UNINDEXED, "
                "text_view_name UNINDEXED, "
                "container_ref UNINDEXED, "
                "tokenize='unicode61 remove_diacritics 2'"
                ")"
            ))

    def _backfill_thread_position(self) -> None:
        """Set thread_position for existing source items that don't have it."""
        with self._engine.begin() as connection:
            needs_backfill = connection.execute(text(
                "SELECT COUNT(*) FROM source_items WHERE thread_position IS NULL LIMIT 1"
            )).scalar()
            if not needs_backfill:
                return
            connection.execute(text(
                "UPDATE source_items SET thread_position = ("
                "  SELECT COUNT(*) FROM source_items s2"
                "  WHERE s2.container_ref = source_items.container_ref"
                "    AND s2.thread_ref = source_items.thread_ref"
                "    AND (s2.created_at < source_items.created_at"
                "         OR (s2.created_at = source_items.created_at AND s2.id <= source_items.id))"
                ") WHERE thread_ref IS NOT NULL AND thread_position IS NULL"
            ))
            connection.execute(text(
                "UPDATE source_items SET thread_position = 1 "
                "WHERE thread_ref IS NULL AND thread_position IS NULL"
            ))

    def _optimize_query_planner_stats(self, engine=None) -> None:
        """Refresh SQLite query-planner statistics at schema-init.

        The planner picks join order and index usage from the stats in
        ``sqlite_stat1``. On a DB that has never had ``ANALYZE`` run, the
        planner falls back to blind heuristics — which, once ``relations``
        grew into the hundreds of thousands of rows, chose a catastrophic
        join order for ``find_latest_checkpoint`` (starting from the huge
        ``relations`` table instead of the selective thread filter:
        ~165 ms → ~18 ms once stats exist).

        ``PRAGMA analysis_limit`` bounds the work so this stays cheap even
        as the DB grows (SQLite samples rather than full-scanning every
        index); ``PRAGMA optimize`` then runs ANALYZE only where the stats
        are stale or missing. Both are no-ops on non-sqlite engines.
        """
        engine = engine or self._engine
        if engine.url.drivername != "sqlite":
            return
        with engine.begin() as connection:
            # Bound the sampling cost; SQLite's own recommended value.
            connection.execute(text("PRAGMA analysis_limit=400"))
            connection.execute(text("PRAGMA optimize"))


def insert_lexical_fts_row(
    session: Session,
    *,
    index_entry_id: str,
    target_kind: str,
    target_id: str,
    text_view: str,
    text_view_name: str | None,
    container_ref: str | None,
) -> None:
    """Insert a single row into the lexical_fts FTS5 virtual table."""
    session.execute(
        text(
            "INSERT INTO lexical_fts"
            "(text_view, index_entry_id, target_kind, target_id, text_view_name, container_ref) "
            "VALUES (:text_view, :index_entry_id, :target_kind, :target_id, :text_view_name, :container_ref)"
        ),
        {
            "text_view": text_view,
            "index_entry_id": index_entry_id,
            "target_kind": target_kind,
            "target_id": target_id,
            "text_view_name": text_view_name,
            "container_ref": container_ref,
        },
    )
