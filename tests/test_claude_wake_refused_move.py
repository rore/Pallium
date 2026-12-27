"""A project move the service refuses must not cut the session off once it is back home."""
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
from tests.test_claude_wake_scope_move import A, B, SID, _saved_move, _state, harness  # noqa: F401 - pytest fixture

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
def stuck(harness, monkeypatch):  # noqa: F811
    """Back in A with a saved A -> B that the service refused: this session's other address holds B.

    The hooks use their own relay_request over real routes, and wakes are the real tagged frames.
    """
    h = harness
    h.reads, h.moves, h.frames, h.answer, h.fault, h.reply = [], [], [], None, None, None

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
                h.moves.append(json.loads(req.data)["container_ref"])
                if h.fault is not None:
                    raise h.fault(req)
            got = h.http.request(req.get_method(), path, content=req.data, headers={"Content-Type": "application/json"})
            if got.status_code >= 400:
                raise urllib.error.HTTPError(req.full_url, got.status_code, "refused", got.headers, io.BytesIO(got.content))
            return io.BytesIO(got.content)

        fresh._urlopen = urlopen

        def request(method, path, body, *, real=fresh.relay_request, deadline_for=common["hook_deadline"], **options):
            options.setdefault("deadline", deadline_for())
            if path == "/relay/sessions":
                h.reads.append(body["container_ref"])
            result = real(method, path, body, **options)
            if path == "/relay/sessions":
                return h.answer(result) if h.answer else result
            return h.reply(result) if h.reply and path == "/relay/turn" else result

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
    other = h.http.post("/relay/turn", json={"runtime": "claude-code", "session_ref": SID, "container_ref": B})
    h.other = other.json()["session"]["endpoint_id"]
    _saved_move(h)
    h.moves.clear()
    h.reads.clear()
    return h


def test_stop_back_home_then_two_unattended_messages(stuck) -> None:
    h = stuck
    _post(h, h.home, A, "mail-1")  # already waiting at the recovering Stop
    _post(h, h.other, B, "OTHER-mail")
    addresses, home, other_mail = _addresses(h), _home(h), _mail(h, h.other)
    h.end()
    assert h.reads == [B] and h.moves == [A], "one read of B, one turn for A, no replay of the move"
    assert "relay_turn_intent" not in _saved(h) and _home(h) == home and _addresses(h) == addresses
    assert _state(h.registry, A) == "idle" and _state(h.registry, B) is None
    assert [row[1:] for row in _mail(h, h.home)] == [("pending", 0, "")], "the metadata-only Stop claims nothing"
    for number in (1, 2, 3):
        if number > 1:
            _post(h, h.home, A, f"mail-{number}")
        h.sweep()
        assert len(h.frames) == number and "[pallium-wake:v1:" in h.frames[-1]
        assert _state(h.registry, A) == "wake_inflight"
        output = h.turn(h.frames[-1])
        assert output.count(f"mail-{number}") == 1 and "OTHER-mail" not in output
        assert _state(h.registry, A) == "busy", "this frame's own admission settled its wake"
        h.end()
        assert _state(h.registry, A) == "idle"
    assert len(set(h.frames)) == 3 and [row[1:3] for row in _mail(h, h.home)] == [("delivered", 1)] * 3
    assert _mail(h, h.other) == other_mail
    h.sweep()
    assert len(h.frames) == 3


def test_prompt_back_home_delivers_without_touching_the_other_address(stuck) -> None:
    h = stuck
    _post(h, h.home, A, "HOME-mail")
    _post(h, h.other, B, "OTHER-mail")
    addresses, home, other_mail = _addresses(h), _home(h), _mail(h, h.other)
    h.moves.clear()
    output = h.turn()
    assert h.reads == [B] and h.moves == [A]
    assert output.count("HOME-mail") == 1 and "OTHER-mail" not in output
    assert "relay_turn_intent" not in _saved(h) and _home(h) == home
    assert _addresses(h) == addresses and _mail(h, h.other) == other_mail


@pytest.mark.parametrize("state", ["closed", "unreachable"])
def test_an_inactive_address_still_occupies_the_destination(stuck, state) -> None:
    h = stuck
    with h.relay._store._relay_session_factory.begin() as db:
        db.get(RelaySessionRecord, h.other).state = state
    h.end()
    assert _state(h.registry, A) == "idle" and "relay_turn_intent" not in _saved(h)


@pytest.mark.parametrize("answer", [
    lambda h, rows: None,
    lambda h, rows: [],
    lambda h, rows: rows * 2,
    lambda h, rows: rows[0],
    lambda h, rows: [None],
    lambda h, rows: {"error": "x"},
    lambda h, rows: [{**rows[0], "endpoint_id": None}],
    lambda h, rows: [{**rows[0], "endpoint_id": " "}],
    lambda h, rows: [{**rows[0], "endpoint_id": OTHER_ID + "0"}],
    lambda h, rows: [{**rows[0], "endpoint_id": OTHER_ID + "\n"}],
    lambda h, rows: [{**rows[0], "endpoint_id": h.home}],
    lambda h, rows: [{**rows[0], "container_ref": A}],
    lambda h, rows: [{**rows[0], "session_ref": "x"}],
    lambda h, rows: [{**rows[0], "runtime": "codex"}],
], ids=["failed", "empty", "two", "object", "null-row", "error", "no-id", "blank-id", "long-id", "newline-id",
        "same-address", "container", "session", "runtime"])
def test_without_an_exact_occupant_the_move_stays(stuck, answer, request) -> None:
    h = stuck
    exact = request.node.callspec.id in ("empty", "same-address")
    _post(h, h.home, A, "HOME-mail")
    _post(h, h.other, B, "OTHER-mail")
    addresses, mail, before = _addresses(h), (_mail(h, h.home), _mail(h, h.other)), _file(h).read_bytes()
    h.answer = lambda rows: answer(h, rows)
    h.end()
    # Free or already ours: Stop may finish the move, and the service still refuses it here.
    tried = [B, B] if exact else []
    assert h.moves == tried and _file(h).read_bytes() == before and _state(h.registry, A) != "idle"
    assert "HOME-mail" not in h.turn() and h.moves == [*tried, B], "the natural turn replays the move as before"
    assert _file(h).read_bytes() == before and _addresses(h) == addresses
    assert (_mail(h, h.home), _mail(h, h.other)) == mail


@pytest.mark.parametrize("key,value", [
    ("destination_container_ref", "git:github.com/x/bad\nline"),
    ("destination_container_ref", ""),
    ("destination_container_ref", "  "),
    ("destination_container_ref", B + " "),
    ("destination_container_ref", "/raw/path"),
    ("destination_container_ref", r"C:\raw\path"),
    ("destination_container_ref", r"\\host\share"),
    ("destination_container_ref", "界" * 513),
    ("destination_container_ref", "git:example/\ud800"),
    ("endpoint_id", OTHER_ID),
    ("scope_generation", 7),
    ("source_container_ref", C),
])
def test_a_saved_move_that_is_not_this_exact_address_is_never_read_or_dropped(stuck, key, value) -> None:
    h = stuck
    state = _saved(h)
    state["relay_turn_intent"][key] = value
    _file(h).write_text(json.dumps(state), encoding="utf-8")
    before = _file(h).read_bytes()
    h.end()
    assert h.reads == [] and h.moves == [] and _file(h).read_bytes() == before and _state(h.registry, A) != "idle"


def test_maximum_unicode_destination_is_read_exactly(stuck) -> None:
    h = stuck
    dest = "界" * 512
    assert h.http.post("/relay/turn", json={"runtime": "claude-code", "session_ref": SID, "container_ref": dest}).status_code == 200
    state = _saved(h)
    state["relay_turn_intent"]["destination_container_ref"] = dest
    _file(h).write_text(json.dumps(state), encoding="utf-8")
    h.end()
    assert h.reads == [dest] and h.moves == [A] and _state(h.registry, A) == "idle"


def test_missing_confirmed_generation_is_not_proof_of_generation_zero(stuck) -> None:
    h = stuck
    state = _saved(h)
    assert state.pop("last_confirmed_scope_generation") == 0
    _file(h).write_text(json.dumps(state), encoding="utf-8")
    before = _file(h).read_bytes()
    h.end()
    assert not h.reads and not h.moves and _file(h).read_bytes() == before and _state(h.registry, A) != "idle"


@pytest.mark.parametrize("case", ["no-credentials", "old-listener", "false", "boolean", "error", "unexpected-mail"])
def test_stop_recovery_never_falls_through_to_claiming_pickup(stuck, monkeypatch, case) -> None:
    h = stuck
    _post(h, h.home, A, "waiting")
    before, mail = _file(h).read_bytes(), _mail(h, h.home)
    if case == "no-credentials":
        monkeypatch.delenv("CLAUDE_CODE_MESSAGING_TOKEN")
    elif case == "old-listener":
        h.reply = lambda r: {k: v for k, v in r.items() if k != "claude_wake_binding"}
    elif case == "error":
        h.reply = lambda r: {**r, "error": "refused"}
    elif case == "unexpected-mail":
        h.reply = lambda r: {**r, "deliveries": [{}]}
    else:
        h.reply = lambda r: {**r, "claude_wake_binding": case == "boolean"}
    h.end()
    assert h.moves == ([] if case == "no-credentials" else [A])
    assert _file(h).read_bytes() == before and _state(h.registry, A) != "idle"
    assert _mail(h, h.home) == mail


def _http(code):
    return lambda req: urllib.error.HTTPError(req.full_url, code, "x", {}, io.BytesIO(b"{}"))


@pytest.mark.parametrize("fault", [lambda req: TimeoutError(), _http(503), _http(409)], ids=["timeout", "503", "409"])
def test_an_unclear_home_turn_keeps_the_move(stuck, fault) -> None:
    h = stuck
    before = _file(h).read_bytes()
    h.fault = fault
    h.end()
    assert h.reads == [B] and set(h.moves) == {A}
    assert _file(h).read_bytes() == before and _state(h.registry, A) != "idle"


@pytest.mark.parametrize("change", [
    None, {"endpoint_id": OTHER_ID}, {"scope_generation": 1}, {"scope_generation": True}, {"container_ref": B},
    {"session_ref": "another"}, {"runtime": "codex"},
], ids=["no-session", "address", "generation", "boolean", "container", "session", "runtime"])
def test_a_malformed_or_mismatched_home_answer_keeps_the_move(stuck, change) -> None:
    h = stuck
    before = _file(h).read_bytes()
    h.reply = lambda got: {**got, "session": None if change is None else {**got["session"], **change}}
    h.end()
    assert h.reads == [B] and _file(h).read_bytes() == before and _state(h.registry, A) != "idle"


@pytest.mark.parametrize("change", [
    {"deliveries": None}, {"deliveries": "bad"}, {"deliveries": [None]}, {"deliveries": [{}]},
    {"has_more": 1}, {"remaining_count": True}, {"remaining_count": -1},
    {"has_more": True}, "wrong-endpoint", "no-token", "duplicate",
])
def test_malformed_prompt_result_keeps_the_move_and_does_not_ack(stuck, change) -> None:
    h = stuck
    _post(h, h.home, A, "waiting")
    before = _file(h).read_bytes()

    def reply(r):
        if isinstance(change, dict):
            return {**r, **change}
        delivery, = r["deliveries"]
        if change == "duplicate":
            r["deliveries"].append(dict(delivery))
        elif change == "wrong-endpoint":
            delivery["recipient_endpoint_id"] = h.other
        else:
            delivery.pop("claim_token")
        return r

    h.reply = reply
    assert "waiting" not in h.turn()
    assert h.reads == [B] and h.moves == [A] and _file(h).read_bytes() == before
    assert _mail(h, h.home)[0][1:3] == ("claimed", 1)


@pytest.mark.parametrize("change", ["move", "close"])
def test_home_changing_between_the_read_and_the_turn_keeps_the_move(stuck, change) -> None:
    h = stuck
    before = _file(h).read_bytes()

    def answer(rows):
        with h.relay._store._relay_session_factory.begin() as db:
            home = db.get(RelaySessionRecord, h.home)
            if change == "move":
                home.container_ref = C
            else:
                home.state = "closed"
        return rows

    h.answer = answer
    h.end()
    assert set(h.moves) == {A} and _file(h).read_bytes() == before and _state(h.registry, A) != "idle"


def test_a_failed_save_keeps_the_move(stuck, monkeypatch) -> None:
    h = stuck
    _post(h, h.home, A, "HOME-mail")
    before = _file(h).read_bytes()
    for hook in (h.stop, h.prompt):
        monkeypatch.setitem(hook.relay_turn.__globals__, "_write_session_state_locked", lambda *_: False)
    h.end()
    assert h.moves == [A] and _file(h).read_bytes() == before and _state(h.registry, A) != "idle"
    assert "HOME-mail" not in h.turn() and _file(h).read_bytes() == before


def test_work_in_the_occupied_or_a_third_project_uses_only_the_mailbox(stuck) -> None:
    h = stuck
    _post(h, h.other, B, "OTHER-mail")
    addresses, home, other_mail = _addresses(h), _home(h), _mail(h, h.other)
    for number, project in enumerate((B, C), 1):
        h.cwd[0] = project
        h.end()
        assert _state(h.registry, A) == "idle" and _state(h.registry, project) is None
        _post(h, h.home, A, f"mail-{number}")
        h.sweep()
        assert len(h.frames) == number
        output = h.turn(h.frames[-1])
        assert output.count(f"mail-{number}") == 1 and "OTHER-mail" not in output
    assert h.reads == [B] and "relay_turn_intent" not in _saved(h) and _home(h) == home
    assert _addresses(h) == addresses and _mail(h, h.other) == other_mail


def test_a_committed_move_with_lost_answers_is_completed(harness) -> None:  # noqa: F811
    h = harness
    _saved_move(h)
    h.lose, before = ["after", "after"], _file(h).read_bytes()
    h.run_stop()
    assert _state(h.registry, A) != "idle" and _file(h).read_bytes() == before
    h.run_stop()
    assert "relay_turn_intent" not in _saved(h) and (_home(h)[0], _home(h)[2]) == (B, 1)
    assert _state(h.registry) == "idle"


@pytest.fixture
def fail(stuck, monkeypatch):
    """End the turn on an API error: the real StopFailure hook runs, and Stop does not."""
    from tests.test_claude_code_integration import _load_claude_hook

    hook, common = _load_claude_hook("stop_failure", monkeypatch), stuck.stop.relay_turn.__globals__
    for name in ("register_claude_wake", "start_hook_deadline"):
        monkeypatch.setattr(hook, name, common[name])
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: stuck.cwd[0])
    monkeypatch.setattr(hook, "read_hook_input", lambda: {
        "session_id": SID, "cwd": ".", "error": "rate_limit", "prompt_id": stuck.key})

    def run():
        with pytest.raises(SystemExit) as exited:
            hook.main()
        assert exited.value.code == 0
    return run


def _woken_with_the_move_saved(h, fail):
    """An API error armed idle over the saved move, and a message then reserved a wake."""
    _post(h, h.home, A, "mail-1")
    fail()
    h.sweep()
    assert "relay_turn_intent" in _saved(h) and len(h.frames) == 1 and _state(h.registry, A) == "wake_inflight"
    h.registrations.clear()
    return _row(h)


def _row(h):
    return h.registry._registrations[("claude-code", SID, A)]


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
            common["close_claude_wake"](SID, A)
        else:
            common["register_claude_wake"](SID, A, idle=kind == "idle")


def test_a_wake_is_confirmed_while_the_move_is_saved(stuck, fail) -> None:
    h = stuck
    _post(h, h.other, B, "OTHER-mail")
    addresses, home, other_mail = _addresses(h), _home(h), _mail(h, h.other)
    _woken_with_the_move_saved(h, fail)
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


@pytest.mark.parametrize("same_socket", [False, True], ids=["other-socket", "same-socket"])
@pytest.mark.parametrize("kind,consumed", [
    ("busy", False), ("busy", True), ("idle", False), ("idle", True), ("close", False),
], ids=["busy-waiting", "busy-applied", "idle-waiting", "idle-applied", "close-waiting"])
def test_a_newer_registration_is_not_replaced_by_the_confirmation(
    stuck, fail, monkeypatch, kind, consumed, same_socket,
) -> None:
    h = stuck
    _woken_with_the_move_saved(h, fail)
    _newer(h, monkeypatch, kind, consumed=consumed, **({"socket": _row(h).socket_path} if same_socket else {}))
    h.registrations.clear()
    slot = _slot(h).read_bytes() if _slot(h).exists() else None
    row = h.registry._registrations.get(("claude-code", SID, A))
    assert (slot is None) is consumed
    # The prompt hook ignores a refused registration, so its mail pickup goes on (a separate, known gap).
    assert h.turn(h.frames[-1]).count("mail-1") == 1
    assert [row[1:3] for row in _mail(h, h.home)] == [("delivered", 1)]
    assert h.registrations == [] and h.registry._registrations.get(("claude-code", SID, A)) == row
    assert (_slot(h).read_bytes() if _slot(h).exists() else None) == slot


@pytest.mark.parametrize("change", ["frame", "prompt", "socket", "generation", "endpoint", "source", "malformed", "row"])
def test_only_the_exact_held_wake_is_confirmed(stuck, fail, monkeypatch, change) -> None:
    h = stuck
    held = _woken_with_the_move_saved(h, fail)
    text, state = h.frames[-1], _saved(h)
    if change == "frame":
        text = _wake_frame("0" * 32)["message"]["content"]
    elif change == "prompt":
        monkeypatch.setattr(h.prompt, "source_turn_key", lambda *_: None)
        monkeypatch.setitem(h.common, "source_turn_key", lambda *_: None)
        monkeypatch.setitem(h.prompt.register_claude_wake.__globals__, "source_turn_key", lambda *_: None)
    elif change == "socket":
        monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "another-socket")
    elif change == "row":
        path = Path(h.common["CLAUDE_WAKE_DIR"]) / "capabilities.json"
        path.write_text("{", encoding="utf-8")
    else:
        key, value = {"generation": ("scope_generation", True), "endpoint": ("endpoint_id", OTHER_ID),
                      "source": ("source_container_ref", C), "malformed": ("extra", 1)}[change]
        state["relay_turn_intent"][key] = value
        _file(h).write_text(json.dumps(state), encoding="utf-8")
    h.turn(text)
    now = _row(h)
    assert (now.state, now.frame_id, now.delivery_id) == ("wake_inflight", held.frame_id, held.delivery_id)
    assert not any(b"bound_endpoint_id" in sent[0] and sent[2] == 204 for sent in h.registrations)


@pytest.mark.parametrize("change", ["move", "round-trip", "close"])
def test_an_address_that_changed_after_the_wake_is_refused(stuck, fail, change) -> None:
    h = stuck
    held = _woken_with_the_move_saved(h, fail)
    store = h.relay._store
    with store._relay_session_factory() as db:
        session = db.get(RelaySessionRecord, h.home)
        if change == "close":
            session.state = "closed"
        else:
            session.container_ref = C if change == "move" else A
            generation = db.query(RelayEndpointGenerationRecord).filter_by(endpoint_id=h.home).one_or_none()
            if generation is None:
                db.add(RelayEndpointGenerationRecord(endpoint_id=h.home, generation=1 if change == "move" else 2))
            else:
                generation.generation += 1 if change == "move" else 2
        db.commit()
    h.turn(h.frames[-1])
    assert (_row(h).state, _row(h).frame_id) == ("wake_inflight", held.frame_id)


def test_an_idle_over_a_saved_move_still_carries_no_binding(stuck, fail) -> None:
    h = stuck
    h.registrations.clear()
    fail()
    assert [b"bound_endpoint_id" in sent[0] for sent in h.registrations] == [False]


def test_an_applied_close_keeps_the_held_wake_and_its_own_prompt_only_ends_busy(stuck, fail, monkeypatch) -> None:
    h = stuck
    held = _woken_with_the_move_saved(h, fail)
    _newer(h, monkeypatch, "close", consumed=True)
    assert _row(h) == held and not _slot(h).exists()
    h.turn(h.frames[-1])
    assert _state(h.registry, A) == "busy"


@pytest.mark.parametrize("lost", ["request", "reply"])
def test_a_lost_confirmation_still_ends_idle_and_wakes_again(stuck, fail, monkeypatch, lost) -> None:
    from app.claude_wake import recover_claude_registration_intents

    h = stuck
    _woken_with_the_move_saved(h, fail)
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
def test_a_plain_busy_of_the_same_process_does_not_block_the_confirmation(stuck, fail, monkeypatch, consumed) -> None:
    h = stuck
    held = _woken_with_the_move_saved(h, fail)
    _newer(h, monkeypatch, "busy", consumed=consumed, socket=held.socket_path, token=held.token)
    h.turn(h.frames[-1])
    assert _state(h.registry, A) == "busy" and not _slot(h).exists()


@pytest.mark.parametrize("change", ["binding", "tagged", "malformed"])
def test_a_conflicting_waiting_registration_of_the_same_process_is_kept(stuck, fail, monkeypatch, change) -> None:
    h = stuck
    held = _woken_with_the_move_saved(h, fail)
    _newer(h, monkeypatch, "busy", consumed=False, socket=held.socket_path, token=held.token)
    waiting = json.loads(_slot(h).read_text(encoding="utf-8"))
    waiting |= {"binding": {"bound_endpoint_id": OTHER_ID, "bound_scope_generation": 0},
                "tagged": {"frame_id": "0" * 32}, "malformed": {}}[change]
    _slot(h).write_text("{" if change == "malformed" else json.dumps(waiting), encoding="utf-8")
    slot = _slot(h).read_bytes()
    h.registrations.clear()
    h.turn(h.frames[-1])
    assert h.registrations == [] and _row(h) == held and _slot(h).read_bytes() == slot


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


def test_a_failed_turn_recovers_its_own_lost_confirmation_in_one_request(stuck, fail, monkeypatch) -> None:
    h = stuck
    _woken_with_the_move_saved(h, fail)
    lost = _lose_the_confirmation(h, monkeypatch)
    assert "relay_turn_intent" not in _saved(h)
    fail()
    assert len(h.registrations) == 1 and _state(h.registry, A) == "idle" and not _slot(h).exists()
    row = _row(h)
    h.common["_post_claude_wake_registration"](lost, bound=True)  # the first request arrives late
    assert _row(h) == row
    _post(h, h.home, A, "mail-2")
    h.sweep()
    assert len(h.frames) == 2 and _state(h.registry, A) == "wake_inflight", "woken with no turn in between"
    assert h.turn(h.frames[-1]).count("mail-2") == 1
    h.end()
    assert _state(h.registry, A) == "idle"
    assert [row[1:3] for row in _mail(h, h.home)] == [("delivered", 1)] * 2


def _move(h, destination, source=A) -> dict:
    return {"runtime": "claude-code", "source_container_ref": source, "destination_container_ref": destination,
            "endpoint_id": h.home, "scope_generation": 0}


def test_a_move_saved_after_the_lost_confirmation_blocks_the_idle(stuck, fail, monkeypatch) -> None:
    h = stuck
    _woken_with_the_move_saved(h, fail)
    lost = _lose_the_confirmation(h, monkeypatch)
    waiting = h.common["_waiting_confirmation"]

    def save_then_check(*args):  # after the hook found the confirmation, before it takes the session lock
        found = waiting(*args)
        _file(h).write_text(json.dumps(_saved(h) | {"relay_turn_intent": _move(h, C)}), encoding="utf-8")
        return found

    monkeypatch.setitem(h.common, "_waiting_confirmation", save_then_check)
    fail()
    assert [json.loads(sent[0]) for sent in h.registrations] == [lost] and _state(h.registry, A) == "busy"
    assert _saved(h)["relay_turn_intent"] == _move(h, C)


def test_with_the_move_still_saved_only_the_confirmation_is_sent_again(stuck, fail, monkeypatch) -> None:
    h = stuck
    _woken_with_the_move_saved(h, fail)
    lost = _lose_the_confirmation(h, monkeypatch, turn_fails=True)
    before, moves, addresses = _file(h).read_bytes(), list(h.moves), _addresses(h)
    fail()
    assert [json.loads(sent[0]) for sent in h.registrations] == [lost]
    assert _state(h.registry, A) == "busy" and not _slot(h).exists()
    assert _file(h).read_bytes() == before and h.moves == moves and _addresses(h) == addresses
    assert [row[1:3] for row in _mail(h, h.home)] == [("pending", 0)]
    h.sweep()
    assert len(h.frames) == 1, "a known limit: busy until the next turn"
    h.end()
    h.sweep()
    assert len(h.frames) == 2 and h.turn(h.frames[-1]).count("mail-1") == 1


@pytest.mark.parametrize("case", ["session-locked", "slot-locked", "state-unreadable", "canonical-unreadable",
                                  "generation", "frame", "recipient", "foreign-move"])
def test_nothing_is_sent_when_the_confirmation_cannot_be_checked(stuck, fail, monkeypatch, case) -> None:
    h = stuck
    held = _woken_with_the_move_saved(h, fail)
    _lose_the_confirmation(h, monkeypatch)
    canonical = Path(h.common["CLAUDE_WAKE_DIR"]) / "capabilities.json"
    slot, lock = _slot(h).read_bytes(), None
    if case == "session-locked":
        lock = h.common["_acquire_session_lock"](SID)
    elif case == "slot-locked":
        lock = h.common["_acquire_file_lock"](_slot(h).with_suffix(".lock"), 0.1)
    elif case == "state-unreadable":
        _file(h).write_text("{", encoding="utf-8")
    elif case == "canonical-unreadable":
        canonical.write_text("{", encoding="utf-8")
    elif case == "generation":
        _file(h).write_text(json.dumps(_saved(h) | {"last_confirmed_scope_generation": 1}), encoding="utf-8")
    elif case == "foreign-move":
        _file(h).write_text(json.dumps(_saved(h) | {"relay_turn_intent": _move(h, C, source=B)}), encoding="utf-8")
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


def test_a_newer_turn_that_only_marked_the_wake_busy_is_not_visible(stuck, fail, monkeypatch) -> None:
    h = stuck
    held = _woken_with_the_move_saved(h, fail)
    _lose_the_confirmation(h, monkeypatch)
    assert h.registry.mark_busy(runtime="claude-code", session_ref=SID, container_ref=A) and _row(h) == held
    fail()
    assert _state(h.registry, A) == "idle", "a known limit: that mark leaves no evidence"


@pytest.mark.parametrize("prompt", ["other", "none"])
def test_another_prompts_end_leaves_the_waiting_confirmation(stuck, fail, monkeypatch, prompt) -> None:
    h = stuck
    held = _woken_with_the_move_saved(h, fail)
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
def test_a_newer_busy_survives_the_failed_turns_end(stuck, fail, monkeypatch, when, consumed, own) -> None:
    h = stuck
    held = _woken_with_the_move_saved(h, fail)
    lost = _lose_the_confirmation(h, monkeypatch)
    post = h.common["_post_claude_wake_registration"]
    common, creds = h.common, {"socket": held.socket_path, "token": held.token} if own else {}
    name = "_write_wake_intent" if when == "before-the-write" else "_post_claude_wake_registration"
    real, seen = common[name], []

    def newer():
        if when == "before-the-write":
            post(lost, bound=True)  # a plain busy can follow only once the service took the confirmation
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


def test_when_the_failed_turns_request_is_lost_too_nothing_arms_early(stuck, fail, monkeypatch) -> None:
    from app.claude_wake import recover_claude_registration_intents

    h = stuck
    _woken_with_the_move_saved(h, fail)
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


def test_a_confirmation_applied_just_before_the_failed_turns_check_sends_nothing_more(stuck, fail, monkeypatch) -> None:
    h = stuck
    _woken_with_the_move_saved(h, fail)
    lost = _lose_the_confirmation(h, monkeypatch)
    real, applied = h.common["_write_wake_intent"], []

    def write(*args, **kwargs):
        applied.append(h.common["_post_claude_wake_registration"](lost, bound=True))
        h.registrations.clear()
        return real(*args, **kwargs)

    monkeypatch.setitem(h.common, "_write_wake_intent", write)
    fail()
    assert applied == [True] and h.registrations == [] and _state(h.registry, A) == "busy"


@pytest.mark.parametrize("change", ["empty", "local-path", "padded", "bool-generation", "stub-slot", "extra-key",
                                    "idle-number", "half-binding", "bool-binding", "bad-row"])
def test_malformed_saved_data_confirms_nothing(stuck, fail, monkeypatch, change) -> None:
    h = stuck
    held = _woken_with_the_move_saved(h, fail)
    canonical = Path(h.common["CLAUDE_WAKE_DIR"]) / "capabilities.json"
    if change in ("empty", "local-path", "padded"):
        state = _saved(h)
        state["relay_turn_intent"]["destination_container_ref"] = {
            "empty": "", "local-path": "C:/repo", "padded": " git:x"}[change]
        _file(h).write_text(json.dumps(state), encoding="utf-8")
    elif change in ("bool-generation", "bad-row"):
        raw = json.loads(canonical.read_text(encoding="utf-8"))
        if change == "bad-row":
            raw["registrations"][0]["expires_at"] = None
        else:
            raw["frame_ids"][held.delivery_id]["scope_generation"] = False
        canonical.write_text(json.dumps(raw), encoding="utf-8")
    else:
        _newer(h, monkeypatch, "busy", consumed=False, socket=held.socket_path, token=held.token)
        waiting = json.loads(_slot(h).read_text(encoding="utf-8"))
        waiting = {
            "stub-slot": {"socket_path": held.socket_path, "token": held.token},
            "extra-key": {**waiting, "extra": 1}, "idle-number": {**waiting, "idle": 0},
            "half-binding": {**waiting, "bound_scope_generation": 0},
            "bool-binding": {**waiting, "bound_endpoint_id": h.home, "bound_scope_generation": False},
        }[change]
        _slot(h).write_text(json.dumps(waiting), encoding="utf-8")
    slot = _slot(h).read_bytes() if _slot(h).exists() else None
    h.registrations.clear()
    h.turn(h.frames[-1])
    assert (_row(h).state, _row(h).frame_id) == ("wake_inflight", held.frame_id)
    assert not any(b"bound_endpoint_id" in sent[0] for sent in h.registrations)
    if slot is not None:
        assert h.registrations == [] and _slot(h).read_bytes() == slot


def test_a_waiting_busy_with_the_same_binding_does_not_block_the_confirmation(stuck, fail, monkeypatch) -> None:
    h = stuck
    held = _woken_with_the_move_saved(h, fail)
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

    def post(payload, *, bound):
        if not ran:
            ran.append(dict(payload))
            step()
        return real(payload, bound=bound)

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
def test_a_newer_prompt_during_the_request_stays_busy_and_the_successor_wakes(stuck, fail, monkeypatch, ends) -> None:
    h = stuck
    _woken_with_the_move_saved(h, fail)
    _lose_the_confirmation(h, monkeypatch)
    _during_the_failed_turns_request(h, fail, monkeypatch, lambda: h.turn("an ordinary prompt"))
    assert _state(h.registry, A) == "busy" and not _slot(h).exists(), "the old idle never ends the newer prompt"
    h.end() if ends == "stop" else fail()
    assert _state(h.registry, A) == "idle"
    _successor_wakes(h)


@pytest.mark.parametrize("times", [1, 2])
def test_a_repeated_failure_during_the_request_keeps_the_completion(stuck, fail, monkeypatch, times) -> None:
    h = stuck
    _woken_with_the_move_saved(h, fail)
    _lose_the_confirmation(h, monkeypatch)
    _during_the_failed_turns_request(h, fail, monkeypatch, lambda: [fail() for _ in range(times)])
    assert _state(h.registry, A) == "idle" and not _slot(h).exists()
    _successor_wakes(h)


def test_a_repeated_failure_with_a_move_saved_again_leaves_the_waiting_completion(stuck, fail, monkeypatch) -> None:
    h = stuck
    _woken_with_the_move_saved(h, fail)
    _lose_the_confirmation(h, monkeypatch)
    settled = _file(h).read_bytes()

    def step():
        slot = _slot(h).read_bytes()
        _file(h).write_text(json.dumps(_saved(h) | {"relay_turn_intent": _move(h, C)}), encoding="utf-8")
        fail()
        assert _slot(h).read_bytes() == slot and h.registrations == []
        _file(h).write_bytes(settled)

    _during_the_failed_turns_request(h, fail, monkeypatch, step)
    assert _state(h.registry, A) == "idle"
    _successor_wakes(h)


@pytest.mark.parametrize("kind", ["busy", "idle"])
def test_another_process_never_takes_the_waiting_completion_over(stuck, fail, monkeypatch, kind) -> None:
    h = stuck
    held = _woken_with_the_move_saved(h, fail)
    _lose_the_confirmation(h, monkeypatch)
    sent = []

    def step():
        _newer(h, monkeypatch, kind, consumed=False)
        sent.append(json.loads(_slot(h).read_text(encoding="utf-8")))

    _during_the_failed_turns_request(h, fail, monkeypatch, step)
    assert "frame_id" not in sent[0] and json.loads(_slot(h).read_text(encoding="utf-8")) == sent[0]
    assert _row(h) == held


def test_the_newer_prompts_request_is_lost_too_and_the_next_turn_wakes_again(stuck, fail, monkeypatch) -> None:
    from app.claude_wake import recover_claude_registration_intents

    h = stuck
    _woken_with_the_move_saved(h, fail)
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
def test_a_damaged_waiting_completion_is_replaced_as_before(stuck, fail, monkeypatch, change) -> None:
    h = stuck
    held = _woken_with_the_move_saved(h, fail)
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


def test_an_open_reader_does_not_lose_the_newer_prompts_registration(stuck, fail, monkeypatch) -> None:
    h = stuck
    _woken_with_the_move_saved(h, fail)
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


def test_an_unanswered_turn_in_the_same_project_gives_a_wake_no_new_authority(stuck, fail) -> None:
    h = stuck
    h.turn()  # settles the refused move
    h.fault = lambda req: TimeoutError()
    h.turn("a prompt the service never answered")
    h.fault = None
    assert _saved(h)["relay_turn_intent"] == _move(h, A)
    _post(h, h.home, A, "mail-1")
    fail()
    h.sweep()
    held = _row(h)
    assert held.state == "wake_inflight" and len(h.frames) == 1
    h.registrations.clear()
    assert h.turn(h.frames[-1]).count("mail-1") == 1
    assert "bound_endpoint_id" not in json.loads(h.registrations[0][0])
    assert (_row(h).state, _row(h).frame_id) == ("wake_inflight", held.frame_id), "the older fence stays"


def test_an_unanswered_turn_in_the_same_project_still_allows_the_exact_retry(stuck, fail, monkeypatch) -> None:
    h = stuck
    _woken_with_the_move_saved(h, fail)
    lost = _lose_the_confirmation(h, monkeypatch)
    _file(h).write_text(json.dumps(_saved(h) | {"relay_turn_intent": _move(h, A)}), encoding="utf-8")
    fail()
    assert [json.loads(sent[0]) for sent in h.registrations] == [lost] and _state(h.registry, A) == "busy"
    h.turn()
    h.end()
    _successor_wakes(h)
