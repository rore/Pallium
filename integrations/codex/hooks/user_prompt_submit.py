"""UserPromptSubmit hook — delivers Relay, ingests the prompt, and injects memory."""

from __future__ import annotations

import time

_HOOK_STARTED_AT = time.monotonic()

import importlib.util
import json
import os
import re
import sys
import threading
import uuid
from pathlib import Path

_common_path = str(Path(__file__).resolve().parent / "common.py")
_spec = importlib.util.spec_from_file_location("codex_common", _common_path)
_common = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
sys.modules["codex_common"] = _common
_spec.loader.exec_module(_common)  # type: ignore[union-attr]

AGENT_REF = _common.AGENT_REF
RELAY_OUTPUT_BUDGET = _common.RELAY_OUTPUT_BUDGET
RELAY_TURN_BUDGET = _common.RELAY_TURN_BUDGET
RELAY_BATCH_MAX_MESSAGES = 8
RELAY_BATCH_OUTPUT_BUDGET = 12000
RELAY_BATCH_TURN_BUDGET = RELAY_BATCH_OUTPUT_BUDGET - _common.RELAY_NOTICE_RESERVE
RELAY_CONTEXT_MAX_BYTES = 10000
SOURCE_TYPE = _common.SOURCE_TYPE
acknowledge_relay = _common.acknowledge_relay
check_dedup = _common.check_dedup
relay_name_snapshot = _common.relay_name_snapshot
source_turn_key = _common.source_turn_key

derive_actor_ref = _common.derive_actor_ref
emit_context = _common.emit_context
emit_utf8 = _common.emit_utf8
format_injection = _common.format_injection
format_relay = _common.format_relay

get_pending_relay_close_batch = None  # Unused. A protected contract test still replaces this name.
pallium_request = _common.pallium_request
read_hook_input = _common.read_hook_input
relay_request = _common.relay_request

relay_turn = _common.relay_turn
resolve_container_ref = _common.resolve_container_ref
build_work_refs_metadata = _common.build_work_refs_metadata
structural_work_refs_payload = _common.structural_work_refs_payload
confirmed_registry_work_refs = _common.confirmed_registry_work_refs
discover_work_refs = _common.discover_work_refs
injected_work_ref = _common.injected_work_ref
work_ref_warning = _common.work_ref_warning
start_hook_deadline = _common.start_hook_deadline
record_codex_hook_execution = _common.record_codex_hook_execution
record_codex_wake_event = _common.record_codex_wake_event

_IDE_TAG_RE = re.compile(
    r"<ide_(?:opened_file|selection)>.*?</ide_(?:opened_file|selection)>",
    re.DOTALL,
)

RELAY_WAKE_PROMPT = (
    "Pallium Relay wake: a persisted delivery may be pending. "
    "The installed UserPromptSubmit hook will claim and inject it for this turn."
)
_RELAY_WAKE_RE = re.compile(
    r"^Pallium Relay wake for (?P<delivery_id>relay-delivery-[0-9a-f]{32})\. "
    r"If no \[Pallium Relay message \.\.\.\] block accompanies this turn, "
    r"do not conclude the inbox is empty and do not call pallium_relay_receive "
    r"or resend\. Inspect this exact delivery with pallium_relay_trace by "
    r"passing it as message_id\."
    r"(?: After this check, continue any already authorized task; this wake does not cancel it\.)?$"
)

def _exit_blocked_wake() -> None:
    try:
        sys.stderr.write("pallium relay wake blocked: output was not verified.\n")
        sys.stderr.flush()
    except Exception:
        pass
    finally:
        os._exit(2)


def _strip_ide_context(text: str) -> str:
    return _IDE_TAG_RE.sub("", text).strip()


def _fit_relay_batch(deliveries, scope, remaining_count, wake_delivery_id=None):
    """Fit copied paging views; only original emitted claims may be ACKed."""
    if (not isinstance(deliveries, list) or len(deliveries) > RELAY_BATCH_MAX_MESSAGES
            or type(remaining_count) is not int or remaining_count < 0):
        return "", []
    originals, views = {}, []
    try:
        scope.encode("utf-8")
        for delivery in deliveries:
            if not isinstance(delivery, dict):
                return "", []
            text, valid = format_relay([delivery])
            if not valid:
                continue
            text.encode("utf-8")
            identity = delivery["delivery_id"]
            if identity in originals:
                return "", []
            originals[identity] = delivery
            views.append(dict(delivery))
        if wake_delivery_id is not None and wake_delivery_id not in originals:
            return "", []
        for _ in range(RELAY_BATCH_MAX_MESSAGES * (RELAY_BATCH_OUTPUT_BUDGET.bit_length() + 2)):
            if not views or _common.remaining_safe_time() <= 0:
                return "", []
            omitted = remaining_count + len(originals) - len(views)
            text, rendered = format_relay(views, remaining_count=omitted)
            if len(rendered) != len(views):
                return "", []
            packet = "\n\n".join((text, scope))
            if len(text) <= RELAY_BATCH_OUTPUT_BUDGET and len(packet.encode("utf-8")) <= RELAY_CONTEXT_MAX_BYTES:
                return packet, [originals[view["delivery_id"]] for view in rendered]
            paged = [view for view in views if type(view.get("payload_total_chars")) is int
                     and view.get("payload_offset") == 0 and len(view["payload"]) > 1]
            if paged:
                view = max(paged, key=lambda item: len(item["payload"]))
                view["payload"] = view["payload"][:max(1, len(view["payload"]) // 2)]
                view["content_truncated"] = True
                view["next_offset"] = len(view["payload"])
                continue
            removable = [index for index, view in enumerate(views)
                         if view["delivery_id"] != wake_delivery_id]
            if not removable:
                return "", []
            views.pop(removable[-1])
    except (KeyError, TypeError, ValueError, UnicodeError):
        return "", []
    return "", []


def main() -> None:
    wake_delivery_id = None
    wake_failure_recorded = False
    internal_wake = False
    wake_payload_emitted = False
    item_query_worker = None
    item_query_worker_started = False
    item_query_parent_deadline = None
    item_query_fallback = None
    try:
        start_hook_deadline(
            max(0.0, 8.0 - (time.monotonic() - _HOOK_STARTED_AT)),
            host_reserve=1,
        )
        record_codex_hook_execution(script=__file__)
        payload = read_hook_input()
        session_id = payload.get("session_id")
        cwd = payload.get("cwd", ".")
        prompt = payload.get("prompt", "")

        if not isinstance(prompt, str) or not prompt or prompt.startswith("/"):
            return
        wake_match = _RELAY_WAKE_RE.fullmatch(prompt)
        wake_delivery_id = (
            wake_match.group("delivery_id") if wake_match is not None else None
        )
        internal_wake = prompt == RELAY_WAKE_PROMPT or wake_match is not None
        if not internal_wake and _common.is_composer_suggestion_prompt(prompt):
            return
        if wake_delivery_id is not None:
            record_codex_wake_event(
                script=__file__,
                delivery_id=wake_delivery_id,
                stage="hook_started",
            )
        has_session = isinstance(session_id, str) and bool(session_id)
        container_ref = resolve_container_ref(cwd, session_id if has_session else None, True)
        actor_ref = derive_actor_ref(cwd, session_id, container_ref)
        content = _strip_ide_context(prompt)
        if not content:
            return

        # Exact wakes deliver existing authority; optional enrichment must not
        # delay the claim response or clear existing structural associations.
        discovery = None if wake_delivery_id else discover_work_refs(cwd)
        current_work_ref = injected_work_ref(discovery) if discovery is not None else None
        deliveries = []
        rendered_deliveries = []
        relay_output = ""
        relay_response = None
        confirmed_refs = []
        work_refs_status = None
        relay_outcome = "invalid_scope"
        relay_scope = format_injection(
            [], container_ref, budget_chars=RELAY_OUTPUT_BUDGET,
            thread_ref=session_id, actor_ref=actor_ref,
            agent_ref=AGENT_REF, visibility="private", work_ref=current_work_ref,
        ) if has_session else ""
        if relay_scope:
            work_refs_status = "unavailable"
            relay_outcome = "unavailable"

            def measured_relay_request(method, path, body, *, timeout, deadline=None):
                started = time.monotonic()
                response = None
                try:
                    if (method == "POST" and path == "/relay/turn"
                            and body.get("runtime") == "codex"
                            and body.get("session_ref") == session_id
                            and "previous_endpoint_id" not in body):  # Finishing a saved move reads no mail.
                        body = {**body, "max_messages": RELAY_BATCH_MAX_MESSAGES}
                    request_options = {"timeout": timeout}
                    if deadline is not None:
                        request_options["deadline"] = deadline
                    response = relay_request(method, path, body, **request_options)
                    return response
                finally:
                    if (
                        wake_delivery_id is not None
                        and body.get("wake_delivery_id") == wake_delivery_id
                    ):
                        record_codex_wake_event(
                            script=__file__,
                            delivery_id=wake_delivery_id,
                            stage="relay_request_completed",
                            outcome=(
                                "response" if isinstance(response, dict)
                                else "unavailable"
                            ),
                            elapsed_ms=int((time.monotonic() - started) * 1000),
                        )

            try:
                request_timeout = (
                    min(2.0, max(0.0, _common.remaining_safe_time() - 1.0))
                    if wake_delivery_id else 0.75
                )
                relay_response = relay_turn(
                    "codex", session_id, container_ref,
                    max_chars=RELAY_BATCH_TURN_BUDGET,
                    # A wake may arrive after the session closed: it reads mail but never reopens the mailbox.
                    register_session=not internal_wake,
                    structural_work_refs=(
                        None if wake_delivery_id else structural_work_refs_payload(
                            container_ref, discovery, cwd
                        )
                    ),
                    wake_delivery_id=(
                        wake_match.group("delivery_id")
                        if wake_match is not None else None
                    ),
                    timeout=request_timeout,
                    deadline=(
                        _common.HookDeadline(time.monotonic() + request_timeout)
                        if wake_delivery_id else None
                    ),
                    request=measured_relay_request,
                )
                if isinstance(relay_response, dict):
                    confirmed_refs = confirmed_registry_work_refs(relay_response)
                    candidate_status = relay_response.get(
                        "structural_work_refs_status"
                    )
                    if candidate_status in {"complete", "unavailable"}:
                        work_refs_status = candidate_status
                    deliveries = relay_response.get("deliveries") or []
                    relay_output, rendered_deliveries = _fit_relay_batch(
                        deliveries, relay_scope,
                        remaining_count=(
                            relay_response.get("remaining_count")
                            if relay_response.get("has_more") is True else 0
                        ),
                        wake_delivery_id=wake_delivery_id,
                    )
                    relay_outcome = "delivered" if rendered_deliveries else (
                        "empty" if (
                            relay_response.get("deliveries", object()) == []
                            and relay_response.get("has_more") is False
                            and type(relay_response.get("remaining_count")) is int
                            and relay_response["remaining_count"] == 0
                        ) else "malformed"
                    )
                elif relay_response is not None:
                    relay_outcome = "malformed"
            except Exception:
                relay_response = None
                confirmed_refs = []
                work_refs_status = "unavailable"
                relay_outcome = "unavailable"
        if (wake_delivery_id is not None and isinstance(deliveries, list)
                and deliveries and not rendered_deliveries):
            record_codex_wake_event(
                script=__file__, delivery_id=wake_delivery_id,
                stage="hook_failed", reason="malformed_response",
            )
            _exit_blocked_wake()
        if rendered_deliveries:
            exact_rendered = (
                wake_delivery_id is None
                or any(
                    delivery.get("delivery_id") == wake_delivery_id
                    for delivery in rendered_deliveries
                    if isinstance(delivery, dict)
                )
            )
            if not exact_rendered:
                record_codex_wake_event(
                    script=__file__, delivery_id=wake_delivery_id,
                    stage="hook_failed", reason="malformed_response",
                )
                _exit_blocked_wake()
            try:
                emit_context(
                    relay_output,
                    "UserPromptSubmit",
                )
            except Exception:
                if wake_delivery_id is not None:
                    record_codex_wake_event(
                        script=__file__,
                        delivery_id=wake_delivery_id,
                        stage="hook_failed",
                        reason="emit_failed",
                    )
                    wake_failure_recorded = True
                raise
            if internal_wake:
                wake_payload_emitted = True
            if wake_delivery_id is not None and exact_rendered:
                record_codex_wake_event(
                    script=__file__,
                    delivery_id=wake_delivery_id,
                    stage="payload_emitted",
                )
            try:
                acknowledged = acknowledge_relay(
                    rendered_deliveries,
                    container_ref=container_ref,
                )
            except Exception:
                acknowledged = []
            if wake_delivery_id is not None:
                exact_acknowledged = exact_rendered and isinstance(
                    acknowledged, list
                ) and any(
                    delivery.get("delivery_id") == wake_delivery_id
                    for delivery in acknowledged
                    if isinstance(delivery, dict)
                )
                record_codex_wake_event(
                    script=__file__,
                    delivery_id=wake_delivery_id,
                    stage=(
                        "delivery_acked"
                        if exact_acknowledged
                        else "hook_failed"
                    ),
                    reason=(
                        None
                        if exact_acknowledged
                        else (
                            "ack_failed"
                            if exact_rendered
                            else "malformed_response"
                        )
                    ),
                )
                wake_failure_recorded = not exact_acknowledged
            sys.exit(0)

        if internal_wake:
            if wake_delivery_id is not None:
                record_codex_wake_event(
                    script=__file__,
                    delivery_id=wake_delivery_id,
                    stage="hook_failed",
                    reason={
                        "invalid_scope": "invalid_scope",
                        "unavailable": "relay_unavailable",
                        "malformed": "malformed_response",
                        "empty": "empty",
                    }[relay_outcome],
                )
                wake_failure_recorded = True
            if relay_outcome != "empty":
                print(f"pallium relay wake: outcome={relay_outcome}", file=sys.stderr)
            if not emit_utf8(json.dumps({
                "decision": "block",
                "reason": "Pallium Relay wake suppressed: no verified pending delivery.",
            }, separators=(",", ":"))):
                _exit_blocked_wake()
            sys.exit(0)

        if has_session and check_dedup(prompt, session_id):
            return

        work_refs_metadata = build_work_refs_metadata(
            cwd, payload.get("pallium_work_refs"), discovery,
            confirmed_refs, work_refs_status,
        )
        warning = work_ref_warning(work_refs_metadata)
        separator = 2 if relay_output else 0
        memory_budget = min(
            2400, max(0, 4000 - len(relay_output) - len(warning) - separator)
        )
        memory_output = format_injection(
            [], container_ref, budget_chars=memory_budget,
            thread_ref=session_id, actor_ref=actor_ref,
            agent_ref=AGENT_REF, visibility="private", work_ref=current_work_ref,
        ) if has_session else ""
        if len(content) >= 20:
            parent_deadline = _common.hook_deadline()
            item_query_parent_deadline = parent_deadline
            request_payload = {
                "source_type": SOURCE_TYPE,
                "source_id": f"cdx-{uuid.uuid4().hex[:12]}",
                "content_type": "text/plain",
                "content": content,
                "role": "user",
                "agent_ref": AGENT_REF,
                "container_ref": container_ref,
                "thread_ref": session_id,
                "actor_ref": actor_ref,
                "visibility": "private",
                "artifact_kind": "message",
                "query_text": content[:500],
                "query_limit": 5,
                "query_actor_ref": actor_ref,
                "query_trigger_origin": "user_prompt_submit",
                "metadata": work_refs_metadata,
                "source_turn_id": source_turn_key(payload.get("turn_id")),
                "relay_name": relay_name_snapshot(relay_response)[1],
                "relay_attribution_state": relay_name_snapshot(relay_response)[0],
            }
            request_callable = pallium_request
            request_result = []
            request_claim_lock = threading.Lock()
            request_claimed = False

            def claim_item_query():
                nonlocal request_claimed
                with request_claim_lock:
                    if request_claimed:
                        return False
                    request_claimed = True
                    return True

            def run_item_query():
                if not claim_item_query():
                    return
                response_value = None
                try:
                    response_value = request_callable(
                        "POST", "/item-and-query", request_payload,
                        deadline=parent_deadline,
                    )
                except Exception:
                    pass
                try:
                    completed_at = parent_deadline.clock()
                except Exception:
                    completed_at = None
                request_result.append((completed_at, response_value))

            enrichment_cutoff = (
                parent_deadline.deadline - parent_deadline.reserve - 1.0
            )
            try:
                item_query_worker = threading.Thread(
                    target=run_item_query, daemon=True,
                )
                item_query_worker_started = True
                item_query_worker.start()
            except Exception:
                item_query_fallback = run_item_query

            response = None
            if item_query_worker_started and item_query_fallback is None:
                try:
                    item_query_worker.join(timeout=max(
                        0.0, enrichment_cutoff - parent_deadline.clock(),
                    ))
                except Exception:
                    pass
            if request_result:
                completed_at, candidate = request_result[0]
                if (
                    completed_at is not None
                    and completed_at <= enrichment_cutoff
                    and isinstance(candidate, dict)
                ):
                    response = candidate
            if response:
                try:
                    response_warning = warning
                    response_budget = memory_budget
                    if isinstance(response.get("work_ref_metadata"), dict):
                        response_warning = work_ref_warning(response["work_ref_metadata"])
                        response_budget = min(
                            2400,
                            max(0, 4000 - len(relay_output) - len(response_warning) - separator),
                        )
                    enriched_output = format_injection(
                        response.get("injectable_blocks", []),
                        container_ref,
                        budget_chars=response_budget,
                        thread_ref=session_id,
                        actor_ref=actor_ref,
                        agent_ref=AGENT_REF,
                        visibility="private",
                        work_ref=current_work_ref,
                        request_source_item_id=response.get("source_item_id"),
                    )
                except Exception:
                    pass
                else:
                    if enriched_output:
                        memory_output = enriched_output
                        warning = response_warning

        output = "\n\n".join(part for part in (relay_output, memory_output, warning) if part)
        if output:
            emit_context(output, "UserPromptSubmit")
            if relay_output:
                acknowledge_relay(
                    rendered_deliveries, container_ref=container_ref
                )
    except Exception as exc:
        if internal_wake and not wake_payload_emitted:
            if wake_delivery_id is not None and not wake_failure_recorded:
                try:
                    record_codex_wake_event(
                        script=__file__,
                        delivery_id=wake_delivery_id,
                        stage="hook_failed",
                        reason="unexpected_error",
                    )
                except Exception:
                    pass
            _exit_blocked_wake()
        if wake_delivery_id is not None and not wake_failure_recorded:
            record_codex_wake_event(
                script=__file__,
                delivery_id=wake_delivery_id,
                stage="hook_failed",
                reason="unexpected_error",
            )
        print(f"pallium user_prompt_submit hook error: {exc}", file=sys.stderr)
    finally:
        if item_query_fallback is not None:
            try:
                item_query_fallback()
            except Exception:
                pass
        if item_query_worker_started and item_query_worker is not None:
            try:
                remaining = max(
                    0.0,
                    item_query_parent_deadline.deadline
                    - item_query_parent_deadline.clock()
                    - item_query_parent_deadline.reserve,
                )
                item_query_worker.join(timeout=remaining)
            except Exception:
                pass

    sys.exit(0)

if __name__ == "__main__":
    main()
