"""Validate and print only the exact acquisition samples from a diagnostic arm."""

import json
from pathlib import Path
import sys
from xml.etree import ElementTree


EXPECTED = {
    ("tests.test_app_trace_lifecycle", "test_http_trace_rejection_reason_preserves_receipts_and_privacy[True-closed]"),
    ("tests.test_claude_wake_scope_move", "test_move_time_stop_arms_bound_idle_and_wake_delivers_once[sent_after_stop-after]"),
    ("tests.test_hermes_mcp", "test_bridge_unusable_transport_recovers_for_next_call_e2e[eof]"),
}

seen = set()
for case in ElementTree.parse(Path(sys.argv[1])).iter("testcase"):
    target = case.get("classname"), case.get("name")
    if target not in EXPECTED:
        continue
    prop = case.find("./properties/property[@name='relay_acquisition_samples']")
    if target in seen or prop is None:
        raise SystemExit(f"Duplicate or missing timing for {target}")
    samples = json.loads(prop.get("value"))
    rows = ([samples["slowest_success"]] if "slowest_success" in samples else []) + samples.get("refusals", [])
    if not rows or len(samples.get("refusals", [])) > 4:
        raise SystemExit(f"Missing or unbounded timing for {target}")
    for row in rows:
        for key in ("gc_completed_same_thread", "gc_completed_other_thread"):
            if type(row.get(key)) is not int or row[key] < 0:
                raise SystemExit(f"Missing GC timing for {target}")
        if row.get("split_timing") is None:
            raise SystemExit(f"Missing split timing for {target}")
    outcome = next((tag for tag in ("failure", "error", "skipped") if case.find(tag) is not None), "passed")
    print("acquisition comparison:", json.dumps({"target": target[1], "outcome": outcome, **samples}, sort_keys=True))
    seen.add(target)

if seen != EXPECTED:
    raise SystemExit(f"Missing exact target(s): {sorted(EXPECTED - seen)}")
