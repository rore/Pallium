"""A Claude window without the mod whose Stop gets no answer from Relay."""

from __future__ import annotations

import io
import json
import os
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


@pytest.mark.parametrize("answer", [None, "empty"])
def test_an_old_stop_leaves_the_waiting_idle_of_a_newer_window_alone(h, monkeypatch, answer):
    """The newer window has finished and saved its idle, but its request is still on the way."""
    hook, newer, waiting = h.prompt.relay_turn.__globals__, CRED["socket_path"] + "-newer", []
    post = hook["_post_claude_wake_registration"]

    def newer_window_finishes():
        with monkeypatch.context() as window:
            window.setenv("CLAUDE_CODE_MESSAGING_SOCKET", newer)
            h.typed(SECOND, "a newer prompt that is long enough to ask Relay for mail")
            window.setitem(hook, "_post_claude_wake_registration", lambda body: waiting.append(body))
            own = hook["claude_prompt_generation"](SID, SECOND)
            assert own is not None
            hook["register_claude_wake"](SID, idle=True, after=own)

    _during_stop(h, monkeypatch, newer_window_finishes, answer)
    assert _state(h.registry, A) == "busy" and post(waiting[0]) is True
    h.send()
    _recover(h)
    assert [sent[0] for sent in h.transport] == [newer]


@pytest.mark.parametrize("answer", ["empty", "none"])
def test_an_outdated_waiting_idle_does_not_block_the_current_turn(h, monkeypatch, answer):
    hook = h.stop.relay_turn.__globals__
    old = hook["claude_prompt_generation"](SID, FIRST)
    saved = []
    with monkeypatch.context() as service:
        service.setitem(hook, "_post_claude_wake_registration", lambda body: saved.append(body))
        hook["register_claude_wake"](SID, idle=True, after=old)
    h.typed(SECOND, "a newer prompt that is long enough to ask Relay for mail")
    target = hook["_wake_intent_path"]("claude-code", SID, A)
    assert not target.exists() and saved[0]["after_generation"] == old
    target.write_text(json.dumps(saved[0]), encoding="utf-8")
    monkeypatch.setattr(h.stop, "read_hook_input", lambda: {
        "session_id": SID, "cwd": ".", "transcript_path": "", "prompt_id": SECOND})
    if answer == "none":
        h.lose[:] = ["before"]
    h.run_stop()
    assert _state(h.registry, A) == "idle"
    h.send()
    _wake_and_emit_once(h)


def test_an_old_stop_leaves_a_waiting_close_alone(h, monkeypatch):
    hook = h.prompt.relay_turn.__globals__

    def closed():
        with monkeypatch.context() as service:
            service.setitem(hook, "_build_opener", lambda *_: (_ for _ in ()).throw(TimeoutError()))
            hook["close_claude_wake"](SID)

    _during_stop(h, monkeypatch, closed)
    h.registry.recover_intents(verify_binding=lambda **_: True)
    assert _state(h.registry, A) is None


def test_a_repeated_stop_replaces_its_own_waiting_idle(h, monkeypatch):
    hook = h.stop.relay_turn.__globals__
    with monkeypatch.context() as service:
        service.setitem(hook, "_post_claude_wake_registration", lambda _: None)
        h.lose[:] = ["before"]
        h.run_stop()
    assert _state(h.registry, A) == "busy"
    h.lose[:] = ["before"]
    h.run_stop()
    h.send()
    _wake_and_emit_once(h)


@pytest.mark.parametrize("counted", [False, True])
def test_an_old_note_proves_nothing_after_its_registration_ended_and_the_service_restarted(h, monkeypatch, counted):
    """Same inbox, token and mailbox. Only the number tells the newer registration from the old one.

    ``counted``: the newer one gets the next number after the saved window's, as an earlier version
    gives it after a rollback.
    """
    from types import SimpleNamespace

    def restart():
        fresh = ClaudeWakeRegistry(state_dir=h.registry._state_dir)
        h.registry._registrations, h.registry._generation = fresh._registrations, fresh._generation

    assert h.common["relay_turn"]("claude-code", "other-session", A, request=h.common["relay_request"])["session"]
    assert h.common["register_claude_wake"]("other-session", idle=False) is True
    saved = next(row for row in h.registry._registrations.values() if row.session_ref == "other-session").generation
    steps = SimpleNamespace(randbits=lambda _: 5)
    monkeypatch.setattr("core.claude_wake.secrets", steps)
    assert h.common["register_claude_wake"](SID, idle=False) is True
    h.common["note_claude_prompt"](SID, FIRST)
    assert h.stop.claude_prompt_generation(SID, FIRST) == saved + 6
    assert h.common["close_claude_wake"](SID, credential_loss=True) is True and _state(h.registry, A) is None
    restart()
    steps.randbits = lambda _: 0 if counted else 7
    h.typed(None, "a newer prompt that is long enough to ask Relay for mail")
    newer = next(row for row in h.registry._registrations.values() if row.session_ref == SID).generation
    assert newer == saved + (1 if counted else 8)
    for _ in range(2):
        assert _state(h.registry, A) == "busy" and h.stop.claude_prompt_generation(SID, FIRST) is None
        restart()
    h.lose[:] = ["before"]
    h.run_stop()
    h.send()
    _recover(h)
    assert _state(h.registry, A) == "busy" and h.transport == []


@pytest.mark.parametrize("unanswered", [False, True])
@pytest.mark.parametrize("extra", [0, 1], ids=["at the limit", "one byte over"])
def test_an_idle_names_its_registration_only_within_the_size_limit(monkeypatch, tmp_path, extra, unanswered):
    """Without room for the name, an unanswered end registers nothing and an empty one is sent as before."""
    from tests.test_claude_code_integration import _load_claude_hook

    monkeypatch.setenv("PALLIUM_CLAUDE_WAKE_DIR", str(tmp_path))
    hook = _load_claude_hook("common", monkeypatch)
    sent = []
    monkeypatch.setattr(hook, "_post_claude_wake_registration", lambda body: sent.append(body) or True)
    after, limit = 2**128 - 1, hook._CREDENTIAL_BODY_MAX_BYTES
    monkeypatch.setattr(hook, "_saved_wake_row", lambda *_: ({
        "state": "busy", "generation": after, "socket_path": "s", "token": os.environ["CLAUDE_CODE_MESSAGING_TOKEN"],
        "bound_endpoint_id": "relay-session-" + "a" * 32, "bound_scope_generation": 0}, {}))
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "s")

    def idle(token):
        monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", token)
        sent.clear()
        hook._wake_intent_path("claude-code", SID, A).unlink(missing_ok=True)
        done = hook._register_claude_wake(
            SID, (A, "relay-session-" + "a" * 32, 0), idle=True, after=after, unanswered=unanswered)
        return done, len(json.dumps(sent[0]).encode()) if sent else 0

    room = limit - idle("x")[1] + 1 + extra  # Each backslash takes two bytes.
    done, size = idle("\\" * (room // 2) + "x" * (room % 2))
    waiting = hook._read_wake_intent(hook._wake_intent_path("claude-code", SID, A))
    if extra and unanswered:
        assert done is False and not sent and waiting is None
    else:
        assert done is True and waiting == sent[0] and size <= limit
        if extra:  # The hook's own check is the only one left, so it needs the saved row.
            monkeypatch.setattr(hook, "_saved_wake_row", lambda *_: None)
            assert idle(os.environ["CLAUDE_CODE_MESSAGING_TOKEN"]) == (False, 0)
            return
        assert (size == limit, "after_generation" in sent[0]) == (not extra, not extra)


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


@pytest.mark.parametrize("end", ["empty", "continued", "api error", "unanswered"])
def test_a_turn_end_without_room_for_its_number_ends_as_before(h, monkeypatch, end):
    """Every end that already marked the window idle still does, without the number. An unanswered one does not."""
    from tests.test_claude_code_integration import _load_claude_hook

    source, hook, sent = h.stop.relay_turn.__globals__, h.stop.relay_turn.__globals__, []
    if end == "api error":
        failure = _load_claude_hook("stop_failure", monkeypatch)
        monkeypatch.setattr(failure, "read_hook_input", lambda: {"session_id": SID, "prompt_id": FIRST})
        hook = failure.register_claude_wake.__globals__
        for name in ("_build_opener", "_run_before_deadline", "session_mailbox"):
            monkeypatch.setitem(hook, name, source[name])
    row = next(iter(h.registry._registrations.values()))
    without = {key: getattr(row, key) for key in (
        "runtime", "session_ref", "container_ref", "session_namespace", "socket_path", "token", "idle",
        "bound_endpoint_id", "bound_scope_generation")}
    post = hook["_post_claude_wake_registration"]
    monkeypatch.setitem(hook, "_CREDENTIAL_BODY_MAX_BYTES", len(json.dumps({**without, "intent_id": "0" * 32})))
    monkeypatch.setitem(hook, "_post_claude_wake_registration", lambda body: sent.append(dict(body)) or post(body))
    if end == "api error":
        with pytest.raises(SystemExit):
            failure.main()
    else:
        given = h.stop.read_hook_input()
        monkeypatch.setattr(h.stop, "read_hook_input", lambda: {**given, "stop_hook_active": end == "continued"})
        h.lose[:] = ["before"] if end == "unanswered" else []
        h.run_stop()
    if end == "unanswered":
        assert _state(h.registry, A) == "busy" and sent == []
    else:
        assert [body.pop("intent_id") and body for body in sent] == [{**without, "idle": True}]
        assert _state(h.registry, A) == "idle"


# One old and one newer turn, step by step. The old Stop only has its idle left; the newer turn runs whole.
OLD, NEW = ("old saves idle", "old idle arrives"), (
    "busy saved", "busy arrives", "turn marks busy", "stop starts", "idle saved", "idle arrives")


def _orders():
    from itertools import combinations

    for places in combinations(range(len(OLD) + len(NEW)), len(OLD)):
        old, new = iter(OLD), iter(NEW)
        yield [next(old) if place in places else next(new) for place in range(len(OLD) + len(NEW))]


@pytest.mark.parametrize("lost", [None, "old idle arrives", "busy saved", "busy arrives", "idle arrives"])
@pytest.mark.parametrize("inbox", ["same inbox", "new inbox"])
def test_no_order_of_an_old_and_a_newer_turn_loses_or_misplaces_the_window(monkeypatch, tmp_path, inbox, lost):
    from tests.test_claude_code_integration import _load_claude_hook

    monkeypatch.setattr("os.fsync", lambda _: None)  # Thousands of small writes, and no crash is simulated.
    monkeypatch.setenv("PALLIUM_CLAUDE_WAKE_DIR", str(tmp_path / "start"))
    hook = _load_claude_hook("common", monkeypatch)
    sent: list[dict] = []
    monkeypatch.setattr(hook, "_post_claude_wake_registration", lambda body: sent.append(dict(body)))
    mailbox = (A, "relay-session-" + "a" * 32, 0)
    window = {"old": CRED["socket_path"], "new": CRED["socket_path"] + ("" if inbox == "same inbox" else "-newer")}
    failures = []
    for number, order in enumerate(_orders()):
        for recovery in (False, True):  # Whether a recovery pass runs before every step.
            hook.CLAUDE_WAKE_DIR = tmp_path / f"{number}-{recovery}"
            hook.CLAUDE_WAKE_INTENTS_DIR = hook.CLAUDE_WAKE_DIR / "intents"
            registry = ClaudeWakeRegistry(state_dir=hook.CLAUDE_WAKE_DIR)

            def save(who, **kwargs):
                monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", window[who])
                monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", CRED["token"])
                sent.clear()
                hook._register_claude_wake(SID, mailbox, **kwargs)
                return sent[0] if sent else None

            def arrive(body):
                given = []
                if body is not None:
                    registry.register(**body, verify_binding=lambda **_: True, on_applied=given.append)
                return given[0] if given else None

            def row():
                return next(iter(registry._registrations.values()))

            old = arrive(save("old", idle=False))
            bodies, new, working = {}, None, False
            for place, step in enumerate(order):
                if recovery:
                    registry.recover_intents(verify_binding=lambda **_: True)
                if step == "old saves idle":
                    bodies["old"] = save("old", idle=True, after=old)
                elif step == "old idle arrives" and step != lost:
                    arrive(bodies["old"])
                elif step == "busy saved" and step != lost:
                    bodies["busy"] = save("new", idle=False)
                elif step == "busy arrives" and step != lost:
                    new = arrive(bodies.get("busy"))
                    working = new is not None
                elif step == "turn marks busy":
                    working = registry.mark_busy(
                        runtime="claude-code", session_ref=SID, container_ref=A, endpoint_id=mailbox[1], generation=new)
                elif step == "stop starts" and (row().state, row().generation) != ("busy", new):
                    new = arrive(save("new", idle=False))  # No proof: it registers its own busy first.
                elif step == "idle saved":
                    bodies["idle"] = save("new", idle=True, after=new)
                elif step == "idle arrives":
                    working = step == lost
                    if step != lost:
                        arrive(bodies["idle"])
                if working and row().state == "idle":
                    failures.append(("newer work marked idle", order[:place + 1], recovery))
            if lost != "idle arrives" and (row().state, row().socket_path) != ("idle", window["new"]):
                failures.append(("the finished window cannot be woken", order, recovery, row().state))
    assert not failures, (len(failures), failures[:3])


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
