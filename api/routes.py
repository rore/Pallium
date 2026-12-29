from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import re
import time
from asyncio import CancelledError
from collections.abc import Awaitable
from threading import Lock
from typing import Any, Callable

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import ValidationError

from api.schemas import (
    RelayAckRequest,
    RelayAckResponse,
    RelayMcpAckRequest,
    RelayMessageResponse,
    RelayPendingCandidateResponse,
    RelayRuntime,
    RelayDeliveryTraceResponse,
    RelayReplyRequest,
    RelaySendRequest,
    RelaySessionMutationRequest,
    RelaySessionWorkRefsResponse,
    RelayWorkRefAttachResponse,
    RelayWorkRefDetachResponse,
    RelayWorkRefMutationRequest,
    RelayWorkRefParticipantsResponse,
    RelayWorkRefCountsRequest,
    RelayWorkRefCountsResponse,
    RelaySessionNameRequest,
    RelaySessionResponse,
    RelayTurnRequest,
    RelayTurnResponse,
    RelayOpenCodeWakeRequest,
    RelayOpenCodeWaitRequest,
    RelayOpenCodeWaitResponse,
    RelayOpenCodeWakeResponse,
    CorrectMemoryRequest,
    CorrectMemoryResponse,
    FlagMemoryRequest,
    FlagMemoryResponse,
    ForgetMemoryRequest,
    ForgetMemoryResponse,
    ForgetSourceRequest,
    ForgetSourceResponse,
    HistoricalGuidanceUpdateResponse,
    HistoryDiagnosticCreateRequest,
    HistoryDiagnosticReadRequest,
    HistoryDiagnosticResponse,
    HistoricalDeliveryRequest,
    SourceContextItemResponse,
    SourceContextResponse,
    SupportedMemoryResponse,
    ItemAndQueryDebugResponse,
    ItemAndQueryRequest,
    ItemAndQueryResponse,
    ItemCreateRequest,
    ItemCreateResponse,
    InjectableBlockResponse,
    MemoryEvidenceItemResponse,
    MemoryExpandResponse,
    MemoryFeedbackRequest,
    MemoryFeedbackResponse,
    MemoryUsageAuditListResponse,
    MemoryUsageAuditRowResponse,
    MemoryUsageAuditUpdateRequest,
    MemoryUsageAuditUpdateResponse,
    _REFERENCE_KIND_VALUES,
    ProcessingStatusResponse,
    QueryDebugResponse,
    QueryRequest,
    QueryResponse,
    QueueHealthResponse,
    RetryFailedProcessingRequest,
    RetryFailedProcessingResponse,
    RecordOutcomeRequest,
    RecordOutcomeResponse,
    RememberMemoryRequest,
    RememberMemoryResponse,
    SupersedeMemoryRequest,
    SupersedeMemoryResponse,
)
from core.claude_wake import ClaudeWakeRegistry
from core.codex_wake import CodexWakeReservation, _relay_snapshot_timings
from core.container_ref import canonicalize_container_ref, validate_explicit_container_ref
from core.history_presentation import compact_history
from core.errors import HistoryDiagnosticConflictError, HistoryDiagnosticCorruptError, ImmediateTransactionBusyError, LookupRequestLinkError, SourceTurnSnapshotConflictError, SupersessionConflictError, _relay_writer_context, _relay_writer_observation, _relay_request_writer_observation
from core.relay import (
    RELAY_MESSAGE_MAX_CHARS, OpenCodeWakeCustodyError, RelayConflictError, RelayNotFoundError, RelayService,
    RelayUnavailableError,
)
from core.models import FusionStageTrace, FusionTraceHit, InjectableBlock, QueryResultItem, QueryRuntimeContext, QueryTrace, RetrievalStageTrace, RetrievalTraceHit, new_id, utc_now
from core.service import PalliumService, _sanitize_work_ref_metadata
from core.visibility import QueryVisibilityTrace, Visibility, VisibilityExclusion


def _normalize_query_work_refs(raw: list[str] | None) -> tuple[str, ...]:
    if not raw:
        return ()
    from core.work_ref import _normalize_work_ref
    return tuple(ref for ref in (
        _normalize_work_ref(r) for r in raw
    ) if ref is not None)


def _work_ref_response_metadata(metadata: dict[str, Any] | None) -> dict[str, Any] | None:
    sanitized = _sanitize_work_ref_metadata(metadata)
    if not isinstance(sanitized, dict):
        return None
    keys = (
        "pallium_relay_work_refs_status",
        "pallium_work_refs",
        "pallium_work_refs_omitted",
        "pallium_work_refs_omitted_registry",
        "pallium_work_refs_diagnostics",
    )
    result = {key: sanitized[key] for key in keys if key in sanitized}
    return result or None


def _validated_query_work_refs(request: QueryRequest) -> tuple[str, ...]:
    normalized = _normalize_query_work_refs(request.work_refs)
    if request.trigger_origin != "agent_pull_work":
        return normalized

    from core.work_ref import work_refs_from_metadata

    safe = work_refs_from_metadata({"pallium_work_refs": request.work_refs})
    if not request.source_only or len(request.work_refs or []) != 1 or len(safe) != 1:
        raise HTTPException(
            status_code=422,
            detail="exact work search requires one valid work_ref",
        )
    return safe


def _deserialize_runtime_context(payload) -> QueryRuntimeContext | None:
    if payload is None:
        return None
    return QueryRuntimeContext(
        turn_kind=payload.turn_kind,
        session_has_sufficient_local_context=payload.session_has_sufficient_local_context,
        evidence_request=payload.evidence_request,
    )


def _serialize_evidence(evidence) -> dict[str, object]:
    return {
        "source_item_id": evidence.source_item_id,
        "source_type": evidence.source_type,
        "source_id": evidence.source_id,
        "occurred_at": evidence.occurred_at,
        "actor_ref": evidence.actor_ref,
        "agent_ref": evidence.agent_ref,
        "role": evidence.role,
        "container_ref": evidence.container_ref,
        "thread_ref": evidence.thread_ref,
        "source_ref": evidence.source_ref,
        "artifact_kind": evidence.artifact_kind,
        "visibility": evidence.visibility,
    }


def _serialize_result(item: QueryResultItem) -> dict[str, object]:
    return {
        "result_id": item.result_id,
        "result_kind": item.result_kind,
        "score": item.score,
        "evidence": [_serialize_evidence(evidence) for evidence in item.evidence],
        "memory_object_id": item.memory_object_id,
        "type": item.type,
        "payload": item.payload,
        "source_item_id": item.source_item_id,
        "source_type": item.source_type,
        "source_id": item.source_id,
        "excerpt": item.excerpt,
        "occurred_at": item.occurred_at,
        "recorded_at": item.recorded_at,
        "recorded_at_source": item.recorded_at_source,
        "historical_updates": [dataclasses.asdict(update) for update in item.historical_updates],
        "historical_updates_omitted": item.historical_updates_omitted,
        "actor_ref": item.actor_ref,
        "agent_ref": item.agent_ref,
        "role": item.role,
        "container_ref": item.container_ref,
        "thread_ref": item.thread_ref,
        "source_ref": item.source_ref,
        "artifact_kind": item.artifact_kind,
        "visibility": item.visibility,
        "retrieval_source": item.retrieval_source,
        "raw_rank": item.raw_rank,
        "work_refs": list(item.work_refs),
        "relay_name": item.relay_name,
        "relay_attribution_state": item.relay_attribution_state,
    }


def _serialize_injectable_block(block: InjectableBlock) -> dict[str, object]:
    return {
        "result_id": block.result_id,
        "block_type": block.block_type,
        "title": block.title,
        "text": block.text,
        "memory_type": block.memory_type,
        "memory_object_id": block.memory_object_id,
        "expand_available": block.expand_available,
        "evidence": [_serialize_evidence(evidence) for evidence in block.evidence],
    }


def _serialize_trace_hit(hit: RetrievalTraceHit) -> dict[str, object]:
    return {
        "target_kind": hit.target_kind,
        "target_id": hit.target_id,
        "index_entry_id": hit.index_entry_id,
        "index_type": hit.index_type,
        "text_view_name": hit.text_view_name,
        "score": hit.score,
        "matched_tokens": list(hit.matched_tokens),
        "provider_name": hit.provider_name,
        "provider_version": hit.provider_version,
    }


def _serialize_stage_trace(stage: RetrievalStageTrace) -> dict[str, object]:
    return {
        "stage_name": stage.stage_name,
        "candidate_hits_considered": stage.candidate_hits_considered,
        "candidate_hits": [_serialize_trace_hit(hit) for hit in stage.candidate_hits],
        "selected_hits": [_serialize_trace_hit(hit) for hit in stage.selected_hits],
        "candidate_hits_before_visibility": stage.candidate_hits_before_visibility,
        "candidate_hits_after_visibility": stage.candidate_hits_after_visibility,
    }


def _serialize_visibility_exclusion(exclusion: VisibilityExclusion) -> dict[str, object]:
    return {
        "reason": exclusion.reason,
        "count": exclusion.count,
    }


def _serialize_visibility_trace(trace: QueryVisibilityTrace) -> dict[str, object]:
    return {
        "query_visibility": trace.query_visibility,
        "query_container_ref": trace.query_container_ref,
        "excluded_candidates": [
            _serialize_visibility_exclusion(item)
            for item in trace.excluded_candidates
        ],
        "fail_closed_reason": trace.fail_closed_reason,
    }


def _serialize_query_filters(filters) -> dict[str, object] | None:
    if filters is None:
        return None
    return {
        "source_type": filters.source_type,
        "role": filters.role,
        "artifact_kind": filters.artifact_kind,
        "container_ref": filters.container_ref,
        "thread_ref": filters.thread_ref,
        "actor_ref": filters.actor_ref,
        "work_refs": list(filters.work_refs) if filters.work_refs else [],
    }


def _serialize_fusion_trace_hit(hit: FusionTraceHit) -> dict[str, object]:
    return {
        "result_id": hit.result_id,
        "rrf_score": hit.rrf_score,
        "rrf_rank": hit.rrf_rank,
        "fused_score": hit.fused_score,
        "lexical_rank": hit.lexical_rank,
        "vector_rank": hit.vector_rank,
        "retrieval_source": hit.retrieval_source,
    }


def _serialize_fusion_trace(fusion_trace: FusionStageTrace) -> dict[str, object]:
    return {
        "stage_name": fusion_trace.stage_name,
        "k": fusion_trace.k,
        "rrf_score_scale": fusion_trace.rrf_score_scale,
        "lexical_candidate_count": fusion_trace.lexical_candidate_count,
        "vector_candidate_count": fusion_trace.vector_candidate_count,
        "fused_candidate_count": fusion_trace.fused_candidate_count,
        "both_sources_count": fusion_trace.both_sources_count,
        "selected_count": fusion_trace.selected_count,
        "lexical_weight": fusion_trace.lexical_weight,
        "vector_weight": fusion_trace.vector_weight,
        "hits": [_serialize_fusion_trace_hit(hit) for hit in fusion_trace.hits],
    }


def _serialize_trace(trace: QueryTrace) -> dict[str, object]:
    return {
        "query_text": trace.query_text,
        "query_tokens": list(trace.query_tokens),
        "limit": trace.limit,
        "filters": _serialize_query_filters(trace.filters),
        "requested_filters": _serialize_query_filters(trace.requested_filters),
        "filter_scope_relaxed": trace.filter_scope_relaxed,
        "filter_scope_reason": trace.filter_scope_reason,
        "stages": [_serialize_stage_trace(stage) for stage in trace.stages],
        "routing": trace.routing,
        "visibility": _serialize_visibility_trace(trace.visibility) if trace.visibility is not None else None,
        "result_summary": trace.result_summary,
        "fusion_trace": _serialize_fusion_trace(trace.fusion_trace) if trace.fusion_trace is not None else None,
    }


def _validate_history_diagnostic_payload(model, payload: object):
    try:
        return model.model_validate(payload)
    except ValidationError:
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_request"},
        ) from None


def _history_diagnostic_filters(
    request: HistoryDiagnosticCreateRequest,
) -> dict[str, object]:
    filters = request.source_filters
    for value in (
        filters.source_type,
        filters.role,
        filters.actor_ref,
        filters.source_thread_ref,
        filters.request_source_item_id,
    ):
        if value is not None and value != value.strip():
            raise ValueError("diagnostic filters must not have outer whitespace")
    normalized_work_refs = _normalize_query_work_refs(filters.work_refs)
    if len(normalized_work_refs) != len(filters.work_refs):
        raise ValueError("invalid diagnostic work reference")
    return {
        "source_type": filters.source_type,
        "role": filters.role,
        "artifact_kind": filters.artifact_kind,
        "actor_ref": filters.actor_ref,
        "thread_ref": filters.source_thread_ref,
        "work_refs": list(dict.fromkeys(normalized_work_refs)),
        "request_source_item_id": filters.request_source_item_id,
        "container_ref": validate_explicit_container_ref(
            request.requester.container_ref
        ),
    }


def _history_diagnostic_fingerprint(
    request: HistoryDiagnosticCreateRequest,
    saved_filters: dict[str, object],
) -> str:
    canonical = {
        "text": request.text,
        "limit": request.limit,
        "filters": saved_filters,
    }
    encoded = json.dumps(
        canonical,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _filter_presence(filters) -> dict[str, bool]:
    if filters is None:
        return {}
    return {
        "source_type": filters.source_type is not None,
        "role": filters.role is not None,
        "artifact_kind": filters.artifact_kind is not None,
        "container_ref": filters.container_ref is not None,
        "thread_ref": filters.thread_ref is not None,
        "actor_ref": filters.actor_ref is not None,
        "work_refs": bool(filters.work_refs),
    }


def _source_item_id_from_result_id(result_id: str) -> str | None:
    prefix = "source_item:"
    return result_id[len(prefix):] if result_id.startswith(prefix) else None


def _diagnostic_candidate(
    source_item_id: str,
    rank: int,
    score: float | int | None,
    match_channel: str | None,
) -> dict[str, object]:
    candidate: dict[str, object] = {
        "source_item_id": source_item_id[:512],
        "rank": rank,
    }
    if score is not None:
        candidate["score"] = score
    if match_channel is not None:
        candidate["match_channel"] = match_channel[:32]
    return candidate


def _build_history_diagnostic_snapshot(
    request: HistoryDiagnosticCreateRequest,
    result,
    packaging: dict[str, object],
) -> dict[str, object]:
    trace = result.trace
    if trace is None:
        raise HistoryDiagnosticCorruptError("diagnostic query did not produce a trace")

    stages: list[dict[str, object]] = []
    for stage in trace.stages:
        raw_candidates = [
            hit for hit in stage.candidate_hits
            if hit.target_kind == "source_item"
        ]
        candidates = [
            _diagnostic_candidate(
                hit.target_id,
                rank,
                hit.score,
                "vector" if "vector" in stage.stage_name else "lexical",
            )
            for rank, hit in enumerate(raw_candidates[:200], start=1)
        ]
        stages.append({
            "name": stage.stage_name[:64],
            "available": not stage.stage_name.endswith("_unavailable"),
            "candidate_count": stage.candidate_hits_considered,
            "selected_count": len(stage.selected_hits),
            "candidates": candidates,
            "omitted_count": max(0, len(raw_candidates) - len(candidates)),
        })

    fusion_candidates: list[dict[str, object]] = []
    if trace.fusion_trace is not None:
        for hit in trace.fusion_trace.hits[:200]:
            source_item_id = _source_item_id_from_result_id(hit.result_id)
            if source_item_id is None:
                continue
            fusion_candidates.append(_diagnostic_candidate(
                source_item_id,
                hit.rrf_rank,
                hit.rrf_score,
                hit.retrieval_source,
            ))

    ranked_results = [
        _diagnostic_candidate(
            item.source_item_id,
            item.raw_rank or rank,
            item.score,
            item.retrieval_source,
        )
        for rank, item in enumerate(result.results[:50], start=1)
        if item.source_item_id is not None
    ]
    visibility_exclusions = []
    if trace.visibility is not None:
        visibility_exclusions = [
            {"reason": item.reason[:64], "count": item.count}
            for item in trace.visibility.excluded_candidates
        ]
    routing = result._source_only_diagnostics
    requested_limit = request.limit
    returned = len(ranked_results)
    scope = {
        "requested": _filter_presence(trace.requested_filters),
        "effective": _filter_presence(trace.filters),
    }
    stage_names = {stage["name"] for stage in stages}
    return {
        "outcome": "valid_empty" if not ranked_results else "ok",
        "trace": {
            "scope": scope,
            "capture_index": {
                "bounded": True,
                "status": "not_observed",
                "authorized_source_count": None,
                "lexical_available": any(
                    "lexical" in name and not name.endswith("_unavailable")
                    for name in stage_names
                ),
                "vector_available": any(
                    "vector" in name and not name.endswith("_unavailable")
                    for name in stage_names
                ),
            },
            "stages": stages,
            "fusion": {
                "candidate_count": (
                    trace.fusion_trace.fused_candidate_count
                    if trace.fusion_trace is not None
                    else 0
                ),
                "selected_count": (
                    trace.fusion_trace.selected_count
                    if trace.fusion_trace is not None
                    else 0
                ),
                "candidates": fusion_candidates,
                "omitted_count": max(
                    0,
                    (
                        trace.fusion_trace.fused_candidate_count
                        if trace.fusion_trace is not None
                        else 0
                    ) - len(fusion_candidates),
                ),
            },
            "exclusions": [
                *visibility_exclusions,
                {
                    "reason": "request_identity",
                    "count": int(routing.get("request_identity_excluded_count", 0)),
                },
                {
                    "reason": "duplicate",
                    "count": int(routing.get("duplicate_count", 0)),
                },
            ],
            "ranking": {
                "results": ranked_results,
                "omitted_count": int(routing.get("final_limit_omitted", 0)),
            },
            "packaging": {
                "observed_at": "creation",
                "budget": int(packaging.get("budget", 0)),
                "retained_final_ranks": list(
                    packaging.get("retained_final_ranks", [])
                ),
                "omitted_count": int(packaging.get("omitted_count", 0)),
                "fit_status": packaging.get("fit_status", "fit"),
            },
            "query_limit": {
                "requested": requested_limit,
                "returned": returned,
                "omitted_count": int(routing.get(
                    "final_limit_omitted",
                    max(0, len(result.results) - returned),
                )),
            },
        },
    }

def _encode_history_diagnostic_snapshot(snapshot: dict[str, object]) -> str:
    """Fit the versioned snapshot to its persisted UTF-8 byte ceiling."""
    def encode() -> str:
        return json.dumps(
            snapshot,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        )

    encoded = encode()
    trace = snapshot.get("trace")
    if not isinstance(trace, dict):
        raise HistoryDiagnosticCorruptError("invalid diagnostic trace")
    sections = [
        stage for stage in trace.get("stages", [])
        if isinstance(stage, dict) and isinstance(stage.get("candidates"), list)
    ]
    fusion = trace.get("fusion")
    if isinstance(fusion, dict) and isinstance(fusion.get("candidates"), list):
        sections.append(fusion)
    while len(encoded.encode("utf-8")) > 65_536:
        section = max(sections, key=lambda item: len(item["candidates"]), default=None)
        if section is None or not section["candidates"]:
            raise HistoryDiagnosticCorruptError("diagnostic snapshot exceeds byte limit")
        section["candidates"].pop()
        section["omitted_count"] = int(section.get("omitted_count", 0)) + 1
        encoded = encode()
    return encoded
logger = logging.getLogger(__name__)
_CLAUDE_WAKE_BODY_MAX_BYTES = 16_384

_EXPAND_PAYLOAD_EXCLUDED_KEYS: frozenset[str] = frozenset({
    "semantic_provenance",
    "retrieval_enrichment",
    "canonical_key",
})


# Phase 4 (2026-06-27): allowed values for query_audit_log.trigger_origin.
# Triggers are integration-host concepts; this set lists the labels the
# in-repo hooks currently emit. None / absent is the legacy default.
# See docs/specs/2026-06-27-injection-policy-abstention.md.
_VALID_TRIGGER_ORIGINS: frozenset[str] = frozenset({
    # Existing hooks (tagged for analysis):
    "session_start_orientation",
    "user_prompt_submit",
    "pre_compact",
    # New Phase 4 triggers:
    "session_start_checkpoint",
    "post_tool_failure",
    "retry_threshold",
    "user_explicit",
    # vNext P0 (design 015): an agent-issued historical lookup (MCP pull).
    # Marks *that an agent issued a lookup*, distinct from proactive
    # injection and from user-directed lookup — it does NOT assert the agent
    # decided independently (that is judged retrospectively). Deliberately
    # NOT added to the abstention-bypass set (_TRIGGER_BYPASS_ORIGINS): these
    # take the normal routing path.
    "agent_pull",
    "mcp_pull",
    "agent_pull_work",
})


def _validate_trigger_origin(value: str | None) -> str | None:
    if value is None:
        return None
    if value not in _VALID_TRIGGER_ORIGINS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unknown trigger_origin {value!r}; valid values: "
                f"{sorted(_VALID_TRIGGER_ORIGINS)}"
            ),
        )
    return value


def _maybe_write_query_audit(
    service: PalliumService,
    audit_log_enabled: bool,
    ingest_result,
    request,
    query_text: str,
    query_result,
    trigger_origin: str | None = None,
) -> str | None:
    """Write the query-audit row when enabled; return its id (the
    vNext P0 lookup_event_id) or None when audit is disabled or the write
    fails. The id is additive on the response and never gates behavior."""
    if (
        not audit_log_enabled
        or getattr(request, "source_only", False)
        or getattr(query_result, "decision_reason", None) == "semantic_package_unavailable"
    ):
        return None
    try:
        ranked_candidates = getattr(query_result, '_ranked_candidates', None)
        return service.write_query_audit(
            source_item_id=ingest_result.source_item_id,
            source_id=request.source_id,
            thread_ref=request.thread_ref,
            container_ref=request.container_ref,
            actor_ref=request.query_actor_ref,
            visibility=request.visibility_kind(),
            query_text=query_text,
            should_inject=query_result.should_inject,
            decision_reason=query_result.decision_reason,
            injectable_blocks=query_result.injectable_blocks,
            results=query_result.results,
            ranked_candidates=ranked_candidates,
            injection_method=getattr(query_result, 'injection_method', None),
            trigger_origin=trigger_origin,
        )
    except Exception:
        logger.warning("query audit log write failed", exc_info=True)
        return None


def _enqueue_assistant_usage_audit(
    service: PalliumService,
    role: str | None,
    source_item_id: str,
) -> None:
    if role != "assistant":
        return
    try:
        service.enqueue_memory_usage_audit(source_item_id)
    except Exception:
        logger.warning("memory_usage_audit enqueue failed", exc_info=True)


def create_router(
    service: PalliumService,
    *,
    audit_log_enabled: bool = False,
    relay_service: RelayService | None = None,
    claude_wake_registry: ClaudeWakeRegistry | None = None,
    claude_wake_verify_binding: Callable[..., bool | None] | None = None,
    claude_wake_take: Callable[..., dict[str, str | None] | None] | None = None,
    relay_send_callback: Callable[[dict[str, Any], dict[str, str]], None] | None = None,
    relay_turn_callback: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
    relay_turn_snapshot_callback: Callable[[dict[str, Any]], CodexWakeReservation | None] | None = None,
    relay_turn_admission_callback: Callable[[dict[str, Any], dict[str, Any], CodexWakeReservation | None], None] | None = None,
    relay_ack_callback: Callable[[dict[str, Any], dict[str, str]], None] | None = None,
    relay_activation_callback: Callable[[dict[str, Any]], dict[str, object]] | None = None,
    relay_activation_callback_factory: Callable[[Callable], Callable] | None = None,
    relay_runner: Callable[[Callable[[], Any]], Awaitable[Any]] | None = None,
    relay_wake_runner: Callable[[Callable[[], Any]], Awaitable[Any]] | None = None,
    relay_read_runner: Callable[[Callable[[], Any]], Awaitable[Any]] | None = None,
    diagnostic_runner: Callable[[Callable[[], Any]], Awaitable[Any]] | None = None,
) -> APIRouter:
    router = APIRouter()
    wake_registry = claude_wake_registry or ClaudeWakeRegistry()
    slow_wake_lock = Lock()
    slow_wake_next_report = float("-inf")
    slow_wake_count = slow_wake_peak_ms = 0

    def _relay() -> RelayService:
        if relay_service is None:
            raise HTTPException(status_code=501, detail="relay is not supported by the configured storage")
        return relay_service

    def _project_relay_activation(value: object, callback=None) -> object:
        if callback is None:
            callback = relay_activation_callback
        if callback is None:
            return value
        if isinstance(value, list):
            return [_project_relay_activation(item, callback) for item in value]
        if not isinstance(value, dict):
            return value
        result = dict(value)
        if (
            ("runtime" in result or "recipient_runtime" in result)
            and ("session_ref" in result or "recipient_session_ref" in result)
            and ("endpoint_id" in result or "id" in result or "recipient_endpoint_id" in result)
        ):
            try:
                result["activation"] = callback(result)
            except Exception:
                logger.exception("Relay activation projection failed")
        for key in ("session", "participants", "deliveries"):
            if key in result:
                result[key] = _project_relay_activation(result[key], callback)
        return result

    def _has_codex_runtime(value: object) -> bool:
        if isinstance(value, list):
            return any(_has_codex_runtime(item) for item in value)
        if not isinstance(value, dict):
            return False
        return (
            value.get("runtime", value.get("recipient_runtime")) == "codex"
            or any(_has_codex_runtime(value.get(key)) for key in ("session", "participants", "deliveries"))
        )

    async def _with_relay_activation(value: object, *, wake_admission=False, read=False) -> object:
        if relay_activation_callback is None:
            return value
        return await _relay_call(
            "activation_projection", lambda: _project_relay_activation(value),
            wake_admission=wake_admission or _has_codex_runtime(value), read=read,
        )

    async def _run_relay_operation(operation, *, wake_admission=False, read=False):
        runner = relay_wake_runner if wake_admission and relay_wake_runner is not None else relay_runner
        if read and relay_read_runner is not None:
            runner = relay_read_runner
        if runner is not None:
            return await runner(operation)
        import anyio

        return await anyio.to_thread.run_sync(operation, abandon_on_cancel=False)

    relay_errors = (RelayNotFoundError, RelayConflictError, RelayUnavailableError,
                    ImmediateTransactionBusyError, ValueError)

    def _relay_http_error(exc):
        if isinstance(exc, RelayNotFoundError):
            return HTTPException(status_code=404, detail="relay entity not found in the requested scope")
        if isinstance(exc, OpenCodeWakeCustodyError):
            return HTTPException(status_code=409, detail=str(exc),
                                 headers={"Pallium-OpenCode-Wake-Input": exc.native_input_id})
        if isinstance(exc, RelayConflictError):
            detail = str(exc)
            if detail.startswith("association_limit:"):
                detail = {"code": "association_limit", "message": detail.partition(":")[2].strip()}
            return HTTPException(status_code=409, detail=detail)
        if isinstance(exc, RelayUnavailableError):
            return HTTPException(status_code=501, detail=str(exc))
        if isinstance(exc, ImmediateTransactionBusyError):
            return HTTPException(
                status_code=503,
                detail={"code": "relay_busy", "retryable": True},
                headers={"Retry-After": "1"},
            )
        return HTTPException(status_code=422, detail=str(exc))

    def _relay_sync_call(operation_name: str, operation, *, started=None, delivery_ref=None):
        nonlocal slow_wake_next_report, slow_wake_count, slow_wake_peak_ms
        if started is None:
            started = time.monotonic()
        try:
            try:
                with _relay_writer_context(operation_name):
                    result = operation()
            except ImmediateTransactionBusyError as exc:
                stage = getattr(exc, "acquisition_stage", None)
                if type(stage) is not str or stage not in ImmediateTransactionBusyError.ACQUISITION_STAGES:
                    stage = "unknown"
                phase_ms = getattr(exc, "acquisition_phase_ms", None)
                allowed_phases = {"session_factory", "session_connection", "setup_pragma", "begin_immediate"}
                if (type(phase_ms) is not dict or not phase_ms or not set(phase_ms) <= allowed_phases
                        or any(type(value) is not int or value < 0 or value > 60_000
                               for value in phase_ms.values())):
                    phase_ms = None
                else:
                    phase_ms = {key: phase_ms[key] for key in sorted(phase_ms)}
                delivery_fields = ()
                if operation_name == "ack":
                    public_ref = "unknown"
                    try:
                        if (type(delivery_ref) is str and len(delivery_ref) == 47
                                and re.fullmatch(r"relay-delivery-[0-9a-f]{32}", delivery_ref)):
                            public_ref = delivery_ref
                    except BaseException:
                        pass
                    delivery_fields = (public_ref,)
                try:
                    logger.warning(
                        "relay operation=%s outcome=busy duration_ms=%d acquisition_stage=%s acquisition_phase_ms=%s observed_relay_writer=%s"
                        + (" delivery_ref=%s" if delivery_fields else ""),
                        operation_name, int((time.monotonic() - started) * 1000), stage,
                        phase_ms if phase_ms is not None else "unknown",
                        _relay_writer_observation(exc), *delivery_fields,
                    )
                except BaseException:
                    pass
                raise
            elapsed_ms = int((time.monotonic() - started) * 1000)
            if elapsed_ms >= 100:
                if operation_name == "opencode_wake":
                    # ponytail: report on qualifying completions only; no timer to flush a quiet tail.
                    with slow_wake_lock:
                        slow_wake_count += 1
                        slow_wake_peak_ms = max(slow_wake_peak_ms, elapsed_ms)
                        now = time.monotonic()
                        if now < slow_wake_next_report:
                            return result
                        slow_wake_next_report = now + 10.0
                        count, peak_ms = slow_wake_count, slow_wake_peak_ms
                        slow_wake_count = slow_wake_peak_ms = 0
                    logger.warning("relay operation=%s outcome=slow duration_ms=%d count=%d max_duration_ms=%d",
                                   operation_name, elapsed_ms, count, peak_ms)
                else:
                    logger.warning("relay operation=%s outcome=slow duration_ms=%d", operation_name, elapsed_ms)
            return result
        except relay_errors as exc:
            raise _relay_http_error(exc) from exc

    async def _relay_call(operation_name: str, operation, *, wake_admission=False, read=False, delivery_ref=None):
        started = time.monotonic()
        try:
            return await _run_relay_operation(
                lambda: _relay_sync_call(operation_name, operation, started=started, delivery_ref=delivery_ref),
                wake_admission=wake_admission, read=read,
            )
        except relay_errors as exc:
            raise _relay_http_error(exc) from exc

    @router.post("/relay/turn", response_model=RelayTurnResponse)
    async def relay_turn(request: RelayTurnRequest):
        codex_exact = request.runtime == "codex" and request.wake_delivery_id is not None
        hermes_exact = request.runtime == "hermes" and request.wake_delivery_id is not None
        started = time.monotonic() if codex_exact else None
        service_ms: int | None = None
        worker_start_ms: int | None = None
        snapshot_ms: int | None = None
        snapshot_timings: dict[str, int] = {}
        error_status: int | None = None
        error_category = "none"
        expiry_detected_at = "none"
        request_owner = "unknown"
        blocking_owner = "unknown"
        outcome = "error"
        request_data = request.model_dump()
        if request.claim_expires_at_ms is None:
            request_data.pop("claim_expires_at_ms")
        if request.claude_turn_admission is None:
            request_data.pop("claude_turn_admission")
        relay_request = dict(request_data)
        relay_request.pop("claude_turn_admission", None)
        relay_request["exact_delivery_id"] = relay_request.pop("wake_delivery_id", None)
        try:
            if codex_exact:
                def exact_turn_operation():
                    nonlocal service_ms, worker_start_ms, snapshot_ms
                    worker_started = time.monotonic()
                    # Elapsed since route entry includes admission and scheduling.
                    worker_start_ms = int((worker_started - started) * 1000)
                    captured = None
                    if relay_turn_snapshot_callback is not None:
                        timing_token = None
                        try:
                            timing_token = _relay_snapshot_timings.set(snapshot_timings)
                        except Exception:
                            pass
                        try:
                            captured = relay_turn_snapshot_callback(request_data)
                        except Exception:
                            logger.warning("Relay turn wake snapshot unavailable")
                        finally:
                            if timing_token is not None:
                                try:
                                    _relay_snapshot_timings.reset(timing_token)
                                except Exception:
                                    try:
                                        _relay_snapshot_timings.set(None)
                                    except Exception:
                                        pass
                    if captured is not None:
                        relay_request["codex_wake_endpoint_id"] = captured.recipient_endpoint_id
                        relay_request["codex_wake_generation"] = captured.generation
                    service_started = time.monotonic()
                    # Includes snapshot lookup and captured authority preparation.
                    snapshot_ms = int((service_started - worker_started) * 1000)
                    try:
                        result = _relay_sync_call("turn", lambda: _relay().turn(**relay_request))
                    finally:
                        service_ms = int((time.monotonic() - service_started) * 1000)
                    if relay_turn_callback is not None:
                        try:
                            relay_turn_callback(request_data, result)
                        except Exception:
                            logger.exception("Relay turn callback failed after admission")
                    if relay_turn_admission_callback is not None:
                        try:
                            relay_turn_admission_callback(request_data, result, captured)
                        except Exception:
                            logger.exception("Relay turn admission callback failed after admission")
                    if relay_activation_callback is None:
                        return result

                    def project_response():
                        callback = relay_activation_callback
                        if relay_activation_callback_factory is not None:
                            try:
                                prepared = relay_activation_callback_factory(callback)
                                if not callable(prepared):
                                    raise TypeError("activation factory returned a non-callable projector")
                                callback = prepared
                            except Exception:
                                logger.exception("Relay activation projector preparation failed")
                        return _project_relay_activation(result, callback)

                    return _relay_sync_call("activation_projection", project_response)

                try:
                    projected = await _run_relay_operation(exact_turn_operation)
                except relay_errors as exc:
                    raise _relay_http_error(exc) from exc
                outcome = "ready"
                return projected
            service_started = time.monotonic() if started is not None else None
            try:
                result = await _relay_call("turn", lambda: _relay().turn(**relay_request))
            finally:
                if service_started is not None:
                    service_ms = int((time.monotonic() - service_started) * 1000)
            if not hermes_exact and relay_turn_callback is not None:
                try:
                    await _run_relay_operation(lambda: relay_turn_callback(request_data, result), wake_admission=request.runtime == "codex")
                except Exception:
                    logger.exception("Relay turn callback failed after admission")
            if not hermes_exact and relay_turn_admission_callback is not None:
                try:
                    await _run_relay_operation(lambda: relay_turn_admission_callback(request_data, result, None), wake_admission=request.runtime == "codex")
                except Exception:
                    logger.exception("Relay turn admission callback failed after admission")
            projected = await _with_relay_activation(result)
            outcome = "ready"
            return projected
        except HTTPException as exc:
            try:
                request_owner = _relay_request_writer_observation(exc.__cause__)
                blocking_owner = _relay_writer_observation(exc.__cause__)
            except BaseException:
                pass
            status = exc.status_code
            error_status = status if type(status) is int and 400 <= status <= 599 else None
            if error_status == 409 and type(exc.detail) is str and exc.detail == "Relay claim request expired":
                error_category = "claim_expired"
                expiry_detected_at = "unknown"
                try:
                    cause = exc.__cause__
                    if isinstance(cause, RelayConflictError):
                        detected_at = getattr(cause, "expiry_detected_at", None)
                        if type(detected_at) is str and detected_at in {
                            "before_acquisition",
                            "after_acquisition",
                            "pre_claim_mutation",
                            "post_flush_precommit",
                        }:
                            expiry_detected_at = detected_at
                except BaseException:
                    # Preserve the primary HTTP error when metadata fails.
                    pass
            else:
                error_category = {409: "conflict", 503: "busy"}.get(error_status, "http_error")
            raise
        except BaseException as exc:
            try:
                request_owner = _relay_request_writer_observation(exc)
            except BaseException:
                pass
            error_category = "cancelled" if isinstance(exc, CancelledError) else "unexpected"
            raise
        finally:
            if started is not None:
                elapsed_ms = int((time.monotonic() - started) * 1000)
                snapshot_details = ""
                if elapsed_ms >= 100 or outcome != "ready":
                    try:
                        phases = {}
                        for name in ("connection", "sql", "decode_validation", "settlement"):
                            value = snapshot_timings.get(name)
                            phases[name] = (value // 1_000_000 if type(value) is int
                                            and 0 <= value <= 60_000_000_000 else "unknown")
                        if snapshot_timings.get("sql_fallback"):
                            # Legacy validation also queries SQL; do not misattribute its time.
                            phases["sql"] = phases["decode_validation"] = "unknown"
                        if snapshot_timings.get("timing_invalid"):
                            phases = dict.fromkeys(phases, "unknown")
                        pool = {}
                        for name in ("pool_size", "pool_overflow"):
                            value = snapshot_timings.get(name)
                            lower = 0 if name == "pool_size" else -1_000_000
                            pool[name] = value if type(value) is int and lower <= value <= 1_000_000 else "unknown"
                        snapshot_details = f" snapshot_phase_ms={phases} snapshot_pool={pool}"
                    except Exception:
                        snapshot_details = " snapshot_phase_ms=unknown snapshot_pool=unknown"
                logger.info(
                    "relay_turn_timing delivery_ref=%s service_ms=%s "
                    "route_ready_ms=%d outcome=%s worker_start_ms=%s snapshot_ms=%s "
                    "error_status=%s error_category=%s%s expiry_detected_at=%s%s",
                    request.wake_delivery_id,
                    service_ms if service_ms is not None else "none",
                    elapsed_ms,
                    outcome,
                    worker_start_ms if worker_start_ms is not None else "none",
                    snapshot_ms if snapshot_ms is not None else "none",
                    error_status if error_status is not None else "none",
                    error_category,
                    snapshot_details,
                    expiry_detected_at,
                    f" request_owner={request_owner} blocking_owner={blocking_owner}" if outcome != "ready" else "",
                )

    @router.get("/relay/pending-candidate", response_model=RelayPendingCandidateResponse | None)
    async def relay_pending_candidate(
        runtime: RelayRuntime,
        session_ref: str = Query(min_length=1, max_length=255),
        container_ref: str = Query(min_length=1, max_length=512),
        session_namespace: str | None = Query(default=None, pattern=r"^[0-9a-f]{64}$"),
    ):
        return await _relay_call(
            "pending_candidate",
            lambda: _relay().pending_candidate(
                runtime=runtime, session_ref=session_ref, container_ref=container_ref,
                session_namespace=session_namespace,
            ),
            read=True,
        )

    @router.post("/relay/sessions/close", response_model=RelaySessionResponse)
    async def relay_close_session(request: RelaySessionMutationRequest):
        return await _with_relay_activation(await _relay_call("close_session", lambda: _relay().close_session(**request.model_dump())))

    opencode_sweep = {"next": 0.0, "task": None}

    async def _opencode_sweep():
        try:
            await _relay_call("opencode_sweep", _relay().opencode_sweep_due, wake_admission=True)
        except Exception:
            pass  # the next sweep retries

    @router.post("/relay/opencode/wake/wait", response_model=RelayOpenCodeWaitResponse)
    async def opencode_wake_wait(request: RelayOpenCodeWaitRequest):
        """Hold one wait per OpenCode instance: no worker, connection or lock while idle."""
        relay = _relay()
        hub = relay.opencode_wake_hub
        if not hub.authorized(request.owner_id, request.wait_token):
            raise HTTPException(status_code=401, detail="OpenCode wake wait requires a current enrollment")
        now = time.monotonic()
        prior = opencode_sweep["task"]
        if now >= opencode_sweep["next"] and (prior is None or prior.done()):  # never two sweeps at once
            # Request-driven, no scheduler: a sweep starts on the first wait at least 30 s after the last
            # one, in the background wake lane, one bounded page per state. With 25 s held waits a lost
            # hint on the current page is re-sent within about 55 s; later pages follow on later sweeps.
            opencode_sweep["next"] = now + 30.0
            opencode_sweep["task"] = asyncio.create_task(_opencode_sweep())
        from core.opencode_wake_hub import WaitConflict

        try:
            ready = await hub.wait(request.owner_id, request.wait_token, request.timeout_seconds)
        except WaitConflict:
            raise HTTPException(status_code=409, detail="OpenCode wake wait already held", headers={"Retry-After": "5"})
        except OverflowError:
            raise HTTPException(status_code=503, detail="too many OpenCode wake waits", headers={"Retry-After": "5"})
        if ready is None:
            raise HTTPException(status_code=401, detail="OpenCode wake wait requires a current enrollment")
        return {"endpoint_ids": ready}

    @router.post("/relay/opencode/wake", response_model=RelayOpenCodeWakeResponse)
    async def opencode_wake(request: RelayOpenCodeWakeRequest, include_activation: str | None = None):
        request_data = request.model_dump()
        if "max_messages" not in request.model_fields_set:
            request_data.pop("max_messages")
        wake_admission = request.operation == "poll"
        result = await _relay_call(
            "opencode_wake", lambda: _relay().opencode_wake(**request_data),
            wake_admission=wake_admission,
        )
        if wake_admission and include_activation == "false":
            return result
        return await _with_relay_activation(result, wake_admission=wake_admission)

    @router.get("/relay/sessions", response_model=list[RelaySessionResponse])
    async def relay_sessions(
        container_ref: str = Query(min_length=1, max_length=512),
        runtime: str | None = Query(default=None, max_length=32),
        session_ref: str | None = Query(default=None, max_length=255),
        include_inactive: bool = False,
        native_location: str | None = Query(default=None, min_length=1, max_length=4096),
        session_namespace: str | None = Query(default=None, pattern=r"^[0-9a-f]{64}$"),
    ):
        return await _with_relay_activation(await _relay_call(
            "list_sessions",
            lambda: _relay().list_sessions(
                container_ref=container_ref,
                runtime=runtime,
                session_ref=session_ref,
                include_inactive=include_inactive,
                native_location=native_location,
                session_namespace=session_namespace,
            ),
            read=True,
        ), read=True)

    @router.get(
        "/relay/sessions/work-refs",
        response_model=RelaySessionWorkRefsResponse,
    )
    async def relay_session_work_refs(
        runtime: str = Query(min_length=1, max_length=32),
        session_ref: str = Query(min_length=1, max_length=255),
        container_ref: str = Query(min_length=1, max_length=512),
        session_namespace: str | None = Query(default=None, pattern=r"^[0-9a-f]{64}$"),
    ):
        return await _with_relay_activation(await _relay_call(
            "session_work_refs",
            lambda: _relay().session_work_refs(
                runtime=runtime,
                session_ref=session_ref,
                container_ref=container_ref,
                session_namespace=session_namespace,
            ),
            read=True,
        ), read=True)

    @router.post(
        "/relay/sessions/work-refs/attach",
        response_model=RelayWorkRefAttachResponse,
    )
    async def relay_attach_work_ref(request: RelayWorkRefMutationRequest):
        return await _with_relay_activation(await _relay_call(
            "attach_work_ref",
            lambda: _relay().attach_work_ref(**request.model_dump()),
        ))

    @router.post(
        "/relay/sessions/work-refs/detach",
        response_model=RelayWorkRefDetachResponse,
    )
    async def relay_detach_work_ref(request: RelayWorkRefMutationRequest):
        return await _with_relay_activation(await _relay_call(
            "detach_work_ref",
            lambda: _relay().detach_work_ref(**request.model_dump()),
        ))

    @router.get(
        "/relay/work-refs/participants",
        response_model=RelayWorkRefParticipantsResponse,
    )
    async def relay_work_ref_participants(
        scope_ref: str | None = None,
        local_ref: str | None = None,
        work_ref: str | None = None,
        container_ref: str | None = Query(default=None, min_length=1, max_length=512),
        include_closed: bool = False,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=50, ge=1, le=200),
    ):
        return await _with_relay_activation(await _relay_call(
            "work_ref_participants",
            lambda: _relay().work_ref_participants(
                scope_ref=scope_ref,
                local_ref=local_ref,
                work_ref=work_ref,
                container_ref=container_ref,
                include_closed=include_closed,
                offset=offset,
                limit=limit,
            ),
            read=True,
        ), read=True)

    @router.post(
        "/relay/work-refs/participant-counts",
        response_model=RelayWorkRefCountsResponse,
    )
    async def relay_work_ref_participant_counts(request: RelayWorkRefCountsRequest):
        return await _relay_call(
            "work_ref_participant_counts",
            lambda: _relay().work_ref_participant_counts(
                references=[item.model_dump() for item in request.references]
            ),
            read=True,
        )

    @router.post("/relay/sessions/name", response_model=RelaySessionResponse)
    async def relay_name_session(request: RelaySessionNameRequest):
        return await _with_relay_activation(await _relay_call("name_session", lambda: _relay().name_session(**request.model_dump())))

    @router.post("/relay/messages", response_model=RelayMessageResponse)
    async def relay_send(request: RelaySendRequest):
        arguments = request.model_dump()
        if "expires_in_seconds" not in request.model_fields_set:
            arguments.pop("expires_in_seconds")
        result = await _relay_call("send", lambda: _relay().send(**arguments))
        if relay_send_callback is not None:
            try:
                await _run_relay_operation(lambda: relay_send_callback(result, {
                    "container_ref": request.container_ref,
                }), wake_admission=_has_codex_runtime(result))
            except Exception:
                logger.exception("Relay wake callback failed after persistence")
        return await _with_relay_activation(result)

    @router.post("/relay/replies", response_model=RelayMessageResponse)
    async def relay_reply(request: RelayReplyRequest):
        arguments = request.model_dump()
        if "expires_in_seconds" not in request.model_fields_set:
            arguments.pop("expires_in_seconds")
        result = await _relay_call("reply", lambda: _relay().reply(**arguments))
        if relay_ack_callback is not None:
            try:
                await _run_relay_operation(lambda: relay_ack_callback(
                    {
                        "delivery_id": request.delivery_id,
                        "recipient_endpoint_id": result.get("sender_endpoint_id"),
                        "recipient_runtime": result.get("sender_runtime"),
                    },
                    {"container_ref": request.container_ref},
                ), wake_admission=result.get("sender_runtime") not in {"claude-code", "opencode", "hermes"})
            except Exception:
                logger.exception("Relay atomic reply ACK callback failed after persistence")
        if relay_send_callback is not None:
            try:
                await _run_relay_operation(lambda: relay_send_callback(result, {"container_ref": request.container_ref}), wake_admission=_has_codex_runtime(result))
            except Exception:
                logger.exception("Relay wake callback failed after persistence")
        return await _with_relay_activation(result)
    @router.get("/relay/messages/{message_id}", response_model=RelayMessageResponse)
    async def relay_message_status(
        message_id: str,
        container_ref: str = Query(min_length=1, max_length=512),
        offset: int | None = Query(default=None, ge=0),
        page_size: int | None = Query(default=None, ge=1, le=RELAY_MESSAGE_MAX_CHARS),
    ):
        def status(**options):
            return lambda: _relay().message_status(
                message_id=message_id,
                container_ref=container_ref,
                offset=offset,
                page_size=page_size,
                **options,
            )

        result = await _relay_call("message_status", status(settle=False), read=True)
        if result is None:  # Expired: settling it needs the write lock, so it leaves the read workers.
            result = await _relay_call("message_status", status(settle=True))
        return await _with_relay_activation(result, read=True)

    @router.get(
        "/relay/messages/{message_id:path}/trace",
        response_model=RelayDeliveryTraceResponse,
    )
    async def relay_message_trace(
        message_id: str,
        limit: int = Query(default=50, ge=1, le=100),
        after_sequence: int = Query(default=0, ge=0),
        as_of_sequence: int | None = Query(default=None, ge=0),
    ):
        return await _relay_call(
            "message_trace",
            lambda: _relay().trace_message(
                message_id=message_id,
                limit=limit,
                after_sequence=after_sequence,
                as_of_sequence=as_of_sequence,
            ),
            read=True,
        )

    async def _complete_relay_ack(result, scope, callback_name):
        try:
            await _run_relay_operation(
                lambda: relay_ack_callback(result, scope),
                wake_admission=result.get("recipient_runtime") not in {"claude-code", "opencode", "hermes"},
            )
        except Exception:
            logger.exception("%s failed after persistence", callback_name)

    @router.post("/relay/deliveries/ack", response_model=RelayAckResponse)
    async def relay_ack(request: RelayAckRequest, background_tasks: BackgroundTasks):
        delivery_ref = None
        try:
            delivery_ref = request.delivery_id
        except BaseException:
            pass
        result = await _relay_call("ack", lambda: _relay().acknowledge(**request.model_dump()), delivery_ref=delivery_ref)
        if relay_ack_callback is not None:
            # Response-owned cleanup still drains before ASGI lifespan shutdown.
            background_tasks.add_task(_complete_relay_ack, result,
                                      {"container_ref": request.container_ref}, "Relay ACK callback")
        return result

    @router.post("/relay/deliveries/mcp-ack", response_model=RelayAckResponse)
    async def relay_mcp_ack(request: RelayMcpAckRequest, background_tasks: BackgroundTasks):
        result = await _relay_call("mcp_ack", lambda: _relay().ack_by_receipt(**request.model_dump()))
        if relay_ack_callback is not None:
            background_tasks.add_task(_complete_relay_ack, result,
                                      {"container_ref": request.container_ref}, "Relay MCP ACK callback")
        return result

    async def _claude_wake_body(http_request: Request) -> object:
        client = http_request.client
        if client is None or client.host not in {"127.0.0.1", "::1"}:
            raise HTTPException(status_code=403, detail="forbidden")
        content_length = http_request.headers.get("content-length")
        if content_length is not None:
            try:
                if not 0 <= int(content_length) <= _CLAUDE_WAKE_BODY_MAX_BYTES:
                    raise ValueError
            except ValueError:
                raise HTTPException(status_code=400, detail="invalid registration") from None
        chunks: list[bytes] = []
        size = 0
        async for chunk in http_request.stream():
            size += len(chunk)
            if size > _CLAUDE_WAKE_BODY_MAX_BYTES:
                raise ValueError
            chunks.append(chunk)
        return json.loads(b"".join(chunks))

    @router.post("/internal/claude-wake/register", status_code=204)
    async def register_claude_wake(http_request: Request) -> Response:
        try:
            payload = await _claude_wake_body(http_request)
            if not isinstance(payload, dict) or set(payload) - {"session_namespace", "after_generation"} not in ({
                "runtime", "session_ref", "container_ref", "socket_path", "token",
            }, {
                "runtime", "session_ref", "container_ref", "socket_path", "token", "idle",
            }, {
                "runtime", "session_ref", "container_ref", "socket_path", "token", "idle", "intent_id",
            }, {
                "runtime", "session_ref", "container_ref", "socket_path", "token", "idle", "intent_id",
                "bound_endpoint_id", "bound_scope_generation",
            }, {
                "runtime", "session_ref", "container_ref", "socket_path", "token", "idle", "intent_id", "frame_id",
            }, {
                "runtime", "session_ref", "container_ref", "socket_path", "token", "idle", "intent_id",
                "bound_endpoint_id", "bound_scope_generation", "frame_id",
            }, {
                "runtime", "session_ref", "container_ref", "socket_path", "token", "idle", "intent_id",
                "bound_endpoint_id", "bound_scope_generation", "consumer_key",
            }):
                raise ValueError
            payload.setdefault("idle", False)
            if not isinstance(payload["idle"], bool):
                raise ValueError
            def complete_registration(**scope):
                if relay_service is not None:
                    try:
                        _relay_sync_call("mark_active", lambda: relay_service.mark_active(**scope))
                    except HTTPException as exc:
                        if exc.status_code != 404:
                            raise

            applied: list[int] = []
            registered = await _run_relay_operation(lambda: wake_registry.register(
                **payload, complete_registration=complete_registration,
                verify_binding=claude_wake_verify_binding, on_applied=applied.append,
            ))
            if registered is None:
                raise HTTPException(status_code=503, detail="claude_wake_binding_unavailable")
            if not registered:
                raise HTTPException(status_code=409, detail="registration rejected")
        except (TypeError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
            raise HTTPException(status_code=400, detail="invalid registration")
        return Response(status_code=204, headers={
            "X-Pallium-Wake-Generation": str(applied[-1])} if applied else None)

    @router.post("/internal/claude-wake/close", status_code=204)
    async def close_claude_wake(http_request: Request) -> Response:
        try:
            payload = await _claude_wake_body(http_request)
            if not isinstance(payload, dict) or set(payload) - {"session_namespace"} != {"runtime", "session_ref", "container_ref", "intent_id"}:
                raise ValueError
            if not await _run_relay_operation(lambda: wake_registry.close(**payload)):
                raise ValueError
        except (TypeError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
            raise HTTPException(status_code=400, detail="invalid registration")
        return Response(status_code=204)

    @router.post("/internal/claude-wake/consumer")
    async def claude_wake_consumer(http_request: Request) -> dict[str, str | None]:
        """Take or leave, signed with the key this process's registration enrolled."""
        try:
            payload = await _claude_wake_body(http_request)
            op = payload.pop("op", None) if isinstance(payload, dict) else None
            fields = {
                "take": {"consumer_id", "frame_id", "mac"},
                "leave": {"consumer_id", "mac"},
            }.get(op if isinstance(op, str) else "")
            if fields is None or set(payload) != fields or not all(
                isinstance(value, str) for value in payload.values()
            ):
                raise ValueError
            if op == "take":
                if claude_wake_take is None:
                    raise HTTPException(status_code=501, detail="relay is not supported by the configured storage")
                answer = await _relay_call("claude_wake_take", lambda: claude_wake_take(**payload))
                if answer is None:
                    raise HTTPException(status_code=409, detail="consumer rejected")
                return answer
            if not await _run_relay_operation(
                lambda: wake_registry.leave_consumer(payload["consumer_id"], payload["mac"])
            ):
                raise HTTPException(status_code=409, detail="consumer rejected")
            return {}
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="invalid consumer") from None

    def _ingest_source(request: ItemCreateRequest | ItemAndQueryRequest):
        try:
            return service.ingest_item(
                source_type=request.source_type,
                source_id=request.source_id,
                content_type=request.content_type,
                content=request.content,
                metadata=request.metadata,
                use_case=request.use_case,
                occurred_at=request.occurred_at,
                actor_ref=request.actor_ref,
                agent_ref=request.agent_ref,
                role=request.role,
                container_ref=request.container_ref,
                thread_ref=request.thread_ref,
                source_ref=request.source_ref,
                artifact_kind=request.artifact_kind,
                visibility=request.visibility_kind(),
                source_turn_id=request.source_turn_id,
                relay_name=request.relay_name,
                relay_attribution_state=request.relay_attribution_state,
            )
        except SourceTurnSnapshotConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None

    def _ingest_one(request: ItemCreateRequest) -> ItemCreateResponse:
        result = _ingest_source(request)
        _enqueue_assistant_usage_audit(service, request.role, result.source_item_id)

        return ItemCreateResponse(**result.as_dict(), work_ref_metadata=_work_ref_response_metadata(request.metadata))

    MAX_ITEMS_PER_REQUEST = 50

    @router.post("/items", response_model=list[ItemCreateResponse])
    def create_items(request: list[ItemCreateRequest]) -> list[ItemCreateResponse]:
        if len(request) > MAX_ITEMS_PER_REQUEST:
            raise HTTPException(status_code=422, detail=f"Too many items: max {MAX_ITEMS_PER_REQUEST} per request")
        return [_ingest_one(item) for item in request]

    @router.get("/items/{source_item_id}/processing", response_model=ProcessingStatusResponse)
    def get_item_processing(source_item_id: str) -> ProcessingStatusResponse:
        try:
            result = service.get_item_processing(source_item_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="source item not found") from exc
        return ProcessingStatusResponse(**result.as_dict())

    @router.get("/debug/queue/health", response_model=QueueHealthResponse)
    async def get_queue_health() -> QueueHealthResponse:
        if diagnostic_runner is None:
            import anyio

            snapshot = await anyio.to_thread.run_sync(
                service.get_queue_health, abandon_on_cancel=False
            )
        else:
            snapshot = await diagnostic_runner(service.get_queue_health)
        return QueueHealthResponse(
            status_counts=snapshot.status_counts,
            status_counts_24h=snapshot.status_counts_24h,
            oldest_pending_age_seconds=snapshot.oldest_pending_age_seconds,
            pending_without_use_case_count=snapshot.pending_without_use_case_count,
            unclaimable_pending_counts=[
                {"reason": item.reason, "count": item.count}
                for item in snapshot.unclaimable_pending_counts
            ],
            leased_source_items=[
                {
                    "source_item_id": item.source_item_id,
                    "use_case": item.use_case,
                    "processing_claimed_by": item.processing_claimed_by,
                    "processing_claimed_at": item.processing_claimed_at,
                    "processing_lease_expires_at": item.processing_lease_expires_at,
                }
                for item in snapshot.leased_source_items
            ],
            leased_thread_scopes=[
                {
                    "scope_key": item.scope_key,
                    "use_case": item.use_case,
                    "container_ref": item.container_ref,
                    "thread_ref": item.thread_ref,
                    "visibility": item.visibility,
                    "processing_claimed_by": item.processing_claimed_by,
                    "processing_claimed_at": item.processing_claimed_at,
                    "processing_lease_expires_at": item.processing_lease_expires_at,
                }
                for item in snapshot.leased_thread_scopes
            ],
            recent_failures=[
                {
                    "source_item_id": item.source_item_id,
                    "use_case": item.use_case,
                    "failure_category": item.failure_category,
                    "processing_error": item.processing_error,
                    "processing_attempts": item.processing_attempts,
                    "processing_completed_at": item.processing_completed_at,
                }
                for item in snapshot.recent_failures
            ],
            retention={
                "enabled": snapshot.retention.enabled,
                "last_run_started_at": snapshot.retention.last_run_started_at,
                "last_run_completed_at": snapshot.retention.last_run_completed_at,
                "last_deleted_source_items": snapshot.retention.last_deleted_source_items,
                "last_deleted_memory_objects": snapshot.retention.last_deleted_memory_objects,
                "last_deleted_relations": snapshot.retention.last_deleted_relations,
                "last_deleted_index_entries": snapshot.retention.last_deleted_index_entries,
                "last_stripped_debug_metadata": snapshot.retention.last_stripped_debug_metadata,
                "last_skipped_protected_source_items": snapshot.retention.last_skipped_protected_source_items,
            },
        )

    @router.post("/debug/queue/retry-failed", response_model=RetryFailedProcessingResponse)
    def retry_failed_processing(
        request: RetryFailedProcessingRequest,
        http_request: Request,
    ) -> RetryFailedProcessingResponse:
        if http_request.client is None or http_request.client.host not in {"127.0.0.1", "::1"}:
            raise HTTPException(status_code=403, detail="forbidden")
        try:
            result = service.retry_failed_processing(
                failure_category=request.failure_category,
                limit=request.limit,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        return RetryFailedProcessingResponse(**result)

    @router.post("/query", response_model=QueryResponse)
    def query_items(request: QueryRequest) -> QueryResponse:
        work_refs = _validated_query_work_refs(request)
        # Phase 4: validate trigger_origin (rejects unknown values).
        _trigger_origin = _validate_trigger_origin(request.trigger_origin)
        try:
            result = service.query(
                request.text,
                request.limit,
                source_type=request.source_type,
                role=request.role,
                artifact_kind=request.artifact_kind,
                container_ref=request.container_ref,
                thread_ref=request.thread_ref,
                active_session_ref=request.active_session_ref,
                actor_ref=request.actor_ref,
                request_source_item_id=request.request_source_item_id,
                work_refs=work_refs,
                visibility=request.visibility_kind(),
                runtime_context=_deserialize_runtime_context(request.runtime_context),
                trigger_origin=_trigger_origin,
                source_only=request.source_only,
                relay_name=request.relay_name,
                defer_delivery=request.defer_delivery,
            )
        except LookupRequestLinkError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        lookup_event_id: str | None = None
        if audit_log_enabled and not request.source_only and result.decision_reason != "semantic_package_unavailable":
            try:
                ranked_candidates = getattr(result, '_ranked_candidates', None)
                lookup_event_id = service.write_query_audit(
                    source_item_id="",
                    source_id="",
                    thread_ref=request.thread_ref,
                    container_ref=request.container_ref,
                    actor_ref=request.actor_ref,
                    visibility=request.visibility_kind(),
                    query_text=request.text,
                    should_inject=result.should_inject,
                    decision_reason=result.decision_reason,
                    injectable_blocks=result.injectable_blocks,
                    results=result.results,
                    ranked_candidates=ranked_candidates,
                    injection_method=getattr(result, 'injection_method', None),
                    trigger_origin=_trigger_origin,
                )
            except Exception:
                logger.warning("query audit log write failed", exc_info=True)
        # Historical-lookup reuse funnel precedence: for a source_only search
        # the response surfaces the minted historical lookup_event_id (persisted
        # unconditionally in service.query), which WINS over any audit row id.
        # The proactive path is unchanged: source_only defaults False, so the
        # audit row id (or None) is returned exactly as before.
        delivery_attempt_id: str | None = None
        if request.source_only:
            minted = getattr(result, "lookup_event_id", None)
            if request.defer_delivery:
                delivery_attempt_id = minted
                lookup_event_id = None
            elif minted is not None:
                lookup_event_id = minted
        return QueryResponse(
            results=[_serialize_result(item) for item in result.results],
            should_inject=result.should_inject,
            decision_reason=result.decision_reason,
            injectable_blocks=[
                _serialize_injectable_block(block) for block in result.injectable_blocks
            ],
            lookup_event_id=lookup_event_id,
            delivery_attempt_id=delivery_attempt_id,
            incomplete_attribution=result.incomplete_attribution,
        )

    @router.post(
        "/history/diagnostics",
        response_model=HistoryDiagnosticResponse,
        status_code=201,
    )
    def create_history_diagnostic(
        payload: dict[str, Any],
        response: Response,
    ) -> HistoryDiagnosticResponse:
        request = _validate_history_diagnostic_payload(
            HistoryDiagnosticCreateRequest, payload
        )
        requester = request.requester
        try:
            if requester.active_session_ref != requester.active_session_ref.strip():
                raise ValueError("invalid active session")
            saved_filters = _history_diagnostic_filters(request)
        except ValueError:
            raise HTTPException(
                status_code=422,
                detail={"code": "invalid_request"},
            ) from None
        container_ref = saved_filters["container_ref"]
        fingerprint = _history_diagnostic_fingerprint(request, saved_filters)
        filters = request.source_filters
        work_refs = tuple(saved_filters["work_refs"])
        try:
            existing = service.read_history_diagnostic_by_request(
                container_ref=container_ref,
                active_session_ref=requester.active_session_ref,
                visibility=requester.visibility,
                idempotency_key=request.idempotency_key,
                request_fingerprint=fingerprint,
            )
        except HistoryDiagnosticConflictError:
            raise HTTPException(
                status_code=409,
                detail={"code": "idempotency_conflict"},
            ) from None
        except HistoryDiagnosticCorruptError:
            raise HTTPException(
                status_code=500,
                detail={"code": "diagnostic_corrupt"},
            ) from None
        except Exception:
            logger.exception("history diagnostic preflight failed")
            raise HTTPException(
                status_code=503,
                detail={"code": "diagnostic_persistence_failed"},
            ) from None
        if existing is not None:
            response.status_code = 200
            return HistoryDiagnosticResponse.model_validate(existing)

        try:
            query_result = service.query(
                request.text,
                request.limit,
                source_type=filters.source_type,
                role=filters.role,
                artifact_kind=filters.artifact_kind,
                container_ref=container_ref,
                thread_ref=filters.source_thread_ref,
                active_session_ref=requester.active_session_ref,
                actor_ref=filters.actor_ref,
                request_source_item_id=filters.request_source_item_id,
                work_refs=work_refs,
                visibility=requester.visibility,
                include_trace=True,
                trigger_origin="agent_pull",
                source_only=True,
                record_history_lookup=False,
            )
            packed = compact_history(
                {
                    "results": [
                        _serialize_result(item) for item in query_result.results
                    ],
                    "decision_reason": query_result.decision_reason,
                    "lookup_event_id": "0" * 36,
                },
                request.text,
                request.limit,
                container_ref,
                requester.active_session_ref,
                search_mode="exact_work_ref" if len(work_refs) == 1 else None,
                requested_work_ref=work_refs[0] if len(work_refs) == 1 else None,
                include_packaging_observation=True,
            )
            packaging = packed.get("packaging_observation")
            if not isinstance(packaging, dict):
                raise HistoryDiagnosticCorruptError(
                    "diagnostic packaging observation unavailable"
                )
            snapshot = _build_history_diagnostic_snapshot(
                request, query_result, packaging
            )
            snapshot_json = _encode_history_diagnostic_snapshot(snapshot)
            saved_filters_json = json.dumps(
                saved_filters,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
                sort_keys=True,
            )
        except LookupRequestLinkError:
            raise HTTPException(
                status_code=422,
                detail={"code": "invalid_request"},
            ) from None
        except HistoryDiagnosticCorruptError:
            raise HTTPException(
                status_code=500,
                detail={"code": "diagnostic_failed"},
            ) from None
        except Exception:
            logger.exception("history diagnostic capture failed")
            raise HTTPException(
                status_code=500,
                detail={"code": "diagnostic_failed"},
            ) from None

        diagnostic_id = new_id()
        try:
            stored = service.save_history_diagnostic({
                "id": diagnostic_id,
                "created_at": utc_now(),
                "container_ref": container_ref,
                "active_session_ref": requester.active_session_ref,
                "visibility": requester.visibility,
                "idempotency_key": request.idempotency_key,
                "request_fingerprint": fingerprint,
                "saved_filters_json": saved_filters_json,
                "schema_version": 1,
                "snapshot_json": snapshot_json,
            })
        except HistoryDiagnosticConflictError:
            raise HTTPException(
                status_code=409,
                detail={"code": "idempotency_conflict"},
            ) from None
        except HistoryDiagnosticCorruptError:
            raise HTTPException(
                status_code=500,
                detail={"code": "diagnostic_failed"},
            ) from None
        except Exception:
            logger.exception("history diagnostic persistence failed")
            raise HTTPException(
                status_code=503,
                detail={"code": "diagnostic_persistence_failed"},
            ) from None

        response.status_code = 201 if stored["id"] == diagnostic_id else 200
        try:
            safe = service.read_history_diagnostic(
                stored["id"],
                container_ref=container_ref,
                active_session_ref=requester.active_session_ref,
                visibility=requester.visibility,
            )
        except HistoryDiagnosticCorruptError:
            raise HTTPException(
                status_code=500,
                detail={"code": "diagnostic_corrupt"},
            ) from None
        except Exception:
            logger.exception("history diagnostic read failed")
            raise HTTPException(
                status_code=503,
                detail={"code": "diagnostic_persistence_failed"},
            ) from None
        if safe is None:
            raise HTTPException(
                status_code=500,
                detail={"code": "diagnostic_failed"},
            )
        return HistoryDiagnosticResponse.model_validate(safe)

    @router.post(
        "/history/diagnostics/{diagnostic_id}/read",
        response_model=HistoryDiagnosticResponse,
    )
    def read_history_diagnostic(
        diagnostic_id: str,
        payload: dict[str, Any],
    ) -> HistoryDiagnosticResponse:
        request = _validate_history_diagnostic_payload(
            HistoryDiagnosticReadRequest, payload
        )
        requester = request.requester
        try:
            container_ref = validate_explicit_container_ref(requester.container_ref)
            if requester.active_session_ref != requester.active_session_ref.strip():
                raise ValueError("invalid active session")
        except ValueError:
            raise HTTPException(
                status_code=422,
                detail={"code": "invalid_request"},
            ) from None
        if not diagnostic_id or len(diagnostic_id) > 512:
            raise HTTPException(
                status_code=404,
                detail={"code": "diagnostic_unavailable"},
            )
        try:
            safe = service.read_history_diagnostic(
                diagnostic_id,
                container_ref=container_ref,
                active_session_ref=requester.active_session_ref,
                visibility=requester.visibility,
            )
        except HistoryDiagnosticCorruptError:
            raise HTTPException(
                status_code=500,
                detail={"code": "diagnostic_corrupt"},
            ) from None
        except Exception:
            logger.exception("history diagnostic read failed")
            raise HTTPException(
                status_code=503,
                detail={"code": "diagnostic_persistence_failed"},
            ) from None
        if safe is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "diagnostic_unavailable"},
            )
        return HistoryDiagnosticResponse.model_validate(safe)
    @router.post("/query/debug", response_model=QueryDebugResponse)
    def query_items_debug(request: QueryRequest) -> QueryDebugResponse:
        work_refs = _validated_query_work_refs(request)
        try:
            result = service.query(
                request.text,
                request.limit,
                source_type=request.source_type,
                role=request.role,
                artifact_kind=request.artifact_kind,
                container_ref=request.container_ref,
                thread_ref=request.thread_ref,
                active_session_ref=request.active_session_ref,
                actor_ref=request.actor_ref,
                request_source_item_id=request.request_source_item_id,
                work_refs=work_refs,
                visibility=request.visibility_kind(),
                runtime_context=_deserialize_runtime_context(request.runtime_context),
                include_trace=True,
                trigger_origin=_validate_trigger_origin(request.trigger_origin),
                source_only=request.source_only,
                relay_name=request.relay_name,
            )
        except LookupRequestLinkError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        if result.trace is None:
            raise ValueError("debug query must include retrieval trace")
        # Phase 4A: populate workstream ids best-effort.
        query_workstream_id: str | None = None
        candidate_workstream_ids: dict[str, str] = {}
        ws_capability = getattr(service, "workstream_capability", None)
        if ws_capability is not None:
            try:
                memory_ids = [
                    item.memory_object_id
                    for item in result.results
                    if getattr(item, "memory_object_id", None)
                ]
                store = getattr(ws_capability, "_store", None)
                batch_lookup = getattr(store, "get_memory_workstream_ids", None)
                if memory_ids and callable(batch_lookup):
                    candidate_workstream_ids = batch_lookup(memory_ids)
                elif memory_ids:
                    for mid in memory_ids:
                        looked_up = ws_capability.lookup_memory(mid)
                        if looked_up:
                            candidate_workstream_ids[mid] = looked_up
                # Row-level: derived from the originating source_item_id, if
                # the trace exposes it. Best-effort; harmless if absent.
                trace_source_item_id = getattr(result.trace, "source_item_id", None)
                if trace_source_item_id:
                    query_workstream_id = ws_capability.lookup_query_source_item(trace_source_item_id)
            except Exception:
                logger.warning("query/debug workstream lookup failed", exc_info=True)
        return QueryDebugResponse(
            results=[_serialize_result(item) for item in result.results],
            should_inject=result.should_inject,
            decision_reason=result.decision_reason,
            injectable_blocks=[_serialize_injectable_block(block) for block in result.injectable_blocks],
            trace=_serialize_trace(result.trace),
            query_workstream_id=query_workstream_id,
            candidate_workstream_ids=candidate_workstream_ids,
            incomplete_attribution=result.incomplete_attribution,
        )

    @router.post("/item-and-query", response_model=ItemAndQueryResponse)
    def item_and_query(request: ItemAndQueryRequest) -> ItemAndQueryResponse:
        ingest_result = _ingest_source(request)
        query_text = request.query_text or request.content
        _trigger_origin = _validate_trigger_origin(
            getattr(request, "query_trigger_origin", None)
        )
        query_result = service.query(
            query_text,
            request.query_limit,
            container_ref=request.container_ref,
            thread_ref=request.thread_ref,
            actor_ref=request.query_actor_ref,
            work_refs=_normalize_query_work_refs(request.work_refs),
            visibility=request.visibility_kind(),
            runtime_context=_deserialize_runtime_context(request.runtime_context),
            exclude_item_id=ingest_result.source_item_id,
            trigger_origin=_trigger_origin,
        )
        lookup_event_id = _maybe_write_query_audit(
            service, audit_log_enabled, ingest_result, request, query_text, query_result,
            trigger_origin=_trigger_origin,
        )
        _enqueue_assistant_usage_audit(service, request.role, ingest_result.source_item_id)

        return ItemAndQueryResponse(
            source_item_id=ingest_result.source_item_id,
            results=[_serialize_result(item) for item in query_result.results],
            should_inject=query_result.should_inject,
            decision_reason=query_result.decision_reason,
            injectable_blocks=[_serialize_injectable_block(block) for block in query_result.injectable_blocks],
            lookup_event_id=lookup_event_id,
            work_ref_metadata=_work_ref_response_metadata(request.metadata),
        )

    @router.post("/item-and-query/debug", response_model=ItemAndQueryDebugResponse)
    def item_and_query_debug(request: ItemAndQueryRequest) -> ItemAndQueryDebugResponse:
        ingest_result = _ingest_source(request)
        query_text = request.query_text or request.content
        _trigger_origin = _validate_trigger_origin(
            getattr(request, "query_trigger_origin", None)
        )
        query_result = service.query(
            query_text,
            request.query_limit,
            container_ref=request.container_ref,
            thread_ref=request.thread_ref,
            actor_ref=request.query_actor_ref,
            work_refs=_normalize_query_work_refs(request.work_refs),
            visibility=request.visibility_kind(),
            runtime_context=_deserialize_runtime_context(request.runtime_context),
            exclude_item_id=ingest_result.source_item_id,
            include_trace=True,
            trigger_origin=_trigger_origin,
        )
        lookup_event_id = _maybe_write_query_audit(
            service, audit_log_enabled, ingest_result, request, query_text, query_result,
            trigger_origin=_trigger_origin,
        )
        _enqueue_assistant_usage_audit(service, request.role, ingest_result.source_item_id)

        if query_result.trace is None:
            raise ValueError("debug query must include retrieval trace")
        return ItemAndQueryDebugResponse(
            source_item_id=ingest_result.source_item_id,
            results=[_serialize_result(item) for item in query_result.results],
            should_inject=query_result.should_inject,
            decision_reason=query_result.decision_reason,
            injectable_blocks=[_serialize_injectable_block(block) for block in query_result.injectable_blocks],
            trace=_serialize_trace(query_result.trace),
            lookup_event_id=lookup_event_id,
        )

    @router.get("/memory/{memory_object_id}/expand", response_model=MemoryExpandResponse)
    def get_memory_expand(
        memory_object_id: str, container_ref: str | None = None,
        query_actor_ref: str | None = None, query_visibility: Visibility | None = None,
    ) -> MemoryExpandResponse:
        try:
            raw_payload, items, match_text = service.get_memory_expand(
                memory_object_id, container_ref=container_ref,
                query_actor_ref=query_actor_ref, query_visibility=query_visibility,
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="memory object not found")
        filtered: dict | None = None
        if raw_payload:
            filtered = {
                k: v for k, v in raw_payload.items()
                if k not in _EXPAND_PAYLOAD_EXCLUDED_KEYS and not k.startswith("_")
            } or None
        return MemoryExpandResponse(
            memory_object_id=memory_object_id,
            payload=filtered,
            match_text=match_text,
            items=[
                MemoryEvidenceItemResponse(
                    source_item_id=item.id,
                    source_type=item.source_type,
                    source_id=item.source_id,
                    content=item.content,
                    role=item.role,
                    actor_ref=item.actor_ref,
                    occurred_at=item.occurred_at,
                    thread_ref=item.thread_ref,
                    artifact_kind=item.artifact_kind,  # type: ignore[arg-type]
                )
                for item in items
            ],
        )

    @router.get("/source/{source_item_id}/context", response_model=SourceContextResponse)
    def get_source_context(
        source_item_id: str,
        container_ref: str | None = None,
        query_actor_ref: str | None = None,
        query_visibility: Visibility | None = None,
        before: int = 10,
        after: int = 10,
        max_chars: int = 16000,
        include_supported_memories: bool = False,
        parent_lookup_id: str | None = None,
        active_session_ref: str | None = None,
        defer_delivery: bool = False,
    ) -> SourceContextResponse:
        try:
            (
                anchor, neighbors, supported, echoed_lookup_id,
                delivery_attempt_id, next_source_item_id,
            ) = service.get_source_context(
                source_item_id,
                container_ref=container_ref,
                query_actor_ref=query_actor_ref,
                query_visibility=query_visibility,
                before=before,
                after=after,
                max_chars=max_chars,
                include_supported_memories=include_supported_memories,
                parent_lookup_id=parent_lookup_id,
                active_session_ref=active_session_ref,
                defer_delivery=defer_delivery,
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="source item not found") from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        # Chronological order (by ingest time) with the anchor flagged.
        combined = sorted([anchor, *neighbors], key=lambda i: (i.created_at, i.id))
        metadata = service.get_historical_source_metadata(
            [item.id for item in combined],
            container_ref=container_ref,
            query_actor_ref=query_actor_ref,
            query_visibility=query_visibility,
        )
        items = [
            SourceContextItemResponse(
                source_item_id=i.id,
                source_type=i.source_type,
                source_id=i.source_id,
                content=i.content,
                role=i.role,
                actor_ref=i.actor_ref,
                occurred_at=i.occurred_at,
                recorded_at=metadata[i.id].recorded_at,
                recorded_at_source=metadata[i.id].recorded_at_source,
                historical_updates=[
                    HistoricalGuidanceUpdateResponse(**dataclasses.asdict(update))
                    for update in metadata[i.id].updates
                ],
                historical_updates_omitted=metadata[i.id].updates_omitted,
                thread_ref=i.thread_ref,
                artifact_kind=i.artifact_kind,  # type: ignore[arg-type]
                thread_position=i.thread_position,
                is_anchor=(i.id == anchor.id),
            )
            for i in combined
        ]
        supported_out = None
        if supported is not None:
            supported_out = [
                SupportedMemoryResponse(
                    memory_object_id=m.id, type=m.type, visibility=m.visibility,
                )
                for m in supported
            ]
        return SourceContextResponse(
            source_item_id=source_item_id,
            items=items,
            supported_memories=supported_out,
            parent_lookup_id=echoed_lookup_id,
            delivery_attempt_id=delivery_attempt_id,
            next_source_item_id=next_source_item_id,
        )

    @router.post("/historical-access/{attempt_id}/delivery")
    def finalize_historical_delivery(attempt_id: str, request: HistoricalDeliveryRequest) -> dict:
        try:
            event_id = service.finalize_historical_delivery(
                attempt_id, items=[item.model_dump() for item in request.items]
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="delivery attempt not found") from None
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        return {"lookup_event_id": event_id}

    @router.post("/memory/{memory_object_id}/flag", response_model=FlagMemoryResponse)
    def flag_memory(memory_object_id: str, request: FlagMemoryRequest) -> FlagMemoryResponse:
        try:
            result = service.flag_memory_object(
                memory_object_id=memory_object_id,
                reason=request.reason,
                source_ref=request.source_ref,
                immediate=request.immediate,
                target_scope=request.target_scope,
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="memory object not found")
        return FlagMemoryResponse(
            memory_object_id=result.memory_object_id,
            flag_count=result.flag_count,
            unique_sources=result.unique_sources,
            suppressed=result.suppressed,
        )

    @router.post("/memory/{memory_object_id}/feedback", response_model=MemoryFeedbackResponse)
    def feedback_memory(
        memory_object_id: str, request: MemoryFeedbackRequest,
    ) -> MemoryFeedbackResponse:
        resolved_rater_ref = request.rater_ref or "local"
        try:
            service.record_memory_feedback(
                memory_object_id=memory_object_id,
                rating=request.rating,
                reason=request.reason,
                query_context=request.query_context,
                query_audit_log_id=request.query_audit_log_id,
                rater_ref=resolved_rater_ref,
                thread_ref=request.thread_ref,
                container_ref=request.container_ref,
                target_scope=request.target_scope,
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="memory object not found") from None
        return MemoryFeedbackResponse(
            memory_object_id=memory_object_id,
            rating=request.rating,
            recorded=True,
        )

    # ── Phase 5: memory_usage_audit endpoints ───────────────────────────
    # See docs/specs/2026-06-27-injection-policy-abstention.md.
    # POST is idempotent on a per-row basis: re-populating a row that's
    # already been resolved is a no-op (returns updated=False). The
    # Phase 5b populator hook depends on this so it can safely retry.

    @router.get(
        "/memory-usage-audit",
        response_model=MemoryUsageAuditListResponse,
    )
    def list_memory_usage_audit(
        query_audit_log_id: str | None = Query(default=None, min_length=1),
        thread_ref: str | None = Query(default=None, min_length=1),
        limit: int = Query(default=20, ge=1, le=100),
    ) -> MemoryUsageAuditListResponse:
        """List memory_usage_audit rows.

        Two mutually-exclusive discovery modes:
        - `query_audit_log_id=...` — all rows for a specific query (Phase 5a).
        - `thread_ref=...` — pending rows for a thread (Phase 5b populator).

        Exactly one must be provided. `limit` only applies to thread_ref
        mode and is server-capped at 100.
        """
        if (query_audit_log_id is None) == (thread_ref is None):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Provide exactly one of query_audit_log_id or thread_ref"
                ),
            )
        if query_audit_log_id is not None:
            rows = service.list_memory_usage_audit(query_audit_log_id)
        else:
            assert thread_ref is not None
            rows = service.list_pending_memory_usage_audit_by_thread(
                thread_ref, limit=limit,
            )
        return MemoryUsageAuditListResponse(
            rows=[MemoryUsageAuditRowResponse(**row) for row in rows]
        )

    @router.post(
        "/memory-usage-audit/{audit_row_id}",
        response_model=MemoryUsageAuditUpdateResponse,
    )
    def update_memory_usage_audit(
        audit_row_id: str, request: MemoryUsageAuditUpdateRequest,
    ) -> MemoryUsageAuditUpdateResponse:
        if request.referenced_in_next_turn and not request.reference_kind:
            raise HTTPException(
                status_code=400,
                detail=(
                    "reference_kind is required when "
                    "referenced_in_next_turn=true"
                ),
            )
        if request.reference_kind is not None and request.reference_kind not in _REFERENCE_KIND_VALUES:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Unknown reference_kind {request.reference_kind!r}; "
                    f"valid: {list(_REFERENCE_KIND_VALUES)}"
                ),
            )
        updated = service.update_memory_usage_audit(
            audit_row_id=audit_row_id,
            referenced_in_next_turn=request.referenced_in_next_turn,
            reference_kind=request.reference_kind,
            observation_window_turns=request.observation_window_turns,
        )
        return MemoryUsageAuditUpdateResponse(
            audit_row_id=audit_row_id,
            updated=updated,
        )

    # ── W3 explicit memory-write endpoints ──────────────────────────
    # See docs/specs/2026-07-01-milestone-shaped-memory-contract.md §W3.
    # HTTP status semantics:
    #   200 OK — success
    #   400 Bad Request — invalid enum value (type / outcome) or missing memory
    #   404 Not Found — memory_object_id does not exist
    #   409 Conflict — supersede/correct on already-superseded memory
    #                  (SupersessionConflictError). Caller should re-fetch
    #                  the chain head and retry on the current active memory.

    @router.post("/memory/remember", response_model=RememberMemoryResponse)
    def remember_memory(request: RememberMemoryRequest) -> RememberMemoryResponse:
        try:
            memory = service.remember_memory(
                text=request.text,
                type=request.type,
                confidence=request.confidence,
                evidence=request.evidence,
                container_ref=request.container_ref,
                actor_ref=request.actor_ref,
                thread_ref=request.thread_ref,
                agent_ref=request.agent_ref,
                visibility=request.visibility,
                origin_session_id=request.origin_session_id,
                origin_agent_id=request.origin_agent_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return RememberMemoryResponse(
            memory_object_id=memory.id,
            origin="agent_explicit",
            created_at=memory.created_at,
        )

    @router.post(
        "/memory/{memory_object_id}/correct",
        response_model=CorrectMemoryResponse,
    )
    def correct_memory(
        memory_object_id: str, request: CorrectMemoryRequest,
    ) -> CorrectMemoryResponse:
        try:
            service.correct_memory(
                memory_object_id,
                corrected_text=request.corrected_text,
                reason=request.reason,
                target_scope=request.target_scope,
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="memory object not found")
        except SupersessionConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return CorrectMemoryResponse(
            memory_object_id=memory_object_id,
            corrected=True,
        )

    @router.post("/memory/supersede", response_model=SupersedeMemoryResponse)
    def supersede_memory(request: SupersedeMemoryRequest) -> SupersedeMemoryResponse:
        try:
            old_id, new_id = service.supersede_memory(
                new_text=request.new_text,
                supersedes_id=request.supersedes_id,
                target_scope=request.target_scope,
                reason=request.reason,
                type=request.type,
                container_ref=request.container_ref,
                actor_ref=request.actor_ref,
                thread_ref=request.thread_ref,
                agent_ref=request.agent_ref,
                visibility=request.visibility,
                origin_session_id=request.origin_session_id,
                origin_agent_id=request.origin_agent_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except KeyError:
            raise HTTPException(
                status_code=404,
                detail=("memory object not found" if request.target_scope is not None
                        else f"memory object {request.supersedes_id!r} not found"),
            )
        except SupersessionConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return SupersedeMemoryResponse(
            old_memory_object_id=old_id,
            new_memory_object_id=new_id,
            superseded=True,
        )

    @router.post(
        "/memory/{memory_object_id}/forget",
        response_model=ForgetMemoryResponse,
    )
    def forget_memory(
        memory_object_id: str, request: ForgetMemoryRequest,
    ) -> ForgetMemoryResponse:
        try:
            forgotten = service.forget_memory(memory_object_id, reason=request.reason, target_scope=request.target_scope)
        except KeyError:
            raise HTTPException(status_code=404, detail="memory object not found")
        return ForgetMemoryResponse(
            memory_object_id=memory_object_id,
            forgotten=forgotten,
        )

    @router.post("/source/forget", response_model=ForgetSourceResponse)
    def forget_source(request: ForgetSourceRequest) -> ForgetSourceResponse:
        if request.source_item_id is None and request.container_ref is None:
            raise HTTPException(
                status_code=422,
                detail="source_item_id or container_ref is required",
            )
        try:
            result = service.forget_source(
                source_item_id=request.source_item_id,
                container_ref=request.container_ref,
                thread_ref=request.thread_ref,
                reason=request.reason,
                actor_ref=request.actor_ref,
                target_scope=request.target_scope,
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="source item not found") from None
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return ForgetSourceResponse(**result)

    @router.post("/memory/record-outcome", response_model=RecordOutcomeResponse)
    def record_outcome(request: RecordOutcomeRequest) -> RecordOutcomeResponse:
        try:
            service.record_procedure_outcome(
                procedure_id=request.procedure_id,
                target_scope=request.target_scope,
                outcome=request.outcome,
                evidence=request.evidence,
                note=request.note,
                container_ref=request.container_ref,
                actor_ref=request.actor_ref,
                thread_ref=request.thread_ref,
                agent_ref=request.agent_ref,
                visibility=request.visibility,
                origin_session_id=request.origin_session_id,
                origin_agent_id=request.origin_agent_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except KeyError as exc:
            raise HTTPException(
                status_code=404,
                detail="memory object not found" if request.target_scope is not None else str(exc),
            )
        return RecordOutcomeResponse(
            procedure_id=request.procedure_id,
            outcome=request.outcome,
            recorded=True,
        )

    return router
