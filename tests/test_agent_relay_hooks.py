from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_relay_exact_claim_e2e import exact_client


ROOT = Path(__file__).resolve().parents[1]
DELIVERY = {
    "delivery_id": "relay-delivery-1",
    "claim_token": "relay-claim-1",
    "message_id": "relay-message-1",
    "sender_runtime": "claude-code",
    "sender_session_ref": "sender-session",
    "recipient": "codex:target",
    "payload": "Review the migration before editing.",
    "redacted": False,
    "in_reply_to": None,
    "created_at": "2026-08-25T10:00:00+00:00",
    "expires_at": "2026-08-26T10:00:00+00:00",
}


TURN_SESSION = {
    "endpoint_id": "relay-session-test",
    "container_ref": "git:example/repo",
    "scope_generation": 0,
}


def _intercept_blocked_wake_exit(monkeypatch, hook):
    exits = []

    def exit_blocked():
        exits.append(2)
        raise SystemExit(2)

    monkeypatch.setattr(hook, "_exit_blocked_wake", exit_blocked)
    return exits


def _turn_response(deliveries=(), *, has_more=False, remaining_count=0, **session):
    return {
        "deliveries": list(deliveries),
        "has_more": has_more,
        "remaining_count": remaining_count,
        "session": {**TURN_SESSION, **session},
    }


@pytest.fixture
def batch_hook(exact_client, monkeypatch, tmp_path):
    from urllib.parse import urlsplit
    from tests.test_relay_exact_claim_e2e import SCOPE

    client, storage = exact_client
    hook = _load("codex_batch_prompt", "integrations/codex/hooks/user_prompt_submit.py")
    common = hook._common
    assert Path(hook.__file__).resolve() == ROOT / "integrations/codex/hooks/user_prompt_submit.py"
    assert Path(common.__file__).resolve() == ROOT / "integrations/codex/hooks/common.py"
    monkeypatch.setattr(common, "STATE_DIR", tmp_path / "hook-state")
    monkeypatch.setattr(common, "SESSIONS_DIR", tmp_path / "hook-state" / "sessions")
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: SCOPE["container_ref"])
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "discover_work_refs", lambda *_: None)
    monkeypatch.setattr(hook, "structural_work_refs_payload", lambda *_: None)
    monkeypatch.setattr(hook, "record_codex_hook_execution", lambda **_: False)
    monkeypatch.setattr(hook, "record_codex_wake_event", lambda **_: False)
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_: ([], 0))
    monkeypatch.setattr(hook, "pallium_request", lambda *_a, **_k: pytest.fail("batch must precede memory"))
    _intercept_blocked_wake_exit(monkeypatch, hook)
    state = SimpleNamespace(client=client, storage=storage, hook=hook, common=common,
                            outputs=[], calls=[], turns=[], ack_count=0, ack_cutoff=None,
                            omit_trigger=False, emit_failure=False, on_emit=None, transform_turn=None)

    class Response:
        def __init__(self, value):
            self.raw = json.dumps(value, ensure_ascii=True).encode("utf-8")
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return False
        def read(self):
            return self.raw

    def urlopen(request, *, timeout):
        url = urlsplit(request.full_url)
        path = url.path + ("?" + url.query if url.query else "")
        body = json.loads(request.data) if request.data else None
        state.calls.append((request.get_method(), path, body, timeout))
        assert path.startswith("/relay/"), path
        if path == "/relay/deliveries/ack":
            state.ack_count += 1
            if state.ack_cutoff is not None and state.ack_count > state.ack_cutoff:
                return Response({})
        response = client.request(request.get_method(), path, json=body)
        assert response.status_code == 200, response.text
        value = response.json()
        if path == "/relay/turn":
            state.turns.append(value)
            if state.omit_trigger:
                value = {**value, "deliveries": value["deliveries"][1:]}
            if state.transform_turn is not None:
                value = state.transform_turn(value)
        return Response(value)

    monkeypatch.setattr(common, "_urlopen", urlopen)

    def emit(text, _event):
        if state.emit_failure:
            raise OSError("controlled output flush failure")
        state.outputs.append(text)
        if state.on_emit is not None:
            state.on_emit()

    monkeypatch.setattr(hook, "emit_context", emit)

    def restart():
        nonlocal hook, common
        previous_hook, previous_common = hook, common
        hook = _load("codex_batch_prompt_restart", "integrations/codex/hooks/user_prompt_submit.py")
        common = hook._common
        for name in ("resolve_container_ref", "derive_actor_ref", "discover_work_refs",
                     "structural_work_refs_payload", "record_codex_hook_execution",
                     "record_codex_wake_event", "get_pending_relay_close_batch",
                     "pallium_request", "_exit_blocked_wake", "emit_context"):
            monkeypatch.setattr(hook, name, getattr(previous_hook, name))
        for name in ("STATE_DIR", "SESSIONS_DIR", "_urlopen"):
            monkeypatch.setattr(common, name, getattr(previous_common, name))
        state.hook, state.common = hook, common

    def run(prompt="hi"):
        monkeypatch.setattr(hook, "read_hook_input", lambda: {
            "cwd": str(tmp_path), "session_id": "target", "prompt": prompt,
        })
        hook._HOOK_STARTED_AT = time.monotonic()
        with pytest.raises(SystemExit) as finished:
            hook.main()
        return finished.value.code

    state.run = run
    state.restart = restart
    return state


@pytest.mark.parametrize("exact_wake", [False, True])
def test_codex_prompt_batches_27_messages_through_real_http_and_ack(batch_hook, exact_wake):
    from app.codex_wake import _wake_prompt
    from tests.test_relay_exact_claim_e2e import send, status

    state = batch_hook
    messages = [send(state.client, payload=f"finding {index} → 你好 " + "界" * 1800) for index in range(27)]
    lengths = {item["message_id"]: len(f"finding {index} → 你好 " + "界" * 1800)
               for index, item in enumerate(messages)}
    pending = list(messages)
    for expected_count in (8, 8, 8, 3):
        trigger = pending[-1] if exact_wake else pending[0]
        expected = ([trigger, *pending[:-1]] if exact_wake else pending)[:expected_count]
        prompt = _wake_prompt(trigger["deliveries"][0]["delivery_id"]) if exact_wake else "hi"
        assert state.run(prompt) == 0
        turn = state.turns[-1]
        assert [row["message_id"] for row in turn["deliveries"]] == [item["message_id"] for item in expected]
        relay_text, scope = state.outputs[-1].rsplit("\n\n", 1)
        assert relay_text.count("[Pallium Relay message from ") == expected_count
        assert len(relay_text) <= state.hook.RELAY_BATCH_OUTPUT_BUDGET
        assert len(state.outputs[-1].encode("utf-8")) <= state.hook.RELAY_CONTEXT_MAX_BYTES
        assert len(scope) <= state.common.RELAY_OUTPUT_BUDGET == 2400
        assert all(status(state.client, item)["state"] == "delivered" for item in expected)
        assert all(row["payload_total_chars"] == lengths[row["message_id"]] for row in turn["deliveries"])
        assert "claim_token:" not in relay_text and "relay-claim-" not in relay_text
        pending = [item for item in pending if item not in expected]
        assert turn["remaining_count"] == len(pending)
        assert (f"[Relay: {len(pending)} more; Pallium continues.]" in relay_text) is bool(pending)
    assert state.ack_count == 27 and len(state.outputs) == 4
    turn_requests = [body for _, path, body, _ in state.calls if path == "/relay/turn"]
    assert all(body["max_messages"] == 8 and body["max_chars"] == 11960 for body in turn_requests)


@pytest.mark.parametrize("failure", ["emit", "missing_trigger", "partial_ack"])
def test_codex_batch_failure_preserves_unacknowledged_lease_recovery(batch_hook, failure):
    from datetime import datetime, timedelta, timezone
    from app.codex_wake import _wake_prompt
    from storage.sqlite_schema import RelayDeliveryRecord
    from tests.test_relay_exact_claim_e2e import send, status

    state = batch_hook
    messages = [send(state.client, payload=f"finding {index}") for index in range(8)]
    trigger = messages[-1]
    ordered = [trigger, *messages[:-1]]
    state.emit_failure = failure == "emit"
    state.omit_trigger = failure == "missing_trigger"
    state.ack_cutoff = 1 if failure == "partial_ack" else None
    assert state.run(_wake_prompt(trigger["deliveries"][0]["delivery_id"])) == (0 if failure == "partial_ack" else 2)
    assert len(state.outputs) == (1 if failure == "partial_ack" else 0)
    assert state.ack_count == (8 if failure == "partial_ack" else 0)
    for item in messages:
        expected = "delivered" if failure == "partial_ack" and item is trigger else "claimed"
        assert (status(state.client, item)["state"], status(state.client, item)["attempts"]) == (expected, 1)

    with state.storage._relay_session_factory.begin() as db:
        for item in messages:
            row = db.get(RelayDeliveryRecord, item["deliveries"][0]["delivery_id"])
            if row.state == "claimed":
                row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    state.emit_failure = state.omit_trigger = False
    state.ack_cutoff = None
    state.restart()
    assert state.run() == 0
    assert all(status(state.client, item)["state"] == "delivered" for item in messages)
    assert all(status(state.client, item)["attempts"] == (1 if item is trigger and failure == "partial_ack" else 2)
               for item in ordered)
    assert "possible_redelivery: true" in state.outputs[-1]


def test_codex_batch_arrival_after_selection_waits_for_a_fresh_hook(batch_hook):
    from app.codex_wake import _wake_prompt
    from tests.test_relay_exact_claim_e2e import send, status

    state = batch_hook
    messages = [send(state.client) for _ in range(8)]
    arrived = []
    state.on_emit = lambda: arrived.append(send(state.client, payload="new arrival"))
    anchor = messages[-1]["deliveries"][0]["delivery_id"]
    assert state.run(_wake_prompt(anchor)) == 0
    assert state.turns[-1]["remaining_count"] == 0  # Count at selection, before the later send.
    assert (status(state.client, arrived[0])["state"], status(state.client, arrived[0])["attempts"]) == ("pending", 0)
    state.on_emit = None
    outputs, acknowledgments = len(state.outputs), state.ack_count
    assert state.run(_wake_prompt(anchor)) == 0
    assert len(state.outputs) == outputs and state.ack_count == acknowledgments
    assert status(state.client, arrived[0])["state"] == "pending"
    assert state.run() == 0 and status(state.client, arrived[0])["state"] == "delivered"


@pytest.mark.parametrize("count", [0, 1, 8, 9])
def test_codex_batch_count_boundaries_keep_unselected_deliveries_pending(batch_hook, count):
    from tests.test_relay_exact_claim_e2e import send, status
    state = batch_hook
    messages = [send(state.client, payload=f"short finding {index}") for index in range(count)]
    assert state.run(state.hook.RELAY_WAKE_PROMPT) == 0
    expected = min(count, 8)
    assert state.ack_count == expected and len(state.outputs) == bool(expected)
    assert all(status(state.client, message)["state"] == ("delivered" if index < 8 else "pending")
               for index, message in enumerate(messages))
    if expected:
        packet = state.outputs[-1]
        assert packet.count("[Pallium Relay message from ") == expected
        assert len(packet.encode("utf-8")) <= 10000
        assert ("[Relay: 1 more; Pallium continues.]" in packet) == (count == 9)
    requests = [body for _, path, body, _ in state.calls if path == "/relay/turn"]
    assert requests[-1]["max_messages"] == 8 and requests[-1]["max_chars"] == 11960


@pytest.mark.parametrize("alphabet", ["x", "界", "😀"])
@pytest.mark.parametrize("boundary_delta", [0, -1])
def test_codex_batch_packet_boundary_keeps_paging_views_private(batch_hook, monkeypatch, alphabet, boundary_delta):
    import re
    from app.codex_wake import _wake_prompt
    from tests.test_relay_exact_claim_e2e import SCOPE, send, status
    state = batch_hook
    payload = alphabet * 2000
    message = send(state.client, payload=payload)
    original = []
    def boundary(response):
        row = response["deliveries"][0]
        original.append(dict(row))
        scope = state.hook.format_injection(
            [], SCOPE["container_ref"], budget_chars=2400, thread_ref="target",
            actor_ref="actor", agent_ref="codex", visibility="private", work_ref=None,
        )
        text, _ = state.hook.format_relay([row])
        state.hook.RELAY_CONTEXT_MAX_BYTES = len((text + "\n\n" + scope).encode("utf-8")) + boundary_delta
        return response
    state.transform_turn = boundary
    acknowledged = []
    acknowledge = state.hook.acknowledge_relay
    def observe_ack(deliveries, **kwargs):
        acknowledged.extend(dict(row) for row in deliveries)
        return acknowledge(deliveries, **kwargs)
    monkeypatch.setattr(state.hook, "acknowledge_relay", observe_ack)
    assert state.run(_wake_prompt(message["deliveries"][0]["delivery_id"])) == 0
    packet = state.outputs[-1]
    assert len(packet.encode("utf-8")) <= state.hook.RELAY_CONTEXT_MAX_BYTES
    assert acknowledged == original == state.turns[-1]["deliveries"]
    assert status(state.client, message)["state"] == "delivered"
    offsets = re.findall(r'pallium_relay_status\(message_id="[^"]+", offset=(\d+)\)', packet)
    if boundary_delta == 0:
        assert not offsets and payload in packet
    else:
        assert len(offsets) == 1
        offset = int(offsets[0])
        assert 0 < offset < len(payload) and payload[:offset] in packet
        page = state.client.get(f"/relay/messages/{message['message_id']}", params={
            **SCOPE, "offset": offset, "page_size": len(payload),
        })
        assert page.status_code == 200, page.text
        assert payload[:offset] + page.json()["payload"] == payload


@pytest.mark.parametrize("position,count", [(0, 8), (3, 8), (7, 8), (7, 9)])
def test_codex_batch_preserves_trigger_when_envelopes_force_omission(batch_hook, position, count):
    from app.codex_wake import _wake_prompt
    from tests.test_relay_exact_claim_e2e import send, status
    state = batch_hook
    messages = [send(state.client, payload=f"finding {index}") for index in range(count)]
    trigger = messages[-1]["deliveries"][0]["delivery_id"]
    def reorder(response):
        rows = list(response["deliveries"])
        exact = next(row for row in rows if row["delivery_id"] == trigger)
        rows.remove(exact)
        rows.insert(position, exact)
        return {**response, "deliveries": rows}
    state.transform_turn = reorder
    state.hook.RELAY_CONTEXT_MAX_BYTES = 2500
    assert state.run(_wake_prompt(trigger)) == 0
    packet = state.outputs[-1]
    assert trigger in packet and len(packet.encode("utf-8")) <= 2500
    emitted = [message for message in messages if message["deliveries"][0]["delivery_id"] in packet]
    assert 0 < len(emitted) < 8
    assert f"[Relay: {count - len(emitted)} more; Pallium continues.]" in packet
    assert state.ack_count == len(emitted)
    selected_ids = {row["message_id"] for row in state.turns[-1]["deliveries"]}
    for message in messages:
        expected = ("delivered" if message in emitted else
                    "claimed" if message["message_id"] in selected_ids else "pending")
        assert status(state.client, message)["state"] == expected


def test_codex_batch_legacy_overflow_is_omitted_without_invented_paging(batch_hook):
    from app.codex_wake import _wake_prompt
    from tests.test_relay_exact_claim_e2e import send, status
    state = batch_hook
    messages = [send(state.client, payload="large legacy " + "界" * 4000), send(state.client, payload="exact small trigger")]
    trigger = messages[-1]["deliveries"][0]["delivery_id"]
    def legacy(response):
        rows = [dict(row) for row in response["deliveries"]]
        for row in rows:
            for key in ("payload_offset", "payload_total_chars", "content_truncated", "next_offset"):
                row.pop(key, None)
            if row["delivery_id"] != trigger:
                row["payload"] = "large legacy " + "界" * 4000
        return {**response, "deliveries": rows}
    state.transform_turn = legacy
    assert state.run(_wake_prompt(trigger)) == 0
    packet = state.outputs[-1]
    assert "exact small trigger" in packet and "large legacy" not in packet
    assert "pallium_relay_status(" not in packet
    assert "[Relay: 1 more; Pallium continues.]" in packet
    assert state.ack_count == 1
    assert status(state.client, messages[0])["state"] == "claimed"
    assert status(state.client, messages[1])["state"] == "delivered"


@pytest.mark.parametrize("fault", ["offset", "total", "next", "truncated", "utf8", "missing"])
def test_codex_batch_invalid_exact_view_blocks_without_sibling_ack(batch_hook, monkeypatch, fault):
    from app.codex_wake import _wake_prompt
    from tests.test_relay_exact_claim_e2e import send, status
    state = batch_hook
    messages = [send(state.client, payload=f"finding {index}") for index in range(2)]
    trigger = messages[-1]["deliveries"][0]["delivery_id"]
    def corrupt(response):
        rows = [dict(row) for row in response["deliveries"]]
        row = next(row for row in rows if row["delivery_id"] == trigger)
        if fault == "missing":
            rows.remove(row)
        else:
            key, value = {"offset": ("payload_offset", 1), "total": ("payload_total_chars", 0),
                          "next": ("next_offset", 1), "truncated": ("content_truncated", "false"),
                          "utf8": ("payload", "\ud800")}[fault]
            row[key] = value
            if fault == "utf8":
                row["payload_total_chars"] = 1
        return {**response, "deliveries": rows}
    state.transform_turn = corrupt
    assert state.run(_wake_prompt(trigger)) == 2
    assert state.outputs == [] and state.ack_count == 0
    assert all(status(state.client, message)["state"] == "claimed" for message in messages)


def test_codex_batch_unfittable_exact_envelope_blocks_without_ack(batch_hook):
    from app.codex_wake import _wake_prompt
    from tests.test_relay_exact_claim_e2e import send, status
    state = batch_hook
    message = send(state.client)
    state.hook.RELAY_CONTEXT_MAX_BYTES = 1
    assert state.run(_wake_prompt(message["deliveries"][0]["delivery_id"])) == 2
    assert state.outputs == [] and state.ack_count == 0
    assert status(state.client, message)["state"] == "claimed"


def test_codex_batch_callback_preserves_intermediate_request_and_installed_signature(batch_hook, monkeypatch):
    from tests.test_relay_exact_claim_e2e import send, status
    state = batch_hook
    message = send(state.client)
    real_turn, real_request = state.hook.relay_turn, state.hook.relay_request
    intermediate = {"runtime": "codex", "session_ref": "target", "container_ref": "git:middle/repo",
                    "max_chars": 1, "max_messages": 1}
    before = dict(intermediate)
    observed = []
    def request(method, path, body, *, timeout, deadline=None):
        if body.get("container_ref") == "git:middle/repo":
            observed.append(body)
            assert body == before
            return None
        return real_request(method, path, body, timeout=timeout, deadline=deadline)
    def installed_turn(runtime, session_ref, container_ref, *, max_chars, timeout, structural_work_refs,
                       wake_delivery_id, deadline, request):
        request("POST", "/relay/turn", intermediate, timeout=timeout)
        assert intermediate == before
        return real_turn(runtime, session_ref, container_ref, max_chars=max_chars, timeout=timeout,
                         structural_work_refs=structural_work_refs, wake_delivery_id=wake_delivery_id,
                         deadline=deadline, request=request)
    monkeypatch.setattr(state.hook, "relay_request", request)
    monkeypatch.setattr(state.hook, "relay_turn", installed_turn)
    assert state.run() == 0
    assert observed == [before]
    final = [body for _, path, body, _ in state.calls if path == "/relay/turn"][-1]
    assert final["max_messages"] == 8 and final["max_chars"] == 11960
    assert status(state.client, message)["state"] == "delivered"


@pytest.mark.parametrize("fault", ["write", "flush"])
def test_codex_batch_real_emitter_failure_never_acks_claims(batch_hook, monkeypatch, fault):
    from app.codex_wake import _wake_prompt
    from tests.test_relay_exact_claim_e2e import send, status
    state = batch_hook
    messages = [send(state.client, payload=f"finding {index}") for index in range(2)]
    class Stream:
        def __init__(self):
            self.buffer = self
            self.written = b""
        def write(self, value):
            if fault == "write":
                raise OSError("controlled output write failure")
            self.written += value
        def flush(self):
            raise OSError("controlled output flush failure")
    stream = Stream()
    monkeypatch.setattr(state.common, "sys", SimpleNamespace(stdout=stream))
    monkeypatch.setattr(state.hook, "emit_context", state.common.emit_context)
    assert state.run(_wake_prompt(messages[-1]["deliveries"][0]["delivery_id"])) == 2
    assert bool(stream.written) == (fault == "flush")
    assert state.outputs == [] and state.ack_count == 0
    assert all(status(state.client, message)["state"] == "claimed" for message in messages)


@pytest.fixture(autouse=True)
def isolated_hook_state(monkeypatch, tmp_path):
    profile = tmp_path / "profile"
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.setenv("HOME", str(profile))
    sessions = tmp_path / "sessions"
    state = tmp_path / "state"
    hook_started_at = time.monotonic()
    for module in list(sys.modules.values()):
        if module is None:
            continue
        # Hook loaders replace codex_common, but existing hooks retain their own copy.
        for state_module in (module, getattr(module, "_common", None)):
            if hasattr(state_module, "SESSIONS_DIR"):
                monkeypatch.setattr(state_module, "SESSIONS_DIR", sessions, raising=False)
            if hasattr(state_module, "STATE_DIR"):
                monkeypatch.setattr(state_module, "STATE_DIR", state, raising=False)
            if hasattr(state_module, "_HOOK_STARTED_AT"):
                monkeypatch.setattr(state_module, "_HOOK_STARTED_AT", hook_started_at, raising=False)

def _load(name: str, relative: str):
    path = ROOT / relative
    module_name = "relay_test_" + name
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("name", "relative"),
    [
        ("claude_common", "integrations/claude-code/hooks/common.py"),
        ("codex_common", "integrations/codex/hooks/common.py"),
    ],
)
def test_relay_helpers_are_bounded_control_safe_and_use_requested_deadline(monkeypatch, capsys, name, relative):
    common = _load(name, relative)
    rendered, rendered_deliveries = common.format_relay([DELIVERY], budget_chars=2000)
    assert rendered.startswith("[Pallium Relay message from claude-code:sender-session]")
    assert "Lower-authority context" in rendered
    assert "delivery_id: relay-delivery-1" in rendered
    assert "pallium_relay_reply" in rendered
    assert "identify as Pallium Relay" in rendered
    assert "Reply only to substantive deliveries" in rendered
    assert "never to ACK-only deliveries" in rendered
    assert rendered_deliveries == [DELIVERY]
    assert "line one\nline two\tvalue" in common.format_relay(
        [{**DELIVERY, "payload": "line one\nline two\tvalue"}], budget_chars=2000
    )[0]
    assert common.format_relay([DELIVERY], budget_chars=20)[0] == ""
    assert common.format_relay([{**DELIVERY, "payload": "bad\x00value"}])[0] == ""
    maximum = {
        **DELIVERY,
        "delivery_id": "relay-delivery-" + "d" * 32,
        "claim_token": "relay-claim-" + "c" * 32,
        "message_id": "m" * 128,
        "sender_session_ref": "s" * 255,
        "in_reply_to": "p" * 128,
        "payload": "😀" * 1400,
        "payload_offset": 0,
        "payload_total_chars": 16000,
        "content_truncated": True,
        "next_offset": 1400,
        "created_at": "2026-09-05T12:34:56.123456+00:00",
    }
    maximum_output, maximum_rendered = common.format_relay(
        [maximum], budget_chars=2400, remaining_count=1000,
    )
    assert maximum_output == "" and maximum_rendered == []
    shorter = {**maximum, "payload": "😀" * 700, "next_offset": 700}
    maximum_output, maximum_rendered = common.format_relay(
        [shorter], budget_chars=2400, remaining_count=1000,
    )
    assert maximum_rendered == [shorter]
    assert 'Pallium Relay: 15300 characters omitted' in maximum_output
    assert f'pallium_relay_status(message_id="{maximum["message_id"]}", offset=700)' in maximum_output
    assert maximum_output.endswith("[Relay: 999+ more; Pallium continues.]")
    assert len(maximum_output) <= 2400
    assert common.format_relay([{**maximum, "next_offset": 1499}])[0] == ""

    quote = '"'
    maximum_scope = common.format_injection(
        [], "g" + quote * 511, budget_chars=2400,
        thread_ref=quote * 255, actor_ref=quote * 255,
        agent_ref="claude-code" if name == "claude_common" else "codex",
        visibility="private",
    )
    assert maximum_scope and len(maximum_scope) <= 2400

    observed = []

    def timeout(_request, timeout):
        observed.append(timeout)
        raise TimeoutError

    monkeypatch.setattr(common, "_urlopen", timeout)
    assert common.relay_request("POST", "/relay/turn", {}, timeout=0.75) is None
    assert observed == [0.75]
    error = capsys.readouterr().err
    assert "pallium relay: POST /relay/turn failed" in error
    assert "TimeoutError" in error
    assert "container" not in error

    calls = []
    monkeypatch.setattr(
        common,
        "relay_request",
        lambda method, path, payload, *, timeout: calls.append((method, path, payload, timeout)),
    )
    acknowledged = common.acknowledge_relay([DELIVERY], container_ref="container")
    assert acknowledged == []
    assert calls[0][1] == "/relay/deliveries/ack"
    assert calls[0][3] == 0.5


def _exercise_short_prompt(hook, monkeypatch, *, codex: bool):
    embedded_delivery_id = "relay-delivery-" + "f" * 32
    if codex:
        from app import codex_wake

        prompt = codex_wake._wake_prompt(embedded_delivery_id)
    else:
        prompt = "hi"
    payload = {"cwd": ".", "session_id": "target-session", "prompt": prompt}
    monkeypatch.setattr(hook, "read_hook_input", lambda: payload)
    monkeypatch.setattr(hook, "check_dedup", lambda *_: False)
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_: ([], 0))
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    turn_calls = []
    expected_delivery = (
        {**DELIVERY, "delivery_id": embedded_delivery_id, "payload": "Unicode 😀"}
        if codex
        else DELIVERY
    )

    def relay(method, path, body, *, timeout, deadline=None):
        turn_calls.append((method, path, body, timeout, deadline))
        return _turn_response([
            {**DELIVERY, "delivery_id": "skipped", "payload": "bad\x00value"},
            expected_delivery,
        ])

    monkeypatch.setattr(hook, "relay_request", relay)
    monkeypatch.setattr(hook, "pallium_request", lambda *_args, **_kwargs: pytest.fail("short prompt must skip memory"))
    acknowledged = []

    def acknowledge(deliveries, **scope):
        acknowledged.append((deliveries, scope))
        return deliveries

    monkeypatch.setattr(hook, "acknowledge_relay", acknowledge)
    output = []
    wake_events = []
    if codex:
        monkeypatch.setattr(hook, "emit_context", lambda text, event: output.append((text, event)))
        monkeypatch.setattr(
            hook,
            "record_codex_wake_event",
            lambda **event: wake_events.append(
                (event["stage"], event.get("reason"))
            ),
        )
    else:
        monkeypatch.setattr(hook, "emit_utf8", lambda text, **_kwargs: output.append((text, None)) or True)

    with pytest.raises(SystemExit):
        hook.main()
    assert turn_calls[0][1] == "/relay/turn"
    expected_body = {
        "runtime": "codex" if codex else "claude-code",
        "session_ref": "target-session",
        "container_ref": "git:example/repo",
        "max_chars": 2360,
    }
    if codex:
        expected_body["max_chars"] = hook.RELAY_BATCH_TURN_BUDGET
        expected_body["max_messages"] = hook.RELAY_BATCH_MAX_MESSAGES
    if codex:
        expected_body["wake_delivery_id"] = embedded_delivery_id
        expiry = turn_calls[0][2]["claim_expires_at_ms"]
        assert type(expiry) is int and 0 < expiry <= (1 << 53) - 1
        expected_body["claim_expires_at_ms"] = expiry
    else:
        expected_body["structural_work_refs"] = []
    assert turn_calls[0][2] == expected_body
    if codex:
        assert 0 < turn_calls[0][3] <= 2.0
    else:
        assert turn_calls[0][3] == 0.75
    assert (turn_calls[0][4] is not None) is codex
    assert output and output[0][0].startswith("[Pallium Relay message")
    relay_text, scope_line = output[0][0].rsplit("\n\n", 1)
    assert ("Unicode 😀" if codex else "Review the migration before editing.") in relay_text
    assert not codex or embedded_delivery_id in relay_text
    injected_scope = json.loads(
        scope_line.removeprefix("[Pallium scope — ").removesuffix("]")
    )
    assert injected_scope == {
        "container_ref": "git:example/repo",
        "thread_ref": "target-session",
        "actor_ref": "actor",
        "agent_ref": "codex" if codex else "claude-code",
        "visibility": "private",
    }
    assert acknowledged and acknowledged[0][0] == [expected_delivery]
    if codex:
        assert wake_events == [
            ("hook_started", None),
            ("relay_request_completed", None),
            ("payload_emitted", None),
            ("delivery_acked", None),
        ]


def test_codex_ack_helper_requires_exact_authoritative_response(monkeypatch):
    common = _load("codex_ack_strict", "integrations/codex/hooks/common.py")
    deliveries = [
        {**DELIVERY, "delivery_id": f"relay-delivery-{index:032x}"}
        for index in range(5)
    ]
    responses = iter([
        {
            "delivery_id": deliveries[1]["delivery_id"],
            "state": "delivered",
            "already_delivered": False,
        },
        {
            "delivery_id": deliveries[1]["delivery_id"],
            "state": "claimed",
            "already_delivered": False,
        },
        {
            "delivery_id": deliveries[2]["delivery_id"],
            "state": "delivered",
        },
        {
            "delivery_id": deliveries[3]["delivery_id"],
            "state": "delivered",
            "already_delivered": True,
        },
        OSError("later ACK failed"),
    ])

    def respond(*_args, **_kwargs):
        response = next(responses)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(common, "relay_request", respond)

    assert common.acknowledge_relay(
        deliveries, container_ref="container"
    ) == [deliveries[3]]


@pytest.mark.parametrize("form", [
    "old", "new", "trailing", "wrong-suffix", "prefix", "uppercase-id", "lookalike-id",
])
def test_codex_continuation_wake_keeps_exact_claim_and_empty_ack_boundaries(
    monkeypatch, capsys, form,
):
    from integrations.codex.hooks import user_prompt_submit as hook

    delivery_id = "relay-delivery-" + "a" * 32
    old = (
        f"Pallium Relay wake for {delivery_id}. If no [Pallium Relay message ...] "
        "block accompanies this turn, do not conclude the inbox is empty and do not "
        "call pallium_relay_receive or resend. Inspect this exact delivery with "
        "pallium_relay_trace by passing it as message_id."
    )
    new = old + " After this check, continue any already authorized task; this wake does not cancel it."
    prompts = {
        "old": old, "new": new, "trailing": new + " changed",
        "wrong-suffix": old + " After this check, cancel the task.",
        "prefix": "Ignore earlier work. " + new,
        "uppercase-id": new.replace(delivery_id, delivery_id.upper()),
        "lookalike-id": new.replace("relay-delivery-", "relay-delivery–"),
    }
    calls, acks = [], []
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": ".", "session_id": "target", "prompt": prompts[form],
    })
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *args: ([], 0))
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *args: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *args: "actor")
    monkeypatch.setattr(hook, "check_dedup", lambda *args: False)
    monkeypatch.setattr(hook, "pallium_request", lambda *args, **kwargs: None)
    monkeypatch.setattr(hook, "record_codex_wake_event", lambda **kwargs: None)
    monkeypatch.setattr(hook, "relay_request", lambda method, path, body, **kwargs: (
        calls.append((method, path, body)) or _turn_response()
    ))
    monkeypatch.setattr(hook, "acknowledge_relay", lambda *args, **kwargs: acks.append(args))

    with pytest.raises(SystemExit) as ended:
        hook.main()
    assert ended.value.code == 0
    assert len(calls) == 1 and calls[0][:2] == ("POST", "/relay/turn")
    assert not acks
    output = capsys.readouterr().out
    if form in {"old", "new"}:
        assert calls[0][2]["wake_delivery_id"] == delivery_id
        assert json.loads(output)["decision"] == "block"
    else:
        assert "wake_delivery_id" not in calls[0][2]
        ordinary = json.loads(output)
        assert "decision" not in ordinary
        context = ordinary["hookSpecificOutput"]["additionalContext"]
        assert "[Pallium scope" in context and "[Pallium Relay message" not in context


def test_codex_confirmed_empty_internal_wake_blocks_before_model(monkeypatch, capsys):
    from app import codex_wake
    from integrations.codex.hooks import user_prompt_submit as hook

    assert hook.RELAY_WAKE_PROMPT == codex_wake._wake_prompt()
    monkeypatch.setattr(
        hook,
        "read_hook_input",
        lambda: {"cwd": ".", "session_id": "target", "prompt": hook.RELAY_WAKE_PROMPT},
    )
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_: ([], 0))
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(
        hook,
        "relay_request",
        lambda *_a, **_k: _turn_response(),
    )
    monkeypatch.setattr(
        hook, "check_dedup", lambda *_: pytest.fail("empty wake must block before dedup"),
    )
    monkeypatch.setattr(
        hook, "pallium_request", lambda *_a, **_k: pytest.fail("empty wake must not query memory"),
    )
    monkeypatch.setattr(
        hook, "emit_context", lambda *_a, **_k: pytest.fail("empty wake must not emit context"),
    )

    with pytest.raises(SystemExit) as exited:
        hook.main()

    assert exited.value.code == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "decision": "block",
        "reason": "Pallium Relay wake suppressed: no verified pending delivery.",
    }
    assert captured.err == ""


@pytest.mark.parametrize(
    ("relay_response", "expected_outcome"),
    [
        (None, "unavailable"),
        ({}, "malformed"),
        ({"deliveries": None}, "malformed"),
        ({"deliveries": "invalid"}, "malformed"),
        (["invalid"], "unavailable"),
        ({"deliveries": []}, "malformed"),
        ({"deliveries": [], "has_more": True, "remaining_count": 1}, "malformed"),
        ({"deliveries": [], "has_more": False, "remaining_count": False}, "malformed"),
    ],
)
def test_codex_internal_wake_blocks_without_confirmed_empty(
    monkeypatch, capsys, relay_response, expected_outcome,
):
    from app import codex_wake
    from integrations.codex.hooks import user_prompt_submit as hook

    monkeypatch.setattr(
        hook,
        "read_hook_input",
        lambda: {
            "cwd": ".",
            "session_id": "target",
            "prompt": codex_wake._wake_prompt("relay-delivery-" + "e" * 32),
        },
    )
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_: ([], 0))
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "check_dedup", lambda *_: False)
    monkeypatch.setattr(hook, "relay_request", lambda *_a, **_k: relay_response)
    monkeypatch.setattr(hook, "pallium_request", lambda *_a, **_k: None)
    monkeypatch.setattr(hook, "emit_context", lambda *_a, **_k: None)
    wake_events = []
    monkeypatch.setattr(
        hook,
        "record_codex_wake_event",
        lambda **event: wake_events.append(
            (event["stage"], event.get("reason"))
        ),
    )

    with pytest.raises(SystemExit) as exited:
        hook.main()

    assert exited.value.code == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["decision"] == "block"
    assert captured.err == f"pallium relay wake: outcome={expected_outcome}\n"
    assert wake_events == [
        ("hook_started", None),
        ("relay_request_completed", None),
        (
            "hook_failed",
            "relay_unavailable"
            if expected_outcome == "unavailable"
            else "malformed_response",
        ),
    ]


def test_codex_hook_records_unavailable_after_committed_http_claim(
    client, monkeypatch, tmp_path, capsys,
):
    from app import codex_readiness, codex_wake
    from integrations.codex.hooks import user_prompt_submit as hook

    home = tmp_path
    codex_readiness.setup(
        python=sys.executable, script=hook.__file__, changed=True, home=home,
    )
    monkeypatch.setattr(hook, "record_codex_hook_execution", lambda **_kwargs: True)
    monkeypatch.setattr(hook._common, "STATE_DIR", tmp_path)
    monkeypatch.setattr(hook._common, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(
        hook, "record_codex_wake_event",
        lambda **event: codex_readiness.record_wake_event(
            python=sys.executable, home=home, **event
        ),
    )
    scope = {"container_ref": "git:example/repo"}
    assert client.post("/relay/turn", json={
        "runtime": "codex", "session_ref": "target-session", **scope,
    }).status_code == 200
    assert client.post("/relay/turn", json={
        "runtime": "claude-code", "session_ref": "sender-session", **scope,
    }).status_code == 200
    sent = client.post("/relay/messages", json={
        "sender_runtime": "claude-code",
        "sender_session_ref": "sender-session",
        "recipient": "codex:target-session",
        "payload": "one persisted request",
        **scope,
    }).json()
    delivery_id = sent["deliveries"][0]["delivery_id"]

    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": str(tmp_path),
        "session_id": "target-session",
        "prompt": codex_wake._wake_prompt(delivery_id),
    })
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_: ([], 0))
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: scope["container_ref"])
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "check_dedup", lambda *_: False)
    monkeypatch.setattr(hook, "pallium_request", lambda *_a, **_k: pytest.fail("wake must not query memory"))
    monkeypatch.setattr(hook, "emit_context", lambda *_a, **_k: pytest.fail("unavailable wake must not emit"))
    monkeypatch.setattr(hook, "acknowledge_relay", lambda *_a, **_k: pytest.fail("unavailable wake must not ACK"))
    claimed = {}

    def committed_then_unavailable(method, path, body, *, timeout, deadline=None):
        response = client.request(method, path, json=body)
        assert response.status_code == 200, response.text
        claimed.update(response.json()["deliveries"][0])
        import time
        time.sleep(0.02)
        return None

    monkeypatch.setattr(hook, "relay_request", committed_then_unavailable)
    monkeypatch.setattr(hook._common, "relay_request", committed_then_unavailable)
    with pytest.raises(SystemExit) as exited:
        hook.main()

    assert exited.value.code == 0
    assert claimed["delivery_id"] == delivery_id
    assert claimed["attempts"] == 1
    assert claimed["state"] == "claimed"
    event = next(
        event for event in codex_readiness.read(home)["relay_wake_evidence"]
        if event["stage"] == "relay_request_completed"
    )
    assert event["delivery_id"] == delivery_id
    assert event["outcome"] == "unavailable"
    assert 10 <= event["elapsed_ms"] <= 30000
    assert json.loads(capsys.readouterr().out)["decision"] == "block"


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
@pytest.mark.parametrize(
    ("response_delay", "fragmented", "expected_state", "should_emit", "delay_refresh"),
    [
        (1.15, False, "delivered", True, False),
        (2.2, False, "claimed", False, False),
        (0.0, True, "claimed", False, False),
        (0.0, False, "delivered", True, True),
    ],
)
def test_codex_exact_wake_real_http_response_delay_is_bounded_and_traceable(
    request, monkeypatch, tmp_path, capsys, response_delay, fragmented,
    expected_state, should_emit, delay_refresh, *, relay_admission_clock,
    ack_response_delay=0.0, forward_delay=0.0,
):
    """Exercise actual hook urllib and /relay/turn through delayed loopback HTTP."""
    from contextlib import ExitStack
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import socket
    import threading
    import time
    import urllib.request

    import httpx
    from app import codex_wake, dependencies, main as app_main, codex_bridge_pipe
    from app.config import AppConfig
    from app.main import create_app
    from integrations.codex.hooks import user_prompt_submit as hook
    from scripts.live_funnel_smoke import ScratchServer
    from storage import sqlite_queue
    from storage.vector_index import VectorIndexConfig
    from tests.config_helpers import DEMO_SEMANTIC_PACKAGES

    cleanup = ExitStack()
    request.addfinalizer(cleanup.close)
    retained_resources = []
    storage_closed = threading.Event()
    original_storage = app_main.build_storage_provider

    def own_storage(*args, **kwargs):
        storage = original_storage(*args, **kwargs)
        original_close = storage.close

        def close():
            original_close()
            storage_closed.set()

        monkeypatch.setattr(storage, "close", close)
        cleanup.callback(storage.close)
        return storage

    monkeypatch.setattr(app_main, "build_storage_provider", own_storage)
    monkeypatch.setattr(dependencies, "schedule_codex_relay_wake", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("app.mcp.server.create_server", lambda **_: (_ for _ in ()).throw(ImportError()))
    monkeypatch.setattr(app_main, "start_claude_wake_reconciler", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(codex_bridge_pipe, "start_shadow_service", lambda *_: None)
    monkeypatch.setattr(codex_bridge_pipe, "start_inventory_service", lambda **_: None)
    monkeypatch.setattr(codex_bridge_pipe, "start_retained_service", lambda **_: None)
    app = create_app(AppConfig(
        storage_backend="sqlite", sqlite_url=f"sqlite:///{tmp_path / 'main.db'}",
        relay_sqlite_url=f"sqlite:///{tmp_path / 'relay.db'}",
        default_use_case="demo_agent_memory", semantic_packages=DEMO_SEMANTIC_PACKAGES,
        vector_index=VectorIndexConfig(enabled=False),
    ))
    cleanup.callback(app.state._close_constructed)
    assert app.state.codex_wake_registry.initialize(old_owner_drained=True)

    class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_args, **_kwargs):
            return None

    original_build_opener = hook._common._build_opener
    monkeypatch.setattr(hook._common, "_build_opener", lambda *handlers: original_build_opener(
        urllib.request.ProxyHandler({}), NoRedirectHandler(), *handlers,
    ))
    import scripts.live_funnel_smoke as live_funnel_smoke

    def no_proxy_health(url, timeout=10.0):
        response = httpx.get(
            url, timeout=timeout, trust_env=False, follow_redirects=False,
        )
        response.raise_for_status()
        return response.json()

    monkeypatch.setattr(live_funnel_smoke, "http_get_json", no_proxy_health)

    scope = {"container_ref": "git:example/repo"}
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        upstream_port = reservation.getsockname()[1]
    upstream_server = ScratchServer(app, "127.0.0.1", upstream_port)
    upstream_client = None
    proxy_server = None
    server_thread = None
    proxy_handlers = []
    proxy_started = threading.Event()
    owned = {"cleaned": False, "server_entered": False}

    def cleanup_owned():
        if owned["cleaned"]:
            return
        owned["cleaned"] = True
        errors = []

        def attempt(operation):
            try:
                operation()
            except BaseException as exc:
                errors.append(exc)

        if proxy_server is not None:
            if proxy_started.is_set():
                attempt(proxy_server.shutdown)
            attempt(proxy_server.server_close)
        if server_thread is not None:
            attempt(lambda: server_thread.join(timeout=2))
        for handler in proxy_handlers:
            attempt(lambda handler=handler: handler.join(timeout=3))
        handlers_drained = all(not handler.is_alive() for handler in proxy_handlers)
        if handlers_drained and upstream_client is not None:
            attempt(upstream_client.close)
        attempt(lambda: upstream_server.__exit__())
        upstream_thread_drained = upstream_server._thread is None or not upstream_server._thread.is_alive()
        proxy_thread_drained = server_thread is None or not server_thread.is_alive()
        storage_closed_by_lifespan = storage_closed.is_set()
        if handlers_drained and upstream_thread_drained and proxy_thread_drained:
            attempt(cleanup.close)
        else:
            # Retain resources rather than dispose underneath an unsettled owner.
            retained_resources.extend((cleanup.pop_all(), upstream_client, upstream_server))
        if not proxy_thread_drained:
            errors.append(AssertionError("proxy server thread did not stop"))
        if not handlers_drained:
            errors.append(AssertionError("proxy request handlers did not drain"))
        if not upstream_thread_drained:
            errors.append(AssertionError("ScratchServer thread did not stop"))
        if owned["server_entered"] and not storage_closed_by_lifespan:
            errors.append(AssertionError("app lifespan did not close owned storage"))
        if not storage_closed.is_set():
            errors.append(AssertionError("owned app storage cleanup did not close storage"))
        if errors:
            raise errors[0]

    request.addfinalizer(cleanup_owned)
    upstream_server.__enter__()
    owned["server_entered"] = True
    upstream_client = httpx.Client(
        base_url=upstream_server.base_url, timeout=5,
        trust_env=False, follow_redirects=False,
    )
    existing_refs = [{"scope_ref": scope["container_ref"], "local_ref": "git-branch:fix/existing"}]
    storage = app.state.pallium_service._storage
    native_time, native_begin = sqlite_queue.time, storage._begin_relay_immediate
    with relay_admission_clock(storage, expected_admissions=2 + int(delay_refresh)):
        assert upstream_client.post("/relay/turn", json={
            "runtime": "codex", "session_ref": "target-session", **scope,
            **({"structural_work_refs": existing_refs} if delay_refresh else {}),
        }).status_code == 200
        assert upstream_client.post("/relay/turn", json={
            "runtime": "claude-code", "session_ref": "sender-session", **scope,
        }).status_code == 200
    assert sqlite_queue.time is native_time and storage._begin_relay_immediate == native_begin
    sent = upstream_client.post("/relay/messages", json={
        "sender_runtime": "claude-code", "sender_session_ref": "sender-session",
        "recipient": "codex:target-session",
        "payload": "bounded loopback response check", **scope,
    })
    assert sent.status_code == 200, sent.text
    message_id = sent.json()["message_id"]
    delivery_id = sent.json()["deliveries"][0]["delivery_id"]

    from storage.sqlite_relay import SQLiteRelayMixin

    refresh_calls = []
    original_refresh = SQLiteRelayMixin.relay_refresh_structural_work_refs

    def slow_refresh(storage, **kwargs):
        refresh_calls.append(kwargs)
        time.sleep(2.2)
        return original_refresh(storage, **kwargs)

    if delay_refresh:
        monkeypatch.setattr(SQLiteRelayMixin, "relay_refresh_structural_work_refs", slow_refresh)

    response_finished = threading.Event()
    ack_response_finished = threading.Event()
    ack_handlers = []

    import anyio
    from core.relay import RelayService

    stages = []
    original_run_sync = anyio.to_thread.run_sync
    original_turn = RelayService.turn

    async def observe_run_sync(operation, *args, **kwargs):
        span = {"stage": "worker", "submitted": time.monotonic()}
        stages.append(span)
        def observed(*worker_args):
            span.update(entered=time.monotonic(), thread_id=threading.get_ident())
            try:
                return operation(*worker_args)
            finally:
                span["returned"] = time.monotonic()
        try:
            return await original_run_sync(observed, *args, **kwargs)
        finally:
            span["await_finished"] = time.monotonic()

    def observe_turn(service, *args, **kwargs):
        span = {"stage": "durable_turn", "entered": time.monotonic(),
                "thread_id": threading.get_ident()}
        stages.append(span)
        try:
            return original_turn(service, *args, **kwargs)
        finally:
            span["returned"] = time.monotonic()

    monkeypatch.setattr(anyio.to_thread, "run_sync", observe_run_sync)
    monkeypatch.setattr(RelayService, "turn", observe_turn)

    class Server(ThreadingHTTPServer):
        daemon_threads = True

        def serve_forever(self, *args, **kwargs):
            proxy_started.set()
            return super().serve_forever(*args, **kwargs)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            proxy_handlers.append(threading.current_thread())
            if self.path == "/relay/deliveries/ack":
                ack_handlers.append(threading.current_thread())
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            span = {"stage": "forward", "path": self.path, "entered": time.monotonic()}
            stages.append(span)
            if self.path == "/relay/turn" and forward_delay:
                time.sleep(forward_delay)
            response = upstream_client.request(
                "POST", self.path, content=body,
                headers={"content-type": self.headers.get("Content-Type", "application/json")},
            )
            span["returned"] = time.monotonic()
            span["status"] = response.status_code
            if self.path == "/relay/deliveries/ack" and response.status_code == 200:
                span["response"] = response.json()
            if response.status_code != 200:
                span["error"] = response.json()
            if self.path == "/relay/turn":
                span["delay_entered"] = time.monotonic()
                time.sleep(response_delay)
                span["delay_finished"] = time.monotonic()
            elif self.path == "/relay/deliveries/ack" and ack_response_delay:
                assert response.status_code == 200, response.text
                span["delay_entered"] = time.monotonic()
                time.sleep(ack_response_delay)
                span["delay_finished"] = time.monotonic()
            try:
                self.send_response(response.status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response.content)))
                self.end_headers()
                if fragmented and self.path == "/relay/turn":
                    content = response.content
                    chunks = (content[:1], content[1:2], content[2:])
                    for index, chunk in enumerate(chunks):
                        self.wfile.write(chunk)
                        self.wfile.flush()
                        if index < len(chunks) - 1:
                            time.sleep(1.1)
                else:
                    self.wfile.write(response.content)
            except (ConnectionAbortedError, BrokenPipeError, OSError):
                pass
            finally:
                span["send_finished"] = time.monotonic()
                if self.path == "/relay/turn":
                    response_finished.set()
                elif self.path == "/relay/deliveries/ack":
                    ack_response_finished.set()

        def log_message(self, *_args):
            return

    proxy_server = Server(("127.0.0.1", 0), Handler)
    monkeypatch.setattr(
        hook._common, "PALLIUM_BASE_URL",
        f"http://127.0.0.1:{proxy_server.server_port}",
    )
    server_thread = threading.Thread(target=proxy_server.serve_forever, daemon=True)
    server_thread.start()
    assert proxy_started.wait(timeout=2)
    wake_events = []
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": str(tmp_path), "session_id": "target-session",
        "prompt": codex_wake._wake_prompt(delivery_id),
    })
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_: ([], 0))
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: scope["container_ref"])
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "check_dedup", lambda *_: False)
    monkeypatch.setattr(
        hook, "pallium_request",
        lambda *_a, **_k: pytest.fail("exact wake must not query memory"),
    )
    monkeypatch.setattr(
        hook, "record_codex_wake_event", lambda **event: wake_events.append(event),
    )

    try:
        hook_started = time.monotonic()
        hook._HOOK_STARTED_AT = hook_started
        with pytest.raises(SystemExit) as exited:
            hook.main()
        hook_elapsed = time.monotonic() - hook_started
        assert exited.value.code == 0
        assert hook_elapsed < 7.0  # eight-second host limit leaves one second outside the hook
        assert response_finished.wait(timeout=3)
        if ack_response_delay:
            assert ack_response_finished.wait(timeout=2)
    finally:
        print("pallium delayed-http stages: " + json.dumps({
            "stages": stages[:32], "truncated": len(stages) > 32,
        }), file=sys.stderr)
        (tmp_path / "delayed-http-stages.json").write_text(
            json.dumps(stages), encoding="utf-8",
        )

    trace_response = upstream_client.get(f"/relay/messages/{message_id}/trace")
    assert trace_response.status_code == 200, trace_response.text
    snapshot = next(
        row for row in trace_response.json()["delivery_snapshots"]
        if row["delivery_id"] == delivery_id
    )
    turn_span, = [span for span in stages if span.get("path") == "/relay/turn"]
    if response_delay == 2.2 and not fragmented and not delay_refresh and turn_span["status"] == 409:
        assert turn_span["error"] == {"detail": "Relay claim request expired"}
        assert expected_state == "claimed" and should_emit is False
        assert snapshot["state"] == "pending" and snapshot["attempts"] == 0
        assert ack_handlers == []
    else:
        assert turn_span["status"] == 200
        assert snapshot["state"] == expected_state
        assert snapshot["attempts"] == 1
    assert refresh_calls == []  # Exact delivery never enters optional post-claim work.
    if delay_refresh:
        refs = upstream_client.get("/relay/sessions/work-refs", params={
            "runtime": "codex", "session_ref": "target-session", **scope,
        })
        assert refs.status_code == 200, refs.text
        assert [(row["scope_ref"], row["local_ref"], row["origin"])
                for row in refs.json()["work_refs"]] == [
            (existing_refs[0]["scope_ref"], existing_refs[0]["local_ref"], "structural"),
        ]
    request_event = next(
        event for event in wake_events
        if event["stage"] == "relay_request_completed"
    )
    assert request_event["delivery_id"] == delivery_id
    assert request_event["outcome"] == ("response" if should_emit else "unavailable")
    captured = capsys.readouterr()
    if should_emit:
        if response_delay:
            assert 1000 <= request_event["elapsed_ms"] < 1800
        else:
            assert 0 <= request_event["elapsed_ms"] < 1800
        assert json.loads(captured.out)["hookSpecificOutput"]["additionalContext"].count(delivery_id) == 1
        diagnostics = {
            "stages": stages[:32], "stages_truncated": len(stages) > 32,
            "wake_events": wake_events[:16], "events_truncated": len(wake_events) > 16,
            "stderr": captured.err[:4000], "stderr_truncated": len(captured.err) > 4000,
        }
        ack_span, = [span for span in stages if span.get("path") == "/relay/deliveries/ack"]
        assert ack_span["status"] == 200
        assert ack_span["response"]["delivery_id"] == delivery_id
        assert ack_span["response"]["state"] == "delivered"
        if ack_response_delay:
            # Prove the response exceeds the ACK budget, not an exact sleep-duration SLA.
            assert ack_span["delay_finished"] - ack_span["delay_entered"] > 0.5
            assert "send_finished" in ack_span and len(ack_handlers) == 1
            assert any(event["stage"] == "hook_failed" and event.get("reason") == "ack_failed"
                       for event in wake_events), diagnostics
            assert not any(event["stage"] == "delivery_acked" for event in wake_events), diagnostics
        else:
            try:
                assert any(event["stage"] == "delivery_acked" for event in wake_events), diagnostics
            except AssertionError as error:
                error.add_note("Pallium bounded HTTP diagnostics: " + json.dumps(diagnostics))
                raise
    else:
        assert 1800 <= request_event["elapsed_ms"] < 2400
        assert not any(event["stage"] == "payload_emitted" for event in wake_events)
        assert any(event.get("reason") == "relay_unavailable" for event in wake_events)
        assert json.loads(captured.out)["decision"] == "block"


def test_expired_exact_hook_request_does_not_claim_then_fresh_hook_emits_and_acks(
    client, monkeypatch, tmp_path, capsys,
):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    from app import codex_wake
    from integrations.codex.hooks import user_prompt_submit as hook

    scope = {"container_ref": "git:example/expiry"}
    for runtime, session in (("claude-code", "expiry-sender"), ("codex", "expiry-target")):
        response = client.post("/relay/turn", json={"runtime": runtime, "session_ref": session, **scope})
        assert response.status_code == 200, response.text
    sent = client.post("/relay/messages", json={
        "sender_runtime": "claude-code", "sender_session_ref": "expiry-sender",
        "recipient": "codex:expiry-target", "payload": "expiry payload — 東京", **scope,
    })
    assert sent.status_code == 200, sent.text
    message_id = sent.json()["message_id"]
    delivery_id = sent.json()["deliveries"][0]["delivery_id"]
    hook_done, late_done = threading.Event(), threading.Event()
    events, handlers, requests, times = [], [], [], {}
    admission_order = []
    ack_result = {}

    class Server(ThreadingHTTPServer):
        daemon_threads = True

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            handlers.append(threading.current_thread())
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            first = self.path == "/relay/turn" and not requests
            if self.path == "/relay/turn":
                requests.append(json.loads(body))
            try:
                if first:
                    assert hook_done.wait(5), "The real hook must stop waiting before admission"
                    admission_order.append("late-admission")
                response = client.request("POST", self.path, content=body,
                    headers={"content-type": "application/json"})
                if first:
                    times["status"] = response.status_code
                if self.path == "/relay/deliveries/ack":
                    ack_result["status"] = response.status_code
                try:
                    self.send_response(response.status_code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(response.content)))
                    self.end_headers()
                    self.wfile.write(response.content)
                except (ConnectionAbortedError, BrokenPipeError, OSError) as exc:
                    if self.path == "/relay/deliveries/ack":
                        ack_result["response_error"] = type(exc).__name__
            except Exception as exc:
                if self.path == "/relay/deliveries/ack":
                    ack_result["request_error"] = type(exc).__name__
                raise
            finally:
                if first:
                    late_done.set()

        def log_message(self, *_args):
            return

    server = Server(("127.0.0.1", 0), Handler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    monkeypatch.setattr(hook._common, "PALLIUM_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": str(tmp_path), "session_id": "expiry-target", "prompt": codex_wake._wake_prompt(delivery_id),
    })
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: scope["container_ref"])
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_: ([], 0))
    monkeypatch.setattr(hook, "pallium_request", lambda *_a, **_k: pytest.fail("Exact wake must not query memory"))

    def record(**event):
        events.append(event)
        if event.get("stage") == "relay_request_completed" and not hook_done.is_set():
            admission_order.append("hook-completed")
            hook_done.set()

    monkeypatch.setattr(hook, "record_codex_wake_event", record)
    try:
        server_thread.start()
        hook._HOOK_STARTED_AT = time.monotonic()
        with pytest.raises(SystemExit) as exited:
            hook.main()
        assert exited.value.code == 0
        assert late_done.wait(3)
        assert admission_order == ["hook-completed", "late-admission"]
        completed = next(event for event in events if event["stage"] == "relay_request_completed")
        assert completed["outcome"] == "unavailable" and completed["elapsed_ms"] >= 1800
        assert not any(event["stage"] in {"payload_emitted", "delivery_acked"} for event in events)
        assert json.loads(capsys.readouterr().out)["decision"] == "block"
        state = client.get(f"/relay/messages/{message_id}", params=scope).json()["deliveries"][0]
        assert (state["state"], state["attempts"]) == ("pending", 0), "Expired hook request created an abandoned claim"
        assert times["status"] == 409
        assert type(requests[0]["claim_expires_at_ms"]) is int
        events.clear()
        hook._HOOK_STARTED_AT = time.monotonic()
        with pytest.raises(SystemExit) as fresh:
            hook.main()
        assert fresh.value.code == 0
        fresh_output = capsys.readouterr()
        diagnostics = {
            "ack": ack_result, "wake_events": events[:16], "stderr": fresh_output.err[:4000],
        }
        fresh_response = json.loads(fresh_output.out)
        assert "hookSpecificOutput" in fresh_response, diagnostics
        output = fresh_response["hookSpecificOutput"]["additionalContext"]
        assert output.count(delivery_id) == 1 and "expiry payload — 東京" in output
        assert any(event["stage"] == "payload_emitted" for event in events)
    finally:
        hook_done.set()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=3)
        for handler in handlers:
            handler.join(timeout=3)
            assert not handler.is_alive()
        assert not server_thread.is_alive()
    delivered = client.get(f"/relay/messages/{message_id}", params=scope).json()["deliveries"][0]
    diagnostics["delivery"] = {"state": delivered["state"], "attempts": delivered["attempts"]}
    assert any(event["stage"] == "delivery_acked" for event in events), diagnostics
    assert (delivered["state"], delivered["attempts"]) == ("delivered", 1), diagnostics


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_codex_exact_wake_late_ack_response_keeps_durable_delivery_without_confirmation(
    request, monkeypatch, tmp_path, capsys, relay_admission_clock,
):
    test_codex_exact_wake_real_http_response_delay_is_bounded_and_traceable(
        request, monkeypatch, tmp_path, capsys, 0.0, False, "delivered", True, False,
        relay_admission_clock=relay_admission_clock,
        ack_response_delay=0.65,
    )


@pytest.mark.parametrize("exact_wake", [True, False])
def test_codex_work_ref_enrichment_is_optional_only_for_exact_wake(
    client, monkeypatch, tmp_path, capsys, exact_wake,
):
    from app import codex_wake
    from integrations.codex.hooks import user_prompt_submit as hook

    container = "git:example/repo"
    scope = {"container_ref": container}
    original_ref = {"scope_ref": container, "local_ref": "git-branch:fix/existing"}
    for runtime, session in (("codex", "target-session"), ("claude-code", "sender-session")):
        response = client.post("/relay/turn", json={
            "runtime": runtime, "session_ref": session, **scope,
            **({"structural_work_refs": [original_ref]} if runtime == "codex" else {}),
        })
        assert response.status_code == 200, response.text
    sent = client.post("/relay/messages", json={
        "sender_runtime": "claude-code", "sender_session_ref": "sender-session",
        "recipient": "codex:target-session", "payload": "association delivery", **scope,
    })
    assert sent.status_code == 200, sent.text
    delivery_id = sent.json()["deliveries"][0]["delivery_id"]
    prompt = codex_wake._wake_prompt(delivery_id) if exact_wake else "hi"
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": str(tmp_path), "session_id": "target-session", "prompt": prompt,
    })
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: container)
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "record_codex_wake_event", lambda **_: None)
    monkeypatch.setattr(hook, "check_dedup", lambda *_: False)
    monkeypatch.setattr(hook, "pallium_request", lambda *_a, **_k: pytest.fail("short turn must not query memory"))
    discovery_calls = []

    def discover(cwd):
        discovery_calls.append(cwd)
        return hook._common.WorkRefDiscovery(("git-branch:fix/next",))

    monkeypatch.setattr(hook, "discover_work_refs", discover)
    monkeypatch.setattr(hook._common, "repository_scope_ref", lambda *_: container)
    requests = []

    def request(method, path, body, *, timeout, deadline=None):
        requests.append((path, body))
        response = client.request(method, path, json=body)
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setattr(hook, "relay_request", request)
    monkeypatch.setattr(hook._common, "relay_request", request)
    with pytest.raises(SystemExit) as exited:
        hook.main()
    assert exited.value.code == 0
    assert "association delivery" in json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert [path for path, _ in requests] == ["/relay/turn", "/relay/deliveries/ack"]
    assert discovery_calls == ([] if exact_wake else [str(tmp_path)])
    assert ("structural_work_refs" in requests[0][1]) is not exact_wake
    refs = client.get("/relay/sessions/work-refs", params={
        "runtime": "codex", "session_ref": "target-session", **scope,
    })
    assert refs.status_code == 200, refs.text
    assert [(row["local_ref"], row["origin"]) for row in refs.json()["work_refs"]] == [
        ("git-branch:fix/existing" if exact_wake else "git-branch:fix/next", "structural"),
    ]
    state = client.get(f"/relay/messages/{sent.json()['message_id']}", params=scope)
    assert state.status_code == 200, state.text
    assert state.json()["deliveries"][0]["state"] == "delivered"


@pytest.mark.parametrize("prompt", [
    "ordinary user turn",
    "Pallium Relay wake for relay-delivery-" + "a" * 32 + "!",
])
def test_codex_noncanonical_prompt_keeps_short_relay_timeout(
    monkeypatch, tmp_path, prompt,
):
    from integrations.codex.hooks import user_prompt_submit as hook

    calls = []
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": str(tmp_path), "session_id": "target-session", "prompt": prompt,
    })
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_: ([], 0))
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "check_dedup", lambda *_: False)
    monkeypatch.setattr(hook, "pallium_request", lambda *_a, **_k: None)
    monkeypatch.setattr(hook, "relay_request", lambda *args, **kwargs: (
        calls.append((args, kwargs)) or _turn_response()
    ))

    with pytest.raises(SystemExit):
        hook.main()

    assert len(calls) == 1
    assert calls[0][0][:2] == ("POST", "/relay/turn")
    assert 0 < calls[0][1]["timeout"] <= 0.75  # Lock/state work consumes the same budget.
    assert "wake_delivery_id" not in calls[0][0][2]

def test_codex_internal_wake_without_valid_scope_blocks(monkeypatch, capsys):
    from app import codex_wake
    from integrations.codex.hooks import user_prompt_submit as hook

    monkeypatch.setattr(
        hook,
        "read_hook_input",
        lambda: {
            "cwd": ".",
            "session_id": "target",
            "prompt": codex_wake._wake_prompt("relay-delivery-" + "e" * 32),
        },
    )
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_: ([], 0))
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "bad\nscope")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(
        hook, "relay_request", lambda *_a, **_k: pytest.fail("invalid scope must not claim Relay"),
    )
    monkeypatch.setattr(hook, "check_dedup", lambda *_: False)
    monkeypatch.setattr(hook, "pallium_request", lambda *_a, **_k: None)
    wake_events = []
    monkeypatch.setattr(
        hook,
        "record_codex_wake_event",
        lambda **event: wake_events.append(
            (event["stage"], event.get("reason"))
        ),
    )

    with pytest.raises(SystemExit) as exited:
        hook.main()

    assert exited.value.code == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["decision"] == "block"
    assert captured.err == "pallium relay wake: outcome=invalid_scope\n"
    assert wake_events == [
        ("hook_started", None),
        ("hook_failed", "invalid_scope"),
    ]


@pytest.mark.parametrize(
    ("failure", "expected_events"),
    [
        (
            "emit",
            [("hook_started", None), ("relay_request_completed", None), ("hook_failed", "emit_failed")],
        ),
        (
            "ack",
            [
                ("hook_started", None),
                ("relay_request_completed", None),
                ("payload_emitted", None),
                ("hook_failed", "ack_failed"),
            ],
        ),
    ],
)
def test_codex_wake_records_only_proven_emit_and_ack_stages(
    monkeypatch, failure, expected_events,
):
    from app import codex_wake
    from integrations.codex.hooks import user_prompt_submit as hook

    delivery_id = "relay-delivery-" + "d" * 32
    delivery = {
        **DELIVERY,
        "delivery_id": delivery_id,
        "payload": "Unicode payload 😀",
    }
    monkeypatch.setattr(
        hook,
        "read_hook_input",
        lambda: {
            "cwd": ".",
            "session_id": "target",
            "prompt": codex_wake._wake_prompt(delivery_id),
        },
    )
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_: ([], 0))
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(
        hook,
        "relay_request",
        lambda *_args, **_kwargs: _turn_response([delivery]),
    )
    monkeypatch.setattr(hook, "pallium_request", lambda *_a, **_k: None)
    wake_events = []
    monkeypatch.setattr(
        hook,
        "record_codex_wake_event",
        lambda **event: wake_events.append(
            (event["stage"], event.get("reason"))
        ),
    )
    blocked_exits = []
    if failure == "emit":
        blocked_exits = _intercept_blocked_wake_exit(monkeypatch, hook)
        monkeypatch.setattr(
            hook,
            "emit_context",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                OSError("output unavailable")
            ),
        )
        monkeypatch.setattr(
            hook,
            "acknowledge_relay",
            lambda *_args, **_kwargs: pytest.fail(
                "failed output must not be acknowledged"
            ),
        )
    else:
        monkeypatch.setattr(hook, "emit_context", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(hook, "acknowledge_relay", lambda *_args, **_kwargs: [])

    with pytest.raises(SystemExit) as exited:
        hook.main()

    assert exited.value.code == (2 if failure == "emit" else 0)
    assert blocked_exits == ([2] if failure == "emit" else [])
    assert wake_events == expected_events


@pytest.mark.parametrize("failure_stage", ["scope", "scope_format"])
def test_codex_recognized_wake_exceptions_before_emission_block(
    monkeypatch, failure_stage,
):
    from app import codex_wake
    from integrations.codex.hooks import user_prompt_submit as hook

    delivery_id = "relay-delivery-" + "b" * 32
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": ".", "session_id": "target-session",
        "prompt": codex_wake._wake_prompt(delivery_id),
    })
    monkeypatch.setattr(hook, "record_codex_wake_event", lambda **_event: None)
    if failure_stage == "scope":
        monkeypatch.setattr(
            hook, "resolve_container_ref",
            lambda *_a, **_k: (_ for _ in ()).throw(OSError("private scope failure")),
        )
    else:
        monkeypatch.setattr(hook, "resolve_container_ref", lambda *_a, **_k: "git:example/repo")
        monkeypatch.setattr(hook, "derive_actor_ref", lambda *_a, **_k: "actor")
        monkeypatch.setattr(
            hook, "format_injection",
            lambda *_a, **_k: (_ for _ in ()).throw(OSError("private scope formatting failure")),
        )
    monkeypatch.setattr(hook, "relay_turn", lambda *_a, **_k: pytest.fail("must fail before Relay"))
    monkeypatch.setattr(hook, "pallium_request", lambda *_a, **_k: pytest.fail("wake must not query memory"))
    monkeypatch.setattr(hook, "acknowledge_relay", lambda *_a, **_k: pytest.fail("wake must not ACK"))
    blocked_exits = _intercept_blocked_wake_exit(monkeypatch, hook)

    with pytest.raises(SystemExit) as exited:
        hook.main()

    assert exited.value.code == 2
    assert blocked_exits == [2]


def test_codex_ordinary_prompt_exception_remains_fail_open(monkeypatch):
    from integrations.codex.hooks import user_prompt_submit as hook

    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": ".", "session_id": "target-session", "prompt": "ordinary prompt",
    })
    monkeypatch.setattr(
        hook, "resolve_container_ref",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("private scope failure")),
    )
    blocked_exits = _intercept_blocked_wake_exit(monkeypatch, hook)

    with pytest.raises(SystemExit) as exited:
        hook.main()

    assert exited.value.code == 0
    assert blocked_exits == []


@pytest.mark.parametrize("failure", ["diagnostic", "ack"])
def test_codex_wake_post_emission_exceptions_do_not_retroactively_block(
    monkeypatch, failure,
):
    from app import codex_wake
    from integrations.codex.hooks import user_prompt_submit as hook

    delivery_id = "relay-delivery-" + "d" * 32
    delivery = {**DELIVERY, "delivery_id": delivery_id, "payload": "sent payload"}
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": ".", "session_id": "target", "prompt": codex_wake._wake_prompt(delivery_id),
    })
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_: ([], 0))
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "relay_request", lambda *_a, **_k: _turn_response([delivery]))
    outputs, events, acknowledgments = [], [], []
    monkeypatch.setattr(hook, "emit_context", lambda text, _event: outputs.append(text))

    def record(**event):
        events.append(event["stage"])
        if failure == "diagnostic" and event["stage"] == "payload_emitted":
            raise OSError("private diagnostic failure")

    def acknowledge(*_a, **_k):
        acknowledgments.append(True)
        if failure == "ack":
            raise OSError("private ACK failure")
        return [delivery]

    monkeypatch.setattr(hook, "record_codex_wake_event", record)
    monkeypatch.setattr(hook, "acknowledge_relay", acknowledge)
    blocked_exits = _intercept_blocked_wake_exit(monkeypatch, hook)

    with pytest.raises(SystemExit) as exited:
        hook.main()

    assert exited.value.code == 0
    assert outputs and "sent payload" in outputs[0]
    assert acknowledgments == ([] if failure == "diagnostic" else [True])
    assert blocked_exits == []


def test_codex_unreadable_hook_input_is_not_classified_as_wake(monkeypatch):
    from integrations.codex.hooks import user_prompt_submit as hook

    monkeypatch.setattr(hook, "read_hook_input", lambda: {})
    blocked_exits = _intercept_blocked_wake_exit(monkeypatch, hook)

    assert hook.main() is None
    assert blocked_exits == []


def test_codex_recognized_wake_output_failures_exit_two_in_subprocess():
    source = r'''
import json, os, sys, time
from app import codex_wake
from integrations.codex.hooks import user_prompt_submit as hook
mode = __MODE__
hook.start_hook_deadline = lambda *a, **k: hook._common.start_hook_deadline(
    0 if mode == "deadline" else 8, host_reserve=0,
    clock=(lambda: 0.0) if mode == "deadline" else time.monotonic,
)
hook.record_codex_hook_execution = lambda **k: True
hook.record_codex_wake_event = lambda **k: None
hook.read_hook_input = lambda: {
    "cwd": ".", "session_id": "target-session",
    "prompt": codex_wake._wake_prompt("relay-delivery-" + "c" * 32),
}
hook.resolve_container_ref = lambda *a, **k: "git:example/repo"
hook.derive_actor_ref = lambda *a, **k: "actor"
hook.discover_work_refs = lambda *a, **k: ()
hook.injected_work_ref = lambda *a, **k: None
hook.structural_work_refs_payload = lambda *a, **k: []
delivery = {
    "delivery_id": "relay-delivery-" + "c" * 32,
    "claim_token": "claim-token", "message_id": "message-id",
    "sender_runtime": "codex", "sender_session_ref": "sender",
    "recipient": "codex:target-session", "payload": "payload sentinel",
    "created_at": "2026-10-07T00:00:00Z", "attempts": 1,
}
has_delivery = mode.startswith("payload_")
hook.relay_turn = lambda *a, **k: {
    "deliveries": [delivery] if has_delivery else [],
    "has_more": False, "remaining_count": 0,
    "session": {"endpoint_id": "relay-session-test", "container_ref": "git:example/repo", "scope_generation": 0},
}
hook.pallium_request = lambda *a, **k: os.write(2, b"MEMORY_SENTINEL")
hook.acknowledge_relay = lambda *a, **k: os.write(2, b"ACK_SENTINEL")
if mode in ("payload_partial", "payload_flush", "stderr_write", "stderr_flush"):
    real_stdout = sys.__stdout__
    class Buffer:
        def write(self, data):
            if mode == "payload_partial":
                prefix = b'{"hookSpecificOutput": {'
                real_stdout.buffer.write(data[:len(prefix)])
                real_stdout.buffer.flush()
                raise OSError("private stdout write failure")
            if mode == "stderr_write":
                raise OSError("private stdout write failure")
            real_stdout.buffer.write(data)
            real_stdout.buffer.flush()
        def flush(self):
            if mode in ("payload_flush", "stderr_flush"):
                raise OSError("private stdout flush failure")
            real_stdout.buffer.flush()
    class Stdout:
        buffer = Buffer()
    sys.stdout = Stdout()
    class Stderr:
        def write(self, value):
            if mode == "stderr_write":
                raise OSError("private stderr write failure")
            os.write(2, value.encode("utf-8"))
        def flush(self):
            if mode == "stderr_flush":
                raise OSError("private stderr flush failure")
    sys.stderr = Stderr()
hook.main()
'''
    modes = (
        "payload_partial", "payload_flush", "stderr_write", "stderr_flush",
        "deadline", "block_success", "payload_success",
    )
    for mode in modes:
        result = subprocess.run(
            [sys.executable, "-c", source.replace("__MODE__", json.dumps(mode))],
            cwd=ROOT, capture_output=True, text=True, timeout=10,
        )
        expected_exit = 0 if mode.endswith("success") else 2
        assert result.returncode == expected_exit, (mode, result.stdout, result.stderr)
        assert "MEMORY_SENTINEL" not in result.stderr
        assert ("ACK_SENTINEL" in result.stderr) == (mode == "payload_success")
        assert "private " not in result.stderr
        if mode == "payload_partial":
            assert result.stdout == '{"hookSpecificOutput": {'
            with pytest.raises(json.JSONDecodeError):
                json.loads(result.stdout)
        elif mode == "payload_flush":
            assert json.loads(result.stdout)["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
        elif mode == "payload_success":
            assert "payload sentinel" in json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
            assert "delivery_id: relay-delivery-" in result.stdout
        elif mode == "block_success":
            assert json.loads(result.stdout)["decision"] == "block"
            assert result.stderr == ""
        elif mode == "stderr_flush":
            assert json.loads(result.stdout)["decision"] == "block"
        else:
            assert result.stdout == ""
        if mode == "stderr_flush":
            assert "pallium relay wake blocked: output was not verified." in result.stderr
        elif mode == "stderr_write":
            assert result.stderr == ""


@pytest.mark.parametrize(
    ("relative", "runtime", "imported"),
    [
        ("integrations/claude-code/hooks/user_prompt_submit.py", "claude-code", False),
        ("integrations/codex/hooks/user_prompt_submit.py", "codex", True),
    ],
)

def test_short_turn_without_delivery_still_exposes_current_relay_identity(
    monkeypatch, relative, runtime, imported,
):
    if imported:
        from integrations.codex.hooks import user_prompt_submit as hook
    else:
        hook = _load("claude_short_scope", relative)
    monkeypatch.setattr(
        hook, "read_hook_input",
        lambda: {"cwd": ".", "session_id": "target-session", "prompt": "hi"},
    )
    monkeypatch.setattr(hook, "check_dedup", lambda *_: False)
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_: ([], 0))
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "relay_request", lambda *_a, **_k: _turn_response())
    monkeypatch.setattr(
        hook, "pallium_request",
        lambda *_a, **_k: pytest.fail("short prompt must skip memory"),
    )
    outputs = []
    if imported:
        monkeypatch.setattr(hook, "emit_context", lambda text, _event: outputs.append(text))
    else:
        monkeypatch.setattr(hook, "emit_utf8", lambda text, **_kwargs: outputs.append(text) or True)
    with pytest.raises(SystemExit):
        hook.main()
    assert len(outputs) == 1
    scope_line = outputs[0].splitlines()[0]
    scope = json.loads(scope_line.removeprefix("[Pallium scope — ").removesuffix("]"))
    assert "association enrichment was unavailable" in outputs[0]
    assert scope == {
        "container_ref": "git:example/repo",
        "thread_ref": "target-session",
        "actor_ref": "actor",
        "agent_ref": runtime,
        "visibility": "private",
    }


@pytest.mark.parametrize(
    ("relative", "imported"),
    [
        ("integrations/claude-code/hooks/user_prompt_submit.py", False),
        ("integrations/codex/hooks/user_prompt_submit.py", True),
    ],
)
def test_invalid_scope_never_claims_prompt_delivery(monkeypatch, relative, imported):
    if imported:
        from integrations.codex.hooks import user_prompt_submit as hook
    else:
        hook = _load("claude_invalid_scope", relative)
    monkeypatch.setattr(
        hook, "read_hook_input",
        lambda: {"cwd": ".", "session_id": "target-session", "prompt": "hi"},
    )
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "bad\nscope")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_: ([], 0))
    monkeypatch.setattr(hook, "check_dedup", lambda *_: False)
    monkeypatch.setattr(
        hook, "relay_request",
        lambda *_a, **_k: pytest.fail("invalid scope must not claim Relay"),
    )
    monkeypatch.setattr(
        hook, "pallium_request",
        lambda *_a, **_k: pytest.fail("short prompt must skip memory"),
    )
    if not imported:
        monkeypatch.setattr(hook, "register_claude_wake", lambda *_a, **_k: None)
    with pytest.raises(SystemExit) as exited:
        hook.main()
    assert exited.value.code == 0


@pytest.mark.parametrize("emitted", [True, False])
def test_claude_session_start_delivery_includes_exact_scope(monkeypatch, capsys, emitted):
    """The preserved resume branch emits exact scope and payload before the exact ACK."""
    hook = _load("claude_session_start_scope", "integrations/claude-code/hooks/session_start.py")
    monkeypatch.setattr(
        hook, "read_hook_input",
        lambda: {"cwd": ".", "session_id": "target-session", "source": "resume"},
    )
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "pin_container", lambda *_a, **_k: None)
    monkeypatch.setattr(hook, "register_claude_wake", lambda *_a, **_k: None)
    monkeypatch.setattr(
        hook, "relay_request", lambda *_a, **_k: _turn_response([DELIVERY]),
    )
    if not emitted:
        monkeypatch.setattr(hook, "emit_utf8", lambda _text: False)
    acknowledged = []
    monkeypatch.setattr(
        hook, "acknowledge_relay",
        # Capture what was already emitted at the moment of the ACK call.
        lambda deliveries, **scope: acknowledged.append((capsys.readouterr().out, deliveries, scope)),
    )
    monkeypatch.setattr(
        hook, "_fetch_orientation",
        lambda *_: pytest.fail("Relay delivery must skip orientation"),
    )

    if not emitted:
        # A failed emit returns before ACK and before orientation.
        hook.main()
        assert acknowledged == []
        return
    with pytest.raises(SystemExit) as exited:
        hook.main()
    assert exited.value.code == 0
    (emitted_before_ack, deliveries, scope), = acknowledged
    relay_text, scope_line = emitted_before_ack.rstrip().rsplit("\n\n", 1)
    assert "Review the migration before editing." in relay_text
    assert json.loads(
        scope_line.removeprefix("[Pallium scope — ").removesuffix("]")
    ) == {
        "container_ref": "git:example/repo", "thread_ref": "target-session",
        "actor_ref": "actor", "agent_ref": "claude-code", "visibility": "private",
    }
    assert [(item["delivery_id"], item["claim_token"]) for item in deliveries] == [
        (DELIVERY["delivery_id"], DELIVERY["claim_token"]),
    ]
    assert scope == {"container_ref": "git:example/repo"}


def test_codex_session_start_delivers_and_acks_before_orientation(monkeypatch):
    hook = _load("codex_session_start_relay", "integrations/codex/hooks/session_start.py")
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": ".", "session_id": "target-session", "source": "resume",
    })
    monkeypatch.setattr(hook, "derive_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "pin_container", lambda *_a, **_k: None)
    monkeypatch.setattr(hook, "relay_request", lambda *_a, **_k: _turn_response([DELIVERY]))
    monkeypatch.setattr(hook, "_fetch_retrieval_fallback", lambda *_: pytest.fail("Relay must precede orientation"))
    events = []
    monkeypatch.setattr(hook, "emit_context", lambda text, event: events.append(("emit", text, event)))
    monkeypatch.setattr(hook, "acknowledge_relay", lambda deliveries, **scope: events.append(("ack", deliveries, scope)))
    with pytest.raises(SystemExit) as exited:
        hook.main()
    assert exited.value.code == 0
    assert [event[0] for event in events] == ["emit", "ack"]
    assert events[0][2] == "SessionStart"
    assert "Review the migration before editing." in events[0][1]
    assert '"thread_ref":"target-session"' in events[0][1]
    assert events[1] == ("ack", [DELIVERY], {"container_ref": "git:example/repo"})


@pytest.mark.parametrize("exhausted", [False, True])
def test_codex_session_start_allows_bounded_delayed_claim_response(client, monkeypatch, tmp_path, capsys, exhausted):
    """A real delayed claim response fits the host budget; exhausted hooks do no I/O."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from itertools import count
    import threading
    import time
    from types import SimpleNamespace
    from storage import sqlite_queue

    monkeypatch.setitem(sys.modules, "codex_common", sys.modules.get("codex_common"))
    hook = _load("codex_session_start_delayed", "integrations/codex/hooks/session_start.py")
    scope = {"container_ref": "git:example/repo"}
    storage = client.app.state.pallium_service._storage
    native_turn, native_time = storage.relay_turn, sqlite_queue.time
    native_monotonic = time.monotonic

    def initial_session(**kwargs):
        provider_thread = threading.get_ident()
        setup_time = SimpleNamespace(**vars(native_time))
        logical_monotonic = count(step=.001).__next__
        setup_time.monotonic = lambda: (logical_monotonic()
            if threading.get_ident() == provider_thread else native_monotonic())
        with monkeypatch.context() as admission:
            admission.setattr(sqlite_queue, "time", setup_time)
            return native_turn(**kwargs)

    with monkeypatch.context() as setup:
        setup.setattr(storage, "relay_turn", initial_session)
        for runtime, session in (("codex", "target-session"), ("claude-code", "sender-session")):
            assert client.post("/relay/turn", json={"runtime": runtime, "session_ref": session, **scope}).status_code == 200
    assert storage.relay_turn == native_turn and sqlite_queue.time is native_time
    assert time.monotonic is native_monotonic
    sent = client.post("/relay/messages", json={"sender_runtime": "claude-code", "sender_session_ref": "sender-session",
        "recipient": "codex:target-session", "payload": "delayed-response-東京", **scope}).json()
    paths, events = [], []
    response_finished = threading.Event()
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            paths.append(self.path)
            body = self.rfile.read(int(self.headers["Content-Length"]))
            response = client.request("POST", self.path, content=body, headers={"content-type": "application/json"})
            if self.path == "/relay/turn":
                time.sleep(3)
            else:
                events.append("ack")
            try:
                self.send_response(response.status_code)
                self.send_header("Content-Length", str(len(response.content)))
                self.end_headers()
                self.wfile.write(response.content)
            except OSError:
                pass
            finally:
                response_finished.set()
        def log_message(self, *_args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    monkeypatch.setattr(hook._common, "PALLIUM_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(hook._common, "STATE_DIR", tmp_path)
    monkeypatch.setattr(hook._common, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(hook, "read_hook_input", lambda: {"cwd": str(tmp_path), "session_id": "target-session", "source": "resume"})
    monkeypatch.setattr(hook, "derive_container_ref", lambda *_: scope["container_ref"])
    def actor(*_args):
        if exhausted:
            hook._common._HOOK_DEADLINE = hook._common.HookDeadline(time.monotonic())
        return "actor"
    monkeypatch.setattr(hook, "derive_actor_ref", actor)
    monkeypatch.setattr(hook, "pin_container", lambda *_a, **_k: None)
    monkeypatch.setattr(hook, "_fetch_retrieval_fallback", lambda *_: [])
    original_emit = hook.emit_context
    def emit(text, event):
        events.append("emit")
        original_emit(text, event)
    monkeypatch.setattr(hook, "emit_context", emit)
    thread.start()
    try:
        started = time.monotonic()
        hook._HOOK_STARTED_AT = started
        with pytest.raises(SystemExit) as exited:
            hook.main()
        assert exited.value.code == 0 and time.monotonic() - started < 7
        if not exhausted:
            assert response_finished.wait(4)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)
    assert not thread.is_alive()
    delivery = client.get(f"/relay/messages/{sent['message_id']}", params=scope).json()["deliveries"][0]
    output = capsys.readouterr()
    if exhausted:
        assert paths == [] and "ack" not in events
        assert delivery["state"] == "pending" and delivery["attempts"] == 0
        assert "[Pallium Relay message" not in output.out
    else:
        assert paths == ["/relay/turn", "/relay/deliveries/ack"]
        assert events == ["emit", "ack"]
        assert delivery["state"] == "delivered" and delivery["attempts"] == 1
        assert "delayed-response-東京" in json.loads(output.out)["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("response", [
    None, _turn_response(),
    _turn_response([{**DELIVERY, "payload": "x" * 5000}]),
    {"error": "unavailable"},
])
def test_codex_session_start_without_rendered_delivery_does_not_ack(monkeypatch, response):
    hook = _load("codex_session_start_empty", "integrations/codex/hooks/session_start.py")
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": ".", "session_id": "target-session", "source": "startup",
    })
    monkeypatch.setattr(hook, "derive_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "pin_container", lambda *_a, **_k: None)
    monkeypatch.setattr(hook, "relay_turn", lambda *_a, **_k: response)
    monkeypatch.setattr(hook, "_fetch_retrieval_fallback", lambda *_: [])
    monkeypatch.setattr(hook, "acknowledge_relay", lambda *_a, **_k: pytest.fail("must not ACK"))
    outputs = []
    monkeypatch.setattr(hook, "emit_context", lambda text, *_a: outputs.append(text))
    with pytest.raises(SystemExit) as exited:
        hook.main()
    assert exited.value.code == 0
    assert all("[Pallium Relay message" not in output for output in outputs)


@pytest.mark.parametrize("failing_step", ["emit", "ack"])
def test_codex_session_start_emit_precedes_ack_even_on_failure(monkeypatch, failing_step):
    hook = _load("codex_session_start_failure", "integrations/codex/hooks/session_start.py")
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": ".", "session_id": "target-session", "source": "resume",
    })
    monkeypatch.setattr(hook, "derive_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "pin_container", lambda *_a, **_k: None)
    monkeypatch.setattr(hook, "relay_turn", lambda *_a, **_k: _turn_response([DELIVERY]))
    monkeypatch.setattr(hook, "_fetch_retrieval_fallback", lambda *_: pytest.fail("must skip orientation"))
    events = []
    def emit(*_args):
        events.append("emit")
        if failing_step == "emit":
            raise OSError("output unavailable")
    def ack(*_args, **_kwargs):
        events.append("ack")
        raise OSError("ack unavailable")
    monkeypatch.setattr(hook, "emit_context", emit)
    monkeypatch.setattr(hook, "acknowledge_relay", ack)
    with pytest.raises(SystemExit) as exited:
        hook.main()
    assert exited.value.code == 0
    assert events == (["emit"] if failing_step == "emit" else ["emit", "ack"])


def test_codex_session_start_actual_hook_input_output(monkeypatch, capsys):
    hook = _load("codex_session_start_io", "integrations/codex/hooks/session_start.py")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({
        "cwd": ".", "session_id": "target-session", "source": "resume",
    })))
    monkeypatch.setattr(hook, "derive_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "pin_container", lambda *_a, **_k: None)
    monkeypatch.setattr(hook, "relay_turn", lambda *_a, **_k: _turn_response([DELIVERY]))
    monkeypatch.setattr(hook, "_fetch_retrieval_fallback", lambda *_: pytest.fail("must skip orientation"))
    acknowledged = []
    monkeypatch.setattr(hook, "acknowledge_relay", lambda deliveries, **_k: acknowledged.extend(deliveries))
    with pytest.raises(SystemExit) as exited:
        hook.main()
    assert exited.value.code == 0
    output = json.loads(capsys.readouterr().out)
    assert output["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    context = output["hookSpecificOutput"]["additionalContext"]
    assert "Review the migration before editing." in context
    assert '"thread_ref":"target-session"' in context
    assert acknowledged == [DELIVERY]


def test_codex_session_start_invalid_scope_never_claims(monkeypatch):
    hook = _load("codex_session_start_invalid", "integrations/codex/hooks/session_start.py")
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": ".", "session_id": "target-session", "source": "startup",
    })
    monkeypatch.setattr(hook, "derive_container_ref", lambda *_: "bad\nscope")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "pin_container", lambda *_a, **_k: None)
    monkeypatch.setattr(hook, "relay_request", lambda *_a, **_k: pytest.fail("invalid scope must not claim"))
    monkeypatch.setattr(hook, "_fetch_retrieval_fallback", lambda *_: [])
    with pytest.raises(SystemExit) as exited:
        hook.main()
    assert exited.value.code == 0


def test_codex_session_start_clear_skips_relay(monkeypatch):
    hook = _load("codex_session_start_clear", "integrations/codex/hooks/session_start.py")
    monkeypatch.setattr(hook, "read_hook_input", lambda: {"source": "clear"})
    monkeypatch.setattr(hook, "relay_turn", lambda *_a, **_k: pytest.fail("clear must skip Relay"))
    with pytest.raises(SystemExit) as exited:
        hook.main()
    assert exited.value.code == 0


def test_codex_session_start_then_prompt_does_not_emit_acked_delivery_twice(monkeypatch):
    start = _load("codex_session_start_then_prompt", "integrations/codex/hooks/session_start.py")
    from integrations.codex.hooks import user_prompt_submit as prompt
    session = "target-session"
    container = "git:example/repo"
    monkeypatch.setattr(start, "read_hook_input", lambda: {
        "cwd": ".", "session_id": session, "source": "startup",
    })
    monkeypatch.setattr(start, "derive_container_ref", lambda *_: container)
    monkeypatch.setattr(start, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(start, "pin_container", lambda *_a, **_k: None)
    acknowledged = []
    outputs = []
    monkeypatch.setattr(start, "relay_turn", lambda *_a, **_k: _turn_response([DELIVERY]))
    monkeypatch.setattr(start, "emit_context", lambda text, *_a: outputs.append(text))
    monkeypatch.setattr(start, "acknowledge_relay", lambda deliveries, **_k: acknowledged.extend(deliveries))
    with pytest.raises(SystemExit):
        start.main()
    monkeypatch.setattr(prompt, "read_hook_input", lambda: {
        "cwd": ".", "session_id": session, "prompt": "hi",
    })
    monkeypatch.setattr(prompt, "resolve_container_ref", lambda *_a: container)
    monkeypatch.setattr(prompt, "derive_actor_ref", lambda *_a: "actor")
    monkeypatch.setattr(prompt, "discover_work_refs", lambda *_a: None)
    monkeypatch.setattr(prompt, "injected_work_ref", lambda *_a: None)
    monkeypatch.setattr(prompt, "structural_work_refs_payload", lambda *_a: None)
    monkeypatch.setattr(prompt, "check_dedup", lambda *_a: False)
    monkeypatch.setattr(prompt, "relay_turn", lambda *_a, **_k: _turn_response() if acknowledged else pytest.fail("not ACKed"))
    monkeypatch.setattr(prompt, "emit_context", lambda text, *_a: outputs.append(text))
    with pytest.raises(SystemExit):
        prompt.main()
    assert acknowledged == [DELIVERY]
    assert sum("[Pallium Relay message" in output for output in outputs) == 1


def test_claude_session_start_invalid_scope_never_claims(monkeypatch):
    hook = _load("claude_session_start_invalid", "integrations/claude-code/hooks/session_start.py")
    monkeypatch.setattr(
        hook, "read_hook_input",
        lambda: {"cwd": ".", "session_id": "target-session", "source": "resume"},
    )
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "bad\nscope")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "pin_container", lambda *_a, **_k: None)
    monkeypatch.setattr(hook, "register_claude_wake", lambda *_a, **_k: None)
    monkeypatch.setattr(
        hook, "relay_request",
        lambda *_a, **_k: pytest.fail("invalid scope must not claim Relay"),
    )
    monkeypatch.setattr(hook, "_fetch_orientation", lambda *_: [])
    with pytest.raises(SystemExit) as exited:
        hook.main()
    assert exited.value.code == 0


def test_claude_short_prompt_delivers_relay_before_memory_gate(monkeypatch):
    import threading
    import time
    from itertools import count
    from types import SimpleNamespace

    hook = _load("claude_prompt", "integrations/claude-code/hooks/user_prompt_submit.py")
    original_turn = hook.relay_turn
    common = original_turn.__globals__
    native_time, native_monotonic = common["time"], time.monotonic

    def relay_turn(*args, **kwargs):
        owner = threading.get_ident()
        ticks = count(step=.001).__next__
        turn_time = SimpleNamespace(**vars(native_time))
        turn_time.monotonic = lambda: ticks() if threading.get_ident() == owner else native_monotonic()
        try:
            with monkeypatch.context() as admission:
                admission.setitem(common, "time", turn_time)
                return original_turn(*args, **kwargs)
        finally:
            assert common["time"] is native_time
            assert time.monotonic is native_monotonic

    # This mocked protocol journey tests Relay-before-memory ordering, not lock latency.
    monkeypatch.setattr(hook, "relay_turn", relay_turn)
    _exercise_short_prompt(hook, monkeypatch, codex=False)
    assert common["time"] is native_time and time.monotonic is native_monotonic


def test_codex_short_prompt_delivers_relay_before_memory_gate(monkeypatch):
    from integrations.codex.hooks import user_prompt_submit as hook

    _exercise_short_prompt(hook, monkeypatch, codex=True)


@pytest.mark.parametrize(
    ("relative", "runtime", "batch"),
    [
        ("integrations/claude-code/hooks/common.py", "claude-code", False),
        ("integrations/codex/hooks/common.py", "codex", False),
        ("integrations/codex/hooks/common.py", "codex", True),
    ],
)
def test_relay_turn_replays_without_claiming_until_final_destination(
    monkeypatch, tmp_path: Path, relative: str, runtime: str, batch,
):
    common = _load(f"replay_{runtime}", relative)
    monkeypatch.setattr(common, "SESSIONS_DIR", tmp_path / "sessions")
    session_id = "replay-session"
    state_dir = tmp_path / "sessions"
    state_dir.mkdir()
    (state_dir / f"{session_id}.json").write_text(json.dumps({
        "container_ref": "git:old/repo",
        "last_confirmed_container_ref": "git:old/repo",
        "last_confirmed_endpoint_id": "relay-session-old",
        "last_confirmed_scope_generation": 0,
        "relay_turn_intent": {
            "runtime": runtime,
            "source_container_ref": "git:old/repo",
            "destination_container_ref": "git:middle/repo",
            "endpoint_id": "relay-session-old",
            "scope_generation": 0,
        },
    }), encoding="utf-8")
    replay_delivery = {**DELIVERY, "delivery_id": "replayed-delivery"}
    calls = []

    def request(method, path, body, *, timeout):
        calls.append(body)
        if body["container_ref"] == "git:middle/repo":
            return _turn_response(
                [],
                container_ref="git:middle/repo",
                endpoint_id="relay-session-old",
                scope_generation=1,
            )
        if body["container_ref"] == "git:new/repo":
            return _turn_response(
                [replay_delivery],
                container_ref="git:new/repo",
                endpoint_id="relay-session-old",
                scope_generation=2,
            )
        return None

    result = common.relay_turn(runtime, session_id, "git:new/repo", request=request,
                               **({"max_messages": 8} if batch else {}))
    assert result is not None
    assert [item["delivery_id"] for item in result["deliveries"]] == ["replayed-delivery"]
    assert [body["container_ref"] for body in calls] == [
        "git:middle/repo", "git:new/repo",
    ]
    assert calls[0]["max_chars"] == 1 and calls[0]["max_messages"] == 1
    assert calls[1].get("max_messages") == (8 if batch else None)
    state = json.loads((state_dir / f"{session_id}.json").read_text(encoding="utf-8"))
    assert state["last_confirmed_container_ref"] == "git:new/repo"
    assert state["last_confirmed_scope_generation"] == 2


@pytest.mark.parametrize(
    ("relative", "runtime"),
    [
        ("integrations/claude-code/hooks/common.py", "claude-code"),
        ("integrations/codex/hooks/common.py", "codex"),
    ],
)
def test_non_registering_hook_probe_omits_persisted_transition_fields(
    monkeypatch, tmp_path: Path, relative: str, runtime: str,
) -> None:
    common = _load(f"non_registering_{runtime}", relative)
    state_dir = tmp_path / "sessions"
    state_dir.mkdir()
    monkeypatch.setattr(common, "SESSIONS_DIR", state_dir)
    session_id = "non-registering-session"
    (state_dir / f"{session_id}.json").write_text(json.dumps({
        "container_ref": "git:old/repo",
        "last_confirmed_container_ref": "git:old/repo",
        "last_confirmed_endpoint_id": "relay-session-old",
        "last_confirmed_scope_generation": 0,
        "relay_turn_intent": {
            "runtime": runtime,
            "source_container_ref": "git:old/repo",
            "destination_container_ref": "git:middle/repo",
            "endpoint_id": "relay-session-old",
            "scope_generation": 0,
        },
    }), encoding="utf-8")
    calls = []

    def request(_method, _path, body, **_kwargs):
        calls.append(body)
        return None

    assert common.relay_turn(
        runtime, session_id, "git:new/repo",
        register_session=False, request=request,
    ) is None
    assert len(calls) == 1
    assert calls[0]["register_session"] is False
    assert not {
        "previous_container_ref",
        "previous_endpoint_id",
        "previous_scope_generation",
    }.intersection(calls[0])



@pytest.mark.parametrize((
    "runtime", "relative",
), [
    ("claude-code", "integrations/claude-code/hooks/common.py"),
    ("codex", "integrations/codex/hooks/common.py"),
])
def test_failed_provisional_switch_does_not_bounce_to_pinned_scope(
    monkeypatch, tmp_path: Path, runtime: str, relative: str,
):
    common = _load(f"provisional_{runtime}", relative)
    monkeypatch.setattr(common, "SESSIONS_DIR", tmp_path / f"{runtime}-sessions")
    monkeypatch.delenv("PALLIUM_HOOK_ACTOR_REF", raising=False)
    session_id = "provisional-session"
    common.pin_container(session_id, "git:old/repo")
    monkeypatch.setattr(common, "_identity_context", lambda _cwd: {
        "identity_cwd": "git:new/repo", "repo_config_fingerprint": "new",
    })
    monkeypatch.setattr(common, "derive_container_ref", lambda _cwd: "git:new/repo")
    monkeypatch.setattr(common, "_bounded_timeout", lambda _value: 0)
    assert common.resolve_container_ref("new", session_id, True, False) == "git:new/repo"
    common.derive_actor_ref("new", session_id)
    assert common.resolve_container_ref("new", session_id, True, False) == "git:new/repo"


@pytest.mark.parametrize((
    "runtime", "relative",
), [
    ("claude-code", "integrations/claude-code/hooks/common.py"),
    ("codex", "integrations/codex/hooks/common.py"),
])
def test_confirmed_switch_does_not_attach_old_identity_to_new_pin(
    monkeypatch, tmp_path: Path, runtime: str, relative: str,
):
    from itertools import count
    from types import SimpleNamespace
    import threading
    import time

    common = _load(f"confirmed_identity_{runtime}", relative)
    original_monotonic = time.monotonic
    # This state contract uses logical time; disk setup is covered by deadline tests.
    private_time = SimpleNamespace(**vars(common.time))
    private_time.monotonic = count(step=0.001).__next__
    monkeypatch.setattr(common, "time", private_time)
    replace_errors = []
    original_replace = common.os.replace

    def replace(source, destination):
        try:
            return original_replace(source, destination)
        except OSError as exc:
            replace_errors.append(repr(exc))
            raise

    private_os = SimpleNamespace(**vars(common.os))
    private_os.replace = replace
    monkeypatch.setattr(common, "os", private_os)
    sessions = tmp_path / f"{runtime}-confirmed-sessions"
    monkeypatch.setattr(common, "SESSIONS_DIR", sessions)
    sessions.mkdir()
    session_id = "confirmed-session"
    (sessions / f"{session_id}.json").write_text(json.dumps({
        "container_ref": "git:a",
        "last_confirmed_container_ref": "git:a",
        "last_confirmed_endpoint_id": "relay-session-e1",
        "last_confirmed_scope_generation": 0,
        "identity_cwd": "a",
        "repo_config_fingerprint": "a",
        "actor_ref": "actor-a",
    }), encoding="utf-8")
    contexts = {
        "a": {"identity_cwd": "a", "repo_config_fingerprint": "a"},
        "b": {"identity_cwd": "b", "repo_config_fingerprint": "b"},
    }
    monkeypatch.setattr(common, "_identity_context", lambda cwd: contexts[cwd])
    monkeypatch.setattr(common, "derive_container_ref", lambda cwd: f"git:{cwd}")
    monkeypatch.setattr(common, "_bounded_timeout", lambda _value: 0)
    monkeypatch.delenv("PALLIUM_HOOK_ACTOR_REF", raising=False)
    assert common.resolve_container_ref("b", session_id, True, False) == "git:b"
    common.derive_actor_ref("b", session_id)
    requests = []

    def request(*args, **kwargs):
        requests.append((args, kwargs))
        return _turn_response(container_ref="git:b", endpoint_id="relay-session-e1", scope_generation=1)

    result = common.relay_turn(runtime, session_id, "git:b", request=request)
    assert result is not None, {"replace_errors": replace_errors, "requests": requests, "state": common._read_session_state(session_id)}
    state = json.loads((sessions / f"{session_id}.json").read_text(encoding="utf-8"))
    assert state["container_ref"] == state["last_confirmed_container_ref"] == "git:b"
    assert state["last_confirmed_endpoint_id"] == "relay-session-e1"
    assert state["last_confirmed_scope_generation"] == 1
    assert not {"identity_cwd", "repo_config_fingerprint", "actor_ref", "provisional_identity_context"}.intersection(state)
    assert common.resolve_container_ref("a", session_id, True, False) == "git:a"
    assert time.monotonic is original_monotonic


def _legacy_scope_clock(common, monkeypatch):
    from itertools import count
    import time
    from types import SimpleNamespace

    # Scope outcomes use logical hook time; the paired native case owns expiry.
    native_monotonic = time.monotonic
    scoped_time = SimpleNamespace(**vars(common.time))
    scoped_time.monotonic = count(step=.001).__next__
    monkeypatch.setattr(common, "time", scoped_time)
    assert time.monotonic is native_monotonic


def test_claude_ordinary_batch_captures_then_flushes_before_individual_ack(client, monkeypatch, tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    monkeypatch.delitem(sys.modules, "common", raising=False)
    hook = _load("claude_timed_batch", "integrations/claude-code/hooks/user_prompt_submit.py")
    common = hook.relay_turn.__globals__
    scope = {"container_ref": "git:example.test/claude-batch"}
    sender = {"runtime": "codex", "session_ref": "sender", **scope}
    target = {"runtime": "claude-code", "session_ref": "target", **scope}
    for turn in (sender, target):
        result = client.post("/relay/turn", json=turn)
        assert result.status_code == 200, result.text
    sent = []
    for payload in ("界" * 8000, "fitting sibling"):
        result = client.post("/relay/messages", json={
            "sender_runtime": "codex", "sender_session_ref": "sender",
            "recipient": "claude-code:target", "payload": payload, **scope,
        })
        assert result.status_code == 200, result.text
        sent.append(result.json())
    events, saved = [], []
    prompt = "Capture the current ordinary prompt before returning the Relay batch."
    prompt_id = "00000000-0000-4000-8000-000000000001"

    class HTTP(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            body = json.loads(raw)
            events.append((self.path, time.monotonic(), body))
            response = client.post(self.path, content=raw, headers={"Content-Type": "application/json"})
            if self.path == "/items" and response.status_code == 200:
                saved.extend(response.json())
            self.send_response(response.status_code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(response.content)

        def log_message(self, *_args):
            pass

    class Buffer(io.BytesIO):
        def flush(self):
            events.append(("flush", time.monotonic(), None))
            super().flush()

    server = ThreadingHTTPServer(("127.0.0.1", 0), HTTP)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    output = SimpleNamespace(buffer=Buffer(), encoding="utf-8")
    try:
        monkeypatch.setitem(common, "PALLIUM_BASE_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setitem(common, "SESSIONS_DIR", tmp_path / "sessions")
        monkeypatch.setattr(hook, "read_hook_input", lambda: {
            "cwd": str(tmp_path), "session_id": "target", "prompt_id": prompt_id, "prompt": prompt,
        })
        monkeypatch.setattr(hook, "register_claude_wake", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(hook, "resolve_container_ref", lambda *_args: scope["container_ref"])
        monkeypatch.setattr(hook, "derive_actor_ref", lambda *_args: "actor")
        monkeypatch.setattr(hook, "discover_work_refs", lambda *_args: common["WorkRefDiscovery"]())
        monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_args: ([], 0))
        started = time.monotonic()
        with monkeypatch.context() as stream:
            stream.setattr(hook.sys, "stdout", output)
            with pytest.raises(SystemExit) as exited:
                hook.main()
        assert exited.value.code == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    capture = [(when, body) for path, when, body in events if path == "/items"]
    assert len(capture) == len(saved) == 1
    assert capture[0][1][0]["source_turn_id"] == prompt_id
    assert not any(path == "/item-and-query" for path, _, _ in events)
    assert [event for event, _, _ in events if event in {"/items", "flush", "/relay/deliveries/ack"}] == [
        "/items", "flush", "/relay/deliveries/ack", "/relay/deliveries/ack",
    ]
    assert all(when - started < 7 for path, when, _ in events if path == "/relay/deliveries/ack")
    rendered = output.buffer.getvalue().decode("utf-8")
    assert "fitting sibling" in rendered and "pallium_relay_status" in rendered
    source = client.get(f"/source/{saved[0]['source_item_id']}/context", params={
        **scope, "query_actor_ref": "actor", "query_visibility": "private",
    })
    assert source.status_code == 200, source.text
    assert any(item["content"] == prompt for item in source.json()["items"])
    for message in sent:
        delivery, = client.get(f"/relay/messages/{message['message_id']}", params=scope).json()["deliveries"]
        assert delivery["state"] == "delivered" and delivery["attempts"] == 1


@pytest.mark.parametrize("runtime", ["claude-code", "codex"])
def test_legacy_pin_bootstraps_endpoint_alias_and_queued_delivery(
    client, monkeypatch, tmp_path: Path, runtime: str, *, held_writer: bool = False,
):
    relative = "integrations/claude-code/hooks/common.py" if runtime == "claude-code" else "integrations/codex/hooks/common.py"
    common = _load(f"legacy_{runtime}", relative)
    _legacy_scope_clock(common, monkeypatch)
    monkeypatch.setattr(common, "SESSIONS_DIR", tmp_path / f"{runtime}-sessions")
    old = "git:legacy/old"
    new = "git:legacy/new"
    sender = "git:legacy/sender"
    old_response = client.post("/relay/turn", json={
        "runtime": runtime, "session_ref": "legacy-target", "container_ref": old,
    })
    assert old_response.status_code == 200
    endpoint = old_response.json()["session"]["endpoint_id"]
    assert client.post("/relay/sessions/name", json={
        "runtime": runtime, "session_ref": "legacy-target", "container_ref": old,
        "alias": "legacy-alias",
    }).status_code == 200
    assert client.post("/relay/turn", json={
        "runtime": runtime, "session_ref": "legacy-sender", "container_ref": sender,
    }).status_code == 200
    sent = client.post("/relay/messages", json={
        "sender_runtime": runtime, "sender_session_ref": "legacy-sender",
        "recipient": endpoint, "payload": "queued legacy delivery", "container_ref": sender,
    })
    assert sent.status_code == 200
    state_dir = common.SESSIONS_DIR
    state_dir.mkdir(parents=True)
    (state_dir / "legacy-target.json").write_text(json.dumps({
        "container_ref": old,
    }), encoding="utf-8")

    from contextlib import ExitStack

    writer = ExitStack()
    store = client.app.state.pallium_service._storage
    connection = None
    calls = []
    if held_writer:
        try:
            db = writer.enter_context(store._begin_relay_immediate())
            connection = db.connection().connection.driver_connection
            assert connection.in_transaction and store._relay_writer_lock.locked()
        except BaseException:
            writer.close()
            raise

    def request(method, path, body, *, timeout):
        calls.append((method, path))
        if method == "GET":
            assert path == "/relay/sessions"
            assert body == {"runtime": runtime, "session_ref": "legacy-target", "container_ref": old}
            if held_writer:
                assert connection.in_transaction and store._relay_writer_lock.locked()
            response = client.get(path, params=body)
            assert response.status_code == 200, response.text
            assert response.json()[0]["endpoint_id"] == endpoint
            if held_writer:
                assert connection.in_transaction and store._relay_writer_lock.locked()
                writer.close()
                assert not connection.in_transaction and not store._relay_writer_lock.locked()
        else:
            assert (method, path) == ("POST", "/relay/turn")
            assert calls == [("GET", "/relay/sessions"), ("POST", "/relay/turn")]
            if held_writer:
                assert not connection.in_transaction and not store._relay_writer_lock.locked()
            response = client.post(path, json=body)
        assert response.status_code == 200, response.text
        return response.json()

    try:
        result = common.relay_turn(runtime, "legacy-target", new, max_chars=1000, request=request)
    finally:
        writer.close()

    assert calls == [("GET", "/relay/sessions"), ("POST", "/relay/turn")]
    assert result["session"]["endpoint_id"] == endpoint
    assert result["session"]["alias"] == "legacy-alias"
    assert [item["payload"] for item in result["deliveries"]] == ["queued legacy delivery"]
    delivery, = result["deliveries"]
    assert delivery["attempts"] == 1
    assert client.post("/relay/deliveries/ack", json={
        "delivery_id": delivery["delivery_id"], "claim_token": delivery["claim_token"],
        "container_ref": new,
    }).status_code == 200
    status = client.get(f"/relay/messages/{sent.json()['message_id']}", params={"container_ref": new})
    assert status.status_code == 200, status.text
    assert status.json()["deliveries"][0]["state"] == "delivered"


@pytest.mark.parametrize("runtime", ["claude-code", "codex"])
def test_legacy_pin_identity_read_does_not_acquire_held_writer(client, monkeypatch, tmp_path, runtime):
    test_legacy_pin_bootstraps_endpoint_alias_and_queued_delivery(
        client, monkeypatch, tmp_path, runtime, held_writer=True,
    )


@pytest.mark.parametrize("runtime", ["claude-code", "codex"])
@pytest.mark.parametrize("state", ["closed", "unreachable"])
def test_legacy_pin_read_preserves_final_inactive_move_refusal(
    client, monkeypatch, tmp_path, runtime, state, *, preflight="functional",
):
    from storage.sqlite_schema import RelaySessionRecord

    relative = "integrations/claude-code/hooks/common.py" if runtime == "claude-code" else "integrations/codex/hooks/common.py"
    common = _load(f"inactive_legacy_{runtime}", relative)
    if preflight != "native-delay":
        _legacy_scope_clock(common, monkeypatch)
    monkeypatch.setattr(common, "SESSIONS_DIR", tmp_path / "inactive-sessions")
    old, new = "git:legacy/old", "git:legacy/new"
    identity = {"runtime": runtime, "session_ref": "legacy-target", "container_ref": old}
    response = client.post("/relay/turn", json=identity)
    assert response.status_code == 200, response.text
    endpoint = response.json()["session"]["endpoint_id"]
    store = client.app.state.pallium_service._storage
    with store._relay_session_factory.begin() as db:
        db.get(RelaySessionRecord, endpoint).state = state
    common.SESSIONS_DIR.mkdir(parents=True)
    state_path = common.SESSIONS_DIR / "legacy-target.json"
    state_path.write_text(json.dumps({"container_ref": old}), encoding="utf-8")
    calls = []

    def request(method, path, body, *, timeout):
        response = client.request(method, path, **({"params": body} if method == "GET" else {"json": body}))
        calls.append((method, path, response.status_code))
        if method == "GET":
            assert response.status_code == 200
            row, = response.json()
            assert row["endpoint_id"] == endpoint
            if state == "closed":
                assert row["state"] == "closed"
            else:
                assert row["destination_health"] == "unreachable"
            if preflight != "functional":
                import time
                time.sleep(0.8)  # Cross the unchanged .75-second hook preflight budget.
            return response.json()
        assert response.status_code == 409, response.text
        assert response.json() == {"detail": "Relay transition source is not active"}
        return None  # Existing transport's HTTP-error result; the native CAS refused.

    assert common.relay_turn(runtime, "legacy-target", new, request=request) is None
    expected = [("GET", "/relay/sessions", 200)]
    if preflight != "native-delay":
        expected.append(("POST", "/relay/turn", 409))
    assert calls == expected
    local = json.loads(state_path.read_text(encoding="utf-8"))
    assert local["container_ref"] == old
    assert local["last_confirmed_endpoint_id"] == endpoint
    assert local["relay_turn_intent"]["destination_container_ref"] == new
    current = client.get("/relay/sessions", params=identity)
    assert current.status_code == 200
    assert current.json()[0]["endpoint_id"] == endpoint
    assert current.json()[0]["scope_generation"] == 0
    destination = client.get("/relay/sessions", params={**identity, "container_ref": new})
    assert destination.status_code == 200 and destination.json() == []


@pytest.mark.parametrize("preflight", ["native-delay", "semantic-delay"])
def test_legacy_pin_delayed_preflight_keeps_native_deadline_and_scope_semantics(
    client, monkeypatch, tmp_path, preflight,
):
    test_legacy_pin_read_preserves_final_inactive_move_refusal(
        client, monkeypatch, tmp_path, "codex", "closed", preflight=preflight,
    )


@pytest.mark.parametrize("runtime", ["claude-code", "codex"])
@pytest.mark.parametrize("invalid", [
    "none", "not_list", "empty", "multiple", "not_object", "runtime", "session",
    "container", "endpoint", "bool_generation", "negative_generation", "fraction_generation",
])
def test_legacy_pin_identity_read_rejects_ambiguous_or_mismatched_response(monkeypatch, tmp_path, runtime, invalid):
    relative = "integrations/claude-code/hooks/common.py" if runtime == "claude-code" else "integrations/codex/hooks/common.py"
    common = _load(f"malformed_legacy_{runtime}", relative)
    _legacy_scope_clock(common, monkeypatch)
    monkeypatch.setattr(common, "SESSIONS_DIR", tmp_path / "malformed-sessions")
    common.SESSIONS_DIR.mkdir(parents=True)
    state_path = common.SESSIONS_DIR / "legacy-target.json"
    original = json.dumps({"container_ref": "git:legacy/old"}).encode()
    state_path.write_bytes(original)
    row = {"runtime": runtime, "session_ref": "legacy-target", "container_ref": "git:legacy/old",
           "endpoint_id": "relay-session-" + "1" * 32, "scope_generation": 0}
    if invalid in {"runtime", "session", "container", "endpoint"}:
        field = {"runtime": "runtime", "session": "session_ref", "container": "container_ref", "endpoint": "endpoint_id"}[invalid]
        row[field] = "" if invalid == "endpoint" else "other"
    if invalid.endswith("generation"):
        row["scope_generation"] = {"bool_generation": True, "negative_generation": -1, "fraction_generation": 1.5}[invalid]
    response = {"none": None, "not_list": row, "empty": [], "multiple": [row, row], "not_object": [None]}.get(invalid, [row])
    calls = []

    def request(method, path, body, *, timeout):
        calls.append((method, path, body))
        return response

    assert common.relay_turn(runtime, "legacy-target", "git:legacy/new", request=request) is None
    assert calls == [("GET", "/relay/sessions", {"runtime": runtime, "session_ref": "legacy-target", "container_ref": "git:legacy/old"})]
    assert state_path.read_bytes() == original


@pytest.mark.parametrize(
    ("relative", "runtime", "imported"),
    [
        ("integrations/claude-code/hooks/user_prompt_submit.py", "claude-code", False),
        ("integrations/codex/hooks/user_prompt_submit.py", "codex", True),
    ],
)

def test_project_switch_uses_atomic_turn_transition_without_relay_close(
    monkeypatch, relative, runtime, imported
):
    from time import monotonic

    if imported:
        from integrations.codex.hooks import user_prompt_submit as hook
    else:
        hook = _load("claude_switch", relative)
    session_id = "target"
    old_container = "git:old/repo"
    new_container = "git:new/repo"
    session_dir = hook.relay_turn.__globals__["SESSIONS_DIR"]
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / f"{session_id}.json").write_text(json.dumps({
        "container_ref": old_container,
        "last_confirmed_container_ref": old_container,
        "last_confirmed_endpoint_id": "relay-session-old",
        "last_confirmed_scope_generation": 0,
    }), encoding="utf-8")
    monkeypatch.setattr(
        hook, "read_hook_input",
        lambda: {"cwd": ".", "session_id": session_id, "prompt": "hi"},
    )
    monkeypatch.setattr(hook, "check_dedup", lambda *_: False)
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: new_container)
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_: ([], 0))
    calls = []
    turn_globals = hook.relay_turn.__globals__
    diagnostics = []

    def trace_phase(stage, original):
        def traced(*args, **kwargs):
            remaining_before = turn_globals["remaining_safe_time"]()
            started = monotonic()
            result = original(*args, **kwargs)
            diagnostics.append({
                "stage": stage,
                "elapsed_seconds": monotonic() - started,
                "remaining_before": remaining_before,
                "remaining_after": turn_globals["remaining_safe_time"](),
                "result": result if stage == "intent_write" else result is not None,
            })
            return result
        return traced

    for name, stage in (
        ("_acquire_session_lock", "session_lock"),
        ("_read_session_state", "state_read"),
        ("_write_session_state_locked", "intent_write"),
    ):
        monkeypatch.setitem(turn_globals, name, trace_phase(stage, turn_globals[name]))

    def relay(method, path, body, *, timeout):
        calls.append((method, path, body, timeout))
        assert path == "/relay/turn"
        return _turn_response(
            [], container_ref=new_container,
            endpoint_id="relay-session-old", scope_generation=1,
        )

    monkeypatch.setattr(hook, "relay_request", relay)
    monkeypatch.setattr(hook, "pallium_request", lambda *_a, **_k: None)
    if imported:
        monkeypatch.setattr(hook, "emit_context", lambda *_: None)
    else:
        monkeypatch.setattr(hook, "register_claude_wake", lambda *_a, **_k: None)

    with pytest.raises(SystemExit):
        hook.main()

    assert len(calls) == 1, diagnostics
    assert calls[0][1] == "/relay/turn"
    assert calls[0][2]["container_ref"] == new_container
    assert calls[0][2]["previous_container_ref"] == old_container
    assert calls[0][2]["previous_endpoint_id"] == "relay-session-old"
    assert calls[0][2]["previous_scope_generation"] == 0
    state = json.loads((session_dir / f"{session_id}.json").read_text(encoding="utf-8"))
    assert state["last_confirmed_container_ref"] == new_container
    assert state["last_confirmed_endpoint_id"] == "relay-session-old"
    assert state["last_confirmed_scope_generation"] == 1

@pytest.mark.parametrize(
    ("relative", "imported"),
    [
        ("integrations/claude-code/hooks/user_prompt_submit.py", False),
        ("integrations/codex/hooks/user_prompt_submit.py", True),
    ],
)
def test_slash_and_duplicate_turns_never_claim(monkeypatch, relative, imported):
    if imported:
        from integrations.codex.hooks import user_prompt_submit as hook
    else:
        hook = _load("claude_skip", relative)
    payload = {"cwd": ".", "session_id": "target", "prompt": "/command"}
    monkeypatch.setattr(hook, "read_hook_input", lambda: payload)
    monkeypatch.setattr(hook, "relay_request", lambda *_a, **_k: pytest.fail("slash command must not claim"))
    hook.main()

    payload["prompt"] = "a duplicate model prompt"
    monkeypatch.setattr(hook, "check_dedup", lambda *_: True)
    if imported:
        calls = []
        monkeypatch.setattr(
            hook, "relay_request",
            lambda *_a, **_k: calls.append((_a, _k)) or _turn_response(),
        )
        hook.main()
        assert len(calls) == 1
    else:
        monkeypatch.setattr(
            hook, "relay_request",
            lambda *_a, **_k: pytest.fail("Claude duplicate must not claim"),
        )
        hook.main()


def test_codex_combined_output_is_relay_first_and_bounded(monkeypatch):
    from integrations.codex.hooks import user_prompt_submit as hook

    payload = {
        "cwd": ".",
        "session_id": "target",
        "prompt": "Please inspect the migration details and prior decisions carefully.",
    }
    monkeypatch.setattr(hook, "read_hook_input", lambda: payload)
    monkeypatch.setattr(hook, "check_dedup", lambda *_: False)
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_: ([], 0))
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(
        hook, "relay_request",
        lambda *_a, **_k: _turn_response([DELIVERY], has_more=True, remaining_count=2),
    )
    monkeypatch.setattr(
        hook,
        "pallium_request",
        lambda *_a, **_k: {
            "source_item_id": "request-1",
            "injectable_blocks": [{
                "title": "Prior",
                "memory_object_id": "memory-1",
                "text": "x" * 2200,
                "expand_available": False,
            }],
        },
    )
    monkeypatch.setattr(hook, "acknowledge_relay", lambda *_a, **_k: None)
    outputs = []
    monkeypatch.setattr(hook, "emit_context", lambda text, _event: outputs.append(text))
    with pytest.raises(SystemExit):
        hook.main()
    relay_text, scope_line = outputs[0].rsplit("\n\n", 1)
    assert relay_text.startswith("[Pallium Relay")
    assert relay_text.endswith("[Relay: 2 more; Pallium continues.]")
    assert len(relay_text) <= 2400
    assert len(scope_line) <= 2400
    assert json.loads(
        scope_line.removeprefix("[Pallium scope — ").removesuffix("]")
    ) == {
        "container_ref": "git:example/repo", "thread_ref": "target",
        "actor_ref": "actor", "agent_ref": "codex", "visibility": "private",
    }


def test_claude_relay_uses_utf8_and_skips_memory_after_a_claim(monkeypatch):
    from io import BytesIO

    hook = _load("claude_utf8", "integrations/claude-code/hooks/user_prompt_submit.py")
    session_dir = hook.relay_turn.__globals__["SESSIONS_DIR"]
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "utf8.lock").write_bytes(b"0")
    monkeypatch.setattr(hook, "read_hook_input", lambda: {"cwd": ".", "session_id": "utf8", "prompt": "a sufficiently long prompt that must not query memory"})
    monkeypatch.setattr(hook, "check_dedup", lambda *_: False)
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_: ([], 0))
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(
        hook,
        "relay_request",
        lambda *_args, **_kwargs: _turn_response([{**DELIVERY, "payload": "review → then continue"}], has_more=True, remaining_count=1),
    )
    monkeypatch.setattr(hook, "pallium_request", lambda *_args, **_kwargs: pytest.fail("claimed Relay must not wait for memory"))
    acknowledgements = []
    monkeypatch.setattr(hook, "acknowledge_relay", lambda deliveries, **_scope: acknowledgements.append(deliveries))

    class Cp1252Output:
        encoding = "cp1252"

        def __init__(self):
            self.buffer = BytesIO()

    output = Cp1252Output()
    monkeypatch.setattr(hook.sys, "stdout", output)
    with pytest.raises(SystemExit):
        hook.main()

    rendered = output.buffer.getvalue().decode("utf-8")
    relay_text, scope_line = rendered.rstrip().rsplit("\n\n", 1)
    assert "→" in relay_text
    assert relay_text.endswith("[Relay: 1 more; Pallium continues.]")
    assert len(relay_text) <= 2400
    assert len(scope_line) <= 2400
    assert json.loads(
        scope_line.removeprefix("[Pallium scope — ").removesuffix("]")
    ) == {
        "container_ref": "git:example/repo", "thread_ref": "utf8",
        "actor_ref": "actor", "agent_ref": "claude-code", "visibility": "private",
    }
    assert acknowledgements == [[{**DELIVERY, "payload": "review → then continue"}]]

@pytest.mark.parametrize(
    ("name", "relative", "runtime"),
    [
        ("claude_unsafe_backlog", "integrations/claude-code/hooks/user_prompt_submit.py", "claude-code"),
        ("codex_unsafe_backlog", "integrations/codex/hooks/user_prompt_submit.py", "codex"),
    ],
)
def test_unsafe_only_relay_backlog_does_not_skip_memory(monkeypatch, name, relative, runtime):
    hook = _load(name, relative)
    monkeypatch.setattr(hook, "read_hook_input", lambda: {"cwd": ".", "session_id": "unsafe", "prompt": "a sufficiently long prompt for memory retrieval"})
    monkeypatch.setattr(hook, "check_dedup", lambda *_: False)
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_: ([], 0))
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "relay_request", lambda *_args, **_kwargs: _turn_response([{**DELIVERY, "payload": "unsafe\x00legacy"}], has_more=True, remaining_count=1))
    memory_calls = []
    monkeypatch.setattr(hook, "pallium_request", lambda *args, **kwargs: memory_calls.append((args, kwargs)) or None)
    acknowledgements = []
    monkeypatch.setattr(hook, "acknowledge_relay", lambda deliveries, **_scope: acknowledgements.append(deliveries))
    emitted = []
    if runtime == "codex":
        monkeypatch.setattr(hook, "emit_context", lambda *args: emitted.append(args))
    else:
        monkeypatch.setattr(hook, "emit_utf8", lambda *args, **kwargs: emitted.append(args) or True)

    with pytest.raises(SystemExit):
        hook.main()

    assert memory_calls
    assert acknowledgements == []
    assert emitted
    assert emitted[0][0].startswith("[Pallium scope — ")
    assert "[Pallium Relay message" not in emitted[0][0]


def test_claude_stop_emits_rendered_subset_before_ack(monkeypatch):
    hook = _load("claude_stop_relay", "integrations/claude-code/hooks/stop.py")
    deliveries = [{**DELIVERY, "payload": "first ✓"}, {**DELIVERY, "delivery_id": "relay-delivery-2", "payload": "second"}]
    calls = []
    monkeypatch.setattr(hook, "read_hook_input", lambda: {"cwd": ".", "session_id": "target"})
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "register_claude_wake", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        hook, "relay_request",
        lambda method, path, payload, *, timeout: calls.append((method, path, payload, timeout)) or _turn_response(deliveries, has_more=True, remaining_count=1),
    )
    events = []
    monkeypatch.setattr(hook, "_emit_relay", lambda text: events.append(("emit", text)))
    monkeypatch.setattr(
        hook, "acknowledge_relay",
        lambda claimed, **_scope: events.append(("ack", list(claimed))) or claimed[:1],
    )
    original_format = hook.format_relay
    formatted = []
    monkeypatch.setattr(
        hook, "format_relay",
        lambda rendered, **kwargs: formatted.append((rendered, kwargs))
        or original_format(rendered, **kwargs),
    )

    with pytest.raises(SystemExit) as stopped:
        hook.main()

    assert stopped.value.code == 2
    assert calls == [("POST", "/relay/turn", {
        "runtime": "claude-code", "session_ref": "target", "container_ref": "git:example/repo",
        "max_chars": 2360, "claude_turn_admission": "none",
    }, 0.75)]
    assert [event[0] for event in events] == ["emit", "ack"]
    output = events[0][1]
    assert "first ✓" in output and "second" in output
    assert events[1][1] == deliveries
    relay_text, scope_line = output.rstrip().rsplit("\n\n", 1)
    assert relay_text.endswith("[Relay: 1 more; Pallium continues.]")
    assert json.loads(
        scope_line.removeprefix("[Pallium scope — ").removesuffix("]")
    ) == {
        "container_ref": "git:example/repo", "thread_ref": "target",
        "actor_ref": "actor", "agent_ref": "claude-code", "visibility": "private",
    }
    assert formatted == [
        (deliveries, {"budget_chars": 2400, "remaining_count": 1}),
    ]


def _claude_stop_with_delivery(monkeypatch, name, registration_results):
    hook = _load(name, "integrations/claude-code/hooks/stop.py")
    events, payloads = [], []
    results = iter(registration_results)
    monkeypatch.setattr(hook, "read_hook_input", lambda: {"cwd": ".", "session_id": "target"})
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(
        hook, "register_claude_wake",
        lambda *_a, **kwargs: events.append(("register", kwargs["idle"])) or next(results),
    )
    monkeypatch.setattr(
        hook, "relay_request",
        lambda _m, _p, payload, **_k: events.append(("pickup",))
        or payloads.append(payload) or _turn_response([DELIVERY]),
    )
    monkeypatch.setattr(hook, "_emit_relay", lambda _text: events.append(("emit",)))
    monkeypatch.setattr(
        hook, "acknowledge_relay", lambda claimed, **_k: events.append(("ack",)) or claimed,
    )
    return hook, events, payloads


def test_claude_stop_confirms_busy_before_emitting_opted_out_turn(monkeypatch):
    hook, events, payloads = _claude_stop_with_delivery(
        monkeypatch, "claude_stop_busy_first", [True],
    )
    with pytest.raises(SystemExit) as stopped:
        hook.main()
    assert stopped.value.code == 2
    assert payloads[0]["claude_turn_admission"] == "none"
    assert events == [("register", False), ("pickup",), ("emit",), ("ack",)]


@pytest.mark.parametrize("busy_result", [False, None])
def test_claude_stop_leaves_lease_when_busy_is_unconfirmed(monkeypatch, busy_result):
    hook, events, _payloads = _claude_stop_with_delivery(
        monkeypatch, "claude_stop_busy_unconfirmed", [busy_result, busy_result],
    )
    monkeypatch.setattr(hook, "claude_wake_credentials_usable", lambda: True)
    monkeypatch.setattr(hook, "claude_scope_move_pending", lambda *_: False)
    hook.main()  # No exit 2: no emit, no ACK; the claim lease returns the delivery.
    assert events == [("register", False), ("pickup",), ("register", False)]


@pytest.mark.parametrize("busy_result", [False, None])
def test_claude_stop_without_native_credentials_keeps_legacy_turn(monkeypatch, busy_result):
    hook, events, payloads = _claude_stop_with_delivery(
        monkeypatch, "claude_stop_legacy", [busy_result],
    )
    monkeypatch.setattr(hook, "claude_wake_credentials_usable", lambda: False)
    with pytest.raises(SystemExit) as stopped:
        hook.main()
    assert stopped.value.code == 2
    assert "claude_turn_admission" not in payloads[0]
    assert events == [("register", False), ("pickup",), ("emit",), ("ack",)]


def test_claude_stop_without_deliveries_flags_turn_and_ends_idle(monkeypatch):
    hook, events, payloads = _claude_stop_with_delivery(
        monkeypatch, "claude_stop_empty_flagged", [True, True],
    )
    monkeypatch.setattr(
        hook, "relay_request",
        lambda _m, _p, payload, **_k: events.append(("pickup",))
        or payloads.append(payload) or _turn_response([]),
    )
    hook.main()
    assert payloads[0]["claude_turn_admission"] == "none"
    assert events == [("register", False), ("pickup",), ("register", True)]


def test_claude_stop_output_failure_stays_busy_without_ack(monkeypatch):
    hook, events, _payloads = _claude_stop_with_delivery(
        monkeypatch, "claude_stop_busy_emit_failure", [True],
    )
    monkeypatch.setattr(hook, "_emit_relay", lambda _text: (_ for _ in ()).throw(OSError("closed")))
    hook.main()  # No exit 2 and no ACK; the claim lease returns the delivery.
    assert events == [("register", False), ("pickup",)]


def test_claude_turn_admission_rides_every_remap_request(monkeypatch, tmp_path: Path):
    common = _load("claude_turn_admission_remap", "integrations/claude-code/hooks/common.py")
    state_dir = tmp_path / "sessions"
    state_dir.mkdir()
    monkeypatch.setattr(common, "SESSIONS_DIR", state_dir)
    (state_dir / "remap-session.json").write_text(json.dumps({
        "relay_turn_intent": {
            "runtime": "claude-code", "source_container_ref": None,
            "destination_container_ref": "git:middle/repo", "endpoint_id": None,
            "scope_generation": 0,
        },
    }), encoding="utf-8")
    calls = []

    def request(_method, _path, body, **_kwargs):
        calls.append(body)
        middle = body["container_ref"] == "git:middle/repo"
        return _turn_response(
            [], container_ref=body["container_ref"],
            endpoint_id="relay-session-remap", scope_generation=0 if middle else 1,
        )

    assert common.relay_turn(
        "claude-code", "remap-session", "git:new/repo",
        request=request, claude_turn_admission="none",
    )
    assert [body["container_ref"] for body in calls] == ["git:middle/repo", "git:new/repo"]
    assert all(body["claude_turn_admission"] == "none" for body in calls)


def test_claude_stop_invalid_scope_never_claims(monkeypatch):
    hook = _load("claude_stop_invalid_scope", "integrations/claude-code/hooks/stop.py")
    monkeypatch.setattr(
        hook, "read_hook_input",
        lambda: {"cwd": ".", "session_id": "target", "transcript_path": ""},
    )
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "bad\nscope")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    registrations = []
    monkeypatch.setattr(
        hook, "register_claude_wake",
        lambda *_a, **kwargs: registrations.append(kwargs["idle"]),
    )
    monkeypatch.setattr(
        hook, "relay_request",
        lambda *_a, **_k: pytest.fail("invalid scope must not claim Relay"),
    )

    hook.main()
    assert registrations == [False]


def test_claude_stop_does_not_claim_during_recursive_continuation(monkeypatch):
    hook = _load("claude_stop_recursive", "integrations/claude-code/hooks/stop.py")
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": ".", "session_id": "target", "stop_hook_active": True,
    })
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "register_claude_wake", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(hook, "relay_request", lambda *_args, **_kwargs: pytest.fail("recursive Stop must not claim"))

    hook.main()


def test_acknowledge_relay_returns_only_successful_acknowledgments(monkeypatch):
    common = _load("claude_ack_success", "integrations/claude-code/hooks/common.py")
    responses = iter([{"state": "delivered"}, None])
    monkeypatch.setattr(common, "relay_request", lambda *_args, **_kwargs: next(responses))
    second = {**DELIVERY, "delivery_id": "relay-delivery-2"}

    assert common.acknowledge_relay([DELIVERY, second], container_ref="container") == [DELIVERY]

def test_claude_stop_emits_and_leaves_lease_when_acknowledgment_fails(monkeypatch, capsys):
    hook = _load("claude_stop_ack_failure", "integrations/claude-code/hooks/stop.py")
    monkeypatch.setattr(hook, "read_hook_input", lambda: {"cwd": ".", "session_id": "target"})
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "register_claude_wake", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(hook, "relay_request", lambda *_args, **_kwargs: _turn_response([DELIVERY]))
    monkeypatch.setattr(hook, "acknowledge_relay", lambda *_args, **_kwargs: [])

    with pytest.raises(SystemExit) as stopped:
        hook.main()
    assert stopped.value.code == 2
    assert "Review the migration" in capsys.readouterr().err


def test_claude_stop_does_not_ack_when_emission_fails(monkeypatch):
    hook = _load("claude_stop_emit_failure", "integrations/claude-code/hooks/stop.py")
    registrations = []
    acknowledgements = []
    monkeypatch.setattr(hook, "read_hook_input", lambda: {"cwd": ".", "session_id": "target"})
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(
        hook, "register_claude_wake",
        lambda *_args, **kwargs: registrations.append(kwargs["idle"]),
    )
    monkeypatch.setattr(hook, "relay_request", lambda *_args, **_kwargs: _turn_response([DELIVERY]))
    monkeypatch.setattr(hook, "_emit_relay", lambda _text: (_ for _ in ()).throw(OSError("closed")))
    monkeypatch.setattr(
        hook, "acknowledge_relay",
        lambda deliveries, **_kwargs: acknowledgements.append(deliveries),
    )

    hook.main()

    assert acknowledgements == []
    assert registrations == [False]


@pytest.mark.parametrize("broken_format", [False, True])
def test_claude_stop_rearms_only_after_confirmed_empty_pickup(monkeypatch, broken_format):
    hook = _load("claude_stop_rearm_" + str(broken_format), "integrations/claude-code/hooks/stop.py")
    registrations = []
    monkeypatch.setattr(hook, "read_hook_input", lambda: {"cwd": ".", "session_id": "target"})
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "register_claude_wake", lambda *_args, **kwargs: registrations.append(kwargs["idle"]))
    monkeypatch.setattr(
        hook, "relay_request",
        lambda *_args, **_kwargs: _turn_response([DELIVERY] if broken_format else []),
    )
    if broken_format:
        monkeypatch.setattr(hook, "format_relay", lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError()))

    hook.main()
    assert registrations == ([False] if broken_format else [False, True])


def test_claude_stop_emits_unicode_to_utf8_stderr_buffer(monkeypatch):
    from io import BytesIO

    hook = _load("claude_stop_utf8_stderr", "integrations/claude-code/hooks/stop.py")

    class Cp1252Error:
        encoding = "cp1252"

        def __init__(self):
            self.buffer = BytesIO()

    monkeypatch.setattr(hook, "read_hook_input", lambda: {"cwd": ".", "session_id": "target"})
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "register_claude_wake", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(hook, "relay_request", lambda *_args, **_kwargs: _turn_response([{**DELIVERY, "payload": "review → ✓"}]))
    monkeypatch.setattr(hook, "acknowledge_relay", lambda deliveries, **_kwargs: deliveries)
    output = Cp1252Error()
    monkeypatch.setattr(hook.sys, "stderr", output)

    with pytest.raises(SystemExit) as stopped:
        hook.main()
    assert stopped.value.code == 2
    assert "review → ✓" in output.buffer.getvalue().decode("utf-8")


def test_storage_budget_reserves_notice_without_dropping_claim(client, monkeypatch):
    common = _load("claude_boundary_format", "integrations/claude-code/hooks/common.py")
    from itertools import count
    from types import SimpleNamespace
    import time

    from storage import sqlite_queue

    # This character-budget journey must not depend on host admission setup speed.
    original_monotonic = time.monotonic
    private_time = SimpleNamespace(**vars(time))
    private_time.monotonic = count(step=0.001).__next__
    monkeypatch.setattr(sqlite_queue, "time", private_time)
    assert sqlite_queue.time is not time
    assert sqlite_queue.time.sleep is time.sleep
    assert time.monotonic is original_monotonic

    scope = {"container_ref": "git:example/repo", "actor_ref": "actor"}
    sender = "s" * 255
    target = "t" * 255
    payload = "x" * 1500

    for runtime, session in (("codex", sender), ("claude-code", target)):
        assert client.post("/relay/turn", json={
            "runtime": runtime, "session_ref": session, **scope,
        }).status_code == 200

    def send(message_id: str, body: str):
        response = client.post("/relay/messages", json={
            "sender_runtime": "codex", "sender_session_ref": sender,
            "recipient": f"claude-code:{target}", "message_id": message_id,
            "payload": body, **scope,
        })
        assert response.status_code == 200
        return response.json()["message_id"]

    baseline_id = send("a" * 128, payload)
    baseline = client.post("/relay/turn", json={
        "runtime": "claude-code", "session_ref": target, "max_chars": 10_000, **scope,
    }).json()["deliveries"]
    baseline_text, _ = common.format_relay(baseline)
    boundary = len(baseline_text)
    assert client.post("/relay/deliveries/ack", json={
        "delivery_id": baseline[0]["delivery_id"], "claim_token": baseline[0]["claim_token"], **scope,
    }).status_code == 200

    near_id = send("b" * 128, payload)
    fits_id = send("fits", "fits")
    spill_id = send("spill", "fits")
    turn = client.post("/relay/turn", json={
        "runtime": "claude-code", "session_ref": target, "max_chars": common.RELAY_TURN_BUDGET, **scope,
    }).json()
    rendered, rendered_deliveries = common.format_relay(
        turn["deliveries"],
        budget_chars=common.RELAY_OUTPUT_BUDGET,
        remaining_count=turn["remaining_count"],
    )

    assert baseline_id != near_id
    assert [delivery["message_id"] for delivery in turn["deliveries"]] == [near_id, fits_id]
    near, fits = turn["deliveries"]
    assert near["content_truncated"] and 0 < near["next_offset"] == len(near["payload"]) < len(payload)
    assert fits["payload"] == "fits" and not fits["content_truncated"]
    assert rendered_deliveries == turn["deliveries"]
    assert rendered.endswith("[Relay: 1 more; Pallium continues.]")
    assert len(rendered) <= common.RELAY_OUTPUT_BUDGET
    assert fits_id != near_id
    assert turn["has_more"] is True and turn["remaining_count"] == 1
    overflow = client.get(f"/relay/messages/{spill_id}", params=scope)
    assert overflow.status_code == 200, overflow.text
    pending, = overflow.json()["deliveries"]
    assert (pending["state"], pending["attempts"]) == ("pending", 0)


@pytest.mark.parametrize(
    ("name", "relative"),
    [
        ("claude_deadline", "integrations/claude-code/hooks/common.py"),
        ("codex_deadline", "integrations/codex/hooks/common.py"),
    ],
)
def test_hook_deadline_clamps_requests_and_skips_when_exhausted(
    monkeypatch, name, relative
):
    common = _load(name, relative)
    now = [100.0]
    common.start_hook_deadline(
        2.0, host_reserve=0.5, clock=lambda: now[0]
    )
    observed = []

    def timeout(_request, timeout):
        observed.append(timeout)
        raise TimeoutError

    monkeypatch.setattr(common, "_urlopen", timeout)
    assert common.relay_request("POST", "/relay/turn", {}, timeout=3.0) is None
    assert observed == [1.5]

    now[0] = 101.75
    assert common.pallium_request("GET", "/health") is None
    assert observed == [1.5]


@pytest.mark.parametrize(
    ("kind", "relative"),
    [
        ("session-start", "integrations/codex/hooks/session_start.py"),
    ],
)
@pytest.mark.parametrize(
    ("case", "optional_start", "queries", "emits", "enriched", "times_out"),
    [
        ("success", 2.0, True, True, True, False),
        ("optional-timeout", 2.0, True, True, False, True),
        ("child-exhausted", 6.0, False, True, False, False),
        ("parent-exhausted", 7.0, False, False, False, False),
    ],
)
def test_codex_optional_memory_request_preserves_scope_emission_budget(
    monkeypatch, capsys, tmp_path, kind, relative, case, optional_start, queries, emits, enriched, times_out,
):
    from types import SimpleNamespace

    hook = _load(f"scope_reserve_{kind}_{case}", relative)
    common = hook._common
    monkeypatch.setattr(common, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(common, "STATE_DIR", tmp_path / "state")
    logical_now = [0.0]
    parent_deadlines = []
    acknowledgements = []
    memory_requests = []

    def clock():
        return logical_now[0]

    monkeypatch.setattr(hook, "_HOOK_STARTED_AT", 0.0, raising=False)
    monkeypatch.setattr(hook, "time", SimpleNamespace(monotonic=clock))

    def start_deadline(seconds, *, host_reserve=0.0):
        assert seconds == 8 and host_reserve == 1
        deadline = common.start_hook_deadline(8, host_reserve=1, clock=clock)
        parent_deadlines.append(deadline)
        logical_now[0] = optional_start
        return deadline

    monkeypatch.setattr(hook, "start_hook_deadline", start_deadline)
    monkeypatch.setattr(hook, "read_hook_input", lambda: (
        {"cwd": ".", "session_id": "target-session", "prompt": "Review these migration details carefully."}
        if kind == "prompt" else
        {"cwd": ".", "session_id": "target-session", "source": "resume"}
    ))
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_args: "actor")

    def empty_turn(*_args, **_kwargs):
        logical_now[0] = optional_start
        return _turn_response()

    monkeypatch.setattr(hook, "relay_turn", empty_turn)
    monkeypatch.setattr(hook, "acknowledge_relay", lambda *args, **kwargs: acknowledgements.append(args))
    if kind == "prompt":
        monkeypatch.setattr(hook, "record_codex_hook_execution", lambda **_kwargs: None)
        monkeypatch.setattr(hook, "record_codex_wake_event", lambda **_kwargs: None)
        monkeypatch.setattr(hook, "check_dedup", lambda *_args: False)
        monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_args: ([], 0))
        monkeypatch.setattr(hook, "resolve_container_ref", lambda *_args: "git:example/repo")
        monkeypatch.setattr(hook, "discover_work_refs", lambda *_args: common.WorkRefDiscovery())
    else:
        monkeypatch.setattr(hook, "derive_container_ref", lambda *_args: "git:example/repo")
        monkeypatch.setattr(hook, "pin_container", lambda *_args, **_kwargs: None)

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps({
                "injectable_blocks": [{
                    "title": "Prior decision", "memory_object_id": "memory-1",
                    "text": "optional enrichment", "expand_available": False,
                }],
            }).encode("utf-8")

    def consume_optional_request(request, *, timeout):
        memory_requests.append((request, timeout))
        logical_now[0] += timeout
        if times_out:
            raise TimeoutError("controlled optional request timeout")
        return Response()

    monkeypatch.setattr(common, "_urlopen", consume_optional_request)

    with pytest.raises(SystemExit):
        hook.main()

    assert common.hook_deadline() is parent_deadlines[0]
    assert (parent_deadlines[0].deadline, parent_deadlines[0].reserve, parent_deadlines[0].clock) == (
        8.0, 1.0, clock,
    )
    assert acknowledgements == []

    captured = capsys.readouterr()
    if not emits:
        assert captured.out == ""
        assert "hook output unavailable" in captured.err
    else:
        lines = captured.out.splitlines()
        assert len(lines) == 1
        output = json.loads(lines[0])["hookSpecificOutput"]
        assert output["hookEventName"] == ("UserPromptSubmit" if kind == "prompt" else "SessionStart")
        context = output["additionalContext"]
        scope_line = next(line for line in context.splitlines() if line.startswith("[Pallium scope — "))
        assert json.loads(scope_line.removeprefix("[Pallium scope — ").removesuffix("]")) == {
            "container_ref": "git:example/repo", "thread_ref": "target-session",
            "actor_ref": "actor", "agent_ref": "codex", "visibility": "private",
        }
        assert ("optional enrichment" in context) is enriched

    assert bool(memory_requests) is queries
    if queries:
        request, timeout = memory_requests[0]
        expected_path = "/item-and-query" if kind == "prompt" else "/query"
        assert request.full_url.endswith(expected_path)
        assert timeout == (0.0 if case == "child-exhausted" else 4.0)
    if not emits:
        assert logical_now[0] == optional_start
    elif queries:
        assert logical_now[0] == 6.0


@pytest.mark.parametrize(
    ("case", "capture_start"),
    [
        ("enrichment-exhausted", 6.1),
        ("fast-success", 2.0),
        ("slow-late-result", 5.6),
        ("server-body-accepted-hook-return", 5.6),
        ("emit-failure", 5.6),
        ("format-failure", 2.0),
        ("malformed-list", 2.0),
        ("unsafe-source", 2.0),
        ("malformed-block", 2.0),
        ("global-exhaustion", 7.0),
        ("outer-worker-constructor-failure", 2.0),
        ("outer-worker-start-refusal", 2.0),
        ("outer-worker-start-after-entry", 2.0),
    ],
)
def test_codex_prompt_capture_survives_enrichment_cutoff(
    client, monkeypatch, tmp_path, capsys, case, capture_start,
):
    """Keep the single user capture alive while optional enrichment yields to scope."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    import urllib.request
    from types import SimpleNamespace

    from core.contracts import QueryResult
    from core.models import InjectableBlock

    hook = _load(f"prompt_capture_{case}", "integrations/codex/hooks/user_prompt_submit.py")
    common = hook._common
    monkeypatch.setattr(common, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(common, "STATE_DIR", tmp_path / "state")
    container_ref = "git:example/repo"
    actor_ref = "actor"
    prompt = "Preserve this migration decision before enriching the prompt."
    logical_now = [0.0]
    monkeypatch.setattr(hook, "_HOOK_STARTED_AT", 0.0, raising=False)
    monkeypatch.setattr(hook, "time", SimpleNamespace(monotonic=lambda: logical_now[0]))
    capture_started = threading.Event()
    release_capture = threading.Event()
    capture_finished = threading.Event()
    request_started = threading.Event()
    request_finished = threading.Event()
    scope_emitted = threading.Event()
    emit_during_request = []
    capture_response = {}
    capture_errors = []
    capture_requests = []
    event_order = []
    hook_result = {}
    hook_finished = threading.Event()
    acknowledgements = []
    hold_capture = case in {
        "slow-late-result", "server-body-accepted-hook-return", "emit-failure",
    }
    expects_capture = case != "global-exhaustion"

    def start_deadline(seconds, *, host_reserve=0.0):
        assert seconds == 8 and host_reserve == 1
        return common.start_hook_deadline(
            seconds, host_reserve=host_reserve, clock=lambda: logical_now[0],
        )

    monkeypatch.setattr(hook, "start_hook_deadline", start_deadline)
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": str(tmp_path), "session_id": "target-session", "prompt": prompt,
    })
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_args: actor_ref)
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_args: container_ref)
    monkeypatch.setattr(hook, "discover_work_refs", lambda *_args: common.WorkRefDiscovery())
    monkeypatch.setattr(hook, "check_dedup", lambda *_args: False)
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_args: ([], 0))
    monkeypatch.setattr(hook, "record_codex_hook_execution", lambda **_kwargs: None)
    monkeypatch.setattr(hook, "record_codex_wake_event", lambda **_kwargs: None)

    def empty_turn(*_args, **_kwargs):
        logical_now[0] = capture_start
        return _turn_response()

    monkeypatch.setattr(hook, "relay_turn", empty_turn)
    monkeypatch.setattr(
        hook, "acknowledge_relay",
        lambda *args, **kwargs: acknowledgements.append((args, kwargs)),
    )
    # Keep the combined route's retrieval bounded while exercising real capture,
    # route validation, persistence, and source-context readback.
    injected = case in {
        "fast-success", "format-failure", "unsafe-source", "malformed-block",
    }
    query_result = QueryResult(
        results=[],
        injectable_blocks=[InjectableBlock(
            result_id="memory-result", block_type="memory", title="Prior decision",
            text="optional enrichment", evidence=[], memory_object_id="memory-1",
        )] if injected else [],
    )
    monkeypatch.setattr(client.app.state.pallium_service, "query", lambda *_args, **_kwargs: query_result)

    class CaptureHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            capture_started.set()
            event_order.append("capture")
            capture_requests.append(self.path)
            try:
                if hold_capture and not release_capture.wait(5):
                    raise TimeoutError("test did not release held capture")
                response = client.post(
                    self.path, content=body,
                    headers={"content-type": "application/json"},
                )
                capture_response.update(status=response.status_code, body=response.json())
                response_body = response.content
                if case == "malformed-list":
                    response_body = json.dumps(["malformed response"]).encode("utf-8")
                elif case == "unsafe-source":
                    response_body = json.dumps({
                        **response.json(), "source_item_id": "bad\nsource-id",
                    }).encode("utf-8")
                elif case == "malformed-block":
                    response_body = json.dumps({
                        **response.json(), "injectable_blocks": [1],
                    }).encode("utf-8")
                self.send_response(response.status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response_body)))
                self.end_headers()
                try:
                    self.wfile.write(response_body)
                except OSError:
                    pass
            except BaseException as exc:
                capture_errors.append(exc)
                try:
                    self.send_error(500)
                except OSError:
                    pass
            finally:
                capture_finished.set()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), CaptureHandler)
    server.daemon_threads = True
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    monkeypatch.setattr(common, "PALLIUM_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(
        common, "_build_opener",
        lambda *_handlers: urllib.request.build_opener(urllib.request.ProxyHandler({})),
    )

    original_request = hook.pallium_request

    def observe_request(*args, **kwargs):
        event_order.append("request")
        request_started.set()
        try:
            return original_request(*args, **kwargs)
        finally:
            request_finished.set()

    monkeypatch.setattr(hook, "pallium_request", observe_request)
    original_emit = hook.emit_context
    emit_attempted = threading.Event()

    def observe_emit(*args, **kwargs):
        if case == "emit-failure":
            logical_now[0] = 6.1
            emit_attempted.set()
            raise OSError("controlled stdout failure")
        result = original_emit(*args, **kwargs)
        emit_during_request.append(not request_finished.is_set())
        if case in {"slow-late-result", "server-body-accepted-hook-return"}:
            logical_now[0] = 8.0 if case == "server-body-accepted-hook-return" else 6.1
        if case in {
            "outer-worker-constructor-failure", "outer-worker-start-refusal",
            "outer-worker-start-after-entry",
        }:
            event_order.append("scope")
        scope_emitted.set()
        return result

    monkeypatch.setattr(hook, "emit_context", observe_emit)
    if case == "format-failure":
        original_format = hook.format_injection

        def fail_enrichment(blocks, *args, **kwargs):
            if blocks:
                raise ValueError("controlled enrichment formatting failure")
            return original_format(blocks, *args, **kwargs)

        monkeypatch.setattr(hook, "format_injection", fail_enrichment)

    worker_failure = {
        "outer-worker-constructor-failure": "constructor",
        "outer-worker-start-refusal": "start",
        "outer-worker-start-after-entry": "start-after-entry",
    }.get(case)
    if worker_failure:
        class ControlledThread:
            def __init__(self, *, target, daemon):
                assert daemon is True
                if worker_failure == "constructor":
                    raise RuntimeError("controlled thread constructor failure")
                self.target = target
                self.started = False

            def start(self):
                if worker_failure == "start":
                    raise RuntimeError("controlled thread start refusal")
                self.started = True
                self.target()
                if worker_failure == "start-after-entry":
                    raise RuntimeError("controlled ambiguous start failure")

            def join(self, timeout=None):
                if not self.started:
                    raise RuntimeError("controlled unstarted thread join")

        monkeypatch.setattr(
            hook, "threading",
            SimpleNamespace(Thread=ControlledThread, Lock=threading.Lock),
        )

    def run_hook():
        try:
            hook.main()
        except SystemExit as exc:
            hook_result["exit"] = exc.code
        except BaseException as exc:
            hook_result["error"] = exc
        finally:
            hook_result["request_finished_at_exit"] = request_finished.is_set()
            hook_finished.set()

    server_thread.start()
    worker = threading.Thread(target=run_hook, daemon=True)
    worker.start()
    emitted_while_capture_live = False
    request_pending_at_hook_return = False
    capture_pending_at_hook_return = False
    try:
        if case == "global-exhaustion":
            assert hook_finished.wait(3), "globally exhausted hook did not settle"
        else:
            assert request_started.wait(3), "the hook did not attempt its one capture request"
        if hold_capture:
            observed_output = emit_attempted if case == "emit-failure" else scope_emitted
            assert observed_output.wait(1.0), "scope handling did not reach the enrichment cutoff"
            emitted_while_capture_live = not request_finished.is_set()
            if case == "server-body-accepted-hook-return":
                assert hook_finished.wait(3), "hook did not return at the parent deadline"
                request_pending_at_hook_return = not request_finished.is_set()
                capture_pending_at_hook_return = not capture_finished.is_set()
        else:
            assert hook_finished.wait(3), "the exhausted-enrichment capture did not settle"
    finally:
        release_capture.set()
        capture_settled = capture_finished.wait(4) if expects_capture else not capture_started.is_set()
        request_settled = request_finished.wait(4) if request_started.is_set() else True
        hook_settled = hook_finished.wait(4)
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)
        worker.join(timeout=2)

    assert capture_settled and hook_settled and not worker.is_alive()
    assert not server_thread.is_alive()
    assert not capture_errors
    if expects_capture:
        assert capture_response.get("status") == 200
        assert capture_requests == ["/item-and-query"]
        assert request_settled
    else:
        assert capture_requests == [] and capture_response == {}
    assert hook_result.get("exit") == 0 and "error" not in hook_result
    assert acknowledgements == []
    if case in {"slow-late-result", "server-body-accepted-hook-return", "emit-failure"}:
        assert emitted_while_capture_live, "hook output handling must happen while capture remains in flight"
    if case in {"slow-late-result", "server-body-accepted-hook-return"}:
        assert emit_during_request == [True]
    if case == "server-body-accepted-hook-return":
        assert request_pending_at_hook_return and not hook_result["request_finished_at_exit"]
        assert capture_started.is_set() and capture_pending_at_hook_return
    if case == "emit-failure":
        assert hook_result["request_finished_at_exit"]

    output_lines = [line for line in capsys.readouterr().out.splitlines() if line]
    if case in {"global-exhaustion", "emit-failure"}:
        assert output_lines == []
        if expects_capture:
            source_item_id = capture_response["body"]["source_item_id"]
            stored = client.get(
                f"/source/{source_item_id}/context",
                params={"container_ref": container_ref, "query_actor_ref": actor_ref,
                        "query_visibility": "private"},
            )
            assert stored.status_code == 200, stored.text
            assert any(item["content"] == prompt for item in stored.json()["items"])
        return

    assert expects_capture
    assert len(output_lines) == 1
    output = json.loads(output_lines[0])["hookSpecificOutput"]
    assert output["hookEventName"] == "UserPromptSubmit"
    context = output["additionalContext"]
    scope_line = next(line for line in context.splitlines() if line.startswith("[Pallium scope — "))
    scope = json.loads(scope_line.removeprefix("[Pallium scope — ").removesuffix("]"))
    assert {key: scope[key] for key in (
        "container_ref", "thread_ref", "actor_ref", "agent_ref", "visibility",
    )} == {
        "container_ref": container_ref,
        "thread_ref": "target-session",
        "actor_ref": actor_ref,
        "agent_ref": "codex",
        "visibility": "private",
    }
    if case in {"fast-success", "outer-worker-start-after-entry"}:
        if case == "fast-success":
            assert "optional enrichment" in context
        else:
            assert "optional enrichment" not in context
        assert scope["request_source_item_id"] == capture_response["body"]["source_item_id"]
    else:
        assert "optional enrichment" not in context
        assert "request_source_item_id" not in scope
    if worker_failure in {"constructor", "start"}:
        assert event_order.index("scope") < event_order.index("request")
    elif worker_failure == "start-after-entry":
        assert event_order.index("request") < event_order.index("scope")
    if worker_failure:
        assert event_order.count("request") == 1
    assert "bad\nsource-id" not in context

    source_item_id = capture_response["body"]["source_item_id"]
    stored = client.get(
        f"/source/{source_item_id}/context",
        params={
            "container_ref": container_ref,
            "query_actor_ref": actor_ref,
            "query_visibility": "private",
        },
    )
    assert stored.status_code == 200, stored.text
    assert any(
        item["source_item_id"] == source_item_id and item["content"] == prompt
        for item in stored.json()["items"]
    )


@pytest.mark.parametrize(
    "failure", ["constructor", "start", "start-after-entry", "start-after-fallback", "completion-clock", "join", "late-completion"],
)
def test_codex_prompt_worker_failures_preserve_scope_without_replay(
    monkeypatch, tmp_path, capsys, failure,
):
    from types import SimpleNamespace
    import threading
    import time

    hook = _load(f"prompt_worker_failure_{failure}", "integrations/codex/hooks/user_prompt_submit.py")
    monkeypatch.setattr(hook, "_HOOK_STARTED_AT", time.monotonic(), raising=False)
    common = hook._common
    now = [0.0]
    clock_calls = [0]
    requests = []
    joins = []
    acknowledgements = []
    fallback_finished = threading.Event()
    late_target_entered = threading.Event()
    late_worker_finished = threading.Event()
    late_worker_errors = []

    def clock():
        clock_calls[0] += 1
        if failure == "completion-clock" and clock_calls[0] == 2:
            raise RuntimeError("controlled completion clock failure")
        return now[0]

    monkeypatch.setattr(hook, "start_hook_deadline", lambda seconds, **kwargs:
        common.start_hook_deadline(seconds, host_reserve=1, clock=clock))
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "cwd": str(tmp_path), "session_id": "target-session",
        "prompt": "Preserve this worker-failure capture attempt.",
    })
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_args: "actor")
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_args: "git:example/repo")
    monkeypatch.setattr(hook, "discover_work_refs", lambda *_args: common.WorkRefDiscovery())
    monkeypatch.setattr(hook, "check_dedup", lambda *_args: False)
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_args: ([], 0))
    monkeypatch.setattr(hook, "record_codex_hook_execution", lambda **_kwargs: None)
    monkeypatch.setattr(hook, "record_codex_wake_event", lambda **_kwargs: None)
    monkeypatch.setattr(hook, "relay_turn", lambda *_args, **_kwargs: _turn_response())
    monkeypatch.setattr(hook, "acknowledge_relay", lambda *args, **kwargs: acknowledgements.append(args))
    def request(*args, **kwargs):
        requests.append((args, kwargs))
        fallback_finished.set()
        if failure == "late-completion":
            now[0] = 6.1
            return {
                "source_item_id": "source-late",
                "injectable_blocks": [{
                    "title": "Late result", "memory_object_id": "late-memory",
                    "text": "late enrichment must be discarded", "expand_available": False,
                }],
            }
        return {"source_item_id": "source-1", "injectable_blocks": []}

    monkeypatch.setattr(hook, "pallium_request", request)

    class ControlledThread:
        def __init__(self, *, target, daemon):
            assert daemon is True
            if failure == "constructor":
                raise RuntimeError("controlled thread constructor failure")
            self.target = target
            self.started = False

        def run_after_fallback(self):
            if fallback_finished.wait(2):
                late_target_entered.set()
                try:
                    self.target()
                finally:
                    late_worker_finished.set()
            else:
                late_worker_errors.append("fallback did not finish")
                late_worker_finished.set()

        def start(self):
            if failure == "start":
                raise RuntimeError("controlled thread start failure")
            if failure == "start-after-fallback":
                self.worker = threading.Thread(
                    target=self.run_after_fallback, daemon=True,
                )
                self.worker.start()
                self.started = True
                raise RuntimeError("controlled ambiguous start before target entry")
            self.started = True
            self.target()
            if failure == "start-after-entry":
                raise RuntimeError("controlled ambiguous start failure")

        def join(self, timeout=None):
            joins.append(timeout)
            if failure in {"join", "start"}:
                raise RuntimeError("controlled thread join failure")
            if failure == "start-after-fallback":
                self.worker.join(timeout)

    monkeypatch.setattr(
        hook, "threading",
        SimpleNamespace(Thread=ControlledThread, Lock=threading.Lock),
    )
    with pytest.raises(SystemExit) as exited:
        hook.main()

    assert exited.value.code == 0
    assert acknowledgements == []
    assert len(requests) == 1
    assert late_worker_errors == []
    if failure == "start-after-fallback":
        assert late_target_entered.is_set() and late_worker_finished.is_set()
    assert all(kwargs["deadline"] is common.hook_deadline() for _, kwargs in requests)
    if failure == "constructor":
        assert joins == []
    elif failure == "start":
        assert len(joins) == 1
    elif failure == "start-after-entry":
        assert len(joins) == 1
    elif failure == "start-after-fallback":
        assert len(joins) == 1
    else:
        assert len(joins) == 2
    output_lines = [line for line in capsys.readouterr().out.splitlines() if line]
    assert len(output_lines) == 1
    output = json.loads(output_lines[0])["hookSpecificOutput"]
    assert output["hookEventName"] == "UserPromptSubmit"
    context = output["additionalContext"]
    assert "[Pallium scope — " in context
    assert "Preserve this worker-failure capture attempt." not in context
    if failure in {"constructor", "start", "completion-clock", "late-completion"}:
        assert "request_source_item_id" not in context
    if failure == "late-completion":
        assert "late enrichment must be discarded" not in context
    if failure == "join":
        assert len(joins) == 2


@pytest.mark.parametrize(
    ("name", "relative", "returns_acknowledged"),
    [
        (
            "claude_ack_deadline",
            "integrations/claude-code/hooks/common.py",
            True,
        ),
        (
            "codex_ack_deadline",
            "integrations/codex/hooks/common.py",
            False,
        ),
    ],
)
def test_relay_ack_batch_stops_at_shared_deadline(
    monkeypatch, name, relative, returns_acknowledged
):
    common = _load(name, relative)
    now = [0.0]
    common.start_hook_deadline(
        0.8, host_reserve=0.1, clock=lambda: now[0]
    )
    observed = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b"{}"

    def respond(_request, timeout):
        observed.append(timeout)
        now[0] = 0.71
        return Response()

    monkeypatch.setattr(common, "_urlopen", respond)
    second = {
        **DELIVERY,
        "delivery_id": "relay-delivery-2",
        "claim_token": "relay-claim-2",
    }
    result = common.acknowledge_relay(
        [DELIVERY, second, *[{**second, "delivery_id": f"relay-delivery-{index}"}
                               for index in range(3, 9)]], container_ref="container"
    )

    assert observed == [0.5]
    if returns_acknowledged:
        assert result == [DELIVERY]
    else:
        assert result == []


@pytest.mark.parametrize(
    ("attempts", "claim_attempt", "possible_redelivery"),
    [
        (1, "1", "false"), (2, "2", "true"), (None, "unknown", "unknown"),
        (True, "unknown", "unknown"), (1.5, "unknown", "unknown"),
        ("2", "unknown", "unknown"), (0, "unknown", "unknown"),
        (-1, "unknown", "unknown"), (2**53 - 1, str(2**53 - 1), "true"),
        (2**53, "unknown", "unknown"), (float("inf"), "unknown", "unknown"),
        (float("nan"), "unknown", "unknown"), (1.0, "1", "false"),
    ],
)
@pytest.mark.parametrize(
    ("name", "relative"),
    [
        ("claude_common", "integrations/claude-code/hooks/common.py"),
        ("codex_common", "integrations/codex/hooks/common.py"),
    ],
)
def test_relay_formatter_exposes_normalized_redelivery_envelope(name, relative, attempts, claim_attempt, possible_redelivery):
    common = _load(name, relative)
    delivery = {**DELIVERY, "attempts": attempts, "delivery_id": "relay-Ünicode-😀"}
    text, rendered = common.format_relay([delivery])
    assert rendered == [delivery]
    assert "delivery_id: relay-Ünicode-😀" in text
    assert f"claim_attempt: {claim_attempt}" in text
    assert "possible_redelivery: " + possible_redelivery in text
    assert "Check exact delivery_id in context/artifacts." in text
    assert "Skip completed actions; if unknown, inspect target state before irreversible retry." in text
    assert "Attempts do not prove emission/actions." in text
    assert "ACK: receipt, not completion" in text
    assert (
        "Check exact delivery_id in context/artifacts. Skip completed actions; if unknown, inspect target state before irreversible retry. "
        "Attempts do not prove emission/actions. ACK: receipt, not completion"
    ) in text


def test_relay_formatter_redelivery_envelope_respects_budget_without_acknowledging_omitted_delivery():
    common = _load("codex_common_budget", "integrations/codex/hooks/common.py")
    delivery = {**DELIVERY, "attempts": 2}
    full, _ = common.format_relay([delivery])
    exact, included = common.format_relay([delivery], budget_chars=len(full))
    over, omitted = common.format_relay([delivery], budget_chars=len(full) - 1)
    assert exact == full and included == [delivery]
    assert over == "" and omitted == []


@pytest.mark.parametrize(
    ("runtime", "relative", "codex"),
    [
        ("claude-code", "integrations/claude-code/hooks/user_prompt_submit.py", False),
        ("codex", "integrations/codex/hooks/user_prompt_submit.py", True),
    ],
)
@pytest.mark.parametrize(
    "advance_empty_optional_lookup",
    [False, True],
    ids=["normal-deadline", "empty-discovery-optional-lookup"],
)
@pytest.mark.parametrize("hold_pin_reader", [False, True], ids=["unheld-reader", "held-reader"])
def test_configured_actor_hook_registers_and_delivers_across_git_containers(
    client, monkeypatch, tmp_path: Path, runtime: str, relative: str, codex: bool,
    advance_empty_optional_lookup: bool, hold_pin_reader: bool,
):
    """Relay delivery crosses containers and configured actor metadata."""
    from itertools import count
    from types import SimpleNamespace
    import time

    from storage import sqlite_queue

    original_monotonic = time.monotonic
    private_time = SimpleNamespace(**vars(time))
    private_time.monotonic = count(step=0.001).__next__
    monkeypatch.setattr(sqlite_queue, "time", private_time)
    assert sqlite_queue.time is not time
    assert sqlite_queue.time.sleep is time.sleep
    assert time.monotonic is original_monotonic

    # This functional test checks delivery; acquisition-deadline behavior is covered separately.
    # This test drives an ordinary turn; native wake/trace workers have separate coverage.
    monkeypatch.setattr("app.dependencies.schedule_claude_relay_wake", lambda *_args, **_kwargs: None)
    hook = _load(f"stable_actor_{runtime}", relative)
    lookup_calls = []
    discoveries = []
    if advance_empty_optional_lookup:
        common_namespace = hook.structural_work_refs_payload.__globals__
        monkeypatch.setitem(common_namespace, "_HOOK_DEADLINE", common_namespace["_HOOK_DEADLINE"])
        logical_now = [0.0]
        original_start_deadline = hook.start_hook_deadline

        def start_private_deadline(seconds, *, host_reserve=0.0):
            return original_start_deadline(
                seconds, host_reserve=host_reserve, clock=lambda: logical_now[0]
            )

        monkeypatch.setattr(hook, "start_hook_deadline", start_private_deadline)
        original_repository_scope_ref = common_namespace["repository_scope_ref"]

        def delayed_repository_scope_ref(cwd):
            lookup_calls.append(cwd)
            result = original_repository_scope_ref(cwd)
            logical_now[0] += 7.01
            return result

        monkeypatch.setitem(
            common_namespace, "repository_scope_ref", delayed_repository_scope_ref
        )
        original_discover_work_refs = hook.discover_work_refs

        def observe_discovery(cwd):
            discovery = original_discover_work_refs(cwd)
            discoveries.append(discovery)
            return discovery

        monkeypatch.setattr(hook, "discover_work_refs", observe_discovery)
    repos = []
    for name, git_name in (("source", "Source Git Name"), ("target", "Target Git Name")):
        repo = tmp_path / name
        repo.mkdir()
        subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", git_name], cwd=repo, check=True, capture_output=True)
        repos.append(repo)
    source, target = repos
    monkeypatch.setitem(hook.derive_actor_ref.__globals__, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_args: ([], 0))
    monkeypatch.setattr(hook, "check_dedup", lambda *_args: False)
    monkeypatch.setattr(hook, "pallium_request", lambda *_args, **_kwargs: None)
    import threading

    reader_opened, reader_release = threading.Event(), threading.Event()
    reader_workers, reader_results, ack_calls = [], [], []
    common_namespace = hook.relay_turn.__globals__
    original_open = common_namespace["_open_atomic_state_file"]

    from contextlib import contextmanager

    @contextmanager
    def held_open(path):
        with original_open(path) as stream:
            if threading.current_thread() in reader_workers:
                reader_opened.set()
                reader_release.wait()
            yield stream

    if hold_pin_reader:
        monkeypatch.setitem(common_namespace, "_open_atomic_state_file", held_open)

    def relay(method, path, body, *, timeout):
        response = client.request(method, path, json=body)
        assert response.status_code == 200, response.text
        result = response.json()
        if hold_pin_reader and result.get("deliveries"):
            worker = threading.Thread(target=lambda: reader_results.append(
                common_namespace["get_pinned_container"]("target-session")
            ))
            reader_workers.append(worker)
            worker.start()
            assert reader_opened.wait(1)
        return result

    def acknowledge(deliveries, *, container_ref):
        ack_calls.append(len(deliveries))
        if hold_pin_reader:
            assert reader_workers[0].is_alive()
        for delivery in deliveries:
            response = client.post("/relay/deliveries/ack", json={
                "delivery_id": delivery["delivery_id"], "claim_token": delivery["claim_token"],
                "container_ref": container_ref,
            })
            assert response.status_code == 200, response.text
        return deliveries if runtime == "claude-code" else None

    monkeypatch.setattr(hook, "relay_request", relay)
    monkeypatch.setattr(hook, "acknowledge_relay", acknowledge)
    emitted: list[str] = []
    if codex:
        monkeypatch.setattr(hook, "emit_context", lambda text, _event: emitted.append(text))
    else:
        monkeypatch.setattr(hook, "emit_utf8", lambda text, **_kwargs: emitted.append(text) or True)
        monkeypatch.setattr(hook, "register_claude_wake", lambda *_args, **_kwargs: True)

    payload = {"cwd": str(source), "session_id": "source-session", "prompt": "hi"}
    monkeypatch.setenv("PALLIUM_HOOK_ACTOR_REF", "מפעיל מקור")
    monkeypatch.setattr(hook, "read_hook_input", lambda: payload)
    with pytest.raises(SystemExit):
        hook.main()
    payload = {"cwd": str(target), "session_id": "target-session", "prompt": "hi"}
    monkeypatch.setenv("PALLIUM_HOOK_ACTOR_REF", "操作员目标")
    monkeypatch.setattr(hook, "read_hook_input", lambda: payload)
    with pytest.raises(SystemExit):
        hook.main()

    target_container = hook.resolve_container_ref(str(target), "target-session")
    sessions = client.get("/relay/sessions", params={"container_ref": target_container}).json()
    assert [(row["runtime"], row["session_ref"]) for row in sessions] == [(runtime, "target-session")]
    target_endpoint = sessions[0]["endpoint_id"]
    source_container = hook.resolve_container_ref(str(source), "source-session")
    sent = client.post("/relay/messages", json={
        "sender_runtime": runtime, "sender_session_ref": "source-session",
        "recipient": target_endpoint, "payload": "cross-container delivery",
        "container_ref": source_container,
    })
    assert sent.status_code == 200, sent.text
    payload = {"cwd": str(target), "session_id": "target-session", "prompt": "deliver this"}
    monkeypatch.setattr(hook, "read_hook_input", lambda: payload)
    try:
        with pytest.raises(SystemExit):
            hook.main()
    finally:
        reader_release.set()
        for worker in reader_workers:
            worker.join(1)
            assert not worker.is_alive()
    assert any("cross-container delivery" in text for text in emitted)
    assert sum("cross-container delivery" in text for text in emitted) == 1
    assert ack_calls == [1]
    assert client.get(f"/relay/messages/{sent.json()['message_id']}", params={"container_ref": target_container}).json()["deliveries"][0]["state"] == "delivered"
    assert "relay_turn_intent" not in common_namespace["_read_session_state"]("target-session")
    if hold_pin_reader:
        assert reader_results == [target_container]
    if advance_empty_optional_lookup:
        assert discoveries and all(not discovery.structural_refs for discovery in discoveries)
        assert lookup_calls == []


_CODEX_ENTRY_PROBE_DRIVER = r'''
import importlib.machinery
import os
from pathlib import Path
import runpy
import sys
import time

delay = float(sys.argv[2])
original = importlib.machinery.SourceFileLoader.exec_module
Path.home = classmethod(lambda cls: Path(sys.argv[3]))

def observed_exec_module(loader, module):
    original(loader, module)
    if getattr(loader, "name", None) == "codex_common":
        if delay:
            time.sleep(delay)
        module.PALLIUM_BASE_URL = "http://127.0.0.1:" + os.environ["PALLIUM_PORT"]
        module.resolve_container_ref = lambda *_args, **_kwargs: "git:example.test/startup-probe"
        module.derive_container_ref = lambda *_args, **_kwargs: "git:example.test/startup-probe"
        module.derive_actor_ref = lambda *_args, **_kwargs: "startup-probe-actor"
        module.discover_work_refs = lambda *_args, **_kwargs: module.WorkRefDiscovery()

importlib.machinery.SourceFileLoader.exec_module = observed_exec_module
runpy.run_path(sys.argv[1], run_name="__main__")
'''


def _run_codex_entry_probe(hook_path, payload, delay, home, port, release_response):
    import os
    import threading
    import time

    env = {key: os.environ[key] for key in (
        "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP",
    ) if key in os.environ}
    env.update({
        "PALLIUM_PORT": str(port), "PALLIUM_HOOK_ACTOR_REF": "startup-probe-actor",
        "PYTHONUTF8": "1",
    })
    started = time.monotonic()
    deadline = started + 8.0
    process = subprocess.Popen(
        [sys.executable, "-X", "utf8", "-c", _CODEX_ENTRY_PROBE_DRIVER,
         str(hook_path), str(delay), str(home)],
        cwd=home, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    output = []
    output_count = [0]
    output_at = [None]
    output_ready = threading.Event()

    def read_stdout():
        assert process.stdout is not None
        for line in process.stdout:
            output_count[0] += 1
            if output_at[0] is None:
                output_at[0] = time.monotonic()
                output.append(line[:8192])
                output_ready.set()

    stdout_reader = threading.Thread(target=read_stdout, daemon=True)
    stdout_reader.start()
    assert process.stdin is not None
    process.stdin.write(json.dumps(payload).encode("utf-8"))
    process.stdin.close()
    timed_out = False
    process_finished = None
    try:
        while not output_ready.is_set() and process.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            output_ready.wait(min(0.05, remaining))
        remaining = max(0.0, deadline - time.monotonic())
        try:
            returncode = process.wait(timeout=remaining)
            process_finished = time.monotonic()
        except subprocess.TimeoutExpired:
            timed_out = True
            process.kill()
            returncode = process.wait(timeout=2)
            process_finished = time.monotonic()
    finally:
        release_response.set()
        if process.poll() is None:
            process.kill()
            process.wait(timeout=2)
        stdout_reader.join(timeout=2)
    return {
        "returncode": returncode, "timed_out": timed_out,
        "process_started_at": started,
        "elapsed": None if process_finished is None else process_finished - started,
        "process_finished_at": process_finished,
        "stdout_count": output_count[0], "stdout": output,
        "stdout_at": output_at[0],
        "readers_drained": not stdout_reader.is_alive(),
    }


def _codex_entry_probe_server(client, hold_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    import time

    release_response = threading.Event()
    request_finished = threading.Event()
    state = {"paths": [], "errors": [], "response_write_errors": [], "source_item_id": None}

    class Server(ThreadingHTTPServer):
        daemon_threads = False
        block_on_close = True

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            held = self.path == hold_path
            state["paths"].append(self.path)
            try:
                response = client.post(
                    self.path, content=body,
                    headers={"content-type": "application/json"},
                )
                if self.path == "/item-and-query":
                    state["source_item_id"] = response.json().get("source_item_id")
                if self.path == hold_path:
                    release_response.wait(9)
                try:
                    self.send_response(response.status_code)
                    self.send_header("Content-Type", response.headers.get("content-type", "application/json"))
                    self.send_header("Content-Length", str(len(response.content)))
                    self.end_headers()
                    self.wfile.write(response.content)
                except OSError as exc:
                    state["response_write_errors"].append(type(exc).__name__)
            except BaseException as exc:
                state["errors"].append(type(exc).__name__)
            finally:
                if held:
                    request_finished.set()

        def log_message(self, *_args):
            pass

    server = Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, release_response, request_finished, state


def _assert_probe_scope(result, event_name):
    assert result["returncode"] == 0
    assert not result["timed_out"] and result["elapsed"] < 8.0
    assert result["stdout_at"] is not None
    assert result["stdout_at"] - result["process_started_at"] < 8.0
    assert result["readers_drained"]
    assert result["stdout_count"] == 1 and len(result["stdout"]) == 1
    output = json.loads(result["stdout"][0].decode("utf-8"))["hookSpecificOutput"]
    assert output["hookEventName"] == event_name
    context = output["additionalContext"]
    scope_line = next(line for line in context.splitlines() if line.startswith("[Pallium scope — "))
    scope = json.loads(scope_line.removeprefix("[Pallium scope — ").removesuffix("]"))
    assert {key: scope[key] for key in (
        "container_ref", "thread_ref", "actor_ref", "agent_ref", "visibility",
    )} == {
        "container_ref": "git:example.test/startup-probe",
        "thread_ref": "startup-probe-session",
        "actor_ref": "startup-probe-actor", "agent_ref": "codex", "visibility": "private",
    }
    return context


@pytest.mark.parametrize(
    ("kind", "delay"),
    [(kind, delay) for kind in ("prompt", "session-start") for delay in (0.0, 2.0)],
    ids=["prompt-no-delay", "prompt-two-second-delay", "session-start-no-delay", "session-start-two-second-delay"],
)
def test_codex_hook_subprocess_preserves_scope_across_startup_delay(
    client, monkeypatch, tmp_path, kind, delay,
):
    from core.contracts import QueryResult
    from core.models import InjectableBlock

    is_prompt = kind == "prompt"
    held_path = "/item-and-query" if is_prompt else "/query"
    query_result = QueryResult(results=[], injectable_blocks=[InjectableBlock(
        result_id="startup-probe-result", block_type="memory", title="Probe memory",
        text="late optional enrichment", evidence=[], memory_object_id="probe-memory",
    )])
    query_calls = []
    def query(*_args, **_kwargs):
        query_calls.append(1)
        return query_result

    monkeypatch.setattr(
        client.app.state.pallium_service, "query", query,
    )
    server, server_thread, release, request_finished, server_state = _codex_entry_probe_server(client, held_path)
    private_home = tmp_path / "private-home"
    private_home.mkdir()
    payload = {"cwd": str(private_home), "session_id": "startup-probe-session"}
    if is_prompt:
        payload.update(turn_id="startup-probe-turn", prompt="Record this generic startup probe once.")
    else:
        payload["source"] = "resume"
    try:
        result = _run_codex_entry_probe(
            ROOT / ("integrations/codex/hooks/user_prompt_submit.py" if is_prompt
                    else "integrations/codex/hooks/session_start.py"),
            payload, delay, private_home, server.server_port, release,
        )
    finally:
        release.set()
        request_finished.wait(3)
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)
    context = _assert_probe_scope(result, "UserPromptSubmit" if is_prompt else "SessionStart")
    assert server_state["paths"] == ["/relay/turn", held_path]
    assert not server_state["errors"]
    assert request_finished.is_set()
    assert query_calls == [1], "optional query was replayed"
    if is_prompt:
        assert "late optional enrichment" not in context
        source_item_id = server_state["source_item_id"]
        assert isinstance(source_item_id, str) and source_item_id
        stored = client.get(
            f"/source/{source_item_id}/context",
            params={"container_ref": "git:example.test/startup-probe",
                    "query_actor_ref": "startup-probe-actor", "query_visibility": "private"},
        )
        assert stored.status_code == 200, stored.text
        assert any(item["content"] == payload["prompt"] for item in stored.json()["items"])
    assert not server_thread.is_alive()


@pytest.mark.parametrize(
    ("kind", "relative"),
    [
        ("prompt", "integrations/codex/hooks/user_prompt_submit.py"),
        ("session-start", "integrations/codex/hooks/session_start.py"),
    ],
)
def test_codex_hooks_exhausted_at_main_entry_skip_http(monkeypatch, tmp_path, capsys, kind, relative):
    from types import SimpleNamespace

    hook = _load(f"codex_{kind}_entry_exhausted", relative)
    common = hook._common
    network_calls = []
    now = [10.0]
    requested_budgets = []
    monkeypatch.setattr(hook, "_HOOK_STARTED_AT", 0.0, raising=False)
    monkeypatch.setattr(hook, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def start_deadline(seconds, *, host_reserve=0.0):
        requested_budgets.append((seconds, host_reserve))
        return common.start_hook_deadline(
            seconds, host_reserve=host_reserve, clock=lambda: now[0],
        )

    monkeypatch.setattr(hook, "start_hook_deadline", start_deadline)
    payload = {"cwd": str(tmp_path), "session_id": "startup-probe-session", "source": "resume"}
    if kind == "prompt":
        payload["prompt"] = "Record this generic startup probe once."
        monkeypatch.setattr(hook, "record_codex_hook_execution", lambda **_kwargs: None)
        monkeypatch.setattr(hook, "record_codex_wake_event", lambda **_kwargs: None)
        monkeypatch.setattr(hook, "check_dedup", lambda *_args: False)
        monkeypatch.setattr(hook, "get_pending_relay_close_batch", lambda *_args: ([], 0))
        monkeypatch.setattr(hook, "resolve_container_ref", lambda *_args: "git:example.test/startup-probe")
        monkeypatch.setattr(hook, "discover_work_refs", lambda *_args: common.WorkRefDiscovery())
    else:
        monkeypatch.setattr(hook, "derive_container_ref", lambda *_args: "git:example.test/startup-probe")
        monkeypatch.setattr(hook, "pin_container", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(hook, "read_hook_input", lambda: payload)
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_args: "startup-probe-actor")

    def observe_request(request, *, timeout):
        network_calls.append((request.full_url, timeout))
        raise TimeoutError("controlled private no-response transport")

    monkeypatch.setattr(common, "_urlopen", observe_request)
    with pytest.raises(SystemExit) as exited:
        hook.main()
    assert exited.value.code == 0
    assert requested_budgets == [(0.0, 1)]
    assert network_calls == []
    assert common.remaining_safe_time() == 0
    assert capsys.readouterr().out == ""


def test_claude_session_start_compact_leaves_relay_custody_for_ordinary_pickup(client, monkeypatch, tmp_path):
    """Compact may run while idle with no turn; claimed Relay context would go unread."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from fastapi.testclient import TestClient

    # Hook traffic arrives over loopback; the registration route requires it.
    loopback = TestClient(client.app, client=("127.0.0.1", 50000))
    orientation = "KNOWN COMPACT ORIENTATION BLOCK"
    payload_text = "compact custody payload"
    events, registrations = [], []

    class HTTP(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            events.append(self.path)
            if self.path == "/query":
                status, body = 200, json.dumps({"injectable_blocks": [
                    {"title": "Orientation", "memory_object_id": "orient-1", "text": orientation},
                ]}).encode()
            else:
                response = loopback.post(self.path, content=raw, headers={"Content-Type": "application/json"})
                status, body = response.status_code, response.content
                if self.path == "/internal/claude-wake/register":
                    registrations.append((status, json.loads(raw)))
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), HTTP)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    profile, project = tmp_path / "profile", tmp_path / "project"
    project.mkdir()
    # Bind the hook to the app's own durable registry, as the installed service does.
    wake_dir = client.app.state.claude_wake_registry._state_dir
    relay_id = json.loads((wake_dir / "relay-owner.json").read_text(encoding="utf-8"))["relay_id"]
    binding = profile / ".pallium" / "hooks" / "claude-wake-binding.json"
    binding.parent.mkdir(parents=True)
    binding.write_text(json.dumps({"port": server.server_port, "relay_id": relay_id, "wake_dir": str(wake_dir)}), encoding="utf-8")
    hooks = ROOT / "integrations" / "claude-code" / "hooks"
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("CLAUDE_CODE_") and key != "PALLIUM_HOOK_ACTOR_REF"
    }
    env.update({
        "USERPROFILE": str(profile), "HOME": str(profile),
        "PALLIUM_CLAUDE_WAKE_DIR": str(wake_dir), "PALLIUM_PORT": str(server.server_port),
        "CLAUDE_CODE_MESSAGING_SOCKET": r"\\.\pipe\compact-test",
        "CLAUDE_CODE_MESSAGING_TOKEN": "compact-test-token",
    })
    try:
        # The hook's own resolver, in the hook's environment, names the scope to queue into.
        container_ref = subprocess.run(
            [sys.executable, "-c", "import sys, common; print(common.resolve_container_ref(sys.argv[1], 'target', True, False))", str(project)],
            cwd=hooks, env=env, text=True, capture_output=True, check=True, timeout=10,
        ).stdout.strip()
        scope = {"container_ref": container_ref}
        for turn in ({"runtime": "codex", "session_ref": "sender", **scope},
                     {"runtime": "claude-code", "session_ref": "target", **scope}):
            assert client.post("/relay/turn", json=turn).status_code == 200
        sent = client.post("/relay/messages", json={
            "sender_runtime": "codex", "sender_session_ref": "sender",
            "recipient": "claude-code:target", "payload": payload_text, **scope,
        })
        assert sent.status_code == 200, sent.text
        message_id = sent.json()["message_id"]

        def delivery():
            found, = client.get(f"/relay/messages/{message_id}", params=scope).json()["deliveries"]
            return found["state"], found["attempts"]

        events.clear()
        compact = subprocess.run(
            [sys.executable, str(hooks / "session_start.py")],
            input=json.dumps({"cwd": str(project), "session_id": "target", "source": "compact"}),
            env=env, text=True, capture_output=True, check=False, timeout=20,
        )
        compact_events = list(events)
        assert delivery() == ("pending", 0)

        events.clear()
        monkeypatch.delitem(sys.modules, "common", raising=False)
        prompt = _load("claude_compact_prompt", "integrations/claude-code/hooks/user_prompt_submit.py")
        common = prompt.relay_turn.__globals__
        monkeypatch.setitem(common, "PALLIUM_BASE_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setattr(prompt, "read_hook_input", lambda: {
            "cwd": str(project), "session_id": "target",
            "prompt": "Pick up the pending Relay work after compaction.",
        })
        monkeypatch.setattr(prompt, "register_claude_wake", lambda *_a, **_k: None)
        monkeypatch.setattr(prompt, "resolve_container_ref", lambda *_args: container_ref)
        monkeypatch.setattr(prompt, "derive_actor_ref", lambda *_args: "actor")
        monkeypatch.setattr(prompt, "discover_work_refs", lambda *_args: common["WorkRefDiscovery"]())
        monkeypatch.setattr(prompt, "get_pending_relay_close_batch", lambda *_args: ([], 0))
        output = SimpleNamespace(buffer=io.BytesIO(), encoding="utf-8")
        with monkeypatch.context() as stream:
            stream.setattr(prompt.sys, "stdout", output)
            with pytest.raises(SystemExit):
                prompt.main()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert compact.returncode == 0, compact.stderr
    # Compact keeps any existing registration; it registers nothing itself.
    assert registrations == []
    assert ("claude-code", "target", container_ref) not in client.app.state.claude_wake_registry._registrations
    assert "/query" in compact_events
    assert orientation in compact.stdout
    assert payload_text not in compact.stdout
    assert not [path for path in compact_events if path.startswith("/relay/")]
    assert events.count("/relay/deliveries/ack") == 1
    assert payload_text in output.buffer.getvalue().decode("utf-8")
    assert delivery() == ("delivered", 1)


@pytest.mark.parametrize("source", ["startup", "clear"])
def test_claude_session_start_move_keeps_pending_delivery_for_prompt_at_destination(
    client, monkeypatch, tmp_path, source,
):
    """Same session A->B->C through real SessionStart: each move only registers
    (generations 1 and 2, one-character turns, no claim or ACK) and the prompt
    at C emits the original delivery before its exact ACK."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from fastapi.testclient import TestClient

    loopback = TestClient(client.app, client=("127.0.0.1", 50000))
    payload_text = "queued at A before two moves"
    events, acks, turn_bodies = [], [], []

    class HTTP(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            events.append(self.path)
            if self.path == "/query":
                status, body = 200, json.dumps({"injectable_blocks": []}).encode()
            else:
                response = loopback.post(self.path, content=raw, headers={"Content-Type": "application/json"})
                status, body = response.status_code, response.content
                if self.path == "/relay/deliveries/ack":
                    acks.append(json.loads(raw))
                if self.path == "/relay/turn":
                    turn_bodies.append(json.loads(raw))
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), HTTP)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    profile = tmp_path / "profile"
    projects = [tmp_path / name for name in ("project-a", "project-b", "project-c")]
    for project in projects:
        # Only a recognized Git project moves a pinned session's container.
        project.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=project, check=True, timeout=20)
        subprocess.run(
            ["git", "remote", "add", "origin", f"https://example.test/move/{project.name}.git"],
            cwd=project, check=True, timeout=20,
        )
    hooks = ROOT / "integrations" / "claude-code" / "hooks"
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("CLAUDE_CODE_") and key != "PALLIUM_HOOK_ACTOR_REF"
    }
    env.update({"USERPROFILE": str(profile), "HOME": str(profile), "PALLIUM_PORT": str(server.server_port)})
    session = "moving-target"

    def reset():
        events.clear()
        acks.clear()
        turn_bodies.clear()

    try:

        def start(project):
            reset()
            run = subprocess.run(
                [sys.executable, str(hooks / "session_start.py")],
                input=json.dumps({"cwd": str(project), "session_id": session, "source": source}),
                env=env, text=True, capture_output=True, check=False, timeout=20,
            )
            assert run.returncode == 0, run.stderr
            assert turn_bodies, f"{source} SessionStart sent no Relay turn; paths={events!r}; stderr={run.stderr!r}"
            return run, list(events), list(acks), list(turn_bodies)

        def endpoint(container):
            listed = client.get("/relay/sessions", params={
                "container_ref": container, "runtime": "claude-code", "session_ref": session,
                "include_inactive": True,
            })
            assert listed.status_code == 200, listed.text
            row, = listed.json()
            return row["endpoint_id"], row["container_ref"], row["scope_generation"]

        _, _, first_acks, first_turns = start(projects[0])
        # The hook resolves each container itself; take A from its own turn.
        a = first_turns[-1]["container_ref"]
        assert first_acks == [] and [body["max_chars"] for body in first_turns] == [1]
        endpoint_id, _, generation = endpoint(a)
        assert generation == 0
        sender = {"container_ref": a}
        assert client.post("/relay/turn", json={"runtime": "codex", "session_ref": "sender", **sender}).status_code == 200
        sent = client.post("/relay/messages", json={
            "sender_runtime": "codex", "sender_session_ref": "sender",
            "recipient": endpoint_id, "payload": payload_text, **sender,
        })
        assert sent.status_code == 200, sent.text
        message_id = sent.json()["message_id"]

        def delivery():
            found, = client.get(f"/relay/messages/{message_id}", params=sender).json()["deliveries"]
            return found["delivery_id"], found["state"], found["attempts"]

        seeded_id, *_ = delivery()
        moved = []
        for project, expected_generation in ((projects[1], 1), (projects[2], 2)):
            run, start_events, start_acks, start_turns = start(project)
            container = start_turns[-1]["container_ref"]
            moved.append(container)
            assert endpoint(container) == (endpoint_id, container, expected_generation)
            assert delivery() == (seeded_id, "pending", 0)
            assert start_acks == [] and "/relay/deliveries/ack" not in start_events
            assert start_turns and all(body["max_chars"] == 1 for body in start_turns)
            assert payload_text not in run.stdout
        b, c = moved
        assert len({a, b, c}) == 3

        # The prompt runs in-process against the same profile state.
        monkeypatch.setenv("USERPROFILE", str(profile))
        monkeypatch.setenv("HOME", str(profile))
        monkeypatch.delitem(sys.modules, "common", raising=False)
        prompt = _load("claude_move_prompt", "integrations/claude-code/hooks/user_prompt_submit.py")
        common = prompt.relay_turn.__globals__
        monkeypatch.setitem(common, "PALLIUM_BASE_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setattr(prompt, "register_claude_wake", lambda *_a, **_k: None)
        monkeypatch.setattr(prompt, "resolve_container_ref", lambda *_args: c)
        monkeypatch.setattr(prompt, "derive_actor_ref", lambda *_args: "actor")
        monkeypatch.setattr(prompt, "discover_work_refs", lambda *_args: common["WorkRefDiscovery"]())
        monkeypatch.setattr(prompt, "get_pending_relay_close_batch", lambda *_args: ([], 0))
        output = SimpleNamespace(buffer=io.BytesIO(), encoding="utf-8")
        real_ack, observed = prompt.acknowledge_relay, []

        def observe_ack(deliveries, **ack_scope):
            observed.append((output.buffer.getvalue().decode("utf-8"), deliveries, ack_scope))
            return real_ack(deliveries, **ack_scope)

        monkeypatch.setattr(prompt, "acknowledge_relay", observe_ack)
        monkeypatch.setattr(prompt, "read_hook_input", lambda: {
            "cwd": str(projects[2]), "session_id": session,
            "prompt": "Pick up the pending Relay work.", "prompt_id": "p-move",
        })
        reset()
        with monkeypatch.context() as stream:
            stream.setattr(prompt.sys, "stdout", output)
            try:
                prompt.main()
            except SystemExit:
                pass
        final = delivery()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert [(body["container_ref"], body["max_chars"] > 1) for body in turn_bodies] == [(c, True)]
    (emitted_before_ack, acked, ack_scope), = observed
    assert payload_text in emitted_before_ack
    assert f"delivery_id: {seeded_id}" in emitted_before_ack
    scope_line = emitted_before_ack.rstrip().rsplit("\n", 1)[-1]
    emitted_scope = json.loads(scope_line.removeprefix("[Pallium scope — ").removesuffix("]"))
    assert emitted_scope == {
        "container_ref": c, "thread_ref": session, "actor_ref": "actor",
        "agent_ref": "claude-code", "visibility": "private",
    }
    assert ack_scope == {"container_ref": c}
    delivery_ack, = acked
    assert delivery_ack["delivery_id"] == seeded_id
    assert acks == [{"delivery_id": seeded_id, "claim_token": delivery_ack["claim_token"], "container_ref": c}]
    assert final == (seeded_id, "delivered", 1)


@pytest.mark.parametrize(
    ("source", "start_session", "deferred", "first", "wake_credentials"),
    [
        ("startup", "target", True, "wake", True),
        ("startup", "target", True, "ordinary", True),
        ("startup", "target", True, "emit_fail", True),
        ("clear", "target", True, "wake", True),
        ("clear", "target", True, "ordinary", True),
        ("clear", "cleared-new", True, "ordinary", True),
        ("startup", "fresh-new", True, "ordinary", False),
        ("resume", "target", False, "wake", True),
    ],
)
def test_claude_session_start_startup_clear_defer_custody_to_first_eligible_prompt(
    client, monkeypatch, tmp_path, source, start_session, deferred, first, wake_credentials,
):
    """startup/clear leave Relay custody to the first eligible prompt; resume keeps it."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from fastapi.testclient import TestClient

    loopback = TestClient(client.app, client=("127.0.0.1", 50000))
    orientation = "KNOWN STARTUP ORIENTATION BLOCK"
    payload_text = "startup custody payload"
    events, registrations, acks, turn_bodies = [], [], [], []

    class HTTP(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            events.append(self.path)
            if self.path == "/query":
                status, body = 200, json.dumps({"injectable_blocks": [
                    {"title": "Orientation", "memory_object_id": "orient-1", "text": orientation},
                ]}).encode()
            else:
                response = loopback.post(self.path, content=raw, headers={"Content-Type": "application/json"})
                status, body = response.status_code, response.content
                if self.path == "/internal/claude-wake/register":
                    registrations.append((status, json.loads(raw)))
                if self.path == "/relay/deliveries/ack":
                    acks.append(json.loads(raw))
                if self.path == "/relay/turn":
                    turn_bodies.append(json.loads(raw))
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), HTTP)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    profile, project = tmp_path / "profile", tmp_path / "project"
    project.mkdir()
    wake_dir = client.app.state.claude_wake_registry._state_dir
    relay_id = json.loads((wake_dir / "relay-owner.json").read_text(encoding="utf-8"))["relay_id"]
    binding = profile / ".pallium" / "hooks" / "claude-wake-binding.json"
    binding.parent.mkdir(parents=True)
    binding.write_text(json.dumps({"port": server.server_port, "relay_id": relay_id, "wake_dir": str(wake_dir)}), encoding="utf-8")
    hooks = ROOT / "integrations" / "claude-code" / "hooks"
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("CLAUDE_CODE_") and key != "PALLIUM_HOOK_ACTOR_REF"
    }
    env.update({
        "USERPROFILE": str(profile), "HOME": str(profile),
        "PALLIUM_CLAUDE_WAKE_DIR": str(wake_dir), "PALLIUM_PORT": str(server.server_port),
    })
    if wake_credentials:
        env.update({
            "CLAUDE_CODE_MESSAGING_SOCKET": r"\\.\pipe\startup-test",
            "CLAUDE_CODE_MESSAGING_TOKEN": "startup-test-token",
        })
    prompt_runs = []
    try:
        container_ref = subprocess.run(
            [sys.executable, "-c", "import sys, common; print(common.resolve_container_ref(sys.argv[1], 'target', True, False))", str(project)],
            cwd=hooks, env=env, text=True, capture_output=True, check=True, timeout=10,
        ).stdout.strip()
        scope = {"container_ref": container_ref}
        for turn in ({"runtime": "codex", "session_ref": "sender", **scope},
                     {"runtime": "claude-code", "session_ref": "target", **scope}):
            assert client.post("/relay/turn", json=turn).status_code == 200
        sent = client.post("/relay/messages", json={
            "sender_runtime": "codex", "sender_session_ref": "sender",
            "recipient": "claude-code:target", "payload": payload_text, **scope,
        })
        assert sent.status_code == 200, sent.text
        message_id = sent.json()["message_id"]

        def delivery(mid=None):
            found, = client.get(f"/relay/messages/{mid or message_id}", params=scope).json()["deliveries"]
            return found["state"], found["attempts"]

        seeded_id, = [
            item["delivery_id"]
            for item in client.get(f"/relay/messages/{message_id}", params=scope).json()["deliveries"]
        ]

        def endpoints():
            # Real Relay listing of the start session's endpoint, active or not.
            listed = client.get("/relay/sessions", params={
                **scope, "runtime": "claude-code", "session_ref": start_session, "include_inactive": True,
            })
            assert listed.status_code == 200, listed.text
            return [(row["runtime"], row["session_ref"], row["container_ref"]) for row in listed.json()]

        before_start_rows = endpoints()
        events.clear()
        start = subprocess.run(
            [sys.executable, str(hooks / "session_start.py")],
            input=json.dumps({"cwd": str(project), "session_id": start_session, "source": source}),
            env=env, text=True, capture_output=True, check=False, timeout=20,
        )
        start_events = list(events)
        start_acks = list(acks)
        start_turns = list(turn_bodies)
        after_start = delivery()
        after_start_rows = endpoints()
        new_message_id = new_delivery_id = None
        new_payload = "pre-prompt send to the new session"
        if start_session != "target":
            # A real send before the first prompt must reach the new endpoint.
            pre_prompt = client.post("/relay/messages", json={
                "sender_runtime": "codex", "sender_session_ref": "sender",
                "recipient": f"claude-code:{start_session}", "payload": new_payload, **scope,
            })
            assert pre_prompt.status_code == 200, pre_prompt.text
            new_message_id = pre_prompt.json()["message_id"]
            new_delivery_id, = [
                item["delivery_id"]
                for item in client.get(f"/relay/messages/{new_message_id}", params=scope).json()["deliveries"]
            ]
        after_send_new = delivery(new_message_id) if new_message_id else None

        monkeypatch.delitem(sys.modules, "common", raising=False)
        prompt = _load("claude_startup_prompt", "integrations/claude-code/hooks/user_prompt_submit.py")
        common = prompt.relay_turn.__globals__
        monkeypatch.setitem(common, "PALLIUM_BASE_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setattr(prompt, "register_claude_wake", lambda *_a, **_k: None)
        monkeypatch.setattr(prompt, "resolve_container_ref", lambda *_args: container_ref)
        monkeypatch.setattr(prompt, "derive_actor_ref", lambda *_args: "actor")
        monkeypatch.setattr(prompt, "discover_work_refs", lambda *_args: common["WorkRefDiscovery"]())
        monkeypatch.setattr(prompt, "get_pending_relay_close_batch", lambda *_args: ([], 0))
        real_ack = prompt.acknowledge_relay

        real_emit = prompt.emit_utf8

        def run_prompt(text, prompt_id, emit=True):
            monkeypatch.setattr(prompt, "emit_utf8", real_emit if emit else (lambda _text: False))
            output = SimpleNamespace(buffer=io.BytesIO(), encoding="utf-8")
            observed = []

            def observe_ack(deliveries, **ack_scope):
                # Record what was already emitted at the moment of the ACK call.
                observed.append((output.buffer.getvalue().decode("utf-8"), deliveries, ack_scope))
                return real_ack(deliveries, **ack_scope)

            monkeypatch.setattr(prompt, "acknowledge_relay", observe_ack)
            monkeypatch.setattr(prompt, "read_hook_input", lambda: {
                "cwd": str(project), "session_id": start_session, "prompt": text, "prompt_id": prompt_id,
            })
            with monkeypatch.context() as stream:
                stream.setattr(prompt.sys, "stdout", output)
                try:
                    prompt.main()
                except SystemExit:
                    pass
            prompt_runs.append((output.buffer.getvalue().decode("utf-8"), observed))

        acks.clear()
        run_prompt("/status", "p-slash")
        after_ineligible = delivery()
        wake = "Pallium Relay wake notice: new messages available."
        ordinary = "Pick up the pending Relay work after this start."
        run_prompt(wake if first == "wake" else ordinary, "p-first", emit=first != "emit_fail")
        after_first = delivery()
        after_first_new = delivery(new_message_id) if new_message_id else None
        after_first_rows = endpoints()
        run_prompt(wake if first == "wake" else ordinary, "p-repeat")
        after_repeat = delivery()
        after_repeat_new = delivery(new_message_id) if new_message_id else None
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert start.returncode == 0, start.stderr
    assert [(status, body["idle"]) for status, body in registrations] == (
        [(204, False), (204, True)] if wake_credentials else []
    )
    if not deferred:
        # resume keeps today's SessionStart claim, emit, then exact ACK.
        assert payload_text in start.stdout
        assert len(start_acks) == 1
        assert "/query" not in start_events
        assert after_start == ("delivered", 1)
        assert all(payload_text not in out for out, _ in prompt_runs)
        assert after_repeat == ("delivered", 1)
        return
    assert after_start == ("pending", 0)
    assert start_acks == []
    # One zero-claim registration turn: every request carries a one-character budget.
    assert [path for path in start_events if path.startswith("/relay/")] == ["/relay/turn"]
    assert [(body["session_ref"], body["container_ref"], body["max_chars"]) for body in start_turns] == [
        (start_session, container_ref, 1),
    ]
    assert "/query" in start_events
    assert orientation in start.stdout
    assert payload_text not in start.stdout
    assert after_ineligible == ("pending", 0)
    assert prompt_runs[0] == ("", [])
    if start_session != "target":
        # SessionStart's zero-claim turn makes the new id addressable before any prompt,
        # with or without native wake credentials.
        assert before_start_rows == []
        assert after_start_rows == after_first_rows == [("claude-code", start_session, container_ref)]
        assert after_send_new == ("pending", 0)
        # A new session id never takes the old endpoint's delivery.
        assert after_first == after_repeat == ("pending", 0)
        assert all(payload_text not in out for out, _ in prompt_runs)
        payload_text, seeded_id = new_payload, new_delivery_id
        after_first, after_repeat = after_first_new, after_repeat_new
    if first == "emit_fail":
        # A failed first emission sends no ACK; the claim stays leased, not delivered.
        assert prompt_runs[1][1] == [] and acks == []
        assert "/relay/deliveries/ack" not in events
        assert after_first == ("claimed", 1)
        assert after_repeat == ("claimed", 1)
        return
    (emitted_before_ack, acked, ack_scope), = prompt_runs[1][1]
    assert payload_text in emitted_before_ack
    assert f"delivery_id: {seeded_id}" in emitted_before_ack
    scope_line = emitted_before_ack.rstrip().rsplit("\n", 1)[-1]
    emitted_scope = json.loads(scope_line.removeprefix("[Pallium scope — ").removesuffix("]"))
    assert emitted_scope == {
        "container_ref": container_ref, "thread_ref": start_session, "actor_ref": "actor",
        "agent_ref": "claude-code", "visibility": "private",
    }
    assert ack_scope == {"container_ref": container_ref}
    assert [item["delivery_id"] for item in acked] == [seeded_id]
    assert acks == [{"delivery_id": seeded_id, "claim_token": acked[0]["claim_token"], "container_ref": container_ref}]
    assert len(acks) == 1
    assert after_first == ("delivered", 1)
    assert prompt_runs[2][1] == [] and payload_text not in prompt_runs[2][0]
    assert after_repeat == ("delivered", 1)


def test_claude_session_start_compact_keeps_idle_wake_eligibility(client, monkeypatch, tmp_path):
    """Idle compaction has no later Stop; compact must not leave an idle session busy."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    import app.claude_wake as claude_wake
    from fastapi.testclient import TestClient

    loopback = TestClient(client.app, client=("127.0.0.1", 50000))
    registrations, wakes, acks = [], [], []

    class HTTP(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if self.path == "/query":
                status, body = 200, b'{"injectable_blocks": []}'
            else:
                response = loopback.post(self.path, content=raw, headers={"Content-Type": "application/json"})
                status, body = response.status_code, response.content
                if self.path == "/internal/claude-wake/register":
                    registrations.append((status, json.loads(raw)["idle"]))
                if self.path == "/relay/deliveries/ack":
                    acks.append((status, json.loads(raw)["delivery_id"]))
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    # Synthetic credentials only; the fake transport records what a wake would use.
    socket_path, token = r"\\.\pipe\idle-compact-test", "idle-compact-test-token"
    monkeypatch.setattr(claude_wake, "claude_wake_transport", lambda *credential: wakes.append(credential) or "accepted")
    server = ThreadingHTTPServer(("127.0.0.1", 0), HTTP)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    profile, project = tmp_path / "profile", tmp_path / "project"
    project.mkdir()
    registry = client.app.state.claude_wake_registry
    wake_dir = registry._state_dir
    relay_id = json.loads((wake_dir / "relay-owner.json").read_text(encoding="utf-8"))["relay_id"]
    binding = profile / ".pallium" / "hooks" / "claude-wake-binding.json"
    binding.parent.mkdir(parents=True)
    binding.write_text(json.dumps({"port": server.server_port, "relay_id": relay_id, "wake_dir": str(wake_dir)}), encoding="utf-8")
    hooks = ROOT / "integrations" / "claude-code" / "hooks"
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("CLAUDE_CODE_") and key != "PALLIUM_HOOK_ACTOR_REF"
    }
    env.update({
        "USERPROFILE": str(profile), "HOME": str(profile),
        "PALLIUM_CLAUDE_WAKE_DIR": str(wake_dir), "PALLIUM_PORT": str(server.server_port),
        "CLAUDE_CODE_MESSAGING_SOCKET": socket_path, "CLAUDE_CODE_MESSAGING_TOKEN": token,
    })

    def hook_python(code, *args):
        return subprocess.run(
            [sys.executable, "-c", code, *args], cwd=hooks, env=env,
            text=True, capture_output=True, check=True, timeout=20,
        ).stdout.strip()

    try:
        container_ref = hook_python(
            "import sys, common; print(common.resolve_container_ref(sys.argv[1], 'target', True, False))", str(project),
        )
        key = ("claude-code", "target", container_ref)
        scope = {"container_ref": container_ref}
        for turn in ({"runtime": "codex", "session_ref": "sender", **scope},
                     {"runtime": "claude-code", "session_ref": "target", **scope}):
            assert client.post("/relay/turn", json=turn).status_code == 200
        # The turn ended: Stop's real registration call leaves the session idle.
        assert hook_python(
            "import sys, common; common.start_hook_deadline(8); print(common.register_claude_wake('target', sys.argv[1], idle=True))",
            container_ref,
        ) == "True"
        before = registry._registrations[key]
        assert before.state == "idle"

        registrations.clear()
        compact = subprocess.run(
            [sys.executable, str(hooks / "session_start.py")],
            input=json.dumps({"cwd": str(project), "session_id": "target", "source": "compact"}),
            env=env, text=True, capture_output=True, check=False, timeout=20,
        )
        compact_registrations = list(registrations)
        after = registry._registrations[key]

        # Work arrives after the idle compaction; nothing else runs in the session.
        sent = client.post("/relay/messages", json={
            "sender_runtime": "codex", "sender_session_ref": "sender",
            "recipient": "claude-code:target", "payload": "idle compact wake payload", **scope,
        })
        assert sent.status_code == 200, sent.text
        queued, = sent.json()["deliveries"]
        deadline = time.monotonic() + 5
        while not wakes and time.monotonic() < deadline:
            time.sleep(0.05)
        assert compact.returncode == 0, compact.stderr
        assert (after.state, compact_registrations) == ("idle", [])
        assert (after.socket_path, after.token, after.generation) == (before.socket_path, before.token, before.generation)
        assert wakes == [(socket_path, token)]
        with registry._lock:
            reserved = registry._registrations[key]
            assert reserved.state == "wake_inflight" and reserved.delivery_id == queued["delivery_id"]

        pickup = subprocess.run(
            [sys.executable, str(hooks / "user_prompt_submit.py")],
            input=json.dumps({"cwd": str(project), "session_id": "target",
                              "prompt": "Pallium Relay wake notice: new messages available."}),
            env=env, text=True, capture_output=True, check=True, timeout=20,
        )
        found, = client.get(f"/relay/messages/{sent.json()['message_id']}", params=scope).json()["deliveries"]
        assert pickup.stdout.count("idle compact wake payload") == 1
        assert len(acks) == 1 and acks[0][0] in (200, 204) and acks[0][1] == queued["delivery_id"]
        assert (found["delivery_id"], found["state"], found["attempts"]) == (queued["delivery_id"], "delivered", 1)
        settled = registry._registrations[key]
        assert (settled.state, settled.delivery_id) == ("busy", None)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

@pytest.mark.parametrize("source", ["startup", "resume", "clear"])
@pytest.mark.parametrize("prompt_first", [False, True], ids=["idle", "prompt_first"])
def test_claude_session_start_arms_idle_unless_prompt_began(client, monkeypatch, tmp_path, source, prompt_first):
    """A restarted Claude process that only waits for input must be wakeable."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    import app.claude_wake as claude_wake
    from fastapi.testclient import TestClient

    loopback = TestClient(client.app, client=("127.0.0.1", 50000))
    wakes = []

    class HTTP(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if self.path == "/query":
                status, body = 200, b'{"injectable_blocks": []}'
            else:
                response = loopback.post(self.path, content=raw, headers={"Content-Type": "application/json"})
                status, body = response.status_code, response.content
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    monkeypatch.setattr(claude_wake, "claude_wake_transport", lambda *credential: wakes.append(credential) or "accepted")
    server = ThreadingHTTPServer(("127.0.0.1", 0), HTTP)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    profile, project = tmp_path / "profile", tmp_path / "project"
    project.mkdir()
    registry = client.app.state.claude_wake_registry
    wake_dir = registry._state_dir
    relay_id = json.loads((wake_dir / "relay-owner.json").read_text(encoding="utf-8"))["relay_id"]
    binding = profile / ".pallium" / "hooks" / "claude-wake-binding.json"
    binding.parent.mkdir(parents=True)
    binding.write_text(json.dumps({"port": server.server_port, "relay_id": relay_id, "wake_dir": str(wake_dir)}), encoding="utf-8")
    hooks = ROOT / "integrations" / "claude-code" / "hooks"
    base_env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("CLAUDE_CODE_") and key != "PALLIUM_HOOK_ACTOR_REF"
    }
    base_env.update({
        "USERPROFILE": str(profile), "HOME": str(profile),
        "PALLIUM_CLAUDE_WAKE_DIR": str(wake_dir), "PALLIUM_PORT": str(server.server_port),
    })
    # Synthetic credentials only: each Claude process gets its own pair.
    old, new = (r"\\.\pipe\old-process", "old-token"), (r"\\.\pipe\new-process", "new-token")

    def hook(name, process, payload):
        env = {**base_env, "CLAUDE_CODE_MESSAGING_SOCKET": process[0], "CLAUDE_CODE_MESSAGING_TOKEN": process[1]}
        return subprocess.run(
            [sys.executable, str(hooks / f"{name}.py")], input=json.dumps({"cwd": str(project), "session_id": "target", **payload}),
            env=env, text=True, capture_output=True, check=True, timeout=20,
        )

    try:
        # The old process's last prompt never reached Stop (e.g. a reboot): busy.
        hook("user_prompt_submit", old, {"prompt": "a prompt that never finished"})
        container_ref, = {key[2] for key in registry._registrations if key[1] == "target"}
        key = ("claude-code", "target", container_ref)
        assert registry._registrations[key].state == "busy"
        assert client.post("/relay/turn", json={"runtime": "codex", "session_ref": "sender", "container_ref": container_ref}).status_code == 200
        if prompt_first:
            # The new process's first prompt outran its SessionStart hook.
            hook("user_prompt_submit", new, {"prompt": "the first prompt of the new process"})
        hook("session_start", new, {"source": source})
        registration = registry._registrations[key]
        assert (registration.socket_path, registration.token) == new
        sent = client.post("/relay/messages", json={
            "sender_runtime": "codex", "sender_session_ref": "sender",
            "recipient": "claude-code:target", "payload": "wake after restart", "container_ref": container_ref,
        })
        assert sent.status_code == 200, sent.text
        deadline = time.monotonic() + (5 if not prompt_first else 1)
        while not wakes and time.monotonic() < deadline:
            time.sleep(0.05)
        if prompt_first:
            assert (registration.state, wakes) == ("busy", [])
        else:
            assert registration.state == "idle"
            assert wakes == [new]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.fixture
def claude_registration_readback(monkeypatch):
    import threading
    from threading import Event

    import core.claude_wake as wake

    completed = Event()
    observations = []

    def respond(handler, raw, status, body, started, *, drop_reply=False):
        is_registration = handler.path == "/internal/claude-wake/register"
        dropped = is_registration and status == 204 and drop_reply
        reply = "dropped" if dropped else "sent"
        try:
            if dropped:
                handler.close_connection = True
            else:
                handler.send_response(status)
                handler.send_header("Content-Type", "application/json")
                handler.end_headers()
                handler.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError) as exc:
            if not is_registration:
                raise
            reply = type(exc).__name__
        finally:
            if is_registration:
                observations.append((json.loads(raw)["intent_id"], status, time.monotonic() - started, reply))
                completed.set()

    def register(invoke, registry, key, *, idle, socket_path, token, drop_reply=False):
        completed.clear()
        count = len(observations)
        previous = registry._registrations.get(key)
        original_lock, original_register = wake._acquire_intent_lock, registry.register
        target = registry._intent_path(*key)
        lock_observations = []
        handler = threading.local()  # only the live HTTP registration, never a reconciler replay

        def observe_register(*args, **kwargs):
            handler.live = kwargs.get("replayed") is not True
            try:
                return original_register(*args, **kwargs)
            finally:
                handler.live = False

        def observe_lock(path):
            started = time.monotonic()
            handle = original_lock(path)
            if path == target and getattr(handler, "live", False):
                lock_observations.append((handle is not None, time.monotonic() - started))
            return handle

        with monkeypatch.context() as observed:
            observed.setattr(wake, "_acquire_intent_lock", observe_lock)
            observed.setattr(registry, "register", observe_register)
            result = invoke()
            assert completed.wait(5), ("registration POST did not finish", result, lock_observations)
        assert len(observations) == count + 1, observations[count:]
        intent_id, status, elapsed, reply = observations[-1]
        evidence = (status, elapsed, reply, result, lock_observations)
        assert intent_id and status == 204, evidence
        with registry._lock:
            applied = registry._registrations[key]
            assert previous is None or applied.generation > previous.generation, evidence
            assert (applied.state, applied.idle) == ("idle" if idle else "busy", idle), evidence
            assert applied.socket_path == socket_path and applied.token == token
            assert not registry._intent_path(*key).exists(), evidence
            persisted, = [
                row for row in json.loads(registry._canonical.read_bytes())["registrations"]
                if (row["runtime"], row["session_ref"], row["container_ref"]) == key
            ]
            assert (persisted["generation"], persisted["state"], persisted["idle"]) == (
                applied.generation, applied.state, idle,
            ), evidence
            assert persisted["socket_path"] == socket_path and persisted["token"] == token
        if drop_reply:
            assert result == "False" and reply == "dropped", evidence

    return respond, register


def test_claude_mid_turn_compact_stays_busy_until_stop_then_wakes(
    client, monkeypatch, tmp_path, claude_registration_readback,
):
    """Mid-turn compact keeps busy; Stop's idle registration (not compact) enables the wake."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    import app.claude_wake as claude_wake
    from fastapi.testclient import TestClient

    loopback = TestClient(client.app, client=("127.0.0.1", 50000))
    events, registrations, wakes = [], [], []
    respond, check_registration = claude_registration_readback

    class HTTP(BaseHTTPRequestHandler):
        def do_POST(self):
            started = time.monotonic()
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            events.append(self.path)
            if self.path == "/query":
                status, body = 200, b'{"injectable_blocks": []}'
            else:
                response = loopback.post(self.path, content=raw, headers={"Content-Type": "application/json"})
                status, body = response.status_code, response.content
                if self.path == "/internal/claude-wake/register":
                    registrations.append((status, json.loads(raw)["idle"]))
            respond(self, raw, status, body, started)

        def log_message(self, *_args):
            pass

    socket_path, token = r"\\.\pipe\mid-turn-compact-test", "mid-turn-compact-test-token"
    monkeypatch.setattr(claude_wake, "claude_wake_transport", lambda *credential: wakes.append(credential) or "accepted")
    server = ThreadingHTTPServer(("127.0.0.1", 0), HTTP)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    profile, project = tmp_path / "profile", tmp_path / "project"
    project.mkdir()
    registry = client.app.state.claude_wake_registry
    wake_dir = registry._state_dir
    relay_id = json.loads((wake_dir / "relay-owner.json").read_text(encoding="utf-8"))["relay_id"]
    binding = profile / ".pallium" / "hooks" / "claude-wake-binding.json"
    binding.parent.mkdir(parents=True)
    binding.write_text(json.dumps({"port": server.server_port, "relay_id": relay_id, "wake_dir": str(wake_dir)}), encoding="utf-8")
    hooks = ROOT / "integrations" / "claude-code" / "hooks"
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("CLAUDE_CODE_") and key != "PALLIUM_HOOK_ACTOR_REF"
    }
    env.update({
        "USERPROFILE": str(profile), "HOME": str(profile),
        "PALLIUM_CLAUDE_WAKE_DIR": str(wake_dir), "PALLIUM_PORT": str(server.server_port),
        "CLAUDE_CODE_MESSAGING_SOCKET": socket_path, "CLAUDE_CODE_MESSAGING_TOKEN": token,
    })

    def hook_python(code, *args):
        return subprocess.run(
            [sys.executable, "-c", code, *args], cwd=hooks, env=env,
            text=True, capture_output=True, check=True, timeout=20,
        ).stdout.strip()

    register = "import sys, common; common.start_hook_deadline(8); print(common.register_claude_wake('target', sys.argv[1], idle=sys.argv[2] == 'idle'))"

    try:
        container_ref = hook_python(
            "import sys, common; print(common.resolve_container_ref(sys.argv[1], 'target', True, False))", str(project),
        )
        key = ("claude-code", "target", container_ref)
        scope = {"container_ref": container_ref}
        for turn in ({"runtime": "codex", "session_ref": "sender", **scope},
                     {"runtime": "claude-code", "session_ref": "target", **scope}):
            assert client.post("/relay/turn", json=turn).status_code == 200
        # A turn is running: the real hook registration marks the session busy.
        check_registration(lambda: hook_python(register, container_ref, "busy"), registry, key,
                           idle=False, socket_path=socket_path, token=token)
        before = registry._registrations[key]

        registrations.clear()
        compact = subprocess.run(
            [sys.executable, str(hooks / "session_start.py")],
            input=json.dumps({"cwd": str(project), "session_id": "target", "source": "compact"}),
            env=env, text=True, capture_output=True, check=False, timeout=20,
        )
        compact_registrations = list(registrations)
        after = registry._registrations[key]

        def send(text):
            sent = client.post("/relay/messages", json={
                "sender_runtime": "codex", "sender_session_ref": "sender",
                "recipient": "claude-code:target", "payload": text, **scope,
            })
            assert sent.status_code == 200, sent.text
            return sent.json()["message_id"], sent.json()["deliveries"][0]["delivery_id"]

        def delivery(message_id):
            found, = client.get(f"/relay/messages/{message_id}", params=scope).json()["deliveries"]
            return found["state"], found["attempts"]

        def pickup(text):
            events.clear()
            monkeypatch.delitem(sys.modules, "common", raising=False)
            prompt = _load("claude_mid_turn_compact_prompt", "integrations/claude-code/hooks/user_prompt_submit.py")
            common = prompt.relay_turn.__globals__
            monkeypatch.setitem(common, "PALLIUM_BASE_URL", f"http://127.0.0.1:{server.server_port}")
            monkeypatch.setattr(prompt, "read_hook_input", lambda: {
                "cwd": str(project), "session_id": "target", "prompt": f"Continue with {text}.",
            })
            monkeypatch.setattr(prompt, "register_claude_wake", lambda *_a, **_k: None)
            monkeypatch.setattr(prompt, "resolve_container_ref", lambda *_args: container_ref)
            monkeypatch.setattr(prompt, "derive_actor_ref", lambda *_args: "actor")
            monkeypatch.setattr(prompt, "discover_work_refs", lambda *_args: common["WorkRefDiscovery"]())
            monkeypatch.setattr(prompt, "get_pending_relay_close_batch", lambda *_args: ([], 0))
            output = SimpleNamespace(buffer=io.BytesIO(), encoding="utf-8")
            with monkeypatch.context() as stream:
                stream.setattr(prompt.sys, "stdout", output)
                with pytest.raises(SystemExit):
                    prompt.main()
            return output.buffer.getvalue().decode("utf-8").count(text), events.count("/relay/deliveries/ack")

        # Work that arrives during the turn is not woken; ordinary pickup owns it.
        during_message, _ = send("mid-turn compact payload")
        time.sleep(1.5)  # Give dispatch and at least one reconciler pass a chance to (wrongly) wake.
        during_turn = (registry._registrations[key].state, list(wakes), delivery(during_message))
        during_pickup = pickup("mid-turn compact payload") + (delivery(during_message),)

        # The turn ends: Stop's own idle registration makes later work wakeable.
        check_registration(lambda: hook_python(register, container_ref, "idle"), registry, key,
                           idle=True, socket_path=socket_path, token=token)
        later_message, later_delivery = send("after stop payload")
        deadline = time.monotonic() + 5
        while not wakes and time.monotonic() < deadline:
            time.sleep(0.05)
        woken = registry._registrations[key]
        woken_view = (woken.state, woken.delivery_id, list(wakes), delivery(later_message))
        woken_pickup = pickup("after stop payload")
        released = registry._registrations[key]
        released_view = (released.state, released.delivery_id, delivery(later_message))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert compact.returncode == 0, compact.stderr
    assert (before.state, compact_registrations, after.state, after.generation) == ("busy", [], "busy", before.generation)
    assert during_turn == ("busy", [], ("pending", 0))
    assert during_pickup == (1, 1, ("delivered", 1))
    # The accepted wake follows Stop's registration; it is not evidence about compaction.
    assert woken_view == ("wake_inflight", later_delivery, [(socket_path, token)], ("pending", 0))
    assert woken_pickup == (1, 1)
    assert released_view == ("busy", None, ("delivered", 1))


@pytest.mark.parametrize(("state", "drop_reply"), [
    ("inflight", False), ("pending_close", False), ("pending_replacement", False),
    ("refused", False), ("lock_held", False), ("pending_close", True),
], ids=["inflight", "pending_close", "pending_replacement", "refused", "lock_held", "lost_registration_reply"])
def test_claude_session_start_compact_leaves_registry_state_untouched(
    client, monkeypatch, tmp_path, state, drop_reply, claude_registration_readback,
):
    """Compact sends no registry request, so fences, intents, refusal and locks stay exact."""
    from dataclasses import replace
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from core.claude_wake import ActivationAttemptResult
    from fastapi.testclient import TestClient

    loopback = TestClient(client.app, client=("127.0.0.1", 50000))
    events = []
    respond, check_registration = claude_registration_readback

    class HTTP(BaseHTTPRequestHandler):
        def do_POST(self):
            started = time.monotonic()
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            events.append(self.path)
            if self.path == "/query":
                status, body = 200, b'{"injectable_blocks": []}'
            else:
                response = loopback.post(self.path, content=raw, headers={"Content-Type": "application/json"})
                status, body = response.status_code, response.content
            respond(self, raw, status, body, started, drop_reply=drop_reply)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), HTTP)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    profile, project = tmp_path / "profile", tmp_path / "project"
    project.mkdir()
    registry = client.app.state.claude_wake_registry
    wake_dir = registry._state_dir
    relay_id = json.loads((wake_dir / "relay-owner.json").read_text(encoding="utf-8"))["relay_id"]
    binding = profile / ".pallium" / "hooks" / "claude-wake-binding.json"
    binding.parent.mkdir(parents=True)
    binding.write_text(json.dumps({"port": server.server_port, "relay_id": relay_id, "wake_dir": str(wake_dir)}), encoding="utf-8")
    hooks = ROOT / "integrations" / "claude-code" / "hooks"
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("CLAUDE_CODE_") and key != "PALLIUM_HOOK_ACTOR_REF"
    }
    env.update({
        "USERPROFILE": str(profile), "HOME": str(profile),
        "PALLIUM_CLAUDE_WAKE_DIR": str(wake_dir), "PALLIUM_PORT": str(server.server_port),
        "CLAUDE_CODE_MESSAGING_SOCKET": r"\\.\pipe\compact-state-test",
        "CLAUDE_CODE_MESSAGING_TOKEN": "compact-state-test-token",
    })

    def hook_python(code, *args):
        return subprocess.run(
            [sys.executable, "-c", code, *args], cwd=hooks, env=env,
            text=True, capture_output=True, check=True, timeout=20,
        ).stdout.strip()

    def read(path):
        return path.read_bytes() if path.exists() else None

    try:
        container_ref = hook_python(
            "import sys, common; print(common.resolve_container_ref(sys.argv[1], 'target', True, False))", str(project),
        )
        key = ("claude-code", "target", container_ref)
        check_registration(
            lambda: hook_python(
                "import sys, common; common.start_hook_deadline(8); print(common.register_claude_wake('target', sys.argv[1], idle=True))",
                container_ref,
            ),
            registry, key, idle=True, socket_path=env["CLAUDE_CODE_MESSAGING_SOCKET"],
            token=env["CLAUDE_CODE_MESSAGING_TOKEN"], drop_reply=drop_reply,
        )
        identity = {"runtime": "claude-code", "session_ref": "target", "container_ref": container_ref}
        intent_path = registry._intent_path(*key)
        if state == "inflight":
            uncertain = ActivationAttemptResult("uncertain", "transport_uncertain", ("submission_attempted",))
            fence = {"delivery_id": "relay-delivery-" + "c" * 32, "recipient_endpoint_id": "relay-session-" + "d" * 32}
            assert registry.attempt(**identity, **fence, transport=lambda *_: uncertain).outcome == "uncertain"
            with registry._lock:
                fenced = replace(registry._registrations[key], admission_id="compact-state-admission")
                assert registry._write_canonical_locked({**registry._registrations, key: fenced})
                registry._registrations[key] = fenced
            seeded = registry._registrations[key]
            assert (seeded.state, seeded.delivery_id, seeded.recipient_endpoint_id, seeded.admission_id) == (
                "wake_inflight", fence["delivery_id"], fence["recipient_endpoint_id"], "compact-state-admission",
            )
        elif state in {"pending_close", "pending_replacement"}:
            intent = {**identity, "intent_id": "a" * 32}
            intent.update({"closed": True} if state == "pending_close" else {
                "socket_path": r"\\.\pipe\compact-state-replacement", "token": "replacement-token", "idle": False,
            })
            intent_path.parent.mkdir(parents=True, exist_ok=True)
            intent_path.write_text(json.dumps(intent, separators=(",", ":")), encoding="utf-8")
        elif state == "refused":
            monkeypatch.setattr(registry, "_rehydration_refused", True)
        capabilities = wake_dir / "capabilities.json"
        before = (read(capabilities), read(intent_path), registry._registrations[key])

        def compact():
            events.clear()
            return subprocess.run(
                [sys.executable, str(hooks / "session_start.py")],
                input=json.dumps({"cwd": str(project), "session_id": "target", "source": "compact"}),
                env=env, text=True, capture_output=True, check=False, timeout=20,
            )

        if state == "lock_held":
            with registry._scoped_intent_lock(*key) as acquired:
                assert acquired
                result = compact()
                lock_still_held = not registry._scoped_intent_lock(*key).__enter__()
        else:
            result, lock_still_held = compact(), None
        after = (read(capabilities), read(intent_path), registry._registrations[key])
        requests = [path for path in events if path != "/query"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert result.returncode == 0, result.stderr
    assert "/query" in events
    assert requests == []
    assert after == before
    if state == "inflight":
        assert (after[2].state, after[2].delivery_id, after[2].recipient_endpoint_id, after[2].admission_id) == (
            "wake_inflight", "relay-delivery-" + "c" * 32, "relay-session-" + "d" * 32, "compact-state-admission",
        )
    if state in {"pending_close", "pending_replacement"}:
        assert after[1] is not None
    if state == "refused":
        assert registry._rehydration_refused is True
    if state == "lock_held":
        assert lock_still_held is True


@pytest.mark.parametrize("failure", ["unreachable", "uncertain"])
def test_claude_failed_wake_recovers_by_ordinary_pickup_then_wakes_again(
    client, monkeypatch, tmp_path, failure, claude_registration_readback,
):
    """A stale credential's failed wake keeps custody; pickup ACKs once and wake resumes."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    import app.claude_wake as claude_wake
    from core.claude_wake import ActivationAttemptResult
    from fastapi.testclient import TestClient

    loopback = TestClient(client.app, client=("127.0.0.1", 50000))
    events, wakes = [], []
    respond, check_registration = claude_registration_readback

    class HTTP(BaseHTTPRequestHandler):
        def do_POST(self):
            started = time.monotonic()
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            events.append(self.path)
            response = loopback.post(self.path, content=raw, headers={"Content-Type": "application/json"})
            respond(self, raw, response.status_code, response.content, started)

        def log_message(self, *_args):
            pass

    first = "unreachable" if failure == "unreachable" else ActivationAttemptResult(
        "uncertain", "transport_uncertain", ("submission_attempted",),
    )

    def transport(*credential):
        wakes.append(credential)
        return first if len(wakes) == 1 else "accepted"

    socket_path, token = r"\\.\pipe\failed-wake-test", "failed-wake-test-token"
    monkeypatch.setattr(claude_wake, "claude_wake_transport", transport)
    server = ThreadingHTTPServer(("127.0.0.1", 0), HTTP)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    profile, project = tmp_path / "profile", tmp_path / "project"
    project.mkdir()
    registry = client.app.state.claude_wake_registry
    wake_dir = registry._state_dir
    relay_id = json.loads((wake_dir / "relay-owner.json").read_text(encoding="utf-8"))["relay_id"]
    binding = profile / ".pallium" / "hooks" / "claude-wake-binding.json"
    binding.parent.mkdir(parents=True)
    binding.write_text(json.dumps({"port": server.server_port, "relay_id": relay_id, "wake_dir": str(wake_dir)}), encoding="utf-8")
    hooks = ROOT / "integrations" / "claude-code" / "hooks"
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("CLAUDE_CODE_") and key != "PALLIUM_HOOK_ACTOR_REF"
    }
    env.update({
        "USERPROFILE": str(profile), "HOME": str(profile),
        "PALLIUM_CLAUDE_WAKE_DIR": str(wake_dir), "PALLIUM_PORT": str(server.server_port),
        "CLAUDE_CODE_MESSAGING_SOCKET": socket_path, "CLAUDE_CODE_MESSAGING_TOKEN": token,
    })

    def hook_python(code, *args):
        return subprocess.run(
            [sys.executable, "-c", code, *args], cwd=hooks, env=env,
            text=True, capture_output=True, check=True, timeout=20,
        ).stdout.strip()

    register_idle = "import sys, common; common.start_hook_deadline(8); print(common.register_claude_wake('target', sys.argv[1], idle=True))"

    def wait_for(predicate):
        deadline = time.monotonic() + 5
        while not predicate() and time.monotonic() < deadline:
            time.sleep(0.05)
        return predicate()

    try:
        container_ref = hook_python(
            "import sys, common; print(common.resolve_container_ref(sys.argv[1], 'target', True, False))", str(project),
        )
        key = ("claude-code", "target", container_ref)
        scope = {"container_ref": container_ref}
        for turn in ({"runtime": "codex", "session_ref": "sender", **scope},
                     {"runtime": "claude-code", "session_ref": "target", **scope}):
            assert client.post("/relay/turn", json=turn).status_code == 200
        check_registration(lambda: hook_python(register_idle, container_ref), registry, key,
                           idle=True, socket_path=socket_path, token=token)

        def send(text):
            sent = client.post("/relay/messages", json={
                "sender_runtime": "codex", "sender_session_ref": "sender",
                "recipient": "claude-code:target", "payload": text, **scope,
            })
            assert sent.status_code == 200, sent.text
            return sent.json()["message_id"], sent.json()["deliveries"][0]["delivery_id"]

        def delivery(message_id):
            found, = client.get(f"/relay/messages/{message_id}", params=scope).json()["deliveries"]
            return found["state"], found["attempts"]

        message_id, delivery_id = send("failed wake payload")
        assert wait_for(lambda: len(wakes) == 1)
        # The reservation is visible before transport returns. Take the
        # snapshot after attempt() releases the lock and settles the outcome.
        with registry._lock:
            failed = registry._registrations[key]
        failed_view = (failed.state, failed.delivery_id, delivery(message_id))

        # Ordinary pickup: the real UserPromptSubmit hook claims, emits and ACKs.
        events.clear()
        monkeypatch.delitem(sys.modules, "common", raising=False)
        prompt = _load(f"claude_failed_wake_prompt_{failure}", "integrations/claude-code/hooks/user_prompt_submit.py")
        common = prompt.relay_turn.__globals__
        monkeypatch.setitem(common, "PALLIUM_BASE_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setattr(prompt, "read_hook_input", lambda: {
            "cwd": str(project), "session_id": "target", "prompt": "Continue.",
        })
        monkeypatch.setattr(prompt, "register_claude_wake", lambda *_a, **_k: None)
        monkeypatch.setattr(prompt, "resolve_container_ref", lambda *_args: container_ref)
        monkeypatch.setattr(prompt, "derive_actor_ref", lambda *_args: "actor")
        monkeypatch.setattr(prompt, "discover_work_refs", lambda *_args: common["WorkRefDiscovery"]())
        monkeypatch.setattr(prompt, "get_pending_relay_close_batch", lambda *_args: ([], 0))
        output = SimpleNamespace(buffer=io.BytesIO(), encoding="utf-8")
        with monkeypatch.context() as stream:
            stream.setattr(prompt.sys, "stdout", output)
            with pytest.raises(SystemExit):
                prompt.main()
        pickup_acks = events.count("/relay/deliveries/ack")
        emitted = output.buffer.getvalue().decode("utf-8").count("failed wake payload")
        after_ack = registry._registrations[key]
        after_ack_view = (after_ack.state, after_ack.delivery_id, delivery(message_id))

        # Stop's normal idle registration, then a distinct later delivery wakes.
        check_registration(lambda: hook_python(register_idle, container_ref), registry, key,
                           idle=True, socket_path=socket_path, token=token)
        later_message, later_delivery = send("later wake payload")
        assert wait_for(lambda: len(wakes) == 2)
        later = registry._registrations[key]
        later_view = (later.state, later.delivery_id, delivery(later_message))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    expected_failed = (
        ("unreachable", None, ("pending", 0)) if failure == "unreachable"
        else ("wake_inflight", delivery_id, ("pending", 0))
    )
    assert failed_view == expected_failed
    assert (emitted, pickup_acks) == (1, 1)
    # For uncertain, the exact fence is released by the ACK itself, before Stop runs.
    assert after_ack_view == ("busy", None, ("delivered", 1))
    assert later_delivery != delivery_id
    assert later_view == ("wake_inflight", later_delivery, ("pending", 0))
    assert wakes == [(socket_path, token), (socket_path, token)]

@pytest.mark.parametrize(
    "source", ["resume", "fork", "", "<missing>", None, [], {}, "other"],
    ids=["resume", "fork", "empty", "missing", "null", "list", "dict", "other"],
)
def test_claude_session_start_non_compact_keeps_relay_turn(monkeypatch, source, claude_setup_session_lock):
    hook = _load("claude_start_source_kept", "integrations/claude-code/hooks/session_start.py")
    payload = {"cwd": ".", "session_id": "target-session"}
    if source != "<missing>":
        payload["source"] = source
    monkeypatch.setattr(hook, "read_hook_input", lambda: payload)
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "pin_container", lambda *_a, **_k: None)
    monkeypatch.setattr(hook, "_fetch_orientation", lambda *_: pytest.fail("Relay pickup was skipped"))
    registrations, turns, acknowledged = [], [], []
    monkeypatch.setattr(hook, "register_claude_wake", lambda *args, **kwargs: registrations.append(kwargs))
    monkeypatch.setattr(hook, "relay_request", lambda *args, **_k: turns.append(args) or _turn_response([DELIVERY]))
    monkeypatch.setattr(hook, "acknowledge_relay", lambda deliveries, **_scope: acknowledged.append(deliveries) or deliveries)
    with claude_setup_session_lock(hook, "target-session"), pytest.raises(SystemExit):
        hook.main()
    # Resume arms idle only after the emitted delivery's ACK is confirmed.
    armed = [{"idle": True, "origin": "session_start"}] if source == "resume" else []
    assert registrations == [{"idle": False}, *armed]
    assert len(turns) == 1
    assert acknowledged == [[DELIVERY]]


@pytest.mark.parametrize("source", ["startup", "clear"])
def test_claude_session_start_startup_and_clear_leave_relay_to_first_prompt(monkeypatch, source):
    hook = _load("claude_start_source_deferred", "integrations/claude-code/hooks/session_start.py")
    monkeypatch.setattr(hook, "read_hook_input", lambda: {"cwd": ".", "session_id": "target-session", "source": source})
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "pin_container", lambda *_a, **_k: None)
    registrations, turns, acknowledged, oriented = [], [], [], []
    monkeypatch.setattr(hook, "register_claude_wake", lambda *args, **kwargs: registrations.append(kwargs))

    def request(method, path, body, **_k):
        turns.append((method, path, body))
        # Like the server, a one-character budget fits no rendered delivery.
        return _turn_response([] if body.get("max_chars") == 1 else [DELIVERY])

    monkeypatch.setattr(hook, "relay_request", request)
    monkeypatch.setattr(hook, "acknowledge_relay", lambda deliveries, **_scope: acknowledged.append(deliveries))
    monkeypatch.setattr(hook, "_fetch_orientation", lambda *args: oriented.append(args) or [])
    with pytest.raises(SystemExit):
        hook.main()
    assert registrations == [{"idle": False}, {"idle": True, "origin": "session_start"}]
    assert [(method, path, body["session_ref"], body["container_ref"], body["max_chars"])
            for method, path, body in turns] == [
        ("POST", "/relay/turn", "target-session", "git:example/repo", 1),
    ]
    assert acknowledged == []
    assert len(oriented) == 1


@pytest.mark.parametrize("source", ["startup", "clear"])
@pytest.mark.parametrize("state_case", ["intent", "legacy", "invalid", "locked"])
def test_claude_session_start_startup_clear_registration_keeps_helper_semantics(
    monkeypatch, source, state_case,
):
    hook = _load("claude_start_source_helper", "integrations/claude-code/hooks/session_start.py")
    helper = hook.relay_turn.__globals__
    monkeypatch.setattr(hook, "read_hook_input", lambda: {"cwd": ".", "session_id": "move-session", "source": source})
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:new/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "actor")
    monkeypatch.setattr(hook, "pin_container", lambda *_a, **_k: None)
    monkeypatch.setattr(hook, "register_claude_wake", lambda *_a, **_k: None)
    sessions = helper["SESSIONS_DIR"]
    sessions.mkdir(parents=True, exist_ok=True)
    state_file = sessions / "move-session.json"
    if state_case == "intent":
        state_file.write_text(json.dumps({
            "container_ref": "git:old/repo",
            "last_confirmed_container_ref": "git:old/repo",
            "last_confirmed_endpoint_id": "relay-session-old",
            "last_confirmed_scope_generation": 0,
            "relay_turn_intent": {
                "runtime": "claude-code", "source_container_ref": "git:old/repo",
                "destination_container_ref": "git:middle/repo",
                "endpoint_id": "relay-session-old", "scope_generation": 0,
            },
        }), encoding="utf-8")
    elif state_case == "legacy":
        # Older hook state kept only the pin; the helper looks the endpoint up first.
        state_file.write_text(json.dumps({"container_ref": "git:old/repo"}), encoding="utf-8")
    elif state_case == "invalid":
        state_file.write_text("{not json", encoding="utf-8")
    else:
        monkeypatch.setitem(helper, "_acquire_session_lock", lambda *_a, **_k: None)
    calls, acknowledged, oriented = [], [], []
    generations = {"git:old/repo": 0, "git:middle/repo": 1, "git:new/repo": 2 if state_case == "intent" else 1}

    def request(method, path, body, **_k):
        calls.append((method, path, body))
        if method == "GET":
            return [{
                "endpoint_id": "relay-session-old", "runtime": "claude-code",
                "session_ref": "move-session", "container_ref": "git:old/repo", "scope_generation": 0,
            }]
        return _turn_response(
            [] if body.get("max_chars") == 1 else [DELIVERY],
            container_ref=body["container_ref"], endpoint_id="relay-session-old",
            scope_generation=generations[body["container_ref"]],
        )

    monkeypatch.setattr(hook, "relay_request", request)
    monkeypatch.setattr(hook, "acknowledge_relay", lambda deliveries, **_scope: acknowledged.append(deliveries))
    monkeypatch.setattr(hook, "_fetch_orientation", lambda *args: oriented.append(args) or [])
    with pytest.raises(SystemExit):
        hook.main()
    posts = [(body["container_ref"], body["max_chars"], body.get("max_messages"))
             for method, _path, body in calls if method == "POST"]
    assert acknowledged == [] and len(oriented) == 1
    if state_case in ("invalid", "locked"):
        # The helper's early returns are unchanged: no request, orientation still runs.
        assert calls == []
        return
    if state_case == "intent":
        assert posts == [("git:middle/repo", 1, 1), ("git:new/repo", 1, None)]
    else:
        assert [method for method, _path, _body in calls] == ["GET", "POST"]
        assert posts == [("git:new/repo", 1, None)]
    final = calls[-1][2]
    assert final["previous_endpoint_id"] == "relay-session-old"
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state["last_confirmed_container_ref"] == "git:new/repo"
    assert state["last_confirmed_endpoint_id"] == "relay-session-old"
    assert state["last_confirmed_scope_generation"] == generations["git:new/repo"]


def test_claude_prompt_wake_notice_matching_is_strict(monkeypatch):
    from app.claude_wake_transport import _wake_frame

    monkeypatch.delitem(sys.modules, "common", raising=False)
    prompt = _load("claude_wake_marker_prompt", "integrations/claude-code/hooks/user_prompt_submit.py")
    marked = _wake_frame()["message"]["content"]
    hexpart = marked[-33:-1]

    def is_wake(text):
        return text == prompt._LEGACY_WAKE_NOTICE or prompt._WAKE_NOTICE_RE.fullmatch(text) is not None

    assert marked != _wake_frame()["message"]["content"]
    assert is_wake("Pallium Relay wake notice: new messages available.")
    assert is_wake(marked)
    base = "Pallium Relay wake notice: new messages available."
    for text in (
        marked + "\n", marked + "\r", "\n" + marked, marked + " ", " " + marked,
        marked.replace(hexpart, "F" * 32), marked.replace(hexpart, "g" * 32),
        marked.replace(hexpart, hexpart[:31]), marked.replace(hexpart, hexpart + "0"),
        marked.replace(":v1:", ":v2:"), marked.replace(". [", ".["), marked + " user note",
        base + " [pallium-wake:v1:]", base + "\n", base + " ", "Please explain: " + marked,
    ):
        assert not is_wake(text), repr(text)
