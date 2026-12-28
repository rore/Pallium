from __future__ import annotations

import hashlib
import re
import threading
import unicodedata
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from core.container_ref import validate_explicit_container_ref
from core.work_ref import readable_work_ref, validate_work_ref_key
from redaction import redact_sensitive


RELAY_RUNTIMES = frozenset({"claude-code", "codex", "opencode", "hermes"})
RELAY_MESSAGE_MAX_CHARS = 16000
RELAY_MESSAGE_PAGE_DEFAULT_CHARS = 2000
RELAY_TURN_MAX_CHARS = 2400
RELAY_TURN_MAX_MESSAGES = 3
RELAY_MAX_STRUCTURAL_WORK_REFS = 2

RELAY_DEFAULT_EXPIRY_SECONDS = 7 * 24 * 60 * 60
# Null requests durability; omission retains an existing ID's original expiry.
_RELAY_EXPIRY_OMITTED = object()
RELAY_MIN_EXPIRY_SECONDS = 60
RELAY_MAX_EXPIRY_SECONDS = 7 * 24 * 60 * 60
RELAY_RECENT_SECONDS = 24 * 60 * 60
RELAY_CLAIM_LEASE_SECONDS = 60
RELAY_TRACE_MAX_SEQUENCE = 2**63 - 1
RELAY_TRACE_MAX_ROWS = 100_000
_REDACTED_OVERFLOW = "[REDACTED: payload omitted because sanitization exceeded the Relay limit]"

_ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_ENDPOINT_ID_RE = re.compile(r"^relay-session-[0-9a-f]{32}$")


class RelayError(Exception):
    pass


class RelayNotFoundError(RelayError):
    pass


class RelayConflictError(RelayError):
    pass


class OpenCodeWakeCustodyError(RelayConflictError):
    def __init__(self, native_input_id: str):
        super().__init__("OpenCode wake custody is unresolved")
        self.native_input_id = native_input_id


class RelayUnavailableError(RelayError):
    pass


def _opaque(value: str | None, field: str, *, maximum: int = 255) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{field} is required, non-blank, and must not have surrounding whitespace")
    if len(value) > maximum:
        raise ValueError(f"{field} exceeds {maximum} characters")
    if any(unicodedata.category(char) in {"Cc", "Zl", "Zp"} for char in value):
        raise ValueError(f"{field} contains control characters")
    return value


def validate_runtime(value: str) -> str:
    runtime = _opaque(value, "runtime", maximum=32)
    if runtime not in RELAY_RUNTIMES:
        raise ValueError(f"unknown runtime: {runtime}")
    return runtime


def validate_alias(value: str) -> str:
    alias = _opaque(value, "alias", maximum=32).lower()
    if not _ALIAS_RE.fullmatch(alias):
        raise ValueError("alias must match [a-z0-9][a-z0-9_-]{0,31}")
    return alias


def validate_payload(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("payload is required and must be non-blank")
    if len(value) > RELAY_MESSAGE_MAX_CHARS:
        raise ValueError(f"payload exceeds {RELAY_MESSAGE_MAX_CHARS} Unicode code points")
    if any(
        (unicodedata.category(char) == "Cc" and char not in "\n\r\t")
        or unicodedata.category(char) in {"Zl", "Zp"}
        for char in value
    ):
        raise ValueError("payload contains unsafe control characters")
    return value


def _stored_payload(value: str) -> tuple[str, str]:
    raw = validate_payload(value)
    stored = redact_sensitive(raw)
    if len(stored) > RELAY_MESSAGE_MAX_CHARS:
        stored = _REDACTED_OVERFLOW
    return raw, stored


def parse_selector(value: str) -> tuple[str | None, str, str]:
    selector = _opaque(value, "recipient", maximum=320)
    if _ENDPOINT_ID_RE.fullmatch(selector):
        return None, "endpoint", selector
    if selector.startswith("@"):
        return None, "alias", validate_alias(selector[1:])
    runtime, separator, target = selector.partition(":")
    validate_runtime(runtime)
    if not separator:
        raise ValueError("recipient must name one exact endpoint or alias; broadcast is not supported")
    if not target:
        raise ValueError("recipient session or alias is required after ':'")
    if target.startswith("@"):
        return runtime, "alias", validate_alias(target[1:])
    return runtime, "session", _opaque(target, "recipient session_ref")


def _namespace(value: str | None) -> dict[str, str]:
    """The caller's host profile as a storage argument. Without it, only unbound rows are visible."""
    if value is None:
        return {}
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("session_namespace must be the hash of the host profile")
    return {"session_namespace": value}


class RelayService:
    """Validated Relay boundary over the optional SQLite relay capability."""

    def codex_trial_native_suppressed(self, endpoint_id: str) -> bool:
        return self._store.relay_codex_trial_native_suppressed(
            self._codex_trial_endpoint(endpoint_id)
        )

    def enroll_codex_trial(
        self, *, endpoint_id: str, session_ref: str, container_ref: str, trial_id: str,
    ) -> bool:
        return self._store.relay_codex_trial_enroll(
            endpoint_id=self._codex_trial_endpoint(endpoint_id),
            session_ref=_opaque(session_ref, "session_ref"),
            container_ref=self._scope(container_ref),
            trial_id=_opaque(trial_id, "trial_id", maximum=128),
        )

    def bind_codex_trial_delivery(self, *, endpoint_id: str, trial_id: str, delivery_id: str) -> bool:
        return self._store.relay_codex_trial_bind(
            endpoint_id=self._codex_trial_endpoint(endpoint_id),
            trial_id=_opaque(trial_id, "trial_id", maximum=128),
            delivery_id=_opaque(delivery_id, "delivery_id", maximum=128),
        )

    def spend_codex_trial(self, *, endpoint_id: str, trial_id: str, delivery_id: str) -> bool:
        return self._store.relay_codex_trial_spend(
            endpoint_id=self._codex_trial_endpoint(endpoint_id),
            trial_id=_opaque(trial_id, "trial_id", maximum=128),
            delivery_id=_opaque(delivery_id, "delivery_id", maximum=128),
        )

    def codex_trial_action_ready(self, *, endpoint_id: str, trial_id: str, delivery_id: str) -> bool:
        return self._store.relay_codex_trial_action_ready(
            endpoint_id=self._codex_trial_endpoint(endpoint_id),
            trial_id=_opaque(trial_id, "trial_id", maximum=128),
            delivery_id=_opaque(delivery_id, "delivery_id", maximum=128),
        )

    @staticmethod
    def _codex_trial_endpoint(endpoint_id: str) -> str:
        endpoint_id = _opaque(endpoint_id, "endpoint_id", maximum=46)
        if not _ENDPOINT_ID_RE.fullmatch(endpoint_id):
            raise ValueError("endpoint_id must be a canonical Relay endpoint")
        return endpoint_id

    def codex_wake_snapshot(self):
        return self._store.relay_codex_wake_snapshot()

    def codex_wake_health(self, *, now: datetime | None = None):
        return self._store.relay_codex_wake_health(now=now)

    def codex_wake_initialize(self, reservations):
        return self._store.relay_codex_wake_initialize(reservations=reservations)

    def codex_wake_transition(self, operation, **kwargs):
        return self._store.relay_codex_wake_transition(operation=operation, **kwargs)

    def __init__(self, store: Any) -> None:
        required = (
            "relay_turn",
            "relay_close_session",
            "relay_list_sessions",
            "relay_name_session",
            "relay_send",
            "relay_reply_atomic",
            "relay_message_status",
            "relay_ack",
            "relay_ack_by_receipt",
        )
        if not all(callable(getattr(store, name, None)) for name in required):
            raise RelayUnavailableError("relay is not supported by the configured storage")
        self._store = store
        from core.opencode_wake_hub import OpenCodeWakeHub

        self.opencode_wake_hub = OpenCodeWakeHub()  # in-memory OpenCode wake hints; no DB while idle
        self._opencode_sweep_cursors: dict[str, tuple[str, str] | None] = {}
        # Enroll and detach publish to the hub in commit order (a delayed publication could
        # otherwise undo a newer binding). Both are rare lifecycle operations.
        self._opencode_binding_lock = threading.Lock()

    @staticmethod
    def _scope(container_ref: str) -> str:
        return validate_explicit_container_ref(container_ref)

    def turn(
        self,
        *,
        runtime: str,
        session_ref: str,
        container_ref: str,
        title: str | None = None,
        max_chars: int = 0,
        max_response_chars: int = 0,
        max_messages: int = RELAY_TURN_MAX_MESSAGES,
        register_session: bool = True,
        structural_work_refs: Any = None,
        exact_delivery_id: str | None = None,
        claim_expires_at_ms: int | None = None,
        codex_wake_endpoint_id: str | None = None,
        codex_wake_generation: int | None = None,
        previous_container_ref: str | None = None,
        previous_endpoint_id: str | None = None,
        previous_scope_generation: int | None = None,
        now: datetime | None = None,
        session_namespace: str | None = None,
    ) -> dict[str, Any]:
        container = self._scope(container_ref)
        if max_chars < 0:
            raise ValueError("max_chars must be >= 0 (0 = no limit)")
        if max_response_chars < 0:
            raise ValueError("max_response_chars must be >= 0 (0 = no limit)")
        if max_messages < 0:
            raise ValueError("max_messages must be >= 0 (0 = no limit)")
        if claim_expires_at_ms is not None and (
            type(claim_expires_at_ms) is not int or not 1 <= claim_expires_at_ms <= 2**53 - 1
        ):
            raise ValueError("invalid Relay claim expiry")
        runtime = validate_runtime(runtime)
        session_ref = _opaque(session_ref, "session_ref")
        namespace = _namespace(session_namespace)
        if exact_delivery_id is not None:
            exact_delivery_id = _opaque(
                exact_delivery_id, "exact_delivery_id", maximum=128
            )
            if (
                runtime not in {"codex", "hermes"}
                or re.fullmatch(r"relay-delivery-[0-9a-f]{32}", exact_delivery_id)
                is None
            ):
                raise ValueError(
                    "exact_delivery_id requires a canonical Codex or Hermes delivery ID"
                )
            if runtime == "hermes" and (
                register_session or type(max_messages) is not int
                or not 1 <= max_messages <= 3 or not max_chars or not max_response_chars
                or structural_work_refs is not None
                or any(value is not None for value in (
                    previous_container_ref, previous_endpoint_id, previous_scope_generation,
                ))
            ):
                raise ValueError("Hermes exact claims require claim-only authority and bounded budgets")
        if codex_wake_endpoint_id is not None or codex_wake_generation is not None:
            if (
                runtime != "codex" or exact_delivery_id is None
                or not isinstance(codex_wake_endpoint_id, str)
                or _ENDPOINT_ID_RE.fullmatch(codex_wake_endpoint_id) is None
                or type(codex_wake_generation) is not int
                or codex_wake_generation < 1
            ):
                raise ValueError("invalid Codex wake claim snapshot")
        transition = (
            previous_container_ref,
            previous_endpoint_id,
            previous_scope_generation,
        )
        if any(value is not None for value in transition) and not all(
            value is not None for value in transition
        ):
            raise ValueError("Relay scope transition fields are required together")
        if previous_container_ref is not None:
            previous_container_ref = self._scope(previous_container_ref)
            previous_endpoint_id = _opaque(previous_endpoint_id, "previous_endpoint_id")
        result = self._store.relay_turn(
            runtime=runtime,
            session_ref=session_ref,
            container_ref=container,
            title=None if title is None else _opaque(title, "title", maximum=255),
            max_chars=max_chars,
            max_response_chars=max_response_chars,
            max_messages=max_messages,
            lease_seconds=RELAY_CLAIM_LEASE_SECONDS,
            **({"exact_delivery_id": exact_delivery_id} if exact_delivery_id is not None else {}),
            **({"complete_payloads": True} if runtime == "hermes" and exact_delivery_id is not None else {}),
            **({"claim_expires_at_ms": claim_expires_at_ms} if claim_expires_at_ms is not None else {}),
            **({
                "codex_wake_endpoint_id": codex_wake_endpoint_id,
                "codex_wake_generation": codex_wake_generation,
            } if codex_wake_endpoint_id is not None else {}),
            register_session=register_session,
            previous_container_ref=previous_container_ref,
            previous_endpoint_id=previous_endpoint_id,
            previous_scope_generation=previous_scope_generation,
            now=now,
            **namespace,
        )
        if structural_work_refs is None:
            result["structural_work_refs_status"] = "unchanged"
            return result
        try:
            if (
                not isinstance(structural_work_refs, list)
                or len(structural_work_refs) > RELAY_MAX_STRUCTURAL_WORK_REFS
            ):
                raise ValueError(
                    "structural_work_refs must contain at most 2 readable work references"
                )
            normalized = []
            for item in structural_work_refs:
                value = self._work_ref_input(item["scope_ref"], item["local_ref"])
                if not any(row["work_ref"] == value["work_ref"] for row in normalized):
                    normalized.append(value)
            operation = getattr(self._store, "relay_refresh_structural_work_refs", None)
            if not callable(operation):
                raise RelayUnavailableError(
                    "relay work associations are not supported by configured storage"
                )
            # A second transaction: it may only reach the mailbox this turn just used.
            session = result.get("session")
            if not session:
                raise RelayNotFoundError("this turn found no Relay session")
            result["work_refs"] = operation(
                endpoint_id=session["endpoint_id"],
                runtime=runtime,
                session_ref=session_ref,
                container_ref=container,
                work_refs=normalized,
                now=now,
                **namespace,
            )
            result["structural_work_refs_status"] = "complete"
        except Exception:
            result["structural_work_refs_status"] = "unavailable"
            result["structural_work_refs_error"] = "structural work-reference refresh failed"
        return result

    @staticmethod
    def _work_ref_input(scope_ref: str, local_ref: str) -> dict[str, str]:
        value = readable_work_ref(scope_ref, local_ref)
        return {
            "work_ref": value.key,
            "scope_ref": value.scope_ref,
            "local_ref": value.local_ref,
        }

    @staticmethod
    def _work_ref_guidance(work_ref: str) -> str:
        return (
            f'Copy exact key "{work_ref}" into the existing exact History work_ref search; '
            "the persisted association is evaluated independently on each turn."
        )

    def session_work_refs(
        self, *, runtime: str, session_ref: str, container_ref: str,
        session_namespace: str | None = None,
    ) -> dict[str, Any]:
        operation = getattr(self._store, "relay_session_work_refs", None)
        if not callable(operation):
            raise RelayUnavailableError(
                "relay work associations are not supported by configured storage"
            )
        result = operation(
            runtime=validate_runtime(runtime),
            session_ref=_opaque(session_ref, "session_ref"),
            container_ref=self._scope(container_ref),
            **_namespace(session_namespace),
        )
        for item in result["work_refs"]:
            item["history_guidance"] = self._work_ref_guidance(item["work_ref"])
        return result

    def attach_work_ref(
        self,
        *,
        runtime: str,
        session_ref: str,
        container_ref: str,
        scope_ref: str,
        local_ref: str,
        session_namespace: str | None = None,
    ) -> dict[str, Any]:
        operation = getattr(self._store, "relay_attach_work_ref", None)
        if not callable(operation):
            raise RelayUnavailableError(
                "relay work associations are not supported by configured storage"
            )
        value = self._work_ref_input(scope_ref, local_ref)
        result = operation(
            runtime=validate_runtime(runtime),
            session_ref=_opaque(session_ref, "session_ref"),
            container_ref=self._scope(container_ref),
            work_ref=value,
            **_namespace(session_namespace),
        )
        result["history_guidance"] = self._work_ref_guidance(value["work_ref"])
        return result

    def detach_work_ref(
        self,
        *,
        runtime: str,
        session_ref: str,
        container_ref: str,
        scope_ref: str,
        local_ref: str,
        session_namespace: str | None = None,
    ) -> dict[str, Any]:
        operation = getattr(self._store, "relay_detach_work_ref", None)
        if not callable(operation):
            raise RelayUnavailableError(
                "relay work associations are not supported by configured storage"
            )
        value = self._work_ref_input(scope_ref, local_ref)
        result = operation(
            runtime=validate_runtime(runtime),
            session_ref=_opaque(session_ref, "session_ref"),
            container_ref=self._scope(container_ref),
            work_ref=value["work_ref"],
            **_namespace(session_namespace),
        )
        result.update(
            work_ref=value["work_ref"],
            scope_ref=value["scope_ref"],
            local_ref=value["local_ref"],
            history_guidance=self._work_ref_guidance(value["work_ref"]),
        )
        return result

    def administer_work_ref(
        self,
        *,
        endpoint_id: str,
        action: str,
        scope_ref: str,
        local_ref: str,
    ) -> dict[str, Any]:
        endpoint_id = _opaque(endpoint_id, "endpoint_id", maximum=46)
        if not _ENDPOINT_ID_RE.fullmatch(endpoint_id):
            raise ValueError("endpoint_id must be a canonical Relay endpoint")
        if action not in {"attach", "detach"}:
            raise ValueError("action must be attach or detach")
        resolve = getattr(self._store, "relay_session_scope_by_endpoint", None)
        if not callable(resolve):
            raise RelayUnavailableError(
                "relay work associations are not supported by configured storage"
            )
        scope = resolve(endpoint_id)
        value = self._work_ref_input(scope_ref, local_ref)
        if action == "attach":
            result = self._store.relay_attach_work_ref(
                **scope, work_ref=value, allow_closed=True
            )
            result["history_guidance"] = self._work_ref_guidance(value["work_ref"])
            return result
        result = self._store.relay_detach_work_ref(
            **scope, work_ref=value["work_ref"], allow_closed=True
        )
        result.update(
            work_ref=value["work_ref"],
            scope_ref=value["scope_ref"],
            local_ref=value["local_ref"],
            history_guidance=self._work_ref_guidance(value["work_ref"]),
        )
        return result

    def work_ref_participant_counts(
        self, *, references: list[dict[str, str]]
    ) -> dict[str, Any]:
        if not 1 <= len(references) <= 200:
            raise ValueError("references must contain between 1 and 200 work references")
        normalized = [
            self._work_ref_input(item["scope_ref"], item["local_ref"])
            for item in references
        ]
        keys = [item["work_ref"] for item in normalized]
        if len(set(keys)) != len(keys):
            raise ValueError("references must be unique after canonical normalization")
        operation = getattr(self._store, "relay_work_ref_participant_counts", None)
        if not callable(operation):
            raise RelayUnavailableError(
                "relay work associations are not supported by configured storage"
            )
        current = datetime.now(timezone.utc)
        counts = operation(work_refs=keys, now=current, recent_seconds=RELAY_RECENT_SECONDS)
        rows = []
        for item in normalized:
            total, recent = counts.get(item["work_ref"], (0, 0))
            rows.append({
                "scope_ref": item["scope_ref"],
                "local_ref": item["local_ref"],
                "participant_count": total,
                "recent_participant_count": recent,
                "dormant_participant_count": total - recent,
            })
        return {
            "contract": "relay-work-ref-counts/v1",
            "as_of": current,
            "recent_seconds": RELAY_RECENT_SECONDS,
            "counts": rows,
        }

    def work_ref_participants(
        self,
        *,
        scope_ref: str | None = None,
        local_ref: str | None = None,
        work_ref: str | None = None,
        container_ref: str | None = None,
        include_closed: bool = False,
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        readable_supplied = scope_ref is not None or local_ref is not None
        if (work_ref is None) == (not readable_supplied):
            raise ValueError(
                "provide either readable scope_ref/local_ref or one advanced work_ref key"
            )
        if work_ref is None:
            if scope_ref is None or local_ref is None:
                raise ValueError("scope_ref and local_ref are required together")
            readable = self._work_ref_input(scope_ref, local_ref)
        else:
            if readable_supplied:
                raise ValueError(
                    "advanced work_ref cannot be combined with scope_ref/local_ref"
                )
            readable = {"work_ref": validate_work_ref_key(work_ref)}
        if offset < 0:
            raise ValueError("offset must be >= 0")
        if not 1 <= limit <= 200:
            raise ValueError("limit must be between 1 and 200")
        container = self._scope(container_ref) if container_ref is not None else None
        operation = getattr(self._store, "relay_work_ref_participants", None)
        if not callable(operation):
            raise RelayUnavailableError(
                "relay work associations are not supported by configured storage"
            )
        current = datetime.now(timezone.utc)
        participants = operation(
            work_ref=readable["work_ref"],
            include_closed=include_closed,
            container_ref=container,
            offset=offset,
            limit=limit,
            now=current,
            recent_seconds=RELAY_RECENT_SECONDS,
        )
        return {
            "contract": "relay-session-work-associations/v1",
            "as_of": current,
            "recent_seconds": RELAY_RECENT_SECONDS,
            **readable,
            "history_guidance": self._work_ref_guidance(readable["work_ref"]),
            "participants": participants,
            "offset": offset,
            "limit": limit,
        }
    def close_session(self, **scope: Any) -> dict[str, Any]:
        container = self._scope(scope["container_ref"])
        return self._store.relay_close_session(
            runtime=validate_runtime(scope["runtime"]),
            session_ref=_opaque(scope["session_ref"], "session_ref"),
            container_ref=container,
            **_namespace(scope.get("session_namespace")),
        )

    def list_sessions(
        self,
        *,
        container_ref: str,
        runtime: str | None = None,
        session_ref: str | None = None,
        include_inactive: bool = False,
        native_location: str | None = None,
        now: datetime | None = None,
        session_namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        container = self._scope(container_ref)
        validated_runtime = None if runtime is None else validate_runtime(runtime)
        if native_location is not None:
            if validated_runtime != "opencode":
                raise ValueError("native_location is supported only for OpenCode")
            native_location = _opaque(native_location, "native_location", maximum=4096)
        validated_session_ref = (
            None if session_ref is None else _opaque(session_ref, "session_ref")
        )
        if validated_session_ref is not None and validated_runtime is None:
            raise ValueError("runtime is required when session_ref is supplied")
        return self._store.relay_list_sessions(
            container_ref=container,
            runtime=validated_runtime,
            session_ref=validated_session_ref,
            include_inactive=include_inactive,
            recent_seconds=RELAY_RECENT_SECONDS,
            native_location=native_location,
            now=now,
            **_namespace(session_namespace),
        )

    def name_session(
        self,
        *,
        runtime: str,
        session_ref: str,
        container_ref: str,
        alias: str | None,
        replace_existing: bool = False,
        session_namespace: str | None = None,
    ) -> dict[str, Any]:
        container = self._scope(container_ref)
        return self._store.relay_name_session(
            runtime=validate_runtime(runtime),
            session_ref=_opaque(session_ref, "session_ref"),
            container_ref=container,
            alias=None if alias is None else validate_alias(alias),
            replace_existing=replace_existing,
            **_namespace(session_namespace),
        )

    def mark_unreachable(
        self, *, runtime: str, session_ref: str, container_ref: str,
        attempt_started_at: datetime, session_namespace: str | None = None,
    ) -> bool:
        operation = getattr(self._store, "relay_mark_unreachable", None)
        if not callable(operation):
            raise RelayUnavailableError("relay destination health is not supported by configured storage")
        container = self._scope(container_ref)
        return operation(runtime=validate_runtime(runtime), session_ref=_opaque(session_ref, "session_ref"),
                         container_ref=container, attempt_started_at=attempt_started_at,
                         **_namespace(session_namespace))

    def mark_active(
        self, *, runtime: str, session_ref: str, container_ref: str,
        now: datetime | None = None, session_namespace: str | None = None,
    ) -> bool:
        operation = getattr(self._store, "relay_mark_active", None)
        if not callable(operation):
            raise RelayUnavailableError("relay destination health is not supported by configured storage")
        container = self._scope(container_ref)
        return operation(runtime=validate_runtime(runtime), session_ref=_opaque(session_ref, "session_ref"),
                         container_ref=container, now=now, **_namespace(session_namespace))
    def send(
        self,
        *,
        sender_runtime: str,
        sender_session_ref: str,
        recipient: str,
        payload: str,
        container_ref: str,
        expires_in_seconds: int | None = _RELAY_EXPIRY_OMITTED,
        in_reply_to: str | None = None,
        message_id: str | None = None,
        now: datetime | None = None,
        session_namespace: str | None = None,
    ) -> dict[str, Any]:
        container = self._scope(container_ref)
        expiry_supplied = expires_in_seconds is not _RELAY_EXPIRY_OMITTED
        if not expiry_supplied:
            expires_in_seconds = RELAY_DEFAULT_EXPIRY_SECONDS
        if expires_in_seconds is not None and not (
            RELAY_MIN_EXPIRY_SECONDS <= expires_in_seconds <= RELAY_MAX_EXPIRY_SECONDS
        ):
            raise ValueError(
                f"expires_in_seconds must be between {RELAY_MIN_EXPIRY_SECONDS} and {RELAY_MAX_EXPIRY_SECONDS}"
            )
        recipient_runtime, recipient_kind, recipient_value = parse_selector(recipient)
        raw_payload, stored_payload = _stored_payload(payload)
        return self._hint_opencode(self._store.relay_send(
            message_id=_opaque(message_id, "message_id", maximum=128) if message_id else f"relay-msg-{uuid.uuid4().hex}",
            sender_runtime=validate_runtime(sender_runtime),
            sender_session_ref=_opaque(sender_session_ref, "sender_session_ref"),
            recipient=recipient,
            recipient_runtime=recipient_runtime,
            recipient_kind=recipient_kind,
            recipient_value=recipient_value,
            payload=stored_payload,
            redacted=stored_payload != raw_payload,
            container_ref=container,
            expires_in_seconds=expires_in_seconds,
            expiry_supplied=expiry_supplied,
            in_reply_to=None if in_reply_to is None else _opaque(in_reply_to, "in_reply_to", maximum=128),
            now=now,
            **_namespace(session_namespace),
        ))

    def _hint_opencode(self, result: dict[str, Any]) -> dict[str, Any]:
        """After commit, hint the owners of OpenCode recipients (in memory, no I/O)."""
        try:
            self.opencode_wake_hub.notify(
                d["recipient_endpoint_id"] for d in result.get("deliveries") or ()
                if d.get("recipient_runtime") == "opencode" and d.get("state") == "pending"
            )
        except Exception:
            pass  # a lost hint is recovered by the due-mail sweep
        return result

    def reply(
        self,
        *,
        delivery_id: str,
        receipt: str | None,
        payload: str,
        container_ref: str,
        expires_in_seconds: int | None = _RELAY_EXPIRY_OMITTED,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        container = self._scope(container_ref)
        expiry_supplied = expires_in_seconds is not _RELAY_EXPIRY_OMITTED
        if not expiry_supplied:
            expires_in_seconds = RELAY_DEFAULT_EXPIRY_SECONDS
        if expires_in_seconds is not None and not (
            RELAY_MIN_EXPIRY_SECONDS <= expires_in_seconds <= RELAY_MAX_EXPIRY_SECONDS
        ):
            raise ValueError(
                f"expires_in_seconds must be between {RELAY_MIN_EXPIRY_SECONDS} and {RELAY_MAX_EXPIRY_SECONDS}"
            )
        delivery = _opaque(delivery_id, "delivery_id", maximum=128)
        raw_payload, stored_payload = _stored_payload(payload)
        reply_id = "relay-reply-" + hashlib.sha256(delivery.encode("utf-8")).hexdigest()
        return self._hint_opencode(self._store.relay_reply_atomic(
            delivery_id=delivery,
            receipt=_opaque(receipt, "receipt", maximum=64) if receipt is not None else None,
            reply_message_id=reply_id,
            payload=stored_payload,
            redacted=stored_payload != raw_payload,
            container_ref=container,
            expires_in_seconds=expires_in_seconds,
            expiry_supplied=expiry_supplied,
            now=now,
        ))

    def pending_candidate(
        self,
        *,
        runtime: str,
        session_ref: str,
        container_ref: str,
        delivery_id: str | None = None,
        scope_generation: int | None = None,
        session_namespace: str | None = None,
    ) -> dict[str, Any] | None:
        """Read one exact-scope candidate without touching Relay delivery state.

        ``scope_generation`` (optional) is checked in the same storage observation.
        """
        container = self._scope(container_ref)
        query = getattr(self._store, "relay_pending_candidate", None)
        if not callable(query):
            raise RelayUnavailableError("relay pending-candidate query is not supported by the configured storage")
        extra = {} if scope_generation is None else {"scope_generation": scope_generation}
        return query(
            runtime=validate_runtime(runtime),
            session_ref=_opaque(session_ref, "session_ref"),
            container_ref=container,
            delivery_id=None if delivery_id is None else _opaque(delivery_id, "delivery_id", maximum=128),
            **extra,
            **_namespace(session_namespace),
        )

    def opencode_wake(self, **request: Any) -> dict[str, Any]:
        """Operate the enrolled native bridge; never broaden ordinary turn claims."""
        request["container_ref"] = self._scope(request["container_ref"])
        request["session_ref"] = _opaque(request["session_ref"], "session_ref")
        request["native_location"] = _opaque(request["native_location"], "native_location", maximum=4096)
        if request.get("operation") not in {"enroll", "poll", "admitted", "terminal", "detach", "context", "issue"}:
            raise ValueError("invalid OpenCode wake operation")
        if "require_unclaimed" in request and (
            request["operation"] != "context" or request["require_unclaimed"] is not True
        ):
            raise ValueError("require_unclaimed must be true and is supported only for OpenCode context")
        if "unsubmitted" in request and (request["operation"] != "issue" or request["unsubmitted"] is not True):
            raise ValueError("unsubmitted must be true and is supported only for OpenCode issue")
        if "max_messages" in request and (
            request["operation"] != "context" or type(request["max_messages"]) is not int
            or not 1 <= request["max_messages"] <= 3
        ):
            raise ValueError("OpenCode max_messages must be 1 through 3 on context only")
        if not _ENDPOINT_ID_RE.fullmatch(request.get("endpoint_id", "")):
            raise ValueError("invalid OpenCode endpoint")
        if not re.fullmatch(r"opencode-owner-[0-9a-f]{32}", request.get("owner_id", "")):
            raise ValueError("invalid OpenCode registration owner")
        for name, minimum in (("scope_generation", 0), ("generation", 1)):
            value = request.get(name)
            if (value is None and name == "scope_generation") or (
                value is not None and (type(value) is not int or not minimum <= value <= 2**63 - 1)
            ):
                raise ValueError(f"invalid {name}")
        if request["operation"] in {"enroll", "detach"}:
            with self._opencode_binding_lock:
                result = self._store.relay_opencode_wake(**request)
                if request["operation"] == "enroll":
                    result["wait_token"] = self.opencode_wake_hub.enrolled(request["owner_id"], request["endpoint_id"])
                else:
                    self.opencode_wake_hub.released(request["owner_id"], request["endpoint_id"])
        else:
            result = self._store.relay_opencode_wake(**request)
        if request["operation"] == "admitted" and result.get("wake", {}).get("admitted"):
            self.record_trace_event({
                "attempt_id": "relay-activation-" + hashlib.sha256(
                    request["native_input_id"].encode()
                ).hexdigest()[:32],
                "delivery_id": request["delivery_id"], "stage": "completed",
                "outcome": "accepted", "reason": "opencode_native_input_observed",
                "evidence": ["submission_attempted", "transport_accepted"],
                "native_retry_safe": True, "scope_generation": request["scope_generation"],
            })
        return result

    def opencode_sweep_due(self) -> int:
        """Re-hint owners of due OpenCode mail (lost hints, restarts): one bounded page per state.

        Keyset cursors continue across sweeps and wrap at the end, so a page of offline or
        ineligible endpoints cannot starve later recipients.
        """
        cursors = self._opencode_sweep_cursors
        count = 0
        for state in ("pending", "claimed"):
            due, cursors[state] = self._store.relay_opencode_due_page(state=state, after=cursors.get(state))
            self.opencode_wake_hub.notify(due)
            count += len(due)
        return count

    def opencode_wake_active(self, endpoint_id: str) -> bool:
        return self._store.relay_opencode_wake_active(endpoint_id, owner_live=self.opencode_wake_hub.live)

    def session_scope_by_endpoint(self, endpoint_id: str) -> dict[str, str]:
        """Resolve an exact Relay endpoint's current scope."""
        endpoint_id = _opaque(endpoint_id, "endpoint_id", maximum=46)
        if not _ENDPOINT_ID_RE.fullmatch(endpoint_id):
            raise ValueError("endpoint_id must be a canonical Relay endpoint")
        resolve = getattr(self._store, "relay_session_scope_by_endpoint", None)
        if not callable(resolve):
            raise RelayUnavailableError("relay endpoint scope lookup is not supported")
        return resolve(endpoint_id)

    def session_view_by_endpoint(
        self, endpoint_id: str, *, now: datetime | None = None,
    ) -> dict[str, Any]:
        """Read the exact endpoint's fresh session view, including scope generation."""
        endpoint_id = _opaque(endpoint_id, "endpoint_id", maximum=46)
        if not _ENDPOINT_ID_RE.fullmatch(endpoint_id):
            raise ValueError("endpoint_id must be a canonical Relay endpoint")
        query = getattr(self._store, "relay_session_view_by_endpoint", None)
        if callable(query):
            view = query(endpoint_id, recent_seconds=RELAY_RECENT_SECONDS, now=now)
            # Keep the scope validation previously performed by list_sessions.
            if (view.get("endpoint_id") != endpoint_id
                    or self._scope(view["container_ref"]) != view["container_ref"]
                    or validate_runtime(view["runtime"]) != view["runtime"]
                    or _opaque(view["session_ref"], "session_ref") != view["session_ref"]):
                raise RelayNotFoundError("relay endpoint scope not found")
            return view
        scope = self.session_scope_by_endpoint(endpoint_id)
        matches = [row for row in self.list_sessions(**scope, include_inactive=True, now=now)
                   if row.get("endpoint_id") == endpoint_id]
        if len(matches) != 1:
            raise RelayNotFoundError("relay endpoint not found")
        return matches[0]

    def codex_wake_reservation_state(
        self, *, delivery_id: str
    ) -> dict[str, Any]:
        """Read exact payload-free state for durable Codex wake reconciliation."""
        query = getattr(
            self._store, "relay_codex_wake_reservation_state", None
        )
        if not callable(query):
            raise RelayUnavailableError(
                "relay Codex wake reconciliation is not supported "
                "by the configured storage"
            )
        return query(
            delivery_id=_opaque(delivery_id, "delivery_id", maximum=128)
        )

    def reconcile_codex_wake_reservation(
        self,
        *,
        delivery_id: str,
        decision: Callable[[dict[str, Any]], bool],
    ) -> bool:
        """Ephemeral caller compatibility; durable transitions use SQLite CAS."""
        state = self.codex_wake_reservation_state(delivery_id=delivery_id)
        return decision(state) is True

    def wake_candidates(
        self, *, delivery_id: str | None = None, include_coalesced: bool = False
    ) -> list[dict[str, Any]]:
        """Read wake candidates; optionally retain same-endpoint coalesced rows."""
        query = getattr(self._store, "relay_wake_candidates", None)
        if not callable(query):
            raise RelayUnavailableError(
                "relay wake recovery is not supported by the configured storage"
            )
        return query(
            delivery_id=None
            if delivery_id is None
            else _opaque(delivery_id, "delivery_id", maximum=128),
            include_coalesced=include_coalesced,
        )

    def expired_claim_candidates(
        self, *, delivery_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Read strict recovery candidates without changing delivery state."""
        query = getattr(self._store, "relay_expired_claim_candidates", None)
        if not callable(query):
            raise RelayUnavailableError(
                "relay expired-claim recovery is not supported by the configured storage"
            )
        return query(
            delivery_id=None
            if delivery_id is None
            else _opaque(delivery_id, "delivery_id", maximum=128)
        )

    def record_trace_event(self, event: dict[str, Any]) -> bool:
        """Best-effort internal diagnostic write; callers must ignore failure."""
        operation = getattr(self._store, "relay_record_trace_event", None)
        if not callable(operation):
            return False
        try:
            return bool(operation(dict(event)))
        except Exception:
            return False

    def trace_message(
        self,
        *,
        message_id: str,
        limit: int = 50,
        after_sequence: int = 0,
        as_of_sequence: int | None = None,
    ) -> dict[str, Any]:
        operation = getattr(self._store, "relay_trace_message", None)
        if not callable(operation):
            raise RelayUnavailableError(
                "relay delivery trace is not supported by the configured storage"
            )
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if (
            type(after_sequence) is not int
            or not 0 <= after_sequence <= RELAY_TRACE_MAX_SEQUENCE
        ):
            raise ValueError("after_sequence is outside the supported range")
        if as_of_sequence is not None and (
            type(as_of_sequence) is not int
            or not 0 <= as_of_sequence <= RELAY_TRACE_MAX_SEQUENCE
            or after_sequence > as_of_sequence
        ):
            raise ValueError("as_of_sequence is outside the supported range")
        return operation(
            message_id=_opaque(message_id, "message_id", maximum=128),
            limit=limit,
            after_sequence=after_sequence,
            as_of_sequence=as_of_sequence,
        )

    def message_status(
        self,
        *,
        message_id: str,
        container_ref: str,
        offset: int | None = None,
        page_size: int | None = None,
        settle: bool | None = None,
    ) -> dict[str, Any] | None:
        container = self._scope(container_ref)
        if offset is not None and offset < 0:
            raise ValueError("offset must be >= 0")
        if page_size is not None and not 1 <= page_size <= RELAY_MESSAGE_MAX_CHARS:
            raise ValueError(f"page_size must be between 1 and {RELAY_MESSAGE_MAX_CHARS}")
        paged = offset is not None or page_size is not None
        return self._store.relay_message_status(
            message_id=_opaque(message_id, "message_id", maximum=128),
            container_ref=container,
            offset=(offset or 0) if paged else None,
            page_size=(page_size or RELAY_MESSAGE_PAGE_DEFAULT_CHARS) if paged else None,
            now=datetime.now(timezone.utc),
            **({} if settle is None else {"settle": settle}),
        )

    def acknowledge(
        self,
        *,
        delivery_id: str,
        claim_token: str,
        container_ref: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        container = self._scope(container_ref)
        return self._store.relay_ack(
            delivery_id=_opaque(delivery_id, "delivery_id", maximum=128),
            claim_token=_opaque(claim_token, "claim_token", maximum=128),
            container_ref=container,
            now=now,
        )

    def ack_by_receipt(
        self,
        *,
        delivery_id: str,
        receipt: str,
        container_ref: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        container = self._scope(container_ref)
        return self._store.relay_ack_by_receipt(
            delivery_id=_opaque(delivery_id, "delivery_id", maximum=128),
            receipt=_opaque(receipt, "receipt", maximum=64),
            container_ref=container,
            now=now,
        )
