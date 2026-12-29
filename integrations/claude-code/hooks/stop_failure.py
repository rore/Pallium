"""StopFailure hook: a turn ended on an API error, so no Stop will mark it idle."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import claude_prompt_generation, read_hook_input, register_claude_wake, start_hook_deadline


def main() -> None:
    try:
        start_hook_deadline(8, host_reserve=1)
        payload = read_hook_input()
        # Without this the registration stays busy and every later wake is not_eligible.
        prompt = {"prompt_id": payload["prompt_id"]} if payload.get("prompt_id") else {}
        own = claude_prompt_generation(payload.get("session_id"), payload.get("prompt_id"))
        register_claude_wake(payload.get("session_id"), idle=True, **prompt, **({} if own is None else {"after": own}))
    except Exception:
        pass
    sys.exit(0)


if __name__ == "__main__":
    main()
