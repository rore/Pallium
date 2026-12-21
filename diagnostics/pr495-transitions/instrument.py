"""Apply the same observation-only test overlay to either pinned tree."""

import argparse
import shutil
from pathlib import Path
from textwrap import dedent, indent


def insert_after(source, marker, addition):
    return replace_once(source, marker, marker + addition)


def replace_once(source, marker, replacement):
    if source.count(marker) != 1:
        raise ValueError(f"Expected one insertion point: {marker!r}")
    return source.replace(marker, replacement, 1)


def codex(source):
    start = source.index("def _hook_runner(")
    end = source.index("    return run\n", start)
    helper = source[start:end]
    helper = insert_after(
        helper, "    refusals = []\n",
        '    from relay_transition_observer import record\n',
    )
    helper = insert_after(
        helper, "        response = http.request(method, path, json=body)\n",
        '        record("hook_http_response", path=path, status=response.status_code)\n',
    )
    helper = replace_once(
        helper, "        return response.json()\n",
        '''        result = response.json()
        if path == "/relay/turn":
            record("claim_response", rows=[
                {"exact": row["delivery_id"] == run.expected_delivery, "attempts": row["attempts"]}
                for row in result.get("deliveries", [])
            ])
        return result
''',
    )
    helper = insert_after(
        helper, '        events.append(("emit", event, text))\n',
        '        record("emit", exact=bool(run.expected_payload and run.expected_payload in text))\n',
    )
    helper = insert_after(
        helper, '                ack_responses.append({"error_class": type(error).__name__[:64]})\n',
        '                record("ack_exception", error=type(error).__name__, exact=delivery["delivery_id"] == run.expected_delivery)\n',
    )
    helper = insert_after(
        helper, '            ack_responses.append({"status": response.status_code})\n',
        '''            record("ack_response", status=response.status_code,
                   exact=delivery["delivery_id"] == run.expected_delivery,
                   delivered=response.status_code == 200 and response.json()["state"] == "delivered")
''',
    )
    helper = replace_once(
        helper, '    def run(prompt="natural resume"):\n',
        '''    original_turn = hook.relay_turn
    def observed_turn(*args, **kwargs):
        record("claim_start", budget_ms=round(kwargs["timeout"] * 1000))
        return original_turn(*args, **kwargs)
    monkeypatch.setattr(hook, "relay_turn", observed_turn)
    original_format = hook.format_injection
    def observed_format(*args, **kwargs):
        result = original_format(*args, **kwargs)
        record("scope_prepared", hook_age_ms=round((time.monotonic() - hook._HOOK_STARTED_AT) * 1000),
               remaining_ms=round(hook._common.remaining_safe_time() * 1000), rendered=bool(result))
        return result
    monkeypatch.setattr(hook, "format_injection", observed_format)
    def run(prompt="natural resume"):
        record("callback")
''',
    )
    helper = insert_after(
        helper, "        assert exited.value.code == 0\n",
        '''        record("callback_finished")
    run.expected_delivery = run.expected_payload = None
''',
    )
    source = source[:start] + helper + source[end:]
    start = source.index("async def test_accepted_mcp_worker_recovers_pending_http_wake_after_idle_retirement(")
    end = source.index("\n\n@pytest.mark.asyncio", start)
    target = source[start:end]
    target = insert_after(
        target, "    from app.mcp import codex_desktop_bridge as lifecycle\n",
        "    from relay_transition_observer import record\n",
    )
    target = insert_after(
        target, "                desktop.on_owner = on_owner\n",
        '''                hook.expected_delivery, hook.expected_payload = delivery_id, payload
                record("cycle", number=cycle)
''',
    )
    target = insert_after(
        target, '                delivered, = http.get(f"/relay/messages/{message_id}", params=SCOPE).json()["deliveries"]\n',
        '''                record("status_read", exact=delivered["delivery_id"] == delivery_id,
                       state=delivered["state"], attempts=delivered["attempts"])
''',
    )
    return source[:start] + target + source[end:]


_CLAUDE_OBSERVER = dedent('''
    from functools import wraps

    from app import claude_wake as wake
    from relay_transition_observer import record

    subject = None

    def observe(owner, name, summarize, before=None):
        original = getattr(owner, name)

        @wraps(original)
        def wrapped(*args, **kwargs):
            if before is not None:
                record(before, exact=kwargs.get("delivery_id") == subject and subject is not None)
            try:
                result = original(*args, **kwargs)
            except Exception as error:
                record(name, error=type(error).__name__)
                raise
            record(name, **summarize(result, kwargs))
            return result

        monkeypatch.setattr(owner, name, wrapped)

    observe(h.registry, "recovery_candidates",
            lambda result, _: {"states": [item["state"] for item in result]})
    observe(h.relay, "pending_candidate",
            lambda result, kwargs: {
                "specific": kwargs.get("delivery_id") is not None,
                "exact": isinstance(result, dict) and result.get("delivery_id") == subject,
                "state": result.get("state") if isinstance(result, dict) else None,
            })
    observe(wake, "schedule_claude_relay_wake",
            lambda result, _: {"worker_started": result is not None})
    emit_trace = wake._emit_trace
    def observe_schedule_trace(callback, attempt_id, delivery_id, endpoint_id, stage, outcome=None):
        record("schedule_trace", disposition=stage, exact=delivery_id == subject)
        return emit_trace(callback, attempt_id, delivery_id, endpoint_id, stage, outcome)
    monkeypatch.setattr(wake, "_emit_trace", observe_schedule_trace)
    observe(h.registry, "attempt",
            lambda result, kwargs: {
                "exact": kwargs.get("delivery_id") == subject and subject is not None,
                "outcome": result.outcome,
                "reason": result.reason,
            }, before="attempt_start")
    observe(wake, "claude_wake_transport", lambda result, _: {"accepted": result is True},
            before="transport_entry")
''')


def claude(source):
    source = replace_once(
        source, "    recover_claude_relay_wakes(h.registry, h.relay)\n    assert h.woke.wait(timeout=5)\n",
        '''    recover_claude_relay_wakes(h.registry, h.relay)
    from relay_transition_observer import record
    record("transport_wait_start")
    try:
        assert h.woke.wait(timeout=5)
    finally:
        record("transport_wait_end")
''',
    )
    start = source.index("def test_slow_move_answer_still_arms_bound_idle(")
    end = source.index("\n\ndef ", start + 1)
    target = source[start:end]
    target = target.replace("harness) -> None:", "harness, monkeypatch) -> None:", 1)
    target = insert_after(target, "    h = harness\n", indent(_CLAUDE_OBSERVER, "    "))
    target = replace_once(target, "    h.send()\n", '    subject = h.send()\n    record("sent")\n')
    target = insert_after(
        target, '    assert len(h.turns) == 1 and _state(h.registry) == "idle"\n',
        '    record("stop_idle", turn_statuses=h.turn_statuses)\n',
    )
    return source[:start] + target + source[end:]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("tree", type=Path)
    parser.add_argument("target", choices=["codex", "claude"])
    args = parser.parse_args()
    test_name, edit = {
        "codex": ("test_codex_retained_wake.py", codex),
        "claude": ("test_claude_wake_scope_move.py", claude),
    }[args.target]
    test = args.tree / "tests" / test_name
    updated = edit(test.read_text(encoding="utf-8"))
    compile(updated, str(test), "exec")
    test.write_text(updated, encoding="utf-8", newline="\n")
    shutil.copyfile(Path(__file__).with_name("relay_transition_observer.py"),
                    args.tree / "relay_transition_observer.py")


if __name__ == "__main__":
    main()
