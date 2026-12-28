"""SessionEnd hook — closes the trusted-local Claude wake capability."""
from __future__ import annotations

from common import close_claude_wake, read_hook_input, start_hook_deadline


def main() -> None:
    try:
        start_hook_deadline(8, host_reserve=1)
        payload = read_hook_input()
        session_id = payload.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return
        close_claude_wake(session_id, ending=True)
    except Exception:
        return


if __name__ == "__main__":
    main()