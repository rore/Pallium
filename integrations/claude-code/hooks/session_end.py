"""SessionEnd hook — closes the trusted-local Claude wake capability."""
from __future__ import annotations

from common import claude_mailbox, close_claude_wake, read_hook_input, resolve_container_ref, start_hook_deadline


def main() -> None:
    try:
        start_hook_deadline(8, host_reserve=1)
        payload = read_hook_input()
        session_id = payload.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return
        cwd = payload.get("cwd", ".")
        container_ref = resolve_container_ref(cwd, session_id)
        close_claude_wake(session_id, claude_mailbox(session_id, container_ref), ending=True)
    except Exception:
        return


if __name__ == "__main__":
    main()