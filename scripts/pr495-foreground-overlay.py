"""Add comparison samples to the unchanged slow Relay load fixture in a disposable copy."""
from pathlib import Path
import sys


def replace_once(text, old, new):
    assert text.count(old) == 1, f"expected one fixture anchor: {old}"
    return text.replace(old, new)


path = Path(sys.argv[1])
text = path.read_text(encoding="utf-8")
text = replace_once(text, "        def busy_retry(call):", """\
        refusals = {"control-1": [], "burst": [], "control-2": []}
        phase = "control-1"

        def busy_retry(call):""")
text = replace_once(text, "                time.sleep(0.05)", """\
                refusals[phase].append(1)
                time.sleep(0.05)""")
text = replace_once(text, "        def foreground_cycles():", "        def foreground_cycles(limit=None):")
text = replace_once(text, "            while not stop.is_set():",
                    "            while not stop.is_set() and (limit is None or len(foreground) < limit):")
text = replace_once(text, '        _turn(client, "fg-b", "codex")\n        fg = ', """\
        def p95(values):
            return sorted(values)[(len(values) * 95 + 99) // 100 - 1] if values else None

        _turn(client, "fg-b", "codex")
        foreground_cycles(limit=40)
        control_before = foreground[:]
        foreground.clear()
        phase = "burst"
        fg = """)
text = replace_once(text, "        assert not errors, errors", """\
        assert not fg.is_alive(), "foreground worker did not finish"
        assert not errors, errors
        burst = foreground[:]
        foreground.clear()
        stop.clear()
        phase = "control-2"
        foreground_cycles(limit=40)
        control_after = foreground[:]
        foreground[:] = burst
        controls = p95(control_before), p95(control_after)
        import json
        print("foreground_metrics", json.dumps({
            "p95_control_s": controls, "p95_burst_s": p95(burst),
            "quiet_sql": quiet, "burst_s": elapsed, "foreground_cycles": len(burst),
            "burst_samples_s": burst, "control_before_samples_s": control_before,
            "control_after_samples_s": control_after,
            "retryable_503_in_retry_paths": {name: len(events) for name, events in refusals.items()},
        }))
        assert burst, "no foreground cycles during the burst"
""".rstrip())
# Begin the 20s delivery wait after the pre-burst control. Do not let the
# added control consume time from the original wait or drain budgets.
waits = '        held = [_wait(client, owner_id, token, timeout=20) for owner_id, token, _ in owners]\n        time.sleep(0.5)\n'
text = replace_once(text, waits, "")
text = replace_once(text, '        phase = "burst"\n', '        phase = "burst"\n' + waits)
path.write_text(text, encoding="utf-8")
