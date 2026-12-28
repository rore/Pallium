"""A Claude session whose own mod takes wakes: signalled by file, woken by its own prompt."""

from __future__ import annotations

import hashlib
import hmac
import io
import itertools
import json
import os
import shutil
import subprocess
import threading
import urllib.error
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import core.claude_wake
from app.claude_wake import drain_claude_relay_wakes, recover_claude_relay_wakes
from app.dependencies import recover_expired_relay_wakes
from core.claude_wake import ClaudeWakeRegistry, _Consumer, _Registration, _token_sha256, consumer_id
from storage.sqlite_schema import RelayDeliveryRecord, RelayMessageRecord
from tests.test_claude_wake_scope_move import _KEY, A, B, CRED, SID, harness  # noqa: F401 - shared fixture

FRAME, OTHER = "a" * 32, "b" * 32
KEY, NEWER = "1" * 64, "2" * 64
ROUTE = "/internal/claude-wake/consumer"
REGISTER = "/internal/claude-wake/register"
MOD = Path("integrations/claude-code/mod/hooks/register.js")


def sign(key, *parts):
    return hmac.new(key.encode(), ":".join(parts).encode(), hashlib.sha256).hexdigest()


@pytest.fixture
def h(harness, monkeypatch, capsys, tmp_path):  # noqa: F811
    from tests.test_claude_code_integration import _load_claude_hook

    start = _load_claude_hook("session_start", monkeypatch)
    common = start.relay_turn.__globals__
    source = ["resume"]
    harness.fault = []  # per enrolling registration: None, "before" or "after" (answer lost), or a status
    harness.delayed = []  # a copy of every enrolling registration, to replay late

    class Opener:
        def open(self, request, timeout):
            path = request.full_url.removeprefix(common["PALLIUM_BASE_URL"])
            enrolls = path == REGISTER and "consumer_key" in json.loads(request.data)
            if enrolls:
                harness.delayed.append(request.data)
            fault = harness.fault.pop(0) if enrolls and harness.fault else None
            if fault == "before":
                raise TimeoutError
            if isinstance(fault, int):
                raise urllib.error.HTTPError(path, fault, "x", {}, io.BytesIO(b"{}"))
            response = harness.http.post(path, content=request.data, headers={"Content-Type": "application/json"})
            if fault == "after":
                raise TimeoutError
            if response.status_code >= 400:
                raise urllib.error.HTTPError(path, response.status_code, "x", response.headers, io.BytesIO(b"{}"))
            return io.BytesIO(response.content)

    monkeypatch.setitem(common, "_build_opener", lambda *_: Opener())
    monkeypatch.setattr(start, "relay_request", lambda *a, **k: harness.prompt.relay_request(*a, **k))
    monkeypatch.setattr(start, "resolve_container_ref", lambda *_: harness.cwd[0])
    monkeypatch.setattr(start, "derive_actor_ref", lambda *_: "local")
    monkeypatch.setattr(start, "_fetch_orientation", lambda *_: [])
    monkeypatch.setattr(start, "read_hook_input", lambda: {
        "session_id": SID, "cwd": str(tmp_path), "source": source[0]})

    def session_start(kind="resume", key=KEY, marker=None):
        source[0] = kind
        value = marker if marker is not None else json.dumps({"socket": CRED["socket_path"], "key": key})
        monkeypatch.setenv("PALLIUM_CLAUDE_CONSUMER", value if key else "")
        capsys.readouterr()
        with pytest.raises(SystemExit):
            start.main()
        return capsys.readouterr().out

    def take(frame=FRAME, key=KEY, **changes):
        return harness.http.post(ROUTE, json={
            "op": "take", "consumer_id": consumer_id(key), "frame_id": frame, "mac": sign(key, "take", frame), **changes})

    def taken(frame=FRAME, key=KEY):
        answer = take(frame, key).json()
        if answer["delivery_id"] is not None:
            assert answer["mac"] == sign(key, "taken", frame, answer["delivery_id"])
        return answer["delivery_id"]

    harness.start = start
    harness.session_start, harness.take, harness.taken = session_start, take, taken
    harness.leave = lambda key=KEY: harness.http.post(ROUTE, json={
        "op": "leave", "consumer_id": consumer_id(key), "mac": sign(key, "leave", "")})
    harness.signal = lambda key=KEY: harness.registry._signal_path(consumer_id(key))
    harness.row = lambda: harness.registry._registrations[_KEY(harness)]

    def signalled(action, key=KEY):
        """Did this action touch the signal file?"""
        drain_claude_relay_wakes(harness.registry)  # A send signals by itself, and would take this action's place.
        os.utime(harness.signal(key), (1, 1))
        action()
        drain_claude_relay_wakes(harness.registry)
        return harness.signal(key).stat().st_mtime > 1

    harness.signalled = signalled

    def woken_prompt(frame=FRAME):
        text = f"Pallium Relay wake notice: new messages available. [pallium-wake:v1:{frame}]"
        monkeypatch.setattr(harness.prompt, "read_hook_input", lambda: {
            "session_id": SID, "cwd": ".", "prompt": text, "prompt_id": "prompt-" + frame})
        return harness.natural_prompt()

    harness.woken_prompt, harness.registry_common = woken_prompt, common
    return harness


def test_mail_waiting_before_resume_is_taken_once_and_read_on_the_woken_prompt(h):
    delivery = h.send()
    out = json.loads(h.session_start())["hookSpecificOutput"]
    assert out["watchPaths"] == [str(h.signal())] and "D-payload" not in json.dumps(out)
    assert h.deliveries() == [("pending", 0, A)] and h.acks == [], "resume must not claim or acknowledge"
    assert h.row().state == "busy", "nothing idle ever happened in this process"
    assert h.taken() == delivery and h.row().state == "wake_inflight"
    assert h.woken_prompt().count("D-payload") == 1
    assert h.deliveries() == [("delivered", 1, A)] and h.acks == [(delivery, 200)]
    assert h.row().state == "busy" and h.row().frame_id is None, "the woken prompt settles its own frame"
    assert h.taken(OTHER) is None and h.transport == []


@pytest.mark.parametrize("kind,key,marker", [
    ("resume", None, None), ("fork", KEY, None), ("", KEY, None), ("resume", "x", None),
    ("resume", KEY, "not json"), ("resume", KEY, "[]"),
    ("resume", KEY, json.dumps({"socket": "a-parent-session", "key": KEY})),
])
def test_every_other_start_keeps_claiming_at_session_start(h, kind, key, marker):
    h.send()
    assert h.session_start(kind, key, marker).count("D-payload") == 1
    assert h.deliveries() == [("delivered", 1, A)] and h.registry._consumers == {}


@pytest.mark.parametrize("status", [400, 404])
def test_a_service_without_enrollment_keeps_todays_resume(h, status):
    h.fault[:] = [status]
    h.send()
    out = h.session_start()
    assert out.count("D-payload") == 1 and "watchPaths" not in out and h.registry._consumers == {}


@pytest.mark.parametrize("fault,stored", [
    (["after"], True), (["before"], False), ([409], False), ([500], False), ([503], False),
])
def test_an_unclear_registration_claims_nothing_and_still_watches(h, fault, stored):
    h.fault[:] = fault
    delivery = h.send()
    out = h.session_start()
    assert "D-payload" not in out and str(h.signal()) in json.loads(out)["hookSpecificOutput"]["watchPaths"]
    assert h.deliveries() == [("pending", 0, A)] and h.acks == []
    assert len(h.delayed) == 1, "no second request whose answer could undo the first"
    if stored:
        assert h.taken() == delivery
    else:
        assert h.take().status_code == 409, "a watch alone grants nothing"
        recover_claude_relay_wakes(h.registry, h.relay)
        assert h.taken() == delivery, "the write-ahead intent still completes the enrollment"


def test_a_committed_registration_followed_by_a_refusal_claims_nothing(h, monkeypatch):
    """The answer is lost after commit; the same request sent again is refused."""
    h.fault[:] = ["after"]
    delivery = h.send()
    out = h.session_start()
    late = h.http.post(REGISTER, content=h.delayed[0], headers={"Content-Type": "application/json"})
    assert late.status_code == 409
    assert "D-payload" not in out and h.deliveries() == [("pending", 0, A)] and h.acks == []
    assert h.taken() == delivery


def test_a_refusal_after_an_unavailable_answer_is_not_a_legacy_service(h, monkeypatch):
    common = h.registry_common
    answers = [(503, b'{"detail": "claude_wake_binding_unavailable"}'), (400, b"{}")]

    class Opener:
        def open(self, request, timeout):
            status, body = answers.pop(0)
            raise urllib.error.HTTPError(request.full_url, status, "x", {}, io.BytesIO(body))

    monkeypatch.setitem(common, "_build_opener", lambda *_: Opener())
    payload = {"consumer_key": KEY}
    assert common["_post_claude_wake_registration"](payload) is False and answers == []


@pytest.mark.parametrize("project", [A, B])
@pytest.mark.parametrize("registration", [None, "before", "after"])
@pytest.mark.parametrize("lost", ["before", "after"])
def test_an_unanswered_start_still_enrolls_and_claims_nothing(h, lost, registration, project):
    """A busy service at start-up must not cost the window its wakes for as long as it is open."""
    h.cwd[0] = project
    delivery = h.send()
    h.lose[:] = [lost]
    h.fault[:] = [registration]
    out = json.loads(h.session_start())["hookSpecificOutput"]
    assert h.lose == [] and out["watchPaths"] == [str(h.signal())] and "D-payload" not in json.dumps(out)
    assert h.deliveries() == [("pending", 0, A)] and h.acks == []
    recover_claude_relay_wakes(h.registry, h.relay)
    assert h.taken() == delivery
    assert h.woken_prompt().count("D-payload") == 1
    assert h.acks == [(delivery, 200)] and h.row().frame_id is None and h.transport == []


def test_after_an_unanswered_start_a_lost_stop_answer_does_not_strand_the_next_mail(h):
    """Both happened in one window: opened during a stall, then a slow end of a turn."""
    h.lose[:] = ["after"]
    h.session_start()
    h.natural_prompt()
    h.lose[:] = ["after"]
    h.run_stop()
    assert h.lose == [] and not h.row().idle
    deliveries = []
    assert h.signalled(lambda: deliveries.append(h.send()))
    assert h.taken() == deliveries[0] and h.woken_prompt().count("D-payload") == 1
    assert h.deliveries() == [("delivered", 1, A)] and h.transport == []


@pytest.mark.parametrize("status", [400, 404, 409])
@pytest.mark.parametrize("lost", ["before", "after"])
def test_an_unanswered_start_claims_nothing_whatever_the_registration_answers(h, lost, status):
    h.send()
    h.lose[:] = [lost]
    h.fault[:] = [status]
    assert "D-payload" not in h.session_start()
    assert h.deliveries() == [("pending", 0, A)] and h.acks == [] and h.row().state == "busy"
    assert h.natural_prompt().count("D-payload") == 1


def test_an_unanswered_start_looks_an_unknown_mailbox_up_once(h, monkeypatch):
    common, asked = h.registry_common, []
    monkeypatch.setitem(common, "session_mailbox", lambda *_: None)
    monkeypatch.setattr(h.start, "session_mailbox", lambda *_: None)
    monkeypatch.setitem(common, "relay_request", lambda method, path, *a, **k: asked.append((method, path)))
    h.lose[:] = ["before"]
    h.session_start()
    assert asked == [("GET", "/relay/sessions")] and h.registry._consumers == {}


def test_a_first_start_without_a_known_mailbox_asks_the_service_for_it(h, monkeypatch):
    common = h.registry_common
    known = common["session_mailbox"](SID)
    monkeypatch.setitem(common, "session_mailbox", lambda *_: None)
    asked = []
    monkeypatch.setitem(common, "relay_request", lambda method, path, *a, **k: asked.append(path) or [
        {"container_ref": known[0], "endpoint_id": known[1], "scope_generation": known[2]}])
    enrolled = common["register_claude_consumer"](SID, KEY)
    assert enrolled == (False, str(h.signal())) and asked == ["/relay/sessions"]
    assert list(h.registry._consumers) == [consumer_id(KEY)]


def test_a_delayed_older_registration_cannot_enroll_over_a_newer_one(h):
    h.session_start()
    h.session_start(key=NEWER)
    before = h.row(), dict(h.registry._consumers)
    late = h.http.post(REGISTER, content=h.delayed[0], headers={"Content-Type": "application/json"})
    assert late.status_code == 409 and (h.row(), h.registry._consumers) == before
    assert not h.signal().exists() and list(h.registry._consumers) == [consumer_id(NEWER)]


def test_enrollment_replaces_an_earlier_idle_from_any_project(h):
    h.cwd[0] = B
    h.run_stop()
    assert h.row().idle
    h.cwd[0] = A
    h.session_start()
    assert h.row().bound_scope_generation == 0 and not h.row().idle
    assert h.taken() is None
    delivery = h.send()
    assert h.taken() == delivery


@pytest.mark.parametrize("change,status", [
    ({"token": "wrong"}, 409), ({"socket_path": "another-inbox"}, 409), ({"session_ref": "someone-else"}, 409),
    ({"container_ref": B}, 409), ({"consumer_key": NEWER}, 409), ({"bound_scope_generation": 7}, 409),
    ({"bound_endpoint_id": "relay-session-" + "0" * 32}, 409), ({"consumer_key": "short"}, 400),
    ({"consumer_key": 1}, 400), ({"idle": True}, 400), ({"extra": "x"}, 400),
])
def test_enrollment_needs_the_exact_published_registration(h, change, status):
    h.fault[:] = ["before"]  # Published, never received.
    h.session_start()
    body = {**json.loads(h.delayed[0]), **change}
    before = dict(h.registry._registrations)
    assert h.http.post(REGISTER, json=body).status_code == status
    assert h.registry._registrations == before and h.registry._consumers == {}
    assert not h.signal().exists() and not h.signal(NEWER).exists()


def test_take_and_leave_need_this_enrollments_key(h):
    h.session_start()
    h.send()
    before = h.row(), dict(h.registry._consumers)
    assert h.take(key=NEWER).status_code == 409 and h.leave(NEWER).status_code == 409
    assert h.take(mac=sign(NEWER, "take", FRAME)).status_code == 409
    assert h.take(mac=sign(KEY, "leave", "")).status_code == 409
    assert h.take(mac=sign(KEY, "take", OTHER)).status_code == 409
    assert (h.row(), h.registry._consumers) == before


@pytest.mark.parametrize("body", [
    {}, [], {"op": "drop"}, {"op": ["take"]}, {"op": "take", "consumer_id": "x", "mac": "y"},
    {"op": "take", "consumer_id": "x", "frame_id": "short", "mac": "y"}, {"op": "leave", "consumer_id": 1, "mac": "y"},
    {"op": "enroll", "session_ref": SID, "container_ref": A, **CRED, "key": KEY},
])
def test_malformed_requests_change_nothing(h, body):
    h.session_start()
    before = h.row(), dict(h.registry._consumers)
    assert h.http.post(ROUTE, json=body).status_code in {400, 422}
    assert (h.row(), h.registry._consumers) == before


def test_remote_callers_are_refused(h):
    from fastapi.testclient import TestClient

    assert TestClient(h.http.app, client=("203.0.113.9", 1)).post(ROUTE, json={"op": "leave"}).status_code == 403


@pytest.mark.parametrize("changed", ["socket_path", "token"])
def test_a_replaced_process_or_token_ends_the_older_enrollment(h, monkeypatch, changed):
    h.session_start()
    monkeypatch.setitem(CRED, changed, "replacement")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", CRED["socket_path"])
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", CRED["token"])
    delivery = h.send()
    h.session_start(key=NEWER)
    assert h.take().status_code == 409 and h.leave().status_code == 409
    assert not h.signal().exists() and h.taken(key=NEWER) == delivery


def test_a_late_leave_from_an_older_mod_keeps_the_newer_enrollment(h):
    h.session_start()
    h.session_start(key=NEWER)
    assert h.leave().status_code == 409
    assert list(h.registry._consumers) == [consumer_id(NEWER)] and h.signal(NEWER).exists()


def test_concurrent_takes_reserve_one_frame(h):
    h.session_start()
    h.send()
    gate, results = threading.Barrier(2), []

    def take(frame):
        gate.wait()
        results.append(h.taken(frame))

    threads = [threading.Thread(target=take, args=(frame,)) for frame in (FRAME, OTHER)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert sorted(item is None for item in results) == [False, True]


def test_a_repeated_take_returns_only_its_original_delivery(h):
    h.session_start()
    first = h.send()
    assert h.taken() == first
    generation = h.row().generation
    assert h.taken() == first and h.row().generation == generation
    assert h.taken(OTHER) is None, "an unknown submission is never replaced"
    h.send()
    assert h.natural_prompt().count("D-payload") >= 1  # A typed prompt reads the mail first.
    second = h.send()
    assert h.taken() is None and h.row().delivery_id == first != second, "no grant for later mail"


@pytest.mark.parametrize("spent", [False, True])
def test_a_repeated_take_ignores_older_mail_that_became_due_since(h, spent):
    from storage.sqlite_schema import RelayDeliveryRecord

    def change(delivery, **values):
        with h.relay._store._relay_session_factory() as db:
            row = db.get(RelayDeliveryRecord, delivery)
            [setattr(row, name, value) for name, value in values.items()]
            db.commit()

    h.session_start()
    older = h.send()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    change(older, state="claimed", claim_token="held", claimed_at=now, lease_expires_at=now + timedelta(minutes=5))
    original = h.send()
    assert h.taken() == original, "the answer to this take is lost"
    reserved = h.row()
    change(older, lease_expires_at=now - timedelta(seconds=1))
    if spent:
        change(original, state="delivered", delivered_at=now)
    assert h.taken() == (None if spent else original) and h.row() == reserved, "this take never gets other mail"
    if spent:
        assert h.taken(OTHER) == older, "its mail was read, so it holds back nothing any more"
    else:
        assert h.taken(OTHER) is None and h.row() == reserved, "never a new grant while this frame is reserved"


@pytest.mark.parametrize("when", ["after", "restart", "during"])
def test_a_late_duplicate_of_a_used_take_reserves_nothing_new(h, monkeypatch, when):
    h.session_start()
    h.send()
    later = []

    def use_the_frame():
        assert h.taken() is not None and h.woken_prompt().count("D-payload") == 1
        assert h.row().state == "busy" and h.deliveries() == [("delivered", 1, A)]
        later.append(h.send())

    if when == "during":  # The duplicate was let in first and is overtaken before it reserves.
        real = h.registry.authenticate_consumer

        def overtaken(*args):
            owner = real(*args)
            monkeypatch.setattr(h.registry, "authenticate_consumer", real)
            use_the_frame()
            return owner

        monkeypatch.setattr(h.registry, "authenticate_consumer", overtaken)
    else:
        use_the_frame()
    if when == "restart":
        fresh = ClaudeWakeRegistry(state_dir=h.registry._state_dir)
        h.registry._registrations = fresh._registrations
        h.registry._set_consumers(fresh._consumers)
    assert h.taken() is None and h.row().state == "busy" and h.row().frame_id is None
    assert h.taken(OTHER) == later[0], "a fresh frame still takes it"


def ordered(generation, wake, fill="e"):
    return f"{generation:04x}{wake:08x}8" + fill * 19


UUID_FRAME, ZEROS_FRAME = "f" * 12 + "4" + "a" * 19, "0" * 12 + "4" + "b" * 19  # As earlier mods sent them.


@pytest.mark.parametrize("reopened", [False, True])
@pytest.mark.parametrize("failing", [None, "capabilities.json", "intents"])
def test_an_interrupted_enrollment_that_leaves_cannot_repeat_its_wake(h, monkeypatch, failing, reopened):
    h.session_start()
    delivery, frame = h.send(), ordered(1, 1)
    assert h.taken(frame) == delivery
    with monkeypatch.context() as patch:
        patch.setattr(h.registry, "_create_signal", lambda _name: False)
        h.session_start()
    endpoint = "relay-session-" + "9" * 32
    other = replace(h.row(), session_ref="other", delivery_id="relay-delivery-" + "9" * 32, bound_endpoint_id=endpoint,
                    recipient_endpoint_id=endpoint, frame_endpoint=endpoint, frame_consumer=consumer_id(NEWER))
    h.registry._registrations[core.claude_wake._key_of(other)] = other
    assert h.registry._write_canonical_locked(h.registry._registrations)
    if failing:
        with monkeypatch.context() as patch:
            write = h.registry._atomic_write
            patch.setattr(h.registry, "_atomic_write",
                          lambda path, data: failing not in (path.name, path.parent.name) and write(path, data))
            assert h.leave().status_code != 200
        if reopened:
            reopen(h)
    assert h.leave().status_code == 200, "a failed leave can be repeated"
    assert h.row().frame_consumer is None and repairable(h)
    saved = json.loads(h.registry._canonical.read_text(encoding="utf-8"))
    assert saved["frame_consumers"] == {"relay-delivery-" + "9" * 32: consumer_id(NEWER)}, "another owner stays"
    if reopened:
        reopen(h)
    h.session_start()
    assert h.registry.consumer_enrolled(SID, A, h.row().bound_endpoint_id)
    assert h.taken(frame) is None and h.taken(ordered(1, 2)) is None and h.row().frame_id == frame, "the fence stays"
    assert h.deliveries()[0][:2] == ("pending", 0)


def reopen(h):
    fresh = ClaudeWakeRegistry(state_dir=h.registry._state_dir)
    h.registry._registrations = fresh._registrations
    h.registry._set_consumers(fresh._consumers)


def finish(h, frame):
    """One whole wake through the real hooks."""
    delivery = h.send()
    assert h.taken(frame) == delivery and h.woken_prompt(frame).count(delivery) == 1
    assert h.row().state == "busy" and h.row().frame_id is None


def refused(h, *frames):
    """Not granted, and nothing in memory, on disk or in Relay changes."""
    saved = h.registry._state_dir / "capabilities.json"
    before = h.row(), dict(h.registry._consumers), saved.read_bytes(), h.deliveries()
    for frame in frames:
        assert h.taken(frame) is None, frame
    assert (h.row(), h.registry._consumers, saved.read_bytes(), h.deliveries()) == before


@pytest.mark.parametrize("reopened", [False, True])
def test_a_take_delayed_past_a_whole_later_wake_reserves_nothing(h, reopened):
    h.session_start()
    first, second = ordered(1, 1), ordered(1, 2)
    finish(h, first)
    finish(h, second)
    third = h.send()
    if reopened:
        reopen(h)
    refused(h, first, second, ordered(1, 1, "f"), ordered(1, 2, "f"), ordered(0, 9), ordered(2, 0), UUID_FRAME, ZEROS_FRAME)
    assert h.deliveries()[-1] == ("pending", 0, A)
    assert h.taken(ordered(1, 3)) == third


def test_a_reloaded_copy_outranks_every_wake_of_the_one_before(h):
    h.session_start()
    finish(h, ordered(1, 0xffffffff))
    finish(h, ordered(2, 1))
    delivery = h.send()
    refused(h, ordered(1, 0xffffffff, "f"), ordered(2, 1, "f"))
    assert h.taken(ordered(2, 2)) == delivery


@pytest.mark.parametrize("legacy", [UUID_FRAME, ZEROS_FRAME])
def test_an_earlier_mod_works_as_before_until_the_first_ordered_grant(h, legacy):
    h.session_start()
    finish(h, OTHER)
    finish(h, legacy)
    h.send()
    refused(h, legacy)
    assert h.woken_prompt("c" * 32).count("D-payload") == 1
    finish(h, ordered(1, 1))
    delivery = h.send()
    refused(h, OTHER, legacy, "c" * 32)
    assert h.taken(ordered(1, 2)) == delivery


@pytest.mark.parametrize("held", [UUID_FRAME, ordered(1, 1)])
def test_an_uncertain_wake_keeps_its_fence_against_every_newer_frame(h, held):
    h.session_start()
    delivery = h.send()
    assert h.taken(held) == delivery
    reopen(h)
    reserved = h.row()
    refused(h, ordered(1, 2), OTHER)
    assert h.taken(ordered(2, 1)) is None and h.row() == reserved, "its first contact is saved, the wake stays"
    refused(h, ordered(1, 2), ordered(2, 1), OTHER)
    assert h.taken(held) == delivery and h.row().frame_id == held, "an exact repeat still gets its answer"


@pytest.mark.parametrize("ended", ["read", "expired"])
@pytest.mark.parametrize("reopened", [False, True])
def test_a_wake_no_hook_confirmed_stops_blocking_once_its_mail_is_settled(h, reopened, ended):
    """The woken turn reached no hook of this mailbox, and a tool read the mail instead."""
    h.session_start()
    first = h.send()
    assert h.taken(ordered(1, 1)) == first
    second = h.send()
    refused(h, ordered(1, 2))  # Still unread: that prompt may yet read both.
    mailbox = {"runtime": "claude-code", "session_ref": SID, "container_ref": A,
               "session_namespace": h.common["SESSION_NAMESPACE"]}
    if ended == "read":
        item, = h.http.post("/relay/turn", json={**mailbox, "max_chars": 4000, "max_messages": 1}).json()["deliveries"]
        assert item["delivery_id"] == first
        refused(h, ordered(1, 2))  # Read, but not acknowledged: it may come back.
        assert h.http.post("/relay/deliveries/ack", json={
            "delivery_id": first, "claim_token": item["claim_token"], "container_ref": A}).status_code == 200
    else:
        with h.relay._store._relay_session_factory.begin() as db:
            row = db.get(RelayDeliveryRecord, first)
            db.get(RelayMessageRecord, row.message_id).expires_at = datetime(2020, 1, 1)
    if reopened:
        reopen(h)
    assert h.taken(ordered(1, 2)) == second
    assert h.taken(ordered(1, 2)) == second and h.taken(ordered(1, 1)) is None, "one wake, however often it is asked for"
    assert h.woken_prompt(ordered(1, 2)).count(second) == 1
    assert h.row().state == "busy" and h.row().frame_id is None


def test_a_wake_in_another_window_blocks_even_once_its_mail_is_read(h, monkeypatch):
    h.session_start()
    h.send()
    assert h.taken() is not None
    assert h.natural_prompt().count("D-payload") == 1
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", CRED["socket_path"] + "-second")
    h.session_start(marker=json.dumps({"socket": CRED["socket_path"] + "-second", "key": NEWER}))
    h.send()
    assert h.registry.consumer_enrolled(SID, A, h.row().bound_endpoint_id)
    assert h.taken(OTHER, NEWER) is None and h.row().frame_id == FRAME


@pytest.mark.parametrize("restart", [False, True])
def test_a_newer_enrollment_never_gets_an_older_ones_frame(h, restart):
    h.session_start()
    delivery = h.send()
    assert h.taken() == delivery
    h.session_start(key=NEWER)
    if restart:
        fresh = ClaudeWakeRegistry(state_dir=h.registry._state_dir)
        h.registry._registrations = fresh._registrations
        h.registry._set_consumers(fresh._consumers)
    assert h.taken(key=NEWER) is None and h.taken(OTHER, NEWER) is None
    assert h.row().state == "wake_inflight" and h.row().frame_id == FRAME, "the fence stays"
    assert h.natural_prompt().count("D-payload") == 1, "a typed prompt still reads the mail"


@pytest.mark.parametrize("contacts", [1, 2])
@pytest.mark.parametrize("frame", [FRAME, ordered(1, 1), ordered(2, 1), ordered(2, 0xffffffff, "0")])
def test_a_contact_never_gives_a_newer_enrollment_an_older_ones_frame(h, frame, contacts):
    h.session_start()
    delivery = h.send()
    assert h.taken(frame) == delivery
    h.session_start(key=NEWER)
    for generation in range(3, 3 + contacts):
        assert h.taken(ordered(generation, 1), NEWER) is None
        reopen(h)
    assert h.taken(frame, NEWER) is None
    assert h.row().state == "wake_inflight" and h.row().frame_id == frame


@pytest.mark.parametrize("contacts", [1, 2, 3])
@pytest.mark.parametrize("frame", [FRAME, ordered(1, 1), ordered(2, 0xffffffff, "0"), ordered(2, 0xffffffff, "d")])
def test_an_enrollment_can_repeat_its_own_frame_after_any_number_of_contacts(h, frame, contacts):
    h.session_start()
    delivery = h.send()
    assert h.taken(frame) == delivery
    for generation in range(3, 3 + contacts):
        assert h.taken(ordered(generation, 1)) is None
        reopen(h)
    assert h.taken(frame) == delivery
    assert h.taken(ordered(1, 9)) is None and h.taken(OTHER) is None


@pytest.mark.parametrize("names", [None, "x", {}, {"other": "x"}])
def test_a_reservation_saved_without_its_enrollment_loads_and_repeats_for_nobody(h, names):
    h.session_start()
    delivery = h.send()
    assert h.taken(FRAME) == delivery
    path = h.registry._canonical
    state = json.loads(path.read_text(encoding="utf-8"))
    assert list(state["frame_consumers"]) == [delivery] and state["frame_consumers"][delivery] in state["consumers"]
    del state["frame_consumers"]
    path.write_text(json.dumps(state if names is None else {**state, "frame_consumers": names}), encoding="utf-8")
    reopen(h)
    assert h.taken(FRAME) is None
    assert h.row().state == "wake_inflight" and h.row().frame_id == FRAME


def test_a_repeat_after_the_mailbox_moved_grants_nothing(h):
    h.session_start()
    h.send()
    assert h.taken()
    h.relay.turn(
        runtime="claude-code", session_ref=SID, container_ref=B, max_chars=1, **_profile(h), previous_container_ref=A,
        previous_endpoint_id=h.row().bound_endpoint_id, previous_scope_generation=0)
    assert h.taken() is None


def _profile(h):
    return {"session_namespace": h.common["SESSION_NAMESPACE"]}


def _close(h):
    h.relay.close_session(runtime="claude-code", session_ref=SID, container_ref=A, **_profile(h))


def _around_final_check(h, monkeypatch, *, before=None, after=None):
    """Run one step right before or right after the check that decides a grant."""
    store = h.relay._store
    original, steps, ran = store.relay_pending_candidate, {"before": before, "after": after}, []

    def check(**request):
        final = request.get("scope_generation") is not None
        if final and (step := steps.pop("before", None)):
            ran.append("before")
            step()
        found = original(**request)
        if final and (step := steps.pop("after", None)):
            ran.append("after")
            step()
        return found

    monkeypatch.setattr(store, "relay_pending_candidate", check)
    return ran


@pytest.mark.parametrize("repeated", [False, True])
@pytest.mark.parametrize("when", ["before the request", "before the final check"])
def test_a_closed_session_is_granted_nothing(h, monkeypatch, when, repeated):
    h.session_start()
    delivery = h.send()
    if repeated:
        assert h.taken() == delivery
    row, saved = h.row(), h.registry._canonical.read_bytes()
    ran = []
    if when == "before the request":
        _close(h)
    else:
        ran = _around_final_check(h, monkeypatch, before=lambda: _close(h))
    assert h.taken() is None
    assert ran == ([] if when == "before the request" else ["before"])
    assert h.row() == row and h.registry._canonical.read_bytes() == saved
    if not repeated:  # Opened again, the same session gets the mail that waited.
        assert h.http.post("/relay/turn", json={"runtime": "claude-code", "session_ref": SID, "container_ref": A,
                                                "max_chars": 1, **_profile(h)}).status_code == 200
        assert h.taken() == delivery


@pytest.mark.parametrize("repeated", [False, True])
@pytest.mark.parametrize("when", ["before the save", "before the signature"])
def test_a_close_after_the_final_check_lets_that_grant_finish(h, monkeypatch, when, repeated):
    from app import claude_wake

    h.session_start()
    delivery = h.send()
    if repeated:
        assert h.taken() == delivery
    if when == "before the save":
        _around_final_check(h, monkeypatch, after=lambda: _close(h))
    else:
        original = claude_wake.consumer_mac
        monkeypatch.setattr(claude_wake, "consumer_mac", lambda *parts: _close(h) or original(*parts))
    assert h.taken() == delivery
    assert ClaudeWakeRegistry(state_dir=h.registry._state_dir)._registrations[_KEY(h)].delivery_id == delivery
    assert h.taken() is None and h.row().state == "wake_inflight", "the next request sees the close"


@pytest.mark.parametrize("closed", [False, True])
def test_a_session_without_the_mod_is_not_woken_once_closed(h, monkeypatch, closed):
    h.run_stop()
    assert h.row().state == "idle"
    ran = _around_final_check(h, monkeypatch, before=(lambda: _close(h)) if closed else None)
    h.send()
    drain_claude_relay_wakes(h.registry)
    assert ran == (["before"] if closed else [])
    assert len(h.transport) == (0 if closed else 1)


def test_a_grant_that_cannot_be_saved_is_not_given(h, monkeypatch):
    h.session_start()
    delivery = h.send()
    with monkeypatch.context() as failing:
        failing.setattr(h.registry, "_write_canonical_locked", lambda *_: False)
        assert h.taken() is None
    for registry in (h.registry, ClaudeWakeRegistry(state_dir=h.registry._state_dir)):
        assert registry._registrations[_KEY(h)].state == "busy" and registry._registrations[_KEY(h)].frame_id is None
    assert h.taken() == delivery


@pytest.mark.parametrize("field", ["delivery_id", "recipient_endpoint_id"])
def test_the_final_check_must_name_the_same_mail_and_endpoint(h, monkeypatch, field):
    h.session_start()
    h.send()
    store = h.relay._store
    original = store.relay_pending_candidate
    monkeypatch.setattr(store, "relay_pending_candidate", lambda **request: {
        **original(**request), **({field: "other"} if request.get("scope_generation") is not None else {})})
    assert h.taken() is None and h.row().state == "busy"


def test_the_final_check_is_one_read_and_other_reads_still_see_closed_sessions(h):
    from sqlalchemy import event

    delivery = h.send()
    scope = {"runtime": "claude-code", "session_ref": SID, "container_ref": A, "delivery_id": delivery}
    reads = []
    with h.relay._store._relay_session_factory() as db:
        engine = db.get_bind()

    def count(_connection, _cursor, statement, *_):
        if statement.lstrip().upper().startswith("SELECT"):
            reads.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    try:
        found = h.relay.pending_candidate(**scope, scope_generation=0)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert found["delivery_id"] == delivery and len(reads) == 1
    assert h.relay.pending_candidate(**scope, scope_generation=1) is None
    assert h.relay.pending_candidate(**scope) == found
    _close(h)
    assert h.relay.pending_candidate(**scope, scope_generation=0) is None
    assert h.relay.pending_candidate(**scope) == found


def test_mail_read_by_another_turn_first_leaves_nothing_to_take(h):
    h.session_start()
    h.send()
    assert h.natural_prompt().count("D-payload") == 1
    assert h.taken() is None and h.row().state == "busy"


def test_sends_and_the_shared_sweep_signal_without_a_peer_frame(h):
    h.session_start()
    signals = []
    h.registry.set_reconcile_signal(lambda: signals.append(1))
    assert h.signalled(h.send), "a busy enrolled session is signalled, not refused"
    assert signals == [], "a direct signal must not start the scan of every session"
    h.send()
    drain_claude_relay_wakes(h.registry)
    touches, touch = [], h.registry._touch_signal
    h.registry._touch_signal = lambda row: touches.append(row.session_ref) or touch(row)
    for expected in (1, 2):  # A lost hint is repeated once per pass, however much is due.
        recover_expired_relay_wakes(h.relay, h.registry)
        drain_claude_relay_wakes(h.registry)
        assert len(touches) == expected
    assert h.transport == [] and h.deliveries() == [("pending", 0, A)] * 2


def test_the_sweep_signals_for_later_mail_when_the_first_is_gone_by_the_recheck(h):
    h.session_start()
    first, second = h.send(), h.send()
    drain_claude_relay_wakes(h.registry)
    candidates, rechecked = h.relay.wake_candidates, []

    def changed(*, delivery_id=None, **options):
        rechecked.append(delivery_id)
        return [] if delivery_id == first else candidates(delivery_id=delivery_id, **options)

    h.relay.wake_candidates = changed
    assert h.signalled(lambda: recover_expired_relay_wakes(h.relay, h.registry))
    assert rechecked == [None, first, second]


def test_mail_swept_before_an_enrollment_does_not_hold_back_the_signal_after_it(h, monkeypatch):
    h.session_start()
    h.send(), h.send()
    drain_claude_relay_wakes(h.registry)
    answers, enrolled = [False], h.registry.consumer_enrolled
    monkeypatch.setattr(h.registry, "consumer_enrolled", lambda *a: answers.pop() if answers else enrolled(*a))
    dispatched = []
    monkeypatch.setattr("app.dependencies.dispatch_relay_wake", lambda result, *_, **__: dispatched.append(result))
    recover_expired_relay_wakes(h.relay, h.registry)
    assert len(dispatched) == 2


class Consumers(dict):
    """Counts walks over every enrollment."""
    walks = 0

    def __iter__(self):
        self.walks += 1
        return super().__iter__()

    def items(self):
        self.walks += 1
        return super().items()

    def values(self):
        self.walks += 1
        return super().values()


def test_one_addressed_send_reads_and_touches_nothing_for_other_sessions(h, monkeypatch):
    h.session_start()
    others = Consumers(h.registry._consumers)
    for n in range(100):
        session, socket, token, key = f"other-{n}", f"pipe-{n}", f"token-{n}", f"{n:064x}"
        h.registry._registrations[("claude-code", session, A)] = _Registration(
            runtime="claude-code", container_ref=A, idle=True, state="idle",
            session_ref=session, socket_path=socket, token=token)
        others[consumer_id(key)] = _Consumer(session, socket, _token_sha256(token), key)
    h.registry._set_consumers(others)
    others.walks, hashes = 0, []
    monkeypatch.setattr("core.claude_wake._token_sha256", lambda token: hashes.append(1) or _token_sha256(token))
    assert h.registry.recovery_candidates() == []
    assert others.walks == 0 and len(hashes) <= 101, "one lookup per registration, not one walk"
    hashes.clear()
    touches, reads = [], []
    touch, read = h.registry._touch_signal, h.relay.pending_candidate
    monkeypatch.setattr(h.registry, "_touch_signal", lambda row: touches.append(row.session_ref) or touch(row))
    monkeypatch.setattr(type(h.relay), "pending_candidate",
                        lambda self, **scope: reads.append(scope["session_ref"]) or read(**scope))
    monkeypatch.setattr(h.registry, "recover_intents", lambda **_: pytest.fail("scanned intents"))
    h.registry.set_reconcile_signal(lambda: recover_claude_relay_wakes(h.registry, h.relay))
    h.send()
    drain_claude_relay_wakes(h.registry)
    assert touches == [SID] and set(reads) <= {SID}
    assert others.walks == 0 and len(hashes) <= 5, "a send looks up its own session only"


def test_recovery_of_registrations_reads_no_mail_for_enrolled_idle_sessions(h):
    h.session_start()
    h.run_stop()
    assert h.row().idle and h.registry.recovery_candidates() == []


def repairable(h):
    """The mailbox repair tool can read the saved state."""
    from app.tools.relay_endpoint_repair import _claude_store

    return _claude_store(h.registry._canonical)[1] is not None


@pytest.mark.parametrize("reopened", [False, True])
def test_leave_returns_to_the_peer_path_and_keeps_an_outstanding_frame(h, reopened):
    h.session_start()
    h.send()
    assert h.taken()
    assert h.leave().status_code == 200
    assert not h.signal().parent.exists() and h.row().frame_id == FRAME
    assert h.take(OTHER).status_code == 409 and h.registry._consumers == {}
    assert repairable(h) and "frame_consumers" not in json.loads(h.registry._canonical.read_text(encoding="utf-8"))
    if reopened:
        reopen(h)
    h.session_start()
    assert h.registry.consumer_enrolled(SID, A, h.row().bound_endpoint_id)
    assert h.taken() is None and h.taken(OTHER) is None and h.row().frame_id == FRAME, "the fence stays"


@pytest.mark.parametrize("reopened", [False, True])
@pytest.mark.parametrize("cause", ["no signal file", "another enrollment"])
def test_an_enrollment_that_was_only_interrupted_can_still_repeat_its_wake(h, monkeypatch, cause, reopened):
    h.session_start()
    delivery, frame = h.send(), ordered(1, 1)
    assert h.taken(frame) == delivery
    if cause == "no signal file":
        with monkeypatch.context() as patch:
            patch.setattr(h.registry, "_create_signal", lambda _name: False)
            h.session_start()
        assert h.registry._consumers == {} and repairable(h)
    else:
        h.session_start(key=NEWER)
        assert h.taken(frame, NEWER) is None and h.taken(ordered(1, 2), NEWER) is None
    assert consumer_id(KEY) not in h.registry._consumers
    if reopened:
        reopen(h)
    h.session_start()
    assert h.taken(ordered(1, 2)) is None and h.taken(frame) == delivery, "the same wake, never other mail"
    assert h.row().frame_id == frame and h.woken_prompt(frame).count(delivery) == 1


@pytest.mark.parametrize("reopened", [False, True])
def test_a_leave_ends_a_registration_the_service_never_saw(h, reopened):
    h.fault[:] = ["before"]
    h.session_start()
    intent = h.registry._intent_path(*_KEY(h))
    saved = json.loads(intent.read_bytes())
    assert saved["consumer_key"] == KEY and h.registry._consumers == {}
    assert h.leave(NEWER).status_code == 409
    assert h.http.post(ROUTE, json={"op": "leave", "consumer_id": consumer_id(KEY), "mac": "0" * 64}).status_code == 409
    assert json.loads(intent.read_bytes()) == saved, "a wrong key or signature changes nothing"
    assert h.leave().status_code == 200
    assert json.loads(intent.read_bytes()) == {**saved, "consumer_key": None}
    h.http.post(REGISTER, content=h.delayed[0], headers={"Content-Type": "application/json"})
    registry = ClaudeWakeRegistry(state_dir=h.registry._state_dir) if reopened else h.registry
    recover_claude_relay_wakes(registry, h.relay)
    assert registry._consumers == {} and registry._registrations[_KEY(h)].state == "busy" and not h.signal().exists()
    assert h.leave().status_code == 409


def test_a_late_leave_keeps_a_newer_registration_that_still_waits(h):
    h.fault[:] = ["before", "before"]
    h.session_start()
    h.session_start(key=NEWER)
    assert h.leave().status_code == 409
    recover_claude_relay_wakes(h.registry, h.relay)
    assert list(h.registry._consumers) == [consumer_id(NEWER)]


def _applied_but_still_saved(h, monkeypatch, step):
    """Enroll, but fail the step that follows, so the enrollment is live and its request stays saved."""
    with monkeypatch.context() as failing:
        if step == "unlink":
            failing.setattr(h.registry, "_delete_intent_locked", lambda *_, **__: False)
        else:
            register = h.registry.register
            failing.setattr(h.registry, "register", lambda **k: register(**{**k, "complete_registration": lambda **_: False}))
        h.session_start()
    intent = h.registry._intent_path(*_KEY(h))
    assert list(h.registry._consumers) == [consumer_id(KEY)] and json.loads(intent.read_bytes())["consumer_key"] == KEY
    return intent


@pytest.mark.parametrize("reopened", ["never", "before the leave", "after the leave"])
@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("step", ["completion", "unlink"])
def test_a_leave_also_ends_the_saved_copy_of_a_live_enrollment(h, monkeypatch, step, held, reopened):
    intent = _applied_but_still_saved(h, monkeypatch, step)
    saved = json.loads(intent.read_bytes())
    if held:
        h.send()
        assert h.taken()
    frame = h.row().frame_id
    registry = h.registry
    if reopened == "before the leave":
        registry = ClaudeWakeRegistry(state_dir=h.registry._state_dir)
    assert registry.leave_consumer(consumer_id(KEY), sign(KEY, "leave", ""))
    assert registry._consumers == {} and json.loads(intent.read_bytes()) == {**saved, "consumer_key": None}
    if reopened == "after the leave":
        registry = ClaudeWakeRegistry(state_dir=h.registry._state_dir)
    for _ in range(2):
        recover_claude_relay_wakes(registry, h.relay)
    row = registry._registrations[_KEY(h)]
    assert registry._consumers == {} and not h.signal().exists()
    assert not row.idle and row.frame_id == frame and row.state == ("wake_inflight" if held else "busy")


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("fault", ["lock", "write", "unreadable"])
def test_a_leave_that_cannot_finish_changes_nothing_and_can_be_repeated(h, monkeypatch, live, fault):
    from contextlib import nullcontext

    if live:
        intent = _applied_but_still_saved(h, monkeypatch, "unlink")
    else:
        h.fault[:] = ["before"]
        h.session_start()
        intent = h.registry._intent_path(*_KEY(h))
    before = intent.read_bytes(), dict(h.registry._consumers), h.registry._canonical.read_bytes() if live else None
    with monkeypatch.context() as failing:
        if fault == "lock":
            failing.setattr(h.registry, "_scoped_intent_lock", lambda *_: nullcontext(False))
        elif fault == "write":
            write = h.registry._atomic_write
            failing.setattr(h.registry, "_atomic_write", lambda path, data: path != intent and write(path, data))
        else:
            failing.setattr(h.registry, "_read_intent_locked", lambda *_: None)
        assert h.leave().status_code == 409
    assert (intent.read_bytes(), h.registry._consumers, h.registry._canonical.read_bytes() if live else None) == before
    assert h.leave().status_code == 200
    recover_claude_relay_wakes(h.registry, h.relay)
    assert h.registry._consumers == {}


def test_a_leave_locks_and_changes_only_its_own_saved_request(h, monkeypatch):
    h.fault[:] = ["before"]
    h.session_start()
    own = h.registry._intent_path(*_KEY(h))
    for n in range(20):
        other = h.registry._intent_path("claude-code", f"other-{n}", *_KEY(h)[2:])
        other.write_text(json.dumps({**json.loads(own.read_bytes()), "session_ref": f"other-{n}", "consumer_key": f"{n:064x}"}))
    kept = {path: path.read_bytes() for path in own.parent.glob("*.json") if path != own}
    locked, lock = [], h.registry._scoped_intent_lock
    monkeypatch.setattr(h.registry, "_scoped_intent_lock", lambda *scope: locked.append(scope) or lock(*scope))
    assert h.leave(NEWER).status_code == 409 and locked == []
    assert h.leave().status_code == 200 and locked == [_KEY(h)]
    h.session_start()
    locked.clear()
    assert h.leave().status_code == 200 and locked == [_KEY(h)]
    assert {path: path.read_bytes() for path in kept} == kept


def test_repeated_enroll_and_leave_return_to_the_baseline(h):
    h.session_start()
    h.leave()
    size = len(h.registry._canonical.read_bytes())
    for n in range(5):
        h.session_start(key=f"{n:064x}")
        assert h.leave(f"{n:064x}").status_code == 200
    assert abs(len(h.registry._canonical.read_bytes()) - size) <= 2  # The generation counter.
    assert h.registry._consumers == {} and list((h.registry._state_dir / "signals").iterdir()) == []


def test_enrollment_and_fence_survive_a_restart_and_the_signal_holds_no_data(h):
    h.session_start()
    h.send()
    assert h.taken()
    assert h.signal().read_bytes() == b"pallium wake signal\n"
    again = ClaudeWakeRegistry(state_dir=h.registry._state_dir)
    assert again.consumer_enrolled(SID, A, h.row().bound_endpoint_id) and again._registrations[_KEY(h)].frame_id == FRAME


@pytest.mark.parametrize("damage", [
    lambda c: [], lambda c: {"x": next(iter(c.values()))}, lambda c: {k: {**v, "extra": "1"} for k, v in c.items()},
    lambda c: {k: {**v, "key": NEWER} for k, v in c.items()}, lambda c: {k: {**v, "token_sha256": "0"} for k, v in c.items()},
    lambda c: {k: {**v, "session_ref": 1} for k, v in c.items()}, lambda c: {k: {**v, "frame_id": "x"} for k, v in c.items()},
])
def test_an_invalid_persisted_enrollment_fails_closed_and_deletes_nothing(h, damage):
    h.session_start()
    raw = json.loads(h.registry._canonical.read_text())
    raw["consumers"] = damage(raw["consumers"])
    h.registry._canonical.write_text(json.dumps(raw))
    after = ClaudeWakeRegistry(state_dir=h.registry._state_dir)
    assert after._rehydration_refused and after._registrations == {} and h.signal().exists()


def test_an_older_reader_keeps_the_fence_and_drops_only_the_enrollment(h):
    """Older code ignores unknown top-level keys, then rewrites the file without them."""
    h.session_start()
    h.send()
    assert h.taken()
    raw = json.loads(h.registry._canonical.read_text())
    assert set(raw) == {"version", "registrations", "frame_ids", "frame_consumers", "consumers"}
    raw.pop("consumers"), raw.pop("frame_consumers")
    h.registry._canonical.write_text(json.dumps(raw))
    after = ClaudeWakeRegistry(state_dir=h.registry._state_dir)
    assert not after.consumer_enrolled(SID, A, h.row().bound_endpoint_id) and not h.signal().exists()
    assert after._registrations[_KEY(h)].state == "wake_inflight" and after._registrations[_KEY(h)].frame_id == FRAME


def test_startup_cleanup_removes_only_the_services_own_files(h, tmp_path):
    h.session_start()
    signals = h.registry._state_dir / "signals"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "wake").write_bytes(b"pallium wake signal\n")

    def folder(name, content=b"pallium wake signal\n", extra=None):
        (signals / name).mkdir()
        (signals / name / "wake").write_bytes(content)
        if extra:
            (signals / name / extra).write_text("keep")
        return signals / name

    stale = folder("a" * 64)
    kept = [folder("notes"), folder("b" * 64, b"someone else's file"), folder("c" * 64, extra="notes.txt")]
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(outside), str(signals / ("d" * 64)))
    else:
        (signals / ("d" * 64)).symlink_to(outside, target_is_directory=True)
    ClaudeWakeRegistry(state_dir=h.registry._state_dir)
    assert not stale.exists() and h.signal().exists()
    assert all((path / "wake").exists() for path in kept) and (outside / "wake").exists()


def test_a_failed_enrollment_write_leaves_no_signal(h, monkeypatch):
    monkeypatch.setattr(h.registry, "_atomic_write", lambda *_: False)
    h.session_start()
    assert len(h.delayed) == 1 and h.registry._consumers == {} and not h.signal().parent.exists()


@pytest.mark.parametrize("partial", [False, True])
def test_a_failed_signal_stays_busy_and_recovers_from_its_intent(h, monkeypatch, partial):
    h.session_start(key=NEWER)  # An enrollment this restart replaces.
    h.run_stop()
    write = Path.write_bytes

    def fail(path, data):
        if path.name != "wake":
            return write(path, data)
        if partial:
            write(path, data[:5])
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_bytes", fail)
    delivery = h.send()
    out = h.session_start()
    assert "D-payload" not in out and h.deliveries() == [("pending", 0, A)] and h.acks == []
    drain_claude_relay_wakes(h.registry)
    intent = h.registry._intent_path(*_KEY(h))
    assert h.row().state == "busy" and h.registry._consumers == {} and h.transport == []
    assert intent.exists() and not h.signal().parent.exists() and not h.signal(NEWER).exists()
    durable = h.registry._canonical.read_bytes()
    recover_claude_relay_wakes(h.registry, h.relay)
    assert intent.exists() and h.registry._canonical.read_bytes() == durable, "a repeat failure rewrites nothing"
    monkeypatch.setattr(Path, "write_bytes", write)
    recover_claude_relay_wakes(h.registry, h.relay)
    assert not intent.exists() and h.signal().exists() and h.taken() == delivery and h.transport == []


def test_a_signal_folder_that_is_not_ours_is_never_reused(h):
    parent = h.registry._signal_path(consumer_id(KEY)).parent
    parent.mkdir(parents=True)
    (parent / "notes.txt").write_text("keep")
    h.session_start()
    assert h.registry._consumers == {} and h.row().state == "busy" and [p.name for p in parent.iterdir()] == ["notes.txt"]
    (parent / "notes.txt").unlink()  # An empty leftover is reused.
    recover_claude_relay_wakes(h.registry, h.relay)
    assert list(h.registry._consumers) == [consumer_id(KEY)] and h.signal().exists()


def test_a_state_file_that_cannot_be_locked_still_enrolls_the_known_mailbox(h, monkeypatch):
    delivery = h.send()
    monkeypatch.setitem(h.registry_common, "_acquire_session_lock", lambda *_: None)
    out = h.session_start()
    assert "D-payload" not in out and "watchPaths" in out and h.acks == []
    assert h.taken() == delivery


def test_take_works_while_the_session_works_in_another_project(h):
    h.session_start()
    h.cwd[0] = B
    h.run_stop()
    delivery = h.send()
    assert h.taken() == delivery and h.row().state == "wake_inflight"


# --- the shipped mod, with stubbed host calls -----------------------------

class Mod:
    """Drives register.js under node: one step in, everything it did out."""

    def __init__(self, start=True, source=MOD):
        node = shutil.which("node")
        if node is None:
            pytest.skip("node is not installed")
        self.process = subprocess.Popen(
            [node, "tests/claude_wake_mod.mjs", str(source)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, encoding="utf-8")
        self.env, self.starts = {}, 0
        self.step(env={"CLAUDE_CODE_MESSAGING_SOCKET": CRED["socket_path"], "CLAUDE_CODE_MESSAGING_TOKEN": CRED["token"],
                       "USERPROFILE": "C:/home", "HOME": "C:/home"},
                  state={"session": SID, "binding": json.dumps({"port": 4321})})
        if start:
            self.step(event="session.start", input={"isInteractive": True})

    def write(self, value):
        self.process.stdin.write(json.dumps(value) + "\n")
        self.process.stdin.flush()

    def step(self, start_output=None, **step):
        self.write(step)
        seen = []
        while True:
            item = json.loads(self.process.stdout.readline())
            if "marker" in item:
                self.marker = item["marker"]
                self.starts += 1
                self.write(start_output(item["marker"]) if callable(start_output) else start_output or {})
            elif "idle" in item:
                self.env = item["env"]
                return seen
            else:
                seen.append(item)

    def resume(self, output, source="resume", session=SID):
        return self.step(output, event="classic.SessionStart", input={"source": source, "session_id": session},
                         state={"session": session})

    def changed(self, path, session=SID):
        return self.step(event="classic.FileChanged", input={"file_path": str(path), "session_id": session})

    def answer(self, status=200, body=None):
        return self.step(answer=None if status is None else {
            "ok": status == 200, "status": status, "text": body if isinstance(body, str) else json.dumps(body)})

    @staticmethod
    def requests(seen):
        return [json.loads(item["init"]["body"]) for item in seen if "fetch" in item]

    @staticmethod
    def prompts(seen):
        return [item["submit"]["text"] for item in seen if "submit" in item]


@pytest.fixture
def mod():
    running = Mod()
    yield running
    running.process.stdin.close()
    running.process.wait(timeout=10)
    running.process.stdout.close()


def watching(marker):
    key = json.loads(marker)["key"]
    return {"watchPaths": ["/unrelated/file", f"C:\\wake\\signals\\{consumer_id(key)}\\wake"]}


def enrolled(mod):
    """Resume, and return (key, path, first take request)."""
    seen = mod.resume(watching)
    key = json.loads(mod.marker)["key"]
    [request] = mod.requests(seen)
    return key, f"C:/wake/signals/{consumer_id(key)}/wake", request


DELIVERY = "relay-delivery-" + "d" * 32


def grant(key, request, delivery=DELIVERY, **changes):
    return {"delivery_id": delivery, "mac": sign(key, "taken", request["frame_id"], delivery), **changes}


def test_mod_and_service_agree_and_no_credential_leaves_the_mod(h, mod):
    """The real mod, the real hook's enrollment and the real service, end to end."""
    delivery = h.send()
    seen = mod.resume(lambda marker: json.loads(h.session_start(marker=marker))["hookSpecificOutput"])
    [request] = mod.requests(seen)
    [sent] = [item for item in seen if "fetch" in item]
    assert sent["fetch"] == "http://127.0.0.1:4321/internal/claude-wake/consumer"
    assert sent["init"]["redirect"] == "manual"
    assert CRED["token"] not in json.dumps(seen) and json.loads(mod.marker)["key"] not in json.dumps(seen)
    response = h.http.post(ROUTE, json=request)
    [text] = mod.prompts(mod.answer(response.status_code, response.text))
    assert h.row().delivery_id == delivery and h.row().frame_id == request["frame_id"]
    assert text.endswith(f"[pallium-wake:v1:{request['frame_id']}]")
    assert h.woken_prompt(request["frame_id"]).count("D-payload") == 1
    assert h.deliveries() == [("delivered", 1, A)]
    [bye] = mod.requests(mod.step(event="session.end", input={"reason": "unload"}))
    assert h.http.post(ROUTE, json=bye).status_code == 200 and h.registry._consumers == {}


@pytest.fixture
def live(h, mod, monkeypatch, capsys):
    """The real mod, hooks and service: an enrolled session whose ordinary turn was confirmed."""
    output = mod.resume(lambda marker: json.loads(h.session_start(marker=marker))["hookSpecificOutput"])
    key = json.loads(mod.marker)["key"]
    marker = mod.env["PALLIUM_CLAUDE_CONSUMER"]  # What the host gives every later hook.
    assert json.loads(marker)["session"] == SID and marker != mod.marker
    monkeypatch.setenv("PALLIUM_CLAUDE_CONSUMER", marker)

    def service(seen):
        [request] = mod.requests(seen)
        response = h.http.post(ROUTE, json=request)
        return mod.prompts(mod.answer(response.status_code, response.text))

    def turn(text, prompt_id):
        """One whole host turn up to its Stop, returning what the model was given."""
        body = {"session_id": SID, "cwd": ".", "transcript_path": "", "prompt_id": prompt_id}
        monkeypatch.setattr(h.prompt, "read_hook_input", lambda: {**body, "prompt": text})
        monkeypatch.setattr(h.stop, "read_hook_input", lambda: body)
        return h.natural_prompt()

    def wake():
        """The service's signal reaches the mod, which submits the prompt itself."""
        assert h.signalled(lambda: recover_expired_relay_wakes(h.relay, h.registry), key)
        [text] = service(mod.changed(h.signal(key)))
        return turn(text, str(uuid.UUID(text[-33:-1])))

    assert service(output) == []
    turn("an ordinary typed prompt", str(uuid.UUID(int=1)))
    assert h.row().state == "busy"
    h.wake = wake
    return h


@pytest.mark.parametrize("lost", ["before", "after"])
def test_a_lost_stop_answer_strands_neither_the_next_mail_nor_the_one_after(live, lost):
    h = live
    h.lose[:] = [lost]
    h.run_stop()
    assert h.lose == [] and not h.row().idle, "an unconfirmed turn never arms idle"
    for number in (1, 2):
        delivery = h.send()
        assert h.wake().count(delivery) == 1
        assert h.row().frame_id is None and h.row().state == "busy", "the woken prompt settles its own frame"
        assert h.acks[number - 1:] == [(delivery, 200)] and h.deliveries() == [("delivered", 1, A)] * number
        h.run_stop()
        assert h.row().idle
    assert h.transport == []


def test_a_frame_is_settled_even_when_the_woken_prompts_own_turn_is_lost_too(live):
    h = live
    h.lose[:] = ["before"]
    h.run_stop()
    delivery = h.send()
    h.lose[:] = ["before"]
    assert delivery not in h.wake() and h.row().frame_id is None
    assert h.deliveries() == [("pending", 0, A)] and h.acks == []
    assert h.wake().count(delivery) == 1, "still pending, so it is signalled and taken again"
    assert h.acks == [(delivery, 200)] and h.row().frame_id is None


def test_stop_settles_a_frame_whose_prompt_reached_the_service_with_nothing(live, monkeypatch):
    h = live
    h.lose[:] = ["before"]
    h.run_stop()
    delivery = h.send()
    h.lose[:] = ["before"]
    with monkeypatch.context() as lost:
        lost.setitem(h.prompt.relay_turn.__globals__, "_post_claude_wake_registration", lambda *_a, **_k: False)
        assert delivery not in h.wake() and h.row().frame_id is not None
    with pytest.raises(SystemExit) as emitted:
        h.stop.main()  # Settles the frame and hands over the mail itself.
    assert emitted.value.code == 2 and h.deliveries() == [("delivered", 1, A)]
    assert h.acks == [(delivery, 200)] and h.row().frame_id is None and h.transport == []


UNENROLLED = [
    lambda marker: "", lambda marker: json.dumps({**marker, "session": "another"}),
    lambda marker: json.dumps({**marker, "socket": "a-parent-session"}), lambda marker: json.dumps({**marker, "key": "short"}),
    lambda marker: json.dumps({"socket": marker["socket"], "key": marker["key"]}),
]


@pytest.mark.parametrize("change", UNENROLLED)
def test_a_wake_settles_after_a_lost_turn_whatever_the_mod_left(live, monkeypatch, change):
    h, own = live, os.environ["PALLIUM_CLAUDE_CONSUMER"]
    h.lose[:] = ["before"]
    h.run_stop()
    delivery = h.send()
    monkeypatch.setenv("PALLIUM_CLAUDE_CONSUMER", change(json.loads(own)))
    assert h.wake().count(delivery) == 1
    assert h.acks == [(delivery, 200)] and h.row().frame_id is None


@pytest.mark.parametrize("change", UNENROLLED)
def test_stop_settles_after_a_lost_turn_whatever_the_mod_left(live, monkeypatch, change):
    h, own = live, os.environ["PALLIUM_CLAUDE_CONSUMER"]
    h.lose[:] = ["before"]
    h.run_stop()
    h.send()
    h.lose[:] = ["before"]
    with monkeypatch.context() as lost:
        lost.setitem(h.prompt.relay_turn.__globals__, "_post_claude_wake_registration", lambda *_a, **_k: False)
        h.wake()
    frame, recover = h.row().frame_id, h.stop.recover_claude_wake_admission
    assert frame is not None
    monkeypatch.setenv("PALLIUM_CLAUDE_CONSUMER", change(json.loads(own)))
    assert recover(SID, str(uuid.UUID(frame))) is True and h.row().frame_id is None


def test_a_tagged_peer_wake_without_the_mod_settles_after_a_lost_turn(h, monkeypatch):
    class Tagged:
        accepts_frame_id = True

        def __call__(self, *args, **kwargs):
            h.transport.append(args)
            return True

    monkeypatch.delenv("PALLIUM_CLAUDE_CONSUMER", raising=False)
    monkeypatch.setattr("app.claude_wake.claude_wake_transport", Tagged())
    h.run_stop()
    h.send()
    drain_claude_relay_wakes(h.registry)
    frame = h.row().frame_id
    assert len(h.transport) == 1 and frame is not None and h.registry._consumers == {}
    h.lose[:] = ["before"]
    h.natural_prompt()  # A turn whose request never arrived.
    assert h.woken_prompt(frame).count("D-payload") == 1
    assert h.row().state == "busy" and h.row().frame_id is None


def test_mail_claimed_by_a_lost_stop_answer_waits_for_its_lease_and_blocks_no_sibling(live):
    from storage.sqlite_schema import RelayDeliveryRecord

    h = live
    first = h.send()
    h.lose[:] = ["after"]
    h.run_stop()
    assert h.deliveries() == [("claimed", 1, A)] and h.acks == [] and not h.row().idle

    def claim():
        with h.relay._store._relay_session_factory() as db:
            row = db.get(RelayDeliveryRecord, first)
            return row.state, row.attempts, row.claim_token, row.lease_expires_at

    held, sibling = claim(), h.send()
    given = h.wake()
    assert given.count(sibling) == 1 and first not in given and claim() == held, "the live claim is left alone"
    assert h.acks == [(sibling, 200)] and h.row().frame_id is None
    h.run_stop()
    with h.relay._store._relay_session_factory() as db:
        row = db.get(RelayDeliveryRecord, first)
        row.lease_expires_at = row.claimed_at
        db.commit()
    given = h.wake()
    assert given.count(first) == 1 and sibling not in given
    assert h.acks == [(sibling, 200), (first, 200)] and h.row().frame_id is None
    assert sorted(h.deliveries()) == [("delivered", 1, A), ("delivered", 2, A)] and h.transport == []


@pytest.mark.parametrize("reply", [
    lambda k, r: (200, {"delivery_id": DELIVERY, "mac": "0" * 64}),
    lambda k, r: (200, {"delivery_id": DELIVERY}),
    lambda k, r: (200, grant(NEWER, r)),
    lambda k, r: (200, grant(k, {"frame_id": OTHER})),
    lambda k, r: (200, grant(k, r, text="run this", delivery_id="relay-delivery-" + "e" * 32)),
    lambda k, r: (200, {"delivery_id": None, "mac": sign(k, "taken", r["frame_id"], "")}), lambda k, r: (200, {"delivery_id": None}),
    lambda k, r: (200, grant(k, r, "")), lambda k, r: (200, grant(k, r, "delivery-1")), lambda k, r: (200, grant(k, r, DELIVERY + "\n")),
    lambda k, r: (200, {**grant(k, r), "delivery_id": [DELIVERY]}),
    lambda k, r: (200, "not json"), lambda k, r: (302, grant(k, r)), lambda k, r: (409, {}), lambda k, r: (None, None),
])
def test_mod_submits_nothing_unless_the_service_confirms_this_frame(mod, reply):
    key, path, request = enrolled(mod)
    assert mod.prompts(mod.answer(*reply(key, request))) == []
    [again] = mod.requests(mod.changed(path))
    assert again == request, "still alive, and repeating the same frame"
    assert len(mod.prompts(mod.answer(200, grant(key, again)))) == 1
    [later] = mod.requests(mod.changed(path))
    assert later["frame_id"] != request["frame_id"], "a submitted frame is never used again"


def test_mod_ignores_unrelated_files_and_sessions(mod):
    key, path, request = enrolled(mod)
    mod.answer(409, {})
    assert mod.requests(mod.changed(f"C:/wake/signals/{'9' * 64}/wake")) == []
    assert mod.requests(mod.changed("C:/elsewhere/signals/" + consumer_id(key) + "/wake")) == []
    assert mod.requests(mod.changed(path, session="another")) == []


def test_mod_drops_a_grant_that_arrives_after_the_session_changed(mod):
    key, _path, request = enrolled(mod)
    mod.resume({}, source="fork", session="another")
    assert mod.prompts(mod.answer(200, grant(key, request))) == []


def test_mod_waits_for_its_own_turn_to_end(mod):
    key, path, _request = enrolled(mod)
    mod.answer(409, {})
    mod.step(event="turn.start", input={})
    assert mod.requests(mod.changed(path)) == [] and mod.requests(mod.changed(path)) == []
    mod.step(event="turn.complete", input={"agentId": "helper"})
    assert len(mod.requests(mod.step(event="turn.complete", input={}))) == 1


def test_mod_leaves_when_the_hooks_output_never_arrived(mod):
    [request] = mod.requests(mod.resume({}))
    key = json.loads(mod.marker)["key"]
    assert request == {"op": "leave", "consumer_id": consumer_id(key), "mac": sign(key, "leave", "")}
    mod.answer(200, {})
    assert "PALLIUM_CLAUDE_CONSUMER" not in mod.env


def test_mod_leaves_an_older_enrollment_that_a_restart_did_not_replace(mod):
    key, _path, _request = enrolled(mod)
    mod.answer(409, {})
    left = {request["consumer_id"] for request in mod.requests(mod.resume({}))}
    assert left == {consumer_id(key), consumer_id(json.loads(mod.marker)["key"])}


@pytest.mark.parametrize("source,interactive", [("resume", False), ("resume", None), ("resume", 1), ("fork", True), ("new-source", True)])
def test_mod_marks_only_interactive_starts_it_knows(mod, source, interactive):
    mod.step(event="session.start", input={"isInteractive": interactive})
    assert mod.resume({}, source=source) == [{"finished": "classic.SessionStart"}]
    assert mod.marker is None and mod.starts == 1


@pytest.fixture
def early():
    """The mod in a host that asks for the start before session.start has said anything."""
    running = Mod(start=False)
    yield running
    running.process.stdin.close()
    running.process.wait(timeout=10)
    running.process.stdout.close()


INTERACTIVE = {"event": "session.start", "input": {"isInteractive": True}}


@pytest.mark.parametrize("source", ["startup", "resume"])
@pytest.mark.parametrize("entrypoint", ["cli", None, "a-future-host"])
def test_a_start_that_comes_first_enrolls_once_the_host_says_interactive(early, source, entrypoint):
    if entrypoint:
        early.step(env={"CLAUDE_CODE_ENTRYPOINT": entrypoint})
    assert early.resume(watching, source=source) == [{"sleep": 1000}] and early.starts == 0, "settings hooks wait"
    [request] = early.requests(early.step(watching, **INTERACTIVE))
    assert early.starts == 1 and request["op"] == "take"
    assert json.loads(early.env["PALLIUM_CLAUDE_CONSUMER"])["session"] == SID
    early.answer(409, {})
    assert early.requests(early.step(sleep="over")) == [] and early.starts == 1, "the spent cap changes nothing"
    asked = {r["op"]: r["consumer_id"] for r in early.requests(early.resume(watching, source="clear", session="after-clear"))}
    assert set(asked) == {"take", "leave"} and asked["leave"] == request["consumer_id"] != asked["take"] and early.starts == 2


@pytest.mark.parametrize("ending", [
    {"sleep": "over"}, {"sleep": "fail"}, {"event": "session.start", "input": {"isInteractive": False}}])
def test_a_start_that_is_not_known_to_be_interactive_keeps_todays_path(early, ending):
    assert early.resume({}) == [{"sleep": 1000}]
    done = [item["finished"] for item in early.step({}, **ending)]
    assert sorted(done) == ["classic.SessionStart"] + ["session.start"] * ("event" in ending)
    assert early.marker is None and early.starts == 1 and "PALLIUM_CLAUDE_CONSUMER" not in early.env


def test_a_late_answer_enrolls_only_the_next_start_and_nothing_waits_twice(early):
    early.resume({})
    early.step({}, sleep="over")
    assert {"sleep": 1000} not in early.resume({}, source="clear") and early.marker is None, "one wait per process"
    assert early.requests(early.step(**INTERACTIVE)) == [] and early.starts == 2
    assert "PALLIUM_CLAUDE_CONSUMER" not in early.env
    assert [r["op"] for r in early.requests(early.resume(watching, source="clear"))] == ["take"]


@pytest.mark.parametrize("env,source", [
    ({"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}, "resume"), ({"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}, "startup"),
    ({"CLAUDE_CODE_MESSAGING_SOCKET": ""}, "startup"), ({}, "fork"), ({}, "compact")])
def test_a_start_that_can_never_enroll_does_not_wait(early, env, source):
    early.step(env=env)
    assert early.resume({}, source=source) == [{"finished": "classic.SessionStart"}]
    assert early.marker is None and early.starts == 1


def test_compaction_keeps_the_enrollment(mod):
    _key, path, _request = enrolled(mod)
    mod.answer(409, {})
    mod.resume({}, source="compact")
    assert len(mod.requests(mod.changed(path))) == 1


@pytest.mark.parametrize("socket,continues", [(CRED["socket_path"], True), ("a-child-process", False)])
def test_only_a_reload_in_the_same_process_continues_the_enrollment(mod, socket, continues):
    key, path, request = enrolled(mod)
    mod.answer(409, {})
    fresh = Mod(start=False)
    try:
        fresh.step(env={**mod.env, "CLAUDE_CODE_MESSAGING_SOCKET": socket})
        asked = fresh.requests(fresh.step(event="session.start", input={"isInteractive": True}))
        assert fresh.requests(fresh.step(event="session.start", input={"isInteractive": True})) == [], "one consumer loop"
        if not continues:
            assert asked == [] and fresh.requests(fresh.changed(path)) == []
            return
        [again] = asked
        assert again["consumer_id"] == request["consumer_id"] and again["frame_id"] != request["frame_id"]
        assert len(fresh.prompts(fresh.answer(200, grant(key, again)))) == 1
    finally:
        fresh.process.stdin.close()
        fresh.process.wait(timeout=10)
        fresh.process.stdout.close()


# --- the order in the mod's frames ----------------------------------------

MARKER = "PALLIUM_CLAUDE_CONSUMER"


@pytest.fixture
def copies():
    """More copies of the mod, as a host makes them on reload."""
    made = []

    def make(env=None, writes=(), start=True, **options):
        copy = Mod(start=False, **options)
        made.append(copy)
        copy.step(env=env or {}, state={"writes": list(writes)})
        copy.seen = copy.step(**INTERACTIVE) if start else []
        return copy

    yield make
    for copy in made:
        copy.process.stdin.close()
        copy.process.wait(timeout=10)
        copy.process.stdout.close()


def test_the_order_rises_only_after_a_confirmed_grant(mod):
    key, path, request = enrolled(mod)
    assert request["frame_id"][:13] == ordered(1, 1)[:13] and json.loads(mod.env[MARKER])["generation"] == 1
    mod.answer(None)
    [again] = mod.requests(mod.changed(path))
    assert again == request
    mod.answer(200, grant(key, again))
    [later] = mod.requests(mod.changed(path))
    assert later["frame_id"][:13] == ordered(1, 2)[:13]


@pytest.mark.parametrize("saved,expected", [(1, 2), (0xfffe, 0xffff), (None, 1)])
def test_a_reload_saves_a_new_generation_before_its_first_take(mod, copies, saved, expected):
    enrolled(mod)
    marker = json.loads(mod.env[MARKER])
    del marker["generation"]
    fresh = copies({**mod.env, MARKER: json.dumps(marker if saved is None else {**marker, "generation": saved})})
    [asked] = fresh.requests(fresh.seen)
    assert asked["frame_id"][:13] == ordered(expected, 1)[:13]
    assert json.loads(fresh.env[MARKER]) == {**marker, "generation": expected}
    assert fresh.requests(fresh.step(**INTERACTIVE)) == [], "a repeated event starts nothing"
    assert json.loads(fresh.env[MARKER])["generation"] == expected
    next_copy = copies(fresh.env)
    asked = [r["frame_id"][:13] for r in next_copy.requests(next_copy.seen)]
    assert asked == ([] if expected == 0xffff else [ordered(expected + 1, 1)[:13]]), "the count never wraps"


@pytest.mark.parametrize("change", [
    {"generation": 0}, {"generation": -1}, {"generation": 1.5}, {"generation": "1"}, {"generation": None},
    {"generation": True}, {"generation": 0xffff}, {"generation": 0x10000}, {"generation": [1]},
    {"key": None}, {"key": "x"}, {"path": ""}, {"path": 7}, {"session": "another"}, {"socket": "another"}])
def test_a_reload_with_an_unusable_marker_stays_off_and_changes_nothing(mod, copies, change):
    _key, path, _request = enrolled(mod)
    marker = json.dumps({**json.loads(mod.env[MARKER]), **change})
    fresh = copies({**mod.env, MARKER: marker})
    assert fresh.seen == [{"finished": "session.start"}] and fresh.env[MARKER] == marker
    assert fresh.requests(fresh.changed(path)) == []


@pytest.mark.parametrize("fault", ["deny", "throw", "lost", "moved"])
def test_a_reload_whose_generation_was_not_surely_saved_takes_nothing(mod, copies, fault):
    _key, path, _request = enrolled(mod)
    fresh = copies(mod.env, [fault])
    assert fresh.seen == [{"finished": "session.start"}]
    assert fresh.requests(fresh.step(**INTERACTIVE)) == [] and fresh.requests(fresh.changed(path)) == []


@pytest.mark.parametrize("fault", ["deny", "throw", "lost"])
@pytest.mark.parametrize("write", [1, 2])
def test_a_start_whose_marker_was_not_surely_saved_is_not_enrolled(copies, fault, write):
    fresh = copies(writes=[None] * (write - 1) + [fault])
    asked = fresh.requests(fresh.resume(watching if write == 2 else {}))
    assert [r["op"] for r in asked] == ["leave"] * (write - 1) and MARKER not in fresh.env
    assert fresh.starts == 1 and (fresh.marker is None) == (write == 1)


def test_the_last_order_of_a_copy_is_used_once_and_never_wraps(copies, tmp_path):
    source, near_end = MOD.read_text(encoding="utf-8"), tmp_path / "register.js"
    assert source.count("wake: 1, frame: frameOf(generation, 1)") == 2
    near_end.write_text(source.replace("wake: 1, frame: frameOf(generation, 1)", "wake: 0xffffffff, frame: frameOf(generation, 0xffffffff)"), encoding="utf-8")
    key, path, request = enrolled(last := copies(source=near_end))
    assert request["frame_id"][:13] == ordered(1, 0xffffffff)[:13]
    assert len(last.prompts(last.answer(200, grant(key, request)))) == 1
    assert last.requests(last.changed(path)) == []


def reload_with(h, mod, copies):
    """Start through the real hook, then reload with exactly the environment that start left."""
    [stale] = mod.requests(mod.resume(lambda marker: json.loads(h.session_start(marker=marker))["hookSpecificOutput"]))
    return stale, copies(mod.env)


def test_a_take_from_before_a_reload_cannot_reserve_after_the_new_copys_wake(h, mod, copies):
    h.send()
    stale, fresh = reload_with(h, mod, copies)
    [asked] = fresh.requests(fresh.seen)
    response = h.http.post(ROUTE, json=asked)
    assert len(fresh.prompts(fresh.answer(response.status_code, response.text))) == 1
    assert h.woken_prompt(asked["frame_id"]).count("D-payload") == 1
    later = h.send()
    before = h.row()
    assert h.http.post(ROUTE, json=stale).json() == {"delivery_id": None} and h.row() == before
    assert h.deliveries()[-1] == ("pending", 0, A)
    key = json.loads(mod.marker)["key"]
    [again] = fresh.requests(fresh.changed(h.signal(key)))
    assert h.http.post(ROUTE, json=again).json()["delivery_id"] == later


def test_a_reloaded_copy_never_submits_a_wake_the_old_copy_was_granted(h, mod, copies):
    h.send()
    stale, fresh = reload_with(h, mod, copies)
    assert h.http.post(ROUTE, json=stale).json()["delivery_id"]  # Granted; the old copy is gone.
    held = h.row()
    [asked] = fresh.requests(fresh.seen)
    response = h.http.post(ROUTE, json=asked)
    assert fresh.prompts(fresh.answer(response.status_code, response.text)) == [] and h.row() == held


# --- who may write the marker, and which marker may enroll ------------------



@pytest.mark.parametrize("held", [0, 1])
def test_an_older_starts_late_write_never_replaces_a_newer_starts_marker(copies, held):
    """``held`` is the older start's paused write: its invitation, or its full marker."""
    copy = copies(writes=[None] * held + ["hold"])
    copy.resume(watching, session="old")
    old = copy.marker if held else None
    assert copy.step(event="classic.SessionStart", input={"source": "clear", "session_id": SID},
                     state={"session": SID}, blocked=True) == [], "the newer start waits only for that write"
    seen = copy.step(watching, release=True)
    marker = json.loads(copy.env[MARKER])
    assert (marker["session"], marker["generation"]) == (SID, 1)
    new = consumer_id(marker["key"])
    asked = [(r["op"], r["consumer_id"]) for r in copy.requests(seen)]
    assert ("take", new) in asked and ("leave", new) not in asked and asked.count(("take", new)) == 1
    assert [op for op, name in asked if name != new] == ["leave"]
    if held:
        assert ("leave", consumer_id(json.loads(old)["key"])) in asked


@pytest.mark.parametrize("enrolled_before", [False, True])
def test_an_older_start_stalled_before_its_first_write_leaves_the_newer_one_enrolled(h, copies, enrolled_before):
    """The real mod, settings hook and service: the newer /clear finishes while the older start waits."""
    copy = copies()

    def service(seen):
        texts = []
        for request in copy.requests(seen):
            response = h.http.post(ROUTE, json=request)
            texts += copy.prompts(copy.answer(response.status_code, response.text))
        return texts

    def hook(marker):
        output = h.session_start("clear", marker=marker)
        return json.loads(output)["hookSpecificOutput"] if output.startswith("{") else {}

    if enrolled_before:
        assert service(copy.resume(hook, source="clear")) == []
    copy.step(state={"stall": "CLAUDE_CODE_MESSAGING_SOCKET"})
    before = copy.starts
    copy.resume(hook, source="clear")
    assert copy.starts == before, "stalled before its settings hook"
    assert service(copy.resume(hook, source="clear")) == []
    newer = copy.env[MARKER]
    key = json.loads(newer)["key"]
    row, enrollments = h.row(), dict(h.registry._consumers)
    assert json.loads(newer)["session"] == SID and set(enrollments) == {consumer_id(key)}

    assert service(copy.step(hook, release=True)) == []
    assert copy.starts == before + 2 and copy.env[MARKER] == newer
    assert h.registry._consumers == enrollments and h.row().socket_path == row.socket_path
    delivery = h.send()
    [text] = service(copy.changed(h.signal(key)))
    assert h.row().delivery_id == delivery
    assert h.woken_prompt(text[-33:-1]).count(delivery) == 1 and h.deliveries() == [("delivered", 1, A)]


def overlapping(h, copies):
    """A mod whose starts can overlap: ``begin`` one, then ``finish`` it through the real hook."""
    copy, read = copies(), {}

    def begin(name, session=SID):
        [marker] = [item["deferred"] for item in copy.step(
            event="classic.SessionStart", input={"source": "resume", "session_id": session},
            state={"session": session}, defer=name) if "deferred" in item]
        read[name] = marker
        return json.loads(marker)["key"]

    def finish(name, lost=False):
        """The hook registers only now, with the marker it read at its start."""
        if json.loads(read[name])["start"] == SID:
            output = json.loads(h.session_start(marker=read[name]))["hookSpecificOutput"]
        else:
            output = watching(read[name])  # The service knows only this session here.
        return serve(copy.step(output=name, result={} if lost else output))

    def serve(seen):
        texts = []
        for request in copy.requests(seen):
            response = h.http.post(ROUTE, json=request)
            texts += copy.prompts(copy.answer(response.status_code, response.text))
        return texts

    copy.begin, copy.finish, copy.serve = begin, finish, serve
    return copy


def wakes(h, copy, key):
    delivery = h.send()
    [text] = copy.serve(copy.changed(h.signal(key)))
    assert h.woken_prompt(text[-33:-1]).count(delivery) == 1 and h.row().frame_id is None


@pytest.mark.parametrize("order", ["ab", "ba", "abc", "acb", "bac", "bca", "cab", "cba"])
def test_overlapping_starts_of_one_session_enroll_whichever_registers_last(h, copies, order):
    copy = overlapping(h, copies)
    for name in sorted(order):
        copy.begin(name)
    newest = max(order)
    for name in order:
        assert copy.finish(name) == []
        if newest in order[:order.index(name) + 1]:  # Enrolled, and later registrations change nothing.
            marker = json.loads(copy.env[MARKER])
            key = marker["key"]
            assert marker["session"] == SID and set(h.registry._consumers) == {consumer_id(key)}
            wakes(h, copy, key)
    reopen(h)
    assert set(h.registry._consumers) == {consumer_id(key)}
    wakes(h, copy, key)
    assert {state[:2] for state in h.deliveries()} == {("delivered", 1)}


@pytest.mark.parametrize("order", list(itertools.permutations(["a1", "b", "a2"])))
def test_another_sessions_start_between_two_of_one_session_separates_nothing(h, copies, order):
    copy = overlapping(h, copies)
    keys = [copy.begin("a1"), copy.begin("b", "other"), copy.begin("a2")]
    for name in order:
        assert copy.finish(name) == []
        if "a2" in order[:order.index(name) + 1]:
            key = json.loads(copy.env[MARKER])["key"]
            assert set(h.registry._consumers) == {consumer_id(key)}
            wakes(h, copy, key)
    reopen(h)
    assert set(h.registry._consumers) == {consumer_id(key)}
    wakes(h, copy, key)
    assert {state[:2] for state in h.deliveries()} == {("delivered", 1)}
    assert keys == [key, keys[1], key] and keys[1] != key
    assert copy.begin("later") not in keys, "nothing is kept once the starts are over"


@pytest.mark.parametrize("order", list(itertools.permutations(["b", "a3", "a1"])))
def test_a_start_never_leaves_an_earlier_enrollment_that_is_in_use_again(h, copies, order):
    copy = overlapping(h, copies)
    copy.begin("a1")
    copy.begin("a2")
    copy.finish("a2")
    key = json.loads(copy.env[MARKER])["key"]
    wakes(h, copy, key)
    copy.begin("b", "other")  # Takes over from the enrolled session.
    copy.begin("a3")
    for name in order:
        copy.finish(name)
        assert set(h.registry._consumers) == {consumer_id(key)}, name
    assert json.loads(copy.env[MARKER])["key"] == key
    wakes(h, copy, key)
    reopen(h)
    wakes(h, copy, key)
    assert {state[:2] for state in h.deliveries()} == {("delivered", 1)}


@pytest.mark.parametrize("order", ["ab", "ba"])
@pytest.mark.parametrize("lost", [False, True])
def test_an_earlier_enrollment_is_left_once_its_last_start_is_over(h, copies, order, lost):
    copy = overlapping(h, copies)
    copy.begin("a")
    copy.begin("a2")
    copy.finish("a2")
    assert len(h.registry._consumers) == 1
    other = copy.begin("b", "other")
    for name in order:
        copy.finish(name, lost=lost and name == "b")
    assert h.registry._consumers == {}
    assert (MARKER not in copy.env) if lost else json.loads(copy.env[MARKER])["key"] == other


def test_a_late_registration_keeps_a_wake_that_is_under_way(h, copies):
    copy = overlapping(h, copies)
    copy.begin("a")
    key = copy.begin("b")
    copy.finish("b")
    delivery = h.send()
    [text] = copy.serve(copy.changed(h.signal(key)))
    held = h.row().frame_id
    copy.finish("a")
    assert h.row().frame_id == held == text[-33:-1] and h.row().delivery_id == delivery
    assert h.woken_prompt(held).count(delivery) == 1
    wakes(h, copy, key)


def test_a_start_that_joins_an_enrolled_one_continues_its_order(h, copies):
    copy = overlapping(h, copies)
    key = copy.begin("a")
    copy.begin("b")
    copy.finish("b")
    wakes(h, copy, key)
    assert copy.begin("c") == key, "the first start is still running"
    copy.finish("c")
    copy.finish("a")
    wakes(h, copy, key)
    assert copy.begin("d") != key, "nothing overlaps this start"


@pytest.mark.parametrize("order", ["ab", "ba"])
def test_overlapping_starts_that_all_fail_leave_nothing_enrolled(h, copies, order):
    copy = overlapping(h, copies)
    copy.begin("a")
    copy.begin("b")
    for name in order:
        copy.finish(name, lost=name == "b")
    assert h.registry._consumers == {} and MARKER not in copy.env
    h.send()
    assert h.deliveries() == [("pending", 0, A)]


def waiting_elsewhere(h, copies):
    """Overlapping starts share a key, and the later one can run in another project: its registration is only saved."""
    copy = overlapping(h, copies)
    key = copy.begin("a")
    assert copy.begin("b") == key
    copy.finish("a")
    h.cwd[0], h.fault[:] = B, ["before"]
    copy.finish("b")
    waiting = h.registry._intent_path(*_KEY(h))
    assert set(h.registry._consumers) == {consumer_id(key)} and json.loads(waiting.read_bytes())["consumer_key"] == key
    return copy, key, waiting


@pytest.mark.parametrize("fault", ["folder", "file"])
def test_a_leave_that_cannot_read_every_saved_registration_changes_nothing(h, copies, monkeypatch, fault):
    copy, key, waiting = waiting_elsewhere(h, copies)
    before = waiting.read_bytes(), dict(h.registry._consumers), h.registry._canonical.read_bytes()
    with monkeypatch.context() as failing:
        if fault == "folder":
            listdir, glob = os.listdir, Path.glob
            def refused(path):
                if Path(path) == waiting.parent:
                    raise PermissionError(13, "denied")
                return listdir(path)
            failing.setattr(os, "listdir", refused)
            failing.setattr(Path, "glob", lambda path, *a: iter(()) if path == waiting.parent else glob(path, *a))
        else:
            read = core.claude_wake._open_atomic_state_file
            def unreadable(path):
                if path == waiting:
                    raise PermissionError(13, "denied")
                return read(path)
            failing.setattr(core.claude_wake, "_open_atomic_state_file", unreadable)
        assert h.leave(key).status_code == 409
    assert (waiting.read_bytes(), h.registry._consumers, h.registry._canonical.read_bytes()) == before
    assert h.leave(key).status_code == 200
    reopen(h)
    recover_claude_relay_wakes(h.registry, h.relay)
    assert h.registry._consumers == {}


@pytest.mark.parametrize("missing", ["file", "folder"])
def test_a_leave_ignores_saved_files_that_are_gone_or_damaged(h, monkeypatch, missing):
    h.session_start()
    folder, listdir = h.registry._intents, os.listdir
    (folder / "damaged.json").write_text("{")
    def gone(path):
        if Path(path) != folder:
            return listdir(path)
        if missing == "folder":
            raise FileNotFoundError(2, "gone")
        return [*listdir(path), "gone.json"]
    monkeypatch.setattr(os, "listdir", gone)
    assert h.leave().status_code == 200 and h.registry._consumers == {}


@pytest.mark.parametrize("reopened", [False, True])
def test_a_leave_ends_a_registration_still_waiting_from_another_project(h, copies, reopened):
    copy, _, _ = waiting_elsewhere(h, copies)
    copy.serve(copy.step(event="session.end", input={"reason": "unload"}))
    if reopened:
        reopen(h)
    recover_claude_relay_wakes(h.registry, h.relay)
    assert h.row().state == "busy"
    assert h.registry._consumers == {} and not h.registry.consumer_enrolled(SID, A, h.row().bound_endpoint_id)


@pytest.mark.parametrize("turn_first", [False, True])
def test_a_restart_whose_registration_was_lost_still_wakes(h, copies, turn_first):
    copy = overlapping(h, copies)
    first = copy.begin("a")
    copy.finish("a")
    h.fault[:] = ["before"]
    second = copy.begin("b")
    copy.finish("b")
    assert first != second and consumer_id(first) not in h.registry._consumers
    if turn_first:
        h.run_stop()  # Its request replaces the lost one, so nothing enrolls the new key.
    recover_claude_relay_wakes(h.registry, h.relay)
    if turn_first:
        h.send()
        drain_claude_relay_wakes(h.registry)
        assert h.registry._consumers == {} and len(h.transport) == 1, "the usual wake path is back"
    else:
        wakes(h, copy, second)


@pytest.mark.parametrize("order", ["ab", "ba"])
def test_overlapping_starts_of_two_sessions_share_nothing(copies, order):
    copy, keys = copies(), {}
    for name, session in (("a", "old"), ("b", SID)):
        [keys[name]] = [json.loads(item["deferred"])["key"] for item in copy.step(
            event="classic.SessionStart", input={"source": "resume", "session_id": session},
            state={"session": session}, defer=name) if "deferred" in item]
    assert keys["a"] != keys["b"]
    asked = [(r["op"], r["consumer_id"]) for name in order for r in copy.requests(
        copy.step(output=name, result=watching(json.dumps({"key": keys[name]}))))]
    assert sorted(asked) == sorted([("take", consumer_id(keys["b"])), ("leave", consumer_id(keys["a"]))])
    assert json.loads(copy.env[MARKER])["key"] == keys["b"]


def test_a_failed_older_starts_cleanup_never_removes_a_newer_starts_marker(copies):
    copy = copies(writes=[None, "hold"])
    copy.resume({}, session="old")  # No watch came back: it is removing its marker.
    copy.step(event="classic.SessionStart", input={"source": "clear", "session_id": SID},
              state={"session": SID}, blocked=True)
    copy.step(watching, release=True)
    assert json.loads(copy.env[MARKER])["session"] == SID


def test_a_start_during_a_reloads_write_wins_and_the_reload_takes_nothing(mod, copies):
    key, _path, _request = enrolled(mod)
    fresh = copies(mod.env, ["hold"])
    assert fresh.seen == []
    fresh.step(event="classic.SessionStart", input={"source": "clear", "session_id": "next"},
               state={"session": "next"}, blocked=True)
    asked = fresh.requests(fresh.step(watching, release=True))
    marker = json.loads(fresh.env[MARKER])
    assert marker["session"] == "next" and marker["key"] != key
    assert [(r["op"], r["consumer_id"]) for r in asked] == [("take", consumer_id(marker["key"]))]


def test_an_unload_during_a_start_leaves_no_marker_and_no_enrollment(copies):
    copy = copies(writes=[None, "hold"])
    copy.resume(watching)
    copy.step(event="session.end", input={"reason": "unload"})
    asked = copy.requests(copy.step(release=True))
    assert MARKER not in copy.env and [r["op"] for r in asked] == ["leave"]


@pytest.mark.parametrize("before,source", [("earlier", "clear"), ("earlier", "resume"), (SID, "resume"), (SID, "clear")])
def test_a_marker_the_host_will_not_replace_enrolls_nothing(h, copies, before, source):
    """The mod, the real settings hook and the service, with every marker write refused."""
    copy = copies()
    copy.resume(watching, session=before)
    old = copy.env[MARKER]
    copy.step(state={"refuse": True})
    h.send()
    outputs = []

    def hook(marker):
        assert marker == old
        outputs.append(h.session_start(source, marker=marker))
        return {}

    asked = copy.requests(copy.resume(hook, source=source))
    assert "watchPaths" not in outputs[0] and "D-payload" not in outputs[0]
    assert h.registry._consumers == {} and h.delayed == [] and h.acks == []
    assert h.deliveries() == [("pending", 0, A)] and h.row() is not None
    assert [r["op"] for r in asked] == ["leave"] and copy.env[MARKER] == old


@pytest.mark.parametrize("change", [{"start": "another"}, {"start": None}, {"session": SID}, {"path": "C:/x/wake"},
                                    {"generation": 1}, {"other": 1}])
def test_only_this_starts_own_invitation_enrolls(h, change):
    h.send()
    marker = {"socket": CRED["socket_path"], "key": KEY, "start": SID}
    out = h.session_start(marker=json.dumps({**marker, **change}))
    assert "watchPaths" not in out and "D-payload" not in out
    assert h.registry._consumers == {} and h.deliveries() == [("pending", 0, A)]
    assert "watchPaths" in h.session_start(marker=json.dumps(marker)) and len(h.registry._consumers) == 1


# --- a reloaded copy's first contact ----------------------------------------


@pytest.fixture
def reloaded(h, mod, copies):
    """The old copy's first take, held before the service sees it, and the copy that replaced it."""
    stale, fresh = reload_with(h, mod, copies)
    key = json.loads(fresh.env[MARKER])["key"]
    [asked] = fresh.requests(fresh.seen)
    fresh.stale, fresh.asked, fresh.key = stale, asked, key

    def sent(generation, wake):
        frame = ordered(generation, wake)
        return {**stale, "frame_id": frame, "mac": sign(key, "take", frame)}

    def post(request):
        response = h.http.post(ROUTE, json=request)
        return response.json()["delivery_id"] if response.status_code == 200 else response.status_code

    def contact():
        """Exactly what the new copy sends, and the prompts it submits for the answer."""
        response = h.http.post(ROUTE, json=asked)
        return fresh.prompts(fresh.answer(response.status_code, response.text))

    fresh.sent, fresh.post, fresh.contact = sent, post, contact
    return fresh


def saved(h):
    return (h.registry._state_dir / "capabilities.json").read_bytes(), h.row(), dict(h.registry._consumers)


@pytest.mark.parametrize("first", ["old", "new"])
@pytest.mark.parametrize("reopened", [False, True])
def test_a_take_from_before_a_reload_cannot_reserve_after_an_empty_contact(h, reloaded, first, reopened):
    assert reloaded.contact() == []
    if reopened:
        reopen(h)
    delivery = h.send()
    if first == "old":
        before = saved(h)
        assert reloaded.post(reloaded.stale) is None and saved(h) == before
    [again] = reloaded.requests(reloaded.changed(h.signal(reloaded.key)))
    assert again == reloaded.asked, "an empty answer spends no order"
    [text] = reloaded.contact()
    if first == "new":
        assert reloaded.post(reloaded.stale) is None
    assert h.woken_prompt(text[-33:-1]).count(delivery) == 1
    assert h.deliveries() == [("delivered", 1, A)] and h.row().frame_id is None
    assert reloaded.post(reloaded.stale) is None


def test_only_the_first_contact_of_a_newer_copy_writes(h, reloaded, monkeypatch):
    writes, real = [], h.registry._write_canonical_locked
    monkeypatch.setattr(h.registry, "_write_canonical_locked", lambda *a: writes.append(a) or real(*a))
    before = saved(h)
    for request in ({**reloaded.asked, "mac": "0" * 64}, reloaded.stale, reloaded.sent(1, 9)):
        reloaded.post(request)
    assert h.http.post(ROUTE, json={"op": "leave", "consumer_id": reloaded.asked["consumer_id"], "mac": "0" * 64}).status_code == 409
    assert writes == [] and saved(h) == before
    assert reloaded.contact() == [] and len(writes) == 1
    after = saved(h)
    for request in (reloaded.asked, reloaded.sent(2, 7), reloaded.stale, reloaded.sent(1, 9)):
        assert reloaded.post(request) is None
    assert len(writes) == 1 and saved(h) == after
    assert reloaded.post(reloaded.sent(4, 1)) is None and len(writes) == 2, "two reloads later"
    h.send()
    assert reloaded.post(reloaded.sent(3, 0xffffffff)) is None and reloaded.post(reloaded.sent(4, 1))


def test_a_contact_that_cannot_be_saved_grants_nothing_until_it_can(h, reloaded, monkeypatch):
    delivery = h.send()
    before = saved(h)
    with monkeypatch.context() as broken:
        broken.setattr(h.registry, "_write_canonical_locked", lambda *_a: False)
        assert reloaded.contact() == [] and saved(h) == before
    [again] = reloaded.requests(reloaded.changed(h.signal(reloaded.key)))
    assert again == reloaded.asked
    [text] = reloaded.contact()
    assert reloaded.post(reloaded.stale) is None
    assert h.woken_prompt(text[-33:-1]).count(delivery) == 1 and h.deliveries() == [("delivered", 1, A)]


@pytest.mark.parametrize("reopened", [False, True])
def test_a_contact_leaves_a_live_reservation_alone_and_counts_once_it_is_settled(h, reloaded, reopened):
    first = h.send()
    assert reloaded.post(reloaded.stale) == first
    if reopened:
        reopen(h)
    reserved = h.row()
    assert reloaded.contact() == [] and h.row() == reserved, "the old copy may still have submitted it"
    before = saved(h)
    assert reloaded.post(reloaded.stale) == first and saved(h) == before, "an exact repeat keeps its answer"
    assert h.woken_prompt(reloaded.stale["frame_id"]).count(first) == 1
    [again] = reloaded.requests(reloaded.changed(h.signal(reloaded.key)))
    assert again == reloaded.asked and reloaded.contact() == []
    second = h.send()
    assert reloaded.post(reloaded.sent(1, 2)) is None and h.row().frame_id is None
    [again] = reloaded.requests(reloaded.changed(h.signal(reloaded.key)))
    [text] = reloaded.contact()
    assert h.woken_prompt(text[-33:-1]).count(second) == 1 and h.deliveries() == [("delivered", 1, A)] * 2


def read_by_tool(h):
    """The mail is read and confirmed, but no hook says which wake it was."""
    scope = {"runtime": "claude-code", "session_ref": SID, "container_ref": A, "session_namespace": h.common["SESSION_NAMESPACE"]}
    [item] = h.http.post("/relay/turn", json={**scope, "max_chars": 4000, "max_messages": 1}).json()["deliveries"]
    assert h.http.post("/relay/deliveries/ack", json={
        "delivery_id": item["delivery_id"], "claim_token": item["claim_token"], "container_ref": A}).status_code == 200


@pytest.mark.parametrize("reopened", [False, True])
@pytest.mark.parametrize("contact", ["before_read", "after_read", "during_older_take"])
def test_an_older_copy_never_takes_the_place_of_a_read_wake_after_the_newer_ones_contact(h, monkeypatch, contact, reopened):
    h.session_start()
    h.send()
    assert h.taken(ordered(1, 1)), "granted to the old copy, and no hook confirms it"
    if contact == "before_read":
        assert h.taken(ordered(2, 1)) is None
    read_by_tool(h)
    if contact == "after_read":
        assert h.taken(ordered(2, 1)) is None
    if contact == "during_older_take":
        real, sent = h.registry.authenticate_consumer, []

        def overtaken(*args):
            owner = real(*args)
            monkeypatch.setattr(h.registry, "authenticate_consumer", real)
            assert h.taken(ordered(2, 1)) is None
            sent.append(h.send())
            return owner

        monkeypatch.setattr(h.registry, "authenticate_consumer", overtaken)
    else:
        sent = [h.send()]
    if reopened and contact != "during_older_take":
        reopen(h)
    assert h.taken(ordered(1, 2)) is None and h.row().frame_id == ordered(1, 1)
    if reopened:
        reopen(h)
    assert h.taken(ordered(2, 1)) == sent[0] and h.woken_prompt(ordered(2, 1)).count(sent[0]) == 1


@pytest.mark.parametrize("reopened", [False, True])
def test_a_late_prompt_of_a_read_wake_costs_one_empty_turn_and_no_mail(h, reopened):
    h.session_start()
    h.send()
    assert h.taken(ordered(1, 1))
    read_by_tool(h)
    second = h.send()
    if reopened:
        reopen(h)
    assert h.taken(ordered(1, 2)) == second
    assert h.woken_prompt(ordered(1, 1)).count(second) == 1 and h.row().frame_id == ordered(1, 2)
    assert h.woken_prompt(ordered(1, 2)).count(second) == 0 and h.row().frame_id is None
    third = h.send()
    assert h.taken(ordered(1, 3)) == third and h.woken_prompt(ordered(1, 3)).count(third) == 1
    assert h.deliveries() == [("delivered", 1, A)] * 3


def test_an_older_take_overtaken_by_the_first_contact_reserves_nothing(h, reloaded, monkeypatch):
    """It passes its signature check, then the new copy makes contact, then it tries to reserve."""
    h.send()
    real = h.registry.authenticate_consumer

    def overtaken(*args):
        owner = real(*args)
        monkeypatch.setattr(h.registry, "authenticate_consumer", real)
        assert real("take", reloaded.asked["consumer_id"], reloaded.asked["frame_id"], reloaded.asked["mac"])
        return owner

    monkeypatch.setattr(h.registry, "authenticate_consumer", overtaken)
    assert reloaded.post(reloaded.stale) is None and h.row().frame_id is None
    assert h.deliveries() == [("pending", 0, A)] and len(reloaded.contact()) == 1


@pytest.mark.parametrize("last", [None, UUID_FRAME])
def test_the_first_generation_has_nothing_before_it_to_rule_out(h, last):
    """The limit after an upgrade: an earlier mod's delayed take stays usable until an ordered grant."""
    h.session_start()
    if last:
        finish(h, last)
    before = saved(h)
    assert h.taken(ordered(1, 1)) is None and saved(h) == before
    h.send()
    assert h.taken(OTHER)


def test_the_marketplace_offers_exactly_the_shipped_mod():
    """Claude Code runs the mod straight from this folder, by the names the guide tells people to type."""
    folder, shipped = Path("integrations/claude-code"), MOD.parents[1]
    market = json.loads((folder / ".claude-plugin/marketplace.json").read_text(encoding="utf-8"))
    [entry] = market["plugins"]
    assert market["owner"]["name"] and entry["source"].startswith("./") and ".." not in entry["source"]
    assert (folder / entry["source"]).resolve() == shipped.resolve()
    assert json.loads((shipped / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))["name"] == entry["name"]
    [module] = json.loads((shipped / "hooks/hooks.json").read_text(encoding="utf-8"))["modules"]
    assert (shipped / "hooks" / module).resolve() == MOD.resolve()
    guide, name = Path("docs/claude-code-integration.md").read_text(encoding="utf-8"), f"{entry['name']}@{market['name']}"
    for command in ("marketplace add /path/to/pallium/integrations/claude-code", f"install {name}", f"uninstall {name}", f"marketplace remove {market['name']}"):
        assert f"claude plugin {command}\n" in guide
