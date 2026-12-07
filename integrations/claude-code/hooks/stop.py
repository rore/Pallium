"""Stop hook — delivers Relay and durably ingests the last assistant turn."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import (
    RELAY_OUTPUT_BUDGET,
    RELAY_TURN_BUDGET,
    acknowledge_relay,
    build_work_trace_metadata,
    build_work_refs_metadata,
    claude_scope_move_pending,
    claude_scope_move_then_bind_idle,
    claude_wake_credentials_usable,
    fetch_confirmed_work_refs,
    derive_actor_ref,
    resolve_container_ref,
    emit_utf8,
    format_injection,
    format_relay,
    pallium_request,
    read_hook_input,
    read_turn,
    register_claude_wake,
    wake_frame_for_prompt,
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
        container_ref = resolve_container_ref(cwd, session_id, True, False)
        actor_ref = derive_actor_ref(cwd, session_id, container_ref)
        # A credentialed scope move never arms idle before the move is confirmed:
        # metadata-only move, then idle bound to the confirmed endpoint/generation.
        move = None
        if (
            isinstance(session_id, str) and session_id
            and claude_wake_credentials_usable()
            and claude_scope_move_pending(session_id, container_ref)
        ):
            move = claude_scope_move_then_bind_idle(session_id, container_ref)
        legacy = move in (None, "legacy")
        # The woken prompt's own Stop re-admits its exact frame as busy, holds busy
        # through its own pickup, and arms idle only after that pickup is known empty.
        wake_frame = wake_frame_for_prompt(session_id, payload.get("prompt_id"))
        tagged = legacy and wake_frame is not None
        if tagged:
            register_claude_wake(session_id, container_ref, idle=False, frame_id=wake_frame)
        # Only a confirmed idle registration may opt out of the server's late
        # busy stamp; otherwise keep the legacy path.
        idle_confirmed = legacy and not tagged and register_claude_wake(session_id, container_ref, idle=True) is True

        if legacy and payload.get("stop_hook_active") is not True and isinstance(session_id, str) and session_id:
            try:
                relay_scope = format_injection(
                    [], container_ref, budget_chars=RELAY_OUTPUT_BUDGET,
                    thread_ref=session_id, actor_ref=actor_ref,
                    agent_ref="claude-code", visibility="private",
                )
                raw_turn = relay_turn(
                    "claude-code", session_id, container_ref,
                    max_chars=RELAY_TURN_BUDGET, timeout=0.75, request=relay_request,
                    claude_turn_admission="none" if idle_confirmed else None,
                ) if relay_scope else {}
                turn = raw_turn or {}
                deliveries = turn.get("deliveries") if isinstance(turn, dict) else []
                remaining_count = (
                    turn.get("remaining_count") if turn.get("has_more") is True else 0
                )
                rendered, claimed = format_relay(
                    deliveries or [], budget_chars=RELAY_OUTPUT_BUDGET, remaining_count=remaining_count,
                )
                # A flagged turn left the registration idle. If busy cannot be
                # confirmed, skip emit and ACK; the claim lease returns the work.
                if rendered and (
                    not idle_confirmed
                    or register_claude_wake(session_id, container_ref, idle=False) is True
                ):
                    _emit_relay("\n\n".join((rendered, relay_scope)))
                    acknowledge_relay(
                        claimed, container_ref=container_ref,
                    )
                    raise SystemExit(2)
                picked_up_empty = isinstance(raw_turn, dict) and not rendered
            except Exception:
                picked_up_empty = False
            # A tagged Stop never arms idle on an indeterminate pickup: busy holds until a later Stop.
            if legacy and (not tagged or picked_up_empty):
                register_claude_wake(session_id, container_ref, idle=True)
        elif tagged:  # stop_hook_active: this Stop makes no pickup of its own
            register_claude_wake(session_id, container_ref, idle=True)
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
        if source_turn_id is not None:
            item_payload["source_turn_id"] = source_turn_id
        if metadata:
            item_payload["metadata"] = metadata

        pallium_request("POST", "/items", [item_payload])

    except Exception:
        print("pallium stop hook error", file=sys.stderr)

    sys.exit(0)


if __name__ == "__main__":
    main()
