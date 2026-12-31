from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache, partial, wraps
from pathlib import Path
from time import monotonic
from typing import Awaitable, Callable, Literal

import anyio
from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import and_, case, create_engine, func, or_, select, true, tuple_
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import aliased
from sqlalchemy.pool import NullPool

from storage.metrics import MetricsStore
from storage.sqlite import SQLiteStorageProvider, _extract_display_text
from app.codex_wake import get_codex_wake_registry
from app import codex_readiness
from app.relay_wake_health import relay_wake_health
from core.codex_wake import CodexWakeRegistry
from core.filters import source_item_matches_filters
from core.relay_activation import current_platform, relay_activation_snapshot
from app.codex_wake import retained_activation_snapshot
from core.relay import (
    RELAY_RUNTIMES, RelayConflictError, RelayNotFoundError, RelayService, RelayUnavailableError,
    _opaque, validate_runtime,
)
from core.models import QueryFilters, SourceItem
from core.service import _redact_ingest_value
from core.subject import subject_text_for_payload
from core.visibility import is_visible
from redaction import redact_sensitive
from storage.sqlite_schema import (
    HistoricalLookupReuseEventRecord, HistoricalLookupReuseLabelRecord,
    MemoryFeedbackRecord, MemoryFlagRecord, MemoryObjectRecord,
    RelayCodexWakeReservationRecord, RelayDeliveryRecord, RelayDeliveryTraceRecord, RelayEndpointGenerationRecord,
    RelayMessageRecord, RelayOpenCodeWakeRecord, RelaySessionRecord,
    SourceItemRecord,
)

logger = logging.getLogger(__name__)

_DASHBOARD_HTML_PATH = Path(__file__).parent / "dashboard.html"

# PR 3 of operational_fact redesign: the dashboard /api/memories view
# runs a raw SELECT (not through ``list_memory_objects``), so it needs
# its own allowlist mirror. Kept in sync with the storage-layer default
# ``_DEFAULT_VISIBLE_LIFECYCLES``; drift between the two is a bug.
_DASHBOARD_VISIBLE_LIFECYCLES: tuple[str, ...] = ("active", "superseded", "suppressed")
_RELAY_COLLISION_GROUP_DETAIL_LIMIT = 20
_RELAY_COLLISION_ENDPOINT_DETAIL_LIMIT = 100

# "How memory helps" view — offline eval reports surfaced read-only.
# The dashboard serves the LAST-WRITTEN report files only; it never runs the
# rollup/loader on-request (that would scan ``source_items`` unbounded on a
# sync handler at 10s cadence). Report keys map to HARDCODED, cwd-relative
# ``Path`` constants — there is NO user-supplied filename/path, so the route
# is traversal-proof. A missing dir/file yields a present-but-empty 200 state,
# never a 404/500. Paths mirror the eval runners' default outputs
# (``evals/raw_derived_hybrid/runner.py`` + ``evals/derivation_fidelity/runner.py``).
_EFFECTIVENESS_REPORT_PATHS: dict[str, Path] = {
    "raw_derived_hybrid": Path(".local") / "research" / "raw_derived_hybrid_report.json",
    "derivation_fidelity": Path(".local") / "research" / "derivation_fidelity_report.json",
    # Judge-vs-gold calibration for the reuse KPI (evals/reuse_judge_calibration.py).
    # Drives the "calibrated vs uncalibrated" affordance on the reuse-KPI panel.
    "reuse_judge_calibration": Path(".local") / "research" / "reuse_judge_calibration.json",
    "historical_lookup_measurement": Path(".local") / "research" / "historical_lookup_measurement.json",
    "historical_lookup_judge": Path(".local") / "research" / "historical_lookup_judge.json",
}


def _dashboard_utc(value: datetime | None) -> datetime | None:
    return value if value is None else (value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc))


def _dashboard_time(value: datetime | None) -> str | None:
    value = _dashboard_utc(value)
    return value.isoformat() if value else None


def _dashboard_relay_operational_item(row, traces, observed_at: datetime) -> dict:
    state = row["stored_state"] if row["stored_state"] in {"pending", "claimed", "delivered", "expired", "suppressed"} else "unknown"
    expires = _dashboard_utc(row["expires_at"])
    durable = expires is not None and expires.year == 9999
    expiry_kind = "unknown" if expires is None else ("durable" if durable else ("finite_expired" if expires <= observed_at else "finite_live"))
    lease = _dashboard_utc(row["lease_expires_at"])
    lease_state = "unknown" if state == "unknown" or (state == "claimed" and lease is None) else (
        "not_claimed" if state != "claimed" else ("active" if lease > observed_at else "expired")
    )
    seen = _dashboard_utc(row["recipient_last_seen_at"])
    recipient_state = row["recipient_state"] if row["recipient_state"] in {"active", "unreachable", "closed"} else "unknown"
    recency = "unknown" if seen is None or seen > observed_at else ("recent" if seen >= observed_at - timedelta(hours=24) else "dormant")
    trace_unknown = row["trace_version"] not in (None, 1) or row["trace_pruned"] not in (0, 1) or row["trace_truncated"] not in (0, 1)

    def trace_view(sequence):
        nonlocal trace_unknown
        fact = traces.get(sequence)
        if fact is None:
            return None
        if (fact["message_id"] != row["message_id"] or fact["delivery_id"] != row["delivery_id"]
                or fact["stage"] not in {"prepared", "associated", "completed"}
                or (fact["stage"] == "completed" and fact["outcome"] not in {"accepted", "deferred", "uncertain", "failed"})):
            trace_unknown = True
            return None
        return {"sequence": fact["recorded_sequence"], "recorded_at": _dashboard_time(fact["recorded_at"]),
                "stage": fact["stage"], "outcome": fact["outcome"] if fact["stage"] == "completed" else None}

    latest = trace_view(row["latest_sequence"])
    completed = trace_view(row["completed_sequence"])
    availability = "unknown" if trace_unknown else (
        "partial" if row["trace_pruned"] or row["trace_truncated"] else (
            "available" if latest else ("not_recorded" if row["trace_version"] is None else "missing")
        )
    )
    return {
        "delivery_id": row["delivery_id"], "message_id": row["message_id"], "message_available": row["message_available"],
        "created_at": _dashboard_time(row["created_at"]), "sender_endpoint_id": row["sender_endpoint_id"],
        "recipient_endpoint_id": row["recipient_endpoint_id"], "recipient_runtime": row["recipient_runtime"] if row["recipient_runtime"] in RELAY_RUNTIMES else "unknown",
        "container_ref": row["container_ref"], "stored_state": state,
        "effective_state": ("unknown" if expiry_kind == "unknown" else ("expired" if expiry_kind == "finite_expired" else state)) if state in {"pending", "claimed"} else state,
        "expiry_kind": expiry_kind, "durable": None if expires is None else durable, "expires_at": None if durable else _dashboard_time(expires),
        "claimed_at": _dashboard_time(row["claimed_at"]), "lease_expires_at": _dashboard_time(lease),
        "lease_state": lease_state, "delivered_at": _dashboard_time(row["delivered_at"]),
        "recipient": {"stored_state": recipient_state, "last_seen_at": _dashboard_time(seen), "recency": recency,
                      "liveness": "not_verified"},
        "reservation": {
            "outcome": row["reservation_outcome"] if row["reservation_outcome"] in {"prepared", "reserved", "accepted", "uncertain"} else ("absent" if row["reservation_outcome"] is None else "unknown"),
            "evidence": "persisted_codex_only" if row["recipient_runtime"] == "codex" else "not_recorded_for_runtime",
        },
        "reply": {"in_reply_to": row["in_reply_to"], "parent_exists": row["parent_exists"] if row["in_reply_to"] else None,
                  "linked_reply_count": row["linked_reply_count"]},
        "trace": {"version": row["trace_version"] if row["trace_version"] in (None, 1) else None,
                  "pruned": row["trace_pruned"] == 1, "truncated": row["trace_truncated"] == 1,
                  "availability": availability, "latest": latest, "latest_completed": completed,
                  "attempt_status": "unknown"},
    }


def _dashboard_page(session, model, matches, *, limit, offset=0, before=None):
    """Count and page one set of (id, timestamp) keys. Fetch bodies only for the page."""
    keys = matches.cte("matching_keys").prefix_with("MATERIALIZED")
    counts = select(func.count().label("total")).select_from(keys).subquery()
    page = select(keys)
    if before is not None:
        page = page.where(tuple_(keys.c.at, keys.c.id) < before)
    page = page.order_by(keys.c.at.desc(), keys.c.id.desc()).offset(offset).limit(limit).subquery()
    # Preserve the total even when the cursor or offset is past the last row.
    rows = session.execute(
        select(counts.c.total, model).select_from(counts)
        .outerjoin(page, true()).outerjoin(model, model.id == page.c.id)
        .order_by(page.c.at.desc(), page.c.id.desc())
    ).all()
    return rows[0].total, [record for _, record in rows if record is not None]


def _dashboard_relay_session(
    record: RelaySessionRecord,
    cutoff: datetime,
    activation=None,
    possible_identity_collision: dict | None = None,
    *,
    scope_generation: int = 0,
) -> dict:
    last_seen = _dashboard_utc(record.last_seen_at)
    lifecycle = "closed" if record.state == "closed" else (
        "recent" if last_seen >= cutoff else "dormant"
    )
    result = {
        "id": record.id, "runtime": record.runtime, "session_ref": record.session_ref,
        "container_ref": record.container_ref,
        "title": record.title, "alias": record.alias, "state": lifecycle,
        "lifecycle": lifecycle,
        "destination_health": None if lifecycle == "closed" else record.state,
        "first_seen_at": _dashboard_time(record.first_seen_at),
        "last_seen_at": _dashboard_time(record.last_seen_at),
        "closed_at": _dashboard_time(record.closed_at),
    }
    if activation is not None:
        result["activation"] = activation({**result, "scope_generation": scope_generation})
    if possible_identity_collision is not None:
        result["possible_identity_collision"] = possible_identity_collision
    return result


def _begin_relay_snapshot(session):
    # Legacy sqlite3 does not open a read transaction for SELECT.
    connection = session.connection()
    if not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN")


def _dashboard_relay_identity_collisions(
    session,
    as_of: datetime,
    *,
    endpoint_ids: set[str] | None = None,
    include_details: bool = False,
    include_summary: bool = True,
) -> tuple[dict, dict[str, dict]]:
    """Read-only evidence for ambiguous runtime/session identities."""
    _begin_relay_snapshot(session)
    as_of = _dashboard_utc(as_of)
    cutoff = as_of - timedelta(hours=24)
    # Filter the aggregates, not the join: SQLite otherwise builds a Bloom
    # filter by reading the message table even for a single endpoint.
    live = and_(RelayMessageRecord.created_at <= as_of, RelayMessageRecord.expires_at > as_of)
    live_count = func.count().filter(live)
    claimable = select(
        RelayDeliveryRecord.recipient_endpoint_id.label("endpoint_id"),
        live_count.label("delivery_count"),
        func.min(RelayMessageRecord.created_at).filter(live).label("oldest_created_at"),
    ).select_from(RelayDeliveryRecord).outerjoin(
        RelayMessageRecord,
        RelayMessageRecord.id == RelayDeliveryRecord.message_id,
    ).where(
        RelayDeliveryRecord.recipient_endpoint_id.isnot(None),
        or_(
            RelayDeliveryRecord.state == "pending",
            and_(RelayDeliveryRecord.state == "claimed", RelayDeliveryRecord.lease_expires_at <= as_of),
        ),
    )
    if endpoint_ids and not (include_summary or include_details):
        page_identities = select(RelaySessionRecord.runtime, RelaySessionRecord.session_ref).where(
            RelaySessionRecord.id.in_(endpoint_ids)
        )
        siblings = select(RelaySessionRecord.id).where(
            tuple_(RelaySessionRecord.runtime, RelaySessionRecord.session_ref).in_(page_identities)
        )
        claimable = claimable.where(RelayDeliveryRecord.recipient_endpoint_id.in_(siblings))
    claimable = (
        claimable.group_by(RelayDeliveryRecord.recipient_endpoint_id)
        .having(live_count > 0)
        .cte("dashboard_relay_claimable")
    )
    # Only identities with claimable work can collide. Count all siblings of
    # those identities, even when a sibling is outside the requested page.
    claimable_identities = select(
        RelaySessionRecord.runtime, RelaySessionRecord.session_ref,
    ).join(claimable, claimable.c.endpoint_id == RelaySessionRecord.id)
    identities = (
        select(
            RelaySessionRecord.runtime.label("runtime"),
            RelaySessionRecord.session_ref.label("session_ref"),
            func.count(RelaySessionRecord.id).label("endpoint_count"),
            func.max(RelaySessionRecord.last_seen_at).label("latest_seen_at"),
        )
        .where(tuple_(RelaySessionRecord.runtime, RelaySessionRecord.session_ref).in_(claimable_identities))
        .group_by(RelaySessionRecord.runtime, RelaySessionRecord.session_ref)
        .having(func.count(RelaySessionRecord.id) > 1)
        .cte("dashboard_relay_identities")
    )
    is_latest = RelaySessionRecord.last_seen_at == identities.c.latest_seen_at
    collision_groups = (
        select(
            identities.c.runtime,
            identities.c.session_ref,
            identities.c.endpoint_count,
            identities.c.latest_seen_at,
            func.sum(func.coalesce(claimable.c.delivery_count, 0)).label("claimable_delivery_count"),
            func.min(claimable.c.oldest_created_at).label("oldest_claimable_at"),
            func.sum(case((is_latest, 1), else_=0)).label("latest_count"),
            func.max(case((is_latest, RelaySessionRecord.id), else_=None)).label("latest_endpoint_id"),
            func.max(case((is_latest, RelaySessionRecord.state), else_=None)).label("latest_state"),
        )
        .join(
            RelaySessionRecord,
            and_(
                RelaySessionRecord.runtime == identities.c.runtime,
                RelaySessionRecord.session_ref == identities.c.session_ref,
            ),
        )
        .outerjoin(claimable, claimable.c.endpoint_id == RelaySessionRecord.id)
        .group_by(
            identities.c.runtime,
            identities.c.session_ref,
            identities.c.endpoint_count,
            identities.c.latest_seen_at,
        )
        .having(func.sum(func.coalesce(claimable.c.delivery_count, 0)) > 0)
        .cte("dashboard_relay_collision_groups")
    )

    def candidate(row) -> str | None:
        latest_seen = _dashboard_utc(row.latest_seen_at)
        return row.latest_endpoint_id if (
            row.latest_count == 1
            and row.latest_state == "active"
            and latest_seen is not None
            and cutoff <= latest_seen <= as_of
        ) else None

    summary = {}
    totals = None
    if include_summary or include_details:
        totals = session.execute(select(
            func.count().label("group_count"),
            func.coalesce(func.sum(collision_groups.c.endpoint_count), 0).label("endpoint_count"),
            func.coalesce(func.sum(collision_groups.c.claimable_delivery_count), 0).label("delivery_count"),
            func.min(collision_groups.c.oldest_claimable_at).label("oldest_claimable_at"),
        ).select_from(collision_groups)).one()
        oldest = _dashboard_utc(totals.oldest_claimable_at)
        summary = {
            "group_count": totals.group_count,
            "endpoint_count": totals.endpoint_count,
            "claimable_delivery_count": totals.delivery_count,
            "oldest_claimable_age_seconds": max(0, int((as_of - oldest).total_seconds())) if oldest else None,
            "detail_group_limit": _RELAY_COLLISION_GROUP_DETAIL_LIMIT,
            "detail_endpoint_limit": _RELAY_COLLISION_ENDPOINT_DETAIL_LIMIT,
            "details_truncated": False,
            "groups": [],
        }

    if include_details and totals is not None and totals.group_count:
        candidates = session.execute(
            select(collision_groups)
            .where(collision_groups.c.endpoint_count <= _RELAY_COLLISION_ENDPOINT_DETAIL_LIMIT)
            .order_by(
                collision_groups.c.oldest_claimable_at,
                collision_groups.c.runtime,
                collision_groups.c.session_ref,
            )
            .limit(_RELAY_COLLISION_GROUP_DETAIL_LIMIT)
        ).all()
        selected, used_endpoints = [], 0
        for row in candidates:
            if used_endpoints + row.endpoint_count <= _RELAY_COLLISION_ENDPOINT_DETAIL_LIMIT:
                selected.append(row)
                used_endpoints += row.endpoint_count
        keys = [(row.runtime, row.session_ref) for row in selected]
        details_by_key: dict[tuple[str, str], list[dict]] = {key: [] for key in keys}
        if keys:
            rows = session.execute(
                select(
                    RelaySessionRecord,
                    func.coalesce(claimable.c.delivery_count, 0),
                    claimable.c.oldest_created_at,
                )
                .outerjoin(claimable, claimable.c.endpoint_id == RelaySessionRecord.id)
                .where(tuple_(RelaySessionRecord.runtime, RelaySessionRecord.session_ref).in_(keys))
                .order_by(RelaySessionRecord.runtime, RelaySessionRecord.session_ref, RelaySessionRecord.id)
            ).all()
            selected_by_key = {(row.runtime, row.session_ref): row for row in selected}
            for record, delivery_count, oldest_created_at in rows:
                group = selected_by_key[(record.runtime, record.session_ref)]
                endpoint_oldest = _dashboard_utc(oldest_created_at)
                details_by_key[(record.runtime, record.session_ref)].append({
                    "endpoint_id": record.id,
                    "container_ref": record.container_ref,
                    "lifecycle": "closed" if record.state == "closed" else (
                        "recent" if _dashboard_utc(record.last_seen_at) >= cutoff else "dormant"
                    ),
                    "destination_health": None if record.state == "closed" else record.state,
                    "last_seen_at": _dashboard_time(record.last_seen_at),
                    "claimable_delivery_count": delivery_count,
                    "oldest_claimable_age_seconds": max(0, int((as_of - endpoint_oldest).total_seconds())) if endpoint_oldest else None,
                    "is_most_recent_candidate": record.id == candidate(group),
                })
        for row in selected:
            group_oldest = _dashboard_utc(row.oldest_claimable_at)
            summary["groups"].append({
                "runtime": row.runtime,
                "session_ref": row.session_ref,
                "endpoint_count": row.endpoint_count,
                "claimable_delivery_count": row.claimable_delivery_count,
                "oldest_claimable_age_seconds": max(0, int((as_of - group_oldest).total_seconds())),
                "most_recent_endpoint_id": candidate(row),
                "endpoints": details_by_key[(row.runtime, row.session_ref)],
            })
        summary["details_truncated"] = len(selected) < totals.group_count

    endpoint_evidence: dict[str, dict] = {}
    if endpoint_ids:
        rows = session.execute(
            select(
                RelaySessionRecord.id.label("endpoint_id"),
                collision_groups,
                func.coalesce(claimable.c.delivery_count, 0).label("endpoint_delivery_count"),
                claimable.c.oldest_created_at.label("endpoint_oldest_at"),
            )
            .join(
                collision_groups,
                and_(
                    RelaySessionRecord.runtime == collision_groups.c.runtime,
                    RelaySessionRecord.session_ref == collision_groups.c.session_ref,
                ),
            )
            .outerjoin(claimable, claimable.c.endpoint_id == RelaySessionRecord.id)
            .where(RelaySessionRecord.id.in_(endpoint_ids))
        ).all()
        for row in rows:
            endpoint_oldest = _dashboard_utc(row.endpoint_oldest_at)
            endpoint_evidence[row.endpoint_id] = {
                "group_endpoint_count": row.endpoint_count,
                "group_claimable_delivery_count": row.claimable_delivery_count,
                "endpoint_claimable_delivery_count": row.endpoint_delivery_count,
                "endpoint_oldest_claimable_age_seconds": max(0, int((as_of - endpoint_oldest).total_seconds())) if endpoint_oldest else None,
                "most_recent_endpoint_id": candidate(row),
                "is_most_recent_candidate": row.endpoint_id == candidate(row),
            }
    return summary, endpoint_evidence

def _dashboard_source_item(record: SourceItemRecord) -> SourceItem:
    try:
        metadata = json.loads(record.metadata_json) if record.metadata_json else None
    except (TypeError, json.JSONDecodeError):
        metadata = None
    return SourceItem(
        id=record.id, source_type=record.source_type, source_id=record.source_id,
        content_type=record.content_type, content=record.content, metadata=metadata if isinstance(metadata, dict) else None,
        occurred_at=record.occurred_at, actor_ref=record.actor_ref, agent_ref=record.agent_ref,
        role=record.role, container_ref=record.container_ref, thread_ref=record.thread_ref,
        source_ref=record.source_ref, artifact_kind=record.artifact_kind,
        visibility=record.visibility or "private", use_case=record.use_case,
        processing_status=record.processing_status, processing_attempts=record.processing_attempts,
        thread_position=record.thread_position, forgotten_at=record.forgotten_at,
        forgotten_by=record.forgotten_by, forgotten_reason=record.forgotten_reason,
        created_at=record.created_at,
    )


def _dashboard_source_visible(record: SourceItemRecord, *, container_ref: str, actor_ref: str | None,
                              query_visibility: str, filters: QueryFilters) -> bool:
    item = _dashboard_source_item(record)
    return not item.forgotten and is_visible(
        item.visibility, item.container_ref, container_ref, item.actor_ref,
        query_visibility=query_visibility, query_actor_ref=actor_ref,
    ) and source_item_matches_filters(item, filters)


def _dashboard_source_view(record: SourceItemRecord) -> dict:
    item = _dashboard_source_item(record)
    content, metadata = item.content, item.metadata
    if item.artifact_kind != "note":
        content = redact_sensitive(content) if content else content
        metadata = _redact_ingest_value(metadata) if metadata else metadata
    return {
        "id": item.id, "source_type": item.source_type, "source_id": item.source_id,
        "content_type": item.content_type, "content": content, "metadata": metadata,
        "occurred_at": _dashboard_time(item.occurred_at), "created_at": _dashboard_time(item.created_at),
        "actor_ref": item.actor_ref, "agent_ref": item.agent_ref, "role": item.role,
        "container_ref": item.container_ref, "thread_ref": item.thread_ref, "source_ref": item.source_ref,
        "artifact_kind": item.artifact_kind, "visibility": item.visibility, "use_case": item.use_case,
        "processing_status": item.processing_status, "thread_position": item.thread_position,
    }


def _dashboard_source_scope_clause(*, container_ref: str, actor_ref: str | None, query_visibility: str):
    visibility = func.coalesce(SourceItemRecord.visibility, "private")
    global_same_actor = and_(
        visibility == "global", SourceItemRecord.actor_ref.isnot(None),
        SourceItemRecord.actor_ref == actor_ref,
    )
    public = and_(visibility == "public", SourceItemRecord.actor_ref.is_(None))
    if query_visibility == "public":
        accessible = or_(global_same_actor, public)
    elif query_visibility == "container":
        accessible = or_(global_same_actor, public, and_(
            SourceItemRecord.container_ref == container_ref, visibility.notin_(("private", "global")),
        ))
    else:
        accessible = or_(
            global_same_actor, public, and_(
                SourceItemRecord.container_ref == container_ref, visibility != "global",
            ),
        )
    clause = and_(SourceItemRecord.forgotten_at.is_(None), accessible)
    if actor_ref is not None:
        clause = and_(clause, SourceItemRecord.actor_ref == actor_ref)
    return clause


def _sanitize_non_finite(obj):
    """Recursively replace non-finite floats (NaN / ±Infinity) with None.

    Python's ``json.loads`` accepts ``NaN``/``Infinity`` (they can appear in an
    eval report, e.g. a rate computed as 0/0), but FastAPI's ``JSONResponse``
    would then re-emit bare ``NaN``/``Infinity`` — invalid JSON that a browser's
    ``fetch().json()`` rejects, breaking the panel. Coercing to ``None`` keeps
    the response strictly valid; the renderer already treats missing/null
    fields as "not available".
    """
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize_non_finite(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_non_finite(v) for v in obj]
    return obj


def _read_effectiveness_report(path: Path) -> dict:
    """Read one last-written eval JSON report as an empty-safe payload.

    Returns ``{"available": False, ...}`` when the dir/file is absent or the
    file is unreadable/corrupt (HTTP stays 200 — the caller renders a friendly
    "run this eval" empty state). When present, returns the parsed report plus
    the file's ``last_modified`` mtime (ISO, UTC) for a stale affordance.
    """
    try:
        if not path.exists():
            return {"available": False, "last_modified": None}
        data = json.loads(path.read_text(encoding="utf-8"))
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        return {
            "available": True,
            "last_modified": mtime.isoformat(),
            "report": _sanitize_non_finite(data),
        }
    except Exception:
        logger.warning("effectiveness report unreadable: %s", path, exc_info=True)
        return {"available": False, "last_modified": None, "error": "unreadable"}


def mount_dashboard(
    app: FastAPI,
    *,
    show_roi: bool = False,
    relay_service: RelayService | None = None,
    codex_wake_registry: CodexWakeRegistry | None = None,
    diagnostic_runner: Callable[[Callable[[], JSONResponse]], Awaitable[JSONResponse]] | None = None,
) -> None:
    assets_dir = Path(__file__).resolve().parent.parent / "assets"
    dashboard_codex_registry = codex_wake_registry
    if dashboard_codex_registry is None:
        dashboard_codex_registry = getattr(app.state, "codex_wake_registry", None)
    if dashboard_codex_registry is None:
        dashboard_codex_registry = get_codex_wake_registry()
    app.mount("/static", StaticFiles(directory=str(assets_dir)), name="static")

    browser_reads = anyio.CapacityLimiter(1)
    browser_worker = threading.Lock()

    def busy():
        return HTTPException(503, "Dashboard read deferred", headers={"Retry-After": "1"})

    def diagnostic(handler, *, yield_to_writer=True):
        runner = diagnostic_runner or run_in_threadpool

        @wraps(handler)
        async def read(request, **kwargs):
            storage = getattr(getattr(app.state, "pallium_service", None), "_storage", None)
            if (request.headers.get("X-Pallium-Dashboard") != "background"
                    or not isinstance(storage, SQLiteStorageProvider)):
                return await runner(lambda: handler(request=request, **kwargs))

            cancelled = threading.Event()

            def interrupted():
                return ((yield_to_writer and storage._relay_writer_lock.locked())
                        or cancelled.is_set() or monotonic() >= deadline)

            def run():
                # A cancelled HTTP task can leave its worker running. Keep the
                # single-reader bound until that worker has closed its connection.
                if storage._relay_writer_lock.locked() or interrupted() or not browser_worker.acquire(blocking=False):
                    raise busy()
                try:
                    return handler(request=request, **kwargs)
                finally:
                    browser_worker.release()

            # Queue outside diagnostic capacity so health checks can still run.
            try:
                with anyio.fail_after(1):
                    await browser_reads.acquire()
            except TimeoutError:
                raise busy()
            try:
                if storage._relay_writer_lock.locked():
                    raise busy()
                deadline = monotonic() + 3
                request.state.dashboard_interrupted = interrupted
                return await runner(run)
            finally:
                cancelled.set()
                browser_reads.release()

        return read

    @lru_cache(maxsize=2)
    def reader_engine(path):
        # Never install a progress handler on a connection that can return to a writer.
        uri = path.as_uri() + "?mode=ro"
        return create_engine("sqlite://", poolclass=NullPool,
                             creator=lambda: sqlite3.connect(uri, uri=True, timeout=0.025))

    @contextmanager
    def reader(request, factory):
        with factory() as session:
            interrupted = getattr(request.state, "dashboard_interrupted", None)
            if interrupted is None:
                yield session
                return
            if interrupted():
                raise busy()
            url = session.get_bind().url
            if not url.database or url.database == ":memory:" or url.query.get("uri") == "true":
                yield session
                return
            session.bind = reader_engine(Path(url.database).resolve())
            try:
                db = session.connection().connection.driver_connection
                db.set_progress_handler(interrupted, 1000)
                yield session
            except OperationalError as exc:
                # The low byte also covers extended codes such as SQLITE_BUSY_SNAPSHOT.
                if (getattr(exc.orig, "sqlite_errorcode", 0) & 255) in (
                    sqlite3.SQLITE_INTERRUPT, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
                ):
                    raise busy() from exc
                raise

    def page_activation(request, records, cutoff, factory):
        interrupted = getattr(request.state, "dashboard_interrupted", None)
        if interrupted and interrupted():
            raise busy()
        # Use one read-only observation, outside the page transaction. The
        # native-action registry's usable/snapshot accessors take its lock.
        reserved = {
            item.recipient_endpoint_id for item in dashboard_codex_registry.reservations_if_usable()
        } if any(record.runtime == "codex" and record.state != "closed"
                 and _dashboard_utc(record.last_seen_at) >= cutoff for record, _ in records) else set()
        recent = {record.id: generation for record, generation in records if record.runtime == "opencode"
                  and record.state == "active" and _dashboard_utc(record.last_seen_at) >= cutoff}
        registered = set()
        if recent and relay_service is not None:
            # Batch the same owner, scope and active-session checks as relay_opencode_wake_active.
            wake = RelayOpenCodeWakeRecord
            generation = RelayEndpointGenerationRecord
            with reader(request, factory) as session:
                owners = session.execute(
                    select(wake.endpoint_id, wake.scope_generation, wake.owner_id, wake.owner_expires_at)
                    .join(RelaySessionRecord, RelaySessionRecord.id == wake.endpoint_id)
                    .outerjoin(generation, generation.endpoint_id == wake.endpoint_id)
                    .where(wake.endpoint_id.in_(list(recent)), RelaySessionRecord.state == "active",
                           RelaySessionRecord.runtime == "opencode",
                           wake.scope_generation == func.coalesce(generation.generation, 0))
                ).all()
            now = datetime.now(timezone.utc)
            registered = {endpoint for endpoint, scope, owner, expiry in owners if recent[endpoint] == scope and owner and (
                _dashboard_utc(expiry) > now or relay_service.opencode_wake_hub.live(owner)
            )}
        return lambda row: relay_activation(row, reserved, registered)

    def relay_activation(projection: dict[str, object], reserved: set[str], registered: set[str]) -> dict[str, object]:
        endpoint_id = projection.get("id")
        session_ref = projection.get("session_ref", projection.get("recipient_session_ref"))
        container_ref = projection.get("container_ref", projection.get("recipient_container_ref"))
        runtime = projection.get("runtime", projection.get("recipient_runtime"))
        registry = getattr(app.state, "claude_wake_registry", None)
        claude_state = registry.state_for(
            recipient_endpoint_id=endpoint_id, session_ref=session_ref, container_ref=container_ref,
            scope_generation=projection.get("scope_generation"),
        ) if runtime == "claude-code" and registry is not None and all(isinstance(value, str) for value in (endpoint_id, session_ref, container_ref)) else None
        codex_reserved = runtime == "codex" and endpoint_id in reserved
        opencode_registered = endpoint_id in registered
        return retained_activation_snapshot(relay_activation_snapshot(projection, platform=current_platform(), claude_state=claude_state, codex_reserved=codex_reserved, opencode_registered=opencode_registered))

    @app.get("/dashboard", response_class=HTMLResponse)
    def dashboard_page() -> HTMLResponse:
        html = _DASHBOARD_HTML_PATH.read_text(encoding="utf-8")
        html = html.replace('<body data-roi-enabled="false">', f'<body data-roi-enabled="{str(show_roi).lower()}">', 1)
        return HTMLResponse(content=html, headers={"Cache-Control": "no-store"})

    @app.get("/dashboard/api/effectiveness/reports")
    def dashboard_effectiveness_reports() -> JSONResponse:
        """Serve the last-written offline eval reports for the "How memory
        helps" view. Read-only, file-backed — does NOT require the SQLite
        backend and NEVER runs the rollup/loader on-request. Report keys are a
        fixed, hardcoded set (no user input), so the route is traversal-proof.
        A missing dir/file returns a present-but-empty 200 state per report.
        """
        if not show_roi:
            raise HTTPException(status_code=404, detail="dashboard evaluation is disabled")
        reports = {
            key: _read_effectiveness_report(path)
            for key, path in _EFFECTIVENESS_REPORT_PATHS.items()
        }
        return JSONResponse(content={"reports": reports})

    @app.get("/dashboard/api/containers")
    @diagnostic
    def dashboard_containers(request: Request, history: bool = False) -> JSONResponse:
        storage = app.state.pallium_service._storage
        if not isinstance(storage, SQLiteStorageProvider):
            return JSONResponse(content={"error": "requires SQLite backend"}, status_code=501)
        suggestions = []
        with reader(request, storage._session_factory) as session:
            values = set(session.scalars(select(MemoryObjectRecord.container_ref).where(MemoryObjectRecord.container_ref.isnot(None)).distinct()))
            sources = select(SourceItemRecord.container_ref).where(SourceItemRecord.container_ref.isnot(None))
            if history:
                now = datetime.now(timezone.utc)
                activity_at = func.coalesce(SourceItemRecord.occurred_at, SourceItemRecord.created_at)
                recent_prompt = and_(
                    SourceItemRecord.container_ref != "",
                    SourceItemRecord.forgotten_at.is_(None),
                    func.coalesce(SourceItemRecord.visibility, "private") != "global",
                    or_(
                        SourceItemRecord.role == "user",
                        and_(SourceItemRecord.role.is_(None), SourceItemRecord.artifact_kind == "user_prompt"),
                    ),
                    activity_at >= now - timedelta(days=14),
                    activity_at <= now,
                )
                latest_prompt = func.max(activity_at).filter(recent_prompt)
                active_days = func.count(func.distinct(func.date(activity_at))).filter(recent_prompt)
                rows = session.execute(
                    sources.add_columns(latest_prompt, active_days)
                    .group_by(SourceItemRecord.container_ref)
                    .order_by(latest_prompt.desc(), SourceItemRecord.container_ref)
                ).all()
                values.update(row[0] for row in rows)
                active = [row for row in rows if row[2]]
                # Stable sort keeps the most recent workspace first when active days tie.
                repeat = sorted(active[4:], key=lambda row: row[2], reverse=True)[:4]
                suggestions = [row[0] for row in active[:4] + repeat]
            else:
                values.update(session.scalars(sources.distinct()))
        factory = getattr(storage, "_relay_session_factory", storage._session_factory)
        with reader(request, factory) as session:
            values.update(session.scalars(select(RelaySessionRecord.container_ref).where(RelaySessionRecord.container_ref.isnot(None)).distinct()))
        payload = {"containers": sorted(values)}
        if history:
            payload["history_suggestions"] = suggestions
        return JSONResponse(content=payload)
    @app.get("/dashboard/api/actors")
    @diagnostic
    def dashboard_actors(request: Request) -> JSONResponse:
        storage = app.state.pallium_service._storage
        if not isinstance(storage, SQLiteStorageProvider):
            return JSONResponse(content={"error": "requires SQLite backend"}, status_code=501)
        with reader(request, storage._session_factory) as session:
            values = set(session.scalars(select(MemoryObjectRecord.actor_ref).where(MemoryObjectRecord.actor_ref.isnot(None)).distinct()))
            values.update(session.scalars(select(SourceItemRecord.actor_ref).where(SourceItemRecord.actor_ref.isnot(None)).distinct()))
        return JSONResponse(content={"actors": sorted(values)})
    @app.get("/dashboard/api/activity")
    @diagnostic
    def dashboard_activity(request: Request, limit: int = Query(10, ge=1, le=50)) -> JSONResponse:
        storage = app.state.pallium_service._storage
        if not isinstance(storage, SQLiteStorageProvider):
            return JSONResponse(content={"error": "requires SQLite backend"}, status_code=501)
        with reader(request, storage._session_factory) as session:
            memories = session.scalars(select(MemoryObjectRecord).order_by(MemoryObjectRecord.created_at.desc()).limit(limit)).all()
            sources = session.scalars(select(SourceItemRecord).order_by(SourceItemRecord.created_at.desc()).limit(limit)).all()
        items = []
        for record in memories:
            payload = json.loads(record.payload_json) if record.payload_json else {}
            items.append({"event": "memory_created", "type": record.type, "display_text": _extract_display_text(payload),
                          "container_ref": record.container_ref, "created_at": _dashboard_time(record.created_at), "_at": record.created_at})
        for record in sources:
            items.append({"event": "source_ingested", "type": record.source_type,
                          "display_text": record.artifact_kind or record.content_type,
                          "container_ref": record.container_ref, "created_at": _dashboard_time(record.created_at), "_at": record.created_at})
        factory = getattr(storage, "_relay_session_factory", storage._session_factory)
        with reader(request, factory) as session:
            messages = session.scalars(select(RelayMessageRecord).order_by(RelayMessageRecord.created_at.desc()).limit(limit)).all()
        for record in messages:
            items.append({"event": "relay_sent", "type": record.sender_runtime, "display_text": None,
                          "container_ref": record.container_ref, "created_at": _dashboard_time(record.created_at), "_at": record.created_at})
        items.sort(key=lambda item: _dashboard_time(item["_at"]) or "", reverse=True)
        for item in items:
            item.pop("_at")
        return JSONResponse(content={"items": items[:limit]})
    @app.get("/dashboard/api/relay/summary")
    # Read committed WAL data once admitted. A new writer should not discard
    # the whole refresh; the deadline still bounds the read transaction.
    @partial(diagnostic, yield_to_writer=False)
    def dashboard_relay_summary(request: Request) -> JSONResponse:
        service = app.state.pallium_service
        storage = service._storage
        if not isinstance(storage, SQLiteStorageProvider):
            return JSONResponse(content={"error": "requires SQLite backend"}, status_code=501)

        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=24)
        active_states = ("pending", "claimed")

        def percentile(values, fraction):
            if not values:
                return None
            index = max(0, math.ceil(len(values) * fraction) - 1)
            return round(values[index], 3)

        readiness = codex_readiness.read()
        relay_session_factory = getattr(storage, "_relay_session_factory", storage._session_factory)
        with reader(request, relay_session_factory) as session:
            _begin_relay_snapshot(session)
            recent = RelayMessageRecord.created_at >= cutoff
            messages_total, messages_24h, replies_24h = session.execute(select(
                func.count(), func.count().filter(recent),
                func.count(RelayMessageRecord.in_reply_to).filter(recent),
            ).select_from(RelayMessageRecord)).one()
            state = RelayDeliveryRecord.state
            delivered = state == "delivered"
            # The delivery-state aggregate can use a covering index. The
            # latency read already fetches exactly the recent delivered rows.
            deliveries_total, delivered_total = session.execute(select(
                func.count(), func.count().filter(delivered),
            ).select_from(RelayDeliveryRecord)).one()
            # Start from deliveries so SQLite doesn't scan all message bodies
            # twice more. Exclude missing parents from both sets as before.
            message_count = func.count(RelayMessageRecord.id)
            expiry = RelayMessageRecord.expires_at
            created = RelayMessageRecord.created_at
            active = state.in_(active_states)
            pending = and_(active, or_(expiry.is_(None), expiry > now))
            live_unacknowledged = and_(active, expiry > now)
            durable_expiry = datetime.max.replace(tzinfo=timezone.utc)
            (
                pending_now, oldest_pending, expired_total, expired_24h,
                live_unacknowledged_total,
                durable_unacknowledged_total,
                unacknowledged_over_24h,
                unacknowledged_over_7d,
            ) = session.execute(
                select(
                    message_count.filter(pending), func.min(created).filter(pending),
                    message_count.filter(or_(state == "expired", and_(active, expiry <= now))),
                    func.count().filter(expiry.between(cutoff, now)),
                    func.count().filter(live_unacknowledged),
                    func.count().filter(live_unacknowledged, expiry == durable_expiry),
                    func.count().filter(live_unacknowledged, created < cutoff),
                    func.count().filter(live_unacknowledged, created < now - timedelta(days=7)),
                )
                .select_from(RelayDeliveryRecord)
                .outerjoin(RelayMessageRecord, RelayMessageRecord.id == RelayDeliveryRecord.message_id)
                .where(state.notin_(("delivered", "suppressed")))
            ).one()
            latency_rows = session.execute(
                select(created, RelayDeliveryRecord.claimed_at, RelayDeliveryRecord.delivered_at, RelayDeliveryRecord.attempts)
                .select_from(RelayDeliveryRecord)
                .outerjoin(RelayMessageRecord, RelayMessageRecord.id == RelayDeliveryRecord.message_id)
                .where(delivered, RelayDeliveryRecord.delivered_at >= cutoff)
            ).all()

            runtimes = {runtime: {"recent": 0, "dormant": 0, "closed": 0}
                        for runtime in ("claude-code", "codex", "opencode")}
            closed_session = RelaySessionRecord.state == "closed"
            for runtime, recent, dormant, closed in session.execute(select(
                RelaySessionRecord.runtime,
                func.count().filter(~closed_session, RelaySessionRecord.last_seen_at >= cutoff),
                func.count().filter(~closed_session, RelaySessionRecord.last_seen_at < cutoff),
                func.count().filter(closed_session),
            ).where(RelaySessionRecord.runtime.in_(tuple(runtimes))).group_by(RelaySessionRecord.runtime)):
                runtimes[runtime] = {"recent": recent, "dormant": dormant, "closed": closed}
            latest_relevant_trace = (
                select(
                    RelayDeliveryTraceRecord.delivery_id.label("delivery_id"),
                    func.max(RelayDeliveryTraceRecord.recorded_sequence).label("sequence"),
                )
                .where(
                    RelayDeliveryTraceRecord.stage.in_(("prepared", "completed")),
                    RelayDeliveryTraceRecord.delivery_id.in_(
                        select(RelayDeliveryRecord.id).where(
                            RelayDeliveryRecord.recipient_runtime == "codex",
                            RelayDeliveryRecord.state == "pending",
                            RelayDeliveryRecord.attempts == 0,
                        )
                    ),
                )
                .group_by(RelayDeliveryTraceRecord.delivery_id)
                .subquery()
            )
            pending_codex_filters = (
                RelayDeliveryRecord.recipient_runtime == "codex",
                RelayDeliveryRecord.state == "pending",
                RelayDeliveryRecord.attempts == 0,
                or_(
                    RelayMessageRecord.expires_at.is_(None),
                    RelayMessageRecord.expires_at > now,
                ),
            )
            awaiting_query = (
                select(
                    RelayDeliveryRecord.id.label("delivery_id"),
                    RelayMessageRecord.id.label("message_id"),
                    RelaySessionRecord.id.label("endpoint_id"),
                    RelayDeliveryTraceRecord.stage.label("trace_stage"),
                    RelayDeliveryTraceRecord.outcome.label("trace_outcome"),
                    RelayDeliveryTraceRecord.recorded_at.label("trace_recorded_at"),
                    RelaySessionRecord.last_seen_at.label("endpoint_last_seen_at"),
                )
                .join(
                    RelayMessageRecord,
                    RelayMessageRecord.id == RelayDeliveryRecord.message_id,
                )
                .join(
                    RelaySessionRecord,
                    RelaySessionRecord.id
                    == RelayDeliveryRecord.recipient_endpoint_id,
                )
                .join(
                    latest_relevant_trace,
                    latest_relevant_trace.c.delivery_id == RelayDeliveryRecord.id,
                )
                .join(
                    RelayDeliveryTraceRecord,
                    and_(
                        RelayDeliveryTraceRecord.recorded_sequence
                        == latest_relevant_trace.c.sequence,
                        RelayDeliveryTraceRecord.delivery_id
                        == latest_relevant_trace.c.delivery_id,
                    ),
                )
                .where(
                    *pending_codex_filters,
                    RelayDeliveryRecord.trace_pruned == 0,
                    RelaySessionRecord.runtime == "codex",
                    RelaySessionRecord.session_ref
                    == RelayDeliveryRecord.recipient_session_ref,
                    RelayDeliveryTraceRecord.recorded_at
                    > RelaySessionRecord.last_seen_at,
                )
            )
            # One statement over the awaiting set (pending, unattempted Codex deliveries): window
            # totals over the whole set, detail rows capped at 25 in SQL. MATERIALIZED: inlined,
            # SQLite drove the join from every Codex session x every newer trace (285M row pairs
            # at ~12k sessions; each dashboard poll held a diagnostic slot for minutes).
            awaiting = awaiting_query.cte("awaiting").prefix_with("MATERIALIZED")
            awaiting_rows = session.execute(
                select(
                    awaiting,
                    func.count().over().label("total"),
                    func.min(awaiting.c.trace_recorded_at).over().label("oldest"),
                    func.sum(case((awaiting.c.trace_outcome.in_(("failed", "deferred")), 1), else_=0))
                    .over().label("failures"),
                )
                .order_by(awaiting.c.trace_recorded_at, awaiting.c.delivery_id)
                .limit(25)
            ).mappings().all()
            first = awaiting_rows[0] if awaiting_rows else {}
            awaiting_count = first.get("total", 0)
            awaiting_oldest = first.get("oldest")
            awaiting_failure_count = first.get("failures", 0)
            unknown_count = session.scalar(
                select(func.count())
                .select_from(RelayDeliveryRecord)
                .join(
                    RelayMessageRecord,
                    RelayMessageRecord.id == RelayDeliveryRecord.message_id,
                )
                .outerjoin(
                    latest_relevant_trace,
                    latest_relevant_trace.c.delivery_id == RelayDeliveryRecord.id,
                )
                .where(
                    *pending_codex_filters,
                    or_(
                        latest_relevant_trace.c.sequence.is_(None),
                        RelayDeliveryRecord.trace_pruned != 0,
                    ),
                )
            ) or 0
            awaiting_actionable = bool(awaiting_count) and (
                readiness["state"] == "review_required"
                or bool(awaiting_failure_count)
            )
            awaiting_status = (
                "actionable"
                if awaiting_actionable
                else "neutral"
                if awaiting_count
                else "unknown"
                if unknown_count
                else "clear"
            )
            awaiting_recipient_checkin = {
                "status": awaiting_status,
                "count": awaiting_count,
                "unknown_count": unknown_count,
                "failure_count": awaiting_failure_count,
                "oldest_age_seconds": (
                    max(0, int((now - _dashboard_utc(awaiting_oldest)).total_seconds()))
                    if awaiting_oldest is not None
                    else None
                ),
                "detail_limit": 25,
                "details_truncated": awaiting_count > 25,
                "details": [
                    {
                        "delivery_id": row["delivery_id"],
                        "endpoint_id": row["endpoint_id"],
                        "message_id": row["message_id"],
                        "trace_stage": row["trace_stage"],
                        "trace_outcome": row["trace_outcome"],
                        "trace_recorded_at": _dashboard_time(
                            row["trace_recorded_at"]
                        ),
                        "endpoint_last_seen_at": _dashboard_time(
                            row["endpoint_last_seen_at"]
                        ),
                    }
                    for row in awaiting_rows
                ],
                "actionable": awaiting_actionable,
                "causes": (
                    (["awaiting_recipient_checkin"] if awaiting_count else [])
                    + (
                        ["hook_review_required"]
                        if awaiting_count
                        and readiness["state"] == "review_required"
                        else []
                    )
                    + (
                        ["explicit_failure"]
                        if awaiting_failure_count
                        else []
                    )
                    + (["incomplete_trace"] if unknown_count else [])
                ),
            }

            collisions, _ = _dashboard_relay_identity_collisions(session, now, include_details=True)

        queue_wait = []
        acknowledgement = []
        total_latency = []
        redeliveries = 0
        interrupted = getattr(request.state, "dashboard_interrupted", None)
        for i, (created_at, claimed_at, delivered_at, attempts) in enumerate(latency_rows):
            if interrupted and i % 256 == 0 and interrupted():
                raise busy()
            if created_at is None:
                continue
            created = _dashboard_utc(created_at)
            claimed = _dashboard_utc(claimed_at)
            delivered = _dashboard_utc(delivered_at)
            if created and delivered:
                total_latency.append((delivered - created).total_seconds())
            if created and claimed:
                queue_wait.append((claimed - created).total_seconds())
            if claimed and delivered:
                acknowledgement.append((delivered - claimed).total_seconds())
            if (attempts or 0) > 1:
                redeliveries += 1

        for values in (queue_wait, acknowledgement, total_latency):
            values.sort()
        if interrupted and interrupted():
            raise busy()
        oldest_pending_age = None
        if oldest_pending is not None:
            oldest_pending_age = max(0, int((now - _dashboard_utc(oldest_pending)).total_seconds()))

        return JSONResponse(content={
            "status": "attention" if expired_24h or collisions["claimable_delivery_count"] or awaiting_actionable or readiness["state"] == "review_required" else ("active" if deliveries_total else "idle"),
            "messages": {"last_24h": messages_24h, "total": messages_total, "replies_last_24h": replies_24h},
            "deliveries": {
                "last_24h": len(latency_rows),
                "delivered_total": delivered_total,
                "total": deliveries_total,
                "pending_now": pending_now,
                "live_unacknowledged_total": live_unacknowledged_total,
                "durable_unacknowledged_total": durable_unacknowledged_total,
                "unacknowledged_over_24h": unacknowledged_over_24h,
                "unacknowledged_over_7d": unacknowledged_over_7d,
                "expired_last_24h": expired_24h,
                "expired_total": expired_total,
                "redeliveries_last_24h": redeliveries,
                "oldest_pending_age_seconds": oldest_pending_age,
            },
            "latency_seconds": {
                "sample_size": len(total_latency),
                "queue_wait_p50": percentile(queue_wait, 0.5),
                "acknowledgement_p95": percentile(acknowledgement, 0.95),
                "total_p50": percentile(total_latency, 0.5),
                "total_p95": percentile(total_latency, 0.95),
            },
            "sessions": runtimes,
            "possible_identity_collisions": collisions,
            "codex_readiness": readiness,
            "awaiting_recipient_checkin": awaiting_recipient_checkin,
            "relay_wake": relay_wake_health(
                relay_service, getattr(app.state, "_claude_wake_reconciler", None),
                getattr(dashboard_codex_registry, "retained_service", None),
            ),
        })

    @app.get("/dashboard/api/relay/overview")
    @diagnostic
    def dashboard_relay_overview(
        request: Request,
        container_search: str | None = Query(None),
        include_summary: bool = Query(True),
        limit: int = Query(100, ge=1, le=200), offset: int = Query(0, ge=0),
    ) -> JSONResponse:
        """Bounded service-global Relay summary and ranked container facets."""
        storage = app.state.pallium_service._storage
        if not isinstance(storage, SQLiteStorageProvider):
            return JSONResponse(content={"error": "requires SQLite backend"}, status_code=501)
        as_of = datetime.now(timezone.utc)
        cutoff = as_of - timedelta(hours=24)
        recent = and_(RelaySessionRecord.state != "closed", RelaySessionRecord.last_seen_at >= cutoff)
        active_recent = and_(RelaySessionRecord.state == "active", RelaySessionRecord.last_seen_at >= cutoff)
        dormant = and_(RelaySessionRecord.state != "closed", RelaySessionRecord.last_seen_at < cutoff)

        def aggregates():
            return (
                func.count(RelaySessionRecord.id).label("session_count"),
                func.coalesce(func.sum(case((active_recent, 1), else_=0)), 0).label("active_session_count"),
                func.coalesce(func.sum(case((recent, 1), else_=0)), 0).label("recent_session_count"),
                func.coalesce(func.sum(case((dormant, 1), else_=0)), 0).label("dormant_session_count"),
                func.coalesce(func.sum(case((RelaySessionRecord.state == "closed", 1), else_=0)), 0).label("closed_session_count"),
                func.coalesce(func.sum(case((RelaySessionRecord.state == "unreachable", 1), else_=0)), 0).label("unreachable_session_count"),
                func.max(RelaySessionRecord.last_seen_at).label("last_seen_at"),
            )

        factory = getattr(storage, "_relay_session_factory", storage._session_factory)
        result = {"as_of": _dashboard_time(as_of)}
        with reader(request, factory) as session:
            if include_summary:
                summary = dict(session.execute(select(*aggregates())).mappings().one())
                message_count, last_message_at = session.execute(select(
                    func.count(RelayMessageRecord.id), func.max(RelayMessageRecord.created_at),
                )).one()
                result["summary"] = {
                    **summary, "last_seen_at": _dashboard_time(summary["last_seen_at"]),
                    "message_count": message_count, "last_message_at": _dashboard_time(last_message_at),
                }
            facets = select(RelaySessionRecord.container_ref, *aggregates())
            if container_search and container_search.strip():
                facets = facets.where(RelaySessionRecord.container_ref.ilike(f"%{container_search.strip()}%"))
            rows = session.execute(facets.group_by(RelaySessionRecord.container_ref).order_by(
                func.coalesce(func.sum(case((active_recent, 1), else_=0)), 0).desc(),
                func.max(RelaySessionRecord.last_seen_at).desc(),
                RelaySessionRecord.container_ref.asc(),
            ).offset(offset).limit(limit + 1)).all()

        has_more, rows = len(rows) > limit, rows[:limit]
        return JSONResponse(content={**result,
            "containers": [{"container_ref": row.container_ref, "session_count": row.session_count,
                "last_seen_at": _dashboard_time(row.last_seen_at), "active_session_count": row.active_session_count,
                "recent_session_count": row.recent_session_count, "dormant_session_count": row.dormant_session_count,
                "closed_session_count": row.closed_session_count, "unreachable_session_count": row.unreachable_session_count}
                for row in rows],
            "offset": offset, "limit": limit, "has_more": has_more,
            "next_offset": offset + limit if has_more else None})
    @app.get("/dashboard/api/sources")
    @diagnostic
    def dashboard_sources(
        request: Request,
        container_ref: str = Query(..., min_length=1), actor_ref: str | None = Query(None, min_length=1),
        query_visibility: Literal["public", "container", "private", "global"] = Query(...),
        source_type: str | None = Query(None), role: str | None = Query(None),
        artifact_kind: str | None = Query(None), thread_ref: str | None = Query(None),
        agent_ref: str | None = Query(None), search: str | None = Query(None), limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
    ) -> JSONResponse:
        storage = app.state.pallium_service._storage
        if not isinstance(storage, SQLiteStorageProvider):
            return JSONResponse(content={"error": "requires SQLite backend"}, status_code=501)
        filters = QueryFilters(container_ref=container_ref, actor_ref=actor_ref, source_type=source_type,
                               role=role, artifact_kind=artifact_kind, thread_ref=thread_ref)
        clause = _dashboard_source_scope_clause(container_ref=container_ref, actor_ref=actor_ref,
                                                query_visibility=query_visibility)
        with reader(request, storage._session_factory) as session:
            effective_at = func.coalesce(SourceItemRecord.occurred_at, SourceItemRecord.created_at)
            stmt = select(SourceItemRecord.id, effective_at.label("at")).where(clause)
            for column, value in ((SourceItemRecord.source_type, source_type), (SourceItemRecord.role, role),
                                  (SourceItemRecord.artifact_kind, artifact_kind), (SourceItemRecord.thread_ref, thread_ref),
                                  (SourceItemRecord.agent_ref, agent_ref)):
                if value is not None:
                    stmt = stmt.where(column == value)
            if search and search.strip():
                match = f"%{search.strip()}%"
                predicate = or_(SourceItemRecord.content.ilike(match), SourceItemRecord.metadata_json.ilike(match))
                stmt = stmt.where(predicate)
            total, records = _dashboard_page(session, SourceItemRecord, stmt, offset=offset, limit=limit)
        visible = [record for record in records if (agent_ref is None or record.agent_ref == agent_ref) and _dashboard_source_visible(
            record, container_ref=container_ref, actor_ref=actor_ref, query_visibility=query_visibility, filters=filters,
        )]
        return JSONResponse(content={"sources": [_dashboard_source_view(record) for record in visible],
                                     "total": total, "offset": offset, "limit": limit})

    @app.get("/dashboard/api/sources/{source_item_id}")
    @diagnostic
    def dashboard_source_detail(
        request: Request,
        source_item_id: str, container_ref: str = Query(..., min_length=1), actor_ref: str | None = Query(None, min_length=1),
        query_visibility: Literal["public", "container", "private", "global"] = Query(...),
    ) -> JSONResponse:
        storage = app.state.pallium_service._storage
        if not isinstance(storage, SQLiteStorageProvider):
            return JSONResponse(content={"error": "requires SQLite backend"}, status_code=501)
        filters = QueryFilters(container_ref=container_ref, actor_ref=actor_ref)
        with reader(request, storage._session_factory) as session:
            record = session.get(SourceItemRecord, source_item_id)
        if record is None or not _dashboard_source_visible(record, container_ref=container_ref, actor_ref=actor_ref,
                                                            query_visibility=query_visibility, filters=filters):
            raise HTTPException(status_code=404, detail="source item not found")
        return JSONResponse(content={"source": _dashboard_source_view(record)})

    @app.get("/dashboard/api/history/reuse-events")
    @diagnostic
    def dashboard_reuse_events(
        request: Request,
        container_ref: str = Query(..., min_length=1), actor_ref: str | None = Query(None, min_length=1),
        query_visibility: Literal["public", "container", "private", "global"] = Query(...),
        limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
    ) -> JSONResponse:
        storage = app.state.pallium_service._storage
        if not isinstance(storage, SQLiteStorageProvider):
            return JSONResponse(content={"error": "requires SQLite backend"}, status_code=501)
        visibility = func.coalesce(HistoricalLookupReuseEventRecord.visibility, "private")
        public = and_(visibility == "public", HistoricalLookupReuseEventRecord.actor_ref.is_(None))
        global_same_actor = and_(
            visibility == "global", HistoricalLookupReuseEventRecord.actor_ref.isnot(None),
            HistoricalLookupReuseEventRecord.actor_ref == actor_ref,
        )
        local = and_(
            HistoricalLookupReuseEventRecord.container_ref == container_ref,
            visibility != "global",
        )
        if query_visibility == "public":
            clause = or_(public, global_same_actor)
        elif query_visibility == "container":
            clause = or_(public, global_same_actor, and_(local, visibility != "private"))
        else:
            clause = or_(public, global_same_actor, local)
        if actor_ref is not None:
            clause = and_(clause, HistoricalLookupReuseEventRecord.actor_ref == actor_ref)
        with reader(request, storage._session_factory) as session:
            total = session.scalar(select(func.count()).select_from(HistoricalLookupReuseEventRecord).where(clause)) or 0
            events = session.scalars(select(HistoricalLookupReuseEventRecord).where(clause).order_by(
                HistoricalLookupReuseEventRecord.created_at.desc(), HistoricalLookupReuseEventRecord.id.desc()).offset(offset).limit(limit)).all()
            event_ids = [event.id for event in events]
            labels = session.scalars(select(HistoricalLookupReuseLabelRecord).where(
                HistoricalLookupReuseLabelRecord.lookup_event_id.in_(event_ids)).order_by(
                HistoricalLookupReuseLabelRecord.created_at.desc(), HistoricalLookupReuseLabelRecord.id.desc())).all() if event_ids else []
            source_ids = {event.request_source_item_id for event in events if event.request_source_item_id}
            exposed = {}
            for event in events:
                try:
                    exposed[event.id] = json.loads(event.exposed_json or "[]")
                except (TypeError, json.JSONDecodeError):
                    exposed[event.id] = []
                source_ids.update(entry.get("source_item_id") for entry in exposed[event.id] if isinstance(entry, dict) and entry.get("source_item_id"))
            records = {record.id: record for record in session.scalars(select(SourceItemRecord).where(SourceItemRecord.id.in_(source_ids))).all()} if source_ids else {}
        filters = QueryFilters(container_ref=container_ref, actor_ref=actor_ref)
        readable = {source_id for source_id, record in records.items() if _dashboard_source_visible(
            record, container_ref=container_ref, actor_ref=actor_ref, query_visibility=query_visibility, filters=filters)}
        event_text_allowed: dict[str, bool] = {}
        for event in events:
            references = ([event.request_source_item_id] if event.request_source_item_id else []) + [
                entry.get("source_item_id") for entry in exposed[event.id]
                if isinstance(entry, dict) and entry.get("source_item_id")
            ]
            event_text_allowed[event.id] = bool(references) and all(source_id in readable for source_id in references)
        labels_by_event: dict[str, list[dict]] = {}
        for label in labels:
            allowed = event_text_allowed.get(label.lookup_event_id, False)
            labels_by_event.setdefault(label.lookup_event_id, []).append({"id": label.id, "rung": label.rung,
                "rationale": redact_sensitive(label.rationale) if allowed and label.rationale else None,
                "created_at": _dashboard_time(label.created_at)})
        items = []
        for event in events:
            request_id = event.request_source_item_id
            text_allowed = event_text_allowed[event.id]
            item = {"id": event.id, "event_type": event.event_type, "created_at": _dashboard_time(event.created_at),
                    "session_id": event.session_id, "parent_lookup_id": event.parent_lookup_id,
                    "source_session_ref": event.source_session_ref,
                    "query_text": redact_sensitive(event.query_text) if text_allowed and event.query_text else None,
                    "text_available": text_allowed,
                    "request_source_item": {"id": request_id if request_id in readable else None, "available": request_id in readable},
                    "labels": labels_by_event.get(event.id, []), "exposed": []}
            for entry in exposed[event.id]:
                if not isinstance(entry, dict):
                    continue
                source_id = entry.get("source_item_id")
                item["exposed"].append({"source_item_id": source_id if source_id in readable else None,
                                        "available": source_id in readable, "role": entry.get("role"), "raw_rank": entry.get("raw_rank"), "score": entry.get("score")})
            items.append(item)
        return JSONResponse(content={"events": items, "total": total, "offset": offset, "limit": limit})

    @app.get("/dashboard/api/relay/sessions")
    @diagnostic
    def dashboard_relay_sessions(
        request: Request,
        runtime: str | None = Query(None, max_length=32),
        session_ref: str | None = Query(None, max_length=255),
        container_ref: str | None = Query(None),
        lifecycle: Literal["recent", "dormant", "closed"] | None = Query(None),
        destination_health: Literal["active", "unreachable"] | None = Query(None), endpoint_id: str | None = Query(None, pattern=r"^relay-session-[0-9a-f]{32}$"), limit: int = Query(100, ge=1, le=200),
        offset: int = Query(0, ge=0),
        compact: bool = False,
    ) -> JSONResponse:
        if session_ref is not None and runtime is None:
            raise HTTPException(status_code=422, detail="runtime is required with session_ref")
        try:
            if runtime is not None:
                runtime = validate_runtime(runtime)
            if session_ref is not None:
                session_ref = _opaque(session_ref, "session_ref")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        storage = app.state.pallium_service._storage
        if not isinstance(storage, SQLiteStorageProvider):
            return JSONResponse(content={"error": "requires SQLite backend"}, status_code=501)
        as_of = datetime.now(timezone.utc)
        cutoff = as_of - timedelta(hours=24)
        clause = True
        if endpoint_id is not None:
            clause = and_(clause, RelaySessionRecord.id == endpoint_id)
        if runtime is not None:
            clause = and_(clause, RelaySessionRecord.runtime == runtime)
        if session_ref is not None:
            clause = and_(clause, RelaySessionRecord.session_ref == session_ref)
        if container_ref is not None:
            clause = and_(clause, RelaySessionRecord.container_ref == container_ref)
        if destination_health is not None:
            clause = and_(clause, RelaySessionRecord.state == destination_health, RelaySessionRecord.state != "closed")
        if lifecycle == "closed":
            clause = and_(clause, RelaySessionRecord.state == "closed")
        elif lifecycle == "recent":
            clause = and_(clause, RelaySessionRecord.state != "closed", RelaySessionRecord.last_seen_at >= cutoff)
        elif lifecycle == "dormant":
            clause = and_(clause, RelaySessionRecord.state != "closed", RelaySessionRecord.last_seen_at < cutoff)
        factory = getattr(storage, "_relay_session_factory", storage._session_factory)
        with reader(request, factory) as session:
            _begin_relay_snapshot(session)
            total = session.scalar(select(func.count()).select_from(RelaySessionRecord).where(clause)) or 0
            page_ids = select(RelaySessionRecord.id).where(clause).order_by(
                RelaySessionRecord.last_seen_at.desc(), RelaySessionRecord.id.desc(),
            ).offset(offset).limit(limit)
            records = session.execute(select(
                RelaySessionRecord, func.coalesce(RelayEndpointGenerationRecord.generation, 0),
            ).outerjoin(RelayEndpointGenerationRecord, RelayEndpointGenerationRecord.endpoint_id == RelaySessionRecord.id
            ).where(RelaySessionRecord.id.in_(page_ids)).order_by(
                RelaySessionRecord.last_seen_at.desc(), RelaySessionRecord.id.desc())).all()
            collision_by_endpoint = {}
            if not compact:
                _, collision_by_endpoint = _dashboard_relay_identity_collisions(
                    session, as_of, endpoint_ids={record.id for record, _ in records},
                    include_summary=False,
                )
        activation = None if compact else page_activation(request, records, cutoff, factory)
        sessions = [_dashboard_relay_session(
            record, cutoff, activation,
            None if compact else collision_by_endpoint.get(record.id),
            scope_generation=generation,
        ) for record, generation in records]
        if compact:
            fields = (
                "id", "runtime", "session_ref", "container_ref", "title", "alias",
                "lifecycle", "destination_health", "last_seen_at",
            )
            sessions = [{field: item[field] for field in fields} for item in sessions]
        return JSONResponse(content={"sessions": sessions, "total": total, "offset": offset, "limit": limit,
                                     "as_of": _dashboard_time(as_of)})
    @app.post("/dashboard/api/relay/sessions/{endpoint_id}/work-refs")
    def dashboard_relay_work_ref(
        endpoint_id: str,
        action: Literal["attach", "detach"] = Body(),
        scope_ref: str = Body(min_length=1, max_length=512),
        local_ref: str = Body(min_length=1, max_length=512),
    ) -> JSONResponse:
        if relay_service is None:
            return JSONResponse(
                content={"error": "relay is not supported by the configured storage"},
                status_code=501,
            )
        try:
            result = relay_service.administer_work_ref(
                endpoint_id=endpoint_id,
                action=action,
                scope_ref=scope_ref,
                local_ref=local_ref,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except RelayNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RelayConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RelayUnavailableError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        return JSONResponse(content=result)
    @app.get("/dashboard/api/relay/messages/{message_id:path}/trace")
    @diagnostic
    def dashboard_relay_message_trace(
        request: Request,
        message_id: str,
        limit: int = Query(50, ge=1, le=100),
        after_sequence: int = Query(0, ge=0),
        as_of_sequence: int | None = Query(None, ge=0),
    ) -> JSONResponse:
        if relay_service is None:
            return JSONResponse(
                content={"error": "relay is not supported by the configured storage"},
                status_code=501,
            )
        try:
            result = relay_service.trace_message(
                message_id=message_id,
                limit=limit,
                after_sequence=after_sequence,
                as_of_sequence=as_of_sequence,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except RelayNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RelayUnavailableError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        return JSONResponse(content=result)

    @app.get("/dashboard/api/relay/operational-preview")
    @diagnostic
    def dashboard_relay_operational_preview(
        request: Request,
        limit: int = Query(50, ge=1, le=200),
        until: datetime | None = Query(None),
        before_created_at: datetime | None = Query(None),
        before_id: str | None = Query(None, min_length=1, max_length=128),
        trace_through_sequence: int | None = Query(None, ge=0, le=2**63 - 1),
        runtime: str | None = Query(None, min_length=1, max_length=32),
        container_ref: str | None = Query(None, min_length=1, max_length=255),
    ) -> JSONResponse:
        if (before_created_at is None) != (before_id is None):
            raise HTTPException(status_code=422, detail="before_created_at and before_id must be supplied together")
        if before_id is not None and (until is None or trace_through_sequence is None):
            raise HTTPException(status_code=422, detail="continuation requires until and trace_through_sequence")
        if runtime is not None:
            try:
                runtime = validate_runtime(runtime)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        storage = app.state.pallium_service._storage
        if not isinstance(storage, SQLiteStorageProvider):
            return JSONResponse(content={"error": "requires SQLite backend"}, status_code=501)
        factory = getattr(storage, "_relay_session_factory", storage._session_factory)
        with reader(request, factory) as session:
            # SQLite's legacy driver does not start a read snapshot for Session's implicit BEGIN.
            _begin_relay_snapshot(session)
            observed_at = datetime.now(timezone.utc)
            cutoff = _dashboard_utc(until) or observed_at
            before_at = _dashboard_utc(before_created_at)
            if cutoff > observed_at or (before_at is not None and before_at > cutoff):
                raise HTTPException(status_code=422, detail="cursor and until must not be in the future or outside until")
            highwater = session.scalar(select(func.max(RelayDeliveryTraceRecord.recorded_sequence))) or 0
            through = highwater if trace_through_sequence is None else trace_through_sequence
            if through > highwater:
                raise HTTPException(status_code=422, detail="trace_through_sequence exceeds available high-water; continuity is unknown")
            parent = aliased(RelayMessageRecord)
            created_order = func.coalesce(RelayMessageRecord.created_at, datetime.min.replace(tzinfo=timezone.utc))

            query = select(
                RelayDeliveryRecord.id.label("delivery_id"), RelayDeliveryRecord.message_id,
                RelayMessageRecord.id.is_not(None).label("message_available"), RelayMessageRecord.created_at,
                created_order.label("cursor_created_at"), RelayMessageRecord.sender_endpoint_id,
                RelayDeliveryRecord.recipient_endpoint_id, RelayDeliveryRecord.recipient_runtime,
                RelayMessageRecord.container_ref, RelayDeliveryRecord.state.label("stored_state"),
                RelayMessageRecord.expires_at, RelayDeliveryRecord.claimed_at, RelayDeliveryRecord.lease_expires_at,
                RelayDeliveryRecord.delivered_at, RelaySessionRecord.state.label("recipient_state"),
                RelaySessionRecord.last_seen_at.label("recipient_last_seen_at"),
                RelayCodexWakeReservationRecord.outcome.label("reservation_outcome"), RelayMessageRecord.in_reply_to,
                select(parent.id).where(parent.id == RelayMessageRecord.in_reply_to).correlate(RelayMessageRecord).exists().label("parent_exists"),
                RelayDeliveryRecord.trace_version, RelayDeliveryRecord.trace_pruned, RelayDeliveryRecord.trace_truncated,
            ).select_from(RelayDeliveryRecord).outerjoin(
                RelayMessageRecord, RelayMessageRecord.id == RelayDeliveryRecord.message_id,
            ).outerjoin(
                RelaySessionRecord, RelaySessionRecord.id == RelayDeliveryRecord.recipient_endpoint_id,
            ).outerjoin(
                RelayCodexWakeReservationRecord, RelayCodexWakeReservationRecord.delivery_id == RelayDeliveryRecord.id,
            ).where(created_order <= cutoff)
            if runtime is not None:
                query = query.where(RelayDeliveryRecord.recipient_runtime == runtime)
            if container_ref is not None:
                query = query.where(RelayMessageRecord.container_ref == container_ref)
            if before_at is not None:
                query = query.where(or_(created_order < before_at, and_(created_order == before_at, RelayDeliveryRecord.id < before_id)))
            page = session.execute(query.order_by(created_order.desc(), RelayDeliveryRecord.id.desc()).limit(limit + 1)).mappings().all()
            has_more, rows = len(page) > limit, [dict(row) for row in page[:limit]]
            reply_counts, trace_sequences = {}, {}
            if rows:
                reply_counts = dict(session.execute(select(
                    RelayMessageRecord.in_reply_to, func.count().label("linked_reply_count"),
                ).where(RelayMessageRecord.in_reply_to.in_(sorted({row["message_id"] for row in rows})))
                  .group_by(RelayMessageRecord.in_reply_to)).all())
                sequence_rows = session.execute(select(
                    RelayDeliveryTraceRecord.delivery_id,
                    func.max(RelayDeliveryTraceRecord.recorded_sequence).label("latest_sequence"),
                    func.max(case((RelayDeliveryTraceRecord.stage == "completed",
                                   RelayDeliveryTraceRecord.recorded_sequence))).label("completed_sequence"),
                ).where(
                    RelayDeliveryTraceRecord.delivery_id.in_([row["delivery_id"] for row in rows]),
                    RelayDeliveryTraceRecord.recorded_sequence <= through,
                ).group_by(RelayDeliveryTraceRecord.delivery_id)).mappings()
                trace_sequences = {row["delivery_id"]: row for row in sequence_rows}
            for row in rows:
                sequence = trace_sequences.get(row["delivery_id"], {})
                row.update(linked_reply_count=reply_counts.get(row["message_id"], 0),
                           latest_sequence=sequence.get("latest_sequence"),
                           completed_sequence=sequence.get("completed_sequence"))
            sequences = {row[key] for row in rows for key in ("latest_sequence", "completed_sequence") if row[key] is not None}
            traces = {}
            if sequences:
                trace_rows = session.execute(select(
                    RelayDeliveryTraceRecord.recorded_sequence, RelayDeliveryTraceRecord.delivery_id,
                    RelayDeliveryTraceRecord.message_id, RelayDeliveryTraceRecord.recorded_at,
                    RelayDeliveryTraceRecord.stage, RelayDeliveryTraceRecord.outcome,
                ).where(RelayDeliveryTraceRecord.recorded_sequence.in_(sequences))).mappings()
                traces = {row["recorded_sequence"]: row for row in trace_rows}
            items = [_dashboard_relay_operational_item(row, traces, observed_at) for row in rows]
        return JSONResponse(content={
            "items": items, "limit": limit, "has_more": has_more,
            "next_before_created_at": _dashboard_time(rows[-1]["cursor_created_at"]) if has_more else None,
            "next_before_id": rows[-1]["delivery_id"] if has_more else None,
            "until": _dashboard_time(cutoff), "observed_at": _dashboard_time(observed_at),
            "trace_through_sequence": through, "consistency": "creation_cutoff_trace_highwater_live_state",
            "evidence_notes": ["Mutable state is observed per page; this is not a frozen cross-page snapshot.",
                               "Missing or pruned evidence is unknown, not resolution or proof of recipient activity.",
                               "Keep filters unchanged throughout a scan; 200 rows bounds output, not SQLite scan work."],
        }, headers={"Cache-Control": "no-store"})

    @app.get("/dashboard/api/relay/messages")
    @diagnostic
    def dashboard_relay_messages(
        request: Request,
        limit: int = Query(50, ge=1, le=200),
        until: datetime | None = Query(None), before_created_at: datetime | None = Query(None), before_id: str | None = Query(None),
        since: datetime | None = Query(None), runtime: str | None = Query(None), container_ref: str | None = Query(None),
        endpoint_id: str | None = Query(None), peer_endpoint_id: str | None = Query(None),
        delivery_state: Literal["pending", "claimed", "delivered", "expired", "suppressed"] | None = Query(None),
    ) -> JSONResponse:
        if (before_created_at is None) != (before_id is None):
            raise HTTPException(status_code=422, detail="before_created_at and before_id must be supplied together")
        if peer_endpoint_id is not None and endpoint_id is None:
            raise HTTPException(status_code=422, detail="peer_endpoint_id requires endpoint_id")
        storage = app.state.pallium_service._storage
        if not isinstance(storage, SQLiteStorageProvider):
            return JSONResponse(content={"error": "requires SQLite backend"}, status_code=501)
        as_of = _dashboard_utc(until) or datetime.now(timezone.utc)
        since = _dashboard_utc(since)
        before_created_at = _dashboard_utc(before_created_at)
        clause = RelayMessageRecord.created_at <= as_of
        if since is not None:
            clause = and_(clause, RelayMessageRecord.created_at >= since)
        if runtime is not None:
            clause = and_(clause, RelayMessageRecord.sender_runtime == runtime)
        if container_ref is not None:
            clause = and_(clause, RelayMessageRecord.container_ref == container_ref)
        delivery_filter = select(RelayDeliveryRecord.id).where(RelayDeliveryRecord.message_id == RelayMessageRecord.id)
        if endpoint_id is not None:
            endpoint_match = or_(RelayMessageRecord.sender_endpoint_id == endpoint_id,
                                 delivery_filter.where(RelayDeliveryRecord.recipient_endpoint_id == endpoint_id).exists())
            clause = and_(clause, endpoint_match)
            if peer_endpoint_id is not None:
                pair_match = or_(and_(RelayMessageRecord.sender_endpoint_id == endpoint_id,
                                      delivery_filter.where(RelayDeliveryRecord.recipient_endpoint_id == peer_endpoint_id).exists()),
                                 and_(RelayMessageRecord.sender_endpoint_id == peer_endpoint_id,
                                      delivery_filter.where(RelayDeliveryRecord.recipient_endpoint_id == endpoint_id).exists()))
                clause = and_(clause, pair_match)
        if delivery_state is not None:
            effective_delivery_state = (
                or_(RelayDeliveryRecord.state == "expired", and_(
                    RelayDeliveryRecord.state.in_(("pending", "claimed")), RelayMessageRecord.expires_at <= as_of,
                )) if delivery_state == "expired" else (
                    and_(RelayDeliveryRecord.state == delivery_state, RelayMessageRecord.expires_at > as_of)
                    if delivery_state in ("pending", "claimed") else RelayDeliveryRecord.state == delivery_state
                )
            )
            clause = and_(clause, delivery_filter.where(effective_delivery_state).exists())
        factory = getattr(storage, "_relay_session_factory", storage._session_factory)
        with reader(request, factory) as session:
            _begin_relay_snapshot(session)
            total, page = _dashboard_page(
                session, RelayMessageRecord,
                select(RelayMessageRecord.id, RelayMessageRecord.created_at.label("at")).where(clause),
                limit=limit + 1, before=(before_created_at, before_id) if before_created_at is not None else None,
            )
            has_more, messages = len(page) > limit, page[:limit]
            message_ids = [message.id for message in messages]
            delivery_query = select(RelayDeliveryRecord).where(RelayDeliveryRecord.message_id.in_(message_ids)).order_by(RelayDeliveryRecord.id)
            deliveries = session.scalars(delivery_query).all() if message_ids else []
            endpoint_ids = {message.sender_endpoint_id for message in messages if message.sender_endpoint_id}
            endpoint_ids.update(delivery.recipient_endpoint_id for delivery in deliveries if delivery.recipient_endpoint_id)
            endpoint_records = session.execute(select(
                RelaySessionRecord, func.coalesce(RelayEndpointGenerationRecord.generation, 0),
            ).outerjoin(RelayEndpointGenerationRecord, RelayEndpointGenerationRecord.endpoint_id == RelaySessionRecord.id
            ).where(RelaySessionRecord.id.in_(endpoint_ids))).all() if endpoint_ids else []
            _, collision_by_endpoint = _dashboard_relay_identity_collisions(
                session, as_of, endpoint_ids=endpoint_ids,
                include_summary=False,
            )
        activation = page_activation(request, endpoint_records, as_of - timedelta(hours=24), factory)
        endpoint_views = {record.id: _dashboard_relay_session(
            record, as_of - timedelta(hours=24), activation, collision_by_endpoint.get(record.id),
            scope_generation=generation,
        ) for record, generation in endpoint_records}
        deliveries_by_message: dict[str, list[dict]] = {}
        message_by_id = {message.id: message for message in messages}
        for delivery in deliveries:
            expires = _dashboard_utc(message_by_id[delivery.message_id].expires_at)
            effective_state = "expired" if delivery.state in ("pending", "claimed") and expires <= as_of else delivery.state
            if delivery_state is not None and effective_state != delivery_state:
                continue
            delivery_view = {"id": delivery.id,
                "recipient_runtime": delivery.recipient_runtime, "recipient_session_ref": delivery.recipient_session_ref,
                "recipient_endpoint_id": delivery.recipient_endpoint_id, "recipient_container_ref": delivery.recipient_container_ref,
                "state": effective_state, "claimed_at": _dashboard_time(delivery.claimed_at),
                "lease_expires_at": _dashboard_time(delivery.lease_expires_at), "delivered_at": _dashboard_time(delivery.delivered_at),
                "attempts": delivery.attempts}
            endpoint = endpoint_views.get(delivery.recipient_endpoint_id)
            delivery_view["activation"] = endpoint["activation"] if endpoint else activation({})
            deliveries_by_message.setdefault(delivery.message_id, []).append(delivery_view)
        items = []
        for message in messages:
            expires = _dashboard_utc(message.expires_at)
            durable = expires.year >= 9999
            items.append({"id": message.id, "sender_runtime": message.sender_runtime, "sender_session_ref": message.sender_session_ref,
                "sender_endpoint_id": message.sender_endpoint_id, "recipient_selector": message.recipient_selector,
                "container_ref": message.container_ref,
                "payload": redact_sensitive(message.payload) if message.payload else message.payload, "redacted": bool(message.redacted),
                "in_reply_to": message.in_reply_to, "created_at": _dashboard_time(message.created_at),
                "expires_at": None if durable else _dashboard_time(expires), "effective_expired": not durable and expires <= as_of,
                "deliveries": deliveries_by_message.get(message.id, [])})
        return JSONResponse(content={"messages": items, "endpoint_sessions": list(endpoint_views.values()),
                                     "total": total, "limit": limit, "until": _dashboard_time(as_of),
                                     "as_of": _dashboard_time(as_of), "has_more": has_more,
                                     "next_before_created_at": _dashboard_time(messages[-1].created_at) if has_more else None,
                                     "next_before_id": messages[-1].id if has_more else None})
    @app.get("/dashboard/api/memories")
    @diagnostic
    def dashboard_memories(
        request: Request,
        type: str | None = Query(None),
        lifecycle: str | None = Query(None),
        container_ref: str | None = Query(None),
        search: str | None = Query(None),
        limit: int = Query(50, ge=1),
        offset: int = Query(0, ge=0),
        sort: str | None = Query(None),
        include_soft_deleted: bool = Query(False),
        include_candidates: bool = Query(False),
    ) -> JSONResponse:
        limit = min(limit, 200)
        service = app.state.pallium_service
        storage = service._storage
        if not isinstance(storage, SQLiteStorageProvider):
            return JSONResponse(content={"error": "requires SQLite backend"}, status_code=501)

        with reader(request, storage._session_factory) as session:
            stmt = select(MemoryObjectRecord)
            count_stmt = select(func.count()).select_from(MemoryObjectRecord)

            if type is not None:
                stmt = stmt.where(MemoryObjectRecord.type == type)
                count_stmt = count_stmt.where(MemoryObjectRecord.type == type)
            if lifecycle == "flagged":
                # Pseudo-lifecycle: memories with at least one flag entry
                flagged_ids = select(MemoryFlagRecord.memory_object_id).distinct().scalar_subquery()
                stmt = stmt.where(MemoryObjectRecord.id.in_(flagged_ids))
                count_stmt = count_stmt.where(MemoryObjectRecord.id.in_(flagged_ids))
            elif lifecycle is not None:
                stmt = stmt.where(MemoryObjectRecord.lifecycle == lifecycle)
                count_stmt = count_stmt.where(MemoryObjectRecord.lifecycle == lifecycle)
            elif not include_candidates:
                # PR 3 of operational_fact redesign: default filter —
                # hide ``candidate`` (and any future non-allowlist)
                # rows unless the caller explicitly passes
                # ``include_candidates=1`` or an exact
                # ``?lifecycle=candidate`` filter. Mirrors the storage
                # default at ``list_memory_objects``.
                stmt = stmt.where(
                    MemoryObjectRecord.lifecycle.in_(_DASHBOARD_VISIBLE_LIFECYCLES)
                )
                count_stmt = count_stmt.where(
                    MemoryObjectRecord.lifecycle.in_(_DASHBOARD_VISIBLE_LIFECYCLES)
                )
            if container_ref is not None:
                stmt = stmt.where(MemoryObjectRecord.container_ref == container_ref)
                count_stmt = count_stmt.where(MemoryObjectRecord.container_ref == container_ref)
            if search is not None and search.strip():
                like_pattern = f"%{search.strip()}%"
                stmt = stmt.where(MemoryObjectRecord.payload_json.ilike(like_pattern))
                count_stmt = count_stmt.where(MemoryObjectRecord.payload_json.ilike(like_pattern))
            if not include_soft_deleted:
                # PR 1 of operational_fact redesign: exclude tombstones
                # from the default dashboard view. Audit UI can pass
                # ``?include_soft_deleted=1`` to review purged rows.
                stmt = stmt.where(MemoryObjectRecord.is_soft_deleted == 0)
                count_stmt = count_stmt.where(MemoryObjectRecord.is_soft_deleted == 0)

            if sort == "most_negative":
                # Left-join feedback counts so we can order by not_relevant count descending
                neg_count = (
                    select(
                        MemoryFeedbackRecord.memory_object_id,
                        func.count().label("cnt"),
                    )
                    .where(MemoryFeedbackRecord.rating == "not_relevant")
                    .group_by(MemoryFeedbackRecord.memory_object_id)
                    .subquery()
                )
                stmt = (
                    stmt.outerjoin(neg_count, MemoryObjectRecord.id == neg_count.c.memory_object_id)
                    .order_by(func.coalesce(neg_count.c.cnt, 0).desc(), MemoryObjectRecord.created_at.desc())
                )
            if search and search.strip() and sort != "most_negative":
                keys = stmt.with_only_columns(MemoryObjectRecord.id, MemoryObjectRecord.created_at.label("at"))
                total, records = _dashboard_page(session, MemoryObjectRecord, keys, offset=offset, limit=limit)
            else:
                total = session.scalar(count_stmt) or 0
                if sort != "most_negative":
                    stmt = stmt.order_by(MemoryObjectRecord.created_at.desc())
                records = session.scalars(stmt.offset(offset).limit(limit)).all()

            memory_ids = [r.id for r in records]

            # Batch-fetch feedback counts for these memories
            feedback_counts: dict[str, dict[str, int]] = {}
            if memory_ids:
                fb_rows = session.execute(
                    select(
                        MemoryFeedbackRecord.memory_object_id,
                        MemoryFeedbackRecord.rating,
                        func.count(),
                    )
                    .where(MemoryFeedbackRecord.memory_object_id.in_(memory_ids))
                    .group_by(MemoryFeedbackRecord.memory_object_id, MemoryFeedbackRecord.rating)
                ).all()
                for mem_id, rating, count in fb_rows:
                    feedback_counts.setdefault(mem_id, {"relevant": 0, "not_relevant": 0})
                    feedback_counts[mem_id][rating] = count

        memories = []
        for rec in records:
            payload = json.loads(rec.payload_json) if rec.payload_json else {}
            envelope = json.loads(rec.envelope_json) if rec.envelope_json else {}
            confidence = envelope.get("confidence", "unknown")
            created_at = rec.created_at
            if created_at and created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)

            fb = feedback_counts.get(rec.id)

            # Prefer the stored subject column when populated; fall
            # back to the shared subject helper so older rows (subject
            # column NULL before the writer landed) and types whose
            # subject lives only in payload still surface cleanly.
            subject = rec.subject or subject_text_for_payload(rec.type, payload)
            display_text = _extract_display_text(payload) or subject

            memories.append({
                "id": rec.id,
                "type": rec.type,
                "lifecycle": rec.lifecycle,
                "container_ref": rec.container_ref,
                "display_text": display_text,
                "confidence": confidence,
                "created_at": created_at.isoformat() if created_at else None,
                "visibility": rec.visibility,
                "actor_ref": rec.actor_ref,
                "origin_agent_id": rec.origin_agent_id,
                "origin_session_id": rec.origin_session_id,
                "subject": subject,
                "schema_id": rec.schema_id,
                "payload": payload,
                "feedback": fb,
            })

        return JSONResponse(content={
            "memories": memories,
            "total": total,
            "offset": offset,
            "limit": limit,
        })

    @app.get("/dashboard/api/memories/{memory_object_id}/feedback")
    @diagnostic
    def dashboard_memory_feedback(request: Request, memory_object_id: str) -> JSONResponse:
        service = app.state.pallium_service
        storage = service._storage
        if not isinstance(storage, SQLiteStorageProvider):
            return JSONResponse(content={"error": "requires SQLite backend"}, status_code=501)

        with reader(request, storage._session_factory) as session:
            rows = session.scalars(
                select(MemoryFeedbackRecord)
                .where(MemoryFeedbackRecord.memory_object_id == memory_object_id)
                .order_by(MemoryFeedbackRecord.created_at.desc())
            ).all()

        items = []
        for r in rows:
            created_at = r.created_at
            if created_at and created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            items.append({
                "id": r.id,
                "rating": r.rating,
                "reason": r.reason,
                "query_context": r.query_context,
                "rater_ref": r.rater_ref,
                "created_at": created_at.isoformat() if created_at else None,
            })

        return JSONResponse(content={"items": items})

    @app.get("/dashboard/api/memories/{memory_object_id}/flags")
    @diagnostic
    def dashboard_memory_flags(request: Request, memory_object_id: str) -> JSONResponse:
        service = app.state.pallium_service
        storage = service._storage
        if not isinstance(storage, SQLiteStorageProvider):
            return JSONResponse(content={"error": "requires SQLite backend"}, status_code=501)

        with reader(request, storage._session_factory) as session:
            rows = session.scalars(
                select(MemoryFlagRecord)
                .where(MemoryFlagRecord.memory_object_id == memory_object_id)
                .order_by(MemoryFlagRecord.flagged_at.desc())
            ).all()

        items = []
        for r in rows:
            flagged_at = r.flagged_at
            if flagged_at and flagged_at.tzinfo is None:
                flagged_at = flagged_at.replace(tzinfo=timezone.utc)
            items.append({
                "id": r.id,
                "reason": r.reason,
                "source_ref": r.source_ref,
                "flagged_at": flagged_at.isoformat() if flagged_at else None,
            })

        return JSONResponse(content={"items": items})

    def _get_metrics_store(request: Request) -> MetricsStore | None:
        store = getattr(app.state, "metrics_store", None)
        if isinstance(store, MetricsStore) and getattr(request.state, "dashboard_interrupted", None):
            return MetricsStore(lambda: reader(request, store._session_factory))
        return store

    @app.get("/dashboard/api/metrics/query")
    @diagnostic
    def dashboard_metrics_query(
        request: Request,
        category: str | None = Query(None),
        event_type: str | None = Query(None),
        container_ref: str | None = Query(None),
        thread_ref: str | None = Query(None),
        since: str | None = Query(None),
        until: str | None = Query(None),
        limit: int = Query(100, ge=1),
    ) -> JSONResponse:
        metrics_store = _get_metrics_store(request)
        if metrics_store is None:
            return JSONResponse(content={"error": "requires SQLite backend"}, status_code=501)

        limit = min(limit, 1000)

        since_dt: datetime | None = None
        until_dt: datetime | None = None
        if since is not None:
            try:
                since_dt = datetime.fromisoformat(since)
                if since_dt.tzinfo is None:
                    since_dt = since_dt.replace(tzinfo=timezone.utc)
            except ValueError:
                return JSONResponse(content={"error": "invalid 'since' datetime"}, status_code=422)
        if until is not None:
            try:
                until_dt = datetime.fromisoformat(until)
                if until_dt.tzinfo is None:
                    until_dt = until_dt.replace(tzinfo=timezone.utc)
            except ValueError:
                return JSONResponse(content={"error": "invalid 'until' datetime"}, status_code=422)

        rows = metrics_store.query(
            category=category,
            event_type=event_type,
            container_ref=container_ref,
            thread_ref=thread_ref,
            since=since_dt,
            until=until_dt,
            limit=limit,
        )

        metrics = []
        for row in rows:
            ts = row.timestamp
            if ts is not None and ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            metrics.append({
                "id": row.id,
                "timestamp": ts.isoformat() if ts else None,
                "category": row.category,
                "event_type": row.event_type,
                "container_ref": row.container_ref,
                "thread_ref": row.thread_ref,
                "actor_ref": row.actor_ref,
                "value": row.value,
                "payload": row.payload,
            })

        return JSONResponse(content={"metrics": metrics, "count": len(metrics)})

    @app.get("/dashboard/api/metrics/aggregate")
    @diagnostic
    def dashboard_metrics_aggregate(
        request: Request,
        category: str = Query(...),
        event_type: str | None = Query(None),
        container_ref: str | None = Query(None),
        since: str | None = Query(None),
        until: str | None = Query(None),
        group_by: str | None = Query(None),
    ) -> JSONResponse:
        metrics_store = _get_metrics_store(request)
        if metrics_store is None:
            return JSONResponse(content={"error": "requires SQLite backend"}, status_code=501)

        resolved_group_by = group_by or "day"
        if resolved_group_by not in ("hour", "day", "week"):
            return JSONResponse(
                content={"error": "group_by must be one of: hour, day, week"},
                status_code=422,
            )

        since_dt: datetime | None = None
        until_dt: datetime | None = None
        if since is not None:
            try:
                since_dt = datetime.fromisoformat(since)
                if since_dt.tzinfo is None:
                    since_dt = since_dt.replace(tzinfo=timezone.utc)
            except ValueError:
                return JSONResponse(content={"error": "invalid 'since' datetime"}, status_code=422)
        if until is not None:
            try:
                until_dt = datetime.fromisoformat(until)
                if until_dt.tzinfo is None:
                    until_dt = until_dt.replace(tzinfo=timezone.utc)
            except ValueError:
                return JSONResponse(content={"error": "invalid 'until' datetime"}, status_code=422)

        buckets = metrics_store.aggregate(
            category=category,
            event_type=event_type,
            container_ref=container_ref,
            since=since_dt,
            until=until_dt,
            group_by=resolved_group_by,
        )

        return JSONResponse(content={
            "buckets": [
                {
                    "bucket": b.bucket,
                    "event_type": b.event_type,
                    "count": b.count,
                    "sum_value": b.sum_value,
                    "avg_value": b.avg_value,
                }
                for b in buckets
            ]
        })

    @app.get("/dashboard/api/metrics/totals")
    @diagnostic
    def dashboard_metrics_totals(
        request: Request,
        category: str = Query(...),
        container_ref: str | None = Query(None),
        window_hours: int = Query(24, ge=1, le=720),
    ) -> JSONResponse:
        """Returns per-event_type totals for two windows in one round-trip:
        - `recent`: events in the last `window_hours` (default 24h)
        - `alltime`: every event ever recorded for this category

        Each window maps event_type -> {count, sum_value}. Sum is the
        SUM(value) — useful for events whose `value` carries a count
        (e.g. injection.value = blocks_injected).
        """
        metrics_store = _get_metrics_store(request)
        if metrics_store is None:
            return JSONResponse(content={"error": "requires SQLite backend"}, status_code=501)

        now = datetime.now(tz=timezone.utc)
        cutoff = now - timedelta(hours=window_hours)

        recent_buckets = metrics_store.aggregate(
            category=category,
            container_ref=container_ref,
            since=cutoff,
            group_by="day",
        )
        alltime_buckets = metrics_store.aggregate(
            category=category,
            container_ref=container_ref,
            group_by="day",
        )

        def _fold(buckets) -> dict[str, dict[str, float]]:
            out: dict[str, dict[str, float]] = {}
            for b in buckets:
                slot = out.setdefault(b.event_type, {"count": 0, "sum_value": 0.0})
                slot["count"] += b.count
                slot["sum_value"] += b.sum_value
            return out

        return JSONResponse(content={
            "category": category,
            "container_ref": container_ref,
            "window_hours": window_hours,
            "recent": _fold(recent_buckets),
            "alltime": _fold(alltime_buckets),
            "as_of": now.isoformat(),
        })

    @app.get("/dashboard/api/feedback/stats")
    @diagnostic
    def dashboard_feedback_stats(request: Request) -> JSONResponse:
        service = app.state.pallium_service
        storage = service._storage
        if not isinstance(storage, SQLiteStorageProvider):
            return JSONResponse(content={"error": "requires SQLite backend"}, status_code=501)

        cutoff = datetime.now(tz=timezone.utc) - timedelta(hours=24)

        with reader(request, storage._session_factory) as session:
            rows = session.execute(
                select(MemoryFeedbackRecord.rating, func.count())
                .group_by(MemoryFeedbackRecord.rating)
            ).all()
            rows_24h = session.execute(
                select(MemoryFeedbackRecord.rating, func.count())
                .where(MemoryFeedbackRecord.created_at >= cutoff)
                .group_by(MemoryFeedbackRecord.rating)
            ).all()

        counts = {"relevant": 0, "not_relevant": 0}
        for rating, count in rows:
            counts[rating] = count

        counts_24h = {"relevant": 0, "not_relevant": 0}
        for rating, count in rows_24h:
            counts_24h[rating] = count

        total = counts["relevant"] + counts["not_relevant"]
        total_24h = counts_24h["relevant"] + counts_24h["not_relevant"]
        return JSONResponse(content={
            "total": total,
            "relevant": counts["relevant"],
            "not_relevant": counts["not_relevant"],
            "not_relevant_rate": round(counts["not_relevant"] / total, 3) if total > 0 else None,
            "total_24h": total_24h,
            "not_relevant_24h": counts_24h["not_relevant"],
            "not_relevant_rate_24h": round(counts_24h["not_relevant"] / total_24h, 3) if total_24h > 0 else None,
        })
