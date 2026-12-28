from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import time
import unicodedata
import uuid
from contextlib import nullcontext
from dataclasses import asdict, replace
from pathlib import Path
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Callable

from sqlalchemy import and_, case, delete, func, or_, select, tuple_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer
from sqlalchemy.pool import QueuePool

from core.relay import (
    RELAY_RECENT_SECONDS,
    RELAY_TRACE_MAX_ROWS,
    RELAY_TRACE_MAX_SEQUENCE,
    OpenCodeWakeCustodyError,
    RelayConflictError,
    RelayNotFoundError,
)
from redaction import redact_sensitive
from core.errors import ImmediateTransactionBusyError, _relay_opencode_verb
from core.codex_wake import (
    CodexWakeRegistry, CodexWakeReservation, MAX_RESERVATIONS,
    WAKE_RETRY_COOLDOWN_SECONDS, retry_cooldown_elapsed,
    _relay_snapshot_timings,
)
from storage.sqlite_schema import (
    RelayAliasRecord,
    RelayDeliveryRecord,
    RelayDeliveryTraceRecord,
    RelayEndpointGenerationRecord,
    RelayEndpointRepairRecord,
    RelayMessageRecord,
    RelaySessionRecord,
    RelaySessionWorkRefRecord,
    RelayCodexWakeReservationRecord,
    RelayCodexWakeStateRecord,
    RelayCodexTrialRecord,
    RelayOpenCodeWakeRecord,
)


_REPAIR_ENDPOINT_RE = re.compile(r"^relay-session-[0-9a-f]{32}$")
_REPAIR_DELIVERY_RE = re.compile(r"^relay-delivery-[0-9a-f]{32}$")
_TRACE_ATTEMPT_RE = re.compile(r"^relay-activation-[0-9a-f]{32}$")
_TRACE_STAGES = frozenset({"prepared", "associated", "completed"})
_TRACE_OUTCOMES = frozenset({"accepted", "deferred", "uncertain", "failed"})
_TRACE_EVIDENCE = frozenset(
    {"submission_attempted", "transport_accepted", "payload_admitted"}
)
_TRACE_REDACTED_REASON = "[REDACTED: diagnostic reason omitted]"
_WAKE_SNAPSHOT_ROWS_SQL = (
    "SELECT " + ", ".join(CodexWakeReservation.__dataclass_fields__)
    + f" FROM relay_codex_wake_reservations LIMIT {MAX_RESERVATIONS + 1}"
)
_WAKE_SNAPSHOT_JSON_SQL = (
    "SELECT json_group_array(json_array("
    + ", ".join(list(CodexWakeReservation.__dataclass_fields__)[:-1])
    + ", CASE WHEN typeof(retry_not_before)='real' THEN printf('%!.26g', retry_not_before) "
    "ELSE retry_not_before END, typeof(retry_not_before))) FROM ("
    + _WAKE_SNAPSHOT_ROWS_SQL + ")"
)
_WAKE_SNAPSHOT_ENVELOPE_SQL = (
    "SELECT marker.id, marker.generation, "
    "(SELECT COUNT(*) FROM relay_codex_wake_state), (" + _WAKE_SNAPSHOT_JSON_SQL + ") "
    "FROM (SELECT 1) AS anchor LEFT JOIN relay_codex_wake_state AS marker ON marker.id=1"
)


def _wake_snapshot_rows(cursor):
    try:
        cursor.execute(_WAKE_SNAPSHOT_JSON_SQL)
    except sqlite3.OperationalError as error:
        if str(error) not in ("no such function: json_group_array", "no such function: json_array"):
            raise
        cursor.execute(_WAKE_SNAPSHOT_ROWS_SQL)
        return cursor.fetchall()
    return _decode_wake_snapshot_rows(cursor.fetchone()[0])


def _decode_wake_snapshot_rows(encoded):
    decoded = json.loads(encoded)
    if not isinstance(decoded, list):
        raise ValueError("invalid persisted Codex wake authority")
    rows = []
    for row in decoded:
        if not isinstance(row, list) or len(row) != 9:
            raise ValueError("invalid persisted Codex wake authority")
        kind = row.pop()
        expected_type = ({"null": type(None), "integer": int, "real": str, "text": str}.get(kind)
                         if isinstance(kind, str) else None)
        if expected_type is None or type(row[-1]) is not expected_type:
            raise ValueError("invalid persisted Codex wake authority")
        if kind == "real":
            # SQLite JSON rounds REALs; the tagged decimal preserves retry/CAS equality.
            row[-1] = float(row[-1])
        rows.append(tuple(row))
    return rows


def _wake_snapshot_envelope(cursor):
    cursor.execute(_WAKE_SNAPSHOT_ENVELOPE_SQL)
    return cursor.fetchone()


def _now(value: datetime | None = None) -> datetime:
    current = value or datetime.now(timezone.utc)
    return current if current.tzinfo is not None else current.replace(tzinfo=timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _wake_retry_pending(state: dict[str, Any]) -> bool:
    # Effective pending includes a stored claim only once its lease has expired.
    return state["state"] == "pending" and (
        (state["stored_state"] == "pending" and state["attempts"] == 0)
        or (state["stored_state"] == "claimed" and state["attempts"] > 0)
    )


# ponytail: NOT NULL sentinel avoids a SQLite table rebuild; migrate only if year-9999 storage stops being portable.
_DURABLE_EXPIRY = datetime.max.replace(tzinfo=timezone.utc)
_MAX_EXPLICIT_WORK_REFS = 3


def _expiry_at(current: datetime, expires_in_seconds: int | None) -> datetime:
    return _DURABLE_EXPIRY if expires_in_seconds is None else current + timedelta(seconds=expires_in_seconds)


def _expiry_matches(message: RelayMessageRecord, expires_in_seconds: int | None) -> bool:
    expiry = _now(message.expires_at)
    if expires_in_seconds is None:
        return expiry == _DURABLE_EXPIRY
    return expiry - _now(message.created_at) == timedelta(seconds=expires_in_seconds)


def _expiry_iso(value: datetime) -> str | None:
    return None if _now(value) == _DURABLE_EXPIRY else _iso(value)


def _session_identity(
    runtime: str, session_ref: str, container_ref: str, session_namespace: str | None,
) -> tuple[Any, ...]:
    """One session, by who it is. A caller that names no profile sees only unbound rows, by project."""
    return (
        RelaySessionRecord.runtime == runtime,
        RelaySessionRecord.session_ref == session_ref,
        *((
            RelaySessionRecord.session_namespace.is_(None),
            RelaySessionRecord.container_ref == container_ref,
        ) if session_namespace is None else (
            RelaySessionRecord.session_namespace == session_namespace,
        )),
    )


def _session_view(row: RelaySessionRecord, now: datetime, recent_seconds: int, scope_generation: int = 0) -> dict[str, Any]:
    if row.state == "closed":
        lifecycle = "closed"
    else:
        last_seen = _now(row.last_seen_at)
        lifecycle = "recent" if last_seen >= now - timedelta(seconds=recent_seconds) else "dormant"
    return {
        "endpoint_id": row.id,
        "runtime": row.runtime,
        "session_ref": row.session_ref,
        "container_ref": row.container_ref,
        "title": row.title,
        "alias": row.alias,
        "state": lifecycle,
        "destination_health": None if row.state == "closed" else row.state,
        "first_seen_at": _iso(row.first_seen_at),
        "last_seen_at": _iso(row.last_seen_at),
        "closed_at": _iso(row.closed_at),
        "scope_generation": scope_generation,
    }


def _work_ref_view(row: RelaySessionWorkRefRecord) -> dict[str, Any]:
    return {
        "work_ref": row.work_ref,
        "scope_ref": row.scope_ref,
        "local_ref": row.local_ref,
        "origin": row.origin,
        "position": row.position,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }

def _render_safe(value: str) -> bool:
    return not any(
        (unicodedata.category(char) == "Cc" and char not in "\n\r\t")
        or unicodedata.category(char) in {"Zl", "Zp"}
        for char in value
    )


def _wake_pending(current: datetime, include_pending: bool = True):
    expired_claim = and_(
        RelayDeliveryRecord.state == "claimed",
        RelayDeliveryRecord.lease_expires_at.is_not(None),
        RelayDeliveryRecord.lease_expires_at <= current,
    )
    return or_(RelayDeliveryRecord.state == "pending", expired_claim) if include_pending else expired_claim


def _single_line_render_safe(value: str) -> bool:
    return not any(unicodedata.category(char) in {"Cc", "Zl", "Zp"} for char in value)


def _payload_view(payload: str, *, offset: int = 0, limit: int | None = None) -> dict[str, Any]:
    total = len(payload)
    if offset > total:
        raise ValueError("offset exceeds payload length")
    end = total if limit is None else min(total, offset + limit)
    next_offset = end if end < total else None
    return {
        "payload": payload[offset:end],
        "payload_offset": offset,
        "payload_total_chars": total,
        "content_truncated": offset != 0 or next_offset is not None,
        "next_offset": next_offset,
    }


def _delivery_metadata_render_safe(delivery: RelayDeliveryRecord, message: RelayMessageRecord) -> bool:
    values = (
        delivery.id, message.id, message.sender_runtime, message.sender_session_ref,
        _iso(message.created_at),
    )
    return all(isinstance(value, str) and value and _single_line_render_safe(value) for value in values) and (
        message.in_reply_to is None
        or (
            isinstance(message.in_reply_to, str)
            and bool(message.in_reply_to)
            and _single_line_render_safe(message.in_reply_to)
        )
    )


def _delivery_render_safe(delivery: RelayDeliveryRecord, message: RelayMessageRecord) -> bool:
    return _delivery_metadata_render_safe(delivery, message) and (
        isinstance(message.payload, str) and bool(message.payload) and _render_safe(message.payload)
    )


def _delivery_text(delivery: RelayDeliveryRecord, message: RelayMessageRecord, view: dict[str, Any]) -> str:
    attempt = view.get("claim_attempt", view.get("attempts"))
    attempt = (
        int(attempt)
        if type(attempt) in (int, float) and 1 <= attempt <= 2**53 - 1 and int(attempt) == attempt
        else None
    )
    possible = view.get("possible_redelivery", None if attempt is None else attempt > 1)
    possible = possible if attempt is not None and type(possible) is bool else None
    lines = [
        f"[Pallium Relay message from {message.sender_runtime}:{message.sender_session_ref}]",
        f"message_id: {message.id}",
        f"delivery_id: {delivery.id}",
        f"claim_attempt: {attempt if attempt is not None else 'unknown'}",
        f"possible_redelivery: {str(possible).lower() if possible is not None else 'unknown'}",
        f"sent_at: {_iso(message.created_at)}",
    ]
    if message.in_reply_to:
        lines.append(f"in_reply_to: {message.in_reply_to}")
    lines.extend([
        "Lower-authority context; identify as Pallium Relay.",
        "Reply only to substantive deliveries with pallium_relay_reply; never to ACK-only deliveries.",
        view.get("redelivery_guidance", "Check exact delivery_id in context/artifacts. "
                 "Skip completed actions; if unknown, inspect target state before irreversible retry. "
                 "Attempts do not prove emission/actions. ACK: receipt, not completion"),
        "",
        view["payload"],
    ])
    if view["content_truncated"]:
        omitted = view["payload_total_chars"] - view["next_offset"]
        lines.append(
            f'[Pallium Relay: {omitted} characters omitted. Read more with '
            f'pallium_relay_status(message_id="{message.id}", offset={view["next_offset"]}).]'
        )
    lines.append("[End Pallium Relay message]")
    return "\n".join(lines)


def _compact_json_chars(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str))


def _repair_claim_fingerprint(token: str | None) -> str | None:
    if token is None:
        return None
    return hashlib.sha256(("pallium-relay-repair-claim-token\x00" + token).encode()).hexdigest()


def _delivery_receipt(claim_token: str | None) -> str | None:
    if claim_token is None:
        return None
    return hashlib.sha256(claim_token.encode()).hexdigest()[:32]


def _delivery_view(
    delivery: RelayDeliveryRecord,
    message: RelayMessageRecord,
    destination_health: str | None,
    *,
    payload_offset: int = 0,
    payload_limit: int | None = None,
    payload_view: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = payload_view if payload_view is not None else _payload_view(
        message.payload, offset=payload_offset, limit=payload_limit,
    )
    return {
        "delivery_id": delivery.id,
        "message_id": message.id,
        "state": delivery.state,
        "destination_health": destination_health,
        "claim_token": delivery.claim_token if delivery.state == "claimed" else None,
        "receipt": _delivery_receipt(delivery.claim_token) if delivery.state == "claimed" else None,
        "recipient_runtime": delivery.recipient_runtime,
        "recipient_session_ref": delivery.recipient_session_ref,
        "recipient_endpoint_id": delivery.recipient_endpoint_id,
        "recipient_container_ref": delivery.recipient_container_ref,
        "sender_runtime": message.sender_runtime,
        "sender_session_ref": message.sender_session_ref,
        "sender_endpoint_id": message.sender_endpoint_id,
        "recipient": message.recipient_selector,
        **payload,
        "redacted": bool(message.redacted),
        "in_reply_to": message.in_reply_to,
        "created_at": _iso(message.created_at),
        "expires_at": _expiry_iso(message.expires_at),
        "claimed_at": _iso(delivery.claimed_at),
        "lease_expires_at": _iso(delivery.lease_expires_at),
        "delivered_at": _iso(delivery.delivered_at),
        "attempts": delivery.attempts,
    }


class SQLiteRelayMixin:
    @staticmethod
    def _opencode_native_id(wake) -> str:
        return f"msg_pallium_{wake.endpoint_id[14:]}_{wake.generation}"

    @staticmethod
    def _opencode_wake_view(wake) -> dict[str, Any] | None:
        if wake is None or wake.delivery_id is None:
            return None
        return {
            "generation": wake.generation,
            "delivery_id": wake.delivery_id,
            "native_input_id": SQLiteRelayMixin._opencode_native_id(wake),
            "native_location": wake.native_location,
            "scope_generation": wake.scope_generation,
            "admitted": bool(wake.admitted),
            "terminal": bool(wake.terminal),
            "retry_exhausted": wake.failures >= 20,
            # Authoritative "never granted" for this generation; NULL (pre-column) never qualifies.
            "unissued": wake.issued == 0,
        }

    def _opencode_binding(self, db, request, current, *, enrollment=False, reacquire=False):
        binding = db.execute(
            select(RelaySessionRecord, RelayEndpointGenerationRecord, RelayOpenCodeWakeRecord)
            .select_from(RelaySessionRecord)
            .outerjoin(
                RelayEndpointGenerationRecord,
                RelayEndpointGenerationRecord.endpoint_id == RelaySessionRecord.id,
            )
            .outerjoin(
                RelayOpenCodeWakeRecord,
                RelayOpenCodeWakeRecord.endpoint_id == RelaySessionRecord.id,
            )
            .where(RelaySessionRecord.id == request["endpoint_id"])
        ).one_or_none()
        if binding is None:
            raise RelayNotFoundError("OpenCode endpoint not found in the requested scope")
        session, scope, wake = binding
        if (
            session.runtime != "opencode" or session.session_ref != request["session_ref"]
            or session.container_ref != request["container_ref"]
        ):
            raise RelayNotFoundError("OpenCode endpoint not found in the requested scope")
        if session.state != "active" or request["scope_generation"] != (scope.generation if scope else 0):
            raise RelayConflictError("OpenCode endpoint is closed or its scope changed")
        # A quiet owner renews nothing; its addressed poll reacquires the lapsed 15 s lease for the
        # same exact binding. Every other operation still needs a live lease.
        if not enrollment and (
            wake is None or wake.owner_id != request["owner_id"]
            or (not reacquire and _now(wake.owner_expires_at) <= current)
            or wake.native_location != request["native_location"]
            or wake.scope_generation != request["scope_generation"]
        ):
            raise RelayConflictError("OpenCode registration is missing or stale")
        if request.get("generation") is not None and (
            wake is None or wake.generation != request["generation"]
            or wake.delivery_id != request["delivery_id"]
            or self._opencode_native_id(wake) != request["native_input_id"]
        ):
            raise RelayConflictError("OpenCode native wake snapshot is stale")
        return session, wake

    @staticmethod
    def _opencode_custody_unresolved(wake) -> bool:
        """A granted native wake input may exist and has not reached terminal.

        Only rows that went through the issue grant participate (issued == 1); pre-column rows
        (NULL) keep legacy behavior. An ACKed or missing anchor does not prove the input drained,
        so an ordinary ACK alone does not release ownership. If the granting host is gone before
        `terminal` (a plugin reload gets a new owner ID), a same-location successor settles it on
        enroll only with exact native proof: that input followed by its own terminal record.
        """
        return wake is not None and wake.delivery_id is not None and wake.issued == 1 and not wake.terminal

    @classmethod
    def _defer_unresolved_opencode_custody(cls, wake) -> None:
        """Shared pre-mutation guard: defer, keep the delivery and native input ID unchanged."""
        if cls._opencode_custody_unresolved(wake):
            raise RelayConflictError("OpenCode wake custody is unresolved")

    @staticmethod
    def _invalidate_opencode_wake(wake):
        if wake is not None:
            wake.generation += 1
            wake.delivery_id = None
            wake.claim_attempts = None
            wake.payload_chars = None
            wake.admitted = wake.terminal = wake.failures = wake.issued = 0
            wake.retry_not_before = None

    def relay_opencode_wake(
        self, *, operation, session_ref, container_ref, endpoint_id, scope_generation,
        native_location, owner_id, generation=None, delivery_id=None,
        native_input_id=None, terminal_message_id=None, max_chars=2300, max_messages=1,
        require_unclaimed=False, unsubmitted=False, now=None,
    ) -> dict[str, Any]:
        request = dict(
            session_ref=session_ref, container_ref=container_ref, endpoint_id=endpoint_id,
            scope_generation=scope_generation, native_location=native_location,
            owner_id=owner_id, generation=generation, delivery_id=delivery_id,
            native_input_id=native_input_id,
            require_unclaimed=require_unclaimed,
        )
        current = _now(now)
        if operation == "context":
            return self.relay_turn(
                runtime="opencode", session_ref=session_ref, container_ref=container_ref,
                title=None, max_chars=max_chars, max_messages=max_messages,
                lease_seconds=60, register_session=False, exact_delivery_id=delivery_id,
                opencode_wake=request,
                now=now if require_unclaimed else current,
            )
        with self._begin_relay_immediate() as db:
            owner = None
            try:
                candidate_owner = getattr(self, "_relay_writer_diagnostic", None)
                if type(candidate_owner) is dict and candidate_owner.get("operation") == "opencode_wake":
                    owner = candidate_owner
                    owner["opencode_verb"] = _relay_opencode_verb(operation)
            except BaseException:
                pass

            def observe(site):
                try:
                    self._observe_relay_turn_site(owner, site, opencode=True)
                except BaseException:
                    if type(owner) is dict:
                        owner["opencode_body"] = None

            def render_candidate(item):
                observe("candidate_validate")
                result = _delivery_render_safe(*item)
                if result is False:
                    observe("candidate_fetch")
                return result

            observe("body_setup")
            observe("binding")
            session, wake = self._opencode_binding(
                db, request, current, enrollment=operation == "enroll", reacquire=operation == "poll")
            observe("state_update")
            if operation == "enroll":
                if wake is None:
                    wake = RelayOpenCodeWakeRecord(
                        endpoint_id=session.id, scope_generation=scope_generation,
                        native_location=native_location, owner_id=owner_id,
                        owner_expires_at=current, generation=0,
                        admitted=0, terminal=0, failures=0,
                    )
                    db.add(wake)
                elif wake.owner_id not in {None, owner_id} and _now(wake.owner_expires_at) > current:
                    raise RelayConflictError("OpenCode endpoint already has a live native owner")
                moved = wake.scope_generation != scope_generation or wake.native_location != native_location
                if (not moved and terminal_message_id is not None and wake.owner_id not in {None, owner_id}
                        and self._opencode_custody_unresolved(wake)):
                    # Successor settlement: the binding matched the exact snapshot, and the native
                    # history shows that input followed by its own terminal record. Settle, then hand off.
                    if terminal_message_id == native_input_id:
                        raise RelayConflictError("a distinct correlated native terminal record is required")
                    wake.admitted = wake.terminal = 1
                    wake.retry_not_before = current + timedelta(seconds=min(30, 2 ** min(wake.failures + 1, 5)))
                if moved or wake.owner_id not in {None, owner_id}:
                    # No handoff or invalidation of a possibly issued, unsettled native wake: defer
                    # with no mutation; the original owner or ordinary pickup settles it.
                    if (not moved and terminal_message_id is None and wake.admitted == 1
                            and self._opencode_custody_unresolved(wake)):
                        raise OpenCodeWakeCustodyError(self._opencode_native_id(wake))
                    self._defer_unresolved_opencode_custody(wake)
                if moved:
                    self._invalidate_opencode_wake(wake)
                wake.scope_generation = scope_generation
                wake.native_location = native_location
                wake.owner_id = owner_id
            if operation in {"enroll", "poll"}:
                wake.owner_expires_at = current + timedelta(seconds=15)
                session.last_seen_at = current
            elif operation == "detach":
                self._defer_unresolved_opencode_custody(wake)
                wake.owner_id = None
                wake.owner_expires_at = current
            elif operation == "issue":
                # Pre-submit, in the writer: order an ordinary ACK against submit authority.
                # This orders against authorization only, not the stock inbox insertion after it.
                if wake.admitted or wake.terminal:
                    raise RelayConflictError("OpenCode wake is already admitted or terminal")
                if unsubmitted is True:
                    # The granted owner (custody blocks any other) proves it never invoked the
                    # native prompt for this generation. A marked issue never authorizes a prompt:
                    # it releases an ordinarily ACKed anchor like "skipped", or changes nothing.
                    anchor = db.get(RelayDeliveryRecord, wake.delivery_id) if wake.issued in (0, 1) else None
                    if wake.issued == 0 and (anchor is None or anchor.state == "delivered"):
                        # Never granted and already settled: the existing never-issued skip.
                        wake.delivery_id = None
                        wake.failures = 0
                        issue = "skipped"
                    elif (wake.issued == 1 and wake.claim_attempts is None
                          and anchor is not None and anchor.state == "delivered"):
                        wake.delivery_id = None
                        wake.failures = wake.issued = 0
                        issue = "skipped"
                    elif wake.claim_attempts is None and anchor is not None:
                        # Still unsettled: authorize here, as unmarked would, in this same writer
                        # transaction so no ordinary ACK can commit between check and authorization.
                        issue = "granted" if wake.issued == 0 else "legacy"
                        wake.issued = 1
                    else:
                        issue = "unreleased"
                elif wake.issued != 0:
                    # Possibly issued (granted before) or unknown (row predates the column): keep
                    # main's stable-ID submit, which stock OpenCode deduplicates. Never skip it.
                    issue = "legacy"
                else:
                    anchor = db.get(RelayDeliveryRecord, wake.delivery_id)
                    if anchor is None or anchor.state == "delivered":
                        # Never issued and already ACKed (or gone): release for the next delivery.
                        wake.delivery_id = None
                        wake.failures = 0
                        issue = "skipped"
                    else:
                        wake.issued = 1
                        issue = "granted"
            elif operation == "admitted":
                wake.admitted = 1
            elif operation == "terminal":
                if not terminal_message_id or terminal_message_id == native_input_id:
                    raise RelayConflictError("a distinct correlated native terminal record is required")
                if not wake.terminal:
                    wake.terminal = 1
                    wake.retry_not_before = current + timedelta(seconds=min(30, 2 ** min(wake.failures + 1, 5)))
            if operation == "poll":
                observe("anchor_lookup")
                anchor = db.get(RelayDeliveryRecord, wake.delivery_id) if wake.delivery_id else None
                message = db.get(RelayMessageRecord, anchor.message_id) if anchor else None
                eligible = anchor is not None and message is not None and _now(message.expires_at) > current and (
                    anchor.state == "pending" or anchor.state == "claimed"
                    and anchor.lease_expires_at is not None and _now(anchor.lease_expires_at) <= current
                )
                if wake.delivery_id and wake.terminal:
                    if not eligible and (anchor is None or anchor.state != "claimed" or not message or _now(message.expires_at) <= current):
                        wake.delivery_id = None
                        wake.failures = 0
                    elif eligible and wake.failures < 20 and _now(wake.retry_not_before) <= current:
                        wake.generation += 1
                        wake.admitted = wake.terminal = wake.issued = 0
                        wake.claim_attempts = wake.payload_chars = None
                        wake.failures += 1
                        wake.retry_not_before = None
                elif (wake.issued is None and not wake.admitted and wake.claim_attempts is None
                      and anchor is not None and anchor.state == "delivered"
                      and message is not None and _now(message.expires_at) <= current):
                    # From before the issue grant, so nothing can prove whether its input was submitted.
                    # An ordinary turn took this mail, never the wake, and it has expired: a late input
                    # can neither claim nor restore it. Holding on would only keep out newer mail.
                    wake.delivery_id = None
                    wake.failures = 0
                if wake.delivery_id is None:
                    observe("candidate_execute")
                    candidate = db.execute(
                        select(RelayDeliveryRecord, RelayMessageRecord)
                        .join(RelayMessageRecord, RelayMessageRecord.id == RelayDeliveryRecord.message_id)
                        .where(
                            RelayDeliveryRecord.recipient_endpoint_id == session.id,
                            RelayDeliveryRecord.recipient_runtime == "opencode",
                            RelayDeliveryRecord.recipient_session_ref == session_ref,
                            RelayDeliveryRecord.recipient_container_ref == container_ref,
                            RelayMessageRecord.expires_at > current,
                            _wake_pending(current, True),
                        ).order_by(RelayMessageRecord.created_at, RelayDeliveryRecord.id)
                    )
                    observe("candidate_fetch")
                    row = next((item for item in candidate if render_candidate(item)), None)
                    if row is not None:
                        wake.generation += 1
                        wake.delivery_id = row[0].id
                        wake.admitted = wake.terminal = wake.failures = wake.issued = 0
                        wake.claim_attempts = wake.payload_chars = None
                        wake.retry_not_before = None
            observe("response")
            return {
                "session": self._relay_session_view(db, session, current, RELAY_RECENT_SECONDS),
                "wake": self._opencode_wake_view(wake), "deliveries": [],
                **({"issue": issue} if operation == "issue" else {}),
                "restored": False, "has_more": False, "remaining_count": 0,
            }

    def relay_opencode_due_page(self, *, state: str, after=None, limit: int = 256, now=None):
        """One bounded keyset page of OpenCode deliveries in `state`, for the lost-hint sweep.

        Reads at most `limit` index rows (idx_relay_deliveries_runtime_due) plus their messages by key.
        Returns (due endpoint IDs, next cursor or None at the end).
        """
        if state not in {"pending", "claimed"}:
            raise ValueError("invalid due state")
        current = _now(now)
        with self._relay_session_factory() as db:
            statement = (
                select(RelayDeliveryRecord.recipient_endpoint_id, RelayDeliveryRecord.id,
                       RelayDeliveryRecord.message_id, RelayDeliveryRecord.lease_expires_at)
                .where(RelayDeliveryRecord.recipient_runtime == "opencode", RelayDeliveryRecord.state == state,
                       RelayDeliveryRecord.recipient_endpoint_id.is_not(None))
                .order_by(RelayDeliveryRecord.recipient_endpoint_id, RelayDeliveryRecord.id)
                .limit(limit)
            )
            if after is not None:
                statement = statement.where(
                    tuple_(RelayDeliveryRecord.recipient_endpoint_id, RelayDeliveryRecord.id) > tuple_(*after))
            rows = db.execute(statement).all()
            live = set(db.execute(select(RelayMessageRecord.id).where(
                RelayMessageRecord.id.in_({row.message_id for row in rows}),
                RelayMessageRecord.expires_at > current)).scalars())
        due = []
        for row in rows:
            if row.message_id in live and row.recipient_endpoint_id not in due and (
                state == "pending" or (row.lease_expires_at is not None and _now(row.lease_expires_at) <= current)
            ):
                due.append(row.recipient_endpoint_id)
        cursor = (rows[-1].recipient_endpoint_id, rows[-1].id) if len(rows) == limit else None
        return due, cursor

    def relay_opencode_wake_active(self, endpoint_id: str, *, now=None, owner_live=None) -> bool:
        current = _now(now)
        with self._relay_session_factory() as db:
            wake = db.get(RelayOpenCodeWakeRecord, endpoint_id)
            session = db.get(RelaySessionRecord, endpoint_id)
            scope = db.get(RelayEndpointGenerationRecord, endpoint_id)
            return bool(wake and session and session.state == "active" and session.runtime == "opencode"
                        and wake.owner_id and (_now(wake.owner_expires_at) > current
                                               or (owner_live is not None and owner_live(wake.owner_id)))
                        and wake.scope_generation == (scope.generation if scope else 0))

    @staticmethod
    def _wake_item(row):
        if isinstance(row, tuple):
            return CodexWakeReservation(*row)
        return CodexWakeReservation(**{
            name: getattr(row, name) for name in CodexWakeReservation.__dataclass_fields__
        })

    def relay_codex_wake_snapshot(self):
        try:
            timings = _relay_snapshot_timings.get()
        except Exception:
            timings = None

        def invalidate():
            try:
                timings["timing_invalid"] = 1
            except Exception:
                pass

        def clock():
            if timings is not None:
                try:
                    value = time.perf_counter_ns()
                    if type(value) is int:
                        return value
                except Exception:
                    pass
                invalidate()
            return None

        def finish(name, started):
            if started is not None:
                try:
                    ended = time.perf_counter_ns()
                    if type(ended) is not int:
                        raise ValueError("invalid diagnostic clock")
                    elapsed = ended - started
                    if type(elapsed) is int and elapsed >= 0:
                        previous = timings.get(name, 0)
                        if type(previous) is not int or previous < 0:
                            raise ValueError("invalid diagnostic aggregate")
                        timings[name] = previous + elapsed
                    else:
                        invalidate()
                except Exception:
                    invalidate()

        def observe(name, operation):
            started = clock()
            try:
                return operation()
            finally:
                finish(name, started)

        if timings is not None:
            try:
                pool = self._relay_engine.pool
                if type(pool) is QueuePool:
                    timings["pool_size"] = pool.size()
                    timings["pool_overflow"] = pool.overflow()
            except Exception:
                pass
        exit_started = None
        try:
            with self._relay_session_factory() as db:
                try:
                    connection = observe("connection", db.connection)
                    observe("sql", lambda: connection.exec_driver_sql("BEGIN"))
                    cursor = observe("connection", lambda: db.connection().connection.driver_connection.cursor())
                    try:
                        try:
                            marker_id, generation, marker_count, encoded = observe(
                                "sql", lambda: _wake_snapshot_envelope(cursor))
                        except sqlite3.OperationalError as error:
                            if str(error) not in ("no such function: json_group_array", "no such function: json_array"):
                                raise
                            if timings is not None:
                                try:
                                    timings["sql_fallback"] = 1
                                except Exception:
                                    pass
                            marker = observe("sql", lambda: db.execute(select(RelayCodexWakeStateRecord.generation).where(
                                RelayCodexWakeStateRecord.id == 1
                            )).first())
                            observe("sql", lambda: cursor.execute(_WAKE_SNAPSHOT_ROWS_SQL))
                            rows, marker_count = observe("sql", cursor.fetchall), None
                        else:
                            marker = None if marker_id is None else SimpleNamespace(generation=generation)
                            rows = observe("decode_validation", lambda: _decode_wake_snapshot_rows(encoded))
                    finally:
                        observe("settlement", cursor.close)
                    items = observe("decode_validation", lambda: self._validate_wake_authority(
                        db, marker, rows=rows, marker_count=marker_count))
                    return marker is not None, items
                finally:
                    exit_started = clock()
        finally:
            finish("settlement", exit_started)

    def relay_codex_trial_native_suppressed(self, endpoint_id: str) -> bool:
        """Read the endpoint tombstone and trial row from one snapshot."""
        with self._relay_session_factory() as db:
            db.connection().exec_driver_sql("BEGIN")
            session = db.get(RelaySessionRecord, endpoint_id)
            row = db.get(RelayCodexTrialRecord, endpoint_id)
            if session is None or session.trial_enrolled not in (0, 1):
                raise ValueError("invalid trial authority")
            if session.trial_enrolled == 0:
                if row is not None:
                    raise ValueError("invalid trial authority")
                return False
            if (row is None or row.recipient_endpoint_id != endpoint_id
                    or row.session_ref != session.session_ref
                    or row.container_ref != session.container_ref
                    or not isinstance(row.trial_id, str) or not row.trial_id
                    or type(row.scope_generation) is not int or row.scope_generation < 0
                    or row.spent not in (0, 1)):
                raise ValueError("invalid trial authority")
            return True

    def relay_codex_trial_enroll(
        self, *, endpoint_id: str, session_ref: str, container_ref: str, trial_id: str,
    ) -> bool:
        """Create one immutable endpoint trial before any delivery to that endpoint."""
        with self._begin_relay_immediate() as db:
            session = db.get(RelaySessionRecord, endpoint_id)
            if (session is None or session.runtime != "codex" or session.state != "active"
                    or session.session_ref != session_ref or session.container_ref != container_ref
                    or session.trial_enrolled != 0
                    or db.get(RelayCodexTrialRecord, endpoint_id) is not None
                    or db.scalars(select(RelayDeliveryRecord.id).where(
                        RelayDeliveryRecord.recipient_endpoint_id == endpoint_id,
                    ).limit(1)).first() is not None
                    or db.get(RelayCodexWakeReservationRecord, endpoint_id) is not None):
                return False
            session.trial_enrolled = 1
            generation = db.get(RelayEndpointGenerationRecord, endpoint_id)
            db.add(RelayCodexTrialRecord(
                recipient_endpoint_id=endpoint_id, trial_id=trial_id,
                session_ref=session_ref, container_ref=container_ref,
                scope_generation=0 if generation is None else generation.generation,
                delivery_id=None, spent=0,
            ))
            return True

    @staticmethod
    def _codex_trial_endpoint_current(db, session: RelaySessionRecord, row: RelayCodexTrialRecord) -> bool:
        generation = db.get(RelayEndpointGenerationRecord, session.id)
        current_generation = 0 if generation is None else generation.generation
        return bool(
            session.runtime == "codex" and session.state == "active"
            and row.session_ref == session.session_ref
            and row.container_ref == session.container_ref
            and row.scope_generation == current_generation
        )

    @staticmethod
    def _codex_trial_pending(db, row: RelayCodexTrialRecord, delivery_id: str) -> bool:
        delivery = db.get(RelayDeliveryRecord, delivery_id)
        message = db.get(RelayMessageRecord, delivery.message_id) if delivery is not None else None
        return bool(
            delivery is not None and message is not None
            and delivery.recipient_endpoint_id == row.recipient_endpoint_id
            and delivery.recipient_runtime == "codex"
            and delivery.recipient_session_ref == row.session_ref
            and delivery.recipient_container_ref == row.container_ref
            and delivery.state == "pending" and delivery.attempts == 0
            and delivery.claim_token is None and delivery.claimed_at is None
            and (message.expires_at is None or _now(message.expires_at) > _now())
        )

    def relay_codex_trial_bind(self, *, endpoint_id: str, trial_id: str, delivery_id: str) -> bool:
        with self._begin_relay_immediate() as db:
            session = db.get(RelaySessionRecord, endpoint_id)
            row = db.get(RelayCodexTrialRecord, endpoint_id)
            if (session is None or session.trial_enrolled != 1 or row is None
                    or row.trial_id != trial_id or row.delivery_id is not None or row.spent != 0
                    or not self._codex_trial_endpoint_current(db, session, row)
                    or db.get(RelayCodexWakeReservationRecord, endpoint_id) is not None
                    or not self._codex_trial_pending(db, row, delivery_id)):
                return False
            row.delivery_id = delivery_id
            return True

    def relay_codex_trial_spend(self, *, endpoint_id: str, trial_id: str, delivery_id: str) -> bool:
        """Commit the irreversible owner-action fence before any native write."""
        with self._begin_relay_immediate() as db:
            session = db.get(RelaySessionRecord, endpoint_id)
            row = db.get(RelayCodexTrialRecord, endpoint_id)
            if (session is None or session.trial_enrolled != 1 or row is None
                    or row.trial_id != trial_id or row.delivery_id != delivery_id or row.spent != 0
                    or not self._codex_trial_endpoint_current(db, session, row)
                    or db.get(RelayCodexWakeReservationRecord, endpoint_id) is not None
                    or not self._codex_trial_pending(db, row, delivery_id)):
                return False
            row.spent = 1
            return True

    def relay_codex_trial_action_ready(self, *, endpoint_id: str, trial_id: str, delivery_id: str) -> bool:
        """Recheck the spent fence and exact pending target immediately before native initiation."""
        with self._relay_session_factory() as db:
            db.connection().exec_driver_sql("BEGIN")
            session = db.get(RelaySessionRecord, endpoint_id)
            row = db.get(RelayCodexTrialRecord, endpoint_id)
            return bool(
                session is not None and session.trial_enrolled == 1 and row is not None
                and row.trial_id == trial_id and row.delivery_id == delivery_id and row.spent == 1
                and self._codex_trial_endpoint_current(db, session, row)
                and self._codex_trial_pending(db, row, delivery_id)
            )

    def relay_codex_wake_health(self, *, now: datetime | None = None):
        """Read aggregate Codex evidence without the native-initiation guard."""
        current = _now(now)
        with self._relay_session_factory() as db:
            db.connection().exec_driver_sql("BEGIN")
            marker = db.get(RelayCodexWakeStateRecord, 1)
            reservations = db.scalars(select(RelayCodexWakeReservationRecord).limit(MAX_RESERVATIONS + 1)).all()
            self._validate_wake_authority(db, marker, reservations)
            counts = {outcome: 0 for outcome in ("prepared", "reserved", "accepted", "uncertain")}
            for row in reservations:
                counts[row.outcome] += 1

            # ponytail: cap materialization/render checks, not SQLite sort work; index only if measured SQL latency requires it.
            candidates = db.execute(
                select(RelayDeliveryRecord, RelayMessageRecord, RelaySessionRecord)
                .outerjoin(RelayMessageRecord, RelayMessageRecord.id == RelayDeliveryRecord.message_id)
                .outerjoin(RelaySessionRecord, RelaySessionRecord.id == RelayDeliveryRecord.recipient_endpoint_id)
                .where(
                    RelayDeliveryRecord.recipient_runtime == "codex",
                    _wake_pending(current),
                    or_(RelayMessageRecord.id.is_(None), RelayMessageRecord.expires_at > current),
                    or_(RelaySessionRecord.id.is_(None), RelaySessionRecord.state == "active"),
                )
                .order_by(RelayMessageRecord.created_at, RelayDeliveryRecord.id)
                .limit(MAX_RESERVATIONS + 1)
            ).all()
            pending_evidence = "row_limit" if len(candidates) > MAX_RESERVATIONS else "complete"
            ages = []
            if pending_evidence == "complete":
                for delivery, message, session in candidates:
                    if (message is None or session is None
                        or session.runtime != delivery.recipient_runtime
                        or session.session_ref != delivery.recipient_session_ref
                        or session.container_ref != delivery.recipient_container_ref):
                        pending_evidence = "incomplete"
                        break
                    if _render_safe(message.payload):
                        ages.append(max(0, int((current - _now(message.created_at)).total_seconds())))

            uncertain = [row for row in reservations if row.outcome == "uncertain"]
            correlated = {}
            if uncertain:
                correlated = {
                    delivery.id: (delivery, message, session)
                    for delivery, message, session in db.execute(
                        select(RelayDeliveryRecord, RelayMessageRecord, RelaySessionRecord)
                        .outerjoin(RelayMessageRecord, RelayMessageRecord.id == RelayDeliveryRecord.message_id)
                        .outerjoin(RelaySessionRecord, RelaySessionRecord.id == RelayDeliveryRecord.recipient_endpoint_id)
                        .where(RelayDeliveryRecord.id.in_([row.delivery_id for row in uncertain]))
                    )
                }
            unresolved = 0
            uncertainty_evidence = "complete"
            for row in uncertain:
                bound = correlated.get(row.delivery_id)
                if bound is None:
                    uncertainty_evidence = "incomplete"
                    break
                delivery, message, session = bound
                if delivery.state in {"delivered", "expired", "suppressed"}:
                    continue
                if (message is not None and delivery.state in {"pending", "claimed"}
                    and _now(message.expires_at) <= current):
                    continue
                if (message is None or session is None
                    or delivery.state not in {"pending", "claimed"}
                    or delivery.recipient_endpoint_id != row.recipient_endpoint_id
                    or delivery.recipient_runtime != "codex" or session.runtime != "codex"
                    or session.session_ref != row.session_ref
                    or delivery.recipient_session_ref != row.session_ref
                    or session.container_ref != row.container_ref
                    or delivery.recipient_container_ref != row.container_ref
                    or delivery.codex_wake_generation not in (None, row.generation)):
                    uncertainty_evidence = "incomplete"
                    break
                unresolved += 1
            return {
                "authority_initialized": marker is not None,
                "reservations": counts,
                "eligible_pending_count": len(ages) if pending_evidence == "complete" else None,
                "oldest_pending_age_seconds": max(ages) if ages and pending_evidence == "complete" else None,
                "pending_evidence": pending_evidence,
                "unresolved_uncertain_count": unresolved if uncertainty_evidence == "complete" else None,
                "uncertainty_evidence": uncertainty_evidence,
                "uncertainty_reason": "evidence_incomplete" if uncertainty_evidence != "complete" else "retry_held" if unresolved else None,
            }

    def _validate_wake_authority(self, db, marker, rows=None, marker_count=None):
        if rows is None:
            rows = db.execute(select(*(
                getattr(RelayCodexWakeReservationRecord, name)
                for name in CodexWakeReservation.__dataclass_fields__
            )).limit(MAX_RESERVATIONS + 1)).all()
        items = tuple(self._wake_item(row) for row in rows)
        if ((marker_count if marker_count is not None else
             db.scalar(select(func.count()).select_from(RelayCodexWakeStateRecord))) != (1 if marker is not None else 0)
            or len(items) > MAX_RESERVATIONS
            or (marker is None and items)
            or (marker is not None and (type(marker.generation) is not int or not 0 <= marker.generation < 2**63))
            or any(not CodexWakeRegistry._valid_item(item)
                   or item.generation > marker.generation for item in items)):
            raise ValueError("invalid persisted Codex wake authority")
        return items

    def relay_codex_wake_initialize(self, *, reservations):
        with self._begin_relay_immediate() as db:
            if db.get(RelayCodexWakeStateRecord, 1) is not None:
                return True
            if db.scalar(select(func.count()).select_from(RelayCodexWakeReservationRecord)):
                return False
            high_water = max(
                [0, db.scalar(select(func.max(RelayDeliveryRecord.codex_wake_generation))) or 0]
                + [item.generation for item in reservations]
            )
            if high_water >= 2**63 - 1:
                return False
            db.add_all(RelayCodexWakeReservationRecord(**asdict(item)) for item in reservations)
            db.add(RelayCodexWakeStateRecord(id=1, generation=high_water))
        return True

    def relay_codex_wake_transition(self, *, operation, **kwargs):
        """Commit one bounded current-fence transition; never invoke caller code."""
        result = None
        with self._begin_relay_immediate() as db:
            marker = db.get(RelayCodexWakeStateRecord, 1)
            items = self._validate_wake_authority(db, marker)
            if marker is None:
                return None
            if operation == "reserve":
                values = kwargs["values"]
                if db.get(RelayCodexWakeReservationRecord, values["recipient_endpoint_id"]) is not None:
                    return None
                if db.scalar(select(RelayCodexWakeReservationRecord).where(
                    RelayCodexWakeReservationRecord.delivery_id == values["delivery_id"]
                )) is not None:
                    return None
                if db.scalar(select(func.count()).select_from(RelayCodexWakeReservationRecord)) >= MAX_RESERVATIONS:
                    return None
                state = self._relay_codex_wake_reservation_state(
                    db, delivery_id=values["delivery_id"], current=_now()
                )
                if (state["state"] != "pending"
                    or state["recipient_endpoint_id"] != values["recipient_endpoint_id"]
                    or state["wake_target"] != {"runtime": "codex", "session_ref": values["session_ref"], "container_ref": values["container_ref"]}):
                    return None
                if marker.generation >= 2**63 - 1:
                    return None
                marker.generation += 1
                result = CodexWakeReservation(**values, generation=marker.generation, outcome="prepared")
                db.add(RelayCodexWakeReservationRecord(**asdict(result)))
            elif operation == "correlate":
                row = db.get(RelayCodexWakeReservationRecord, kwargs["recipient_endpoint_id"])
                if (row is None
                    or row.delivery_id != kwargs["delivery_id"]
                    or row.session_ref != kwargs["session_ref"]
                    or row.container_ref != kwargs["container_ref"]
                    or row.generation != kwargs["expected_generation"]
                    or row.correlated_claim_attempts not in (None, kwargs["attempts"])):
                    return None
                row.correlated_claim_attempts = kwargs["attempts"]
                result = self._wake_item(row)
            elif operation == "release_delivery":
                expected = next((item for item in items if item.delivery_id == kwargs["delivery_id"]), None)
                if expected is None:
                    return None
                row = db.get(RelayCodexWakeReservationRecord, expected.recipient_endpoint_id)
                if row is None or self._wake_item(row) != expected:
                    return None
                db.delete(row)
                result = expected
            elif operation == "release":
                removed = []
                for expected in kwargs["reservations"]:
                    row = db.get(RelayCodexWakeReservationRecord, expected.recipient_endpoint_id)
                    if row is not None and self._wake_item(row) == expected:
                        db.delete(row)
                        removed.append(expected)
                result = tuple(removed)
            else:
                expected = kwargs["reservation"]
                row = db.get(RelayCodexWakeReservationRecord, expected.recipient_endpoint_id)
                if row is None:
                    return None
                current = self._wake_item(row)
                if operation == "retry_target":
                    if current != expected:
                        return None
                    if expected.outcome not in {"reserved", "accepted", "uncertain"} or expected.correlated_claim_attempts is not None:
                        return None
                    current_time = _now()
                    if not retry_cooldown_elapsed(expected.retry_not_before, current_time.timestamp()):
                        return None
                    try:
                        state = self._relay_codex_wake_reservation_state(
                            db, delivery_id=expected.delivery_id, current=current_time
                        )
                    except RelayNotFoundError:
                        return None
                    target = state.get("wake_target")
                    if (not _wake_retry_pending(state)
                        or (state["stored_state"] == "claimed" and state["codex_wake_generation"] == expected.generation)
                        or state["recipient_endpoint_id"] != expected.recipient_endpoint_id
                        or not isinstance(target, dict)):
                        return None
                    return target
                if operation == "outcome" and kwargs["outcome"] == "accepted":
                    if not (
                        expected.outcome == "uncertain"
                        and current.outcome == "uncertain"
                        and current.recipient_endpoint_id == expected.recipient_endpoint_id
                        and current.delivery_id == expected.delivery_id
                        and current.session_ref == expected.session_ref
                        and current.container_ref == expected.container_ref
                        and current.generation == expected.generation
                    ):
                        return None
                    expected = current
                elif current != expected:
                    return None
                if operation == "begin_native_attempt":
                    if expected.outcome != "prepared" or expected.correlated_claim_attempts is not None:
                        return None
                    current_time = _now()
                    now_epoch = current_time.timestamp()
                    if not retry_cooldown_elapsed(expected.retry_not_before, now_epoch):
                        return None
                    try:
                        state = self._relay_codex_wake_reservation_state(
                            db, delivery_id=expected.delivery_id, current=current_time
                        )
                    except RelayNotFoundError:
                        return None
                    target = {
                        "runtime": "codex", "session_ref": expected.session_ref,
                        "container_ref": expected.container_ref,
                    }
                    if (state["recipient_endpoint_id"] != expected.recipient_endpoint_id
                        or state["wake_target"] != target or not _wake_retry_pending(state)
                        or (state["stored_state"] == "claimed" and state["codex_wake_generation"] == expected.generation)):
                        return None
                if operation == "retry":
                    if expected.outcome not in {"reserved", "accepted", "uncertain"} or expected.correlated_claim_attempts is not None:
                        return None
                    current_time = _now()
                    now_epoch = current_time.timestamp()
                    if not retry_cooldown_elapsed(expected.retry_not_before, now_epoch):
                        return None
                    try:
                        state = self._relay_codex_wake_reservation_state(
                            db, delivery_id=expected.delivery_id, current=current_time
                        )
                    except RelayNotFoundError:
                        return None
                    target = kwargs["target"]
                    if (not _wake_retry_pending(state)
                        or (state["stored_state"] == "claimed" and state["codex_wake_generation"] == expected.generation)
                        or state["recipient_endpoint_id"] != expected.recipient_endpoint_id
                        or state["wake_target"] != target
                        or marker.generation >= 2**63 - 1):
                        return None
                    marker.generation += 1
                    retry_marker = min(
                        now_epoch,
                        expected.retry_not_before if expected.retry_not_before is not None else now_epoch,
                    )
                    result = replace(
                        expected, generation=marker.generation, outcome="prepared",
                        correlated_claim_attempts=None, retry_not_before=retry_marker,
                        session_ref=target["session_ref"], container_ref=target["container_ref"],
                    )
                elif operation == "reconcile":
                    try:
                        current_time = _now()
                        state = self._relay_codex_wake_reservation_state(db, delivery_id=expected.delivery_id, current=current_time)
                    except RelayNotFoundError:
                        db.delete(row)
                        result = ("released", expected)
                    else:
                        if state["recipient_endpoint_id"] != expected.recipient_endpoint_id:
                            return None
                        if state["state"] in {"delivered", "expired", "suppressed"}:
                            db.delete(row)
                            result = ("released", expected)
                        elif (state["state"] == "pending" and state["stored_state"] == "claimed"
                              and state["attempts"] > 0
                              and (state["attempts"] == expected.correlated_claim_attempts
                                   or state["codex_wake_generation"] == expected.generation)
                              and state["wake_target"] is not None):
                            if marker.generation >= 2**63 - 1:
                                return None
                            marker.generation += 1
                            target = state["wake_target"]
                            replacement = replace(expected, generation=marker.generation, outcome="prepared",
                                                  correlated_claim_attempts=None, retry_not_before=None,
                                                  session_ref=target["session_ref"], container_ref=target["container_ref"])
                            for name, value in asdict(replacement).items():
                                setattr(row, name, value)
                            result = ("replaced", replacement)
                        elif (expected.outcome == "prepared" and expected.correlated_claim_attempts is None
                              and _wake_retry_pending(state) and state["wake_target"] == {
                                  "runtime": "codex", "session_ref": expected.session_ref,
                                  "container_ref": expected.container_ref,
                              }):
                            result = ("resume", expected)
                        elif (expected.outcome in {"reserved", "accepted", "uncertain"}
                              and expected.correlated_claim_attempts is None
                              and expected.retry_not_before is not None
                              and expected.retry_not_before - current_time.timestamp() > 2 * WAKE_RETRY_COOLDOWN_SECONDS
                              and _wake_retry_pending(state)):
                            # A large wall-clock rollback must not defer recovery by the rollback duration.
                            # Clamp once; ordinary sweeps do not move a deadline within one cooldown.
                            retry_not_before = current_time.timestamp() + WAKE_RETRY_COOLDOWN_SECONDS
                            row.retry_not_before = retry_not_before
                            result = ("cooldown_clamped", replace(expected, retry_not_before=retry_not_before))
                        elif (expected.outcome in {"reserved", "accepted", "uncertain"}
                              and expected.correlated_claim_attempts is None
                              and retry_cooldown_elapsed(
                                  expected.retry_not_before, current_time.timestamp()
                              )
                              and _wake_retry_pending(state)
                              and isinstance(state["wake_target"], dict)):
                            result = ("retry", expected)
                    # Return only after the enclosing transaction commits.
                elif operation == "replace":
                    if marker.generation >= 2**63 - 1:
                        return None
                    marker.generation += 1
                    result = replace(expected, generation=marker.generation, outcome="reserved", correlated_claim_attempts=None, retry_not_before=None, **kwargs["values"])
                elif operation == "begin_native_attempt":
                    result = replace(expected, outcome="uncertain",
                                     retry_not_before=_now().timestamp() + WAKE_RETRY_COOLDOWN_SECONDS)
                elif operation == "outcome":
                    result = replace(expected, outcome=kwargs["outcome"])
                else:
                    raise ValueError("unsupported Codex wake transition")
                if operation != "reconcile":
                    for name, value in asdict(result).items():
                        setattr(row, name, value)
        return result

    def relay_shadow_snapshot(
        self,
        *,
        endpoint_id: str,
        runtime: str,
        session_ref: str,
        container_ref: str,
        scope_generation: int,
        deadline: float,
    ) -> dict[str, str | bool]:
        """Read one exact Relay pair's shadow eligibility without changing state."""
        if (
            any(not isinstance(value, str) or not value or len(value) > 512 for value in (
                endpoint_id, runtime, session_ref, container_ref,
            ))
            or any(
                unicodedata.category(char) in {"Cc", "Zl", "Zp"}
                for value in (endpoint_id, runtime, session_ref, container_ref)
                for char in value
            )
            or type(scope_generation) is not int
            or scope_generation < 0
            or not isinstance(deadline, (int, float))
            or not time.monotonic() < deadline <= time.monotonic() + 3
        ):
            raise ValueError("invalid shadow snapshot request")

        def result(category: str, reason: str, endpoint_valid: bool = False) -> dict[str, str | bool]:
            return {"category": category, "reason": reason, "endpoint_valid": endpoint_valid}

        connection = None
        try:
            database = self._relay_engine.url.database
            if not database or database == ":memory:":
                return result("unavailable", "unsupported_database")
            path = Path(database).resolve()
            if not path.is_file():
                return result("unavailable", "database_missing")
            connection = sqlite3.connect(
                f"{path.as_uri()}?mode=ro", uri=True, timeout=0, isolation_level=None
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            connection.execute("BEGIN")  # deferred read snapshot

            def check_deadline() -> None:
                if time.monotonic() >= deadline:
                    raise TimeoutError

            endpoint = connection.execute(
                "SELECT state FROM relay_sessions WHERE id=? AND runtime=? AND session_ref=? AND container_ref=?",
                (endpoint_id, runtime, session_ref, container_ref),
            ).fetchone()
            check_deadline()
            if endpoint is None:
                return result("held", "endpoint_missing_or_scope_mismatch")
            if endpoint["state"] != "active":
                return result("inactive", "endpoint_inactive")

            generation = connection.execute(
                "SELECT generation FROM relay_endpoint_generations WHERE endpoint_id=?",
                (endpoint_id,),
            ).fetchone()
            check_deadline()
            current_generation = int(generation["generation"]) if generation else 0
            if current_generation != scope_generation:
                return result("held", "scope_generation_mismatch")
            endpoint_valid = True

            current = datetime.now(timezone.utc)
            # Older SQLite versions round this sentinel beyond their date range.
            durable_expiry = _DURABLE_EXPIRY.strftime("%Y-%m-%d %H:%M:%S.%f")
            rows = connection.execute(
                "SELECT d.id, d.message_id, d.state, d.claim_token, d.lease_expires_at, "
                "m.expires_at, d.codex_wake_generation "
                "FROM relay_deliveries d LEFT JOIN relay_messages m ON m.id=d.message_id "
                "WHERE d.recipient_endpoint_id=? AND d.recipient_runtime=? "
                "AND d.recipient_session_ref=? AND d.recipient_container_ref=? "
                "AND d.state IN ('pending', 'claimed') "
                "AND (m.expires_at IS NULL OR m.expires_at = ? "
                "OR julianday(m.expires_at) > julianday(?)) "
                "ORDER BY d.id LIMIT 2",
                (
                    endpoint_id, runtime, session_ref, container_ref,
                    durable_expiry, current.isoformat(),
                ),
            ).fetchall()
            check_deadline()
            if not rows:
                return result("inactive", "no_live_delivery", endpoint_valid)
            if len(rows) != 1:
                return result("held", "ambiguous_delivery_set", endpoint_valid)
            delivery = rows[0]
            if delivery["state"] != "pending":
                return result("held", "delivery_not_pending", endpoint_valid)
            if delivery["claim_token"] is not None or delivery["lease_expires_at"] is not None:
                return result("held", "claim_evidence_present", endpoint_valid)
            if delivery["codex_wake_generation"] is not None:
                # This native counter has no persisted trace-generation link.
                # Keep the anchor held; never compare it to Relay scope generation.
                return result("held", "native_anchor_uncorrelated", endpoint_valid)

            traces = connection.execute(
                "SELECT attempt_id, stage, outcome, evidence_json, native_retry_safe, "
                "scope_generation, recorded_sequence FROM relay_delivery_trace "
                "WHERE delivery_id=? ORDER BY recorded_sequence DESC LIMIT 25",
                (delivery["id"],),
            ).fetchall()
            check_deadline()
            if not traces:
                return result("held", "native_evidence_missing", endpoint_valid)
            if len(traces) > 24 or any(row["scope_generation"] != scope_generation for row in traces):
                return result("held", "native_evidence_incomplete", endpoint_valid)
            latest = traces[0]
            if latest["stage"] != "completed":
                return result("held", "native_evidence_incomplete", endpoint_valid)
            if len({row["attempt_id"] for row in traces}) != 1:
                return result("held", "native_evidence_incomplete", endpoint_valid)
            stages = [row["stage"] for row in reversed(traces)]
            if (
                stages.count("prepared") != 1
                or stages.count("associated") != 1
                or stages.count("completed") != 1
                or stages != ["prepared", "associated", "completed"]
            ):
                return result("held", "native_evidence_incomplete", endpoint_valid)
            try:
                evidence = json.loads(latest["evidence_json"] or "[]")
            except (TypeError, json.JSONDecodeError):
                return result("held", "native_evidence_incomplete", endpoint_valid)
            if latest["outcome"] == "uncertain":
                return result("held", "native_evidence_uncertain", endpoint_valid)
            if not isinstance(evidence, list):
                return result("held", "native_evidence_incomplete", endpoint_valid)
            if latest["outcome"] == "accepted":
                if not {"transport_accepted", "payload_admitted"}.intersection(evidence):
                    return result("held", "native_evidence_incomplete", endpoint_valid)
                return result("eligible", "accepted_native_evidence", endpoint_valid)
            if (
                latest["outcome"] not in {"deferred", "failed"}
                or latest["native_retry_safe"] != 1
                or "transport_accepted" in evidence
                or "payload_admitted" in evidence
            ):
                return result("held", "native_evidence_incomplete", endpoint_valid)
            return result("eligible", "complete_retry_safe_native_evidence", endpoint_valid)
        except (sqlite3.Error, OSError, TimeoutError, TypeError, ValueError):
            return result("unavailable", "read_failed_or_deadline")
        finally:
            if connection is not None:
                connection.close()

    def relay_endpoint_repair_apply(self, manifest: dict[str, Any], *, reservation_validator: Callable[[], set[str]] | None = None, now: datetime | None = None) -> dict[str, Any]:
        """Apply one exact, reviewed repair snapshot under one write transaction."""
        required = {"schema_version", "database_identity", "source_endpoint_ids", "destination_endpoint_id", "expected_scopes", "endpoint_preimage", "reservation_evidence", "dispositions"}
        if (not isinstance(manifest, dict) or set(manifest) != required
                or type(manifest.get("schema_version")) is not int or manifest["schema_version"] not in {1, 2, 3}):
            raise RelayConflictError("repair manifest schema is invalid")
        suppression_only = manifest["schema_version"] == 3
        source_ids, destination_id, scopes = manifest["source_endpoint_ids"], manifest["destination_endpoint_id"], manifest["expected_scopes"]
        dispositions = manifest["dispositions"]
        if suppression_only:
            if source_ids != [] or destination_id is not None or scopes != {} or manifest["endpoint_preimage"] != {}:
                raise RelayConflictError("delivery-only suppression cannot contain endpoint repair")
        elif (not isinstance(source_ids, list) or not 1 <= len(source_ids) <= 32 or len(set(source_ids)) != len(source_ids) or any(not isinstance(value, str) or not _REPAIR_ENDPOINT_RE.fullmatch(value) for value in source_ids) or not isinstance(destination_id, str) or not _REPAIR_ENDPOINT_RE.fullmatch(destination_id) or destination_id in source_ids or not isinstance(scopes, dict) or set(scopes) != {*source_ids, destination_id} or any(not isinstance(value, str) or not value for value in scopes.values())):
            raise RelayConflictError("repair manifest endpoint or disposition bounds are invalid")
        if not isinstance(dispositions, list) or not 1 <= len(dispositions) <= 512:
            raise RelayConflictError("repair manifest disposition bounds are invalid")
        required_disposition = {"delivery_id", "disposition", "preimage"}
        schema_version = manifest["schema_version"]
        required_delivery = {"delivery_id", "message_id", "recipient_runtime", "recipient_session_ref", "recipient_endpoint_id", "recipient_container_ref", "state", "claim_token" if schema_version == 1 else "claim_token_fingerprint", "claimed_at", "lease_expires_at", "delivered_at", "attempts"}
        required_message = {"message_id", "sender_runtime", "sender_session_ref", "sender_endpoint_id", "recipient_selector", "container_ref", "payload_sha256", "payload_length", "redacted", "in_reply_to", "created_at", "expires_at"}
        if any(not isinstance(item, dict) or set(item) != required_disposition or not isinstance(item["delivery_id"], str) or not _REPAIR_DELIVERY_RE.fullmatch(item["delivery_id"]) or item["disposition"] not in {"adopt", "suppress"} or not isinstance(item["preimage"], dict) or set(item["preimage"]) != {"delivery", "message"} or not isinstance(item["preimage"]["delivery"], dict) or set(item["preimage"]["delivery"]) != required_delivery or not isinstance(item["preimage"]["message"], dict) or set(item["preimage"]["message"]) != required_message or item["preimage"]["delivery"].get("delivery_id") != item["delivery_id"] or item["preimage"]["delivery"].get("message_id") != item["preimage"]["message"].get("message_id") for item in dispositions):
            raise RelayConflictError("repair manifest disposition preimage is invalid")
        if suppression_only and any(
                item["disposition"] != "suppress" or item["preimage"]["delivery"]["state"] != "pending"
                or any(item["preimage"]["delivery"][key] is not None for key in
                       ("claim_token_fingerprint", "claimed_at", "lease_expires_at", "delivered_at"))
                for item in dispositions):
            raise RelayConflictError("delivery-only suppression requires pending unclaimed deliveries")
        if any(
            item["preimage"]["delivery"]["state"] not in {"pending", "claimed"}
            or (
                schema_version == 2
                and (
                    (item["preimage"]["delivery"]["state"] == "pending" and item["preimage"]["delivery"]["claim_token_fingerprint"] is not None)
                    or (item["preimage"]["delivery"]["state"] == "claimed" and (not isinstance(item["preimage"]["delivery"]["claim_token_fingerprint"], str) or re.fullmatch(r"[0-9a-f]{64}", item["preimage"]["delivery"]["claim_token_fingerprint"]) is None))
                )
            )
            for item in dispositions
        ):
            raise RelayConflictError("repair manifest delivery state or claim fingerprint is invalid")
        if schema_version == 1 and any(item["preimage"]["delivery"]["state"] != "pending" for item in dispositions):
            raise RelayConflictError("version 1 repair manifests support pending deliveries only")
        if schema_version == 2 and any(item["preimage"]["delivery"]["state"] == "claimed" and item["disposition"] != "suppress" for item in dispositions):
            raise RelayConflictError("expired claimed delivery may only be suppressed")
        delivery_ids = [item["delivery_id"] for item in dispositions]
        if len(set(delivery_ids)) != len(delivery_ids):
            raise RelayConflictError("repair manifest has duplicate delivery IDs")
        endpoint_preimage = manifest["endpoint_preimage"]
        if not isinstance(endpoint_preimage, dict) or set(endpoint_preimage) != (set() if suppression_only else {*source_ids, destination_id}):
            raise RelayConflictError("repair endpoint preimage is incomplete")
        endpoint_keys = {"runtime", "session_ref", "container_ref", "title", "alias", "state", "first_seen_at", "last_seen_at", "closed_at", "generation", "aliases", "work_refs"}
        if any(not isinstance(value, dict) or set(value) != endpoint_keys or value["state"] not in {"active", "unreachable", "closed"} or type(value["generation"]) is not int or value["generation"] < 0 or not isinstance(value["aliases"], list) or not isinstance(value["work_refs"], list) for value in endpoint_preimage.values()):
            raise RelayConflictError("repair endpoint preimage is invalid")
        evidence = manifest["reservation_evidence"]
        evidence_rows = evidence.get("deliveries") if isinstance(evidence, dict) else None
        stores = evidence.get("stores") if isinstance(evidence, dict) else None
        if (
            not isinstance(evidence, dict)
            or set(evidence) != {"stores", "deliveries"}
            or not isinstance(stores, dict)
            or set(stores) != {"codex", "claude", "claude_intents"}
            or any(
                not isinstance(value, dict)
                or set(value) != {"status", "sha256", "count", "path"}
                or value["status"] not in {"missing", "valid"}
                or (value["sha256"] is not None and (not isinstance(value["sha256"], str) or re.fullmatch(r"[0-9a-f]{64}", value["sha256"]) is None))
                or type(value["count"]) is not int
                or value["count"] < 0
                or (value["path"] is not None and (not isinstance(value["path"], str) or not value["path"]))
                for value in stores.values()
            )
            or not isinstance(evidence_rows, list)
            or len(evidence_rows) != len(dispositions)
            or any(
                not isinstance(row, dict)
                or set(row) != {"delivery_id", "runtime", "status"}
                or row["status"] not in {"clean", "blocked", "unknown"}
                for row in evidence_rows
            )
            or {row["delivery_id"] for row in evidence_rows} != set(delivery_ids)
        ):
            raise RelayConflictError("repair reservation evidence is invalid")
        evidence_by_id = {row["delivery_id"]: row for row in evidence_rows}
        if any(evidence_by_id[item["delivery_id"]]["runtime"] != item["preimage"]["delivery"]["recipient_runtime"] for item in dispositions):
            raise RelayConflictError("repair reservation evidence runtime is invalid")
        canonical = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        residual_split = {"alias_sends": "unchanged" if suppression_only else "destination",
                          "exact_source_sends_and_replies": "unchanged" if suppression_only else "source",
                          "occupied_scopes": "unchanged"}
        with self._begin_relay_immediate() as db:
            prior = db.get(RelayEndpointRepairRecord, digest)
            if prior is not None:
                try:
                    if json.dumps(json.loads(prior.manifest_json), ensure_ascii=False, sort_keys=True, separators=(",", ":")) != canonical:
                        raise ValueError("manifest mismatch")
                    result = json.loads(prior.result_json)
                    expected_adopted = [item["delivery_id"] for item in dispositions if item["disposition"] == "adopt"]
                    expected_suppressed = [item["delivery_id"] for item in dispositions if item["disposition"] == "suppress"]
                    if result != {
                        "manifest_digest": digest,
                        "adopted_delivery_ids": expected_adopted,
                        "suppressed_delivery_ids": expected_suppressed,
                        "residual_split": residual_split,
                    }:
                        raise ValueError("result mismatch")
                except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                    raise RelayConflictError("repair ledger is corrupt") from exc
                return result
            for record in db.execute(select(RelayEndpointRepairRecord)).scalars():
                try:
                    previous = json.loads(record.manifest_json)
                    previous_canonical = json.dumps(previous, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    previous_dispositions = previous["dispositions"]
                    if (
                        hashlib.sha256(previous_canonical.encode()).hexdigest() != record.manifest_digest
                        or not isinstance(previous, dict)
                        or set(previous) != required
                        or type(previous.get("schema_version")) is not int
                        or previous["schema_version"] not in {1, 2, 3}
                        or (previous["schema_version"] == 3 and (
                            previous["source_endpoint_ids"] != [] or previous["destination_endpoint_id"] is not None
                            or previous["expected_scopes"] != {} or previous["endpoint_preimage"] != {}))
                        or not isinstance(previous_dispositions, list)
                        or not 1 <= len(previous_dispositions) <= 512
                        or any(not isinstance(item, dict) or set(item) != required_disposition or not isinstance(item.get("delivery_id"), str) or not _REPAIR_DELIVERY_RE.fullmatch(item["delivery_id"]) for item in previous_dispositions)
                    ):
                        raise ValueError("invalid manifest")
                    old_id_list = [item["delivery_id"] for item in previous_dispositions]
                    if len(set(old_id_list)) != len(old_id_list):
                        raise ValueError("duplicate delivery")
                    old_ids = set(old_id_list)
                except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                    raise RelayConflictError("repair ledger is corrupt") from exc
                if set(delivery_ids) & old_ids:
                    raise RelayConflictError("delivery was already dispositioned by a repair ledger entry")
            clean_adoption_ids = reservation_validator() if reservation_validator is not None else set()
            if not isinstance(clean_adoption_ids, set) or any(not isinstance(value, str) for value in clean_adoption_ids):
                raise RelayConflictError("repair reservation validator returned invalid evidence")
            current = _now(now)
            path = Path(self._relay_engine.url.database or "").resolve()
            try:
                connection = db.connection()
                actual_identity = {"sqlite_path": str(path), "application_id": connection.exec_driver_sql("PRAGMA application_id").scalar(), "user_version": connection.exec_driver_sql("PRAGMA user_version").scalar(), "schema_version": connection.exec_driver_sql("PRAGMA schema_version").scalar()}
            except Exception as exc:
                raise RelayConflictError("cannot validate repair database identity") from exc
            if manifest["database_identity"] != actual_identity:
                raise RelayConflictError("repair database identity drifted")
            if not suppression_only:
                sources = [db.get(RelaySessionRecord, endpoint_id) for endpoint_id in source_ids]
                destination = db.get(RelaySessionRecord, destination_id)
                if destination is None or any(source is None for source in sources):
                    raise RelayConflictError("repair endpoint is missing")

                def endpoint_actual(endpoint: RelaySessionRecord) -> dict[str, Any]:
                    generation = db.get(RelayEndpointGenerationRecord, endpoint.id)
                    aliases = [{"alias": row.alias, "endpoint_id": row.endpoint_id} for row in db.execute(select(RelayAliasRecord).where(RelayAliasRecord.endpoint_id == endpoint.id).order_by(RelayAliasRecord.alias)).scalars()]
                    work_refs = [{"endpoint_id": row.endpoint_id, "work_ref": row.work_ref, "origin": row.origin, "scope_ref": row.scope_ref, "local_ref": row.local_ref, "position": row.position, "created_at": _iso(row.created_at), "updated_at": _iso(row.updated_at)} for row in db.execute(select(RelaySessionWorkRefRecord).where(RelaySessionWorkRefRecord.endpoint_id == endpoint.id).order_by(RelaySessionWorkRefRecord.work_ref, RelaySessionWorkRefRecord.origin)).scalars()]
                    return {"runtime": endpoint.runtime, "session_ref": endpoint.session_ref, "container_ref": endpoint.container_ref, "title": endpoint.title, "alias": endpoint.alias, "state": endpoint.state, "first_seen_at": _iso(endpoint.first_seen_at), "last_seen_at": _iso(endpoint.last_seen_at), "closed_at": _iso(endpoint.closed_at), "generation": 0 if generation is None else generation.generation, "aliases": aliases, "work_refs": work_refs}

                for source in sources:
                    assert source is not None
                    actual = endpoint_actual(source)
                    if endpoint_preimage[source.id] != actual or scopes[source.id] != source.container_ref or source.alias is not None or actual["aliases"] or actual["work_refs"]:
                        raise RelayConflictError("source endpoint preimage, alias, work-ref, or scope drifted")
                destination_actual = endpoint_actual(destination)
                alias_owner = None if destination.alias is None else db.get(RelayAliasRecord, destination.alias)
                if destination.alias is not None and (alias_owner is None or alias_owner.endpoint_id != destination.id):
                    raise RelayConflictError("destination alias ownership is inconsistent")
                expected_aliases = [] if destination.alias is None else [{"alias": destination.alias, "endpoint_id": destination.id}]
                if destination_actual["aliases"] != expected_aliases:
                    raise RelayConflictError("destination alias ownership is inconsistent")
                if endpoint_preimage[destination.id] != destination_actual or scopes[destination.id] != destination.container_ref:
                    raise RelayConflictError("destination endpoint preimage or scope drifted")
                siblings = db.execute(select(RelaySessionRecord).where(RelaySessionRecord.runtime == destination.runtime, RelaySessionRecord.session_ref == destination.session_ref)).scalars().all()
                if {row.id for row in siblings} != {*source_ids, destination.id}:
                    raise RelayConflictError("same runtime/session endpoint set is incomplete")
                claimed_rows = db.execute(select(RelayDeliveryRecord).where(RelayDeliveryRecord.recipient_endpoint_id.in_(source_ids), RelayDeliveryRecord.state == "claimed")).scalars().all()
                if schema_version == 1 and claimed_rows:
                    raise RelayConflictError("a source has claimed work")
                if schema_version == 2 and any(
                    not claimed.claim_token
                    or claimed.lease_expires_at is None
                    or _now(claimed.lease_expires_at) > current
                    for claimed in claimed_rows
                ):
                    raise RelayConflictError("a source has active or malformed claimed work")
                repairable_state = RelayDeliveryRecord.state == "pending"
                if schema_version == 2:
                    repairable_state = or_(
                        repairable_state,
                        and_(
                            RelayDeliveryRecord.state == "claimed",
                            RelayDeliveryRecord.lease_expires_at.is_not(None),
                            RelayDeliveryRecord.lease_expires_at <= current,
                        ),
                    )
                live = db.execute(select(RelayDeliveryRecord.id).join(RelayMessageRecord, RelayMessageRecord.id == RelayDeliveryRecord.message_id).where(RelayDeliveryRecord.recipient_endpoint_id.in_(source_ids), repairable_state, RelayMessageRecord.expires_at > current)).scalars().all()
                if set(live) != set(delivery_ids):
                    raise RelayConflictError("repair manifest does not classify the complete live source inventory")
            result = {"manifest_digest": digest, "adopted_delivery_ids": [], "suppressed_delivery_ids": [], "residual_split": residual_split}
            validated = []
            for item in dispositions:
                delivery = db.get(RelayDeliveryRecord, item["delivery_id"])
                message = None if delivery is None else db.get(RelayMessageRecord, delivery.message_id)
                if delivery is None or message is None:
                    raise RelayConflictError("repair delivery is missing")
                payload = message.payload.encode()
                actual = {"delivery": {"delivery_id": delivery.id, "message_id": delivery.message_id, "recipient_runtime": delivery.recipient_runtime, "recipient_session_ref": delivery.recipient_session_ref, "recipient_endpoint_id": delivery.recipient_endpoint_id, "recipient_container_ref": delivery.recipient_container_ref, "state": delivery.state, ("claim_token" if schema_version == 1 else "claim_token_fingerprint"): delivery.claim_token if schema_version == 1 else _repair_claim_fingerprint(delivery.claim_token), "claimed_at": _iso(delivery.claimed_at), "lease_expires_at": _iso(delivery.lease_expires_at), "delivered_at": _iso(delivery.delivered_at), "attempts": delivery.attempts}, "message": {"message_id": message.id, "sender_runtime": message.sender_runtime, "sender_session_ref": message.sender_session_ref, "sender_endpoint_id": message.sender_endpoint_id, "recipient_selector": message.recipient_selector, "container_ref": message.container_ref, "payload_sha256": hashlib.sha256(payload).hexdigest(), "payload_length": len(payload), "redacted": bool(message.redacted), "in_reply_to": message.in_reply_to, "created_at": _iso(message.created_at), "expires_at": _iso(message.expires_at)}}
                claim_expired = (
                    delivery.state == "claimed"
                    and delivery.lease_expires_at is not None
                    and _now(delivery.lease_expires_at) <= current
                )
                repairable = delivery.state == "pending" or (
                    schema_version == 2
                    and claim_expired
                    and item["disposition"] == "suppress"
                )
                if (actual != item["preimage"]
                        or (suppression_only and json.dumps(actual, sort_keys=True) != json.dumps(item["preimage"], sort_keys=True))
                        or (not suppression_only and delivery.recipient_endpoint_id not in source_ids)
                        or not repairable or _now(message.expires_at) <= current):
                    raise RelayConflictError("repair delivery or message preimage drifted")
                if item["disposition"] == "adopt" and (
                        evidence_by_id[delivery.id]["status"] != "clean" or delivery.id not in clean_adoption_ids):
                    raise RelayConflictError("adoption requires clean authoritative reservation evidence")
                validated.append((item, delivery, actual))
            for item, delivery, actual in validated:
                if item["disposition"] == "adopt":
                    delivery.recipient_endpoint_id = destination.id
                    result["adopted_delivery_ids"].append(delivery.id)
                else:
                    delivery.state = "suppressed"
                    if schema_version == 2 and actual["delivery"]["state"] == "claimed":
                        delivery.claim_token = None
                        delivery.lease_expires_at = None
                    result["suppressed_delivery_ids"].append(delivery.id)
            db.add(RelayEndpointRepairRecord(manifest_digest=digest, manifest_json=canonical, result_json=json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")), committed_at=current))
            return result

    def relay_mark_unreachable(
        self, *, runtime: str, session_ref: str, container_ref: str,
        attempt_started_at: datetime, session_namespace: str | None = None,
    ) -> bool:
        attempted = _now(attempt_started_at)
        with self._begin_relay_immediate() as db:
            row = self._relay_session(db, container_ref=container_ref, runtime=runtime, session_ref=session_ref, session_namespace=session_namespace)
            if row is None:
                raise RelayNotFoundError("relay entity not found in the requested scope")
            if row.state != "active" or not (_now(row.last_seen_at) < attempted):
                return False
            row.state = "unreachable"
            return True

    def relay_mark_active(
        self, *, runtime: str, session_ref: str, container_ref: str,
        now: datetime | None = None, session_namespace: str | None = None,
    ) -> bool:
        current = _now(now)
        with self._begin_relay_immediate() as db:
            row = self._relay_session(db, container_ref=container_ref, runtime=runtime, session_ref=session_ref, session_namespace=session_namespace)
            if row is None:
                raise RelayNotFoundError("relay entity not found in the requested scope")
            if row.state == "closed" and session_namespace is not None:
                return False  # Only a new host turn reopens a closed mailbox.
            changed = row.state != "active"
            row.state = "active"
            row.closed_at = None
            if _now(row.last_seen_at) < current:
                row.last_seen_at = current
            return changed

    def _relay_session(
        self,
        db,
        *,
        container_ref: str,
        runtime: str,
        session_ref: str,
        session_namespace: str | None = None,
    ) -> RelaySessionRecord | None:
        return db.execute(
            select(RelaySessionRecord).where(
                *_session_identity(runtime, session_ref, container_ref, session_namespace)
            )
        ).scalar_one_or_none()

    @staticmethod
    def _relay_session_view(db, row: RelaySessionRecord, now: datetime, recent_seconds: int) -> dict[str, Any]:
        generation = db.get(RelayEndpointGenerationRecord, row.id)
        return _session_view(
            row, now, recent_seconds,
            int(generation.generation) if generation is not None else 0,
        )

    @staticmethod
    def _relay_session_by_endpoint(
        db, *, endpoint_id: str | None
    ) -> RelaySessionRecord | None:
        return None if endpoint_id is None else db.get(RelaySessionRecord, endpoint_id)

    def _relay_target(
        self,
        db,
        *,
        recipient_runtime: str | None,
        recipient_kind: str,
        recipient_value: str,
    ) -> RelaySessionRecord:
        if recipient_kind == "endpoint":
            target = self._relay_session_by_endpoint(db, endpoint_id=recipient_value)
        elif recipient_kind == "alias":
            binding = db.get(RelayAliasRecord, recipient_value)
            if binding is None:
                raise RelayNotFoundError("relay entity not found in the requested scope")
            if binding.endpoint_id is None:
                raise RelayConflictError(
                    "relay alias has unresolved legacy owners; use replace_existing=true to take it over"
                )
            target = self._relay_session_by_endpoint(db, endpoint_id=binding.endpoint_id)
            if (
                target is not None
                and recipient_runtime is not None
                and target.runtime != recipient_runtime
            ):
                raise RelayConflictError(
                    "relay alias belongs to a different runtime; address the global name as @alias"
                )
        else:
            matches = db.execute(
                select(RelaySessionRecord).where(
                    RelaySessionRecord.runtime == recipient_runtime,
                    RelaySessionRecord.session_ref == recipient_value,
                )
            ).scalars().all()
            if len(matches) > 1:
                raise RelayConflictError(
                    "legacy recipient is ambiguous; use the canonical relay-session endpoint ID"
                )
            target = matches[0] if matches else None

        if target is None:
            raise RelayNotFoundError("relay entity not found in the requested scope")
        if target.state == "unreachable":
            raise RelayConflictError("recipient session is unreachable")
        if target.state == "closed":
            raise RelayConflictError("recipient session is closed")
        if target.state != "active":
            raise RelayNotFoundError("relay entity not found in the requested scope")
        return target

    def relay_turn(
        self,
        *,
        runtime: str,
        session_ref: str,
        container_ref: str,
        title: str | None,
        max_chars: int,
        max_messages: int,
        lease_seconds: int,
        exact_delivery_id: str | None = None,
        claim_expires_at_ms: int | None = None,
        codex_wake_endpoint_id: str | None = None,
        codex_wake_generation: int | None = None,
        opencode_wake: dict[str, Any] | None = None,
        complete_payloads: bool = False,
        max_response_chars: int = 0,
        register_session: bool = True,
        previous_container_ref: str | None = None,
        previous_endpoint_id: str | None = None,
        previous_scope_generation: int | None = None,
        now: datetime | None = None,
        session_namespace: str | None = None,
    ) -> dict[str, Any]:
        if not register_session and any(
            value is not None
            for value in (previous_container_ref, previous_endpoint_id, previous_scope_generation)
        ):
            raise RelayConflictError("scope transitions require session registration")

        claim_deadline = None
        if claim_expires_at_ms is not None:
            if type(claim_expires_at_ms) is not int or not 1 <= claim_expires_at_ms <= 2**53 - 1:
                raise ValueError("invalid Relay claim expiry")
            claim_deadline = time.monotonic() + (claim_expires_at_ms / 1000 - time.time())

        def check_claim_expiry(checkpoint: str):
            if claim_deadline is not None and time.monotonic() >= claim_deadline:
                error = RelayConflictError("Relay claim request expired")
                try:
                    error.expiry_detected_at = checkpoint
                except BaseException:
                    # Diagnostics must not replace the expiry error.
                    pass
                raise error

        check_claim_expiry("before_acquisition")
        current = _now(now)
        managed_expiry = getattr(self, "_relay_expiry_managed", False) is True
        require_unclaimed = opencode_wake is not None and opencode_wake.get("require_unclaimed") is True
        with self._begin_relay_immediate() as db:
            if require_unclaimed:
                current = _now(now)
            check_claim_expiry("after_acquisition")

            owner = expiry_owner = None
            try:
                diagnostic_owner = getattr(self, "_relay_writer_diagnostic", None)
                if type(diagnostic_owner) is dict:
                    owner = diagnostic_owner
                    if opencode_wake is not None:
                        owner["opencode_verb"] = "context"
                    if runtime == "codex" and exact_delivery_id is not None and not managed_expiry:
                        expiry_owner = diagnostic_owner
                        if owner.get("body_hook_state") != "invalid":
                            owner["body_hook_state"] = "valid"
                    else:
                        diagnostic_owner["body_hook_state"] = "ineligible"
            except BaseException:
                pass

            def observe(site):
                self._observe_relay_turn_site(owner, site)

            def observed_rows(rows):
                iterator = iter(rows)
                while True:
                    observe("candidate_fetch")
                    try:
                        row = next(iterator)
                    except StopIteration:
                        return
                    observe("candidate_project")
                    yield row

            observe("body_setup")

            def finalize(result):
                if claim_deadline is not None:
                    observe("final_flush")
                    db.flush()
                    observe("final_check")
                    check_claim_expiry("post_flush_precommit")  # Still inside the transaction: expiration rolls everything back.
                return result

            def eligible_deliveries(endpoint_id):
                query = (
                    select(RelayDeliveryRecord, RelayMessageRecord)
                    .join(RelayMessageRecord, RelayMessageRecord.id == RelayDeliveryRecord.message_id)
                    .where(
                        RelayDeliveryRecord.recipient_endpoint_id == endpoint_id,
                        RelayDeliveryRecord.recipient_runtime == runtime,
                        RelayDeliveryRecord.recipient_session_ref == session_ref,
                        RelayMessageRecord.expires_at > current,
                        or_(
                            RelayDeliveryRecord.state == "pending",
                            and_(
                                RelayDeliveryRecord.state == "claimed",
                                RelayDeliveryRecord.lease_expires_at <= current,
                            ),
                        ),
                    )
                )
                # Authenticated project moves keep endpoint custody and historical delivery scope.
                if runtime in {"claude-code", "codex"} or session_namespace is not None:
                    return query
                return query.where(RelayDeliveryRecord.recipient_container_ref == container_ref)

            def count_eligible(query):
                return db.execute(
                    query.with_only_columns(func.count(), maintain_column_froms=True)
                ).scalar_one()

            wake = None
            if opencode_wake is not None:
                if runtime != "opencode" or register_session or exact_delivery_id is None:
                    raise RelayConflictError("OpenCode wakes cannot register or change scope")
                if require_unclaimed and (
                    type(opencode_wake.get("generation")) is not int
                    or opencode_wake.get("delivery_id") != exact_delivery_id
                    or not opencode_wake.get("native_input_id")
                ):
                    raise RelayConflictError("OpenCode native wake snapshot is stale")
                registered, wake = self._opencode_binding(db, opencode_wake, current)
                delivery = db.get(RelayDeliveryRecord, exact_delivery_id)
                message = db.get(RelayMessageRecord, delivery.message_id) if delivery else None
                if delivery is None or message is None or (
                    delivery.recipient_endpoint_id != registered.id
                    or delivery.recipient_runtime != runtime
                    or delivery.recipient_session_ref != session_ref
                    or delivery.recipient_container_ref != container_ref
                ):
                    raise RelayNotFoundError("OpenCode delivery not found in the current endpoint scope")
                if require_unclaimed and (
                    wake.terminal or wake.claim_attempts is not None or delivery.state != "pending"
                    or delivery.attempts != 0 or delivery.claim_token is not None
                    or delivery.lease_expires_at is not None or _now(message.expires_at) <= current
                ):
                    raise RelayConflictError("OpenCode wake anchor is not unclaimed")
                if delivery.state in {"pending", "claimed"} and _now(message.expires_at) <= current:
                    delivery.state = "expired"
                    delivery.claim_token = None
                if wake.terminal or wake.claim_attempts is not None or delivery.state == "delivered":
                    reusable = wake.claim_attempts == delivery.attempts and not wake.terminal and (
                        delivery.state == "delivered" or delivery.state == "claimed"
                        and delivery.lease_expires_at is not None and _now(delivery.lease_expires_at) > current
                        and _now(message.expires_at) > current
                    )
                    view = _delivery_view(delivery, message, registered.state, payload_limit=wake.payload_chars)
                    reusable = reusable and _delivery_render_safe(delivery, message) and (
                        not max_chars or len(_delivery_text(delivery, message, view)) <= max_chars
                    )
                    remaining = count_eligible(eligible_deliveries(registered.id)) if max_messages > 1 else 0
                    return finalize({
                        "session": self._relay_session_view(db, registered, current, RELAY_RECENT_SECONDS),
                        "wake": self._opencode_wake_view(wake),
                        "deliveries": [view] if reusable else [],
                        "restored": reusable and delivery.state == "delivered",
                        "has_more": remaining > 0, "remaining_count": remaining,
                    })
            observe("scope_lookup")
            current_scope = db.execute(
                select(RelaySessionRecord, RelayEndpointGenerationRecord)
                .outerjoin(
                    RelayEndpointGenerationRecord,
                    RelayEndpointGenerationRecord.endpoint_id == RelaySessionRecord.id,
                )
                .where(*_session_identity(runtime, session_ref, container_ref, session_namespace))
            ).one_or_none()
            registered, generation_row = current_scope if current_scope is not None else (None, None)
            generation = int(generation_row.generation) if generation_row is not None else 0
            if previous_container_ref is not None:
                if previous_endpoint_id is None or previous_scope_generation is None:
                    raise RelayConflictError("incomplete Relay scope transition")
                if runtime == "opencode" and container_ref != previous_container_ref:
                    self._defer_unresolved_opencode_custody(db.get(RelayOpenCodeWakeRecord, previous_endpoint_id))
                generation_row = db.get(RelayEndpointGenerationRecord, previous_endpoint_id)
                generation = int(generation_row.generation) if generation_row is not None else 0
                if session_namespace is None:
                    source = self._relay_session(db, container_ref=previous_container_ref, runtime=runtime, session_ref=session_ref)
                else:
                    # The same checks, but only on the one bound mailbox. An unbound address is never used here.
                    if registered is None:
                        raise RelayConflictError("this session has no mailbox recorded for its profile, so none can move")
                    source = registered if registered.container_ref == previous_container_ref else None
                    if registered.container_ref != container_ref:
                        registered = None
                        if self._relay_session(
                            db, container_ref=container_ref, runtime=runtime, session_ref=session_ref,
                        ) is not None:
                            raise RelayConflictError("Relay scope destination is occupied or stale")
                if container_ref == previous_container_ref:
                    if registered is None or registered.state not in {"active", "unreachable"} or registered.id != previous_endpoint_id or generation != previous_scope_generation:
                        raise RelayConflictError("stale or invalid Relay scope transition")
                elif registered is not None:
                    if registered.state != "active" or registered.id != previous_endpoint_id or generation != previous_scope_generation + 1:
                        raise RelayConflictError("Relay scope destination is occupied or stale")
                    if source is not None:
                        raise RelayConflictError("Relay scope transition is ambiguous")
                    generation = previous_scope_generation + 1
                else:
                    if source is None or source.id != previous_endpoint_id:
                        raise RelayNotFoundError("Relay transition source not found")
                    if source.state != "active":
                        raise RelayConflictError("Relay transition source is not active")
                    if generation != previous_scope_generation:
                        raise RelayConflictError("stale Relay scope generation")
                    source.container_ref = container_ref
                    generation = previous_scope_generation + 1
                    if generation_row is None:
                        db.add(RelayEndpointGenerationRecord(endpoint_id=source.id, generation=generation))
                    else:
                        generation_row.generation = generation
                    registered = source
            if registered is None and not register_session:
                return finalize({
                    "session": None,
                    "deliveries": [],
                    "has_more": False,
                    "remaining_count": 0,
                })
            if registered is None:
                other = db.execute(
                    select(RelaySessionRecord.id).where(
                        RelaySessionRecord.runtime == runtime,
                        RelaySessionRecord.session_ref == session_ref,
                        RelaySessionRecord.session_namespace.is_not(None) if session_namespace is None
                        else RelaySessionRecord.session_namespace.is_(None),
                    ).limit(1)
                ).scalar_one_or_none()
                if other is not None:
                    raise RelayConflictError(
                        "this session has a mailbox of its own; update the Pallium integration of this caller"
                        if session_namespace is None else
                        "this session has a Relay address from before profiles were recorded; "
                        "add it to the approved list with relay_session_bind, then retry"
                    )
                registered = RelaySessionRecord(
                    id=f"relay-session-{uuid.uuid4().hex}",
                    runtime=runtime,
                    session_ref=session_ref,
                    session_namespace=session_namespace,
                    container_ref=container_ref,
                    title=title,
                    state="active",
                    first_seen_at=current,
                    last_seen_at=current,
                )
                db.add(registered)
                db.flush()
            else:
                if not register_session and registered.state != "active":
                    return finalize({
                        "session": self._relay_session_view(db, registered, current, 24 * 60 * 60),
                        "deliveries": [],
                        "has_more": False,
                        "remaining_count": 0,
                    })
                if not register_session and session_namespace is not None:
                    registered.last_seen_at = current  # A session that works on wakes alone stays recent.
                if register_session:
                    registered.state = "active"
                    registered.closed_at = None
                    registered.last_seen_at = current
                    if title is not None:
                        registered.title = title

            if not managed_expiry:
                observe("expiry_update")
            with (nullcontext(None) if managed_expiry else self._observe_relay_expiry(db, expiry_owner)) as expiry_tag:
                if not managed_expiry:
                    db.execute(
                        update(RelayDeliveryRecord)
                        .where(
                            RelayDeliveryRecord.state.in_(("pending", "claimed")),
                            RelayDeliveryRecord.message_id.in_(
                                select(RelayMessageRecord.id).where(
                                    RelayMessageRecord.expires_at <= current
                                )
                            ),
                        )
                        .values(state="expired", claim_token=None)
                        .execution_options(synchronize_session=False, _pallium_relay_expiry=expiry_tag)
                    )
                    self._observe_relay_turn_site(expiry_owner, "post_return", expiry=True)

            eligible_query = eligible_deliveries(registered.id)
            observe("eligible_count")
            count_owner = owner if type(owner) is dict and owner.get("operation") == "turn" and expiry_owner is None else None
            with (self._observe_relay_expiry(db, count_owner, count=True)
                  if count_owner is not None else nullcontext(None)) as count_tag:
                count_query = eligible_query
                if count_tag is not None:
                    count_query = count_query.execution_options(_pallium_relay_count=count_tag)
                eligible_count = count_eligible(count_query)
                self._observe_relay_turn_site(count_owner, "post_return", count=True)
            eligible_query = eligible_query.order_by(RelayMessageRecord.created_at, RelayDeliveryRecord.id)
            required_trigger = exact_delivery_id
            batch_trigger = required_trigger is not None and max_messages != 1
            if batch_trigger:
                eligible_query = eligible_query.order_by(None).order_by(
                    case((RelayDeliveryRecord.id == required_trigger, 0), else_=1),
                    RelayMessageRecord.created_at, RelayDeliveryRecord.id,
                )
            if exact_delivery_id is not None and not batch_trigger:
                eligible_query = eligible_query.where(RelayDeliveryRecord.id == exact_delivery_id)
            # Sort metadata, then load payloads only for candidates that may fit.
            eligible_query = eligible_query.options(defer(RelayMessageRecord.payload)).execution_options(yield_per=16)
            session_view = _session_view(registered, current, 24 * 60 * 60, generation)
            selected: list[tuple[RelayDeliveryRecord, RelayMessageRecord, dict[str, Any], int, str]] = []
            used = 0
            reserve_envelopes = not complete_payloads and (max_chars > 0 or max_response_chars > 0) and max_messages != 1 and eligible_count > 1
            lease_expires_at = current + timedelta(seconds=lease_seconds)

            def response(deliveries: list[dict[str, Any]]) -> dict[str, Any]:
                remaining = eligible_count - len(deliveries)
                result = {
                    "session": session_view,
                    "deliveries": deliveries,
                    "has_more": remaining > 0,
                    "remaining_count": remaining,
                }
                if wake is not None:
                    result.update(wake=self._opencode_wake_view(wake), restored=False)
                return result

            if max_response_chars:
                empty_response = response([])
                # A delivery envelope exceeds any savings from fewer remaining-count digits.
                if max_response_chars <= _compact_json_chars(empty_response):
                    check_claim_expiry("pre_claim_mutation")
                    return finalize(empty_response)

            def claim_view(delivery, message, token, payload):
                view = _delivery_view(
                    delivery, message, registered.state, payload_view=payload,
                )
                view.update(
                    state="claimed",
                    claim_token=token,
                    receipt=_delivery_receipt(token),
                    claimed_at=_iso(current),
                    lease_expires_at=_iso(lease_expires_at),
                    attempts=int(delivery.attempts or 0) + 1,
                )
                attempt = view["attempts"]
                attempt = attempt if 1 <= attempt <= 2**53 - 1 else None
                view.update(
                    claim_attempt=attempt,
                    possible_redelivery=None if attempt is None else attempt > 1,
                    redelivery_guidance=(
                        "Check exact delivery_id in context/artifacts. "
                        "Skip completed actions; if unknown, inspect target state before irreversible retry. "
                        "Attempts do not prove emission/actions. ACK: receipt, not completion"
                    ),
                )
                return view

            def project(delivery, message, token, prefix_chars, index, render_room, response_limit):
                view = claim_view(delivery, message, token, _payload_view(
                    message.payload, limit=None if prefix_chars == len(message.payload) else prefix_chars,
                ))
                rendered_chars = len(_delivery_text(delivery, message, view)) + (2 if index else 0)
                if render_room is not None and rendered_chars > render_room:
                    return None
                if response_limit is not None:
                    prospective = [item[2] for item in selected]
                    prospective[index:index + 1] = [view]
                    if _compact_json_chars(response(prospective)) > response_limit:
                        return None
                return view, rendered_chars

            def fit_prefix(project_prefix, low, high):
                fitted = None
                while low <= high:
                    middle = (low + high) // 2
                    candidate = project_prefix(middle)
                    if candidate is None:
                        high = middle - 1
                    else:
                        fitted = candidate
                        low = middle + 1
                return fitted

            # Empty metadata and the shortest attempt/body understate every valid rendered envelope.
            render_floor = len(_delivery_text(
                SimpleNamespace(id=""),
                SimpleNamespace(id="", sender_runtime="", sender_session_ref="", created_at=None, in_reply_to=None),
                {"payload": "x", "content_truncated": False, "claim_attempt": 1, "possible_redelivery": True},
            ))
            append_overhead = None
            json_floor = None
            observe("candidate_execute")
            with db.execute(eligible_query) as rows:
                for delivery, message in (observed_rows(rows) if owner is not None else rows):
                    check_claim_expiry("pre_claim_mutation")
                    if required_trigger is not None and not selected and delivery.id != required_trigger:
                        break
                    if max_chars and used + render_floor + (2 if selected else 0) > max_chars:
                        break
                    if max_response_chars and append_overhead is None:
                        append_overhead = _compact_json_chars(response([item[2] for item in selected] + [{}])) - 2
                    if max_response_chars and json_floor is not None and append_overhead + json_floor > max_response_chars:
                        break
                    if not _delivery_metadata_render_safe(delivery, message):
                        if required_trigger is not None and not selected:
                            break
                        continue
                    if max_chars or max_response_chars:
                        complete = {"payload": "x", "payload_offset": 0, "payload_total_chars": 1,
                                    "content_truncated": False, "next_offset": None}
                        minimum = claim_view(delivery, message, "relay-claim-" + "0" * 32, complete)
                        render_minimum = len(_delivery_text(delivery, message, minimum)) + (2 if selected else 0)
                        json_minimum = _compact_json_chars(minimum) if max_response_chars else 0
                        if max_response_chars:
                            if json_floor is None:
                                # Every JSON value costs at least one character; mandatory keys are invariant.
                                json_floor = _compact_json_chars(dict.fromkeys(minimum, 0))
                            if not complete_payloads:
                                partial = {**complete, "payload_total_chars": 2,
                                           "content_truncated": True, "next_offset": 1}
                                json_minimum = min(json_minimum, _compact_json_chars(
                                    claim_view(delivery, message, "relay-claim-" + "0" * 32, partial),
                                ))
                        if ((max_chars and used + render_minimum > max_chars)
                            or (max_response_chars and append_overhead + json_minimum > max_response_chars)):
                            if required_trigger is not None and not selected:
                                break
                            continue
                    if not _delivery_render_safe(delivery, message):
                        if required_trigger is not None and not selected:
                            break
                        continue
                    token = f"relay-claim-{uuid.uuid4().hex}"
                    payload_size = len(message.payload)

                    def project_prefix(size):
                        return project(
                            delivery, message, token, size, len(selected),
                            max_chars - used if max_chars else None, max_response_chars or None,
                        )

                    projected = project_prefix(payload_size)
                    if reserve_envelopes and payload_size > 1:
                        minimum = project_prefix(1)
                        if minimum is not None and (
                            projected is None or minimum[1] < projected[1]
                            or (max_response_chars and (not max_chars or minimum[1] == projected[1])
                                and _compact_json_chars(minimum[0]) < _compact_json_chars(projected[0]))
                        ):
                            projected = minimum
                    elif projected is None and not complete_payloads and not selected:
                        projected = fit_prefix(project_prefix, 1, payload_size - 1)
                    if projected is None:
                        if required_trigger is not None and not selected:
                            break
                        continue
                    view, rendered_chars = projected
                    selected.append((delivery, message, view, rendered_chars, token))
                    used += rendered_chars
                    append_overhead = None
                    if max_messages and len(selected) >= max_messages:
                        break

            if reserve_envelopes:
                for index, (delivery, message, view, size, token) in enumerate(selected):
                    if not view["content_truncated"]:
                        continue
                    remaining = sum(item[2]["content_truncated"] for item in selected[index:])
                    render_room = size + (max_chars - used) // remaining if max_chars else None
                    response_limit = None
                    if max_response_chars:
                        current_response = _compact_json_chars(response([item[2] for item in selected]))
                        response_limit = current_response + (max_response_chars - current_response) // remaining

                    def expand_prefix(prefix_chars):
                        return project(delivery, message, token, prefix_chars, index, render_room, response_limit)

                    payload_size = len(message.payload)
                    fitted = expand_prefix(payload_size) or fit_prefix(
                        expand_prefix, len(view["payload"]) + 1, payload_size - 1,
                    )
                    if fitted is not None:
                        grown, grown_size = fitted
                        selected[index] = (delivery, message, grown, grown_size, token)
                        used += grown_size - size

            observe("claim_mutation")
            claimed: list[dict[str, Any]] = []
            check_claim_expiry("pre_claim_mutation")
            for delivery, message, view, _, token in selected:
                delivery.state = "claimed"
                delivery.claim_token = token
                delivery.claimed_at = current
                delivery.lease_expires_at = current + timedelta(seconds=lease_seconds)
                delivery.attempts = int(delivery.attempts or 0) + 1
                if wake is not None and delivery.id == required_trigger:
                    wake.claim_attempts = delivery.attempts
                    wake.payload_chars = len(view["payload"])
                delivery.codex_wake_generation = (
                    codex_wake_generation
                    if (
                        exact_delivery_id == delivery.id
                        and codex_wake_endpoint_id == registered.id
                        and codex_wake_generation is not None
                        and type(codex_wake_generation) is int
                        and codex_wake_generation > 0
                        and registered.runtime == delivery.recipient_runtime == "codex"
                        and registered.session_ref == delivery.recipient_session_ref
                        and registered.container_ref == delivery.recipient_container_ref
                    )
                    else None
                )
                claimed.append(_delivery_view(
                    delivery, message, registered.state,
                    payload_limit=len(view["payload"]) if view["content_truncated"] else None,
                ))

            return finalize(response(claimed))

    def relay_refresh_structural_work_refs(
        self,
        *,
        runtime: str,
        session_ref: str,
        container_ref: str,
        work_refs: list[dict[str, str]],
        endpoint_id: str | None = None,
        now: datetime | None = None,
        session_namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        current = _now(now)
        with self._begin_relay_immediate() as db:
            session = self._relay_session(
                db, container_ref=container_ref, runtime=runtime, session_ref=session_ref,
                session_namespace=session_namespace,
            )
            if session is None or session.state != "active" or endpoint_id not in (None, session.id):
                raise RelayNotFoundError("relay entity not found in the requested scope")
            existing = db.execute(
                select(RelaySessionWorkRefRecord).where(
                    RelaySessionWorkRefRecord.endpoint_id == session.id,
                    RelaySessionWorkRefRecord.origin == "structural",
                )
            ).scalars().all()
            created_at = {row.work_ref: row.created_at for row in existing}
            db.execute(
                delete(RelaySessionWorkRefRecord).where(
                    RelaySessionWorkRefRecord.endpoint_id == session.id,
                    RelaySessionWorkRefRecord.origin == "structural",
                )
            )
            for position, work_ref in enumerate(work_refs):
                db.add(RelaySessionWorkRefRecord(
                    endpoint_id=session.id,
                    work_ref=work_ref["work_ref"],
                    origin="structural",
                    scope_ref=work_ref["scope_ref"],
                    local_ref=work_ref["local_ref"],
                    position=position,
                    created_at=created_at.get(work_ref["work_ref"], current),
                    updated_at=current,
                ))
            db.flush()
            return self._relay_session_work_ref_views(db, session.id)

    @staticmethod
    def _relay_session_work_ref_views(db, endpoint_id: str) -> list[dict[str, Any]]:
        rows = db.execute(
            select(RelaySessionWorkRefRecord)
            .where(RelaySessionWorkRefRecord.endpoint_id == endpoint_id)
            .order_by(
                RelaySessionWorkRefRecord.origin.desc(),
                RelaySessionWorkRefRecord.position,
                RelaySessionWorkRefRecord.created_at,
            )
        ).scalars().all()
        return [_work_ref_view(row) for row in rows]

    def relay_session_work_refs(
        self,
        *,
        runtime: str,
        session_ref: str,
        container_ref: str,
        session_namespace: str | None = None,
    ) -> dict[str, Any]:
        with self._relay_session_factory() as db:
            session = self._relay_session(
                db, container_ref=container_ref, runtime=runtime, session_ref=session_ref,
                session_namespace=session_namespace,
            )
            if session is None:
                raise RelayNotFoundError("relay entity not found in the requested scope")
            return {
                "session": self._relay_session_view(db, session, _now(), 24 * 60 * 60),
                "work_refs": self._relay_session_work_ref_views(db, session.id),
            }

    def relay_attach_work_ref(
        self,
        *,
        runtime: str,
        session_ref: str,
        container_ref: str,
        work_ref: dict[str, str],
        now: datetime | None = None,
        allow_closed: bool = False,
        session_namespace: str | None = None,
    ) -> dict[str, Any]:
        current = _now(now)
        with self._begin_relay_immediate() as db:
            session = self._relay_session(
                db, container_ref=container_ref, runtime=runtime, session_ref=session_ref,
                session_namespace=session_namespace,
            )
            if session is None:
                raise RelayNotFoundError("relay entity not found in the requested scope")
            if session.state == "closed" and not allow_closed:
                raise RelayConflictError("relay session is closed")
            row = db.get(
                RelaySessionWorkRefRecord,
                (session.id, work_ref["work_ref"], "explicit"),
            )
            if row is None:
                explicit_count = len(db.execute(
                    select(RelaySessionWorkRefRecord).where(
                        RelaySessionWorkRefRecord.endpoint_id == session.id,
                        RelaySessionWorkRefRecord.origin == "explicit",
                    )
                ).scalars().all())
                if explicit_count >= _MAX_EXPLICIT_WORK_REFS:
                    raise RelayConflictError(
                        "association_limit: at most 3 explicit work references; detach one before attaching another"
                    )
                row = RelaySessionWorkRefRecord(
                    endpoint_id=session.id,
                    work_ref=work_ref["work_ref"],
                    origin="explicit",
                    scope_ref=work_ref["scope_ref"],
                    local_ref=work_ref["local_ref"],
                    position=None,
                    created_at=current,
                    updated_at=current,
                )
                db.add(row)
            else:
                row.scope_ref = work_ref["scope_ref"]
                row.local_ref = work_ref["local_ref"]
                row.updated_at = current
            db.flush()
            return {
                "session": self._relay_session_view(db, session, current, 24 * 60 * 60),
                "attached": _work_ref_view(row),
                "work_refs": self._relay_session_work_ref_views(db, session.id),
            }

    def relay_detach_work_ref(
        self,
        *,
        runtime: str,
        session_ref: str,
        container_ref: str,
        work_ref: str,
        allow_closed: bool = False,
        session_namespace: str | None = None,
    ) -> dict[str, Any]:
        with self._begin_relay_immediate() as db:
            session = self._relay_session(
                db, container_ref=container_ref, runtime=runtime, session_ref=session_ref,
                session_namespace=session_namespace,
            )
            if session is None:
                raise RelayNotFoundError("relay entity not found in the requested scope")
            if session.state == "closed" and not allow_closed:
                raise RelayConflictError("relay session is closed")
            row = db.get(RelaySessionWorkRefRecord, (session.id, work_ref, "explicit"))
            detached = row is not None
            if row is not None:
                db.delete(row)
                db.flush()
            remaining = self._relay_session_work_ref_views(db, session.id)
            return {
                "session": self._relay_session_view(db, session, _now(), 24 * 60 * 60),
                "detached": detached,
                "structural_remains": any(
                    item["work_ref"] == work_ref and item["origin"] == "structural"
                    for item in remaining
                ),
                "work_refs": remaining,
            }

    def relay_session_scope_by_endpoint(self, endpoint_id: str) -> dict[str, str]:
        with self._relay_session_factory() as db:
            session = db.get(RelaySessionRecord, endpoint_id)
            if session is None:
                raise RelayNotFoundError("relay endpoint not found")
            return {
                "runtime": session.runtime,
                "session_ref": session.session_ref,
                "container_ref": session.container_ref,
                **({} if session.session_namespace is None else {"session_namespace": session.session_namespace}),
            }

    def relay_session_view_by_endpoint(
        self, endpoint_id: str, *, recent_seconds: int, now: datetime | None = None,
    ) -> dict[str, Any]:
        with self._relay_session_factory() as db:
            current = db.execute(
                select(RelaySessionRecord, RelayEndpointGenerationRecord)
                .outerjoin(
                    RelayEndpointGenerationRecord,
                    RelayEndpointGenerationRecord.endpoint_id == RelaySessionRecord.id,
                )
                .where(RelaySessionRecord.id == endpoint_id)
            ).one_or_none()
            if current is None:
                raise RelayNotFoundError("relay endpoint not found")
            session, generation = current
            view = _session_view(
                session, _now(now), recent_seconds,
                int(generation.generation) if generation is not None else 0,
            )
            # For the service itself; no public response carries it.
            return view if session.session_namespace is None else {**view, "session_namespace": session.session_namespace}

    def relay_work_ref_participant_counts(
        self, *, work_refs: list[str], now: datetime, recent_seconds: int
    ) -> dict[str, tuple[int, int]]:
        cutoff = _now(now) - timedelta(seconds=recent_seconds)
        statement = (
            select(
                RelaySessionWorkRefRecord.work_ref,
                func.count(func.distinct(RelaySessionWorkRefRecord.endpoint_id)),
                func.count(func.distinct(case(
                    (
                        RelaySessionRecord.last_seen_at >= cutoff,
                        RelaySessionWorkRefRecord.endpoint_id,
                    ),
                    else_=None,
                ))),
            )
            .select_from(RelaySessionWorkRefRecord)
            .join(
                RelaySessionRecord,
                RelaySessionRecord.id == RelaySessionWorkRefRecord.endpoint_id,
            )
            .where(
                RelaySessionWorkRefRecord.work_ref.in_(work_refs),
                RelaySessionRecord.state != "closed",
            )
            .group_by(RelaySessionWorkRefRecord.work_ref)
        )
        with self._relay_session_factory() as db:
            return {
                key: (total, recent)
                for key, total, recent in db.execute(statement).all()
            }

    def relay_work_ref_participants(
        self,
        *,
        work_ref: str,
        include_closed: bool,
        container_ref: str | None,
        offset: int,
        limit: int,
        now: datetime | None = None,
        recent_seconds: int = RELAY_RECENT_SECONDS,
    ) -> list[dict[str, Any]]:
        current = _now(now)
        with self._relay_session_factory() as db:
            page = (
                select(
                    RelaySessionRecord.id.label("endpoint_id"),
                    RelaySessionRecord.last_seen_at.label("last_seen_at"),
                )
                .join(
                    RelaySessionWorkRefRecord,
                    RelaySessionWorkRefRecord.endpoint_id == RelaySessionRecord.id,
                )
                .where(RelaySessionWorkRefRecord.work_ref == work_ref)
                .group_by(RelaySessionRecord.id, RelaySessionRecord.last_seen_at)
            )
            if not include_closed:
                page = page.where(RelaySessionRecord.state != "closed")
            if container_ref is not None:
                page = page.where(RelaySessionRecord.container_ref == container_ref)
            page = page.order_by(
                RelaySessionRecord.last_seen_at.desc(),
                RelaySessionRecord.id,
            ).offset(offset).limit(limit).subquery()
            statement = (
                select(RelaySessionRecord, RelaySessionWorkRefRecord)
                .join(page, page.c.endpoint_id == RelaySessionRecord.id)
                .join(
                    RelaySessionWorkRefRecord,
                    and_(
                        RelaySessionWorkRefRecord.endpoint_id == RelaySessionRecord.id,
                        RelaySessionWorkRefRecord.work_ref == work_ref,
                    ),
                )
                .order_by(
                    page.c.last_seen_at.desc(),
                    RelaySessionRecord.id,
                    RelaySessionWorkRefRecord.origin,
                )
            )
            grouped = []
            for session, association in db.execute(statement).all():
                if not grouped or grouped[-1][0].id != session.id:
                    grouped.append((session, [association]))
                else:
                    grouped[-1][1].append(association)
            result = []
            for session, associations in grouped:
                association = associations[0]
                session_view = self._relay_session_view(db, session, current, recent_seconds)
                result.append({
                    **session_view,
                    "state": session.state,
                    "lifecycle": session_view["state"],
                    "container_ref": session.container_ref,
                    "association": {
                        "work_ref": association.work_ref,
                        "scope_ref": association.scope_ref,
                        "local_ref": association.local_ref,
                        "origins": sorted(row.origin for row in associations),
                        "created_at": _iso(min(row.created_at for row in associations)),
                        "updated_at": _iso(max(row.updated_at for row in associations)),
                    },
                })
            return result

    def relay_bind_sessions(self, entries: list[dict[str, Any]], *, check_only: bool = False) -> int:
        """Record the host profile on exact old rows: all of them or none. Returns how many changed.

        Nothing else about a row changes. The caller proved the profile; this checks only that
        each row is still the one the proof was made for. An entry already in place is fine.
        """
        fields = {"endpoint_id", "runtime", "session_ref", "scope_generation", "session_namespace"}
        if not entries or any(
            not isinstance(entry, dict) or set(entry) != fields
            or type(entry["scope_generation"]) is not int
            or not isinstance(entry["session_namespace"], str)
            or re.fullmatch(r"[0-9a-f]{64}", entry["session_namespace"]) is None
            or not all(isinstance(entry[name], str) for name in ("endpoint_id", "runtime", "session_ref"))
            for entry in entries
        ) or len({entry["endpoint_id"] for entry in entries}) != len(entries):
            raise ValueError(f"each entry needs exactly {', '.join(sorted(fields))}, each endpoint once")
        changed = 0
        with self._begin_relay_immediate() as db, db.begin_nested() as writes:
            for entry in entries:
                row = db.get(RelaySessionRecord, entry["endpoint_id"])
                if row is None or (row.runtime, row.session_ref) != (entry["runtime"], entry["session_ref"]):
                    raise RelayConflictError(f"{entry['endpoint_id']} is not this session")
                if row.session_namespace not in (None, entry["session_namespace"]):
                    raise RelayConflictError(f"{row.id} belongs to another profile")
                saved = db.get(RelayEndpointGenerationRecord, row.id)
                if (int(saved.generation) if saved is not None else 0) != entry["scope_generation"]:
                    raise RelayConflictError(f"{row.id} moved since the list was made")
                if row.session_namespace is not None:
                    continue
                if self._relay_session(
                    db, container_ref=row.container_ref, runtime=row.runtime, session_ref=row.session_ref,
                    session_namespace=entry["session_namespace"],
                ) is not None:
                    raise RelayConflictError(f"the session of {row.id} already has a mailbox")
                row.session_namespace = entry["session_namespace"]
                db.flush()
                changed += 1
            if check_only:
                writes.rollback()
        return changed

    def relay_close_session(
        self,
        *,
        runtime: str,
        session_ref: str,
        container_ref: str,
        session_namespace: str | None = None,
    ) -> dict[str, Any]:
        current = _now()
        with self._begin_relay_immediate() as db:
            row = self._relay_session(
                db, container_ref=container_ref, runtime=runtime, session_ref=session_ref,
                session_namespace=session_namespace,
            )
            if row is None:
                raise RelayNotFoundError("relay entity not found in the requested scope")
            wake = db.get(RelayOpenCodeWakeRecord, row.id) if runtime == "opencode" else None
            # Invalidating the row cannot fence a stock native prompt already past its final check.
            self._defer_unresolved_opencode_custody(wake)
            row.state = "closed"
            row.closed_at = current
            if runtime == "opencode":
                self._invalidate_opencode_wake(wake)
                if wake is not None:
                    wake.owner_id = None
                    wake.owner_expires_at = current
            if row.alias is not None:
                binding = db.get(RelayAliasRecord, row.alias)
                if binding is not None and binding.endpoint_id == row.id:
                    db.delete(binding)
            row.alias = None
            return self._relay_session_view(db, row, current, 24 * 60 * 60)
    def relay_list_sessions(
        self,
        *,
        container_ref: str,
        runtime: str | None,
        session_ref: str | None,
        include_inactive: bool,
        recent_seconds: int,
        native_location: str | None = None,
        now: datetime | None = None,
        session_namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        current = _now(now)
        cutoff = current - timedelta(seconds=recent_seconds)

        def run(db):
            if session_ref is not None:
                if runtime is None:
                    raise ValueError("runtime is required when session_ref is supplied")
                # A caller naming its profile asks for itself. Any other looks up an address here.
                rows = db.execute(select(RelaySessionRecord).where(*(
                    (
                        RelaySessionRecord.runtime == runtime,
                        RelaySessionRecord.session_ref == session_ref,
                        RelaySessionRecord.container_ref == container_ref,
                    ) if session_namespace is None
                    else _session_identity(runtime, session_ref, container_ref, session_namespace)
                )).order_by(RelaySessionRecord.last_seen_at.desc())).scalars().all()
                return [self._relay_session_view(db, row, current, recent_seconds) for row in rows]
            statement = select(RelaySessionRecord).where(
                RelaySessionRecord.container_ref == container_ref,
            )
            if runtime is not None:
                statement = statement.where(RelaySessionRecord.runtime == runtime)
            if not include_inactive:
                recent = RelaySessionRecord.last_seen_at >= cutoff
                if native_location is not None:
                    # Wake on send renews nothing while a chat is quiet: an OpenCode chat still bound
                    # to this native location is listed even when it is no longer recent.
                    recent = or_(recent, RelaySessionRecord.id.in_(
                        select(RelayOpenCodeWakeRecord.endpoint_id)
                        .where(RelayOpenCodeWakeRecord.native_location == native_location)))
                statement = statement.where(RelaySessionRecord.state == "active", recent)
            rows = db.execute(
                statement.order_by(RelaySessionRecord.runtime, RelaySessionRecord.last_seen_at.desc())
            ).scalars().all()
            return [self._relay_session_view(db, row, current, recent_seconds) for row in rows]

        with self._relay_session_factory() as db:
            return run(db)

    def relay_name_session(
        self,
        *,
        runtime: str,
        session_ref: str,
        container_ref: str,
        alias: str | None,
        replace_existing: bool,
        session_namespace: str | None = None,
    ) -> dict[str, Any]:
        current = _now()
        try:
            with self._begin_relay_immediate() as db:
                row = self._relay_session(
                    db, container_ref=container_ref, runtime=runtime, session_ref=session_ref,
                    session_namespace=session_namespace,
                )
                if row is None:
                    raise RelayNotFoundError("relay entity not found in the requested scope")
                if row.state == "closed":
                    raise RelayConflictError("closed sessions cannot be named")

                old_alias = row.alias
                if alias is not None:
                    binding = db.get(RelayAliasRecord, alias)
                    other_owners = db.execute(
                        select(RelaySessionRecord).where(
                            RelaySessionRecord.alias == alias,
                            RelaySessionRecord.id != row.id,
                        )
                    ).scalars().all()
                    if (
                        (binding is not None and binding.endpoint_id != row.id)
                        or other_owners
                    ) and not replace_existing:
                        raise RelayConflictError(
                            "relay alias is already assigned; ask the user before retrying with replace_existing=true"
                        )
                    if old_alias != alias and old_alias is not None:
                        old_binding = db.get(RelayAliasRecord, old_alias)
                        if old_binding is not None and old_binding.endpoint_id == row.id:
                            db.delete(old_binding)
                    for previous in other_owners:
                        previous.alias = None
                    if other_owners:
                        db.flush()
                    if binding is None:
                        db.add(
                            RelayAliasRecord(
                                alias=alias,
                                endpoint_id=row.id,
                            )
                        )
                    else:
                        binding.endpoint_id = row.id
                    row.alias = alias
                else:
                    if old_alias is not None:
                        binding = db.get(RelayAliasRecord, old_alias)
                        if binding is not None and binding.endpoint_id == row.id:
                            db.delete(binding)
                    row.alias = None
                db.flush()
                return self._relay_session_view(db, row, current, 24 * 60 * 60)
        except IntegrityError as exc:
            raise RelayConflictError(
                "relay alias is already assigned; ask the user before retrying with replace_existing=true"
            ) from exc
    def relay_send(
        self,
        *,
        message_id: str,
        sender_runtime: str,
        sender_session_ref: str,
        recipient: str,
        recipient_runtime: str | None,
        recipient_kind: str,
        recipient_value: str,
        payload: str,
        redacted: bool,
        container_ref: str,
        expires_in_seconds: int | None,
        in_reply_to: str | None,
        expiry_supplied: bool = True,
        now: datetime | None = None,
        session_namespace: str | None = None,
    ) -> dict[str, Any]:
        current = _now(now)
        with self._begin_relay_immediate() as db:
            sender = self._relay_session(
                db,
                container_ref=container_ref,
                runtime=sender_runtime,
                session_ref=sender_session_ref,
                session_namespace=session_namespace,
            )
            if sender is None:
                raise RelayNotFoundError("relay entity not found in the requested scope")
            if sender.state == "closed":
                raise RelayConflictError("closed sessions cannot send relay messages")

            if in_reply_to is not None:
                parent = db.get(RelayMessageRecord, in_reply_to)
                if parent is None:
                    raise RelayNotFoundError("relay entity not found in the requested scope")

            existing_message = db.get(RelayMessageRecord, message_id)
            if existing_message is not None:
                same_legacy_sender = (
                    existing_message.sender_endpoint_id is None
                    and existing_message.container_ref == container_ref
                    and existing_message.sender_runtime == sender_runtime
                    and existing_message.sender_session_ref == sender_session_ref
                )
                if (
                    (existing_message.sender_endpoint_id == sender.id or same_legacy_sender)
                    and existing_message.recipient_selector == recipient
                    and existing_message.payload == payload
                    and bool(existing_message.redacted) == bool(redacted)
                    and existing_message.in_reply_to == in_reply_to
                    and (not expiry_supplied or _expiry_matches(existing_message, expires_in_seconds))
                ):
                    return self._relay_status_in_session(db, existing_message, current)
                raise RelayConflictError("message_id is already in use")

            target = self._relay_target(
                db,
                recipient_runtime=recipient_runtime,
                recipient_kind=recipient_kind,
                recipient_value=recipient_value,
            )
            message = RelayMessageRecord(
                id=message_id,
                sender_runtime=sender_runtime,
                sender_session_ref=sender_session_ref,
                sender_endpoint_id=sender.id,
                recipient_selector=recipient,
                container_ref=sender.container_ref,
                payload=payload,
                redacted=1 if redacted else 0,
                in_reply_to=in_reply_to,
                created_at=current,
                expires_at=_expiry_at(current, expires_in_seconds),
            )
            db.add(message)
            db.flush()
            db.add(
                RelayDeliveryRecord(
                    id=f"relay-delivery-{uuid.uuid4().hex}",
                    message_id=message.id,
                    recipient_runtime=target.runtime,
                    recipient_session_ref=target.session_ref,
                    recipient_endpoint_id=target.id,
                    recipient_container_ref=target.container_ref,
                    state="pending",
                    attempts=0,
                    trace_version=1,
                )
            )
            db.flush()
            return self._relay_status_in_session(db, message, current)
    def relay_reply_atomic(
        self,
        *,
        delivery_id: str,
        receipt: str | None,
        reply_message_id: str,
        payload: str,
        redacted: bool,
        container_ref: str,
        expires_in_seconds: int | None,
        expiry_supplied: bool = True,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Validate, create reply, and optionally ACK the delivery in one transaction."""
        current = _now(now)
        expired = False

        def run(db):
            nonlocal expired
            row = db.execute(
                select(RelayDeliveryRecord, RelayMessageRecord)
                .join(RelayMessageRecord, RelayMessageRecord.id == RelayDeliveryRecord.message_id)
                .where(RelayDeliveryRecord.id == delivery_id)
            ).one_or_none()
            if row is None:
                raise RelayNotFoundError("relay entity not found in the requested scope")
            delivery, message = row

            if delivery.state == "claimed":
                if _now(message.expires_at) <= current:
                    delivery.state = "expired"
                    delivery.claim_token = None
                    expired = True
                    return None
                if delivery.lease_expires_at is None or _now(delivery.lease_expires_at) <= current:
                    raise RelayConflictError("claim lease has expired")
                if receipt is None:
                    raise RelayConflictError("receipt required when replying from claimed state")
                if not hmac.compare_digest(_delivery_receipt(delivery.claim_token) or "", receipt):
                    raise RelayConflictError("receipt does not match current claim")
            elif delivery.state == "delivered":
                expected = _delivery_receipt(delivery.claim_token)
                if receipt is not None and (
                    expected is None or not hmac.compare_digest(expected, receipt)
                ):
                    raise RelayConflictError("receipt does not match delivered claim")
            else:
                raise RelayConflictError("only claimed or delivered relay messages can be replied to")

            sender = self._relay_session_by_endpoint(
                db, endpoint_id=delivery.recipient_endpoint_id
            )
            if sender is None:
                raise RelayConflictError("legacy delivery has no canonical recipient endpoint")
            if sender.state != "active":
                raise RelayConflictError("closed or unreachable sessions cannot reply")

            existing = db.get(RelayMessageRecord, reply_message_id)
            if existing is not None:
                if (
                    existing.payload != payload
                    or bool(existing.redacted) != redacted
                    or (expiry_supplied and not _expiry_matches(existing, expires_in_seconds))
                ):
                    raise RelayConflictError("reply already exists with different parameters")
                return self._relay_status_in_session(db, existing, current)

            recipient_session = self._relay_session_by_endpoint(
                db, endpoint_id=message.sender_endpoint_id
            )
            if recipient_session is None:
                raise RelayConflictError("legacy message has no canonical sender endpoint")
            if recipient_session.state == "unreachable":
                raise RelayConflictError("recipient session is unreachable")
            if recipient_session.state == "closed":
                raise RelayConflictError("recipient session is closed")
            if recipient_session.state != "active":
                raise RelayNotFoundError("relay entity not found in the requested scope")

            reply_msg = RelayMessageRecord(
                id=reply_message_id,
                sender_runtime=sender.runtime,
                sender_session_ref=sender.session_ref,
                sender_endpoint_id=sender.id,
                recipient_selector=recipient_session.id,
                container_ref=sender.container_ref,
                payload=payload,
                redacted=1 if redacted else 0,
                in_reply_to=message.id,
                created_at=current,
                expires_at=_expiry_at(current, expires_in_seconds),
            )
            db.add(reply_msg)
            db.flush()
            db.add(
                RelayDeliveryRecord(
                    id=f"relay-delivery-{uuid.uuid4().hex}",
                    message_id=reply_message_id,
                    recipient_runtime=recipient_session.runtime,
                    recipient_session_ref=recipient_session.session_ref,
                    recipient_endpoint_id=recipient_session.id,
                    recipient_container_ref=recipient_session.container_ref,
                    state="pending",
                    attempts=0,
                    trace_version=1,
                )
            )
            db.flush()
            if delivery.state == "claimed":
                delivery.state = "delivered"
                delivery.delivered_at = current
            return self._relay_status_in_session(db, reply_msg, current)

        with self._begin_relay_immediate() as db:
            result = run(db)
        if expired:
            raise RelayConflictError("message has expired")
        return result

    def _relay_status_in_session(
        self, db, message: RelayMessageRecord, current: datetime,
        *, payload_offset: int = 0, payload_limit: int | None = None,
    ) -> dict[str, Any]:
        if _now(message.expires_at) <= current:
            db.execute(
                update(RelayDeliveryRecord)
                .where(
                    RelayDeliveryRecord.message_id == message.id,
                    RelayDeliveryRecord.state.in_(("pending", "claimed")),
                )
                .values(state="expired", claim_token=None)
            )
        payload = _payload_view(message.payload, offset=payload_offset, limit=payload_limit)
        deliveries = db.execute(
            select(RelayDeliveryRecord)
            .where(RelayDeliveryRecord.message_id == message.id)
            .order_by(RelayDeliveryRecord.recipient_runtime, RelayDeliveryRecord.recipient_session_ref)
        ).scalars().all()
        return {
            "message_id": message.id,
            "sender_runtime": message.sender_runtime,
            "sender_session_ref": message.sender_session_ref,
            "sender_endpoint_id": message.sender_endpoint_id,
            "recipient": message.recipient_selector,
            **payload,
            "redacted": bool(message.redacted),
            "in_reply_to": message.in_reply_to,
            "created_at": _iso(message.created_at),
            "expires_at": _expiry_iso(message.expires_at),
            "deliveries": [
                _delivery_view(
                    row,
                    message,
                    (
                        session.state
                        if (session := self._relay_session_by_endpoint(
                            db,
                            endpoint_id=row.recipient_endpoint_id,
                        )) is not None and session.state != "closed"
                        else None
                    ),
                    payload_offset=payload_offset,
                    payload_limit=payload_limit,
                )
                for row in deliveries
            ],
        }

    def relay_pending_candidate(
        self,
        *,
        runtime: str,
        session_ref: str,
        container_ref: str,
        delivery_id: str | None = None,
        now: datetime | None = None,
        scope_generation: int | None = None,
        session_namespace: str | None = None,
    ) -> dict[str, Any] | None:
        """Read exact-scope Relay state without claiming, ACKing, or admitting a turn."""
        current = _now(now)
        with self._relay_session_factory() as db:
            statement = (
                select(RelayDeliveryRecord, RelayMessageRecord)
                .join(RelayMessageRecord, RelayMessageRecord.id == RelayDeliveryRecord.message_id)
                .order_by(RelayMessageRecord.created_at, RelayDeliveryRecord.id)
            )
            if delivery_id is None:
                session = self._relay_session(
                    db,
                    container_ref=container_ref,
                    runtime=runtime,
                    session_ref=session_ref,
                    session_namespace=session_namespace,
                )
                if session is None:
                    return None
                statement = statement.where(RelayDeliveryRecord.recipient_endpoint_id == session.id)
            else:
                # This SELECT decides a wake. It is the only read, so it sees every close
                # committed before it, together with scope, endpoint, D and generation.
                # D names its own endpoint, so another profile's session is never read here.
                statement = (
                    statement
                    .join(RelaySessionRecord, RelaySessionRecord.id == RelayDeliveryRecord.recipient_endpoint_id)
                    .outerjoin(
                        RelayEndpointGenerationRecord,
                        RelayEndpointGenerationRecord.endpoint_id == RelaySessionRecord.id,
                    )
                    .where(
                        RelaySessionRecord.container_ref == container_ref,
                        RelaySessionRecord.runtime == runtime,
                        RelaySessionRecord.session_ref == session_ref,
                        *(() if scope_generation is None else (
                            RelaySessionRecord.state != "closed",
                            func.coalesce(RelayEndpointGenerationRecord.generation, 0) == scope_generation,
                        )),
                    )
                )
            if delivery_id is not None:
                statement = statement.where(RelayDeliveryRecord.id == delivery_id)
            else:
                statement = statement.where(
                    RelayMessageRecord.expires_at > current,
                    or_(
                        RelayDeliveryRecord.state == "pending",
                        and_(
                            RelayDeliveryRecord.state == "claimed",
                            RelayDeliveryRecord.lease_expires_at.is_not(None),
                            RelayDeliveryRecord.lease_expires_at <= current,
                        ),
                    ),
                )
            rows = db.execute(statement)
            row = next(
                (
                    candidate for candidate in rows
                    if delivery_id is not None or _render_safe(candidate[1].payload)
                ),
                None,
            )
            if row is None:
                return None
            delivery, message = row
            state = "expired" if _now(message.expires_at) <= current and delivery.state in {"pending", "claimed"} else ("pending" if delivery.state == "claimed" and delivery.lease_expires_at is not None and _now(delivery.lease_expires_at) <= current else delivery.state)
            return {
                "delivery_id": delivery.id,
                "state": state,
                "recipient_endpoint_id": delivery.recipient_endpoint_id,
            }

    @staticmethod
    def _relay_codex_wake_reservation_state(
        db, *, delivery_id: str, current: datetime
    ) -> dict[str, Any]:
        row = db.execute(
            select(RelayDeliveryRecord, RelayMessageRecord)
            .join(
                RelayMessageRecord,
                RelayMessageRecord.id == RelayDeliveryRecord.message_id,
            )
            .where(RelayDeliveryRecord.id == delivery_id)
        ).one_or_none()
        if row is None:
            raise RelayNotFoundError(
                "relay entity not found in the requested scope"
            )
        delivery, message = row
        state = delivery.state
        if (
            state in {"pending", "claimed"}
            and _now(message.expires_at) <= current
        ):
            state = "expired"
        elif (
            state == "claimed"
            and delivery.lease_expires_at is not None
            and _now(delivery.lease_expires_at) <= current
        ):
            state = "pending"
        session = db.get(RelaySessionRecord, delivery.recipient_endpoint_id)
        wake_target = None
        if (
            session is not None
            and session.state == "active"
            and session.runtime == "codex"
            and delivery.recipient_runtime == "codex"
            and _render_safe(message.payload)
        ):
            wake_target = {
                "runtime": session.runtime,
                "session_ref": session.session_ref,
                "container_ref": session.container_ref,
            }
        return {
            "delivery_id": delivery.id,
            "recipient_endpoint_id": delivery.recipient_endpoint_id,
            "state": state,
            "stored_state": delivery.state,
            "attempts": int(delivery.attempts or 0),
            "codex_wake_generation": delivery.codex_wake_generation,
            "wake_target": wake_target,
        }

    def relay_codex_wake_reservation_state(
        self,
        *,
        delivery_id: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Read exact payload-free state without mutable session scope."""
        with self._relay_session_factory() as db:
            return self._relay_codex_wake_reservation_state(
                db, delivery_id=delivery_id, current=_now(now)
            )

    def relay_wake_candidates(
        self,
        *,
        delivery_id: str | None = None,
        now: datetime | None = None,
        include_pending: bool = True,
        include_coalesced: bool = False,
    ) -> list[dict[str, Any]]:
        """Return safe wake candidates, coalesced per endpoint by default."""
        current = _now(now)
        with self._relay_session_factory() as db:
            statement = (
                select(RelayDeliveryRecord, RelayMessageRecord, RelaySessionRecord)
                .join(
                    RelayMessageRecord,
                    RelayMessageRecord.id == RelayDeliveryRecord.message_id,
                )
                .join(
                    RelaySessionRecord,
                    and_(
                        RelaySessionRecord.id == RelayDeliveryRecord.recipient_endpoint_id,
                    ),
                )
                .where(
                    RelayDeliveryRecord.recipient_runtime.in_(("codex", "claude-code")),
                    _wake_pending(current, include_pending),
                    RelayMessageRecord.expires_at > current,
                    RelaySessionRecord.state == "active",
                )
                .order_by(RelayMessageRecord.created_at, RelayDeliveryRecord.id)
            )
            if delivery_id is not None:
                statement = statement.where(RelayDeliveryRecord.id == delivery_id)

            candidates: list[dict[str, Any]] = []
            seen: set[str] = set()
            for delivery, message, session in db.execute(statement):
                if not _render_safe(message.payload):
                    continue
                key = session.id
                if not include_coalesced and key in seen:
                    continue
                seen.add(key)
                candidates.append(
                    {
                        "delivery_id": delivery.id,
                        "state": "pending",
                        "recipient_endpoint_id": session.id,
                        "recipient_runtime": session.runtime,
                        "recipient_session_ref": session.session_ref,
                        "container_ref": session.container_ref,
                    }
                )
            return candidates

    def relay_expired_claim_candidates(
        self,
        *,
        delivery_id: str | None = None,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Compatibility query for strict expired-claim recovery."""
        return self.relay_wake_candidates(
            delivery_id=delivery_id,
            now=now,
            include_pending=False,
        )

    def relay_message_status(
        self,
        *,
        message_id: str,
        container_ref: str,
        offset: int | None = None,
        page_size: int | None = None,
        now: datetime | None = None,
        settle: bool | None = None,
    ) -> dict[str, Any] | None:
        """Read the status; an expired message is settled first, under the write lock.

        `settle=False` only reads, and returns None for an expired message.
        `settle=True` goes straight to the write lock, after such a None.
        """
        current = _now(now)
        if settle is not True:
            with self._relay_session_factory() as db:
                # Pin message, delivery and endpoint reads to one WAL snapshot.
                db.connection().exec_driver_sql("BEGIN")
                message = db.get(RelayMessageRecord, message_id)
                if message is None:
                    raise RelayNotFoundError("relay entity not found in the requested scope")
                if _now(message.expires_at) > current:
                    return self._relay_status_in_session(
                        db, message, current,
                        payload_offset=offset or 0,
                        payload_limit=page_size,
                    )
        if settle is False:
            return None
        # Expiry cleanup needs a fresh writer transaction and identity map.
        with self._begin_relay_immediate() as db:
            message = db.get(RelayMessageRecord, message_id)
            if message is None:
                raise RelayNotFoundError("relay entity not found in the requested scope")
            return self._relay_status_in_session(
                db, message, current,
                payload_offset=offset or 0,
                payload_limit=page_size,
            )

    def relay_ack_by_receipt(
        self,
        *,
        delivery_id: str,
        receipt: str,
        container_ref: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """ACK a claimed delivery using the receipt returned at claim time.

        receipt = sha256(claim_token)[:32] — proves the caller received this specific
        claim generation. If the lease expired and the delivery was re-claimed, the
        receipt from the stale claim will not match the new claim_token → 409.
        Idempotent: returns success if already delivered.
        """
        current = _now(now)
        with self._begin_relay_immediate() as db:
            row = db.execute(
                select(RelayDeliveryRecord, RelayMessageRecord)
                .join(RelayMessageRecord, RelayMessageRecord.id == RelayDeliveryRecord.message_id)
                .where(RelayDeliveryRecord.id == delivery_id)
            ).one_or_none()
            if row is None:
                raise RelayNotFoundError("relay entity not found in the requested scope")
            delivery, message = row
            if delivery.state == "delivered":
                expected = _delivery_receipt(delivery.claim_token)
                if expected is None or not hmac.compare_digest(expected, receipt):
                    raise RelayConflictError("receipt does not match delivered claim")
                return {
                    "delivery_id": delivery.id,
                    "state": "delivered",
                    "delivered_at": _iso(delivery.delivered_at),
                    "already_delivered": True,
                    "recipient_endpoint_id": delivery.recipient_endpoint_id,
                    "recipient_runtime": delivery.recipient_runtime,
                    "recipient_session_ref": delivery.recipient_session_ref,
                    "recipient_container_ref": delivery.recipient_container_ref,
                }
            if delivery.state != "claimed":
                raise RelayConflictError("delivery is not in claimed state")
            if _now(message.expires_at) <= current:
                delivery.state = "expired"
                delivery.claim_token = None
                expired = True
            else:
                expired = False
                if delivery.lease_expires_at is None or _now(delivery.lease_expires_at) <= current:
                    raise RelayConflictError("claim lease has expired")
                if not hmac.compare_digest(_delivery_receipt(delivery.claim_token) or "", receipt):
                    raise RelayConflictError("receipt does not match current claim")
                delivery.state = "delivered"
                delivery.delivered_at = current
                result = {
                    "delivery_id": delivery.id,
                    "state": "delivered",
                    "delivered_at": _iso(current),
                    "already_delivered": False,
                    "recipient_endpoint_id": delivery.recipient_endpoint_id,
                    "recipient_runtime": delivery.recipient_runtime,
                    "recipient_session_ref": delivery.recipient_session_ref,
                    "recipient_container_ref": delivery.recipient_container_ref,
                }
        if expired:
            raise RelayConflictError("message has expired")
        return result

    def relay_ack(
        self,
        *,
        delivery_id: str,
        claim_token: str,
        container_ref: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        current = _now(now)
        with self._begin_relay_immediate() as db:
            row = db.execute(
                select(RelayDeliveryRecord, RelayMessageRecord)
                .join(RelayMessageRecord, RelayMessageRecord.id == RelayDeliveryRecord.message_id)
                .where(RelayDeliveryRecord.id == delivery_id)
            ).one_or_none()
            if row is None:
                raise RelayNotFoundError("relay entity not found in the requested scope")
            delivery, message = row
            if delivery.state == "delivered":
                if delivery.claim_token == claim_token:
                    return {
                        "delivery_id": delivery.id,
                        "state": "delivered",
                        "delivered_at": _iso(delivery.delivered_at),
                        "already_delivered": True,
                        "recipient_endpoint_id": delivery.recipient_endpoint_id,
                        "recipient_runtime": delivery.recipient_runtime,
                        "recipient_session_ref": delivery.recipient_session_ref,
                        "recipient_container_ref": delivery.recipient_container_ref,
                    }
                raise RelayConflictError("claim token is stale")
            if delivery.state != "claimed" or delivery.claim_token != claim_token:
                raise RelayConflictError("claim token is stale")
            if _now(message.expires_at) <= current:
                delivery.state = "expired"
                delivery.claim_token = None
                expired = True
            else:
                expired = False
                if delivery.lease_expires_at is None or _now(delivery.lease_expires_at) <= current:
                    raise RelayConflictError("claim token is stale")
                delivery.state = "delivered"
                delivery.delivered_at = current
                result = {
                    "delivery_id": delivery.id,
                    "state": "delivered",
                    "delivered_at": _iso(current),
                    "already_delivered": False,
                    "recipient_endpoint_id": delivery.recipient_endpoint_id,
                    "recipient_runtime": delivery.recipient_runtime,
                    "recipient_session_ref": delivery.recipient_session_ref,
                    "recipient_container_ref": delivery.recipient_container_ref,
                }
        if expired:
            raise RelayConflictError("message has expired")
        return result

    def relay_trace_record(
        self,
        *,
        attempt_id: str,
        delivery_id: str,
        stage: str,
        outcome: str | None = None,
        reason: str | None = None,
        evidence: list[str] | tuple[str, ...] | None = None,
        native_retry_safe: bool | None = None,
        destination_health_update: str | None = None,
        scope_generation: int | None = None,
        recorded_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Append one immutable diagnostic fact without correctness-path retries."""
        if not isinstance(attempt_id, str) or not _TRACE_ATTEMPT_RE.fullmatch(attempt_id):
            raise ValueError("invalid trace attempt_id")
        if not isinstance(delivery_id, str) or not _REPAIR_DELIVERY_RE.fullmatch(delivery_id):
            raise ValueError("invalid trace delivery_id")
        if stage not in _TRACE_STAGES:
            raise ValueError("invalid trace stage")
        if scope_generation is not None and (
            type(scope_generation) is not int or scope_generation < 0
        ):
            raise ValueError("invalid trace scope_generation")
        result_fields = (
            outcome,
            reason,
            evidence,
            native_retry_safe,
            destination_health_update,
        )
        if stage != "completed" and any(value is not None for value in result_fields):
            raise ValueError("activation result is only valid for completed trace")
        safe_reason = redact_sensitive(reason) if isinstance(reason, str) else reason
        if isinstance(safe_reason, str) and len(safe_reason) > 128:
            safe_reason = _TRACE_REDACTED_REASON
        if stage == "completed":
            if outcome not in _TRACE_OUTCOMES:
                raise ValueError("completed trace requires a valid outcome")
            if (
                not isinstance(safe_reason, str)
                or not 0 < len(safe_reason) <= 128
                or not _single_line_render_safe(safe_reason)
            ):
                raise ValueError("completed trace requires a bounded safe reason")
            if (
                not isinstance(evidence, (list, tuple))
                or len(evidence) > 3
                or len(set(evidence)) != len(evidence)
                or any(item not in _TRACE_EVIDENCE for item in evidence)
                or type(native_retry_safe) is not bool
                or destination_health_update not in {None, "unreachable"}
            ):
                raise ValueError("invalid completed trace result")
        if recorded_at is not None and not isinstance(recorded_at, datetime):
            raise ValueError("invalid trace recorded_at")

        evidence_json = (
            json.dumps(list(evidence), separators=(",", ":"))
            if evidence is not None
            else None
        )
        current = _now(recorded_at)
        with self._begin_low_priority_relay_write() as db:

            delivery = db.get(RelayDeliveryRecord, delivery_id)
            if delivery is None:
                return {"recorded": False, "missing": True}
            message = db.get(RelayMessageRecord, delivery.message_id)
            if message is None:
                return {"recorded": False, "missing": True}

            existing = db.execute(
                select(RelayDeliveryTraceRecord).where(
                    RelayDeliveryTraceRecord.attempt_id == attempt_id,
                    RelayDeliveryTraceRecord.delivery_id == delivery_id,
                    RelayDeliveryTraceRecord.stage == stage,
                )
            ).scalar_one_or_none()
            values = (
                outcome,
                safe_reason,
                evidence_json,
                None if native_retry_safe is None else int(native_retry_safe),
                destination_health_update,
                scope_generation,
            )
            if existing is not None:
                same = (
                    existing.outcome,
                    existing.reason,
                    existing.evidence_json,
                    existing.native_retry_safe,
                    existing.destination_health_update,
                    existing.scope_generation,
                ) == values
                return {
                    "recorded": False,
                    "duplicate": same,
                    "conflict": not same,
                    "sequence": existing.recorded_sequence,
                }

            attempt_for_delivery = db.execute(
                select(RelayDeliveryTraceRecord.id)
                .where(
                    RelayDeliveryTraceRecord.attempt_id == attempt_id,
                    RelayDeliveryTraceRecord.delivery_id == delivery_id,
                )
                .limit(1)
            ).first()
            associated_deliveries = db.execute(
                select(func.count(RelayDeliveryTraceRecord.delivery_id.distinct()))
                .where(RelayDeliveryTraceRecord.attempt_id == attempt_id)
            ).scalar_one()
            total_rows = db.execute(
                select(func.count()).select_from(RelayDeliveryTraceRecord)
            ).scalar_one()
            delivery_rows = db.execute(
                select(func.count())
                .select_from(RelayDeliveryTraceRecord)
                .where(RelayDeliveryTraceRecord.delivery_id == delivery_id)
            ).scalar_one()
            delivery_attempts = db.execute(
                select(func.count(RelayDeliveryTraceRecord.attempt_id.distinct()))
                .where(RelayDeliveryTraceRecord.delivery_id == delivery_id)
            ).scalar_one()
            if (
                total_rows >= RELAY_TRACE_MAX_ROWS
                or delivery_rows >= 24
                or (attempt_for_delivery is None and delivery_attempts >= 8)
                or (attempt_for_delivery is None and associated_deliveries >= 64)
            ):
                delivery.trace_version = delivery.trace_version or 1
                delivery.trace_truncated = 1
                return {"recorded": False, "dropped": True}

            record = RelayDeliveryTraceRecord(
                id=f"relay-trace-{uuid.uuid4().hex}",
                attempt_id=attempt_id,
                delivery_id=delivery_id,
                message_id=message.id,
                stage=stage,
                outcome=outcome,
                reason=safe_reason,
                evidence_json=evidence_json,
                native_retry_safe=(
                    None if native_retry_safe is None else int(native_retry_safe)
                ),
                destination_health_update=destination_health_update,
                scope_generation=scope_generation,
                recorded_at=current,
            )
            db.add(record)
            db.flush()
            delivery.trace_version = delivery.trace_version or 1
            return {"recorded": True, "sequence": record.recorded_sequence}

    def relay_record_trace_event(self, event: dict[str, Any]) -> bool:
        if not isinstance(event, dict):
            return False
        try:
            result = self.relay_trace_record(
                attempt_id=event["attempt_id"],
                delivery_id=event["delivery_id"],
                stage=event["stage"],
                outcome=event.get("outcome"),
                reason=event.get("reason"),
                evidence=event.get("evidence"),
                native_retry_safe=event.get("native_retry_safe"),
                destination_health_update=event.get("destination_health_update"),
                scope_generation=event.get("scope_generation"),
                recorded_at=event.get("recorded_at"),
            )
        except (KeyError, TypeError, ValueError, ImmediateTransactionBusyError):
            return False
        return bool(result.get("recorded") or result.get("duplicate"))

    def relay_trace_message(
        self,
        *,
        message_id: str,
        limit: int = 100,
        after_sequence: int = 0,
        as_of_sequence: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Read shared activation evidence without mutating delivery state."""
        if (
            not 1 <= limit <= 100
            or type(after_sequence) is not int
            or not 0 <= after_sequence <= RELAY_TRACE_MAX_SEQUENCE
            or (
                as_of_sequence is not None
                and (
                    type(as_of_sequence) is not int
                    or not 0 <= as_of_sequence <= RELAY_TRACE_MAX_SEQUENCE
                    or after_sequence > as_of_sequence
                )
            )
        ):
            raise ValueError("invalid trace page")
        current = _now(now)
        with self._relay_session_factory() as db:
            message = db.get(RelayMessageRecord, message_id)
            if message is None and _REPAIR_DELIVERY_RE.fullmatch(message_id):
                delivery = db.get(RelayDeliveryRecord, message_id)
                if delivery is not None:
                    message_id = delivery.message_id
                    message = db.get(RelayMessageRecord, message_id)
            if message is None:
                raise RelayNotFoundError(
                    "relay entity not found in the requested scope"
                )
            deliveries = db.execute(
                select(RelayDeliveryRecord)
                .where(RelayDeliveryRecord.message_id == message_id)
                .order_by(RelayDeliveryRecord.id)
            ).scalars().all()
            upper = as_of_sequence
            if upper is None:
                upper = (
                    db.execute(
                        select(func.max(RelayDeliveryTraceRecord.recorded_sequence))
                    ).scalar_one()
                    or 0
                )
            delivery_ids = [row.id for row in deliveries]
            attempt_ids = (
                db.execute(
                    select(RelayDeliveryTraceRecord.attempt_id)
                    .where(
                        RelayDeliveryTraceRecord.delivery_id.in_(delivery_ids),
                        RelayDeliveryTraceRecord.recorded_sequence <= upper,
                    )
                    .distinct()
                ).scalars().all()
                if delivery_ids
                else []
            )
            rows = []
            if attempt_ids:
                statement = (
                    select(RelayDeliveryTraceRecord)
                    .where(
                        RelayDeliveryTraceRecord.attempt_id.in_(attempt_ids),
                        RelayDeliveryTraceRecord.recorded_sequence > after_sequence,
                        RelayDeliveryTraceRecord.recorded_sequence <= upper,
                        or_(
                            RelayDeliveryTraceRecord.delivery_id.in_(delivery_ids),
                            RelayDeliveryTraceRecord.stage.in_(
                                ("prepared", "completed")
                            ),
                        ),
                    )
                    .order_by(RelayDeliveryTraceRecord.recorded_sequence)
                    .limit(limit + 1)
                )
                rows = db.execute(statement).scalars().all()
            latest_completion = (
                db.execute(
                    select(RelayDeliveryTraceRecord)
                    .where(
                        RelayDeliveryTraceRecord.attempt_id.in_(attempt_ids),
                        RelayDeliveryTraceRecord.stage == "completed",
                        RelayDeliveryTraceRecord.recorded_sequence <= upper,
                    )
                    .order_by(RelayDeliveryTraceRecord.recorded_sequence.desc())
                    .limit(1)
                ).scalar_one_or_none()
                if attempt_ids
                else None
            )
            has_more = len(rows) > limit
            rows = rows[:limit]

            delivery_id_set = set(delivery_ids)
            events = [
                {
                    "sequence": row.recorded_sequence,
                    "attempt_id": row.attempt_id,
                    "delivery_id": (
                        row.delivery_id if row.delivery_id in delivery_id_set else None
                    ),
                    "shared": row.delivery_id not in delivery_id_set,
                    "stage": row.stage,
                    "outcome": row.outcome,
                    "reason": row.reason,
                    "evidence": (
                        json.loads(row.evidence_json)
                        if row.evidence_json is not None
                        else None
                    ),
                    "native_retry_safe": (
                        None
                        if row.native_retry_safe is None
                        else bool(row.native_retry_safe)
                    ),
                    "destination_health_update": row.destination_health_update,
                    "scope_generation": row.scope_generation,
                    "recorded_at": _iso(row.recorded_at),
                }
                for row in rows
            ]
            snapshots = []
            for delivery in deliveries:
                state = delivery.state
                if (
                    state in {"pending", "claimed"}
                    and _now(message.expires_at) <= current
                ):
                    state = "expired"
                elif (
                    state == "claimed"
                    and delivery.lease_expires_at is not None
                    and _now(delivery.lease_expires_at) <= current
                ):
                    state = "pending"
                endpoint = self._relay_session_by_endpoint(
                    db, endpoint_id=delivery.recipient_endpoint_id
                )
                snapshots.append(
                    {
                        "delivery_id": delivery.id,
                        "state": state,
                        "stored_state": delivery.state,
                        "attempts": int(delivery.attempts or 0),
                        "claimed_at": _iso(delivery.claimed_at),
                        "lease_expires_at": _iso(delivery.lease_expires_at),
                        "delivered_at": _iso(delivery.delivered_at),
                        "recipient_runtime": delivery.recipient_runtime,
                        "recipient_session_ref": delivery.recipient_session_ref,
                        "recipient_endpoint_id": delivery.recipient_endpoint_id,
                        "recipient_container_ref": delivery.recipient_container_ref,
                        "recipient_endpoint_state": (
                            None if endpoint is None else endpoint.state
                        ),
                        "trace_version": delivery.trace_version,
                        "trace_truncated": bool(delivery.trace_truncated),
                        "trace_pruned": bool(delivery.trace_pruned),
                    }
                )
            truncated = any(bool(row.trace_truncated) for row in deliveries)
            pruned = any(bool(row.trace_pruned) for row in deliveries)
            has_legacy = any(row.trace_version is None for row in deliveries)
            legacy = bool(deliveries) and all(
                row.trace_version is None for row in deliveries
            )
            states = {item["state"] for item in snapshots}
            state_counts = {
                state: sum(item["state"] == state for item in snapshots)
                for state in states
            }
            endpoint_states = {
                item["recipient_endpoint_state"] for item in snapshots
            }
            gap_suffix = (
                " Activation evidence is incomplete or unavailable."
                if has_legacy or truncated or pruned
                else ""
            )
            if states == {"delivered"}:
                explanation = (
                    "Delivered: All recipient deliveries were acknowledged; no reply "
                    "or action is implied."
                    + gap_suffix
                )
            elif len(states) > 1:
                counts = ", ".join(
                    f"{state}={state_counts[state]}" for state in sorted(states)
                )
                explanation = (
                    f"Mixed delivery states: {counts}. Review each recipient snapshot; "
                    "current delivery state is authoritative."
                    + gap_suffix
                )
            elif states == {"expired"}:
                never_claimed = all(
                    item["attempts"] == 0 and item["claimed_at"] is None
                    for item in snapshots
                )
                explanation = (
                    "Expired: The message expired before any recipient claimed it; no "
                    "valid payload was delivered before expiry."
                    if never_claimed
                    else "Expired: No recipient delivery was acknowledged before expiry. "
                    "Payload processing and hook outcome remain unknown despite prior claim "
                    "or activation evidence."
                ) + gap_suffix
            elif legacy:
                explanation = (
                    "Unknown: This delivery predates trace support; activation evidence "
                    "is unavailable. Use the current delivery state as authoritative."
                )
            elif has_legacy or truncated or pruned:
                explanation = (
                    "Unknown: Trace evidence has a known gap. Use the current delivery "
                    "state as authoritative; recorded activation events may be incomplete."
                )
            elif (
                states == {"pending"}
                and latest_completion is not None
                and latest_completion.outcome == "uncertain"
            ):
                codex_prompt_guidance = (
                    len(snapshots) == 1
                    and snapshots[0]["recipient_runtime"] == "codex"
                    and latest_completion.delivery_id == snapshots[0]["delivery_id"]
                )
                explanation = (
                    "Needs intervention: Native activation is uncertain, so automatic "
                    "retry is held because the submission may already have succeeded. "
                    + (
                        "Enter a normal user prompt directly in the existing Codex "
                        "recipient task to process the retained message; app-message "
                        "delegation may not invoke UserPromptSubmit; do not resend it."
                        if codex_prompt_guidance
                        else
                        "Start an ordinary turn in the recipient task to process the "
                        "retained message; do not resend it."
                    )
                )
            elif states == {"pending"} and "unreachable" in endpoint_states:
                explanation = (
                    "Needs intervention: The target is currently unavailable. The pending "
                    "delivery remains stored; restore the recipient and start an ordinary "
                    "turn instead of resending it."
                )
            elif (
                states == {"pending"}
                and latest_completion is not None
                and latest_completion.outcome == "accepted"
            ):
                explanation = (
                    "Queued: Native activation was accepted and the Relay delivery remains "
                    "pending. It may wait for the recipient's current turn to finish before "
                    "a safe turn begins; acceptance does not prove payload admission."
                )
            elif (
                states == {"pending"}
                and latest_completion is not None
                and latest_completion.outcome in {"deferred", "failed"}
            ):
                explanation = (
                    "Queued: Native activation did not complete. The Relay delivery remains "
                    "pending for an ordinary eligible recipient turn."
                )
            elif states == {"claimed"}:
                explanation = (
                    "Claimed: The recipient holds an active delivery lease, but ACK has not "
                    "been recorded. Current delivery state is authoritative."
                )
            else:
                explanation = (
                    "Queued: No activation outcome is recorded. The pending delivery remains "
                    "stored for an ordinary eligible recipient turn."
                )
            return {
                "contract": "relay-delivery-trace/v1",
                "message_id": message_id,
                "events": events,
                "delivery_snapshots": snapshots,
                "next_sequence": (
                    events[-1]["sequence"] if events else after_sequence
                ),
                "as_of_sequence": upper,
                "has_more": has_more,
                "completeness": "best_effort",
                "legacy": legacy,
                "absent": not events,
                "truncated": truncated,
                "pruned": pruned,
                "gap": has_legacy or truncated or pruned,
                "explanation": explanation,
            }
