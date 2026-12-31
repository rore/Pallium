"""Moves saved by earlier versions, and the exact confirmation of a wake."""
from __future__ import annotations

import importlib.util
import io
import json
import sys
import urllib.error
from pathlib import Path

import pytest

from app.claude_wake import drain_claude_relay_wakes, recover_claude_relay_wakes
from app.claude_wake_transport import _wake_frame
from storage.sqlite_schema import RelayDeliveryRecord, RelayEndpointGenerationRecord, RelaySessionRecord
from tests.test_claude_wake_scope_move import A, B, SID, _older_address, _row as _registered, _state, harness  # noqa: F401 - pytest fixture

C = "git:github.com/x/free"
OTHER_ID = "relay-session-" + "0" * 32


def _file(h) -> Path:
    return Path(h.common["SESSIONS_DIR"]) / f"{SID}.json"


def _saved(h) -> dict:
    return json.loads(_file(h).read_text(encoding="utf-8"))


def _home(h) -> tuple:
    return tuple(_saved(h)[f"last_confirmed_{key}"] for key in ("container_ref", "endpoint_id", "scope_generation"))


def _addresses(h) -> tuple:
    with h.relay._store._relay_session_factory() as db:
        return (
            sorted((s.id, s.container_ref, s.alias or "", s.state)
                   for s in db.query(RelaySessionRecord).filter(RelaySessionRecord.session_ref == SID)),
            sorted((g.endpoint_id, g.generation) for g in db.query(RelayEndpointGenerationRecord)),
        )


def _mail(h, endpoint) -> list:
    with h.relay._store._relay_session_factory() as db:
        return sorted((d.id, d.state, d.attempts, d.claim_token or "") for d in db.query(RelayDeliveryRecord)
                      .filter(RelayDeliveryRecord.recipient_endpoint_id == endpoint))


def _post(h, endpoint, container, text) -> None:
    sender = {"runtime": "codex", "session_ref": "sender", "container_ref": container}
    assert h.http.post("/relay/turn", json=sender).status_code == 200
    sent = h.http.post("/relay/messages", json={
        "sender_runtime": "codex", "sender_session_ref": "sender", "recipient": endpoint,
        "payload": text, "container_ref": container,
    })
    assert sent.status_code == 200, sent.text


@pytest.fixture
def live(harness, monkeypatch):  # noqa: F811
    """A session with its mailbox in A, and an older address of the same session in B.

    The hooks use their own relay_request over real routes, and wakes are the real tagged frames.
    """
    h = harness
    h.requests, h.lose_answer, h.fault_for = [], [], {}
    h.moves, h.frames, h.fault = [], [], None

    class Transport:
        accepts_frame_id = True

        def __call__(self, _socket, _token, *, frame_id=None):
            h.frames.append(_wake_frame(frame_id)["message"]["content"])
            return "accepted"

    monkeypatch.setattr("app.claude_wake.claude_wake_transport", Transport())
    for hook in (h.stop, h.prompt):
        common = hook.relay_turn.__globals__
        spec = importlib.util.spec_from_file_location("unpatched_claude_common", common["__file__"])
        fresh = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, fresh)
        spec.loader.exec_module(fresh)

        def urlopen(req, timeout, base=fresh.PALLIUM_BASE_URL):
            path = req.full_url.removeprefix(base)
            if path == "/relay/turn":
                h.requests.append(json.loads(req.data))
                h.moves.append(h.requests[-1]["container_ref"])
                if h.fault is not None:
                    raise h.fault(req)
                if h.moves[-1] in h.fault_for:
                    raise h.fault_for[h.moves[-1]]()
            got = h.http.request(req.get_method(), path, content=req.data, headers={"Content-Type": "application/json"})
            if got.status_code >= 400:
                raise urllib.error.HTTPError(req.full_url, got.status_code, "refused", got.headers, io.BytesIO(got.content))
            if path == "/relay/turn" and h.lose_answer and h.lose_answer.pop(0):
                raise TimeoutError
            return io.BytesIO(got.content)

        fresh._urlopen = urlopen

        def request(method, path, body, *, real=fresh.relay_request, deadline_for=common["hook_deadline"], **options):
            options.setdefault("deadline", deadline_for())
            return real(method, path, body, **options)

        monkeypatch.setitem(common, "relay_request", request)
        monkeypatch.setattr(hook, "relay_request", request)

    turns = iter(range(1, 100))
    h.key = None

    def turn(text="a typed prompt"):
        h.key = f"00000000-0000-4000-8000-{next(turns):012d}"
        monkeypatch.setattr(h.prompt, "read_hook_input", lambda: {
            "session_id": SID, "cwd": ".", "prompt": text, "prompt_id": h.key})
        return h.natural_prompt()

    def end():
        monkeypatch.setattr(h.stop, "read_hook_input", lambda: {
            "session_id": SID, "cwd": ".", "transcript_path": "", "prompt_id": h.key})
        h.run_stop()

    def sweep():
        recover_claude_relay_wakes(h.registry, h.relay)
        drain_claude_relay_wakes(h.registry)

    h.turn, h.end, h.sweep = turn, end, sweep
    h.home = _home(h)[1]
    h.other = _older_address(h)
    return h


def test_a_real_wake_that_arrives_after_the_close_leaves_the_mailbox_closed(live) -> None:
    h = live
    h.end()
    _post(h, h.home, A, "one")
    h.sweep()
    own = {"runtime": "claude-code", "session_ref": SID, "container_ref": A, "session_namespace": h.common["SESSION_NAMESPACE"]}
    assert h.http.post("/relay/sessions/close", json=own).status_code == 200
    h.turn(h.frames[0])

    def state():
        return h.http.get("/relay/sessions", params=own).json()[0]["state"]

    assert len(h.frames) == 1 and (state(), h.deliveries()) == ("closed", [("pending", 0, A)])
    assert "one" in h.turn() and (state(), h.deliveries()) == ("recent", [("delivered", 1, A)])


# --- a move an earlier version saved ---------------------------------------

def _save_move(h, destination=C, *, where="profile", source=A, endpoint=None, generation=0) -> None:
    """What an earlier hook left when a project switch was interrupted."""
    move = {"runtime": "claude-code", "source_container_ref": source, "destination_container_ref": destination,
            "endpoint_id": endpoint or h.home, "scope_generation": generation}
    if where == "profile":
        _file(h).write_text(json.dumps(_saved(h) | {"relay_turn_intent": move}), encoding="utf-8")
    else:  # Earlier versions kept every profile's sessions in one folder.
        _file(h).unlink()
        old = _file(h).parent.parent / _file(h).name
        old.write_text(json.dumps({"container_ref": A, "last_confirmed_container_ref": A, "relay_turn_intent": move}),
                       encoding="utf-8")


def _commit(h, destination=C, source=A, generation=0) -> dict:
    answer = h.http.post("/relay/turn", json={
        "runtime": "claude-code", "session_ref": SID, "session_namespace": h.common["SESSION_NAMESPACE"],
        "container_ref": destination, "max_chars": 1, "max_messages": 1, "previous_container_ref": source,
        "previous_endpoint_id": h.home, "previous_scope_generation": generation})
    assert answer.status_code == 200, answer.text
    return answer.json()["session"]


@pytest.mark.parametrize("project", [A, B, C])
@pytest.mark.parametrize("where", ["profile", "shared"])
def test_a_move_saved_before_the_service_took_it_is_completed_once(live, where, project) -> None:
    h = live
    _save_move(h, where=where)
    _post(h, h.home, A, "waiting")
    h.cwd[0] = project
    assert h.turn().count("waiting") == 1
    assert h.moves == [project, C] and h.requests[1]["previous_endpoint_id"] == h.home
    assert _home(h) == (C, h.home, 1) and "relay_turn_intent" not in _saved(h)
    assert [row[1:3] for row in _mail(h, h.home)] == [("delivered", 1)]
    h.turn()
    assert h.moves == [project, C, project] and _home(h) == (C, h.home, 1), "never a second move"
    h.end()
    assert _state(h.registry, C) == "idle"
    _post(h, h.home, C, "after the move")
    h.sweep()
    assert len(h.frames) == 1 and h.turn(h.frames[-1]).count("after the move") == 1


@pytest.mark.parametrize("where", ["profile", "shared"])
def test_a_move_the_service_took_but_whose_answer_was_lost_is_not_repeated(live, where) -> None:
    h = live
    _save_move(h, where=where)
    _commit(h)
    addresses = _addresses(h)
    _post(h, h.home, C, "waiting")
    assert h.turn().count("waiting") == 1
    assert h.moves == [A] and _addresses(h) == addresses
    assert _home(h) == (C, h.home, 1) and "relay_turn_intent" not in _saved(h)


def test_a_move_whose_own_answer_is_lost_is_settled_by_the_next_turn(live) -> None:
    h = live
    _save_move(h)
    h.lose_answer = [False, True]
    h.turn()
    assert h.moves == [A, C] and _home(h) == (A, h.home, 0) and "relay_turn_intent" in _saved(h)
    addresses = _addresses(h)
    h.turn()
    assert h.moves == [A, C, A] and _addresses(h) == addresses
    assert _home(h) == (C, h.home, 1) and "relay_turn_intent" not in _saved(h)


def test_a_move_that_never_reached_the_service_is_asked_again(live) -> None:
    h = live
    _save_move(h)
    h.fault_for = {C: TimeoutError}
    h.turn()
    assert _home(h) == (A, h.home, 0) and "relay_turn_intent" in _saved(h)
    h.fault_for = {}
    h.turn()
    assert h.moves == [A, C, A, C] and _home(h) == (C, h.home, 1) and "relay_turn_intent" not in _saved(h)


@pytest.mark.parametrize("state", ["active", "closed", "unreachable"])
def test_a_saved_move_into_an_occupied_project_is_refused_and_dropped(live, state) -> None:
    h = live
    _post(h, h.other, B, "OTHER-mail")
    with h.relay._store._relay_session_factory.begin() as db:
        db.get(RelaySessionRecord, h.other).state = state
    _save_move(h, B)
    _post(h, h.home, A, "HOME-mail")
    addresses, other_mail = _addresses(h), _mail(h, h.other)
    output = h.turn()
    assert output.count("HOME-mail") == 1 and "OTHER-mail" not in output
    assert h.moves == [A, B] and _addresses(h) == addresses and _mail(h, h.other) == other_mail
    assert _home(h) == (A, h.home, 0) and "relay_turn_intent" not in _saved(h)
    for number in (2, 3):
        h.end()
        assert _state(h.registry, A) == "idle"
        _post(h, h.home, A, f"mail-{number}")
        h.sweep()
        assert h.turn(h.frames[-1]).count(f"mail-{number}") == 1
    assert len(h.frames) == 2 and [row[1:3] for row in _mail(h, h.home)] == [("delivered", 1)] * 3
    assert _mail(h, h.other) == other_mail


@pytest.mark.parametrize("stale", ["generation", "endpoint", "source", "moved-on"])
def test_a_saved_move_that_is_out_of_date_is_dropped_without_asking(live, stale) -> None:
    h = live
    if stale == "moved-on":  # The session has since moved twice and is back.
        _commit(h)
        _commit(h, A, C, 1)
    _save_move(h, **{"generation": {"generation": 4}, "endpoint": {"endpoint": OTHER_ID},
                     "source": {"source": C, "destination": B}}.get(stale, {}))
    _post(h, h.home, A, "waiting")
    addresses, other_mail = _addresses(h), _mail(h, h.other)
    assert h.turn().count("waiting") == 1
    assert h.moves == [A] and _addresses(h) == addresses and _mail(h, h.other) == other_mail
    assert _home(h)[:2] == (A, h.home) and "relay_turn_intent" not in _saved(h)


def test_a_stop_leaves_a_saved_move_to_the_next_prompt(live) -> None:
    h = live
    _save_move(h)
    h.end()
    assert h.moves == [A] and "relay_turn_intent" in _saved(h) and _home(h) == (A, h.home, 0)
    h.turn()
    assert _home(h) == (C, h.home, 1)


def test_a_saved_move_waits_until_an_old_address_is_listed(live) -> None:
    h = live
    with h.relay._store._relay_session_factory.begin() as db:
        db.get(RelaySessionRecord, h.home).session_namespace = None
        db.get(RelaySessionRecord, h.other).session_ref = "someone-else"
    _save_move(h)
    _post(h, h.home, A, "waiting")
    addresses, before = _addresses(h), _file(h).read_bytes()
    assert "waiting" not in h.turn()
    assert h.moves == [A] and _addresses(h) == addresses and _file(h).read_bytes() == before
    h.relay._store.relay_bind_sessions([{
        "endpoint_id": h.home, "runtime": "claude-code", "session_ref": SID,
        "scope_generation": 0, "session_namespace": h.common["SESSION_NAMESPACE"]}])
    assert h.turn().count("waiting") == 1
    assert _home(h) == (C, h.home, 1) and "relay_turn_intent" not in _saved(h)


# --- a wake is confirmed by the prompt it woke ------------------------------


@pytest.fixture
def fail(live, monkeypatch):
    """End the turn on an API error: the real StopFailure hook runs, and Stop does not."""
    from tests.test_claude_code_integration import _load_claude_hook

    hook, common = _load_claude_hook("stop_failure", monkeypatch), live.stop.relay_turn.__globals__
    for name in ("register_claude_wake", "start_hook_deadline"):
        monkeypatch.setattr(hook, name, common[name])
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "session_id": SID, "cwd": ".", "error": "rate_limit", "prompt_id": live.key})

    def run():
        with pytest.raises(SystemExit) as exited:
            hook.main()
        assert exited.value.code == 0
    return run


def _woken(h, fail):
    """An API error armed idle, and a message then reserved a wake."""
    _post(h, h.home, A, "mail-1")
    fail()
    h.sweep()
    assert len(h.frames) == 1 and _state(h.registry, A) == "wake_inflight"
    h.registrations.clear()
    return _row(h)


def _row(h):
    return _registered(h.registry)


def _slot(h) -> Path:
    return h.common["_wake_intent_path"]("claude-code", SID, A)


def _newer(h, monkeypatch, kind, *, consumed, socket="newer-socket", token="newer-token") -> None:
    """A later registration of this session, by default from another process, waiting or already applied."""
    common = h.common
    with monkeypatch.context() as patch:
        patch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", socket)
        patch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", token)
        if not consumed:
            patch.setitem(common, "_post_claude_wake_registration", lambda *_a, **_k: False)
            patch.setitem(common, "_build_opener", lambda *_: None)
        if kind == "close":
            common["close_claude_wake"](SID)
        else:
            common["register_claude_wake"](SID, idle=kind == "idle")


def test_a_wake_is_confirmed_while_the_move_is_saved(live, fail) -> None:
    h = live
    _post(h, h.other, B, "OTHER-mail")
    addresses, home, other_mail = _addresses(h), _home(h), _mail(h, h.other)
    _woken(h, fail)
    for number in (1, 2, 3):
        if number > 1:
            _post(h, h.home, A, f"mail-{number}")
            h.sweep()
        assert len(h.frames) == number and h.turn(h.frames[-1]).count(f"mail-{number}") == 1
        assert _state(h.registry, A) == "busy", "this frame's own admission settled its wake"
        fail() if number < 3 else h.end()  # the woken turns themselves fail too
        assert _state(h.registry, A) == "idle"
    assert [row[1:3] for row in _mail(h, h.home)] == [("delivered", 1)] * 3
    assert _home(h) == home and _addresses(h) == addresses and _mail(h, h.other) == other_mail


@pytest.mark.parametrize("change", ["generation", "endpoint", "source"])
def test_the_woken_prompt_repairs_a_wrong_saved_mailbox(live, fail, change) -> None:
    h = live
    _woken(h, fail)
    key, value = {"generation": ("scope_generation", True), "endpoint": ("endpoint_id", OTHER_ID),
                  "source": ("container_ref", C)}[change]
    _file(h).write_text(json.dumps(_saved(h) | {f"last_confirmed_{key}": value}), encoding="utf-8")
    assert h.turn(h.frames[-1]).count("mail-1") == 1
    assert _home(h) == (A, h.home, 0) and _state(h.registry, A) == "busy"
    h.end()
    _successor_wakes(h)


@pytest.mark.parametrize("change", ["round-trip", "close"])
def test_an_address_that_changed_after_the_wake_is_refused(live, fail, change) -> None:
    h = live
    held = _woken(h, fail)
    if change == "close":
        with h.relay._store._relay_session_factory.begin() as db:
            db.get(RelaySessionRecord, h.home).state = "closed"
    else:
        _commit(h)
        _commit(h, A, C, 1)
    before = list(h.registrations)
    with_the_old_binding = h.common["register_claude_wake"](SID, idle=False, frame_id=held.frame_id, prompt_id="p")
    assert with_the_old_binding is False and h.registrations[len(before):][0][2] == 409
    assert (_row(h).state, _row(h).frame_id) == ("wake_inflight", held.frame_id)


def test_a_wake_held_while_the_mailbox_moved_ends_at_the_new_place(live, fail) -> None:
    h = live
    _woken(h, fail)
    _commit(h)
    before = len(h.registration_attempts)
    assert h.turn(h.frames[-1]).count("mail-1") == 1
    statuses = [
        attempt["status"] for attempt in h.registration_attempts[before:] if attempt["container_ref"] == C
    ]
    assert _home(h) == (C, h.home, 1) and _state(h.registry, C) == "busy", (
        f"Destination wake registration POSTs (one entry per start; None = no HTTP response observed): {statuses}"
    )
    h.end()
    _post(h, h.home, C, "mail-2")
    h.sweep()
    assert len(h.frames) == 2 and h.turn(h.frames[-1]).count("mail-2") == 1


def test_an_applied_close_keeps_the_held_wake_and_its_own_prompt_only_ends_busy(live, fail, monkeypatch) -> None:
    h = live
    held = _woken(h, fail)
    _newer(h, monkeypatch, "close", consumed=True)
    assert _row(h) == held and not _slot(h).exists()
    h.turn(h.frames[-1])
    assert _state(h.registry, A) == "busy"


@pytest.mark.parametrize("lost", ["request", "reply"])
def test_a_lost_confirmation_still_ends_idle_and_wakes_again(live, fail, monkeypatch, lost) -> None:
    from app.claude_wake import recover_claude_registration_intents

    h = live
    _woken(h, fail)
    post = h.common["_post_claude_wake_registration"]
    globals_ = h.prompt.register_claude_wake.__globals__
    with monkeypatch.context() as patch:
        patch.setitem(globals_, "_post_claude_wake_registration",
                      lambda *a, **k: False if lost == "request" else bool(post(*a, **k)) and False)
        assert h.turn(h.frames[-1]).count("mail-1") == 1
    fail()
    recover_claude_registration_intents(h.registry, h.relay)
    assert _state(h.registry, A) == "idle"
    h.turn()
    h.end()
    _post(h, h.home, A, "mail-2")
    h.sweep()
    assert len(h.frames) == 2 and h.turn(h.frames[-1]).count("mail-2") == 1
    assert _state(h.registry, A) == "busy"


@pytest.mark.parametrize("consumed", [False, True], ids=["waiting", "applied"])
def test_a_plain_busy_of_the_same_process_does_not_block_the_confirmation(live, fail, monkeypatch, consumed) -> None:
    h = live
    held = _woken(h, fail)
    _newer(h, monkeypatch, "busy", consumed=consumed, socket=held.socket_path, token=held.token)
    h.turn(h.frames[-1])
    assert _state(h.registry, A) == "busy" and not _slot(h).exists()


def _lose_the_confirmation(h, monkeypatch, *, turn_fails=False) -> tuple:
    """The woken prompt's confirmation never reaches the service. Returns that request."""
    lost, globals_ = [], h.prompt.register_claude_wake.__globals__
    if turn_fails:
        h.fault = lambda req: TimeoutError()
    with monkeypatch.context() as patch:
        patch.setitem(globals_, "_post_claude_wake_registration", lambda payload, **k: bool(lost.append(dict(payload))))
        h.turn(h.frames[-1])
    h.fault = None
    assert len(lost) == 1 and _state(h.registry, A) == "wake_inflight" and _slot(h).exists()
    h.registrations.clear()
    return lost[0]


def test_a_failed_turn_recovers_its_own_lost_confirmation_in_one_request(live, fail, monkeypatch) -> None:
    h = live
    _woken(h, fail)
    lost = _lose_the_confirmation(h, monkeypatch)
    fail()
    assert len(h.registrations) == 1 and _state(h.registry, A) == "idle" and not _slot(h).exists()
    row = _row(h)
    h.common["_post_claude_wake_registration"](lost)  # the first request arrives late
    assert _row(h) == row
    _post(h, h.home, A, "mail-2")
    h.sweep()
    assert len(h.frames) == 2 and _state(h.registry, A) == "wake_inflight", "woken with no turn in between"
    assert h.turn(h.frames[-1]).count("mail-2") == 1
    h.end()
    assert _state(h.registry, A) == "idle"
    assert [row[1:3] for row in _mail(h, h.home)] == [("delivered", 1)] * 2


@pytest.mark.parametrize("back", [False, True], ids=["moved", "moved and back"])
def test_a_wake_sent_before_a_move_settles_and_the_next_message_wakes(live, fail, back) -> None:
    h = live
    _woken(h, fail)
    _commit(h)
    if back:
        _commit(h, A, C, 1)  # No registration between the two moves.
    where, generation = (A, 2) if back else (C, 1)
    assert h.turn(h.frames[-1]).count("mail-1") == 1
    assert _home(h) == (where, h.home, generation)
    h.end()
    _post(h, h.home, where, "mail-2")
    h.sweep()
    assert len(h.frames) == 2 and h.turn(h.frames[-1]).count("mail-2") == 1


@pytest.mark.parametrize("registers", [False, True], ids=["tool or Stop", "typed prompt"])
@pytest.mark.parametrize("late", [1, 2])
def test_late_answers_from_before_a_move_do_not_cost_the_next_wake(live, fail, late, registers) -> None:
    h = live
    common = h.stop.relay_turn.__globals__
    _save_move(h)

    def overlapping(count):
        def request(method, path, body, **_options):
            answer = h.http.request(method, path, json=body)
            if "previous_endpoint_id" not in body:
                assert answer.json()["session"]["scope_generation"] == 0
                if count > 1:
                    overlapping(count - 1)
                else:
                    h.turn()  # Another hook completes the saved move meanwhile.
                    assert _home(h) == (C, h.home, 1)
            return answer.json() if answer.status_code == 200 else {"error": "conflict", "refused": True}
        common["relay_turn"]("claude-code", SID, A, register_session=registers, request=request)
        common["_unsaved_mailboxes"].clear()  # The next hook is a process of its own.

    overlapping(late)
    assert _home(h) == (C, h.home, 1) and "relay_turn_intent" not in _saved(h)
    assert _addresses(h)[1] == [(h.home, 1)]
    fail()
    assert _state(h.registry, C) == "idle"
    _post(h, h.home, C, "mail-1")
    h.sweep()
    assert len(h.frames) == 1 and h.turn(h.frames[-1]).count("mail-1") == 1


@pytest.mark.parametrize("case", ["slot-locked", "canonical-unreadable",
                                  "generation", "frame", "recipient"])
def test_nothing_is_sent_when_the_confirmation_cannot_be_checked(live, fail, monkeypatch, case) -> None:
    h = live
    held = _woken(h, fail)
    _lose_the_confirmation(h, monkeypatch)
    canonical = Path(h.common["CLAUDE_WAKE_DIR"]) / "capabilities.json"
    slot, lock = _slot(h).read_bytes(), None
    if case == "slot-locked":
        lock = h.common["_acquire_file_lock"](_slot(h).with_suffix(".lock"), 0.1)
    elif case == "canonical-unreadable":
        canonical.write_text("{", encoding="utf-8")
    elif case == "generation":
        _file(h).write_text(json.dumps(_saved(h) | {"last_confirmed_scope_generation": 1}), encoding="utf-8")
    else:
        raw = json.loads(canonical.read_text(encoding="utf-8"))
        if case == "frame":
            raw["frame_ids"][held.delivery_id]["frame_id"] = "0" * 32
        else:
            raw["registrations"][0]["recipient_endpoint_id"] = OTHER_ID
        canonical.write_text(json.dumps(raw), encoding="utf-8")
    try:
        fail()
    finally:
        if lock is not None:
            h.common["_release_file_lock"](lock)
    assert h.registrations == [] and _row(h) == held and _slot(h).read_bytes() == slot


def test_with_unreadable_state_the_service_names_the_mailbox_and_the_confirmation_settles(live, fail, monkeypatch) -> None:
    h = live
    _woken(h, fail)
    _lose_the_confirmation(h, monkeypatch)
    _file(h).write_text("{", encoding="utf-8")
    fail()
    assert _state(h.registry, A) == "idle" and len(h.frames) == 1
    _post(h, h.home, A, "mail-2")
    h.sweep()
    assert len(h.frames) == 2 and h.turn(h.frames[-1]).count("mail-2") == 1


def test_a_newer_turn_that_only_marked_the_wake_busy_is_not_visible(live, fail, monkeypatch) -> None:
    h = live
    held = _woken(h, fail)
    _lose_the_confirmation(h, monkeypatch)
    assert h.registry.mark_busy(runtime="claude-code", session_ref=SID, container_ref=A, endpoint_id=h.home) and _row(h) == held
    fail()
    assert _state(h.registry, A) == "idle", "a known limit: that mark leaves no evidence"


@pytest.mark.parametrize("prompt", ["other", "none"])
def test_another_prompts_end_leaves_the_waiting_confirmation(live, fail, monkeypatch, prompt) -> None:
    h = live
    held = _woken(h, fail)
    _lose_the_confirmation(h, monkeypatch)
    slot, h.key = _slot(h).read_bytes(), "00000000-0000-4000-8000-999999999999" if prompt == "other" else None
    fail()
    assert h.registrations == [] and _slot(h).read_bytes() == slot and _row(h) == held


@pytest.mark.parametrize("when,consumed,own", [
    ("before-the-write", False, False), ("before-the-write", True, False), ("before-the-write", False, True),
    ("before-the-write", True, True),
    ("before-the-request", False, False), ("before-the-request", True, False),
    ("before-the-request", False, True), ("before-the-request", True, True),
])
def test_a_newer_busy_survives_the_failed_turns_end(live, fail, monkeypatch, when, consumed, own) -> None:
    h = live
    held = _woken(h, fail)
    lost = _lose_the_confirmation(h, monkeypatch)
    post = h.common["_post_claude_wake_registration"]
    common, creds = h.common, {"socket": held.socket_path, "token": held.token} if own else {}
    name = "_write_wake_intent" if when == "before-the-write" else "_post_claude_wake_registration"
    real, seen = common[name], []

    def newer():
        if when == "before-the-write":
            post(lost)  # a plain busy can follow only once the service took the confirmation
            assert _state(h.registry, A) == "busy"
        with monkeypatch.context() as patch:
            patch.setitem(common, name, real)
            _newer(h, monkeypatch, "busy", consumed=consumed, **creds)
        seen.append((_slot(h).read_bytes() if _slot(h).exists() else None, _row(h)))

    def step(*args, **kwargs):
        if not seen:
            newer()
        return real(*args, **kwargs)

    monkeypatch.setitem(common, name, step)
    fail()
    slot, row = seen[0]
    assert (_slot(h).read_bytes() if _slot(h).exists() else None) == slot and _row(h) == row


def test_when_the_failed_turns_request_is_lost_too_nothing_arms_early(live, fail, monkeypatch) -> None:
    from app.claude_wake import recover_claude_registration_intents

    h = live
    _woken(h, fail)
    _lose_the_confirmation(h, monkeypatch)
    with monkeypatch.context() as patch:
        patch.setitem(h.common, "_post_claude_wake_registration", lambda *_a, **_k: False)
        fail()
    recover_claude_registration_intents(h.registry, h.relay)
    assert _state(h.registry, A) == "busy"
    h.turn()
    h.end()
    _post(h, h.home, A, "mail-2")
    h.sweep()
    assert len(h.frames) == 2 and h.turn(h.frames[-1]).count("mail-2") == 1


def test_a_confirmation_applied_just_before_the_failed_turns_check_sends_nothing_more(live, fail, monkeypatch) -> None:
    h = live
    _woken(h, fail)
    lost = _lose_the_confirmation(h, monkeypatch)
    real, applied = h.common["_write_wake_intent"], []

    def write(*args, **kwargs):
        applied.append(h.common["_post_claude_wake_registration"](lost))
        h.registrations.clear()
        return real(*args, **kwargs)

    monkeypatch.setitem(h.common, "_write_wake_intent", write)
    fail()
    assert applied == [True] and h.registrations == [] and _state(h.registry, A) == "busy"


def test_a_waiting_busy_with_the_same_binding_does_not_block_the_confirmation(live, fail, monkeypatch) -> None:
    h = live
    held = _woken(h, fail)
    _newer(h, monkeypatch, "busy", consumed=False, socket=held.socket_path, token=held.token)
    waiting = json.loads(_slot(h).read_text(encoding="utf-8"))
    _slot(h).write_text(json.dumps(
        waiting | {"bound_endpoint_id": h.home, "bound_scope_generation": 0}), encoding="utf-8")
    h.turn(h.frames[-1])
    row = _row(h)
    assert (row.state, row.bound_endpoint_id, row.bound_scope_generation) == ("busy", h.home, 0)


def _during_the_failed_turns_request(h, fail, monkeypatch, step) -> None:
    """Run ``step`` after StopFailure wrote its idle and before that idle reaches the service."""
    real, ran = h.common["_post_claude_wake_registration"], []

    def post(payload):
        if not ran:
            ran.append(dict(payload))
            step()
        return real(payload)

    with monkeypatch.context() as patch:
        patch.setitem(h.common, "_post_claude_wake_registration", post)
        fail()
    assert ran[0]["idle"] is True and ran[0]["frame_id"]


def _successor_wakes(h) -> None:
    frames = len(h.frames)
    _post(h, h.home, A, "mail-2")
    h.sweep()
    assert len(h.frames) == frames + 1 and _state(h.registry, A) == "wake_inflight", "woken with no turn in between"
    assert h.turn(h.frames[-1]).count("mail-2") == 1
    h.end()
    assert _state(h.registry, A) == "idle"
    assert [row[1:3] for row in _mail(h, h.home)] == [("delivered", 1)] * 2


@pytest.mark.parametrize("ends", ["stop", "failure"])
def test_a_newer_prompt_during_the_request_stays_busy_and_the_successor_wakes(live, fail, monkeypatch, ends) -> None:
    h = live
    _woken(h, fail)
    _lose_the_confirmation(h, monkeypatch)
    _during_the_failed_turns_request(h, fail, monkeypatch, lambda: h.turn("an ordinary prompt"))
    assert _state(h.registry, A) == "busy" and not _slot(h).exists(), "the old idle never ends the newer prompt"
    h.end() if ends == "stop" else fail()
    assert _state(h.registry, A) == "idle"
    _successor_wakes(h)


@pytest.mark.parametrize("times", [1, 2])
def test_a_repeated_failure_during_the_request_keeps_the_completion(live, fail, monkeypatch, times) -> None:
    h = live
    _woken(h, fail)
    _lose_the_confirmation(h, monkeypatch)
    _during_the_failed_turns_request(h, fail, monkeypatch, lambda: [fail() for _ in range(times)])
    assert _state(h.registry, A) == "idle" and not _slot(h).exists()
    _successor_wakes(h)


@pytest.mark.parametrize("kind", ["busy", "idle"])
def test_another_process_never_takes_the_waiting_completion_over(live, fail, monkeypatch, kind) -> None:
    h = live
    held = _woken(h, fail)
    _lose_the_confirmation(h, monkeypatch)
    sent = []

    def step():
        _newer(h, monkeypatch, kind, consumed=False)
        sent.append(json.loads(_slot(h).read_text(encoding="utf-8")))

    _during_the_failed_turns_request(h, fail, monkeypatch, step)
    assert "frame_id" not in sent[0] and json.loads(_slot(h).read_text(encoding="utf-8")) == sent[0]
    assert _row(h) == held


def test_the_newer_prompts_request_is_lost_too_and_the_next_turn_wakes_again(live, fail, monkeypatch) -> None:
    from app.claude_wake import recover_claude_registration_intents

    h = live
    _woken(h, fail)
    _lose_the_confirmation(h, monkeypatch)

    def step():
        with monkeypatch.context() as patch:
            for hook in (h.prompt, h.stop):
                patch.setitem(hook.register_claude_wake.__globals__, "_post_claude_wake_registration", lambda *_a, **_k: False)
            h.turn("an ordinary prompt")

    _during_the_failed_turns_request(h, fail, monkeypatch, step)
    h.end()
    assert _state(h.registry, A) == "wake_inflight" and _slot(h).exists(), "the proof is kept"
    recover_claude_registration_intents(h.registry, h.relay)
    assert _state(h.registry, A) == "busy", "a known limit: busy until the next turn"
    h.turn()
    h.end()
    _successor_wakes(h)


@pytest.mark.parametrize("change", ["extra-key", "bool-generation", "frame"])
def test_a_damaged_waiting_completion_is_replaced_as_before(live, fail, monkeypatch, change) -> None:
    h = live
    held = _woken(h, fail)
    _lose_the_confirmation(h, monkeypatch)

    def step():
        waiting = json.loads(_slot(h).read_text(encoding="utf-8"))
        waiting |= {"extra-key": {"extra": 1}, "bool-generation": {"bound_scope_generation": False},
                    "frame": {"frame_id": "0" * 32}}[change]
        _slot(h).write_text(json.dumps(waiting), encoding="utf-8")
        h.turn("an ordinary prompt")

    _during_the_failed_turns_request(h, fail, monkeypatch, step)
    assert _row(h).frame_id == held.frame_id and _state(h.registry, A) == "wake_inflight"
    assert not any(b"frame_id" in sent[0] and sent[2] == 204 for sent in h.registrations)


def test_an_open_reader_does_not_lose_the_newer_prompts_registration(live, fail, monkeypatch) -> None:
    h = live
    _woken(h, fail)
    _lose_the_confirmation(h, monkeypatch)
    write = h.prompt.register_claude_wake.__globals__["_write_wake_intent"]

    def step():
        def while_read(payload, **options):
            with h.common["_open_atomic_state_file"](_slot(h)):
                return write(payload, **options)

        with monkeypatch.context() as patch:
            patch.setitem(h.prompt.register_claude_wake.__globals__, "_write_wake_intent", while_read)
            h.turn("an ordinary prompt")

    _during_the_failed_turns_request(h, fail, monkeypatch, step)
    assert _state(h.registry, A) == "busy", "the old idle never ends the newer prompt"
    h.end()
    _successor_wakes(h)
