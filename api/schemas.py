from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from core.relay import RELAY_DEFAULT_EXPIRY_SECONDS, RELAY_MESSAGE_MAX_CHARS
from core.visibility import Visibility
from core.models import MemoryTargetScope


ArtifactKind = Literal["message", "assistant_output", "tool_use_summary", "todo_snapshot", "notification", "note"]
ProcessingStatus = Literal["pending", "processing", "completed", "skipped", "failed"]
TurnKind = Literal["new_thread", "same_thread", "same_thread_continuation", "resumed_session", "new_session"]


class VisibilityContextModel(BaseModel):
    kind: Visibility
    id: str | None = None

    @model_validator(mode="after")
    def normalize_scope_id(self) -> VisibilityContextModel:
        if self.kind != "container":
            self.id = None
        return self


class RuntimeContextModel(BaseModel):
    turn_kind: TurnKind | None = None
    session_has_sufficient_local_context: bool | None = None
    evidence_request: bool | None = None


class ItemCreateRequest(BaseModel):
    source_type: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    content_type: str = Field(min_length=1)
    content: str = Field(min_length=1)
    metadata: dict[str, Any] | None = None
    use_case: str | None = None
    occurred_at: datetime | None = None
    actor_ref: str | None = None
    agent_ref: str | None = None
    role: str | None = None
    container_ref: str | None = None
    thread_ref: str | None = None
    source_ref: str | None = None
    artifact_kind: ArtifactKind | None = None
    visibility: Visibility | VisibilityContextModel | None = None
    source_turn_id: str | None = Field(default=None, min_length=1, max_length=512)
    relay_name: str | None = Field(default=None, min_length=1, max_length=32)
    relay_attribution_state: Literal["named", "unnamed", "unavailable", "unknown"] = "unknown"

    def visibility_kind(self) -> str | None:
        if isinstance(self.visibility, VisibilityContextModel):
            return self.visibility.kind
        return self.visibility


class ItemCreateResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    source_item_id: str
    memory_object_ids: list[str]
    relation_ids: list[str]
    index_entry_ids: list[str]
    processing_status: ProcessingStatus
    processing_attempts: int
    processing_error: str | None = None
    work_ref_metadata: dict[str, Any] | None = None


class MemoryProvenanceResponse(BaseModel):
    memory_object_id: str
    memory_kind: str
    source_item_ids: list[str] = Field(default_factory=list)
    superseded_memory_ids: list[str] = Field(default_factory=list)


class ProcessingStatusResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    source_item_id: str
    use_case: str | None = None
    processing_status: ProcessingStatus
    processing_attempts: int
    processing_claimed_at: datetime | None = None
    processing_completed_at: datetime | None = None
    processing_error: str | None = None
    memory_object_ids: list[str]
    relation_ids: list[str]
    index_entry_ids: list[str]
    failure_category: str | None = None
    memory_object_types: list[str] = Field(default_factory=list)
    thread_rebuild_requested: bool = False
    thread_rebuild_completed: bool = False
    produced_memory_provenance: list[MemoryProvenanceResponse] = Field(default_factory=list)


class QueryRequest(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def mask_invalid_exact_work_refs(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("trigger_origin") == "agent_pull_work":
            refs = data.get("work_refs")
            if refs is not None and (
                not isinstance(refs, list)
                or any(not isinstance(ref, str) for ref in refs)
            ):
                return {**data, "work_refs": ["\x00"]}
        return data

    text: str = Field(min_length=0)
    defer_delivery: bool = False
    limit: int = Field(default=5, ge=1, le=50)
    source_type: str | None = None
    role: str | None = None
    artifact_kind: ArtifactKind | None = None
    container_ref: str | None = None
    thread_ref: str | None = None
    active_session_ref: str | None = None
    request_source_item_id: str | None = None
    actor_ref: str | None = None
    work_refs: list[str] | None = None
    relay_name: str | None = Field(default=None, min_length=1, max_length=32)
    visibility: Visibility | VisibilityContextModel | None = None
    runtime_context: RuntimeContextModel | None = None
    # Phase 4 (2026-06-27): opaque label identifying which deterministic
    # trigger fired this query. Validated server-side against a known
    # token set; None means "legacy / proactive default." See
    # docs/specs/2026-06-27-injection-policy-abstention.md.
    trigger_origin: str | None = None
    # Source-only history search (vNext P1): when true, rank raw source turns
    # (source_hit) on their own — memory objects never occupy result slots —
    # and skip the memory injection/abstention path (should_inject=False,
    # empty injectable_blocks). Default false = normal proactive query.
    source_only: bool = False

    @model_validator(mode="after")
    def validate_history_blank(self) -> QueryRequest:
        # Exact-work validation runs in the route so secret-bearing invalid
        # references are rejected without Pydantic echoing the request body.
        if not self.text.strip() and self.trigger_origin != "agent_pull_work":
            raise ValueError("text must be non-empty")
        if self.relay_name is not None and not self.source_only:
            raise ValueError("relay_name is supported only for source-only History search")
        if self.relay_name is not None:
            from core.relay import validate_alias
            try:
                self.relay_name = validate_alias(self.relay_name)
            except ValueError:
                raise ValueError("invalid relay_name") from None
        return self

    def visibility_kind(self) -> str | None:
        if isinstance(self.visibility, VisibilityContextModel):
            return self.visibility.kind
        return self.visibility


class HistoryDiagnosticRequester(BaseModel):
    model_config = ConfigDict(extra="forbid")

    container_ref: str = Field(min_length=1, max_length=512)
    active_session_ref: str = Field(min_length=1, max_length=512)
    visibility: Visibility


class HistoryDiagnosticSourceFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_type: str | None = Field(default=None, min_length=1, max_length=128)
    role: str | None = Field(default=None, min_length=1, max_length=64)
    artifact_kind: ArtifactKind | None = None
    actor_ref: str | None = Field(default=None, min_length=1, max_length=512)
    source_thread_ref: str | None = Field(default=None, min_length=1, max_length=512)
    work_refs: list[str] = Field(default_factory=list, max_length=50)
    request_source_item_id: str | None = Field(default=None, min_length=1, max_length=512)


class HistoryDiagnosticCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: str = Field(
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9._:-]+$",
    )
    text: str = Field(min_length=1, max_length=16_384)
    limit: int = Field(default=5, ge=1, le=50)
    requester: HistoryDiagnosticRequester
    source_filters: HistoryDiagnosticSourceFilters = Field(
        default_factory=HistoryDiagnosticSourceFilters
    )


class HistoryDiagnosticReadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requester: HistoryDiagnosticRequester


class HistoryDiagnosticResponse(BaseModel):
    diagnostic_id: str
    outcome: Literal["ok", "valid_empty"]
    trace: dict[str, Any]

class EvidenceResponse(BaseModel):
    source_item_id: str
    source_type: str
    source_id: str
    occurred_at: datetime | None = None
    actor_ref: str | None = None
    agent_ref: str | None = None
    role: str | None = None
    container_ref: str | None = None
    thread_ref: str | None = None
    source_ref: str | None = None
    artifact_kind: ArtifactKind | None = None
    visibility: str = "private"


class HistoricalGuidanceUpdateResponse(BaseModel):
    outdated_memory_object_id: str
    memory_type: str
    status: str
    replacement_status: str
    current_memory_object_id: str | None = None
    current_text: str | None = None
    current_text_truncated: bool = False
    current_recorded_at: datetime | None = None


class QueryResultResponse(BaseModel):
    result_id: str | None = None
    result_kind: str
    score: float
    evidence: list[EvidenceResponse]
    memory_object_id: str | None = None
    type: str | None = None
    payload: dict[str, Any] | None = None
    source_item_id: str | None = None
    source_type: str | None = None
    source_id: str | None = None
    excerpt: str | None = None
    occurred_at: datetime | None = None
    recorded_at: datetime | None = None
    recorded_at_source: str | None = None
    historical_updates: list[HistoricalGuidanceUpdateResponse] = Field(default_factory=list)
    historical_updates_omitted: int = 0
    actor_ref: str | None = None
    agent_ref: str | None = None
    role: str | None = None
    container_ref: str | None = None
    thread_ref: str | None = None
    source_ref: str | None = None
    artifact_kind: ArtifactKind | None = None
    visibility: str = "private"
    retrieval_source: str | None = None
    relay_name: str | None = None
    relay_attribution_state: Literal["named", "unnamed", "unavailable", "unknown"] = "unknown"
    # Source-only search: 1-based rank within the source-only page; None otherwise.
    raw_rank: int | None = None
    work_refs: list[str] = Field(default_factory=list)


class InjectableBlockResponse(BaseModel):
    result_id: str
    block_type: str
    title: str
    text: str
    memory_type: str | None = None
    memory_object_id: str | None = None
    expand_available: bool = False
    evidence: list[EvidenceResponse] = Field(default_factory=list)


class QueryResponse(BaseModel):
    results: list[QueryResultResponse]
    should_inject: bool
    decision_reason: str
    injectable_blocks: list[InjectableBlockResponse] = Field(default_factory=list)
    # vNext P0 (design 015): stable id for this lookup, linking the call to
    # its recorded exposures and follow-up in the measurement event chain.
    # Precedence:
    #   - source_only search → the minted historical lookup_event_id (persisted
    #     UNCONDITIONALLY to historical_lookup_reuse_event, independent of
    #     query-audit logging). This id wins even when audit logging is on.
    #   - otherwise → the persisted query_audit_log row id when a row was
    #     written for this call; None otherwise (audit logging disabled, or an
    #     endpoint that does not persist a row).
    # Additive and non-breaking.
    lookup_event_id: str | None = None
    delivery_attempt_id: str | None = None
    incomplete_attribution: bool = False


class MemoryEvidenceItemResponse(BaseModel):
    source_item_id: str
    source_type: str
    source_id: str
    content: str
    role: str | None = None
    actor_ref: str | None = None
    occurred_at: datetime | None = None
    thread_ref: str | None = None
    artifact_kind: ArtifactKind | None = None


class MemoryExpandResponse(BaseModel):
    memory_object_id: str
    payload: dict | None = None
    items: list[MemoryEvidenceItemResponse]
    # Phase 5b (2026-06-28): per-type text view the usage-audit populator
    # should compare against the assistant's response. Uses the same per-
    # type field map as the embedding text view (single source of truth for
    # "what counts as memory content"). None when the memory type has no
    # per-type text view or no fields are populated.
    match_text: str | None = None


class SourceContextItemResponse(BaseModel):
    """One raw turn in a source-context expansion (anchor or a neighbor)."""
    source_item_id: str
    source_type: str
    source_id: str
    content: str
    role: str | None = None
    actor_ref: str | None = None
    occurred_at: datetime | None = None
    recorded_at: datetime
    recorded_at_source: str
    historical_updates: list[HistoricalGuidanceUpdateResponse] = Field(default_factory=list)
    historical_updates_omitted: int = 0
    thread_ref: str | None = None
    artifact_kind: ArtifactKind | None = None
    thread_position: int | None = None
    is_anchor: bool = False


class SupportedMemoryResponse(BaseModel):
    """A derived memory a source turn supports (opt-in, pointer only)."""
    memory_object_id: str
    type: str
    visibility: str = "private"


class SourceContextResponse(BaseModel):
    # vNext P1 (design 015): bounded neighborhood of raw turns around an anchor.
    source_item_id: str
    items: list[SourceContextItemResponse]  # anchor + neighbors, chronological; anchor flagged
    # Derived memories the anchor supports — present only when explicitly
    # requested (include_supported_memories=true); never mixed into `items`.
    supported_memories: list[SupportedMemoryResponse] | None = None
    # Echoed link back to the lookup that produced the anchor id (measurement
    # event chain). Not persisted here — persistence belongs to the deferred
    # exposed-source-ids audit; expansions are not lookups.
    parent_lookup_id: str | None = None
    delivery_attempt_id: str | None = None
    # Navigation only: first eligible following message omitted by the budget.
    next_source_item_id: str | None = None


class HistoricalDeliveryItem(BaseModel):
    source_item_id: str = Field(min_length=1)
    role: Literal["search_match", "anchor", "neighbor"]


class HistoricalDeliveryRequest(BaseModel):
    items: list[HistoricalDeliveryItem] = Field(default_factory=list)


class QueryTraceFiltersResponse(BaseModel):
    source_type: str | None = None
    role: str | None = None
    artifact_kind: ArtifactKind | None = None
    container_ref: str | None = None
    thread_ref: str | None = None
    actor_ref: str | None = None
    work_refs: list[str] = Field(default_factory=list)


class RetrievalTraceHitResponse(BaseModel):
    target_kind: str
    target_id: str
    index_entry_id: str
    index_type: str
    text_view_name: str
    score: float
    matched_tokens: list[str]
    provider_name: str | None = None
    provider_version: str | None = None


class RetrievalStageTraceResponse(BaseModel):
    stage_name: str
    candidate_hits_considered: int
    candidate_hits: list[RetrievalTraceHitResponse]
    selected_hits: list[RetrievalTraceHitResponse]
    candidate_hits_before_visibility: int | None = None
    candidate_hits_after_visibility: int | None = None


class QueryTraceVisibilityExclusionResponse(BaseModel):
    reason: str
    count: int


class QueryTraceVisibilityResponse(BaseModel):
    query_visibility: str | None = None
    query_container_ref: str | None = None
    excluded_candidates: list[QueryTraceVisibilityExclusionResponse] = Field(default_factory=list)
    fail_closed_reason: str | None = None


class FusionTraceHitResponse(BaseModel):
    result_id: str
    rrf_score: float
    rrf_rank: int
    fused_score: int
    lexical_rank: int | None = None
    vector_rank: int | None = None
    retrieval_source: str


class FusionStageTraceResponse(BaseModel):
    stage_name: str
    k: int
    rrf_score_scale: int
    lexical_candidate_count: int
    vector_candidate_count: int
    fused_candidate_count: int
    both_sources_count: int
    selected_count: int
    lexical_weight: float = 1.0
    vector_weight: float = 1.0
    hits: list[FusionTraceHitResponse]


class QueryTraceResponse(BaseModel):
    query_text: str
    query_tokens: list[str]
    limit: int
    filters: QueryTraceFiltersResponse | None = None
    requested_filters: QueryTraceFiltersResponse | None = None
    filter_scope_relaxed: bool = False
    filter_scope_reason: str | None = None
    stages: list[RetrievalStageTraceResponse]
    routing: dict[str, Any] | None = None
    visibility: QueryTraceVisibilityResponse | None = None
    result_summary: dict[str, Any] | None = None
    fusion_trace: FusionStageTraceResponse | None = None


class QueryDebugResponse(QueryResponse):
    # vNext P0 (design 015): /query/debug does not persist an audit row, so the
    # inherited `lookup_event_id` is always None here.
    trace: QueryTraceResponse
    # Phase 4A (design 014): workstream id of the query item, if assigned.
    # Per-candidate workstream ids are surfaced via the audit log; this field
    # is the row-level diagnostic equivalent for /query/debug.
    query_workstream_id: str | None = None
    # Per-candidate workstream ids, keyed by memory_object_id. Populated on a
    # best-effort basis from the ``memory_workstreams`` table.
    candidate_workstream_ids: dict[str, str] = Field(default_factory=dict)


class ItemAndQueryRequest(BaseModel):
    source_type: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    content_type: str = Field(min_length=1)
    content: str = Field(min_length=1)
    metadata: dict[str, Any] | None = None
    use_case: str | None = None
    occurred_at: datetime | None = None
    actor_ref: str | None = None
    agent_ref: str | None = None
    role: str | None = None
    container_ref: str | None = None
    thread_ref: str | None = None
    source_ref: str | None = None
    artifact_kind: ArtifactKind | None = None
    visibility: Visibility | VisibilityContextModel | None = None
    source_turn_id: str | None = Field(default=None, min_length=1, max_length=512)
    relay_name: str | None = Field(default=None, min_length=1, max_length=32)
    relay_attribution_state: Literal["named", "unnamed", "unavailable", "unknown"] = "unknown"
    query_text: str | None = None
    query_limit: int = Field(default=5, ge=1, le=50)
    query_actor_ref: str | None = None
    work_refs: list[str] | None = None
    runtime_context: RuntimeContextModel | None = None
    # Phase 4 (2026-06-27): opaque trigger label for the query side of
    # the combined ingest-and-query call. Same semantics as
    # QueryRequest.trigger_origin.
    query_trigger_origin: str | None = None

    def visibility_kind(self) -> str | None:
        if isinstance(self.visibility, VisibilityContextModel):
            return self.visibility.kind
        return self.visibility


class ItemAndQueryResponse(BaseModel):
    source_item_id: str
    results: list[QueryResultResponse]
    should_inject: bool
    decision_reason: str
    injectable_blocks: list[InjectableBlockResponse] = Field(default_factory=list)
    # vNext P0 (design 015): see QueryResponse.lookup_event_id.
    lookup_event_id: str | None = None
    work_ref_metadata: dict[str, Any] | None = None


class ItemAndQueryDebugResponse(BaseModel):
    source_item_id: str
    results: list[QueryResultResponse]
    should_inject: bool
    decision_reason: str
    injectable_blocks: list[InjectableBlockResponse] = Field(default_factory=list)
    trace: QueryTraceResponse
    # vNext P0 (design 015): see QueryResponse.lookup_event_id. This endpoint
    # persists an audit row when query-audit logging is enabled, so the id is
    # non-null in that case (None otherwise).
    lookup_event_id: str | None = None


class QueueHealthReasonCountResponse(BaseModel):
    reason: str
    count: int


class LeasedSourceItemResponse(BaseModel):
    source_item_id: str
    use_case: str | None = None
    processing_claimed_by: str | None = None
    processing_claimed_at: datetime | None = None
    processing_lease_expires_at: datetime | None = None


class LeasedThreadScopeResponse(BaseModel):
    scope_key: str
    use_case: str
    container_ref: str
    thread_ref: str | None = None
    visibility: str = "private"
    processing_claimed_by: str | None = None
    processing_claimed_at: datetime | None = None
    processing_lease_expires_at: datetime | None = None


class RecentFailureResponse(BaseModel):
    source_item_id: str
    use_case: str | None = None
    failure_category: str | None = None
    processing_error: str | None = None
    processing_attempts: int
    processing_completed_at: datetime | None = None


class RetentionHealthResponse(BaseModel):
    enabled: bool
    last_run_started_at: datetime | None = None
    last_run_completed_at: datetime | None = None
    last_deleted_source_items: int = 0
    last_deleted_memory_objects: int = 0
    last_deleted_relations: int = 0
    last_deleted_index_entries: int = 0
    last_stripped_debug_metadata: int = 0
    last_skipped_protected_source_items: int = 0


class QueueHealthResponse(BaseModel):
    status_counts: dict[str, int]
    status_counts_24h: dict[str, int] = Field(default_factory=dict)
    oldest_pending_age_seconds: int | None = None
    pending_without_use_case_count: int
    unclaimable_pending_counts: list[QueueHealthReasonCountResponse] = Field(default_factory=list)
    leased_source_items: list[LeasedSourceItemResponse] = Field(default_factory=list)
    leased_thread_scopes: list[LeasedThreadScopeResponse] = Field(default_factory=list)
    recent_failures: list[RecentFailureResponse] = Field(default_factory=list)
    retention: RetentionHealthResponse


class RetryFailedProcessingRequest(BaseModel):
    failure_category: str = Field(min_length=1, max_length=64)
    limit: int = Field(default=1000, ge=1, le=1000)


class RetryFailedProcessingResponse(BaseModel):
    source_items: int
    package_tasks: int


class FlagMemoryRequest(BaseModel):
    target_scope: MemoryTargetScope | None = None
    reason: str = Field(min_length=1)
    source_ref: str = Field(min_length=1)
    immediate: bool = False


class FlagMemoryResponse(BaseModel):
    memory_object_id: str
    flag_count: int
    unique_sources: int
    suppressed: bool


class MemoryFeedbackRequest(BaseModel):
    target_scope: MemoryTargetScope | None = None
    rating: Literal["relevant", "not_relevant"]
    reason: str | None = None
    query_context: str | None = None
    query_audit_log_id: str | None = None
    rater_ref: str | None = None
    thread_ref: str | None = None
    container_ref: str | None = None


class MemoryFeedbackResponse(BaseModel):
    memory_object_id: str
    rating: str
    recorded: bool


# Phase 5 (2026-06-27): per-injected-block usage telemetry.
# See docs/specs/2026-06-27-injection-policy-abstention.md.

class MemoryUsageAuditRowResponse(BaseModel):
    id: str
    query_audit_log_id: str
    memory_object_id: str
    memory_type: str | None = None
    container_ref: str | None = None
    thread_ref: str | None = None
    trigger_origin: str | None = None
    referenced_in_next_turn: bool | None = None
    reference_kind: str | None = None
    observation_window_turns: int | None = None
    created_at: datetime | None = None
    populated_at: datetime | None = None


class MemoryUsageAuditListResponse(BaseModel):
    rows: list[MemoryUsageAuditRowResponse]


_REFERENCE_KIND_VALUES: tuple[str, ...] = (
    "id_quote",
    "verbatim_snippet",
    "entity_match",
)


class MemoryUsageAuditUpdateRequest(BaseModel):
    referenced_in_next_turn: bool
    # reference_kind is required when referenced_in_next_turn is True;
    # validated server-side. When False (no reference), kind is None.
    reference_kind: str | None = None
    observation_window_turns: int | None = None


class MemoryUsageAuditUpdateResponse(BaseModel):
    audit_row_id: str
    updated: bool   # False if already populated (no-op) or row not found


# ── W3 explicit memory-write tools ─────────────────────────────────
# See docs/specs/2026-07-01-milestone-shaped-memory-contract.md §W3.
# These schemas back the pallium_remember / pallium_correct /
# pallium_supersede / pallium_forget / pallium_record_outcome MCP tools.
# Validation happens here at the API boundary (Invariant 1 discipline).

# Enum of memory origins recorded by the explicit-write path.
_ORIGIN_LITERALS = Literal["agent_explicit", "agent_inferred", "user_requested"]

# Bounded text lengths to prevent unbounded prompt-injection / storage bloat.
_MAX_MEMORY_TEXT_CHARS = 10_000
_MAX_REASON_CHARS = 500


class RememberMemoryRequest(BaseModel):
    """pallium_remember(text, type, ...): durable fact write.

    `type` names a registered memory type (decision, investigation_outcome,
    constraint_memory, operational_fact, etc). The service validates the
    type is registered before writing.

    `confidence` is stored for audit only. Invariant 1: it is NEVER used
    for retrieval ranking. Values >1.0 are rejected as they suggest the
    caller misunderstands the field.
    """
    text: str = Field(min_length=1, max_length=_MAX_MEMORY_TEXT_CHARS)
    type: str = Field(min_length=1)
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    evidence: list[str] | None = Field(default=None, max_length=5)
    container_ref: str = Field(min_length=1)
    actor_ref: str = Field(min_length=1)
    thread_ref: str | None = Field(default=None, min_length=1)
    agent_ref: str | None = Field(default=None, min_length=1)
    visibility: Literal["private", "container", "global"]
    origin_session_id: str | None = Field(default=None, min_length=1, json_schema_extra={"deprecated": True})
    origin_agent_id: str | None = Field(default=None, min_length=1, json_schema_extra={"deprecated": True})

    @model_validator(mode="after")
    def populate_deprecated_provenance(self):
        if self.thread_ref is None:
            self.thread_ref = self.origin_session_id
        elif self.origin_session_id is not None and self.thread_ref != self.origin_session_id:
            raise ValueError("thread_ref and origin_session_id must match")
        if self.agent_ref is None:
            self.agent_ref = self.origin_agent_id
        elif self.origin_agent_id is not None and self.agent_ref != self.origin_agent_id:
            raise ValueError("agent_ref and origin_agent_id must match")
        if self.thread_ref is None or self.agent_ref is None:
            raise ValueError("thread_ref and agent_ref are required")
        return self


class RememberMemoryResponse(BaseModel):
    memory_object_id: str
    origin: _ORIGIN_LITERALS
    created_at: datetime


class CorrectMemoryRequest(BaseModel):
    """pallium_correct: in-place fix of a wrong memory.

    Use when the memory is partially wrong (extraction was incomplete or
    mislabeled). For fully-obsolete memories, use pallium_supersede
    instead — that keeps the old memory in the audit chain and creates a
    new one.
    """
    target_scope: MemoryTargetScope | None = None
    corrected_text: str = Field(min_length=1, max_length=_MAX_MEMORY_TEXT_CHARS)
    reason: str = Field(
        min_length=1,
        max_length=_MAX_REASON_CHARS,
        description="Why the correction is needed. Include a note about the prior evidence.",
    )


class CorrectMemoryResponse(BaseModel):
    memory_object_id: str
    corrected: bool  # True on success; false if the memory is not active


class SupersedeMemoryRequest(BaseModel):
    """pallium_supersede: explicit supersession — new memory replaces old.

    Both memories persist. The old one is marked lifecycle='superseded'
    and gets a pointer to the new one via superseded_by_id. Retrieval
    hides superseded rows by default; retrospective queries opt in.
    """
    target_scope: MemoryTargetScope | None = None
    new_text: str = Field(min_length=1, max_length=_MAX_MEMORY_TEXT_CHARS)
    supersedes_id: str = Field(min_length=1)
    reason: str | None = Field(default=None, max_length=_MAX_REASON_CHARS)
    # The new memory may keep the old memory's type; creation scope is always explicit.
    type: str | None = None
    container_ref: str = Field(min_length=1)
    actor_ref: str = Field(min_length=1)
    thread_ref: str | None = Field(default=None, min_length=1)
    agent_ref: str | None = Field(default=None, min_length=1)
    visibility: Literal["private", "container", "global"]
    origin_session_id: str | None = Field(default=None, min_length=1, json_schema_extra={"deprecated": True})
    origin_agent_id: str | None = Field(default=None, min_length=1, json_schema_extra={"deprecated": True})

    @model_validator(mode="after")
    def populate_deprecated_provenance(self):
        if self.thread_ref is None:
            self.thread_ref = self.origin_session_id
        elif self.origin_session_id is not None and self.thread_ref != self.origin_session_id:
            raise ValueError("thread_ref and origin_session_id must match")
        if self.agent_ref is None:
            self.agent_ref = self.origin_agent_id
        elif self.origin_agent_id is not None and self.agent_ref != self.origin_agent_id:
            raise ValueError("agent_ref and origin_agent_id must match")
        if self.thread_ref is None or self.agent_ref is None:
            raise ValueError("thread_ref and agent_ref are required")
        return self


class SupersedeMemoryResponse(BaseModel):
    old_memory_object_id: str
    new_memory_object_id: str
    superseded: bool  # True on success; false only if a concurrent supersession lost


class ForgetMemoryRequest(BaseModel):
    """pallium_forget: soft-delete with tombstone.

    The memory row remains in the database for audit. It's marked
    is_soft_deleted=1 and excluded from default retrieval. Retrospective
    audit queries can still surface it.

    Idempotent: forgetting an already-forgotten memory returns
    forgotten=False without modifying anything.
    """
    target_scope: MemoryTargetScope | None = None
    reason: str = Field(min_length=1, max_length=_MAX_REASON_CHARS)


class ForgetMemoryResponse(BaseModel):
    memory_object_id: str
    forgotten: bool  # False on second call (idempotent)


class ForgetSourceRequest(BaseModel):
    """User-requested forgetting of raw source turns (soft + auditable).

    Distinct from ForgetMemoryRequest (memory objects) and from the TTL
    retention hard-delete. Supply EITHER ``source_item_id`` (forget one turn)
    OR ``container_ref`` (optional ``thread_ref``) for a point-in-time bulk
    forget of that bounded scope. The row + index entries persist; the turn is
    excluded from query ``source_hit``s and expansion. ``actor_ref`` records
    the "who" for audit.

    Idempotent per item: re-forgetting an already-forgotten turn does not
    modify it.
    """
    target_scope: MemoryTargetScope | None = None
    source_item_id: str | None = None
    container_ref: str | None = None
    thread_ref: str | None = None
    reason: str = Field(min_length=1, max_length=_MAX_REASON_CHARS)
    actor_ref: str | None = None


class ForgetSourceResponse(BaseModel):
    count: int  # number of turns newly forgotten (0 if already forgotten)
    source_item_id: str | None = None
    forgotten: bool | None = None  # single-item mode only; False if idempotent no-op
    container_ref: str | None = None
    thread_ref: str | None = None


class RecordOutcomeRequest(BaseModel):
    """pallium_record_outcome: link outcome to a procedure / operational memory.

    Feeds W4 operational-fact memory success/failure counters. Stored
    for audit; NOT used to update retrieval ranking until W4 integration
    testing verifies the contract end-to-end.
    """
    target_scope: MemoryTargetScope | None = None
    procedure_id: str = Field(min_length=1)
    outcome: Literal["success", "failure", "inconclusive"]
    evidence: list[str] | None = Field(default=None, max_length=5)
    note: str | None = Field(default=None, max_length=_MAX_REASON_CHARS)
    container_ref: str = Field(min_length=1)
    actor_ref: str = Field(min_length=1)
    thread_ref: str | None = Field(default=None, min_length=1)
    agent_ref: str | None = Field(default=None, min_length=1)
    visibility: Literal["private", "container", "global"]
    origin_session_id: str | None = Field(default=None, min_length=1, json_schema_extra={"deprecated": True})
    origin_agent_id: str | None = Field(default=None, min_length=1, json_schema_extra={"deprecated": True})

    @model_validator(mode="after")
    def populate_deprecated_provenance(self):
        if self.thread_ref is None:
            self.thread_ref = self.origin_session_id
        elif self.origin_session_id is not None and self.thread_ref != self.origin_session_id:
            raise ValueError("thread_ref and origin_session_id must match")
        if self.agent_ref is None:
            self.agent_ref = self.origin_agent_id
        elif self.origin_agent_id is not None and self.agent_ref != self.origin_agent_id:
            raise ValueError("agent_ref and origin_agent_id must match")
        if self.thread_ref is None or self.agent_ref is None:
            raise ValueError("thread_ref and agent_ref are required")
        return self



class RecordOutcomeResponse(BaseModel):
    procedure_id: str
    outcome: Literal["success", "failure", "inconclusive"]
    recorded: bool


RelayRuntime = Literal["claude-code", "codex", "opencode", "hermes"]


class RelayPendingCandidateResponse(BaseModel):
    delivery_id: str
    state: Literal["pending", "claimed"]
    recipient_endpoint_id: str


class RelayTurnRequest(BaseModel):
    runtime: RelayRuntime
    session_ref: str = Field(min_length=1, max_length=255)
    container_ref: str = Field(min_length=1, max_length=512)
    title: str | None = Field(default=None, min_length=1, max_length=255)
    max_chars: int = Field(default=0, ge=0)
    max_response_chars: int = Field(
        default=0,
        ge=0,
        description="Pre-claim compact-JSON candidate budget; not a transport response-size limit.",
    )
    max_messages: int = Field(default=3, ge=0)
    register_session: bool = True
    structural_work_refs: Any = None
    wake_delivery_id: str | None = Field(
        default=None, pattern=r"^relay-delivery-[0-9a-f]{32}$"
    )
    claim_expires_at_ms: int | None = Field(
        default=None, strict=True, ge=1, le=2**53 - 1,
        description="Optional caller UTC Unix-ms expiry for claim admission, not the claim lease.",
    )
    previous_container_ref: str | None = Field(default=None, min_length=1, max_length=512)
    previous_endpoint_id: str | None = Field(default=None, min_length=1, max_length=128)
    previous_scope_generation: int | None = Field(default=None, ge=0)
    claude_turn_admission: Literal["none"] | None = Field(
        default=None,
        description="Claude Stop hooks with a confirmed idle registration opt out of the post-turn busy stamp.",
    )

    @model_validator(mode="before")
    @classmethod
    def validate_hermes_claim_only(cls, value: Any) -> Any:
        if (
            isinstance(value, dict)
            and value.get("runtime") == "hermes"
            and value.get("wake_delivery_id") is not None
            and value.keys() & {
                "previous_container_ref", "previous_endpoint_id",
                "previous_scope_generation", "structural_work_refs",
                "codex_wake_endpoint_id", "codex_wake_generation",
            }
        ):
            raise ValueError("Hermes exact claims cannot supply scope, work association, or Codex wake authority")
        return value

    @model_validator(mode="after")
    def validate_transition_fields(self):
        values = (self.previous_container_ref, self.previous_endpoint_id, self.previous_scope_generation)
        if any(value is not None for value in values) and not all(value is not None for value in values):
            raise ValueError("previous_container_ref, previous_endpoint_id, and previous_scope_generation are required together")
        if self.claude_turn_admission is not None and self.runtime != "claude-code":
            raise ValueError("claude_turn_admission is supported only for Claude Code")
        if self.wake_delivery_id is not None:
            if self.runtime not in {"codex", "hermes"}:
                raise ValueError("wake_delivery_id is supported only for Codex and Hermes")
            if self.runtime == "hermes" and (
                self.register_session or not 1 <= self.max_messages <= 3
                or not self.max_chars or not self.max_response_chars
            ):
                raise ValueError("Hermes exact claims require registration disabled and bounded budgets")
        return self


class RelayExpectedEndpoint(BaseModel):
    """Optional: refuse the write with 409 unless this session still has exactly this active endpoint."""

    expected_endpoint_id: str | None = Field(default=None, pattern=r"^relay-session-[0-9a-f]{32}$")
    expected_scope_generation: int | None = Field(default=None, ge=0, le=2**63 - 1, strict=True)

    @model_validator(mode="after")
    def validate_expected_endpoint(self):
        if (self.expected_endpoint_id is None) != (self.expected_scope_generation is None):
            raise ValueError("expected_endpoint_id and expected_scope_generation are required together")
        return self

    @model_serializer(mode="wrap")
    def serialize_expected_endpoint(self, serialize):
        data = serialize(self)
        if self.expected_endpoint_id is None:
            data.pop("expected_endpoint_id", None)
            data.pop("expected_scope_generation", None)
        return data


class RelaySessionMutationRequest(RelayExpectedEndpoint):
    runtime: RelayRuntime
    session_ref: str = Field(min_length=1, max_length=255)
    container_ref: str = Field(min_length=1, max_length=512)


class RelayOpenCodeWakeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: Literal["enroll", "poll", "admitted", "terminal", "detach", "context", "issue"]
    session_ref: str = Field(min_length=1, max_length=255)
    container_ref: str = Field(min_length=1, max_length=512)
    endpoint_id: str = Field(pattern=r"^relay-session-[0-9a-f]{32}$")
    scope_generation: int = Field(ge=0, le=2**63 - 1, strict=True)
    native_location: str = Field(min_length=1, max_length=4096)
    owner_id: str = Field(pattern=r"^opencode-owner-[0-9a-f]{32}$")
    generation: int | None = Field(default=None, ge=1, le=2**63 - 1, strict=True)
    delivery_id: str | None = Field(default=None, pattern=r"^relay-delivery-[0-9a-f]{32}$")
    native_input_id: str | None = Field(default=None, pattern=r"^msg_[A-Za-z0-9_-]+$", max_length=128)
    terminal_message_id: str | None = Field(default=None, pattern=r"^msg_[A-Za-z0-9_-]+$", max_length=128)
    max_chars: int = Field(default=2300, ge=1, le=2400, strict=True)
    max_messages: int = Field(default=1, ge=1, le=3, strict=True)
    require_unclaimed: bool | None = Field(default=None, strict=True)
    unsubmitted: bool | None = Field(default=None, strict=True)

    @model_validator(mode="after")
    def validate_wake_snapshot(self):
        if "require_unclaimed" in self.model_fields_set and (
            self.operation != "context" or self.require_unclaimed is not True
        ):
            raise ValueError("require_unclaimed must be true and is supported only for OpenCode context")
        if "unsubmitted" in self.model_fields_set and (
            self.operation != "issue" or self.unsubmitted is not True
        ):
            raise ValueError("unsubmitted must be true and is supported only for OpenCode issue")
        if self.operation != "context" and "max_messages" in self.model_fields_set:
            raise ValueError("max_messages is supported only for OpenCode context")
        snapshot = (self.generation, self.delivery_id, self.native_input_id)
        needed = self.operation in {"admitted", "terminal", "context", "issue"}
        # An enroll may carry a complete settlement proof (snapshot + terminal) for a successor.
        proof = self.operation == "enroll" and self.terminal_message_id is not None
        if (needed or proof) and any(value is None for value in snapshot):
            raise ValueError("this operation requires the complete native wake snapshot")
        if not (needed or proof) and any(value is not None for value in snapshot):
            raise ValueError("this operation does not accept a native wake snapshot")
        if self.terminal_message_id is not None and self.operation not in {"terminal", "enroll"} or (
            self.operation == "terminal" and self.terminal_message_id is None
        ):
            raise ValueError("terminal_message_id is required only for terminal settlement")
        return self

    @model_serializer(mode="wrap")
    def serialize_wake_request(self, serialize):
        data = serialize(self)
        if "require_unclaimed" not in self.model_fields_set:
            data.pop("require_unclaimed", None)
        if "unsubmitted" not in self.model_fields_set:
            data.pop("unsubmitted", None)
        return data


class RelayWorkRefMutationRequest(RelaySessionMutationRequest):
    scope_ref: str
    local_ref: str

class RelaySessionNameRequest(RelaySessionMutationRequest):
    alias: str | None = Field(default=None, min_length=1, max_length=32)
    replace_existing: bool = False


class RelaySendRequest(RelayExpectedEndpoint):
    sender_runtime: RelayRuntime
    sender_session_ref: str = Field(min_length=1, max_length=255)
    recipient: str = Field(min_length=1, max_length=320)
    payload: str = Field(min_length=1, max_length=RELAY_MESSAGE_MAX_CHARS)
    container_ref: str = Field(min_length=1, max_length=512)
    expires_in_seconds: int | None = Field(default=RELAY_DEFAULT_EXPIRY_SECONDS, ge=60, le=604800)
    in_reply_to: str | None = Field(default=None, min_length=1, max_length=128)
    message_id: str | None = Field(default=None, min_length=1, max_length=128)


class RelayReplyRequest(BaseModel):
    delivery_id: str = Field(min_length=1, max_length=128)
    receipt: str | None = Field(default=None, max_length=64)
    payload: str = Field(min_length=1, max_length=RELAY_MESSAGE_MAX_CHARS)
    container_ref: str = Field(min_length=1, max_length=512)
    expires_in_seconds: int | None = Field(default=RELAY_DEFAULT_EXPIRY_SECONDS, ge=60, le=604800)


class RelayAckRequest(BaseModel):
    delivery_id: str = Field(min_length=1, max_length=128)
    claim_token: str = Field(min_length=1, max_length=128)
    container_ref: str = Field(min_length=1, max_length=512)


class RelayActivationResponse(BaseModel):
    contract: Literal["relay-activation/v1"]
    runtime: Literal["codex", "claude-code", "opencode", "hermes", "unknown"]
    platform: Literal["windows", "linux", "macos", "other", "unknown"]
    integration: Literal["codex_queue", "claude_peer", "opencode_queue", "hook_only", "unknown"]
    topology: Literal["existing_session", "none", "unknown"]
    behavior: Literal["busy_queue", "idle_wake", "passive", "unknown"]
    qualification: Literal["qualified", "unqualified", "unknown"]
    qualification_source: Literal["installed_witness", "runtime_registration", "documented_fallback", "none"]
    availability: Literal["ready", "busy", "attempt_inflight", "unreachable", "closed", "unknown"]
    availability_source: Literal["runtime_registration", "durable_reservation", "endpoint_health", "lifecycle", "none"]
    fallback: Literal["next_natural_turn", "none", "unknown"]
    supported_evidence: list[Literal["submission_attempted", "transport_accepted", "payload_admitted"]] = Field(max_length=3)

class RelaySessionResponse(BaseModel):
    endpoint_id: str
    runtime: str
    session_ref: str
    container_ref: str
    title: str | None = None
    alias: str | None = None
    state: str
    destination_health: Literal["active", "unreachable"] | None = None
    first_seen_at: datetime
    last_seen_at: datetime
    closed_at: datetime | None = None
    scope_generation: int = Field(default=0, ge=0)
    activation: RelayActivationResponse | None = None


class RelayWorkRefResponse(BaseModel):
    work_ref: str
    scope_ref: str
    local_ref: str
    origin: Literal["explicit", "structural"]
    position: int | None = None
    created_at: datetime
    updated_at: datetime
    history_guidance: str | None = None


class RelaySessionWorkRefsResponse(BaseModel):
    session: RelaySessionResponse
    work_refs: list[RelayWorkRefResponse]


class RelayWorkRefAttachResponse(BaseModel):
    session: RelaySessionResponse
    attached: RelayWorkRefResponse
    work_refs: list[RelayWorkRefResponse]
    history_guidance: str


class RelayWorkRefDetachResponse(BaseModel):
    session: RelaySessionResponse
    detached: bool
    structural_remains: bool
    work_ref: str
    scope_ref: str
    local_ref: str
    work_refs: list[RelayWorkRefResponse]
    history_guidance: str


class RelayParticipantAssociationResponse(BaseModel):
    work_ref: str
    scope_ref: str
    local_ref: str
    origins: list[Literal["explicit", "structural"]]
    created_at: datetime
    updated_at: datetime

class RelayWorkRefParticipantResponse(RelaySessionResponse):
    state: Literal["active", "unreachable", "closed"]
    lifecycle: Literal["recent", "dormant", "closed"]
    container_ref: str
    association: RelayParticipantAssociationResponse


class RelayWorkRefCountReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope_ref: str
    local_ref: str


class RelayWorkRefCountsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    references: list[RelayWorkRefCountReference] = Field(min_length=1, max_length=200)


class RelayWorkRefCountResponse(RelayWorkRefCountReference):
    participant_count: int = Field(ge=0)
    recent_participant_count: int = Field(ge=0)
    dormant_participant_count: int = Field(ge=0)


class RelayWorkRefCountsResponse(BaseModel):
    contract: Literal["relay-work-ref-counts/v1"]
    as_of: datetime
    recent_seconds: int = Field(gt=0)
    counts: list[RelayWorkRefCountResponse]


class RelayWorkRefParticipantsResponse(BaseModel):
    contract: Literal["relay-session-work-associations/v1"]
    as_of: datetime
    recent_seconds: int = Field(gt=0)
    work_ref: str
    scope_ref: str | None = None
    local_ref: str | None = None
    history_guidance: str
    participants: list[RelayWorkRefParticipantResponse]
    offset: int = Field(ge=0)
    limit: int = Field(ge=1, le=200)

class RelayDeliveryResponse(BaseModel):
    delivery_id: str
    activation: RelayActivationResponse | None = None
    message_id: str
    state: str
    destination_health: Literal["active", "unreachable"] | None = None
    claim_token: str | None = None
    receipt: str | None = None
    recipient_runtime: str
    recipient_session_ref: str
    recipient_endpoint_id: str | None = None
    recipient_container_ref: str | None = None
    sender_runtime: str
    sender_session_ref: str
    sender_endpoint_id: str | None = None
    recipient: str
    payload: str
    payload_offset: int = Field(ge=0)
    payload_total_chars: int = Field(ge=0)
    content_truncated: bool
    next_offset: int | None = Field(default=None, ge=1)
    redacted: bool
    in_reply_to: str | None = None
    created_at: datetime
    expires_at: datetime | None
    claimed_at: datetime | None = None
    lease_expires_at: datetime | None = None
    delivered_at: datetime | None = None
    attempts: int


class RelayTurnResponse(BaseModel):
    session: RelaySessionResponse | None
    deliveries: list[RelayDeliveryResponse]
    has_more: bool
    remaining_count: int = Field(ge=0)
    structural_work_refs_status: Literal["unchanged", "complete", "unavailable"] = "unchanged"
    structural_work_refs_error: str | None = None
    work_refs: list[RelayWorkRefResponse] | None = None
    # Advertised by binding-aware services; old listeners omit it.
    claude_wake_binding: Literal[1] = 1

    @model_validator(mode="after")
    def validate_missing_session(self):
        if self.session is None and (self.deliveries or self.has_more or self.remaining_count):
            raise ValueError("missing Relay session requires an empty result")
        return self


class RelayOpenCodeWakeSnapshot(BaseModel):
    generation: int = Field(ge=1)
    delivery_id: str
    native_input_id: str
    native_location: str
    scope_generation: int = Field(ge=0)
    admitted: bool
    terminal: bool
    retry_exhausted: bool
    unissued: bool


class RelayOpenCodeWakeResponse(RelayTurnResponse):
    session: RelaySessionResponse
    wake: RelayOpenCodeWakeSnapshot | None
    restored: bool
    issue: Literal["granted", "skipped", "legacy", "unreleased"] | None = None
    wait_token: str | None = None  # enroll only: authorizes this owner's wake wait


class RelayOpenCodeWaitRequest(BaseModel):
    owner_id: str = Field(pattern=r"^opencode-owner-[0-9a-f]{32}$")
    wait_token: str = Field(min_length=16, max_length=128)
    timeout_seconds: float = Field(default=25.0, ge=1.0, le=25.0)


class RelayOpenCodeWaitResponse(BaseModel):
    endpoint_ids: list[str]


class RelayMessageResponse(BaseModel):
    message_id: str
    sender_runtime: str
    sender_session_ref: str
    sender_endpoint_id: str | None = None
    recipient: str
    payload: str
    payload_offset: int = Field(ge=0)
    payload_total_chars: int = Field(ge=0)
    content_truncated: bool
    next_offset: int | None = Field(default=None, ge=1)
    redacted: bool
    in_reply_to: str | None = None
    created_at: datetime
    expires_at: datetime | None
    deliveries: list[RelayDeliveryResponse]


class RelayTraceEventResponse(BaseModel):
    sequence: int = Field(ge=1)
    attempt_id: str
    delivery_id: str | None = None
    shared: bool
    stage: Literal["prepared", "associated", "completed"]
    outcome: Literal["accepted", "deferred", "uncertain", "failed"] | None = None
    reason: str | None = None
    evidence: list[
        Literal["submission_attempted", "transport_accepted", "payload_admitted"]
    ] | None = None
    native_retry_safe: bool | None = None
    destination_health_update: Literal["unreachable"] | None = None
    scope_generation: int | None = Field(default=None, ge=0)
    recorded_at: datetime


class RelayTraceDeliverySnapshotResponse(BaseModel):
    delivery_id: str
    state: str
    stored_state: str
    attempts: int = Field(ge=0)
    claimed_at: datetime | None = None
    lease_expires_at: datetime | None = None
    delivered_at: datetime | None = None
    recipient_runtime: str
    recipient_session_ref: str
    recipient_endpoint_id: str | None = None
    recipient_container_ref: str | None = None
    recipient_endpoint_state: str | None = None
    trace_version: int | None = Field(default=None, ge=1)
    trace_truncated: bool
    trace_pruned: bool


class RelayDeliveryTraceResponse(BaseModel):
    contract: Literal["relay-delivery-trace/v1"]
    message_id: str
    events: list[RelayTraceEventResponse]
    delivery_snapshots: list[RelayTraceDeliverySnapshotResponse]
    next_sequence: int = Field(ge=0)
    as_of_sequence: int = Field(ge=0)
    has_more: bool
    completeness: Literal["best_effort"]
    legacy: bool
    absent: bool
    truncated: bool
    pruned: bool
    gap: bool
    explanation: str


class RelayAckResponse(BaseModel):
    delivery_id: str
    state: str
    delivered_at: datetime
    already_delivered: bool = False


class RelayMcpAckRequest(BaseModel):
    delivery_id: str = Field(min_length=1, max_length=128)
    receipt: str = Field(min_length=1, max_length=64)
    container_ref: str = Field(min_length=1, max_length=512)
