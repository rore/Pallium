from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.opencode_wake_hub import MAX_WAITS, OpenCodeWakeHub
from tests.test_opencode_relay_wake_e2e import SCOPE, _send, _setup, _snapshot, _wake

OTHER = "opencode-owner-" + "e" * 32


def test_hub_refuses_malformed_tokens_without_raising():
    hub = OpenCodeWakeHub()
    token = hub.enrolled("owner-a", "relay-session-a")
    for bad in ("é" * 64, token.upper(), token[:-1], token + "0", "x" * 64):
        assert hub.authorized("owner-a", bad) is False
    assert hub.authorized("owner-a", token)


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


def test_hub_refuses_a_second_wait_bounds_hints_and_purges_idle_owners(monkeypatch):
    from core import opencode_wake_hub
    from core.opencode_wake_hub import WaitConflict

    hub = OpenCodeWakeHub()
    token_a = hub.enrolled("owner-a", "relay-session-a")

    async def duplicate():
        held = asyncio.create_task(hub.wait("owner-a", token_a, 2))
        await asyncio.sleep(0.05)
        with pytest.raises(WaitConflict):
            await hub.wait("owner-a", token_a, 1)
        hub.notify(["relay-session-a"])
        assert await held == ["relay-session-a"]  # the held wait is kept, not replaced

    asyncio.run(duplicate())
    monkeypatch.setattr(opencode_wake_hub, "MAX_PENDING", 2)
    for n in range(4):
        hub.enrolled("owner-b", f"relay-session-b{n}")
    hub.notify([f"relay-session-b{n}" for n in range(4)])
    assert hub._hints == 2  # the rest are left to the due-mail sweep
    assert len(asyncio.run(hub.wait("owner-b", token := hub.enrolled("owner-b", "relay-session-b0"), 1))) == 2
    assert hub._hints == 0
    monkeypatch.setattr(opencode_wake_hub, "PURGE_AFTER_SECONDS", -1.0)
    hub._next_purge = 0.0
    hub.enrolled("owner-c", "relay-session-c")  # triggers a purge of every idle owner but this one's past
    assert not hub.authorized("owner-a", token_a) and not hub.authorized("owner-b", token)
    assert set(hub._owner_of) == {"relay-session-c"} and hub._hints == 0


def _wait(client, owner_id, token, timeout=5):
    out = {}
    thread = threading.Thread(target=lambda: out.update(response=client.post(
        "/relay/opencode/wake/wait", json={"owner_id": owner_id, "wait_token": token, "timeout_seconds": timeout})))
    thread.start()
    return thread, out


def test_owner_token_lifetime_follows_purge_not_detach_or_held_wait(monkeypatch):
    from core import opencode_wake_hub

    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(opencode_wake_hub, "time", SimpleNamespace(monotonic=lambda: clock.now))
    hub = OpenCodeWakeHub()
    token = hub.enrolled("owner", "a")
    assert hub.enrolled("owner", "b") == token
    hub.released("owner", "a")
    hub.released("owner", "b")
    assert not hub.authorized("owner", token)
    clock.now = opencode_wake_hub.PURGE_AFTER_SECONDS
    assert hub.enrolled("owner", "a") == token

    async def complete_held_wait():
        held = asyncio.create_task(hub.wait("owner", token, 1))
        await asyncio.sleep(0)
        assert hub.live("owner")
        clock.now += opencode_wake_hub.PURGE_AFTER_SECONDS + 1
        hub.notify(["a"])
        assert hub.authorized("owner", token)
        assert await held == ["a"]

    asyncio.run(complete_held_wait())
    clock.now += opencode_wake_hub.PURGE_AFTER_SECONDS + 1
    hub.notify([])
    assert not hub.authorized("owner", token)
    assert not hub._owner_nonce and not hub._seen and not hub._wait_ended
    assert not hub._owner_of and not hub._endpoints and not hub._pending and not hub._waiting
    assert hub.enrolled("owner", "a") != token


def test_failed_owner_nonce_allocation_keeps_existing_binding_and_hint(monkeypatch):
    from core import opencode_wake_hub

    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(opencode_wake_hub, "time", SimpleNamespace(monotonic=lambda: clock.now))
    hub = OpenCodeWakeHub()
    token = hub.enrolled("owner", "a")
    hub.notify(["a"])

    def refuse(_size):
        raise OSError("nonce unavailable")

    with monkeypatch.context() as fault:
        fault.setattr(opencode_wake_hub, "secrets", SimpleNamespace(token_bytes=refuse))
        assert hub.enrolled("owner", "a") == token  # resident owner needs no allocation
        with pytest.raises(OSError, match="nonce unavailable"):
            hub.enrolled("new-owner", "a")
    assert set(hub._owner_nonce) == set(hub._seen) == set(hub._endpoints) == {"owner"}
    assert asyncio.run(hub.wait("owner", token, 0)) == ["a"]
    clock.now += opencode_wake_hub.PURGE_AFTER_SECONDS + 1
    with monkeypatch.context() as fault:
        fault.setattr(opencode_wake_hub, "secrets", SimpleNamespace(token_bytes=refuse))
        with pytest.raises(OSError, match="nonce unavailable"):
            hub.enrolled("owner", "a")
    assert not hub._owner_nonce and not hub._seen and not hub._endpoints and not hub._owner_of
    assert hub.enrolled("owner", "a") != token


def test_purge_rejects_the_old_http_wait_without_spending_new_hints(
    one_loop_client, monkeypatch, relay_admission_clock, tmp_path,
):
    from core import opencode_wake_hub
    from core.relay import RelayService

    client = one_loop_client
    assert client.base_url.host == "testserver"
    store = client.app.state.pallium_service._storage
    main_db, relay_db = (Path(engine.url.database).resolve() for engine in (store._engine, store._relay_engine))
    assert main_db != relay_db and all(path.is_relative_to(tmp_path) for path in (main_db, relay_db))

    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(opencode_wake_hub, "time", SimpleNamespace(monotonic=lambda: clock.now))
    services = []
    sweep_started = threading.Event()
    due_sweep = RelayService.opencode_sweep_due

    def capture_sweep(service):
        services.append(service)
        sweep_started.set()

    monkeypatch.setattr(RelayService, "opencode_sweep_due", capture_sweep)
    passed_preflight, resume_wait = threading.Event(), threading.Event()
    wait = OpenCodeWakeHub.wait

    async def pause_first_wait(hub, owner, token, timeout):
        assert not passed_preflight.is_set()
        passed_preflight.set()
        assert await asyncio.to_thread(resume_wait.wait, 5)
        return await wait(hub, owner, token, timeout)

    def checked(response):
        assert response.status_code == 200, response.text
        return response.json()

    def wake(chat, operation, **snapshot):
        with relay_admission_clock(store, expected_admissions=1):
            return checked(_wake(client, chat, operation, **snapshot))

    def status(message):
        row, = checked(client.get(f"/relay/messages/{message['message_id']}", params=SCOPE))["deliveries"]
        return row["delivery_id"], row["state"], row["attempts"]

    def pickup(chat, message, payload):
        delivery_id = message["deliveries"][0]["delivery_id"]
        offered = wake(chat, "poll")["wake"]
        assert offered["delivery_id"] == delivery_id
        snapshot = {key: offered[key] for key in ("generation", "delivery_id", "native_input_id")}
        assert wake(chat, "issue", **snapshot)["issue"] == "granted"
        claim, = wake(chat, "context", **snapshot)["deliveries"]
        assert (claim["delivery_id"], claim["attempts"], claim["payload"]) == (delivery_id, 1, payload)
        with relay_admission_clock(store, expected_admissions=1):
            checked(client.post("/relay/deliveries/ack", json={
                **SCOPE, "delivery_id": delivery_id, "claim_token": claim["claim_token"],
            }))
        assert wake(chat, "context", **snapshot)["restored"] is True
        assert status(message) == (delivery_id, "delivered", 1)

    quiet = _setup(client, "quiet", relay_admission_clock=relay_admission_clock, enroll=False)
    sibling = _setup(client, "sibling", relay_admission_clock=relay_admission_clock, enroll=False)
    owner = quiet["owner_id"]
    assert sibling["owner_id"] == owner
    old_token = wake(quiet, "enroll")["wait_token"]
    assert wake(sibling, "enroll")["wait_token"] == old_token
    original = checked(_send(client, quiet, "original", relay_admission_clock=relay_admission_clock))
    assert status(original)[1:] == ("pending", 0)

    def post_wait(token):
        return client.post("/relay/opencode/wake/wait", json={
            "owner_id": owner, "wait_token": token, "timeout_seconds": 1,
        })

    with monkeypatch.context() as gate:
        gate.setattr(OpenCodeWakeHub, "wait", pause_first_wait)
        thread, result = _wait(client, owner, old_token, timeout=1)
        try:
            assert passed_preflight.wait(5)
            assert sweep_started.wait(5), "the authorized wait did not dispatch its sweep"
            clock.now += opencode_wake_hub.PURGE_AFTER_SECONDS + 1
            fresh_token = wake(sibling, "enroll")["wait_token"]
            assert fresh_token != old_token
            sibling_mail = checked(_send(client, sibling, "sibling mail", relay_admission_clock=relay_admission_clock))
            assert post_wait(old_token).status_code == 401  # refused before entering the gated wait
        finally:
            resume_wait.set()
            thread.join(6)
    assert not thread.is_alive()
    assert result["response"].status_code == 401  # passed preflight, refused at parking
    assert checked(post_wait(fresh_token)) == {"endpoint_ids": [sibling["endpoint_id"]]}
    pickup(sibling, sibling_mail, "sibling mail")
    assert status(original)[1:] == ("pending", 0)
    assert wake(quiet, "enroll")["wait_token"] == fresh_token
    service, = services
    assert service._store is store
    assert due_sweep(service) == 1
    assert checked(post_wait(fresh_token)) == {"endpoint_ids": [quiet["endpoint_id"]]}
    pickup(quiet, original, "original")


def test_send_wakes_the_owners_wait_and_a_quiet_owner_reacquires_on_addressed_work(client, monkeypatch, relay_admission_clock):
    base = _setup(client, relay_admission_clock=relay_admission_clock, enroll=False)
    enrolled = _wake(client, base, "enroll")
    token = enrolled.json()["wait_token"]
    _lapse(monkeypatch)  # quiet for longer than the 15 s lease: no renewals happen while idle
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


def _lapse(monkeypatch, seconds=40):
    from storage import sqlite_relay

    real_now = sqlite_relay._now
    later = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    monkeypatch.setattr(sqlite_relay, "_now", lambda value=None: real_now(value) if value is not None else later)


def test_a_quiet_chat_can_pass_to_another_window_and_the_old_owner_is_then_refused(client, monkeypatch, relay_admission_clock):
    base = _setup(client, relay_admission_clock=relay_admission_clock, enroll=False)
    assert _wake(client, base, "enroll").status_code == 200
    rival = {**base, "owner_id": OTHER}
    assert _wake(client, rival, "enroll").status_code == 409  # a live lease still wins
    _send(client, base, "quiet", relay_admission_clock=relay_admission_clock)
    snap = _snapshot(base, _wake(client, base, "poll").json()["wake"])  # a real, current snapshot
    _lapse(monkeypatch)
    expired = _wake(client, base, "issue", **snap)  # only poll reacquires a lapsed lease
    assert expired.status_code == 409 and expired.json() == {"detail": "OpenCode registration is missing or stale"}
    assert _wake(client, rival, "enroll").status_code == 200  # lapsed, nothing unsettled: may pass
    assert _wake(client, base, "poll").status_code == 409  # the replaced owner is refused


@pytest.mark.parametrize("boundary", ["successor", "moved", "detach", "close"])
def test_a_granted_unsettled_native_wake_defers_every_handoff_without_mutation(client, monkeypatch, relay_admission_clock, boundary):
    from storage.sqlite_schema import RelayOpenCodeWakeRecord, RelaySessionRecord

    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, "unsettled", relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    snap = _snapshot(base, wake)
    assert _wake(client, base, "issue", **snap).json()["issue"] == "granted"
    if boundary != "detach":  # a lapsed owner cannot detach at all; the guard covers a live one
        _lapse(monkeypatch)  # the owner went quiet or stopped before `terminal`
    store = client.app.state.pallium_service._storage

    def row():
        with store._relay_session_factory() as db:
            r = db.get(RelayOpenCodeWakeRecord, base["endpoint_id"])
            return (r.owner_id, r.native_location, r.generation, r.delivery_id, r.issued,
                    db.get(RelaySessionRecord, base["endpoint_id"]).state)

    before = row()
    refused = {
        "successor": lambda: _wake(client, {**base, "owner_id": OTHER}, "enroll"),
        "moved": lambda: _wake(client, {**base, "native_location": "C:/work/moved.json"}, "enroll"),
        "detach": lambda: _wake(client, base, "detach"),
        "close": lambda: client.post("/relay/sessions/close", json={
            "runtime": "opencode", "session_ref": base["session_ref"], **SCOPE}),
    }[boundary]()
    assert refused.status_code == 409 and "custody is unresolved" in refused.text
    assert row() == before  # same owner, delivery and native input ID
    # The original owner settles it; then the handoff proceeds.
    assert _wake(client, base, "poll").json()["wake"]["native_input_id"] == wake["native_input_id"]
    assert _wake(client, base, "admitted", **snap).status_code == 200
    assert _wake(client, base, "terminal", **snap, terminal_message_id="msg_handoff_terminal").status_code == 200
    _lapse(monkeypatch, 80)
    if boundary == "successor":
        assert _wake(client, {**base, "owner_id": OTHER}, "enroll").status_code == 200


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


@pytest.fixture
def one_loop_client(client):
    """Serve every request on one event loop, as the real service does (the default test client
    starts a loop per request, and Relay's shared lane limiters cannot wake waiters across loops)."""
    from anyio.from_thread import start_blocking_portal

    with start_blocking_portal(**client.async_backend) as portal:
        client.portal = portal
        try:
            yield client
        finally:
            client.portal = None


@pytest.mark.slow
def test_scale_1000_quiet_chats_run_no_per_chat_sql_and_a_100_chat_burst_stays_bounded(one_loop_client):
    """1,000 enrolled chats across 100 OpenCode instances: quiet waits cost no SQL; a burst wakes each owner."""
    client = one_loop_client
    import time
    from concurrent.futures import ThreadPoolExecutor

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

        # Burst: one message to one chat of each instance. Each hinted owner then runs the real wake
        # (poll, issue, context, ACK, admitted, terminal), 16 at a time, while foreground turns,
        # ACKs and replies keep running.
        held = [_wait(client, owner_id, token, timeout=20) for owner_id, token, _ in owners]
        time.sleep(0.5)
        foreground, errors, stop = [], [], threading.Event()

        def busy_retry(call):
            for _ in range(50):
                response = call()
                if response.status_code != 503:
                    return response
                time.sleep(0.05)
            return response

        def foreground_loop():
            try:
                foreground_cycles()
            except BaseException as error:  # surfaced by the main thread
                errors.append(error)

        def foreground_cycles():
            _turn(client, "fg-a", "codex")
            while not stop.is_set():
                began = time.monotonic()
                assert busy_retry(lambda: client.post("/relay/messages", json={
                    "sender_runtime": "codex", "sender_session_ref": "fg-a", "recipient": "codex:fg-b",
                    "payload": "fg", **SCOPE})).status_code == 200
                for item in _turn(client, "fg-b", "codex")["deliveries"]:
                    assert busy_retry(lambda: client.post("/relay/deliveries/ack", json={
                        "delivery_id": item["delivery_id"], "claim_token": item["claim_token"], **SCOPE})).status_code == 200
                    assert busy_retry(lambda: client.post("/relay/replies", json={
                        "delivery_id": item["delivery_id"], "payload": "fg-reply", **SCOPE})).status_code == 200
                foreground.append(time.monotonic() - began)

        def wake_one(base, n):
            wake = busy_retry(lambda: _wake(client, base, "poll")).json()["wake"]
            snap = _snapshot(base, wake)
            assert busy_retry(lambda: _wake(client, base, "issue", **snap)).json()["issue"] == "granted"
            item = busy_retry(lambda: _wake(client, base, "context", **snap)).json()["deliveries"][0]
            assert busy_retry(lambda: client.post("/relay/deliveries/ack", json={
                "delivery_id": item["delivery_id"], "claim_token": item["claim_token"], **SCOPE})).status_code == 200
            assert busy_retry(lambda: _wake(client, base, "admitted", **snap)).status_code == 200
            assert busy_retry(lambda: _wake(client, base, "terminal", **snap,
                                            terminal_message_id=f"msg_load_terminal_{n}")).status_code == 200
            return wake["delivery_id"]

        _turn(client, "fg-b", "codex")
        fg = threading.Thread(target=foreground_loop, daemon=True)
        fg.start()
        try:
            started = time.monotonic()
            sent = [_send(client, chats[3], "burst").json() for _, _, chats in owners]
            for thread, _ in held:
                thread.join(15)
            assert [out["response"].json() for _, out in held] == [
                {"endpoint_ids": [chats[3]["endpoint_id"]]} for _, _, chats in owners]
            with ThreadPoolExecutor(16) as pool:
                woken = list(pool.map(wake_one, [chats[3] for _, _, chats in owners], range(100)))
            elapsed = time.monotonic() - started
        finally:
            stop.set()
            fg.join(30)
        assert not errors, errors
        assert woken == [m["deliveries"][0]["delivery_id"] for m in sent]
        states = [client.get("/relay/messages/" + m["message_id"], params=SCOPE).json()["deliveries"][0] for m in sent]
        assert all((d["state"], d["attempts"]) == ("delivered", 1) for d in states)  # durable drain
        assert foreground and max(foreground) < 2.0 and elapsed < 60, (len(foreground), max(foreground), elapsed)
        print(f"quiet_sql={quiet} burst_drain_s={elapsed:.2f} foreground_cycles={len(foreground)} "
              f"foreground_max_s={max(foreground):.3f} foreground_median_s={sorted(foreground)[len(foreground) // 2]:.3f}")
    finally:
        event.remove(Engine, "before_cursor_execute", listener)


def test_sweep_pages_past_ineligible_endpoints_and_recovers_after_restart(client, monkeypatch, relay_admission_clock):
    from core.relay import RelayService

    store = client.app.state.pallium_service._storage
    chats = sorted((_setup(client, f"chat-{n}", relay_admission_clock=relay_admission_clock, enroll=False)
                    for n in range(5)), key=lambda base: base["endpoint_id"])
    target = chats[-1]  # last in keyset order: only a continuing cursor reaches it
    for base in chats:
        _send(client, base, "due", relay_admission_clock=relay_admission_clock)  # nobody waits: hints are lost
    page = store.relay_opencode_due_page
    monkeypatch.setattr(store, "relay_opencode_due_page", lambda **kw: page(**{**kw, "limit": 1}))

    def sweeps_until_hinted(service):
        service.opencode_wake_hub.enrolled(target["owner_id"], target["endpoint_id"])
        for n in range(1, 12):
            service.opencode_sweep_due()
            if service.opencode_wake_hub._pending.get(target["owner_id"]):
                return n
        return None

    # One-row pages: sweeps 1-4 hint unenrolled endpoints (dropped); the fifth reaches the target.
    assert sweeps_until_hinted(RelayService(store)) == 5
    assert sweeps_until_hinted(RelayService(store)) == 5  # a restarted service (fresh hub and cursors)


def test_public_scope_move_defers_while_a_granted_wake_is_unsettled(client, relay_admission_clock):
    from storage.sqlite_schema import RelayOpenCodeWakeRecord

    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, "in flight", relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    snap = _snapshot(base, wake)
    assert _wake(client, base, "issue", **snap).json()["issue"] == "granted"
    store = client.app.state.pallium_service._storage

    def row():
        with store._relay_session_factory() as db:
            r = db.get(RelayOpenCodeWakeRecord, base["endpoint_id"])
            return (r.owner_id, r.scope_generation, r.generation, r.delivery_id, r.issued)

    move = {"runtime": "opencode", "session_ref": base["session_ref"], "container_ref": "git:example.test/moved",
            "previous_container_ref": SCOPE["container_ref"], "previous_endpoint_id": base["endpoint_id"],
            "previous_scope_generation": base["scope_generation"]}
    before = row()
    deferred = client.post("/relay/turn", json=move)
    assert deferred.status_code == 409 and "custody is unresolved" in deferred.text
    assert row() == before  # same scope, delivery and native input ID
    assert _wake(client, base, "admitted", **snap).status_code == 200
    assert _wake(client, base, "terminal", **snap, terminal_message_id="msg_move_terminal").status_code == 200
    assert client.post("/relay/turn", json=move).status_code == 200  # settled: the move proceeds


def test_discovery_lists_a_quiet_chat_still_bound_to_this_location(client, monkeypatch, relay_admission_clock):
    from storage import sqlite_relay

    base = _setup(client, relay_admission_clock=relay_admission_clock)  # enrolled at C:/work/session.json
    other = _setup(client, "unbound", relay_admission_clock=relay_admission_clock, enroll=False)
    real_now = sqlite_relay._now
    later = datetime.now(timezone.utc) + timedelta(days=3)  # quiet for longer than the 24 h recent window
    monkeypatch.setattr(sqlite_relay, "_now", lambda value=None: real_now(value) if value is not None else later)
    query = {**SCOPE, "runtime": "opencode"}
    assert client.get("/relay/sessions", params=query).json() == []
    listed = client.get("/relay/sessions", params={**query, "native_location": base["native_location"]}).json()
    assert [row["endpoint_id"] for row in listed] == [base["endpoint_id"]]
    assert other["endpoint_id"] not in {row["endpoint_id"] for row in listed}


def test_hub_purge_runs_on_the_notify_path_and_frees_abandoned_hint_slots(monkeypatch):
    from core import opencode_wake_hub

    hub = OpenCodeWakeHub()
    monkeypatch.setattr(opencode_wake_hub, "MAX_PENDING", 2)
    for n in range(2):
        hub.enrolled("gone", f"relay-session-g{n}")
    hub.notify(["relay-session-g0", "relay-session-g1"])  # the host exits with a full hint queue
    hub.enrolled("live", "relay-session-live")
    hub.notify(["relay-session-live"])
    assert hub._hints == 2  # full: dropped
    monkeypatch.setattr(opencode_wake_hub, "PURGE_AFTER_SECONDS", -1.0)
    hub._next_purge = 0.0
    hub._seen["live"] = float("inf")  # keep the live owner out of this purge
    hub.notify(["relay-session-live"])  # no enrollment needed: notify purges, then accepts the hint
    assert hub._hints == 1 and hub._pending["live"] == {"relay-session-live"}


def test_enroll_and_detach_publish_to_the_hub_in_commit_order(client, monkeypatch, relay_admission_clock):
    from core.relay import RelayService

    store = client.app.state.pallium_service._storage
    base = _setup(client, relay_admission_clock=relay_admission_clock, enroll=False)
    service = RelayService(store)
    request = {key: base[key] for key in ("container_ref", "session_ref", "endpoint_id", "scope_generation",
                                          "native_location", "owner_id")}
    service.opencode_wake(operation="enroll", **request)
    original = store.relay_opencode_wake
    committed, resume = threading.Event(), threading.Event()

    def slow_detach(**kw):
        result = original(**kw)
        if kw["operation"] == "detach":
            committed.set()
            resume.wait(5)  # committed, not yet published
        return result

    monkeypatch.setattr(store, "relay_opencode_wake", slow_detach)
    detach = threading.Thread(target=lambda: service.opencode_wake(operation="detach", **request))
    detach.start()
    assert committed.wait(5)
    enroll = threading.Thread(target=lambda: service.opencode_wake(operation="enroll", **request))
    enroll.start()
    enroll.join(0.3)
    assert enroll.is_alive()  # the newer enrollment waits for the older publication
    resume.set()
    detach.join(5)
    enroll.join(5)
    assert service.opencode_wake_hub._owner_of.get(base["endpoint_id"]) == base["owner_id"]


def test_hub_wait_purges_before_checking_the_owner(monkeypatch):
    from core import opencode_wake_hub

    hub = OpenCodeWakeHub()
    token = hub.enrolled("stale", "relay-session-s")
    monkeypatch.setattr(opencode_wake_hub, "PURGE_AFTER_SECONDS", -1.0)
    hub._next_purge = 0.0  # the owner is now purge-eligible, but nothing has purged it yet
    assert asyncio.run(hub.wait("stale", token, 1)) is None  # refused at once, not parked
    assert "stale" not in hub._waiting and "stale" not in hub._endpoints


def test_a_successor_settles_a_drained_granted_wake_only_with_exact_native_proof(client, monkeypatch, relay_admission_clock):
    """Plugin reload: a new owner ID inherits a granted wake whose input already drained to its terminal record."""
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, "drained", relay_admission_clock=relay_admission_clock)
    snap = _snapshot(base, _wake(client, base, "poll").json()["wake"])
    assert _wake(client, base, "issue", **snap).json()["issue"] == "granted"
    rival = {**base, "owner_id": OTHER}
    proof = {key: snap[key] for key in ("generation", "delivery_id", "native_input_id")}
    proof["terminal_message_id"] = "msg_successor_terminal"
    assert _wake(client, base, "poll").status_code == 200  # renew the original lease
    live = _wake(client, rival, "enroll", **proof)
    assert live.status_code == 409 and "live native owner" in live.text  # proof never overrides a live lease
    _lapse(monkeypatch)
    refused = [
        _wake(client, rival, "enroll"),  # no proof
        _wake(client, rival, "enroll", **{**proof, "terminal_message_id": snap["native_input_id"]}),  # not distinct
        _wake(client, rival, "enroll", **{**proof, "generation": snap["generation"] + 1}),  # stale snapshot
        _wake(client, {**rival, "native_location": "C:/work/moved.json"}, "enroll", **proof),  # a move keeps custody
    ]
    assert [r.status_code for r in refused] == [409] * 4, [r.text for r in refused]
    assert "custody is unresolved" in refused[0].text and "custody is unresolved" in refused[3].text
    settled = _wake(client, rival, "enroll", **proof)
    assert settled.status_code == 200, settled.text
    assert settled.json()["wake"]["terminal"] is True and settled.json()["wake"]["generation"] == snap["generation"]
    assert _wake(client, base, "poll").status_code == 409  # the replaced owner is refused
    assert _wake(client, rival, "enroll").status_code == 200  # plain re-enroll after settlement


def test_enroll_settlement_proof_must_be_complete(client, relay_admission_clock):
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    partial = _wake(client, base, "enroll", terminal_message_id="msg_successor_terminal")
    assert partial.status_code == 422, partial.text
    snapshot_only = _wake(client, base, "enroll", generation=1, delivery_id="relay-delivery-" + "a" * 32,
                          native_input_id="msg_pallium_x_1")
    assert snapshot_only.status_code == 422, snapshot_only.text
