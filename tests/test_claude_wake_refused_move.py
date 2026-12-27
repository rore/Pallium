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
from tests.test_claude_wake_scope_move import A, B, SID, _state, harness  # noqa: F401 - pytest fixture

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
    h.cwd[0] = B
    h.end()
    assert _saved(h)["relay_turn_intent"]["destination_container_ref"] == B
    h.cwd[0] = A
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
def test_without_an_exact_occupant_the_move_stays(stuck, answer) -> None:
    h = stuck
    _post(h, h.home, A, "HOME-mail")
    addresses, mail, before = _addresses(h), _mail(h, h.home), _file(h).read_bytes()
    h.answer = lambda rows: answer(h, rows)
    h.end()
    assert h.moves == [] and _file(h).read_bytes() == before and _state(h.registry, A) != "idle"
    assert "HOME-mail" not in h.turn() and h.moves == [B], "the natural turn replays the move as before"
    assert _file(h).read_bytes() == before and _addresses(h) == addresses and _mail(h, h.home) == mail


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


def test_the_occupied_and_a_third_project_stay_closed(stuck) -> None:
    h = stuck
    _post(h, h.home, A, "HOME-mail")
    _post(h, h.other, B, "OTHER-mail")
    addresses, mail, before = _addresses(h), (_mail(h, h.home), _mail(h, h.other)), _file(h).read_bytes()
    for project in (B, C):
        h.cwd[0] = project
        assert "-mail" not in h.turn()
        h.end()
        h.sweep()
        assert _state(h.registry, project) != "idle"
    assert h.reads == [] and h.frames == [] and _file(h).read_bytes() == before
    assert _addresses(h) == addresses and (_mail(h, h.home), _mail(h, h.other)) == mail


def test_a_committed_move_with_lost_answers_is_completed(harness) -> None:  # noqa: F811
    h = harness
    h.lose, h.cwd[0] = ["after", "after"], B
    h.run_stop()
    h.cwd[0], before = A, _file(h).read_bytes()
    h.run_stop()
    assert _state(h.registry, A) != "idle" and _file(h).read_bytes() == before
    h.natural_prompt()
    assert "relay_turn_intent" not in _saved(h) and _home(h)[0] == A and _home(h)[2] == 2
