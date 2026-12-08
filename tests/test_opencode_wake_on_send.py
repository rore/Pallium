from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timedelta, timezone

import pytest

from core.opencode_wake_hub import MAX_WAITS, OpenCodeWakeHub
from tests.test_opencode_relay_wake_e2e import SCOPE, _send, _setup, _snapshot, _wake

OTHER = "opencode-owner-" + "e" * 32


def test_hub_hints_only_the_enrolled_owner_and_requires_its_token():
    hub = OpenCodeWakeHub()
    token = hub.enrolled("owner-a", "relay-session-a")
    assert hub.enrolled("owner-a", "relay-session-b") == token  # one token per owner
    other = hub.enrolled("owner-b", "relay-session-c")
    hub.notify(["relay-session-a", "relay-session-c", "relay-session-unknown"])
    assert asyncio.run(hub.wait("owner-a", token, 1)) == ["relay-session-a"]
    assert asyncio.run(hub.wait("owner-a", other, 1)) is None  # another owner's token
    assert asyncio.run(hub.wait("owner-b", other, 1)) == ["relay-session-c"]
    assert asyncio.run(hub.wait("owner-a", token, 0.05)) == []  # timeout: nothing pending


def test_hub_wakes_a_held_wait_and_caps_concurrent_waits():
    hub = OpenCodeWakeHub()
    tokens = {f"o{i}": hub.enrolled(f"o{i}", f"relay-session-{i}") for i in range(MAX_WAITS + 1)}

    async def scenario():
        held = [asyncio.create_task(hub.wait(f"o{i}", tokens[f"o{i}"], 5)) for i in range(MAX_WAITS)]
        await asyncio.sleep(0.05)
        with pytest.raises(OverflowError):
            await hub.wait(f"o{MAX_WAITS}", tokens[f"o{MAX_WAITS}"], 1)
        assert hub.live("o0")
        threading.Thread(target=hub.notify, args=(["relay-session-0"],)).start()  # from a worker thread
        assert await asyncio.wait_for(held[0], 2) == ["relay-session-0"]
        hub.notify([f"relay-session-{i}" for i in range(1, MAX_WAITS)])
        results = await asyncio.wait_for(asyncio.gather(*held[1:]), 5)
        assert results == [[f"relay-session-{i}"] for i in range(1, MAX_WAITS)]

    asyncio.run(scenario())


def _wait(client, owner_id, token, timeout=5):
    out = {}
    thread = threading.Thread(target=lambda: out.update(response=client.post(
        "/relay/opencode/wake/wait", json={"owner_id": owner_id, "wait_token": token, "timeout_seconds": timeout})))
    thread.start()
    return thread, out


def test_send_wakes_the_owners_wait_and_a_quiet_owner_reacquires_on_addressed_work(client, monkeypatch, relay_admission_clock):
    from storage import sqlite_relay

    base = _setup(client, relay_admission_clock=relay_admission_clock, enroll=False)
    enrolled = _wake(client, base, "enroll")
    token = enrolled.json()["wait_token"]
    # Quiet for longer than the 15 s lease: no renewals happen while idle.
    real_now = sqlite_relay._now
    later = datetime.now(timezone.utc) + timedelta(seconds=40)
    monkeypatch.setattr(sqlite_relay, "_now", lambda value=None: real_now(value) if value is not None else later)
    thread, out = _wait(client, base["owner_id"], token, timeout=1)  # the first wait runs the due-mail sweep
    thread.join(10)
    assert out["response"].json() == {"endpoint_ids": []}
    thread, out = _wait(client, base["owner_id"], token)
    sent = _send(client, base, "hinted", relay_admission_clock=relay_admission_clock).json()
    thread.join(10)
    assert out["response"].status_code == 200
    assert out["response"].json() == {"endpoint_ids": [base["endpoint_id"]]}
    wake = _wake(client, base, "poll").json()["wake"]  # same owner, lapsed lease: reacquired, not refused
    assert wake["delivery_id"] == sent["deliveries"][0]["delivery_id"]
    assert _wake(client, base, "issue", **_snapshot(base, wake)).json()["issue"] == "granted"


def test_a_quiet_chat_can_pass_to_another_window_and_the_old_owner_is_then_refused(client, monkeypatch, relay_admission_clock):
    from storage import sqlite_relay

    base = _setup(client, relay_admission_clock=relay_admission_clock, enroll=False)
    assert _wake(client, base, "enroll").status_code == 200
    rival = {**base, "owner_id": OTHER}
    assert _wake(client, rival, "enroll").status_code == 409  # a live lease still wins
    real_now = sqlite_relay._now
    later = datetime.now(timezone.utc) + timedelta(seconds=40)
    monkeypatch.setattr(sqlite_relay, "_now", lambda value=None: real_now(value) if value is not None else later)
    assert _wake(client, rival, "enroll").status_code == 200  # lapsed: the next lifecycle event may take it
    assert _wake(client, base, "poll").status_code == 409  # the replaced owner is refused


def test_wait_requires_a_current_enrollment_token_and_sweeps_due_mail(client, relay_admission_clock):
    base = _setup(client, relay_admission_clock=relay_admission_clock, enroll=False)
    # Sent before this owner enrolled, so its hint had no owner to reach (a lost hint).
    _send(client, base, "before-enroll", relay_admission_clock=relay_admission_clock)
    token = _wake(client, base, "enroll").json()["wait_token"]
    assert client.post("/relay/opencode/wake/wait", json={
        "owner_id": base["owner_id"], "wait_token": "x" * 32, "timeout_seconds": 1}).status_code == 401
    response = client.post("/relay/opencode/wake/wait", json={
        "owner_id": base["owner_id"], "wait_token": token, "timeout_seconds": 2})
    assert response.json() == {"endpoint_ids": [base["endpoint_id"]]}  # recovered by the due-mail sweep


@pytest.mark.slow
def test_scale_1000_quiet_chats_run_no_per_chat_sql_and_a_100_chat_burst_stays_bounded(client):
    """1,000 enrolled chats across 100 OpenCode instances: quiet waits cost no SQL; a burst wakes each owner."""
    import time

    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    from tests.test_opencode_relay_wake_e2e import _turn

    owners = []
    for o in range(100):
        owner_id = f"opencode-owner-{o:032x}"
        token, chats = None, []
        for c in range(10):
            session = f"load-{o}-{c}"
            turn = _turn(client, session)
            base = {**SCOPE, "session_ref": session, "endpoint_id": turn["session"]["endpoint_id"],
                    "scope_generation": turn["session"]["scope_generation"],
                    "native_location": f"C:/work/{o}", "owner_id": owner_id}
            enrolled = _wake(client, base, "enroll")
            assert enrolled.status_code == 200, enrolled.text
            token = enrolled.json()["wait_token"]
            chats.append(base)
        owners.append((owner_id, token, chats))

    statements = []
    listener = lambda *args: statements.append(args[2])  # noqa: E731
    event.listen(Engine, "before_cursor_execute", listener)
    try:
        # Quiet: every instance holds its one wait; nothing is sent.
        held = [_wait(client, owner_id, token, timeout=3) for owner_id, token, _ in owners]
        for thread, _ in held:
            thread.join(15)
        assert all(out["response"].json() == {"endpoint_ids": []} for _, out in held)
        quiet = len(statements)
        assert quiet <= 5, f"quiet waits ran {quiet} SQL statements (expected only the one due-mail sweep)"

        # Burst: one message to one chat of each instance while all 100 waits are held.
        held = [_wait(client, owner_id, token, timeout=20) for owner_id, token, _ in owners]
        time.sleep(0.5)
        started = time.monotonic()
        for _, _, chats in owners:
            assert _send(client, chats[3], "burst").status_code == 200
        foreground = time.monotonic()
        _turn(client, "foreground")  # an ordinary turn during the burst
        foreground = time.monotonic() - foreground
        for thread, _ in held:
            thread.join(15)
        elapsed = time.monotonic() - started
        assert [out["response"].json() for _, out in held] == [
            {"endpoint_ids": [chats[3]["endpoint_id"]]} for _, _, chats in owners]
        assert foreground < 1.0 and elapsed < 30, (foreground, elapsed)
        print(f"quiet_sql={quiet} burst_s={elapsed:.2f} foreground_s={foreground:.3f} burst_sql={len(statements) - quiet}")
    finally:
        event.remove(Engine, "before_cursor_execute", listener)
