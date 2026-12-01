"""UserPromptSubmit hook — delivers Relay, ingests the prompt, and injects memory."""

from __future__ import annotations

import re
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import (
    RELAY_OUTPUT_BUDGET,
    RELAY_TURN_BUDGET,
    acknowledge_relay,
    check_dedup,
    close_claude_wake,
    complete_relay_closes,
    derive_actor_ref,
    resolve_container_ref,
    emit_utf8,
    format_injection,
    format_relay,
    get_pending_relay_close_batch,
    pallium_request,
    read_hook_input,
    relay_request,
    relay_turn,

    build_work_refs_metadata,
    structural_work_refs_payload,
    confirmed_registry_work_refs,
    discover_work_refs,
    injected_work_ref,
    work_ref_warning,
    register_claude_wake,
    relay_name_snapshot,
    start_hook_deadline,
    source_turn_key,
)

_IDE_TAG_RE = re.compile(
    r"<ide_(?:opened_file|selection)>.*?</ide_(?:opened_file|selection)>",
    re.DOTALL,
)

_LEGACY_WAKE_NOTICE = "Pallium Relay wake notice: new messages available."
# Must match app/claude_wake_transport.py _wake_frame(); a cross-check test guards drift.
_WAKE_NOTICE_RE = re.compile(r"Pallium Relay wake notice: new messages available\. \[pallium-wake:v1:([0-9a-f]{32})\]")

def _strip_ide_context(text: str) -> str:
    return _IDE_TAG_RE.sub("", text).strip()

def main() -> None:
    try:
        start_hook_deadline(8, host_reserve=1)
        payload = read_hook_input()
        session_id = payload.get("session_id")
        cwd = payload.get("cwd", ".")
        prompt = payload.get("prompt", "")
        has_session = isinstance(session_id, str) and bool(session_id)
        container_ref = resolve_container_ref(cwd, session_id if has_session else None, True, False)
        actor_ref = derive_actor_ref(cwd, session_id, container_ref)
        # Registration is intent-fenced, so a delayed one can never overwrite this turn's Stop.
        # Once the intent is published the turn below never asks for an unfenced busy stamp, even
        # when the response is lost: the request may still apply, and a stamp could land after Stop.
        # Without a published intent the server has nothing newer than an earlier Stop, so the turn
        # forwards no frame and asks for the busy stamp instead (fail closed).
        published = has_session and register_claude_wake(session_id, container_ref, idle=False) is not None
        pending_closes, close_generation = get_pending_relay_close_batch(
            session_id if has_session else None
        )

        if not isinstance(prompt, str) or not prompt or prompt.startswith("/"):
            return
        marked_wake = _WAKE_NOTICE_RE.fullmatch(prompt)
        internal_wake = prompt == _LEGACY_WAKE_NOTICE or marked_wake is not None
        source_turn_id = source_turn_key(payload.get("prompt_id"))
        if not internal_wake and session_id and not (has_session and source_turn_id) and check_dedup(
            prompt, session_id
        ):
            return
        if pending_closes:
            completed = []
            for previous_container in pending_closes:
                if previous_container == container_ref:
                    continue
                wake_closed = close_claude_wake(session_id, previous_container)
                if wake_closed:
                    completed.append(previous_container)
            complete_relay_closes(session_id, completed, close_generation)
        content = _strip_ide_context(prompt)
        if not content:
            return

        discovery = discover_work_refs(cwd)
        current_work_ref = injected_work_ref(discovery)
        deliveries = []
        rendered_deliveries = []
        relay_output = ""
        relay_response = None
        confirmed_refs = []
        work_refs_status = None
        relay_scope = format_injection(
            [], container_ref, budget_chars=RELAY_OUTPUT_BUDGET,
            thread_ref=session_id, actor_ref=actor_ref,
            agent_ref="claude-code", visibility="private", work_ref=current_work_ref,
        ) if has_session else ""
        if relay_scope:
            work_refs_status = "unavailable"
            relay_response = relay_turn("claude-code", session_id, container_ref, max_chars=RELAY_TURN_BUDGET, structural_work_refs=structural_work_refs_payload(container_ref, discovery, cwd), timeout=0.75, request=relay_request, claude_turn_admission="none" if published else None, claude_wake_frame_id=marked_wake.group(1) if marked_wake and published else None)
            relay_response = relay_response or {}
            confirmed_refs = confirmed_registry_work_refs(relay_response)
            candidate_status = relay_response.get("structural_work_refs_status")
            if candidate_status in {"complete", "unavailable"}:
                work_refs_status = candidate_status
            deliveries = relay_response.get("deliveries") or []
            relay_output, rendered_deliveries = format_relay(
                deliveries,
                budget_chars=RELAY_OUTPUT_BUDGET,
                remaining_count=(
                    relay_response.get("remaining_count")
                    if relay_response.get("has_more") is True else 0
                ),
            )

        relay_attribution_state, relay_name = relay_name_snapshot(relay_response)

        # Preserve the start snapshot when delivery exits ingestion or retrieval
        # skips a short prompt; no content or role attribution is inferred later.
        if not internal_wake and has_session and source_turn_id is not None and content and (
            rendered_deliveries or len(content) < 20
        ):
            pallium_request("POST", "/items", [{
                "source_type": "claude-code",
                "source_id": f"cc-{uuid.uuid4().hex[:12]}",
                "content_type": "text/plain",
                "content": content,
                "role": "user",
                "agent_ref": "claude-code",
                "container_ref": container_ref,
                "thread_ref": session_id,
                "actor_ref": actor_ref,
                "visibility": "private",
                "artifact_kind": "message",
                "source_turn_id": source_turn_id,
                "relay_name": relay_name,
                "relay_attribution_state": relay_attribution_state,
            }])

        if rendered_deliveries:
            if not emit_utf8("\n\n".join((relay_output, relay_scope))):
                return
            acknowledge_relay(rendered_deliveries, container_ref=container_ref)
            sys.exit(0)
        if internal_wake:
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
            agent_ref="claude-code", visibility="private", work_ref=current_work_ref,
        ) if has_session else ""
        if len(content) >= 20:
            query_text = content[:500]
            response = pallium_request("POST", "/item-and-query", {
                "source_type": "claude-code",
                "source_id": f"cc-{uuid.uuid4().hex[:12]}",
                "content_type": "text/plain",
                "content": content,
                "role": "user",
                "agent_ref": "claude-code",
                "container_ref": container_ref,
                "thread_ref": session_id,
                "actor_ref": actor_ref,
                "visibility": "private",
                "artifact_kind": "message",
                "source_turn_id": source_turn_id,
                "relay_name": relay_name,
                "relay_attribution_state": relay_attribution_state,
                "query_text": query_text,
                "query_limit": 5,
                "query_actor_ref": actor_ref,
                "query_trigger_origin": "user_prompt_submit",
                "metadata": work_refs_metadata,
            })
            if response:
                if isinstance(response.get("work_ref_metadata"), dict):
                    warning = work_ref_warning(response["work_ref_metadata"])
                    memory_budget = min(
                        2400,
                        max(
                            0,
                            4000
                            - len(relay_output)
                            - len(warning)
                            - separator,
                        ),
                    )
                memory_output = format_injection(
                    response.get("injectable_blocks", []),
                    container_ref,
                    budget_chars=memory_budget,
                    thread_ref=session_id,
                    actor_ref=actor_ref,
                    agent_ref="claude-code",
                    visibility="private",
                    work_ref=current_work_ref,
                    request_source_item_id=response.get("source_item_id"),
                )

        output = "\n\n".join(part for part in (relay_output, memory_output, warning) if part)
        if output and emit_utf8(output):
            if relay_output:
                acknowledge_relay(
                    rendered_deliveries, container_ref=container_ref
                )
    except Exception as exc:
        print(f"pallium user_prompt_submit hook error: {exc}", file=sys.stderr)

    sys.exit(0)

if __name__ == "__main__":
    main()
