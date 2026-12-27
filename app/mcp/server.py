"""Pallium MCP server — exposes memory tools over MCP protocol.

Wraps Pallium's HTTP API. Supports stdio (local testing) and
streamable-http (production, remote access) transports.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import importlib
import ipaddress
import json
import os
import sys
from contextlib import asynccontextmanager
from functools import wraps
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BeforeValidator, Field, StrictInt, StrictStr

from app.mcp.client import PalliumMcpClient
from app.mcp.context import current_hermes_request, resolve_codex_thread_ref, resolve_context, resolve_opencode_thread_ref, resolve_relay_context
from core.history_presentation import compact_history
from core.relay import RELAY_TRACE_MAX_SEQUENCE, _RELAY_EXPIRY_OMITTED, _opaque, parse_selector, validate_alias, validate_runtime
from core.work_ref import readable_work_ref
from redaction import redact_sensitive
from retrieval.common import build_excerpt


_MCP_SEARCH_MAX_CHARS = 2000
_MCP_SEARCH_EMPTY_MAX_CHARS = 300
_MCP_EXPANSION_MAX_CHARS = 4000
_MCP_EXPANSION_MIN_CHARS = 256
_MCP_RELAY_MAX_CHARS = 2000
_MCP_RELAY_MIN_CHARS = 256
_MCP_RELAY_WORK_REFS_MAX_CHARS = 12000
_MCP_HISTORY_DEADLINE_SECONDS = 25.0
_MCP_HISTORY_DIAGNOSTIC_MAX_CHARS = 12_000

def _history_timeout_payload() -> dict:
    return {
        "error": "transport_timeout",
        "error_kind": "transport_timeout",
        "retryable": True,
        "action": "check service health and retry once",
    }


def _history_finalization_timeout_payload(delivery_attempt_id: str) -> dict:
    return {
        "error": "delivery_finalization_timeout",
        "error_kind": "delivery_finalization_timeout",
        "retryable": False,
        "delivery_attempt_id": delivery_attempt_id,
        "action": "check delivery status before retrying",
    }


def _mask_invalid_work_ref(value: object) -> object:
    """Keep malformed values out of public validation errors."""
    return value if isinstance(value, str) else "\x00"



def _json_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _history_fields(item: dict) -> dict:
    fields = {
        key: item[key]
        for key in ("recorded_at", "recorded_at_source")
        if item.get(key) is not None
    }
    updates = [
        {
            key: update[key]
            for key in (
                "memory_type",
                "status",
                "replacement_status",
                "current_memory_object_id",
                "current_text",
                "current_text_truncated",
                "current_recorded_at",
            )
            if update.get(key) is not None
        }
        for update in item.get("historical_updates") or []
    ]
    if updates:
        fields["historical_updates"] = updates
    omitted = item.get("historical_updates_omitted") or 0
    if omitted:
        fields["historical_updates_omitted"] = omitted
    return fields


def _trim_update_details(payload: dict, items: list[dict], budget: int) -> None:
    while len(_json_text(payload)) > budget:
        texts = [
            update
            for item in items
            for update in item.get("historical_updates") or []
            if update.get("current_text")
        ]
        if not texts:
            break
        longest = max(texts, key=lambda update: len(update["current_text"]))
        excess = len(_json_text(payload)) - budget
        longest["current_text_truncated"] = True
        longest["current_text"] = longest["current_text"][
            : max(0, len(longest["current_text"]) - excess - 1)
        ]
        if not longest["current_text"]:
            longest.pop("current_text", None)
    while len(_json_text(payload)) > budget:
        removable = [
            (item, index, update)
            for item in items
            if len(item.get("historical_updates") or []) > 1
            for index, update in enumerate(item["historical_updates"])
        ]
        if not removable:
            break
        item, index, _ = min(
            removable,
            key=lambda candidate: candidate[2].get("replacement_status") == "current",
        )
        item["historical_updates"].pop(index)
        item["historical_updates_omitted"] = item.get("historical_updates_omitted", 0) + 1


def _strip_pydantic_input(detail: object) -> object:
    """Remove 'input' and 'url' from Pydantic validation error items.

    FastAPI echoes the full request value in each item's 'input' field, which
    can inflate a 422 detail past the MCP relay budget and cause it to be dropped.
    """
    if isinstance(detail, dict) and isinstance(detail.get("detail"), list):
        stripped = [
            {k: v for k, v in item.items() if k not in ("input", "url")}
            if isinstance(item, dict)
            else item
            for item in detail["detail"]
        ]
        return {**detail, "detail": stripped}
    return detail


def _bounded_error(result: dict, budget: int) -> dict:
    payload = {
        key: result[key]
        for key in ("error", "status_code", "detail", "min_max_chars", "error_kind", "retryable", "action")
        if key in result
    }
    if "detail" in payload:
        payload["detail"] = _strip_pydantic_input(payload["detail"])
    if len(_json_text(payload)) <= budget:
        return payload
    payload.pop("detail", None)
    if len(_json_text(payload)) <= budget:
        return payload
    error = str(payload.get("error") or "request failed")
    base = {"status_code": payload["status_code"]} if "status_code" in payload else {}
    low, high = 0, len(error)
    while low < high:
        mid = (low + high + 1) // 2
        if len(_json_text({"error": error[:mid], **base})) <= budget:
            low = mid
        else:
            high = mid - 1
    compact = {"error": error[:low], **base}
    return compact if len(_json_text(compact)) <= budget else {}


def _redact_error_value(value: object) -> object:
    if isinstance(value, str):
        return redact_sensitive(value)
    if isinstance(value, list):
        return [_redact_error_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_error_value(item) for key, item in value.items()}
    return value


def _relay_error_text(result: object, budget: int = _MCP_RELAY_MAX_CHARS) -> str:
    redacted = _redact_error_value(result)
    payload = _bounded_error(redacted, budget) if isinstance(redacted, dict) else {
        "error": redact_sensitive(str(result)),
    }
    return _json_text(payload)


def _relay_text(result: object) -> str:
    """Serialize normal Relay responses compactly while keeping errors visible."""
    if isinstance(result, dict) and "error" in result:
        return _relay_error_text(result)
    if not isinstance(result, dict):
        return _relay_error_text({"error": "invalid relay response"})
    deliveries = result.get("deliveries")
    if isinstance(deliveries, list):
        if not all(isinstance(delivery, dict) for delivery in deliveries):
            return _relay_error_text({"error": "invalid relay response"})
        result = {
            **result,
            "deliveries": [
                {key: value for key, value in delivery.items() if key != "claim_token"}
                for delivery in deliveries
            ],
        }
        deliveries = result["deliveries"]
        for index, delivery in enumerate(deliveries):
            deliveries[index] = _fit_mcp_activation(
                delivery,
                lambda fitted, index=index: {
                    **result,
                    "deliveries": [*deliveries[:index], fitted, *deliveries[index + 1:]],
                },
            )
    if len(_json_text(result)) <= _MCP_RELAY_MAX_CHARS:
        return _json_text(result)
    deliveries = result.get("deliveries")
    if isinstance(deliveries, list):
        states: dict[str, int] = {}
        projected = []
        delivery_fields = (
            "recipient_endpoint_id",
            "recipient_runtime",
            "recipient_session_ref",
            "recipient_container_ref",
            "state",
            "destination_health",
            "activation",
        )
        for delivery in deliveries:
            state = str(delivery.get("state", "unknown"))
            states[state] = states.get(state, 0) + 1
            projected.append({key: delivery[key] for key in delivery_fields if key in delivery})
        summary = {
            key: result[key]
            for key in ("message_id", "recipient", "redacted", "in_reply_to", "created_at", "expires_at")
            if key in result
        }
        summary.update(
            delivery_count=len(deliveries),
            delivery_states=states,
            deliveries=projected,
        )
        payload = result.get("payload")
        has_redacted_payload = result.get("redacted") is True and isinstance(payload, str)
        if has_redacted_payload:
            summary["payload_omitted"] = True

        if len(_json_text(summary)) > _MCP_RELAY_MAX_CHARS and "recipient" in summary:
            summary.pop("recipient")
            summary["response_fields_omitted"] = ["recipient"]
        for key in ("recipient_session_ref", "recipient_container_ref"):
            for delivery in projected:
                if len(_json_text(summary)) <= _MCP_RELAY_MAX_CHARS:
                    break
                if key in delivery:
                    delivery.pop(key)
                    delivery.setdefault("omitted_fields", []).append(key)
        while projected and len(_json_text(summary)) > _MCP_RELAY_MAX_CHARS:
            projected.pop()
            summary["deliveries_omitted"] = len(deliveries) - len(projected)

        if has_redacted_payload:
            summary.pop("payload_omitted")
            summary["payload"] = payload
            if len(_json_text(summary)) > _MCP_RELAY_MAX_CHARS:
                summary["payload_truncated"] = True
                marker = "…[truncated]"
                summary["payload"] = marker
                if len(_json_text(summary)) > _MCP_RELAY_MAX_CHARS:
                    summary.pop("payload")
                    summary.pop("payload_truncated")
                    summary["payload_omitted"] = True
                else:
                    low, high = 0, len(payload)
                    while low < high:
                        mid = (low + high + 1) // 2
                        summary["payload"] = payload[:mid] + marker
                        if len(_json_text(summary)) <= _MCP_RELAY_MAX_CHARS:
                            low = mid
                        else:
                            high = mid - 1
                    summary["payload"] = payload[:low] + marker
        elif isinstance(payload, str):
            summary["payload"] = payload
            if len(_json_text(summary)) > _MCP_RELAY_MAX_CHARS:
                summary.pop("payload")
        return _json_text(summary)
    return _relay_error_text({"error": "relay response exceeds the response budget"})

def _relay_trace_cursor(value: str | None) -> tuple[int, int | None] | None:
    if value is None:
        return 0, None
    upper, separator, after = value.partition(":")
    if (
        not separator
        or not upper.isdigit()
        or not after.isdigit()
        or len(upper) > 20
        or len(after) > 20
    ):
        return None
    after_sequence, as_of_sequence = int(after), int(upper)
    if (
        after_sequence > as_of_sequence
        or as_of_sequence > RELAY_TRACE_MAX_SEQUENCE
    ):
        return None
    return after_sequence, as_of_sequence


def _relay_trace_text(result: object, after_sequence: int) -> str:
    if isinstance(result, dict) and "error" in result:
        return _relay_error_text(result)
    if not isinstance(result, dict):
        return _relay_error_text({"error": "invalid relay trace response"})
    events = result.get("events")
    snapshots = result.get("delivery_snapshots")
    upper = result.get("as_of_sequence")
    if (
        result.get("contract") != "relay-delivery-trace/v1"
        or not isinstance(events, list)
        or not isinstance(snapshots, list)
        or type(upper) is not int
        or upper < 0
        or any(not isinstance(item, dict) for item in events)
    ):
        return _relay_error_text({"error": "invalid relay trace response"})

    if any(not isinstance(item, dict) for item in snapshots):
        return _relay_error_text({"error": "invalid relay trace response"})
    page = dict(result)
    page_events = list(events)
    page_snapshots = [dict(item) for item in snapshots]
    page["delivery_snapshots"] = page_snapshots
    omitted_snapshot_fields: list[str] = []
    while True:
        page["events"] = page_events
        more = bool(result.get("has_more")) or len(page_events) < len(events)
        page["has_more"] = more
        if more and not page_events:
            return _relay_error_text(
                {"error": "relay trace response exceeds the response budget"}
            )
        if more:
            sequence = page_events[-1].get("sequence")
            if type(sequence) is not int or sequence <= after_sequence:
                return _relay_error_text(
                    {"error": "invalid relay trace pagination metadata"}
                )
            page["next_sequence"] = sequence
            page["next_cursor"] = f"{upper}:{sequence}"
        else:
            page["next_cursor"] = None
        rendered = _json_text(page)
        if len(rendered) <= _MCP_RELAY_MAX_CHARS:
            return rendered
        if len(page_events) > 1:
            page_events.pop()
            continue
        removed = False
        for field in ("recipient_container_ref", "recipient_session_ref"):
            for snapshot in page_snapshots:
                if field in snapshot:
                    snapshot.pop(field)
                    if field not in omitted_snapshot_fields:
                        omitted_snapshot_fields.append(field)
                        page["snapshot_fields_omitted"] = omitted_snapshot_fields
                    removed = True
            if removed:
                break
        if not removed:
            return _relay_error_text(
                {"error": "relay trace response exceeds the response budget"}
            )


def _relay_status_text(result: object, offset: int) -> str:
    if isinstance(result, dict) and "error" in result:
        return _relay_error_text(result)
    if not isinstance(result, dict) or not isinstance(result.get("payload"), str):
        return _relay_error_text({"error": "invalid relay status response"})

    payload = result["payload"]
    payload_offset = result.get("payload_offset")
    total = result.get("payload_total_chars")
    truncated = result.get("content_truncated")
    next_offset = result.get("next_offset")
    valid = (
        type(payload_offset) is int
        and payload_offset == offset
        and type(total) is int
        and total >= payload_offset + len(payload)
        and type(truncated) is bool
        and (next_offset is None or (type(next_offset) is int and next_offset > payload_offset))
        and next_offset == (payload_offset + len(payload) if payload_offset + len(payload) < total else None)
        and truncated == (payload_offset != 0 or next_offset is not None)
    )
    if not valid:
        return _relay_error_text({"error": "invalid relay status pagination metadata", "offset": offset})

    deliveries = result.get("deliveries")
    if not isinstance(deliveries, list):
        return _relay_error_text({"error": "invalid relay status response"})
    states: dict[str, int] = {}
    safe_deliveries = []
    for delivery in deliveries:
        if not isinstance(delivery, dict):
            return _relay_error_text({"error": "invalid relay status response"})
        safe_delivery = {key: value for key, value in delivery.items() if key != "claim_token"}
        safe_deliveries.append(safe_delivery)
        state = str(safe_delivery.get("state", "unknown"))
        states[state] = states.get(state, 0) + 1
    deliveries = safe_deliveries
    result = {**result, "deliveries": deliveries}

    full_text = _json_text(result)
    if len(full_text) <= _MCP_RELAY_MAX_CHARS:
        return full_text

    projected: list[dict[str, object]] = []

    def page(chars: int) -> dict[str, object]:
        body = payload[:chars]
        continued = payload_offset + chars < total
        page_result: dict[str, object] = {
            **{
                key: result[key]
                for key in (
                    "message_id", "sender_runtime", "sender_session_ref", "redacted",
                    "in_reply_to", "created_at", "expires_at",
                )
                if key in result
            },
            "payload": body,
            "payload_offset": payload_offset,
            "payload_total_chars": total,
            "content_truncated": payload_offset != 0 or continued,
            "next_offset": payload_offset + chars if continued else None,
            "delivery_count": len(deliveries),
            "delivery_states": states,
            "deliveries": projected,
        }
        if len(projected) < len(deliveries):
            page_result["deliveries_omitted"] = len(deliveries) - len(projected)
        return page_result

    fields = (
        "delivery_id", "recipient_endpoint_id", "recipient_runtime", "state",
        "destination_health", "activation",
    )
    for delivery in deliveries:
        compact = {key: delivery[key] for key in fields if key in delivery}
        compact = _fit_mcp_activation(
            compact,
            lambda fitted: {**page(0), "deliveries": [*projected, fitted]},
        )
        projected.append(compact)
        if len(_json_text(page(0))) > _MCP_RELAY_MAX_CHARS:
            projected.pop()
            break

    low, high = 0, len(payload)
    while low < high:
        middle = (low + high + 1) // 2
        if len(_json_text(page(middle))) <= _MCP_RELAY_MAX_CHARS:
            low = middle
        else:
            high = middle - 1
    if low == 0 and total > payload_offset:
        return _relay_error_text({"error": "relay status metadata exceeds the response budget", "offset": offset})
    return _json_text(page(low))

def _mcp_activation(value: object) -> dict[str, object]:
    mandatory = ("behavior", "availability", "qualification", "fallback")
    if not isinstance(value, dict) or any(not isinstance(value.get(key), str) for key in mandatory):
        return {
            "contract": "relay-activation/v1",
            "behavior": "unknown",
            "availability": "unknown",
            "qualification": "unknown",
            "fallback": "unknown",
        }
    allowed = (
        "contract", "runtime", "platform", "integration", "topology", "behavior",
        "qualification", "qualification_source", "availability",
        "availability_source", "fallback", "supported_evidence",
    )
    return {key: value[key] for key in allowed if key in value}


def _fit_mcp_activation(
    row: dict[str, object], envelope, budget: int = _MCP_RELAY_MAX_CHARS,
) -> dict[str, object]:
    result = dict(row)
    if "activation" not in result:
        return result
    result["activation"] = _mcp_activation(result["activation"])
    for fields in (
        ("topology",),
        ("platform", "integration"),
        ("qualification_source", "availability_source"),
        ("supported_evidence",),
    ):
        if len(_json_text(envelope(result))) <= budget:
            break
        activation = dict(result["activation"])
        for field in fields:
            activation.pop(field, None)
        result["activation"] = activation
    return result

def _relay_recipients_text(result: object, offset: int = 0) -> str:
    """Serialize one deterministic recipient page within the MCP Relay budget."""
    if offset < 0:
        return _relay_error_text({"error": "offset must be non-negative"})
    if isinstance(result, dict) and "error" in result:
        return _relay_error_text(result)
    if not isinstance(result, list) or not all(isinstance(row, dict) for row in result):
        return _relay_error_text({"error": "invalid relay recipients response"})

    rows = [dict(row) for row in result]
    rows.sort(key=lambda row: str(row.get("session_ref", "")))
    rows.sort(key=lambda row: str(row.get("last_seen_at", "")), reverse=True)
    rows.sort(key=lambda row: str(row.get("runtime", "")))
    for index, row in enumerate(rows):
        row["exact_selector"] = row.get("endpoint_id")
        if row.get("alias"):
            row["alias_selector"] = f"@{row['alias']}"
        rows[index] = _fit_mcp_activation(row, lambda fitted: {"recipients": [fitted], "offset": index, "next_offset": None, "has_more": False, "total_count": len(rows)})

    total = len(rows)

    def envelope(page: list[dict]) -> dict:
        next_offset = offset + len(page)
        return {
            "recipients": page,
            "offset": offset,
            "next_offset": next_offset if next_offset < total else None,
            "has_more": next_offset < total,
            "total_count": total,
        }

    page: list[dict] = []
    for row in rows[offset:]:
        if len(_json_text(envelope([*page, row]))) > _MCP_RELAY_MAX_CHARS:
            break
        page.append(row)
    payload = envelope(page)
    if not page and offset < total:
        return _relay_error_text({"error": "relay recipient entry exceeds the response budget", "offset": offset})
    return _json_text(payload)


def _relay_loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def _relay_global_discovery_local(base_url: str | None, mcp_host: str) -> bool:
    try:
        parsed = urlsplit(base_url or "")
        service_local = (
            parsed.scheme in {"http", "https"}
            and parsed.username is None
            and parsed.password is None
            and _relay_loopback(parsed.hostname)
        )
    except ValueError:
        return False
    return bool(service_local) and _relay_loopback(mcp_host)


def _relay_global_recipients_text(result: object, offset: int, exact: bool) -> str:
    if isinstance(result, dict) and "error" in result:
        return _relay_error_text({key: result[key] for key in ("error_kind", "status_code", "retryable") if key in result} | {"error": "global Relay discovery failed"})
    if not isinstance(result, dict):
        return _relay_error_text({"error": "invalid global Relay discovery response"})
    rows, total = result.get("sessions"), result.get("total")
    if (
        not isinstance(rows, list)
        or type(total) is not int or total < 0
        or result.get("offset") != offset
        or len(rows) > 10
        or not isinstance(result.get("as_of"), str)
    ):
        return _relay_error_text({"error": "invalid global Relay discovery response"})

    candidates = []
    for source in rows:
        if not isinstance(source, dict):
            return _relay_error_text({"error": "invalid global Relay discovery response"})
        try:
            endpoint_id = source["id"]
            if parse_selector(endpoint_id)[1] != "endpoint":
                raise ValueError("invalid endpoint")
            runtime = validate_runtime(source["runtime"])
            session_ref = _opaque(source["session_ref"], "session_ref")
            container_ref = _opaque(source["container_ref"], "container_ref", maximum=512)
            lifecycle = source["lifecycle"]
            health = source["destination_health"]
            if lifecycle not in {"recent", "dormant", "closed"} or health not in {"active", "unreachable", None}:
                raise ValueError("invalid state")
            if (lifecycle == "closed") != (health is None):
                raise ValueError("inconsistent state")
            title = source.get("title")
            if title is not None and not isinstance(title, str):
                raise ValueError("invalid title")
            alias = source.get("alias")
            if alias is not None:
                alias = validate_alias(alias)
            last_seen_at = source["last_seen_at"]
            if not isinstance(last_seen_at, str):
                raise ValueError("invalid timestamp")
        except (KeyError, TypeError, ValueError):
            return _relay_error_text({"error": "invalid global Relay discovery response"})
        candidate = {
            "exact_selector": endpoint_id, "runtime": runtime,
            "session_ref": session_ref, "container_ref": container_ref,
            "lifecycle": lifecycle, "destination_health": health,
            "last_seen_at": last_seen_at,
        }
        if title:
            candidate["title_hint"] = redact_sensitive(title)[:100]
        if alias:
            candidate["alias_selector"] = f"@{alias}"
        candidates.append(candidate)

    def envelope(page: list[dict]) -> dict:
        next_offset = offset + len(page)
        return {
            "scope": "service_global",
            "match_status": ("no_match" if total == 0 else "single_candidate" if total == 1 else "ambiguous") if exact else "candidates",
            "recipients": page,
            "offset": offset,
            "next_offset": next_offset if next_offset < total else None,
            "has_more": next_offset < total,
            "total_count": total,
            "as_of": result["as_of"],
        }

    page: list[dict] = []
    for candidate in candidates:
        if len(_json_text(envelope([*page, candidate]))) > _MCP_RELAY_MAX_CHARS:
            break
        page.append(candidate)
    if not page and candidates:
        return _relay_error_text({"error": "global Relay recipient entry exceeds response budget", "offset": offset})
    if not page and offset < total:
        return _relay_error_text({"error": "global Relay listing changed during pagination; restart at offset 0"})
    return _json_text(envelope(page))

def _history_page_request_error(
    limit: object,
    result_offset: object,
    result_revision: object,
) -> dict | None:
    if type(limit) is not int or not 1 <= limit <= 50:
        return {
            "error": "limit must be an integer between 1 and 50",
            "error_kind": "invalid_history_limit",
            "retryable": False,
        }
    if type(result_offset) is not int or result_offset < 0:
        return {
            "error": "result_offset must be a non-negative integer",
            "error_kind": "invalid_result_offset",
            "retryable": False,
        }
    if result_revision is not None and (
        not isinstance(result_revision, str)
        or len(result_revision) != 64
        or any(character not in "0123456789abcdef" for character in result_revision)
    ):
        return {
            "error": "result_revision must be a 64-character lowercase hex digest",
            "error_kind": "invalid_result_revision",
            "retryable": False,
        }
    if result_offset and result_revision is None:
        return {
            "error": "result_revision is required for a nonzero result_offset",
            "error_kind": "result_revision_required",
            "retryable": True,
            "action": "restart at result_offset 0 to obtain the current result_revision",
        }
    return None


def _fit_history_hit(hit: dict, envelope, budget: int) -> dict | None:
    fitted = copy.deepcopy(hit)

    def fits() -> bool:
        return len(_json_text(envelope([fitted]))) <= budget

    if fits():
        return fitted
    for key in ("match_channel", "session_group", "work_refs", "role", "occurred_at"):
        fitted.pop(key, None)
        if fits():
            return fitted

    payload = envelope([fitted])
    _trim_update_details(payload, [fitted], budget)
    if fits():
        return fitted

    updates = fitted.get("historical_updates") or []
    if updates:
        minimal_updates = [
            {
                key: update[key]
                for key in ("status", "replacement_status")
                if update.get(key) is not None
            }
            for update in updates
        ]
        minimal_updates = [update for update in minimal_updates if update]
        if minimal_updates:
            fitted["historical_updates"] = minimal_updates
            if not fits() and len(minimal_updates) > 1:
                preferred = next(
                    (
                        update
                        for update in minimal_updates
                        if update.get("replacement_status") == "current"
                    ),
                    minimal_updates[0],
                )
                fitted["historical_updates"] = [preferred]
                fitted["historical_updates_omitted"] = (
                    fitted.get("historical_updates_omitted", 0)
                    + len(minimal_updates)
                    - 1
                )
        else:
            fitted.pop("historical_updates", None)
        if fits():
            return fitted

    excerpt = fitted.get("excerpt")
    if isinstance(excerpt, str) and excerpt:
        low, high = 0, len(excerpt)
        while low < high:
            middle = (low + high + 1) // 2
            fitted["excerpt"] = excerpt[:middle]
            if len(_json_text(envelope([fitted]))) <= budget:
                low = middle
            else:
                high = middle - 1
        if low:
            fitted["excerpt"] = excerpt[:low]
            return fitted
        fitted.pop("excerpt", None)

    fitted["preview_unavailable"] = True
    return fitted if fits() else None


def _compact_history(
    result: dict,
    query: str,
    limit: int = 3,
    container_ref: str | None = None,
    thread_ref: str | None = None,
    search_mode: str | None = None,
    requested_work_ref: str | None = None,
    *,
    result_offset: int = 0,
    result_revision: str | None = None,
    revision_context: dict[str, object] | None = None,
    include_packaging_observation: bool = False,
) -> dict:
    """Present History through the shared compactor; errors keep their legacy shape."""
    if "error" in result:
        return _bounded_error(result, _MCP_SEARCH_MAX_CHARS)
    return compact_history(
        result, query, limit, container_ref, thread_ref, search_mode, requested_work_ref,
        result_offset=result_offset, result_revision=result_revision,
        revision_context=revision_context,
        include_packaging_observation=include_packaging_observation,
    )
def _bounded_expansion(
    result: dict,
    max_chars: int = _MCP_EXPANSION_MAX_CHARS,
    *,
    content_offset: int = 0,
    content_revision: str | None = None,
) -> dict:
    max_chars = min(_MCP_EXPANSION_MAX_CHARS, max_chars)
    if max_chars < _MCP_EXPANSION_MIN_CHARS:
        return {
            "error": "max_chars is too small for the expansion anchor",
            "min_max_chars": _MCP_EXPANSION_MIN_CHARS,
        }
    if type(content_offset) is not int or content_offset < 0:
        return _bounded_error({
            "error": "content_offset must be a non-negative integer",
            "error_kind": "invalid_content_offset",
            "retryable": False,
        }, max_chars)
    if content_offset and not content_revision:
        return _bounded_error({
            "error": "content_revision is required for a nonzero content_offset",
            "error_kind": "content_revision_required",
            "retryable": True,
            "action": "restart at content_offset 0 to obtain the current content_revision",
        }, max_chars)
    if "error" in result:
        return _bounded_error(result, max_chars)

    projected = []
    for item in result.get("items") or []:
        projected.append({
            "source_item_id": item.get("source_item_id"),
            "is_anchor": bool(item.get("is_anchor")),
            "presentation_role": "anchor" if item.get("is_anchor") else "neighbor",
            **{k: item[k] for k in ("role", "occurred_at") if item.get(k) is not None},
            **_history_fields(item),
            "content": item.get("content") or "",
        })
    anchor = next(
        (item for item in projected if item.get("is_anchor")),
        projected[0] if projected else None,
    )
    if anchor is None:
        out = {
            "items": [],
            "supported_memories": result.get("supported_memories"),
            "parent_lookup_id": result.get("parent_lookup_id"),
            "effective_max_chars": max_chars,
        }
        if len(_json_text(out)) > max_chars:
            out["supported_memories"] = None
        if len(_json_text(out)) > max_chars:
            return {
                "error": "expansion exceeds the response budget",
                "min_max_chars": _MCP_EXPANSION_MIN_CHARS,
            }
        return out

    full_content = {id(item): item["content"] for item in projected}
    anchor_content = full_content[id(anchor)]
    current_revision = "sha256:" + hashlib.sha256(
        anchor_content.encode("utf-8")
    ).hexdigest()
    if content_offset and content_revision != current_revision:
        return _bounded_error({
            "error": "source content changed during continuation",
            "error_kind": "stale_content_revision",
            "retryable": True,
            "action": "restart at content_offset 0 to obtain the current content_revision",
        }, max_chars)

    content_total_chars = len(anchor_content)
    effective_offset = min(content_offset, content_total_chars)
    following_ids = [
        item["source_item_id"] for item in projected[projected.index(anchor) + 1:]
    ]
    next_source_item_id = result.get("next_source_item_id")
    omitted = 0
    if content_offset:
        omitted = len(projected) - 1
        projected[:] = [anchor]
        if following_ids:
            next_source_item_id = following_ids[0]

    for item in projected:
        item["content"] = ""
        if full_content[id(item)]:
            item["content_truncated"] = True

    out = {
        "items": projected,
        "supported_memories": result.get("supported_memories"),
        "parent_lookup_id": result.get("parent_lookup_id"),
        "effective_max_chars": max_chars,
        "content_offset": effective_offset,
        "content_total_chars": content_total_chars,
        "content_revision": current_revision,
        "has_more": effective_offset < content_total_chars,
        "next_offset": effective_offset if effective_offset < content_total_chars else None,
    }
    if omitted:
        out["items_omitted"] = omitted
    if next_source_item_id is not None:
        out["next_source_item_id"] = next_source_item_id

    anchor_base = anchor
    remaining = anchor_content[effective_offset:]

    def set_anchor_page(chars: int) -> None:
        anchor_index = next(
            i for i, item in enumerate(projected) if item.get("is_anchor")
        )
        end = effective_offset + chars
        has_more = end < content_total_chars
        page = dict(anchor_base)
        page["content"] = remaining[:chars]
        if effective_offset or has_more:
            page["content_truncated"] = True
        else:
            page.pop("content_truncated", None)
        projected[anchor_index] = page
        out["has_more"] = has_more
        out["next_offset"] = end if has_more else None

    # A complete page can serialize smaller than a truncated page because it
    # drops content_truncated and uses a null next_offset. Test it first.
    set_anchor_page(len(remaining))
    if len(_json_text(out)) > max_chars:
        set_anchor_page(0)
        _trim_update_details(out, projected, max_chars)
        anchor_base = next(item for item in projected if item.get("is_anchor"))
        if len(_json_text(out)) > max_chars:
            out["supported_memories"] = None
        while len(_json_text(out)) > max_chars and len(projected) > 1:
            anchor_index = next(
                i for i, item in enumerate(projected) if item.get("is_anchor")
            )
            farthest = max(
                (item for item in projected if not item.get("is_anchor")),
                key=lambda item: (
                    abs(projected.index(item) - anchor_index),
                    projected.index(item),
                ),
                default=None,
            )
            if farthest is None:
                break
            source_id = farthest["source_item_id"]
            if source_id in following_ids:
                current = out.get("next_source_item_id")
                if (
                    current not in following_ids
                    or following_ids.index(source_id) < following_ids.index(current)
                ):
                    out["next_source_item_id"] = source_id
            projected.remove(farthest)
            omitted += 1
            out["items_omitted"] = omitted
        set_anchor_page(len(remaining))

    if (
        "next_source_item_id" in out
        and out.get("supported_memories") is None
        and len(_json_text(out)) > max_chars
    ):
        out.pop("supported_memories", None)

    if len(_json_text(out)) > max_chars:
        set_anchor_page(0)
        if len(_json_text(out)) > max_chars:
            return {
                "error": (
                    "expansion exceeds the response budget"
                    if "next_source_item_id" in out
                    else "max_chars is too small for the expansion anchor"
                ),
                "min_max_chars": _MCP_EXPANSION_MIN_CHARS,
            }
        low, high = 0, len(remaining) - 1
        while low < high:
            middle = (low + high + 1) // 2
            set_anchor_page(middle)
            if len(_json_text(out)) <= max_chars:
                low = middle
            else:
                high = middle - 1
        set_anchor_page(low)
    else:
        low = len(remaining)
    if remaining and low == 0:
        return _bounded_error({
            "error": "max_chars leaves no room for source content",
            "error_kind": "insufficient_content_budget",
            "retryable": False,
            "action": "increase max_chars",
        }, max_chars)

    if not out["has_more"] and not content_offset:
        anchor_index = next(
            i for i, item in enumerate(projected) if item.get("is_anchor")
        )
        order = sorted(
            (i for i in range(len(projected)) if i != anchor_index),
            key=lambda i: (abs(i - anchor_index), i),
        )
        for index in order:
            original = projected[index]
            content = full_content[id(original)]
            if not content:
                continue
            candidate = dict(original)
            candidate["content"] = content
            candidate.pop("content_truncated", None)
            projected[index] = candidate
            if len(_json_text(out)) <= max_chars:
                continue
            projected[index] = original
            low, high = 0, len(content)
            while low < high:
                middle = (low + high + 1) // 2
                candidate = dict(original)
                candidate["content"] = content[:middle]
                candidate["content_truncated"] = True
                projected[index] = candidate
                if len(_json_text(out)) <= max_chars:
                    low = middle
                else:
                    high = middle - 1
                projected[index] = original
            candidate = dict(original)
            candidate["content"] = content[:low]
            candidate["content_truncated"] = low < len(content)
            projected[index] = candidate

    if len(_json_text(out)) > max_chars:
        return {
            "error": "expansion exceeds the response budget",
            "min_max_chars": _MCP_EXPANSION_MIN_CHARS,
        }
    return out

NOT_CONFIGURED_MSG = (
    "Pallium memory system is not configured. "
    "No memory tools available. "
    "Set PALLIUM_BASE_URL to the Pallium HTTP server URL."
)


def _codex_bridge_enabled(transport: str) -> bool:
    return (
        transport == "stdio"
        and os.environ.get("PALLIUM_CODEX_BRIDGE_MODE") == "inert"
        and os.environ.get("PALLIUM_AGENT_REF") == "codex"
        and bool(os.environ.get("CODEX_APP_TOOLS_PIPE_PATH"))
    )


def _codex_shadow_enabled(transport: str) -> bool:
    if not (
        sys.platform == "win32"
        and transport == "stdio"
        and os.environ.get("PALLIUM_CODEX_BRIDGE_MODE") == "shadow"
        and os.environ.get("PALLIUM_AGENT_REF") == "codex"
        and bool(os.environ.get("CODEX_APP_TOOLS_PIPE_PATH"))
        and bool(os.environ.get("PALLIUM_CODEX_SHADOW_BOOTSTRAP_FILE"))
    ):
        return False
    try:
        return bool(importlib.import_module("app.codex_bridge_pipe").native_available())
    except Exception:
        return False


def _codex_inventory_enabled(transport: str) -> bool:
    if not (
        sys.platform == "win32"
        and transport == "stdio"
        and os.environ.get("PALLIUM_CODEX_BRIDGE_MODE") == "inventory"
        and os.environ.get("PALLIUM_AGENT_REF") == "codex"
        and "CODEX_APP_TOOLS_PIPE_PATH" in os.environ
        and bool(os.environ.get("PALLIUM_CODEX_INVENTORY_BOOTSTRAP_FILE"))
    ):
        return False
    try:
        return bool(importlib.import_module("app.codex_bridge_pipe").native_available())
    except Exception:
        return False


def _bridge_diagnostic(category: str) -> None:
    try:
        print(f"Pallium Codex bridge inert: {category}", file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


@asynccontextmanager
async def _codex_bridge_lifespan(server, *, shadow=False, inventory=False, retained=False):
    try:
        module = importlib.import_module("app.mcp.codex_desktop_bridge")
    except asyncio.CancelledError:
        raise
    except Exception:
        _bridge_diagnostic("import-failed")
        yield {}
        return

    try:
        if retained:
            manager = module.retained_lifespan(server)
        elif inventory:
            manager = module.inventory_lifespan(server)
        else:
            manager = module.shadow_lifespan(server) if shadow else module.lifespan(server)
        state = await asyncio.wait_for(manager.__aenter__(), timeout=1.0)
    except asyncio.CancelledError:
        raise
    except Exception:
        _bridge_diagnostic("startup-failed")
        yield {}
        return

    try:
        yield state
    finally:
        try:
            await asyncio.wait_for(manager.__aexit__(None, None, None), timeout=1.0)
        except asyncio.CancelledError:
            raise
        except Exception:
            _bridge_diagnostic("shutdown-failed")


def _codex_shadow_lifespan(server):
    return _codex_bridge_lifespan(server, shadow=True)


def _codex_inventory_lifespan(server):
    return _codex_bridge_lifespan(server, inventory=True)


def _codex_retained_lifespan(server):
    return _codex_bridge_lifespan(server, retained=True)


def _codex_retained_enabled(transport: str) -> bool:
    return (sys.platform == "win32" and transport == "stdio"
            and os.environ.get("PALLIUM_CODEX_BRIDGE_MODE") not in {"inert", "shadow", "inventory"}
            and os.environ.get("PALLIUM_AGENT_REF") == "codex"
            and bool(os.environ.get("CODEX_APP_TOOLS_PIPE_PATH")))


def _codex_bridge_caller_pair(request) -> dict[str, str] | None:
    meta = request.meta
    values = meta if isinstance(meta, dict) else meta.model_dump()
    thread_ref, error = resolve_codex_thread_ref(values)
    nested = values.get("x-codex-turn-metadata", {})
    turns = [values[key] for key in ("turnId",) if key in values]
    if isinstance(nested, dict) and "turn_id" in nested:
        turns.append(nested["turn_id"])
    valid_turn = bool(turns) and all(
        isinstance(value, str) and value == value.strip()
        and 0 < len(value) <= 255 and value.isprintable() for value in turns
    ) and len(set(turns)) == 1
    if error or not valid_turn:
        return None
    return {"thread_ref": thread_ref, "turn_ref": turns[0]}


def create_server(*, host: str = "127.0.0.1", port: int = 8001, lifespan=None,
                  codex_shadow: bool = False, codex_inventory: bool = False,
                  codex_retained: bool = False, tool_adapter=None,
                  relay_bind_host: str | None = None) -> FastMCP:
    """Create a FastMCP server with Pallium tools registered."""
    from mcp.server.fastmcp import Context, FastMCP
    try:
        from mcp.server.fastmcp.exceptions import ToolError
    except ImportError:
        from mcp.server.fastmcp import ToolError
    # stateless_http: every Pallium MCP tool is a single-shot RPC, so we don't
    # need server-side session affinity. Stateless mode survives server
    # restarts (sessions are otherwise in-process only) — without it, clients
    # holding a session id from before the restart get -32600 "Session not
    # found" and have to reinitialize.
    server = FastMCP("pallium", host=host, port=port, stateless_http=True, lifespan=lifespan)
    # Mounted callers supply the owning listener's host (empty means unknown).
    # Standalone callers keep their existing FastMCP bind as the gate input.
    global_relay_host = host if relay_bind_host is None else relay_bind_host

    def register_tool(tool):
        """Register through FastMCP, optionally adapting or excluding a public tool."""
        exposed = tool
        if tool_adapter is not None:
            exposed = tool_adapter(tool.__name__, tool, server.get_context)
            if exposed is None:
                return tool
        return server.tool()(exposed)

    if codex_shadow:
        async def shadow_request(operation: str, ctx) -> str:
            from app.mcp.codex_desktop_bridge import public_status
            result = {"reason": "invalid-metadata"}
            try:
                request = ctx.request_context
                caller = _codex_bridge_caller_pair(request)
                if caller is not None and os.environ.get("PALLIUM_AGENT_REF") == "codex":
                    worker = request.lifespan_context.get("codex_shadow")
                    if worker is not None:
                        result = await worker.request(operation, caller)
                    else:
                        result = {"reason": "stopped"}
            except Exception:
                pass
            return json.dumps(public_status(result))

        async def pallium_codex_bridge_shadow_enroll(ctx) -> str:
            """Enroll the independently approved current Codex pair for finite shadow observation."""
            return await shadow_request("enroll", ctx)

        async def pallium_codex_bridge_shadow_status(ctx) -> str:
            """Read bounded shadow status for the authenticated current Codex pair."""
            return await shadow_request("status", ctx)

        for tool in (pallium_codex_bridge_shadow_enroll, pallium_codex_bridge_shadow_status):
            tool.__annotations__["ctx"] = Context
            register_tool(tool)

    if codex_inventory:
        async def pallium_codex_bridge_inventory_register(ctx) -> str:
            """Request separately armed, finite service custody for read-only Desktop inventory."""
            from app.mcp.codex_desktop_bridge import inventory_status
            result = {"reason": "stopped"}
            try:
                request = ctx.request_context
                caller = _codex_bridge_caller_pair(request)
                worker = request.lifespan_context.get("codex_inventory")
                if worker is not None and caller is not None and os.environ.get("PALLIUM_AGENT_REF") == "codex":
                    result = await worker.register(caller)
            except Exception:
                result = {"reason": "native-failed"}
            return json.dumps(inventory_status(result))

        pallium_codex_bridge_inventory_register.__annotations__["ctx"] = Context
        register_tool(pallium_codex_bridge_inventory_register)

    def relay_tool(function):
        @wraps(function)
        async def wrapped(*args, **kwargs):
            if codex_retained:
                try:
                    request = server.get_context().request_context
                    caller = _codex_bridge_caller_pair(request)
                    worker = request.lifespan_context.get("codex_retained")
                    if caller is None:
                        _bridge_diagnostic("retained-caller-absent")
                    elif worker is None:
                        _bridge_diagnostic("retained-worker-absent")
                    elif os.environ.get("PALLIUM_AGENT_REF") != "codex":
                        _bridge_diagnostic("retained-agent-mismatch")
                    else:
                        from app.mcp.codex_desktop_bridge import inventory_status
                        outcome = inventory_status(await worker.register(caller))
                        _bridge_diagnostic(f"retained-register-{outcome['status']}-{outcome.get('reason', 'unspecified')}")
                except Exception:
                    _bridge_diagnostic("retained-register-exception")
            result = await function(*args, **kwargs)
            if not isinstance(result, str):
                return result
            try:
                payload = json.loads(result)
            except (TypeError, ValueError):
                payload = {"error": result}
            if not isinstance(payload, dict):
                payload = {"error": "invalid relay response"}
            if "error" in payload:
                budget = (
                    _MCP_RELAY_WORK_REFS_MAX_CHARS
                    if function.__name__ in {
                        "pallium_relay_work_refs",
                        "pallium_relay_attach_work_ref",
                        "pallium_relay_detach_work_ref",
                        "pallium_relay_participants",
                    }
                    else _MCP_RELAY_MAX_CHARS
                )
                if function.__name__ == "pallium_relay_receive":
                    requested = kwargs.get("max_chars", args[0] if args else 0)
                    if type(requested) is int and requested >= _MCP_RELAY_MIN_CHARS:
                        budget = min(requested, _MCP_RELAY_MAX_CHARS)
                prefix = f"Error executing tool {function.__name__}: "
                raise ToolError(_relay_error_text(payload, max(2, budget - len(prefix))))
            return result
        return wrapped

    def current_relay_identity(ctx, request_ctx):
        hermes_request = current_hermes_request()
        if hermes_request is not None:
            return "hermes", hermes_request.identity.session_id, None
        runtime = ctx.agent_ref
        session_ref = ctx.thread_ref
        metadata = None
        if request_ctx:
            try:
                metadata = request_ctx.request_context.meta
            except ValueError:
                pass
        opencode_session, opencode_error = resolve_opencode_thread_ref(metadata)
        if opencode_error:
            return None, None, f"Error: {opencode_error}. Current-session Relay tools remain fail-closed."
        if opencode_session is not None:
            if runtime not in (None, "opencode"):
                return None, None, "Error: OpenCode session metadata conflicts with configured runtime."
            return "opencode", opencode_session, None
        if not runtime:
            return None, None, (
                "Error: PALLIUM_AGENT_REF is not set. Current-session Relay tools "
                "require integration-injected runtime identity."
            )
        if runtime == "codex":
            session_ref, metadata_error = resolve_codex_thread_ref(metadata)
            if metadata_error:
                return None, None, (
                    f"Error: {metadata_error}; upgrade or reload Codex, then retry. "
                    "Current-session Relay tools remain fail-closed."
                )
        if not session_ref:
            return None, None, (
                "Error: PALLIUM_THREAD_REF is not set. Current-session Relay tools "
                "require integration-injected session identity."
            )
        return runtime, session_ref, None

    def other_caller_error(ctx, request_ctx, runtime, session_ref):
        """A managed host acts only as its own session. A hookless setup has no other identity to check."""
        if ctx.session_namespace is None:
            return None
        own_runtime, own_session_ref, identity_error = current_relay_identity(ctx, request_ctx)
        if identity_error:
            return identity_error
        if (runtime, session_ref) != (own_runtime, own_session_ref):
            return (
                "Error: the supplied runtime and session are not this session. "
                "Copy them from the injected agent_ref and thread_ref."
            )
        return None

    @register_tool
    async def pallium_query(
        query: str,
        limit: int = 5,
        container_ref: str | None = None,
        thread_ref: str | None = None,
        actor_ref: str | None = None,
        visibility: str | None = None,
    ) -> str:
        """Search Pallium memory. Use when automatic memory injection is missing something specific — e.g. a past decision, investigation outcome, or context from a previous conversation that wasn't auto-injected. Requires a visibility context: pass BOTH `container_ref` and `visibility` (e.g. "private"), or the search fails closed and returns no results with `decision_reason: "visibility_context_required"`."""
        ctx = resolve_context(
            container_ref=container_ref,
            thread_ref=thread_ref,
            actor_ref=actor_ref,
            visibility=visibility,
        )
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        client = PalliumMcpClient(ctx)
        result = await client.query(query, limit=limit)
        return json.dumps(result, indent=2, default=str)

    @register_tool
    async def pallium_search_history_by_work_ref(
        work_ref: Annotated[str, BeforeValidator(_mask_invalid_work_ref)],
        query: str | None = None, limit: Annotated[StrictInt, Field(ge=1, le=50)] = 3,
        container_ref: str | None = None, thread_ref: str | None = None,
        source_thread_ref: str | None = None,
        actor_ref: str | None = None, visibility: str | None = None,
        request_source_item_id: str | None = None,
        result_offset: Annotated[StrictInt, Field(ge=0)] = 0,
        result_revision: StrictStr | None = None,
    ) -> str:
        """A narrow exact-reference search for current work. Copy injected `work_ref`; never guess it. It can miss related work; use broad topic-level search then. Blank query returns newest state. `source_thread_ref` is an exact source filter; omit it for all sessions. `actor_ref` is an exact metadata filter; omit it for all actors. Continue with `next_offset` and unchanged `result_revision`; restart at 0 when stale."""
        page_error = _history_page_request_error(limit, result_offset, result_revision)
        if page_error is not None:
            return _json_text(page_error)

        from core.work_ref import work_refs_from_metadata

        requested_refs = work_refs_from_metadata({"pallium_work_refs": [work_ref]})
        if len(requested_refs) != 1:
            return _json_text({"error": "work_ref must be one valid identifier"})
        requested_work_ref = requested_refs[0]
        ctx = resolve_context(container_ref=container_ref, thread_ref=thread_ref, actor_ref=actor_ref, visibility=visibility)
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        client = PalliumMcpClient(ctx)
        stage = "search"
        delivery_attempt_id: str | None = None

        async def search_and_finalize() -> str:
            nonlocal stage, delivery_attempt_id
            result = await client.search_history_by_work_ref(
                requested_work_ref, query, limit=limit,
                actor_ref=actor_ref,
                source_thread_ref=source_thread_ref,
                request_source_item_id=request_source_item_id, defer_delivery=True,
            )
            compact = _compact_history(
                result,
                query or "",
                limit,
                ctx.container_ref,
                ctx.thread_ref,
                search_mode="exact_work_ref",
                requested_work_ref=requested_work_ref,
                result_offset=result_offset,
                result_revision=result_revision,
                revision_context={
                    "mode": "exact_work_ref",
                    "query": query or "",
                    "limit": limit,
                    "container_ref": ctx.container_ref,
                    "active_session_ref": ctx.thread_ref,
                    "source_thread_ref": source_thread_ref,
                    "visibility": ctx.visibility,
                    "actor_ref": actor_ref,
                    "source_type": None,
                    "role": None,
                    "artifact_kind": None,
                    "work_refs": [requested_work_ref],
                    "request_source_item_id": request_source_item_id,
                },
            )
            if "error" not in compact and result.get("delivery_attempt_id"):
                stage = "finalization"
                delivery_attempt_id = result["delivery_attempt_id"]
                receipt = await client.finalize_historical_delivery(
                    result["delivery_attempt_id"],
                    items=[{"source_item_id": item["source_item_id"], "role": "search_match"} for item in compact.get("results", [])],
                )
                if receipt.get("error"):
                    return _json_text(receipt)
                compact["lookup_event_id"] = receipt.get("lookup_event_id")
            return _json_text(compact)

        try:
            return await asyncio.wait_for(search_and_finalize(), _MCP_HISTORY_DEADLINE_SECONDS)
        except asyncio.TimeoutError:
            if stage == "finalization" and delivery_attempt_id:
                return _json_text(_history_finalization_timeout_payload(delivery_attempt_id))
            return _json_text(_history_timeout_payload())

    @register_tool
    async def pallium_search_history(
        query: str,
        limit: Annotated[StrictInt, Field(ge=1, le=50)] = 3,
        container_ref: str | None = None,
        thread_ref: str | None = None,
        source_thread_ref: str | None = None,
        actor_ref: str | None = None,
        visibility: str | None = None,
        source_type: str | None = None,
        role: str | None = None,
        artifact_kind: str | None = None,
        work_refs: list[str] | None = None,
        request_source_item_id: str | None = None,
        relay_name: str | None = None,
        result_offset: Annotated[StrictInt, Field(ge=0)] = 0,
        result_revision: StrictStr | None = None,
    ) -> str:
        """Topic search. `work_refs` is compatibility-only; prefer exact work-ref search. History cannot prove messages were received or sent, live checks, approval, or actions were completed; verify live. Prefer `current_text` to `historical_updates`. Copy injected `container_ref`. Role history: get current name via `pallium_relay_address`, then exact `relay_name`; container scope stays unchanged. Exact source `source_thread_ref`; exact metadata filter `actor_ref`; omit either for all. Requires `container_ref` and visibility. Page by `next_offset`/`result_revision`; stale: restart at 0."""
        page_error = _history_page_request_error(limit, result_offset, result_revision)
        if page_error is not None:
            return _json_text(page_error)

        from core.work_ref import work_refs_from_metadata

        normalized_work_refs = list(work_refs_from_metadata({"pallium_work_refs": work_refs or []}))
        ctx = resolve_context(
            container_ref=container_ref,
            thread_ref=thread_ref,
            actor_ref=actor_ref,
            visibility=visibility,
        )
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        client = PalliumMcpClient(ctx)
        stage = "search"
        delivery_attempt_id: str | None = None

        async def search_and_finalize() -> str:
            nonlocal stage, delivery_attempt_id
            result = await client.search_history(
                query,
                limit=limit,
                source_type=source_type,
                role=role,
                artifact_kind=artifact_kind,
                actor_ref=actor_ref,
                source_thread_ref=source_thread_ref,
                work_refs=work_refs,
                request_source_item_id=request_source_item_id,
                relay_name=relay_name,
                defer_delivery=True,
            )
            compact = _compact_history(
                result,
                query,
                limit,
                ctx.container_ref,
                ctx.thread_ref,
                result_offset=result_offset,
                result_revision=result_revision,
                revision_context={
                    "mode": "broad",
                    "query": query,
                    "limit": limit,
                    "container_ref": ctx.container_ref,
                    "active_session_ref": ctx.thread_ref,
                    "source_thread_ref": source_thread_ref,
                    "visibility": ctx.visibility,
                    "actor_ref": actor_ref,
                    "source_type": source_type,
                    "role": role,
                    "artifact_kind": artifact_kind,
                    "work_refs": normalized_work_refs,
                    "request_source_item_id": request_source_item_id,
                    "relay_name": relay_name,
                },
            )
            if "error" not in compact and result.get("delivery_attempt_id"):
                stage = "finalization"
                delivery_attempt_id = result["delivery_attempt_id"]
                receipt = await client.finalize_historical_delivery(
                    result["delivery_attempt_id"],
                    items=[
                        {
                            "source_item_id": item["source_item_id"],
                            "role": "search_match",
                        }
                        for item in compact.get("results", [])
                    ],
                )
                if receipt.get("error"):
                    return _json_text(receipt)
                compact["lookup_event_id"] = receipt.get("lookup_event_id")
            return _json_text(compact)

        try:
            return await asyncio.wait_for(search_and_finalize(), _MCP_HISTORY_DEADLINE_SECONDS)
        except asyncio.TimeoutError:
            if stage == "finalization" and delivery_attempt_id:
                return _json_text(_history_finalization_timeout_payload(delivery_attempt_id))
            return _json_text(_history_timeout_payload())

    def _bounded_history_diagnostic(result: object) -> dict:
        """Project a useful diagnostic within its dedicated MCP budget."""
        if not isinstance(result, dict):
            return {"error_kind": "invalid_response", "retryable": False}
        if result.get("error_kind"):
            return {
                key: result[key]
                for key in ("error_kind", "status_code", "retryable", "action")
                if key in result
            }
        payload = copy.deepcopy(result)
        if len(_json_text(payload)) <= _MCP_HISTORY_DIAGNOSTIC_MAX_CHARS:
            return payload
        trace = payload.get("trace")
        if not isinstance(trace, dict):
            return {"error_kind": "invalid_response", "retryable": False}
        sections: list[dict] = []
        for stage in trace.get("stages", []):
            if isinstance(stage, dict) and isinstance(stage.get("candidates"), list):
                sections.append(stage)
        fusion = trace.get("fusion")
        if isinstance(fusion, dict) and isinstance(fusion.get("candidates"), list):
            sections.append(fusion)
        ranking = trace.get("ranking")
        if isinstance(ranking, dict) and isinstance(ranking.get("results"), list):
            sections.append({"candidates": ranking["results"], "owner": ranking})
        while len(_json_text(payload)) > _MCP_HISTORY_DIAGNOSTIC_MAX_CHARS:
            section = max(sections, key=lambda item: len(item["candidates"]), default=None)
            if section is None or not section["candidates"]:
                return {
                    "error_kind": "diagnostic_response_exceeds_budget",
                    "retryable": False,
                    "diagnostic_id": payload.get("diagnostic_id"),
                }
            removed = section["candidates"].pop()
            owner = section.get("owner", section)
            owner["omitted_count"] = int(owner.get("omitted_count", 0)) + 1
            if owner is ranking:
                retained = trace.get("packaging", {}).get("retained_final_ranks", [])
                removed_rank = removed.get("rank") if isinstance(removed, dict) else None
                trace["packaging"]["retained_final_ranks"] = [
                    rank for rank in retained if rank != removed_rank
                ]
        return payload

    @register_tool
    async def pallium_create_history_diagnostic(
        query: str,
        idempotency_key: Annotated[StrictStr, Field(min_length=1, max_length=128)],
        limit: Annotated[StrictInt, Field(ge=1, le=50)] = 5,
        container_ref: str | None = None,
        thread_ref: str | None = None,
        source_thread_ref: str | None = None,
        actor_ref: str | None = None,
        visibility: str | None = None,
        source_type: str | None = None,
        role: str | None = None,
        artifact_kind: str | None = None,
        work_refs: list[str] | None = None,
        request_source_item_id: str | None = None,
    ) -> str:
        """Create a bounded private explanation of a source-only History query. Optional source filters only narrow candidates."""
        ctx = resolve_context(container_ref=container_ref, thread_ref=thread_ref, actor_ref=actor_ref, visibility=visibility)
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        try:
            result = await asyncio.wait_for(PalliumMcpClient(ctx).create_history_diagnostic(
                query, limit=limit, source_type=source_type, role=role,
                artifact_kind=artifact_kind, actor_ref=actor_ref, work_refs=work_refs,
                source_thread_ref=source_thread_ref,
                request_source_item_id=request_source_item_id,
                idempotency_key=idempotency_key,
            ), _MCP_HISTORY_DEADLINE_SECONDS)
        except asyncio.TimeoutError:
            return _json_text(_history_timeout_payload())
        return _json_text(_bounded_history_diagnostic(result))

    @register_tool
    async def pallium_read_history_diagnostic(
        diagnostic_id: str,
        container_ref: str | None = None,
        thread_ref: str | None = None,
        visibility: str | None = None,
    ) -> str:
        """Reread one private History diagnostic. Saved source filters cannot be overridden."""
        ctx = resolve_context(container_ref=container_ref, thread_ref=thread_ref, visibility=visibility)
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        try:
            result = await asyncio.wait_for(PalliumMcpClient(ctx).read_history_diagnostic(diagnostic_id), _MCP_HISTORY_DEADLINE_SECONDS)
        except asyncio.TimeoutError:
            return _json_text(_history_timeout_payload())
        return _json_text(_bounded_history_diagnostic(result))
    @register_tool
    async def pallium_query_debug(
        query: str,
        container_ref: str | None = None,
        thread_ref: str | None = None,
        actor_ref: str | None = None,
        visibility: str | None = None,
    ) -> str:
        """Investigate Pallium retrieval — debug why a memory was or wasn't found. Returns retrieval stages, candidate scores, visibility filtering, and injection decision reasoning. Use when a user asks 'why don't you remember X?' or when you suspect a memory should exist but wasn't injected."""
        ctx = resolve_context(
            container_ref=container_ref,
            thread_ref=thread_ref,
            actor_ref=actor_ref,
            visibility=visibility,
        )
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        client = PalliumMcpClient(ctx)
        result = await client.query_debug(query)
        return json.dumps(result, indent=2, default=str)

    @register_tool
    async def pallium_ingest(
        content: str,
        source_type: str = "agent_artifact",
        source_id: str | None = None,
        artifact_kind: str | None = None,
        role: str | None = None,
        container_ref: str | None = None,
        thread_ref: str | None = None,
        actor_ref: str | None = None,
        visibility: str | None = None,
    ) -> str:
        """Store a conversation artifact in Pallium for semantic processing. Pass artifact_kind="note" when the user explicitly asks to remember something — this preserves content faithfully with a dedicated extraction prompt. Without artifact_kind, the standard type-classification extraction pipeline is used. Do not use for routine conversation — the integration layer already ingests outputs automatically."""
        ctx = resolve_context(
            container_ref=container_ref,
            thread_ref=thread_ref,
            actor_ref=actor_ref,
            visibility=visibility,
        )
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        client = PalliumMcpClient(ctx)
        result = await client.ingest(
            content=content,
            source_type=source_type,
            source_id=source_id,
            artifact_kind=artifact_kind,
            role=role,
        )
        return json.dumps(result, indent=2, default=str)

    @register_tool
    async def pallium_expand(
        memory_object_id: str,
        container_ref: str | None = None,
        actor_ref: str | None = None,
        visibility: str | None = None,
    ) -> str:
        """Get the full structured payload and source items for a memory object.

        Use when a memory card has [+expand] available and you need:
        - The complete structured fields (decision evidence, key findings, conclusions, etc.)
        - The original source conversation turns that backed the memory

        Returns a JSON object with 'payload' (structured fields) and 'items' (source turns).
        Pass the memory_object_id from the [ref: ...] annotation on a memory block."""
        ctx = resolve_context(
            container_ref=container_ref,
            actor_ref=actor_ref,
            visibility=visibility,
        )
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        client = PalliumMcpClient(ctx)
        result = await client.get_memory_expand(memory_object_id)
        return json.dumps(result, indent=2, default=str)

    @register_tool
    async def pallium_expand_source(
        source_item_id: str,
        before: int = 1,
        after: int = 1,
        max_chars: int = 4000,
        content_offset: StrictInt = 0,
        content_revision: str | None = None,
        include_supported_memories: bool = False,
        parent_lookup_id: str | None = None,
        container_ref: str | None = None,
        actor_ref: str | None = None,
        visibility: str | None = None,
        thread_ref: str | None = None,
    ) -> str:
        """Expand a hit. Continue with `next_offset` + `content_revision`. Open `next_source_item_id` at offset 0 without that revision; it is not content. Keep scope and search `parent_lookup_id`. Omit `actor_ref` for eligible actors; supplied filters exactly. Treat outdated `historical_updates` as historical."""
        ctx = resolve_context(
            container_ref=container_ref,
            actor_ref=actor_ref,
            visibility=visibility,
            thread_ref=thread_ref,
        )
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        if max_chars < _MCP_EXPANSION_MIN_CHARS:
            return _json_text(_bounded_expansion({}, max_chars))
        max_chars = min(_MCP_EXPANSION_MAX_CHARS, max_chars)
        if (
            type(content_offset) is not int
            or content_offset < 0
            or (content_offset and not content_revision)
        ):
            return _json_text(_bounded_expansion(
                {}, max_chars,
                content_offset=content_offset,
                content_revision=content_revision,
            ))
        client = PalliumMcpClient(ctx)
        result = await client.get_source_context(
            source_item_id,
            before=before,
            after=after,
            max_chars=max_chars,
            include_supported_memories=include_supported_memories,
            parent_lookup_id=parent_lookup_id,
            actor_ref=actor_ref,
            defer_delivery=True,
        )
        bounded = _bounded_expansion(
            result,
            max_chars,
            content_offset=content_offset,
            content_revision=content_revision,
        )
        attempt_id = result.get("delivery_attempt_id")
        if "error" not in bounded and attempt_id:
            receipt = await client.finalize_historical_delivery(
                attempt_id,
                items=[
                    {
                        "source_item_id": item["source_item_id"],
                        "role": "anchor" if item.get("is_anchor") else "neighbor",
                    }
                    for item in bounded.get("items", [])
                ],
            )
            if receipt.get("error"):
                return _json_text(receipt)
        return _json_text(bounded)
    @register_tool
    async def pallium_flag_memory(
        memory_object_id: str,
        reason: str,
        source_ref: str | None = None,
        immediate: bool = False,
    ) -> str:
        """Flag a Pallium memory as bad. Use when an injected memory is incorrect, outdated, a meaningless fragment, or contradicts known facts. Pass the memory_object_id from the [ref: ...] annotation on the memory block. After enough independent flags, the memory is suppressed and stops being injected."""
        ctx = resolve_context()
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        resolved_source_ref = source_ref or ctx.actor_ref or "local"
        client = PalliumMcpClient(ctx)
        result = await client.flag_memory(
            memory_object_id=memory_object_id,
            reason=reason,
            source_ref=resolved_source_ref,
            immediate=immediate,
        )
        return json.dumps(result, indent=2, default=str)

    @register_tool
    async def pallium_rate_memory(
        memory_object_id: str,
        rating: Literal["relevant", "not_relevant"],
        query_context: str,
        reason: str | None = None,
        thread_ref: str | None = None,
        container_ref: str | None = None,
        query_audit_log_id: str | None = None,
    ) -> str:
        """Rate an injected Pallium memory as relevant or not_relevant. Call proactively when a memory injected into this session is clearly off-topic for the current user message. rating must be 'relevant' or 'not_relevant'. reason should name the mismatch (1-2 sentences). query_context is the user message text that triggered the injection (required). query_audit_log_id links to the audit log entry for this injection if available."""
        ctx = resolve_context()
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        rater_ref = ctx.actor_ref or "local"
        resolved_thread_ref = thread_ref or ctx.thread_ref
        resolved_container_ref = container_ref or ctx.container_ref
        client = PalliumMcpClient(ctx)
        result = await client.rate_memory(
            memory_object_id=memory_object_id,
            rating=rating,
            reason=reason,
            query_context=query_context,
            query_audit_log_id=query_audit_log_id,
            rater_ref=rater_ref,
            thread_ref=resolved_thread_ref,
            container_ref=resolved_container_ref,
        )
        return json.dumps(result, indent=2, default=str)

    @register_tool
    async def pallium_status() -> str:
        """Check Pallium system health and stats. Shows ingestion metrics (pending queue, source items, memory objects, storage) and injection/query stats (total queries, injection rate, skip reasons, flags). Use to diagnose whether memory is being stored and returned correctly."""
        ctx = resolve_context()
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        client = PalliumMcpClient(ctx)
        result = await client.get_status()
        return json.dumps(result, indent=2, default=str)

    async def pallium_relay_address(
        container_ref: str | None = None,
        request_ctx: object | None = None,
    ) -> str:
        """Return this session's canonical Relay address. Identity comes from the integration, not model arguments. The result contains exact_selector (relay-session-...), relay_name_state (named or unnamed), and optional relay_name / alias_selector (@name)."""
        ctx, scope_error = resolve_relay_context(container_ref=container_ref)
        if scope_error:
            return scope_error
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        runtime, session_ref, identity_error = current_relay_identity(ctx, request_ctx)
        if identity_error:
            return identity_error
        result = await PalliumMcpClient(ctx).relay_recipients(
            runtime=runtime,
            session_ref=session_ref,
            include_inactive=True,
            current_session=True,
        )
        if isinstance(result, dict) and "error" in result:
            return _relay_error_text(result)
        if not isinstance(result, list) or len(result) != 1 or not isinstance(result[0], dict):
            error = (
                "current Relay endpoint is not registered"
                if isinstance(result, list) and not result
                else "current Relay identity did not resolve to one endpoint"
            )
            return _relay_error_text({"error": error})
        row = result[0]
        endpoint_id = row.get("endpoint_id")
        alias = row.get("alias")
        try:
            _, endpoint_kind, canonical_endpoint = parse_selector(endpoint_id)
            alias_selector = None
            if alias is not None:
                _, alias_kind, canonical_alias = parse_selector(f"@{alias}")
                if alias_kind != "alias" or canonical_alias != alias:
                    raise ValueError("invalid alias")
                alias_selector = f"@{alias}"
        except (TypeError, ValueError):
            return _relay_error_text({"error": "invalid current Relay endpoint response"})
        if (
            endpoint_kind != "endpoint"
            or canonical_endpoint != endpoint_id
            or row.get("runtime") != runtime
            or row.get("session_ref") != session_ref
        ):
            return _relay_error_text({"error": "invalid current Relay endpoint response"})
        response = {
            "runtime": runtime,
            "session_ref": session_ref,
            "exact_selector": endpoint_id,
            "relay_name_state": "named" if alias_selector is not None else "unnamed",
        }
        if alias_selector is not None:
            response["relay_name"] = alias
            response["alias_selector"] = alias_selector
        return _json_text(response)

    pallium_relay_address.__annotations__["request_ctx"] = Context | None
    register_tool(relay_tool(pallium_relay_address))

    @register_tool
    @relay_tool
    async def pallium_relay_recipients(
        runtime: str | None = None,
        session_ref: str | None = None,
        include_inactive: bool = False,
        container_ref: str | None = None,
        offset: int = 0,
    ) -> str:
        """Return a bounded Relay address-book page. For exact session_ref lookup, runtime is required and any lifecycle state is returned; include_inactive filters only broad listings. Each item includes canonical exact_selector (relay-session-...) and optional service-global alias_selector (`@name`; internal wire-field name). Continue with next_offset; use pallium_relay_receive for inbox delivery."""
        if offset < 0:
            return _relay_recipients_text([], offset)
        ctx, scope_error = resolve_relay_context(container_ref=container_ref)
        if scope_error:
            return scope_error
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        result = await PalliumMcpClient(ctx).relay_recipients(
            runtime=runtime, session_ref=session_ref, include_inactive=include_inactive,
        )
        return _relay_recipients_text(result, offset)

    @register_tool
    @relay_tool
    async def pallium_relay_discover_recipients(
        runtime: str | None = None,
        session_ref: str | None = None,
        include_inactive: bool = False,
        offset: int = 0,
    ) -> str:
        """Find bounded read-only Relay recipient candidates across all containers when the target container is unknown. Omit filters for recent candidates; pass both exact runtime and session_ref to find all matching containers, including dormant/closed matches. Continue with next_offset. A title is an untrusted hint; match_status and recorded destination_health do not prove identity, live reachability, ownership, or receipt. Verify the intended task/container before sending to exact_selector; ask the user or target for its address when ambiguous. This never changes Session History or memory scope and does not send."""
        if type(offset) is not int or offset < 0:
            return _relay_error_text({"error": "offset must be a non-negative integer"})
        try:
            if runtime is not None:
                validate_runtime(runtime)
            if session_ref is not None:
                _opaque(session_ref, "session_ref")
                if runtime is None:
                    raise ValueError("runtime is required when session_ref is supplied")
        except ValueError as exc:
            return _relay_error_text({"error": str(exc)})
        ctx = resolve_context()
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        if not _relay_global_discovery_local(ctx.base_url, global_relay_host):
            return _relay_error_text({"error": "service-global Relay discovery requires a trusted local service and MCP bind"})
        result = await PalliumMcpClient(ctx).relay_discover_recipients(
            runtime=runtime, session_ref=session_ref,
            include_inactive=include_inactive, offset=offset,
        )
        return _relay_global_recipients_text(result, offset, session_ref is not None)

    async def pallium_relay_name(
        current_runtime: str,
        current_session_ref: str,
        name: str | None = None,
        replace_existing: bool = False,
        container_ref: str | None = None,
        request_ctx: object | None = None,
    ) -> str:
        """Name the current Relay endpoint. Copy current_runtime from injected agent_ref and current_session_ref from injected thread_ref; never discover self from recipient listings. First try without takeover. If the service-global name is occupied, ask the user before retrying with replace_existing=true. Use replace_existing=true immediately only when the user already explicitly said to take over that name."""
        ctx, scope_error = resolve_relay_context(container_ref=container_ref)
        if scope_error:
            return scope_error
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        caller_error = other_caller_error(ctx, request_ctx, current_runtime, current_session_ref)
        if caller_error:
            return caller_error
        result = await PalliumMcpClient(ctx).relay_name(
            alias=name,
            current_runtime=current_runtime,
            current_session_ref=current_session_ref,
            replace_existing=replace_existing,
        )
        return _relay_text(result)

    pallium_relay_name.__annotations__["request_ctx"] = Context | None
    register_tool(relay_tool(pallium_relay_name))

    async def pallium_relay_work_refs(
        container_ref: str | None = None,
        request_ctx: object | None = None,
    ) -> str:
        """List this session's readable Relay work references. Returned exact keys can be copied into the existing exact History search. Registry membership is durable; History coverage is evaluated per turn."""
        ctx, scope_error = resolve_relay_context(container_ref=container_ref)
        if scope_error:
            return scope_error
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        runtime, session_ref, identity_error = current_relay_identity(ctx, request_ctx)
        if identity_error:
            return identity_error
        result = await PalliumMcpClient(ctx).relay_work_refs(
            current_runtime=runtime,
            current_session_ref=session_ref,
        )
        if isinstance(result, dict) and "error" in result:
            return _relay_error_text(result, _MCP_RELAY_WORK_REFS_MAX_CHARS)
        if not isinstance(result, dict):
            return _relay_error_text({"error": "invalid relay work-reference response"}, _MCP_RELAY_WORK_REFS_MAX_CHARS)
        rendered = _json_text(result)
        return rendered if len(rendered) <= _MCP_RELAY_WORK_REFS_MAX_CHARS else _relay_error_text(
            {"error": "relay work-reference response exceeds the response budget"},
            _MCP_RELAY_WORK_REFS_MAX_CHARS,
        )

    pallium_relay_work_refs.__annotations__["request_ctx"] = Context | None
    register_tool(relay_tool(pallium_relay_work_refs))

    async def pallium_relay_attach_work_ref(
        scope_ref: str,
        local_ref: str,
        container_ref: str | None = None,
        request_ctx: object | None = None,
    ) -> str:
        """Attach one readable explicit work reference to this exact Relay session. The response includes the canonical exact key and guidance for the existing exact History search."""
        ctx, scope_error = resolve_relay_context(container_ref=container_ref)
        if scope_error:
            return scope_error
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        runtime, session_ref, identity_error = current_relay_identity(ctx, request_ctx)
        if identity_error:
            return identity_error
        result = await PalliumMcpClient(ctx).relay_attach_work_ref(
            current_runtime=runtime,
            current_session_ref=session_ref,
            scope_ref=scope_ref,
            local_ref=local_ref,
        )
        if isinstance(result, dict) and "error" in result:
            return _relay_error_text(result, _MCP_RELAY_WORK_REFS_MAX_CHARS)
        if not isinstance(result, dict):
            return _relay_error_text({"error": "invalid relay work-reference response"}, _MCP_RELAY_WORK_REFS_MAX_CHARS)
        rendered = _json_text(result)
        return rendered if len(rendered) <= _MCP_RELAY_WORK_REFS_MAX_CHARS else _relay_error_text(
            {"error": "relay work-reference response exceeds the response budget"},
            _MCP_RELAY_WORK_REFS_MAX_CHARS,
        )

    pallium_relay_attach_work_ref.__annotations__["request_ctx"] = Context | None
    register_tool(relay_tool(pallium_relay_attach_work_ref))

    async def pallium_relay_detach_work_ref(
        scope_ref: str,
        local_ref: str,
        container_ref: str | None = None,
        request_ctx: object | None = None,
    ) -> str:
        """Detach only this session's explicit origin for one readable work reference. A structural origin may remain and is reported."""
        ctx, scope_error = resolve_relay_context(container_ref=container_ref)
        if scope_error:
            return scope_error
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        runtime, session_ref, identity_error = current_relay_identity(ctx, request_ctx)
        if identity_error:
            return identity_error
        result = await PalliumMcpClient(ctx).relay_detach_work_ref(
            current_runtime=runtime,
            current_session_ref=session_ref,
            scope_ref=scope_ref,
            local_ref=local_ref,
        )
        if isinstance(result, dict) and "error" in result:
            return _relay_error_text(result, _MCP_RELAY_WORK_REFS_MAX_CHARS)
        if not isinstance(result, dict):
            return _relay_error_text({"error": "invalid relay work-reference response"}, _MCP_RELAY_WORK_REFS_MAX_CHARS)
        rendered = _json_text(result)
        return rendered if len(rendered) <= _MCP_RELAY_WORK_REFS_MAX_CHARS else _relay_error_text(
            {"error": "relay work-reference response exceeds the response budget"},
            _MCP_RELAY_WORK_REFS_MAX_CHARS,
        )

    pallium_relay_detach_work_ref.__annotations__["request_ctx"] = Context | None
    register_tool(relay_tool(pallium_relay_detach_work_ref))

    @register_tool
    @relay_tool
    async def pallium_relay_participants(
        scope_ref: str,
        local_ref: str,
        include_closed: bool = False,
        container_ref: str | None = None,
        offset: int = 0,
    ) -> str:
        """Find a bounded service-global page of Relay sessions with one exact readable work reference. Dormant sessions are included; closed sessions require include_closed=true. Continue with next_offset when present."""
        if offset < 0:
            return _relay_error_text({"error": "offset must be non-negative"})
        try:
            readable_work_ref(scope_ref, local_ref)
        except ValueError:
            return _relay_error_text({"error": "invalid readable work reference"})
        ctx, scope_error = resolve_relay_context(container_ref=container_ref)
        if scope_error:
            return scope_error
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        result = await PalliumMcpClient(ctx).relay_work_ref_participants(
            scope_ref=scope_ref,
            local_ref=local_ref,
            include_closed=include_closed,
            offset=offset,
            limit=5,
        )
        if not isinstance(result, dict) or not isinstance(result.get("participants"), list):
            if isinstance(result, dict) and "error" in result:
                return _relay_error_text(result, _MCP_RELAY_WORK_REFS_MAX_CHARS)
            rendered = _json_text(result)
            return rendered if len(rendered) <= _MCP_RELAY_WORK_REFS_MAX_CHARS else _relay_error_text(
                {"error": "relay participant response exceeds the response budget"},
                _MCP_RELAY_WORK_REFS_MAX_CHARS,
            )
        result = dict(result)
        participants = list(result["participants"])
        fetched_count = len(participants)
        while participants:
            result["participants"] = participants
            result["next_offset"] = (
                offset + len(participants)
                if len(participants) < fetched_count or fetched_count == 5
                else None
            )
            rendered = _json_text(result)
            if len(rendered) <= _MCP_RELAY_WORK_REFS_MAX_CHARS:
                return rendered
            participants.pop()
        result["participants"] = []
        result["next_offset"] = None
        rendered = _json_text(result)
        return rendered if len(rendered) <= _MCP_RELAY_WORK_REFS_MAX_CHARS else _relay_error_text(
            {"error": "relay participant response exceeds the response budget"},
            _MCP_RELAY_WORK_REFS_MAX_CHARS,
        )
    async def pallium_relay_send(
        message: str,
        recipient: str,
        sender_runtime: str,
        sender_session_ref: str,
        expires_in_seconds: int | None = Field(default_factory=lambda: _RELAY_EXPIRY_OMITTED, ge=60, le=604800),
        container_ref: str | None = None,
        message_id: str | None = Field(default=None, min_length=1, max_length=128),
        request_ctx: object | None = None,
    ) -> str:
        """Send new text of at most 16,000 Unicode code points to one canonical endpoint ID (relay-session-...) or service-global name (@review). For a role recipient, use its current @name; before reusing an exact endpoint, rediscover and verify its session/container. Returned delivery identity is the admission snapshot. A successful send means the message was saved, not that the recipient started. `busy_queue` is a capability, not observed recipient busyness; a pending delivery is unconfirmed. If you need a response now, open the recipient task; let any current work finish, and start an ordinary turn if needed. Supply a unique message_id (1–128 characters) before sending to safely retry identical arguments with that same ID after an uncertain response. Omitted or null message_id creates a new identity on each call. Do not resend with a new identity just because delivery is pending. Bare runtimes are rejected and broadcast is not supported. Copy sender_runtime from injected agent_ref and sender_session_ref from injected thread_ref. Use pallium_relay_reply for one reply to a received delivery. New omitted expiry is 7 days; explicit expires_in_seconds=null requests durable delivery. Finite expiry is 60–604800 seconds. Omitted expiry on an existing-ID retry preserves its recorded expiry."""
        ctx, scope_error = resolve_relay_context(container_ref=container_ref)
        if scope_error:
            return scope_error
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        caller_error = other_caller_error(ctx, request_ctx, sender_runtime, sender_session_ref)
        if caller_error:
            return caller_error
        result = await PalliumMcpClient(ctx).relay_send(
            message=message,
            recipient=recipient,
            sender_runtime=sender_runtime,
            sender_session_ref=sender_session_ref,
            expires_in_seconds=expires_in_seconds,
            message_id=message_id,
        )
        return _relay_text(result)

    pallium_relay_send.__annotations__["request_ctx"] = Context | None
    register_tool(relay_tool(pallium_relay_send))

    @register_tool
    @relay_tool
    async def pallium_relay_reply(
        delivery_id: str,
        message: str,
        receipt: str | None = None,
        expires_in_seconds: int | None = Field(default_factory=lambda: _RELAY_EXPIRY_OMITTED, ge=60, le=604800),
        container_ref: str | None = None,
    ) -> str:
        """Reply once to a received Relay delivery with at most 16,000 Unicode code points. A delivery permits one idempotent reply. For MCP receive, reply with its receipt or ACK before either the source message expiry or 60-second claim lease ends; after ACK, reply later with the same receipt. If this MCP configuration lacks Relay scope, copy container_ref from injected scope. When replying via pallium_relay_receive, also pass the receipt — this atomically ACKs and replies in one step. Hook-injected delivery replies need no receipt. New omitted expiry is 7 days; explicit expires_in_seconds=null requests durable delivery. Finite expiry is 60–604800 seconds. Omitted expiry on an existing reply preserves its recorded expiry."""
        ctx, scope_error = resolve_relay_context(container_ref=container_ref)
        if scope_error:
            return scope_error
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        result = await PalliumMcpClient(ctx).relay_reply(
            delivery_id=delivery_id,
            receipt=receipt,
            message=message,
            expires_in_seconds=expires_in_seconds,
        )
        return _relay_text(result)
    @register_tool
    @relay_tool
    async def pallium_relay_status(
        message_id: str,
        offset: int = 0,
        container_ref: str | None = None,
    ) -> str:
        """Read a bounded Relay body page and compact delivery status. Continue with next_offset until null."""
        if offset < 0:
            return _relay_error_text({"error": "offset must be non-negative"})
        ctx, scope_error = resolve_relay_context(container_ref=container_ref)
        if scope_error:
            return scope_error
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        result = await PalliumMcpClient(ctx).relay_status(
            message_id, offset=offset, page_size=_MCP_RELAY_MAX_CHARS,
        )
        return _relay_status_text(result, offset)

    @register_tool
    @relay_tool
    async def pallium_relay_trace(
        message_id: str,
        cursor: str | None = None,
        container_ref: str | None = None,
    ) -> str:
        """Explain one Relay delivery with bounded best-effort activation evidence. message_id accepts an existing message ID or its exact delivery ID (relay-delivery- plus 32 lowercase hex characters). Pass next_cursor to continue; absence or an uncertain outcome is not a reason to resend."""
        parsed = _relay_trace_cursor(cursor)
        if parsed is None:
            return _relay_error_text(
                {"error": "cursor must be the exact next_cursor from a prior trace page"}
            )
        after_sequence, as_of_sequence = parsed
        unscoped = container_ref is None and os.environ.get("PALLIUM_CONTAINER_REF") is None
        if unscoped:
            ctx = resolve_context()
        else:
            ctx, scope_error = resolve_relay_context(container_ref=container_ref)
            if scope_error:
                return scope_error
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        if unscoped and not _relay_global_discovery_local(ctx.base_url, global_relay_host):
            return _relay_error_text(
                {"error": "service-global Relay trace requires a trusted local service and MCP bind"}
            )
        result = await PalliumMcpClient(ctx).relay_trace(
            message_id,
            after_sequence=after_sequence,
            as_of_sequence=as_of_sequence,
            limit=50,
        )
        return _relay_trace_text(result, after_sequence)

    async def pallium_relay_receive(
        max_chars: int = 0,
        container_ref: str | None = None,
        request_ctx: object | None = None,
    ) -> str:
        """Claim one bounded Relay delivery for this runtime session. The claim lasts 60 seconds. After paging, reply or ACK before either the source message expiry or claim lease ends; after ACK, reply later with the same receipt. max_chars=0 uses 2,000; larger values clamp to 2,000. Continue truncated bodies with pallium_relay_status(message_id, next_offset). If this MCP configuration lacks Relay scope, copy container_ref from injected scope. Call pallium_relay_ack(delivery_id, receipt), or pallium_relay_reply to reply and ACK atomically."""
        if max_chars < 0 or 0 < max_chars < _MCP_RELAY_MIN_CHARS:
            return _json_text({
                "error": f"max_chars must be 0 or at least {_MCP_RELAY_MIN_CHARS}",
                "min_max_chars": _MCP_RELAY_MIN_CHARS,
            })
        effective_max_chars = _MCP_RELAY_MAX_CHARS if max_chars == 0 else min(max_chars, _MCP_RELAY_MAX_CHARS)
        ctx, scope_error = resolve_relay_context(container_ref=container_ref)
        if scope_error:
            return (
                f"{scope_error} Relay receive needs its trusted scope from the integration; "
                "copy injected container_ref, never a session identity."
            )
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        runtime, session_ref, identity_error = current_relay_identity(ctx, request_ctx)
        if identity_error:
            return identity_error
        result = await PalliumMcpClient(ctx).relay_receive(
            runtime=runtime, session_ref=session_ref, max_response_chars=effective_max_chars,
        )
        if not isinstance(result, dict):
            return _relay_error_text({"error": "invalid relay receive response"})
        if "error" in result:
            return _relay_error_text(result, effective_max_chars)
        deliveries = result.get("deliveries")
        if not isinstance(deliveries, list):
            return _relay_error_text({"error": "invalid relay receive response"})
        result.pop("session", None)  # storage sizes this larger superset; MCP does not expose session metadata
        for index, delivery in enumerate(deliveries):
            if not isinstance(delivery, dict):
                return _relay_error_text({"error": "invalid relay receive response"})
            delivery = {key: value for key, value in delivery.items() if key != "claim_token"}
            attempts = delivery.get("attempts")
            attempt = (
                int(attempts)
                if type(attempts) in (int, float) and 1 <= attempts <= 2**53 - 1 and int(attempts) == attempts
                else None
            )
            delivery.update(
                claim_attempt=attempt,
                possible_redelivery=None if attempt is None else attempt > 1,
                redelivery_guidance=(
                    "Check exact delivery_id in context/artifacts. "
                    "Skip completed actions; if unknown, inspect target state before irreversible retry. "
                    "Attempts do not prove emission/actions. ACK: receipt, not completion"
                ),
            )
            deliveries[index] = _fit_mcp_activation(
                delivery,
                lambda fitted, index=index: {
                    **result,
                    "deliveries": [*deliveries[:index], fitted, *deliveries[index + 1:]],
                },
                effective_max_chars,
            )

        rendered = _json_text(result)
        if len(rendered) > effective_max_chars and len(deliveries) == 1:
            delivery = deliveries[0]
            payload = delivery.get("payload")
            payload_offset = delivery.get("payload_offset")
            payload_total = delivery.get("payload_total_chars")
            if (
                isinstance(payload, str)
                and type(payload_offset) is int
                and type(payload_total) is int
                and payload_total >= payload_offset + len(payload)
            ):
                def candidate(chars: int) -> dict[str, object]:
                    compact = dict(delivery)
                    compact["payload"] = payload[:chars]
                    continued = payload_offset + chars < payload_total
                    compact["content_truncated"] = payload_offset != 0 or continued
                    compact["next_offset"] = payload_offset + chars if continued else None
                    return compact

                low, high = 0, len(payload)
                while low < high:
                    middle = (low + high + 1) // 2
                    if len(_json_text({**result, "deliveries": [candidate(middle)]})) <= effective_max_chars:
                        low = middle
                    else:
                        high = middle - 1
                deliveries[0] = candidate(low)
                rendered = _json_text(result)
        if len(rendered) > effective_max_chars:
            return _relay_error_text({"error": "relay receive response exceeds the response budget"}, effective_max_chars)
        return rendered

    pallium_relay_receive.__annotations__["request_ctx"] = Context | None
    register_tool(relay_tool(pallium_relay_receive))

    @register_tool
    @relay_tool
    async def pallium_relay_ack(
        delivery_id: str,
        receipt: str,
        container_ref: str | None = None,
    ) -> str:
        """Acknowledge a Relay delivery after receiving its payload. ACK before either the source message expiry or 60-second claim ends and before long work; a later reply may reuse the receipt. If this MCP configuration lacks Relay scope, copy container_ref from injected scope. Pass the receipt from pallium_relay_receive; use pallium_relay_reply when replying atomically. If the result says already_delivered=true, this is a duplicate: do not act on it again."""
        ctx, scope_error = resolve_relay_context(container_ref=container_ref)
        if scope_error:
            return scope_error
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        result = await PalliumMcpClient(ctx).relay_mcp_ack(delivery_id=delivery_id, receipt=receipt)
        return _relay_text(result)

    # ── W3 explicit memory-write tools ─────────────────────────────
    # See docs/specs/2026-07-01-milestone-shaped-memory-contract.md §W3.
    # These tools let the agent deliberately shape memory — remember a
    # fact worth keeping, correct a wrong memory, supersede an obsolete
    # one, forget an irrelevant one, record a procedure outcome. Writes
    # are tagged origin='agent_explicit' for audit.
    #
    # Invariant 1 (retrieval is not use): none of these tools update
    # retrieval ranking or accessibility state. Confidence is audit-only.

    @register_tool
    async def pallium_remember(
        text: str,
        type: str,
        confidence: float | None = None,
        evidence: list[str] | None = None,
        container_ref: str | None = None,
        thread_ref: str | None = None,
        actor_ref: str | None = None,
        agent_ref: str | None = None,
        visibility: str | None = None,
    ) -> str:
        """Explicitly store a durable fact in Pallium memory.

        Use when a fact is worth keeping across sessions and automatic
        extraction may not capture it reliably — for example, an
        architectural decision the user just made, a repository constraint
        the current session discovered, or an operational fact worth
        remembering. `type` must be one of: decision, investigation_outcome,
        constraint_memory, operational_fact, note. `text` is the fact in
        the agent's own words (max ~10k chars). `confidence` is audit-only
        (never boosts retrieval ranking). `evidence` is an optional list of
        source refs (max 5)."""
        ctx = resolve_context(
            container_ref=container_ref,
            thread_ref=thread_ref,
            actor_ref=actor_ref,
            agent_ref=agent_ref,
            visibility=visibility,
        )
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        client = PalliumMcpClient(ctx)
        result = await client.remember_memory(
            text=text,
            type=type,
            confidence=confidence,
            evidence=evidence,
        )
        return json.dumps(result, indent=2, default=str)

    @register_tool
    async def pallium_correct(
        memory_object_id: str,
        corrected_text: str,
        reason: str,
    ) -> str:
        """Fix a memory in place — the extraction was incomplete or mislabeled.

        Use when the memory is partially wrong. For fully obsolete
        memories, use pallium_supersede instead. Returns 409 if the memory
        is not currently active — in that case, walk the supersession chain
        via pallium_expand and correct the head. `reason` should include a
        short note about the prior evidence (max 500 chars)."""
        ctx = resolve_context()
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        client = PalliumMcpClient(ctx)
        result = await client.correct_memory(
            memory_object_id,
            corrected_text=corrected_text,
            reason=reason,
        )
        return json.dumps(result, indent=2, default=str)

    @register_tool
    async def pallium_supersede(
        new_text: str,
        supersedes_id: str,
        reason: str | None = None,
        type: str | None = None,
        container_ref: str | None = None,
        thread_ref: str | None = None,
        actor_ref: str | None = None,
        agent_ref: str | None = None,
        visibility: str | None = None,
    ) -> str:
        """Replace an obsolete memory with a new one. Both persist.

        Use when a memory is fully obsolete and a new memory replaces it
        end-to-end (e.g., "Actually, use approach Y instead of X"). The
        old memory is marked lifecycle='superseded' and gets a pointer to
        the new one. Retrieval hides superseded rows by default;
        retrospective queries can still see them. Returns 409 if the old
        memory is already superseded (first writer wins)."""
        ctx = resolve_context(
            container_ref=container_ref,
            thread_ref=thread_ref,
            actor_ref=actor_ref,
            agent_ref=agent_ref,
            visibility=visibility,
        )
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        client = PalliumMcpClient(ctx)
        result = await client.supersede_memory(
            new_text=new_text,
            supersedes_id=supersedes_id,
            reason=reason,
            type=type,
        )
        return json.dumps(result, indent=2, default=str)

    @register_tool
    async def pallium_forget(
        memory_object_id: str,
        reason: str,
    ) -> str:
        """Soft-delete a memory. Hidden from retrieval; audit trail preserved.

        Use when a memory is irrelevant, misleading, or should not be
        surfaced again. The row stays in the database (audit / retrospective
        queries can still see it), but default retrieval excludes it.
        Idempotent — forgetting an already-forgotten memory returns
        forgotten=false. `reason` is required (max 500 chars). Distinct
        from pallium_flag_memory: forget is agent-decisive and immediate,
        flag is a votes-based suppression signal."""
        ctx = resolve_context()
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        client = PalliumMcpClient(ctx)
        result = await client.forget_memory(memory_object_id, reason=reason)
        return json.dumps(result, indent=2, default=str)

    @register_tool
    async def pallium_forget_source(
        reason: str,
        source_item_id: str | None = None,
        thread_ref: str | None = None,
    ) -> str:
        """Forget raw source turns (prior conversation/agent turns). Soft + auditable.

        Use when a user asks to forget specific raw history so it no longer
        surfaces in search results or source-context expansion. This acts on
        raw SOURCE TURNS — distinct from pallium_forget, which soft-deletes
        derived MEMORY objects. Neither affects the other.

        Provide `source_item_id` to forget one turn, or omit it and pass
        `thread_ref` to forget the current container's turns in that thread
        (point-in-time: turns added later are not affected). The row is kept
        for audit (who/when/why); it is not hard-deleted. Idempotent per turn.
        `reason` is required (max 500 chars)."""
        ctx = resolve_context()
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        client = PalliumMcpClient(ctx)
        result = await client.forget_source(
            source_item_id=source_item_id,
            thread_ref=thread_ref,
            reason=reason,
        )
        return json.dumps(result, indent=2, default=str)

    @register_tool
    async def pallium_record_outcome(
        procedure_id: str,
        outcome: Literal["success", "failure", "inconclusive"],
        evidence: list[str] | None = None,
        note: str | None = None,
        container_ref: str | None = None,
        thread_ref: str | None = None,
        actor_ref: str | None = None,
        agent_ref: str | None = None,
        visibility: str | None = None,
    ) -> str:
        """Record the outcome of following an operational procedure.

        Use after attempting to apply an operational_fact memory (e.g., a
        test command, a wrapper script, a repository setup step) so
        Pallium can track which procedures actually work. `outcome` must be
        one of: success, failure, inconclusive. This is stored as an
        agent_explicit note linked to the procedure; W4 operational-fact
        memory will consume these outcomes for its success/failure
        counters. Ranking is NOT updated from these outcomes until W4
        integration testing verifies the contract."""
        ctx = resolve_context(container_ref=container_ref, thread_ref=thread_ref, actor_ref=actor_ref, agent_ref=agent_ref, visibility=visibility)
        if not ctx.is_configured:
            return NOT_CONFIGURED_MSG
        client = PalliumMcpClient(ctx)
        result = await client.record_outcome(
            procedure_id=procedure_id,
            outcome=outcome,
            evidence=evidence,
            note=note,
        )
        return json.dumps(result, indent=2, default=str)

    return server


def main() -> None:
    """Run the Pallium MCP server.

    Transport and bind address are configured via environment:
      PALLIUM_MCP_TRANSPORT: "stdio" or "streamable-http" (default: streamable-http)
      FASTMCP_HOST: bind host (default: 127.0.0.1)
      FASTMCP_PORT: bind port (default: 8001)
    """
    transport_val = os.environ.get("PALLIUM_MCP_TRANSPORT", "streamable-http")
    if transport_val not in ("stdio", "sse", "streamable-http"):
        raise ValueError(f"Invalid MCP transport: {transport_val}")
    transport: Literal["stdio", "sse", "streamable-http"] = transport_val  # type: ignore[assignment]
    host = os.environ.get("FASTMCP_HOST", "127.0.0.1")
    port = int(os.environ.get("FASTMCP_PORT", "8001"))
    options = {"lifespan": _codex_bridge_lifespan} if _codex_bridge_enabled(transport) else {}
    if _codex_shadow_enabled(transport):
        options = {"lifespan": _codex_shadow_lifespan, "codex_shadow": True}
    if _codex_inventory_enabled(transport):
        options = {"lifespan": _codex_inventory_lifespan, "codex_inventory": True}
    retained = _codex_retained_enabled(transport)
    if transport == "stdio" and os.environ.get("PALLIUM_AGENT_REF") == "codex":
        _bridge_diagnostic("retained-enabled" if retained else "retained-disabled")
        if not retained:
            _bridge_diagnostic("retained-no-host-pipe" if not os.environ.get("CODEX_APP_TOOLS_PIPE_PATH") else "retained-platform-disabled")
    if retained:
        options = {"lifespan": _codex_retained_lifespan, "codex_retained": True}
    server = create_server(host=host, port=port, **options)
    server.run(transport=transport)


if __name__ == "__main__":
    main()
