"""StopFailure hook: a turn ended on an API error, so no Stop will mark it idle."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import claude_mailbox, read_hook_input, register_claude_wake, resolve_container_ref, start_hook_deadline


def main() -> None:
    try:
        start_hook_deadline(8, host_reserve=1)
        payload = read_hook_input()
        session_id = payload.get("session_id")
        container_ref = resolve_container_ref(payload.get("cwd", "."), session_id, True, False)
        # Without this the registration stays busy and every later wake is not_eligible.
        prompt = {"prompt_id": payload["prompt_id"]} if payload.get("prompt_id") else {}
        register_claude_wake(session_id, claude_mailbox(session_id, container_ref), idle=True, **prompt)
    except Exception:
        pass
    sys.exit(0)


if __name__ == "__main__":
    main()
