"""Stop hook — delivers Relay and durably ingests the last assistant turn."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import (
    UNANSWERED,
    RELAY_OUTPUT_BUDGET,
    RELAY_TURN_BUDGET,
    acknowledge_relay,
    build_work_trace_metadata,
    build_work_refs_metadata,
    claude_wake_credentials_usable,
    fetch_confirmed_work_refs,
    derive_actor_ref,
    resolve_container_ref,
    emit_utf8,
    format_injection,
    format_relay,
    is_wake_turn,
    pallium_request,
    read_hook_input,
    read_turn,
    claude_prompt_generation,
    claude_wake_generation,
    register_claude_wake,
    recover_claude_wake_admission,
    source_turn_key,
    relay_request,
    relay_turn,

    start_hook_deadline,
    work_ref_warning,
)
CONTENT_LENGTH_GATE = 20_000


def _emit_relay(text: str) -> None:
    if not emit_utf8(text, stream=sys.stderr):
        raise OSError("hook output unavailable")


def main() -> None:
    try:
        start_hook_deadline(15, host_reserve=1)
        payload = read_hook_input()
        session_id = payload.get("session_id")
        cwd = payload.get("cwd", ".")
        transcript_path = payload.get("transcript_path", "")
        container_ref = resolve_container_ref(cwd, session_id, True)
        actor_ref = derive_actor_ref(cwd, session_id, container_ref)
        has_session = isinstance(session_id, str) and bool(session_id)
        admitted_busy = has_session and recover_claude_wake_admission(
            session_id, payload.get("prompt_id"),
        )
        # This prompt's own registration, if nothing newer registered: then the window is already busy.
        own = claude_wake_generation(session_id) if admitted_busy else (
            claude_prompt_generation(session_id, payload.get("prompt_id")) if has_session else None)
        if has_session and payload.get("stop_hook_active") is True:
            register_claude_wake(session_id, idle=True, **({} if own is None else {"after": own}))
        elif has_session:
            try:
                busy_confirmed = (
                    admitted_busy or own is not None or register_claude_wake(session_id, idle=False) is True)
                newest = claude_wake_generation(session_id) if own is None and busy_confirmed else own
                relay_scope = format_injection(
                    [], container_ref, budget_chars=RELAY_OUTPUT_BUDGET,
                    thread_ref=session_id, actor_ref=actor_ref,
                    agent_ref="claude-code", visibility="private",
                )
                turn = (
                    relay_turn(
                        "claude-code", session_id, container_ref,
                        max_chars=RELAY_TURN_BUDGET, timeout=0.75, request=relay_request,
                        register_session=False,  # Only a prompt opens or moves a mailbox.
                        claude_turn_admission="none" if busy_confirmed else None,
                    )
                ) if relay_scope else None
                deliveries = turn.get("deliveries") if isinstance(turn, dict) and "error" not in turn else None
                if isinstance(deliveries, list):
                    remaining_count = turn.get("remaining_count")
                    if (
                        not deliveries and turn.get("has_more") is False
                        and type(remaining_count) is int and remaining_count == 0
                    ):
                        register_claude_wake(session_id, idle=True, **({} if newest is None else {"after": newest}))
                    elif deliveries:
                        rendered, claimed = format_relay(
                            deliveries, budget_chars=RELAY_OUTPUT_BUDGET,
                            remaining_count=remaining_count if turn.get("has_more") is True else 0,
                        )
                        if rendered and (
                            busy_confirmed
                            or not claude_wake_credentials_usable()
                            or register_claude_wake(session_id, idle=False) is True
                        ):
                            _emit_relay("\n\n".join((rendered, relay_scope)))
                            acknowledge_relay(claimed, container_ref=container_ref)
                            raise SystemExit(2)
                elif own is not None and turn is UNANSWERED:
                    # Staying busy would refuse every later wake. The service drops a claim whose caller
                    # stopped waiting, and mail claimed for a lost answer comes back after its lease.
                    register_claude_wake(session_id, idle=True, after=own, unanswered=True)
            except Exception:
                pass
        requested_source_turn_id = source_turn_key(payload.get("prompt_id"))
        current_message = payload.get("last_assistant_message")
        source_turn_id = None
        turn_data = None
        if requested_source_turn_id is not None and isinstance(current_message, str) and current_message.strip():
            # Claude documents that transcript_path may lag at Stop. Only the
            # current Stop payload can safely supply text for this prompt key.
            source_turn_id = requested_source_turn_id
            content = current_message
        else:
            # Preserve legacy transcript capture, but never associate it with a
            # prompt key when current-output evidence is unavailable.
            if not transcript_path:
                return
            turn_data = read_turn(transcript_path)
            if not turn_data:
                return
            if not turn_data.assistant_text and not turn_data.tool_calls:
                return
            content = turn_data.assistant_text
        if len(content) > CONTENT_LENGTH_GATE:
            return

        confirmed_refs, work_refs_status = (
            fetch_confirmed_work_refs("claude-code", session_id, container_ref)
            if isinstance(session_id, str) and session_id
            else ([], None)
        )
        metadata = build_work_refs_metadata(
            cwd, payload.get("pallium_work_refs"),
            confirmed_refs=confirmed_refs, relay_status=work_refs_status,
        )
        warning = work_ref_warning(metadata)
        if warning:
            print(warning, file=sys.stderr)
        work_trace_meta = build_work_trace_metadata(turn_data) if turn_data is not None else None
        if work_trace_meta:
            metadata["agent_work_trace_turn"] = work_trace_meta
            metadata["cwd"] = cwd

        item_payload = {
            "source_type": "claude-code",
            "source_id": f"cc-{uuid.uuid4().hex[:12]}",
            "content_type": "text/plain",
            "content": content,
            "role": "assistant",
            "agent_ref": "claude-code",
            "container_ref": container_ref,
            "thread_ref": session_id,
            "actor_ref": actor_ref,
            "visibility": "private",
            "artifact_kind": "message",
        }
        if source_turn_id is not None and not is_wake_turn(session_id, source_turn_id, container_ref):
            item_payload["source_turn_id"] = source_turn_id
        if metadata:
            item_payload["metadata"] = metadata

        pallium_request("POST", "/items", [item_payload])

    except Exception:
        print("pallium stop hook error", file=sys.stderr)

    sys.exit(0)


if __name__ == "__main__":
    main()
