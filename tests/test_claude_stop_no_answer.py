"""A Claude window without the mod whose Stop gets no answer from Relay."""

from __future__ import annotations

import io
import json
import urllib.error
import uuid

import pytest

from core.claude_wake import ClaudeWakeRegistry
from tests.test_claude_wake_scope_move import (  # noqa: F401
    A, B, CRED, SID, _state, _wake_and_emit_once, harness,
)

FIRST, SECOND = (str(uuid.UUID(int=number)) for number in (1, 2))


@pytest.fixture
def h(harness, monkeypatch, tmp_path):  # noqa: F811
    """The shared harness, with the prompt identity Claude gives every hook and complete HTTP answers."""
    class Opener:
        def open(self, request, timeout):
            path = request.full_url.removeprefix(harness.common["PALLIUM_BASE_URL"])
            answer = harness.http.post(path, content=request.data, headers={"Content-Type": "application/json"})
            if answer.status_code >= 400:
                raise urllib.error.HTTPError(
                    request.full_url, answer.status_code, "x", answer.headers, io.BytesIO(answer.content))
            body = io.BytesIO(b"")
            body.headers = answer.headers
            return body

    for hook in (harness.stop, harness.prompt):
        monkeypatch.setitem(hook.relay_turn.__globals__, "_build_opener", lambda *_: Opener())

    def typed(prompt_id, text="/typed"):
        monkeypatch.setattr(harness.prompt, "read_hook_input", lambda: {
            "session_id": SID, "cwd": str(tmp_path), "prompt": text, "prompt_id": prompt_id})
        output = harness.natural_prompt()
        monkeypatch.setattr(harness.prompt, "read_hook_input", lambda: {
            "session_id": SID, "cwd": str(tmp_path), "prompt": "Pallium Relay wake notice: new messages available.",
            "prompt_id": str(uuid.uuid4())})
        return output

    monkeypatch.setattr(harness.stop, "read_hook_input", lambda: {
        "session_id": SID, "cwd": str(tmp_path), "transcript_path": "", "prompt_id": FIRST})
    ask = harness.stop.relay_request  # Without an answer the hook's own request says so, see the last test.
    monkeypatch.setattr(harness.stop, "relay_request", lambda method, path, body, **kwargs: (
        ask(method, path, body, **kwargs) or (harness.stop.UNANSWERED if path == "/relay/turn" else None)))
    harness.typed = typed
    typed(FIRST, "a prompt long enough to ask Relay for mail")
    assert _state(harness.registry, A) == "busy"
    return harness


def _recover(h):
    from app.claude_wake import drain_claude_relay_wakes, recover_claude_relay_wakes

    recover_claude_relay_wakes(h.registry, h.relay)
    drain_claude_relay_wakes(h.registry)


def _during_stop(h, monkeypatch, action, answer=None):
    """Run ``action`` while the Stop waits for its Relay turn, which then gets no answer, or ``answer``."""
    ask = h.stop.relay_request

    def request(method, path, body, **kwargs):
        if path != "/relay/turn":
            return ask(method, path, body, **kwargs)
        response = ask(method, path, body, **kwargs) if answer else h.stop.UNANSWERED
        action()
        return response

    monkeypatch.setattr(h.stop, "relay_request", request)
    h.run_stop()


@pytest.mark.parametrize("cwd", [A, B])
@pytest.mark.parametrize("sent", ["before the stop", "after the stop"])
def test_a_window_whose_stop_got_no_answer_is_still_woken(h, sent, cwd):
    h.cwd[0] = cwd
    if sent == "before the stop":
        h.send()
    h.lose[:] = ["before"]
    h.run_stop()
    assert _state(h.registry, A) == "idle"
    if sent == "after the stop":
        h.send()
    _wake_and_emit_once(h)


def test_mail_claimed_for_a_lost_answer_wakes_the_window_again_after_its_lease(h):
    from storage.sqlite_schema import RelayDeliveryRecord

    first = h.send()
    h.lose[:] = ["after"]
    h.run_stop()
    assert h.deliveries() == [("claimed", 1, A)] and h.acks == [] and _state(h.registry, A) == "idle"
    _recover(h)
    assert h.transport == [], "a live claim is left alone"
    with h.relay._store._relay_session_factory() as db:
        row = db.get(RelayDeliveryRecord, first)
        row.lease_expires_at = row.claimed_at
        db.commit()
    _recover(h)
    assert len(h.transport) == 1, "nobody typed"
    assert h.natural_prompt().count("D-payload") == 1 and h.acks == [(first, 200)]


def test_a_sibling_wakes_the_window_while_the_lost_claim_is_live(h):
    h.send()
    h.lose[:] = ["after"]
    h.run_stop()
    sibling = h.send()
    _recover(h)
    assert len(h.transport) == 1 and h.natural_prompt().count("D-payload") == 1 and h.acks == [(sibling, 200)]


def test_an_ordinary_stop_registers_once_and_the_next_message_wakes_the_window(h, monkeypatch):
    hook, posted = h.stop.relay_turn.__globals__, []
    post = hook["_post_claude_wake_registration"]
    monkeypatch.setitem(hook, "_post_claude_wake_registration", lambda body: posted.append(body["idle"]) or post(body))
    h.run_stop()
    assert posted == [True], "the prompt's own registration already says busy"
    assert _state(h.registry, A) == "idle"
    h.send()
    _wake_and_emit_once(h)


NEWER = ["same inbox", "new inbox", "not answered yet", "a start without a prompt", "no prompt id",
         "invalid prompt id", "note not saved", "registration not saved"]


def _newer_work(h, monkeypatch, newer):
    hook = h.prompt.relay_turn.__globals__
    with monkeypatch.context() as window:
        if newer in ("new inbox", "a start without a prompt"):
            window.setenv("CLAUDE_CODE_MESSAGING_SOCKET", CRED["socket_path"] + "-newer")
        if newer == "not answered yet":
            window.setitem(hook, "_post_claude_wake_registration", lambda *_: False)
        if newer == "note not saved":
            window.setitem(hook, "_update_session_state", lambda *_: False)
        if newer == "registration not saved":
            window.setitem(hook, "_write_wake_intent", lambda *_a, **_k: False)
        if newer == "a start without a prompt":
            assert hook["register_claude_wake"](SID, idle=False) is True
        else:
            h.typed({"no prompt id": None, "invalid prompt id": "not-a-uuid"}.get(newer, SECOND),
                    "a newer prompt that is long enough to ask Relay for mail")


@pytest.mark.parametrize("answer", [None, "empty"])
@pytest.mark.parametrize("newer", NEWER)
def test_an_old_stop_never_marks_newer_work_idle(h, monkeypatch, newer, answer):
    _during_stop(h, monkeypatch, lambda: _newer_work(h, monkeypatch, newer), answer)
    h.send()
    _recover(h)
    assert _state(h.registry, A) == "busy" and h.transport == []


@pytest.mark.parametrize("newer", NEWER)
def test_an_unanswered_old_stop_that_starts_after_newer_work_arms_nothing(h, monkeypatch, newer):
    _newer_work(h, monkeypatch, newer)
    h.lose[:] = ["before"]
    h.run_stop()
    h.send()
    _recover(h)
    assert _state(h.registry, A) == "busy" and h.transport == []


def test_a_prompt_that_registers_after_the_idle_was_saved_keeps_the_window_busy(h, monkeypatch):
    hook = h.stop.relay_turn.__globals__
    post = hook["_post_claude_wake_registration"]

    def newer_prompt_first(payload):
        if payload["idle"]:
            h.typed(SECOND)
        return post(payload)

    monkeypatch.setitem(hook, "_post_claude_wake_registration", newer_prompt_first)
    h.lose[:] = ["before"]
    h.run_stop()
    assert _state(h.registry, A) == "busy"


def test_a_service_restart_during_the_turn_keeps_the_proof(h):
    h.registry.__init__(state_dir=h.registry._state_dir)
    h.lose[:] = ["before"]
    h.run_stop()
    assert _state(h.registry, A) == "idle"
    assert _state(ClaudeWakeRegistry(state_dir=h.registry._state_dir), A) == "idle"


def test_a_saved_project_move_keeps_the_window_busy(h):
    common = h.common
    container, endpoint, generation = common["session_mailbox"](SID)
    assert common["_update_session_state"](SID, lambda state: {**state, "relay_turn_intent": {
        "runtime": "claude-code", "source_container_ref": container, "endpoint_id": endpoint,
        "scope_generation": generation, "destination_container_ref": B}})
    h.lose[:] = ["before"]
    h.run_stop()
    assert _state(h.registry, A) == "busy"


def test_a_wake_still_on_its_way_stays_reserved(h):
    h.run_stop()
    h.send()
    _recover(h)
    assert _state(h.registry, A) == "wake_inflight"
    h.lose[:] = ["before"]
    h.run_stop()
    assert _state(h.registry, A) == "wake_inflight" and len(h.transport) == 1


@pytest.mark.parametrize("delivered", [True, False], ids=["idle request arrives", "idle request lost"])
def test_newer_work_seen_only_by_the_service_beats_an_idle_that_is_already_saved(h, monkeypatch, delivered):
    """The service marks a newer turn busy without the intent lock, so also between saving the idle and applying it."""
    hook = h.stop.relay_turn.__globals__
    write, post, seen = hook["_write_wake_intent"], hook["_post_claude_wake_registration"], []

    def saved(payload, **kwargs):
        done = write(payload, **kwargs)
        if payload.get("idle"):
            seen.append((done, h.registry.mark_busy(
                runtime="claude-code", session_ref=SID, container_ref=A, endpoint_id=payload["bound_endpoint_id"])))
        return done

    monkeypatch.setitem(hook, "_write_wake_intent", saved)
    monkeypatch.setitem(hook, "_post_claude_wake_registration",
                        lambda body: post(body) if delivered or not body["idle"] else None)
    h.lose[:] = ["before"]
    h.run_stop()
    assert seen == [(True, True)]
    h.registry.recover_intents(verify_binding=lambda **_: True)
    h.send()
    _recover(h)
    assert _state(h.registry, A) == "busy" and h.transport == []


def test_a_prompt_whose_registration_was_replaced_is_marked_busy_by_its_own_turn(h):
    """A Stop that started after this prompt may still win the registration, but not over the prompt's turn."""
    hook, busy = h.prompt.relay_turn.__globals__, h.prompt.register_claude_wake

    def replaced(session_ref, **kwargs):
        done = busy(session_ref, **kwargs)
        own = hook["claude_wake_generation"](session_ref)
        assert hook["register_claude_wake"](session_ref, idle=True)
        hook["_wake_generations"][session_ref] = own
        return done

    h.prompt.register_claude_wake = replaced
    h.typed(SECOND, "a newer prompt that is long enough to ask Relay for mail")
    assert _state(h.registry, A) == "busy"


@pytest.mark.parametrize("quarantined", [True, False])
def test_newer_work_that_could_not_be_saved_still_beats_an_older_idle_after_a_restart(h, monkeypatch, quarantined):
    hook = h.stop.relay_turn.__globals__
    write = hook["_write_wake_intent"]

    def saved(payload, **kwargs):
        done = write(payload, **kwargs)
        if payload.get("idle"):
            with monkeypatch.context() as disk:
                disk.setattr(h.registry, "_write_canonical_locked", lambda *_: False)
                if not quarantined:
                    disk.setattr(h.registry, "_quarantine_or_mark_unusable_locked", lambda: False)
                h.registry.mark_busy(runtime="claude-code", session_ref=SID, container_ref=A,
                                     endpoint_id=payload["bound_endpoint_id"])
        return done

    monkeypatch.setitem(hook, "_write_wake_intent", saved)
    monkeypatch.setitem(hook, "_post_claude_wake_registration", lambda _: None)
    h.lose[:] = ["before"]
    h.run_stop()
    h.registry.recover_intents(verify_binding=lambda **_: True)
    assert all(row.state == "busy" for row in h.registry._registrations.values())
    if quarantined:
        again = ClaudeWakeRegistry(state_dir=h.registry._state_dir)
        again.recover_intents(verify_binding=lambda **_: True)
        assert all(row.state != "idle" for row in again._registrations.values())


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("answer", ["empty", "none"])
def test_a_recovery_pass_before_the_idle_request_does_not_spoil_it(h, monkeypatch, answer, restart):
    from core.claude_wake import ClaudeWakeRegistry as Registry

    hook = h.stop.relay_turn.__globals__
    post, passes = hook["_post_claude_wake_registration"], []

    def recovered_first(body):
        if body["idle"]:
            if restart:  # The same service object with what a new process would load.
                h.registry._registrations = Registry(state_dir=h.registry._state_dir)._registrations
                h.registry._handled.clear()
            for _ in range(2):
                h.registry.recover_intents(verify_binding=lambda **_: True)
                passes.append(_state(h.registry, A))
        return post(body)

    monkeypatch.setitem(hook, "_post_claude_wake_registration", recovered_first)
    if answer == "none":
        h.lose[:] = ["before"]
    h.run_stop()
    assert passes == ["busy", "busy"], "a replay alone never makes the window idle"
    assert _state(h.registry, A) == "idle"
    h.send()
    _wake_and_emit_once(h)


@pytest.mark.parametrize("wake", ["none", "in flight"])
def test_an_old_stop_leaves_a_finished_newer_window_alone(h, monkeypatch, wake):
    hook, newer = h.prompt.relay_turn.__globals__, CRED["socket_path"] + "-newer"

    def newer_window_starts_and_finishes():
        with monkeypatch.context() as window:
            window.setenv("CLAUDE_CODE_MESSAGING_SOCKET", newer)
            h.typed(SECOND, "a newer prompt that is long enough to ask Relay for mail")
            assert hook["register_claude_wake"](SID, idle=True) is True
        if wake == "in flight":
            h.send()
            _recover(h)

    _during_stop(h, monkeypatch, newer_window_starts_and_finishes)
    if wake == "none":
        assert _state(h.registry, A) == "idle"
        h.send()
        _recover(h)
    assert _state(h.registry, A) == "wake_inflight"
    assert {row.socket_path for row in h.registry._registrations.values()} == {newer}
    assert [sent[0] for sent in h.transport] == [newer]


def test_an_old_note_proves_nothing_after_its_registration_ended_and_the_service_restarted(h):
    """Same inbox, token and mailbox. Only the number tells the newer registration from the old one."""
    assert h.common["close_claude_wake"](SID, credential_loss=True) is True and _state(h.registry, A) is None
    fresh = ClaudeWakeRegistry(state_dir=h.registry._state_dir)
    h.registry._registrations, h.registry._generation = fresh._registrations, fresh._generation
    for _ in range(8):  # A counter that starts over reaches the old number within these.
        assert h.common["register_claude_wake"](SID, idle=False) is True
        h.typed(None, "a newer prompt that is long enough to ask Relay for mail")
        assert h.stop.claude_prompt_generation(SID, FIRST) is None
    h.lose[:] = ["before"]
    h.run_stop()
    h.send()
    _recover(h)
    assert _state(h.registry, A) == "busy" and h.transport == []


def test_a_restart_never_gives_an_ended_registrations_number_again(tmp_path):
    from tests.test_claude_wake_registration import PAYLOAD

    def busy(registry, intent):
        directory = tmp_path / "intents"
        directory.mkdir(exist_ok=True)
        path = registry._intent_path("claude-code", PAYLOAD["session_ref"], PAYLOAD["container_ref"])
        path.write_text(json.dumps({**PAYLOAD, "idle": False, "intent_id": intent}), encoding="utf-8")
        given = []
        assert registry.register(**{**PAYLOAD, "idle": False}, intent_id=intent, on_applied=given.append)
        return given[0]

    first = ClaudeWakeRegistry(state_dir=tmp_path)
    ended = busy(first, "first")
    assert first.remove(**{key: PAYLOAD[key] for key in ("runtime", "session_ref", "container_ref")})
    assert busy(ClaudeWakeRegistry(state_dir=tmp_path), "second") > ended


@pytest.mark.parametrize("newer", [None, *NEWER])
def test_a_turn_that_ended_on_an_api_error_leaves_newer_work_busy(h, monkeypatch, newer):
    from tests.test_claude_code_integration import _load_claude_hook

    failure = _load_claude_hook("stop_failure", monkeypatch)
    monkeypatch.setattr(failure, "read_hook_input", lambda: {"session_id": SID, "prompt_id": FIRST})
    hook = failure.register_claude_wake.__globals__
    source = h.stop.relay_turn.__globals__
    for name in ("_build_opener", "_run_before_deadline", "session_mailbox"):
        monkeypatch.setitem(hook, name, source[name])
    write = hook["_write_wake_intent"]

    def first_newer(payload, **kwargs):
        if newer:
            _newer_work(h, monkeypatch, newer)
        return write(payload, **kwargs)

    monkeypatch.setitem(hook, "_write_wake_intent", first_newer)
    with pytest.raises(SystemExit):
        failure.main()
    assert _state(h.registry, A) == ("busy" if newer else "idle")


def _refusal(code):
    return urllib.error.HTTPError("http://127.0.0.1", code, "fixture", {}, io.BytesIO(b"{}"))


@pytest.mark.parametrize(("failure", "state"), [
    (TimeoutError("slow"), "idle"), (ConnectionRefusedError("down"), "idle"), (_refusal(503), "idle"),
    (_refusal(404), "busy"), (_refusal(409), "busy"), (_refusal(422), "busy"), ("not json", "busy"), ({}, "busy"),
    ({"unanswered": True}, "busy"), ({"error": "relay turn unanswered"}, "busy"),
    (None, "busy"), ([], "busy"), (0, "busy"), ("\"ok\"", "busy"), (PermissionError("local"), "busy"),
])
def test_only_a_missing_answer_counts_as_one(h, monkeypatch, failure, state):
    from tests.test_hook_common_parity import cc_common  # Its own request function: the harness replaced h's.

    def urlopen(_request, timeout):
        if isinstance(failure, Exception):
            raise failure
        return io.BytesIO((failure if isinstance(failure, str) else json.dumps(failure)).encode())

    monkeypatch.setattr(cc_common, "_urlopen", urlopen)
    monkeypatch.setattr(cc_common, "UNANSWERED", h.stop.UNANSWERED)  # Hooks share one module; tests load copies.
    ask = h.stop.relay_request
    monkeypatch.setattr(h.stop, "relay_request", lambda method, path, body, **kwargs: (
        cc_common.relay_request if path == "/relay/turn" else ask)(method, path, body, **kwargs))
    h.run_stop()
    assert _state(h.registry, A) == state


@pytest.mark.parametrize("fields,valid", [
    ({"idle": True, "after_generation": 7}, True), ({"idle": False, "after_generation": 7}, False),
    ({"idle": True, "after_generation": "7"}, False), ({"idle": True, "after_generation": 0}, False),
])
def test_the_repair_tool_reads_a_waiting_idle_that_names_its_turn(tmp_path, fields, valid):
    from app.tools.relay_endpoint_repair import _claude_intents, _digest

    identity = ("claude-code", SID, A)
    (tmp_path / f"{_digest([*identity])}.json").write_text(json.dumps({
        **dict(zip(("runtime", "session_ref", "container_ref"), identity)),
        "socket_path": "s", "token": "t", "intent_id": "i", **fields}), encoding="utf-8")
    if valid:
        assert _claude_intents(tmp_path)[1] == {identity}
    else:
        with pytest.raises(ValueError):
            _claude_intents(tmp_path)
