"""Best-effort Claude Code wake adapter for persisted Relay deliveries."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import re
import threading
import time
import uuid
import weakref
from typing import TYPE_CHECKING, Any, Callable

from app.claude_wake_transport import claude_wake_transport
from core.errors import ImmediateTransactionBusyError
from core.relay import RelayNotFoundError
from core.claude_wake import consumer_mac
from core.relay_activation import ActivationAttemptResult

if TYPE_CHECKING:
    from core.claude_wake import ClaudeWakeRegistry


logger = logging.getLogger(__name__)
_workers: set[tuple[int, threading.Thread]] = set()
_worker_attempt_ids: dict[tuple[int, str], str] = {}
_closing_registries = weakref.WeakSet()
_workers_lock = threading.Lock()


def _log_outcome(delivery_id: str, session_ref: str, category: str, started: float) -> None:
    try:
        logger.info(
            "claude_relay_wake outcome delivery_id=%s session_ref=%s category=%s latency_ms=%d",
            delivery_id,
            session_ref,
            category,
            int((time.monotonic() - started) * 1000),
        )
    except Exception:
        pass


def _emit_trace(
    callback: Callable[[dict[str, object]], object] | None,
    attempt_id: str,
    delivery_id: str,
    endpoint_id: str,
    stage: str,
    result: ActivationAttemptResult | None = None,
) -> None:
    if callback is None:
        return
    event: dict[str, object] = {
        "attempt_id": attempt_id,
        "delivery_id": delivery_id,
        "stage": stage,
        "runtime": "claude-code",
        "recipient_endpoint_id": endpoint_id,
    }
    if result is not None:
        event.update(
            outcome=result.outcome,
            reason=result.reason,
            evidence=list(result.evidence),
            native_retry_safe=result.native_retry_safe,
            destination_health_update=result.destination_health_update,
        )
    try:
        callback(event)
    except Exception:
        logger.exception("claude relay trace callback failed")


def stop_claude_relay_wake_admission(registry: ClaudeWakeRegistry) -> None:
    """Prevent new wake workers from starting for this registry."""
    with _workers_lock:
        _closing_registries.add(registry)


def drain_claude_relay_wakes(registry: ClaudeWakeRegistry) -> None:
    """Join this registry's wake workers, including their final trace callbacks."""
    registry_id = id(registry)
    current_thread = threading.current_thread()
    with _workers_lock:
        workers = [thread for owner_id, thread in _workers if owner_id == registry_id]
    if current_thread in workers:
        raise RuntimeError("Cannot drain Claude wake workers from a wake worker")
    for worker in workers:
        worker.join()
    with _workers_lock:
        _workers.difference_update((registry_id, worker) for worker in workers)


def schedule_claude_relay_wake(
    result: object,
    scope: object,
    *,
    registry: ClaudeWakeRegistry,
    relay_service: Any | None = None,
    on_unreachable: Callable[[datetime], None] | None = None,
    trace_callback: Callable[[dict[str, object]], object] | None = None,
) -> threading.Thread | None:
    """Schedule one bounded wake for one exact pending Claude delivery."""
    if not isinstance(result, dict) or not isinstance(scope, dict):
        return None
    deliveries = result.get("deliveries")
    if (
        not isinstance(deliveries, list)
        or len(deliveries) != 1
        or not isinstance(deliveries[0], dict)
    ):
        return None
    delivery = deliveries[0]
    if delivery.get("state") != "pending":
        return None
    delivery_id = delivery.get("delivery_id")
    endpoint_id = delivery.get("recipient_endpoint_id")
    session_ref = delivery.get("recipient_session_ref")
    recipient = result.get("recipient")
    container_ref = delivery.get("recipient_container_ref") or scope.get("container_ref")
    original_container = container_ref
    selector = recipient.removeprefix("claude-code:") if isinstance(recipient, str) else ""
    valid_selector = selector == session_ref or bool(
        re.fullmatch(r"@[a-z0-9][a-z0-9_-]{0,31}", selector)
    )
    if (
        delivery.get("recipient_runtime") != "claude-code"
        or not all(isinstance(value, str) and value for value in (
            delivery_id, endpoint_id, session_ref, container_ref,
        ))
        or session_ref != session_ref.strip()
        or not session_ref.isprintable()
        or not valid_selector
    ):
        return None

    key = (id(registry), endpoint_id)
    with _workers_lock:
        for owner_id, worker in tuple(_workers):
            if not worker.is_alive():
                _workers.discard((owner_id, worker))
        if registry in _closing_registries:
            return None
        existing_attempt_id = _worker_attempt_ids.get(key)
        if existing_attempt_id is None:
            attempt_id = f"relay-activation-{uuid.uuid4().hex}"
            _worker_attempt_ids[key] = attempt_id
    if existing_attempt_id is not None:
        _emit_trace(trace_callback, existing_attempt_id, delivery_id, endpoint_id, "associated")
        return None
    _emit_trace(trace_callback, attempt_id, delivery_id, endpoint_id, "prepared")

    def still_pending() -> bool:
        if relay_service is None:
            return True
        # One observation: a move away and back between reads changes the generation.
        extra = {} if scope_generation is None else {"scope_generation": scope_generation}
        candidate = relay_service.pending_candidate(
            runtime="claude-code",
            session_ref=session_ref,
            container_ref=container_ref,
            delivery_id=delivery_id,
            **extra,
        )
        return (
            isinstance(candidate, dict)
            and candidate.get("delivery_id") == delivery_id
            and candidate.get("recipient_endpoint_id") == endpoint_id
            and candidate.get("state") == "pending"
        )

    scope_generation: int | None = None

    def run() -> None:
        nonlocal container_ref, scope_generation
        started = time.monotonic()
        attempt_started_at = datetime.now(timezone.utc)
        # After a scope move, D keeps its historical scope; wake through E's current one.
        if relay_service is not None and callable(getattr(relay_service, "session_view_by_endpoint", None)):
            try:
                view = relay_service.session_view_by_endpoint(endpoint_id)
                if (
                    isinstance(view, dict) and view.get("session_ref") == session_ref
                    and isinstance(view.get("container_ref"), str) and view["container_ref"]
                    and type(view.get("scope_generation")) is int
                ):
                    container_ref = view["container_ref"]
                    scope_generation = view["scope_generation"]
            except Exception:
                pass

        def notify_unreachable() -> None:
            if on_unreachable is None or container_ref != original_container:
                return
            try:
                on_unreachable(attempt_started_at)
            except Exception:
                logger.exception("claude_relay_wake unreachable callback failed")
                raise

        try:
            attempt = registry.attempt(
                runtime="claude-code",
                session_ref=session_ref,
                container_ref=container_ref,
                transport=claude_wake_transport,
                delivery_id=delivery_id,
                recipient_endpoint_id=endpoint_id,
                still_pending=still_pending,
                on_unreachable=notify_unreachable,
                recipient_scope_generation=scope_generation,
            )
            category = attempt.outcome
        except Exception:
            attempt = ActivationAttemptResult("uncertain", "worker_error", ("submission_attempted",))
            category = attempt.reason
        finally:
            try:
                _log_outcome(delivery_id, session_ref, category, started)
            finally:
                with _workers_lock:
                    if _worker_attempt_ids.get(key) == attempt_id:
                        _worker_attempt_ids.pop(key, None)
                _emit_trace(trace_callback, attempt_id, delivery_id, endpoint_id, "completed", attempt)

    started = time.monotonic()
    closing = False
    worker: threading.Thread | None = None
    try:
        with _workers_lock:
            if registry in _closing_registries:
                closing = True
            else:
                worker = threading.Thread(target=run, name="pallium-claude-wake", daemon=True)
                _workers.add((id(registry), worker))
                try:
                    worker.start()
                except Exception:
                    _workers.discard((id(registry), worker))
                    raise
    except Exception:
        try:
            _log_outcome(delivery_id, session_ref, "worker_start_failed", started)
        finally:
            with _workers_lock:
                if _worker_attempt_ids.get(key) == attempt_id:
                    _worker_attempt_ids.pop(key, None)
            _emit_trace(
                trace_callback, attempt_id, delivery_id, endpoint_id, "completed",
                ActivationAttemptResult("deferred", "worker_start_failed", native_retry_safe=True),
            )
        return None
    if closing:
        result = ActivationAttemptResult("deferred", "shutdown", native_retry_safe=True)
        try:
            _log_outcome(delivery_id, session_ref, result.reason, started)
        finally:
            with _workers_lock:
                if _worker_attempt_ids.get(key) == attempt_id:
                    _worker_attempt_ids.pop(key, None)
            _emit_trace(trace_callback, attempt_id, delivery_id, endpoint_id, "completed", result)
        return None
    assert worker is not None
    return worker


def take_claude_consumer_wake(
    registry: ClaudeWakeRegistry,
    relay_service: Any,
    *,
    consumer_id: str,
    frame_id: str,
    mac: str,
    trace_callback: Callable[[dict[str, object]], object] | None = None,
) -> dict[str, str | None] | None:
    """Reserve this enrollment's own pending mail; the mod builds the prompt itself.

    None refuses the caller. The answer is signed, so only this service can grant.
    """
    if re.fullmatch(r"[0-9a-f]{32}", frame_id) is None:
        raise ValueError("invalid frame")
    owner = registry.authenticate_consumer("take", consumer_id, frame_id, mac)
    if owner is None:
        return None
    session_ref, key, scopes = owner
    # A lost answer is asked for again: only the mail this frame holds, never newer or older mail.
    held = {scope: delivery_id for scope, delivery_id in scopes.items() if delivery_id}
    taken = None
    for (_, _, container_ref, *namespace), original in (held or scopes).items():
        scope = {"runtime": "claude-code", "session_ref": session_ref, "container_ref": container_ref}
        found = relay_service.pending_candidate(
            **scope, delivery_id=original, **({"session_namespace": namespace[0]} if namespace else {}),
        )
        if not isinstance(found, dict) or found.get("state") != "pending":
            continue
        delivery_id, endpoint_id = found["delivery_id"], found["recipient_endpoint_id"]
        view = relay_service.session_view_by_endpoint(endpoint_id)
        if view.get("session_ref") != session_ref or view.get("container_ref") != container_ref:
            continue
        generation = view.get("scope_generation")

        def still_pending() -> bool:
            current = relay_service.pending_candidate(**scope, delivery_id=delivery_id, scope_generation=generation)
            return isinstance(current, dict) and (
                current.get("delivery_id"), current.get("recipient_endpoint_id"), current.get("state"),
            ) == (delivery_id, endpoint_id, "pending")

        def mail_settled(container: str, earlier: str) -> bool:
            current = relay_service.pending_candidate(**{**scope, "container_ref": container}, delivery_id=earlier)
            return isinstance(current, dict) and current.get("state") in {"delivered", "expired"}

        attempt_id = f"relay-activation-{uuid.uuid4().hex}"
        started = time.monotonic()
        _emit_trace(trace_callback, attempt_id, delivery_id, endpoint_id, "prepared")
        attempt = registry.attempt(
            **scope, transport=None, mail_settled=mail_settled, delivery_id=delivery_id, recipient_endpoint_id=endpoint_id,
            still_pending=still_pending, recipient_scope_generation=generation, consumer=(consumer_id, frame_id),
        )
        _log_outcome(delivery_id, session_ref, attempt.reason, started)
        _emit_trace(trace_callback, attempt_id, delivery_id, endpoint_id, "completed", attempt)
        if attempt.outcome == "accepted":
            taken = delivery_id
            break
    if taken is None:
        return {"delivery_id": None}  # Nothing to grant, so nothing to sign.
    return {"delivery_id": taken, "mac": consumer_mac(key, "taken", frame_id, taken)}


def claude_wake_binding_verifier(relay_service: Any) -> Callable[..., bool | None]:
    """Idle authority: the scope must currently hold exactly this endpoint at this generation."""
    def verify(
        *, runtime, session_ref, container_ref, endpoint_id, scope_generation, session_namespace=None,
    ) -> bool | None:
        try:
            view = relay_service.session_view_by_endpoint(endpoint_id)
        except RelayNotFoundError:
            return False
        except Exception:
            return None  # Lookup unavailable; the matching intent stays live for a retry.
        return (
            isinstance(view, dict)
            and view.get("runtime") == runtime
            and view.get("session_ref") == session_ref
            and view.get("container_ref") == container_ref
            and view.get("scope_generation") == scope_generation
            and view.get("session_namespace") == session_namespace
            and view.get("state") != "closed"
        )
    return verify


def recover_claude_registration_intents(
    registry: ClaudeWakeRegistry, relay_service: Any,
    *, caller: str = "unknown",
) -> None:
    """Admit persisted registrations before readiness, completing only safe intents."""
    def complete_registration(**scope):
        try:
            relay_service.mark_active(**scope)
        except RelayNotFoundError:
            pass  # Registration before endpoint enrollment remains supported.
        except Exception as exc:
            family, busy = "other", False
            try:
                busy = isinstance(exc, ImmediateTransactionBusyError)
                family = "relay_acquisition" if busy else {
                    "RelayUnavailableError": "relay_unavailable",
                    "OperationalError": "storage_operational",
                    "TimeoutError": "timeout", "ValueError": "validation",
                    "OSError": "os_error", "PermissionError": "os_error",
                }.get(type(exc).__name__, "other")
            except Exception:
                pass
            stage, phase_ms = "unknown", "unknown"
            if busy:
                try:
                    value = getattr(exc, "acquisition_stage", None)
                    if type(value) is str and value in ImmediateTransactionBusyError.ACQUISITION_STAGES:
                        stage = value
                except Exception:
                    pass
                try:
                    value = getattr(exc, "acquisition_phase_ms", None)
                    if type(value) is dict and 0 < len(value) <= 4:
                        fields = tuple(value.items())
                        allowed = {"session_factory", "session_connection", "setup_pragma", "begin_immediate"}
                        if 0 < len(fields) <= 4 and all(
                            type(key) is str and key in allowed and type(ms) is int and 0 <= ms <= 60_000
                            for key, ms in fields
                        ):
                            phase_ms = dict(sorted(fields))
                except Exception:
                    pass
            try:
                source = caller if type(caller) is str and caller in {"startup", "reconcile"} else "unknown"
                logger.warning(
                    "Claude registration activation deferred caller=%s error_family=%s "
                    "acquisition_stage=%s acquisition_phase_ms=%s",
                    source, family, stage, phase_ms,
                )
            except Exception:
                pass
            return False
        return True

    registry.recover_intents(
        complete_registration=complete_registration,
        verify_binding=claude_wake_binding_verifier(relay_service),
    )


def recover_claude_relay_wakes(
    registry: ClaudeWakeRegistry,
    relay_service: Any,
    *,
    trace_callback: Callable[[dict[str, object]], object] | None = None,
) -> None:
    """Schedule only idle capabilities; unresolved reservations stay fenced."""
    recover_claude_registration_intents(registry, relay_service, caller="reconcile")
    for candidate in registry.recovery_candidates():
        if candidate["state"] == "wake_inflight":
            continue
        scope = {name: candidate[name] for name in (
            "runtime", "session_ref", "container_ref", "session_namespace") if name in candidate}
        try:
            status = relay_service.pending_candidate(**scope)
        except Exception:
            continue
        if not isinstance(status, dict) or status.get("state") != "pending":
            continue
        delivery_id = status.get("delivery_id")
        endpoint_id = status.get("recipient_endpoint_id")
        if not all(isinstance(value, str) and value for value in (delivery_id, endpoint_id)):
            continue
        schedule_claude_relay_wake(
            {
                "recipient": "claude-code:" + str(candidate["session_ref"]),
                "deliveries": [{
                    "delivery_id": delivery_id,
                    "state": "pending",
                    "recipient_endpoint_id": endpoint_id,
                    "recipient_runtime": "claude-code",
                    "recipient_session_ref": candidate["session_ref"],
                    "recipient_container_ref": candidate["container_ref"],
                }],
            },
            {"container_ref": candidate["container_ref"]},
            registry=registry,
            relay_service=relay_service,
            trace_callback=trace_callback,
            on_unreachable=lambda attempt_started_at, scope=scope: relay_service.mark_unreachable(
                **scope, attempt_started_at=attempt_started_at,
            ),
        )

_CLAIM_RECOVERY_INTERVAL_SECONDS = 30.0


class ClaudeWakeReconciler:
    """One app-local event loop for Claude capability and Relay claim recovery."""

    def __init__(
        self,
        registry: ClaudeWakeRegistry,
        relay_service: Any,
        *,
        claim_recovery: Callable[[], None] | None = None,
        trace_callback: Callable[[dict[str, object]], object] | None = None,
        interval_seconds: float = 30.0,  # safety net only: send, register and remove signal the loop
        claim_interval_seconds: float = _CLAIM_RECOVERY_INTERVAL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._registry = registry
        self._relay_service = relay_service
        self._claim_recovery = claim_recovery
        self._trace_callback = trace_callback
        self._interval_seconds = interval_seconds
        self._claim_interval_seconds = claim_interval_seconds
        self._clock = clock
        self._next_claim_recovery = 0.0
        self._event = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._run,
                name="pallium-relay-wake-reconcile",
                daemon=True,
            )
            self._thread.start()
        self.signal()

    def signal(self) -> None:
        self._event.set()

    def stop(self) -> None:
        self._stop.set()
        self._event.set()
        if self._thread is not None:
            self._thread.join(timeout=2)  # stop() sets the event, so this never waits a full tick

    def _run(self) -> None:
        while not self._stop.is_set():
            # Wake by the next claim-recovery deadline too, so signals never defer it past its cadence.
            until_claim = max(0.0, self._next_claim_recovery - self._clock()) if self._claim_recovery else None
            self._event.wait(timeout=self._interval_seconds if until_claim is None
                             else min(self._interval_seconds, until_claim))
            self._event.clear()
            if self._stop.is_set():
                continue
            try:
                recover_claude_relay_wakes(
                    self._registry,
                    self._relay_service,
                    trace_callback=self._trace_callback,
                )
            except Exception:
                logger.exception("Claude wake reconciliation failed")
            now = self._clock()
            if self._claim_recovery is None or now < self._next_claim_recovery:
                continue
            self._next_claim_recovery = now + self._claim_interval_seconds
            try:
                self._claim_recovery()
            except Exception:
                logger.exception("Relay wake recovery sweep failed")


def start_claude_wake_reconciler(
    registry: ClaudeWakeRegistry,
    relay_service: Any,
    *,
    claim_recovery: Callable[[], None] | None = None,
    trace_callback: Callable[[dict[str, object]], object] | None = None,
) -> ClaudeWakeReconciler:
    # ponytail: reuse one service loop; split by runtime only if recovery workloads diverge.
    reconciler = ClaudeWakeReconciler(
        registry,
        relay_service,
        claim_recovery=claim_recovery,
        trace_callback=trace_callback,
    )
    reconciler.start()
    return reconciler
