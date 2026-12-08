from __future__ import annotations

from datetime import datetime, timedelta, timezone

import contextlib

import pytest
from fastapi.testclient import TestClient


SCOPE = {"container_ref": "git:example.test/team/relay"}


def _turn(client, session="native", runtime="opencode"):
    response = client.post("/relay/turn", json={"runtime": runtime, "session_ref": session, **SCOPE})
    assert response.status_code == 200, response.text
    return response.json()


def _wake(client, base, operation, **extra):
    body = {**base, "operation": operation, **extra}
    return client.post("/relay/opencode/wake", json=body)


def _setup(client, session="native", location="C:/work/session.json", relay_admission_clock=None, *, enroll=True):
    if relay_admission_clock is None:
        turn = _turn(client, session)
    else:
        store = client.app.state.pallium_service._storage
        with relay_admission_clock(store, expected_admissions=1):
            turn = _turn(client, session)
    base = {
        **SCOPE,
        "session_ref": session,
        "endpoint_id": turn["session"]["endpoint_id"],
        "scope_generation": turn["session"]["scope_generation"],
        "native_location": location,
        "owner_id": "opencode-owner-0123456789abcdef0123456789abcdef",
    }
    if enroll:
        enrolled = _wake(client, base, "enroll")
        assert enrolled.status_code == 200, enrolled.text
    return base


def _send(client, base, payload="hello", expires_in_seconds=86400, relay_admission_clock=None):
    if relay_admission_clock is None:
        _turn(client, "sender", "codex")
    else:
        store = client.app.state.pallium_service._storage
        with relay_admission_clock(store, expected_admissions=1):
            _turn(client, "sender", "codex")
    return client.post("/relay/messages", json={
        "sender_runtime": "codex", "sender_session_ref": "sender",
        "recipient": "opencode:" + base["session_ref"], "payload": payload, "expires_in_seconds": expires_in_seconds, **SCOPE,
    })


def _snapshot(base, wake):
    return {**base, "generation": wake["generation"], "delivery_id": wake["delivery_id"],
            "native_input_id": wake["native_input_id"]}


def _activation(client, base):
    rows = client.get("/relay/sessions", params={**SCOPE, "runtime": "opencode"}).json()
    return next(row["activation"] for row in rows if row["endpoint_id"] == base["endpoint_id"])


@pytest.mark.parametrize("competing", [None, "claim", "ack"])
@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_first_context_guard_after_real_writer_refusal(client, relay_admission_clock, competing):
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    anchor = _send(client, base, "anchor", relay_admission_clock=relay_admission_clock).json()
    sibling = _send(client, base, "sibling", relay_admission_clock=relay_admission_clock).json()
    anchor_id = anchor["deliveries"][0]["delivery_id"]
    wake = _wake(client, base, "poll").json()["wake"]
    assert wake["delivery_id"] == anchor_id
    exact = _snapshot(base, wake)
    store = client.app.state.pallium_service._storage

    def state(message):
        row, = client.get("/relay/messages/" + message["message_id"], params=SCOPE).json()["deliveries"]
        return row

    def ack(delivery):
        response = client.post("/relay/deliveries/ack", json={
            **SCOPE, "delivery_id": delivery["delivery_id"], "claim_token": delivery["claim_token"],
        })
        assert response.status_code == 200, response.text

    with store._begin_relay_immediate():
        refused = _wake(client, base, "context", **exact, max_messages=3)
        assert refused.status_code == 503
        assert refused.json() == {"detail": {"code": "relay_busy", "retryable": True}}
        assert refused.headers["Retry-After"] == "1"
        for message in (anchor, sibling):
            row = state(message)
            assert (row["state"], row["attempts"], row["claim_token"]) == ("pending", 0, None)

    if competing:
        won = _wake(client, base, "context", **exact)
        assert won.status_code == 200, won.text
        if competing == "ack":
            ack(won.json()["deliveries"][0])
        before = [state(message) for message in (anchor, sibling)]
        retry = _wake(client, base, "context", **exact, max_messages=3, require_unclaimed=True)
        assert retry.status_code == 409
        assert retry.json() == {"detail": "OpenCode wake anchor is not unclaimed"}
        assert [state(message) for message in (anchor, sibling)] == before
    else:
        retry = _wake(client, base, "context", **exact, max_messages=3, require_unclaimed=True)
        assert retry.status_code == 200, retry.text
        result = retry.json()
        claimed = result["deliveries"][0]
        assert not result["restored"] and result["wake"] == wake
        assert (claimed["delivery_id"], claimed["state"], claimed["attempts"]) == (anchor_id, "claimed", 1)
        ack(claimed)
        assert (state(anchor)["state"], state(anchor)["attempts"]) == ("delivered", 1)


@pytest.mark.parametrize("fault", ["runner", "callback"])
@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_first_context_guard_rejects_committed_claim(request, monkeypatch, relay_admission_clock, fault):
    from app import dependencies
    from core.errors import ImmediateTransactionBusyError

    create_router = dependencies.create_router
    submissions = None

    def observe_router(service, **kwargs):
        runner = kwargs["relay_runner"]
        project = kwargs["relay_activation_callback"]

        async def run(operation):
            nonlocal submissions
            if submissions is not None:
                submissions += 1
                if fault == "runner" and submissions == 2:
                    raise ImmediateTransactionBusyError("isolated projection runner refusal")
            return await runner(operation)

        def callback(row):
            if fault == "callback" and submissions is not None:
                raise ImmediateTransactionBusyError("isolated projection callback refusal")
            return project(row)

        return create_router(service, **{**kwargs, "relay_runner": run, "relay_activation_callback": callback})

    monkeypatch.setattr(dependencies, "create_router", observe_router)
    client = request.getfixturevalue("client")
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    anchor = _send(client, base, "anchor", relay_admission_clock=relay_admission_clock).json()
    sibling = _send(client, base, "sibling", relay_admission_clock=relay_admission_clock).json()
    wake = _wake(client, base, "poll").json()["wake"]
    assert wake["delivery_id"] == anchor["deliveries"][0]["delivery_id"]
    exact = _snapshot(base, wake)
    submissions = 0
    first = _wake(client, base, "context", **exact, max_messages=1)
    assert submissions == 2
    submissions = None
    if fault == "runner":
        assert first.status_code == 503 and first.headers["Retry-After"] == "1"
        assert first.json() == {"detail": {"code": "relay_busy", "retryable": True}}
    else:
        assert first.status_code == 200 and first.json()["session"]["activation"] is None
        assert first.json()["deliveries"][0]["attempts"] == 1

    def state(message):
        row, = client.get("/relay/messages/" + message["message_id"], params=SCOPE).json()["deliveries"]
        return row

    claimed, waiting = state(anchor), state(sibling)
    assert (claimed["state"], claimed["attempts"]) == ("claimed", 1)
    assert (waiting["state"], waiting["attempts"]) == ("pending", 0)
    retry = _wake(client, base, "context", **exact, max_messages=1, require_unclaimed=True)
    assert retry.status_code == 409
    assert retry.json() == {"detail": "OpenCode wake anchor is not unclaimed"}
    assert [state(anchor), state(sibling)] == [claimed, waiting]


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_first_context_guard_requires_snapshot_from_direct_service(client, relay_admission_clock):
    from core.relay import RelayConflictError, RelayService
    from storage.sqlite_schema import RelayOpenCodeWakeRecord

    base = _setup(client, relay_admission_clock=relay_admission_clock)
    anchor = _send(client, base, "anchor", relay_admission_clock=relay_admission_clock).json()
    wake = _wake(client, base, "poll").json()["wake"]
    assert wake["delivery_id"] == anchor["deliveries"][0]["delivery_id"]
    other = _send(client, base, "other", relay_admission_clock=relay_admission_clock).json()
    sibling = _send(client, base, "sibling", relay_admission_clock=relay_admission_clock).json()
    store = client.app.state.pallium_service._storage

    def snapshot():
        rows = [client.get("/relay/messages/" + item["message_id"], params=SCOPE).json()["deliveries"][0]
                for item in (anchor, other, sibling)]
        with store._relay_session_factory() as db:
            row = db.get(RelayOpenCodeWakeRecord, base["endpoint_id"])
            reservation = tuple(getattr(row, column.key) for column in row.__table__.columns)
        return reservation, rows

    before = snapshot()
    assert all((row["state"], row["attempts"], row["claim_token"]) == ("pending", 0, None)
               for row in before[1])
    with pytest.raises(RelayConflictError) as refused:
        RelayService(store).opencode_wake(
            **base, operation="context", require_unclaimed=True, max_messages=3,
            delivery_id=other["deliveries"][0]["delivery_id"],
        )
    assert str(refused.value) == "OpenCode native wake snapshot is stale"
    assert snapshot() == before


@pytest.mark.parametrize("guard", [False, None, "true", 1, 1.0])
def test_first_context_guard_requires_literal_true(client, guard):
    base = _setup(client)
    exact = {**base, "generation": 1, "delivery_id": "relay-delivery-" + "a" * 32,
             "native_input_id": "msg_valid"}
    refused = _wake(client, base, "context", **exact, require_unclaimed=guard)
    assert refused.status_code == 422
    assert _wake(client, base, "poll", require_unclaimed=True).status_code == 422


@pytest.mark.parametrize("boundary", ["message", "owner", "residual-lease", "terminal", "stale"])
@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_first_context_guard_checks_written_state_at_acquisition(client, monkeypatch, relay_admission_clock, boundary):
    from contextlib import contextmanager
    from storage import sqlite_relay
    from storage.sqlite_schema import RelayDeliveryRecord

    now = datetime.now(timezone.utc)
    clock = [now]
    real_now = sqlite_relay._now
    monkeypatch.setattr(sqlite_relay, "_now", lambda value=None: real_now(value) if value is not None else clock[0])
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    # Extend owner life past message TTL for the message-only boundary.
    sent = _send(client, base, expires_in_seconds=60, relay_admission_clock=relay_admission_clock).json()
    clock[0] += timedelta(seconds=30 if boundary == "owner" else 55)
    assert _wake(client, base, "enroll").status_code == 200
    wake = _wake(client, base, "poll").json()["wake"]
    path = "/relay/messages/" + sent["message_id"]
    exact = _snapshot(base, wake)
    sibling = _send(client, base, "sibling", relay_admission_clock=relay_admission_clock).json()
    sibling_path = "/relay/messages/" + sibling["message_id"]
    sibling_before, = client.get(sibling_path, params=SCOPE).json()["deliveries"]
    if boundary == "terminal":
        assert _wake(client, base, "terminal", **exact, terminal_message_id="msg_guard_terminal").status_code == 200
    if boundary == "stale":
        exact["native_input_id"] = "msg_stale_snapshot"
    store = client.app.state.pallium_service._storage
    begin = store._begin_relay_immediate
    if boundary == "residual-lease":
        with begin() as db:
            db.get(RelayDeliveryRecord, wake["delivery_id"]).lease_expires_at = clock[0] + timedelta(seconds=30)

    @contextmanager
    def decide_at_boundary():
        with begin() as db:
            if boundary in {"message", "owner"}:
                clock[0] = now + timedelta(seconds=60 if boundary == "message" else 45)
            yield db

    before = client.get(path, params=SCOPE).json()["deliveries"]
    monkeypatch.setattr(store, "_begin_relay_immediate", decide_at_boundary)
    retry = _wake(client, base, "context", **exact, max_messages=3, require_unclaimed=True)
    assert retry.status_code == 409
    expected = {
        "owner": "OpenCode registration is missing or stale",
        "stale": "OpenCode native wake snapshot is stale",
    }.get(boundary, "OpenCode wake anchor is not unclaimed")
    assert retry.json() == {"detail": expected}
    with store._relay_session_factory() as db:
        row = db.get(RelayDeliveryRecord, wake["delivery_id"])
        assert row.state == "pending" and row.attempts == 0 and row.claim_token is None
        if boundary == "residual-lease":
            assert real_now(row.lease_expires_at) == clock[0] + timedelta(seconds=30)
    if boundary == "residual-lease":
        assert client.get(path, params=SCOPE).json()["deliveries"] == before
    sibling_after, = client.get(sibling_path, params=SCOPE).json()["deliveries"]
    # Owner expiry changes the projected availability, not the delivery.
    sibling_before.pop("activation")
    sibling_after.pop("activation")
    assert sibling_after == sibling_before


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
@pytest.mark.parametrize("pending", [False, True], ids=["idle", "pending"])
def test_poll_activation_opt_out_preserves_poll_contract(request, monkeypatch, relay_admission_clock, pending):
    from app import dependencies
    from storage import sqlite_relay
    from storage.sqlite_schema import RelayOpenCodeWakeRecord, RelaySessionRecord

    events = []
    create_router = dependencies.create_router

    def observe_router(service, **kwargs):
        wake_runner = kwargs["relay_wake_runner"]
        relay_runner = kwargs["relay_runner"]
        project = kwargs["relay_activation_callback"]

        async def wake(operation):
            events.append("wake admission")
            return await wake_runner(operation)

        async def relay(operation):
            events.append("ordinary admission")
            return await relay_runner(operation)

        def activation(row):
            events.append("projection")
            return project(row)

        return create_router(service, **{
            **kwargs, "relay_wake_runner": wake, "relay_runner": relay,
            "relay_activation_callback": activation,
        })

    monkeypatch.setattr(dependencies, "create_router", observe_router)
    client = request.getfixturevalue("client")
    store = client.app.state.pallium_service._storage
    path = "/relay/opencode/wake"
    started = datetime.now(timezone.utc)
    clock = [started]
    real_now = sqlite_relay._now
    monkeypatch.setattr(sqlite_relay, "_now", lambda value=None: real_now(value) if value is not None else clock[0])
    baseline = None
    for name in (None, "true", "False", "false"):
        clock[0] = started
        base = _setup(client, session=f"native-{name}", relay_admission_clock=relay_admission_clock)
        message = _send(client, base, relay_admission_clock=relay_admission_clock).json() if pending else None
        delivery_id = message["deliveries"][0]["delivery_id"] if pending else None
        clock[0] += timedelta(seconds=5)
        params = {} if name is None else {"include_activation": name}
        events.clear()
        with relay_admission_clock(store, expected_admissions=1):
            response = client.post(path, params=params, json={**base, "operation": "poll"})
        assert response.status_code == 200, response.text
        expected = ["wake admission"] if name == "false" else ["wake admission", "wake admission", "projection"]
        assert events == expected
        result = response.json()
        session = result["session"]
        assert session["endpoint_id"] == base["endpoint_id"] and session["session_ref"] == base["session_ref"]
        get_activation = _activation(client, base)
        assert get_activation["behavior"] == "busy_queue"
        assert session.pop("activation") == (None if name == "false" else get_activation)
        assert real_now(datetime.fromisoformat(session["last_seen_at"])) == clock[0]
        with store._relay_session_factory() as db:
            row = db.get(RelayOpenCodeWakeRecord, base["endpoint_id"])
            assert row.owner_id == base["owner_id"]
            assert real_now(row.owner_expires_at) == clock[0] + timedelta(seconds=15)
            registered = db.get(RelaySessionRecord, base["endpoint_id"])
            assert real_now(registered.last_seen_at) == clock[0]
            assert (row.delivery_id, row.generation, row.admitted, row.terminal, row.claim_attempts) == (
                delivery_id, int(pending), 0, 0, None,
            )
            if pending:
                assert result["wake"]["native_input_id"] == store._opencode_native_id(row)

        if pending:
            assert result["wake"]["delivery_id"] == delivery_id
            message_path = "/relay/messages/" + message["message_id"]
            queued, = client.get(message_path, params=SCOPE).json()["deliveries"]
            assert (queued["state"], queued["attempts"], queued["claim_token"]) == ("pending", 0, None)
            context = _wake(client, base, "context", **_snapshot(base, result["wake"]))
            assert context.status_code == 200, context.text
            claimed, = context.json()["deliveries"]
            assert (claimed["delivery_id"], claimed["state"], claimed["attempts"]) == (delivery_id, "claimed", 1)
            ack = client.post("/relay/deliveries/ack", json={
                "delivery_id": delivery_id, "claim_token": claimed["claim_token"], **SCOPE,
            })
            assert ack.status_code == 200, ack.text
            settled, = client.get(message_path, params=SCOPE).json()["deliveries"]
            assert (settled["state"], settled["attempts"]) == ("delivered", 1)
            result["wake"].update(delivery_id="delivery", native_input_id="native input")
        else:
            assert result["wake"] is None

        session.update(endpoint_id="endpoint", session_ref="session")
        if baseline is None:
            baseline = result
        else:
            assert result == baseline


def test_poll_activation_query_preserves_body_validation_and_non_poll_projection(client):
    base = _setup(client, enroll=False)
    path = "/relay/opencode/wake?include_activation=false"
    enroll = client.post(path, json={**base, "operation": "enroll"})
    assert enroll.status_code == 200 and enroll.json()["session"]["activation"]["behavior"] == "busy_queue"
    assert _wake(client, base, "poll", include_activation=False).status_code == 422

    wrong_owner = {**base, "owner_id": "opencode-owner-" + "f" * 32}
    for operation in ("poll", "detach"):
        default = _wake(client, wrong_owner, operation)
        opt_out = client.post(path, json={**wrong_owner, "operation": operation})
        assert default.status_code == opt_out.status_code == 409
        assert default.json() == opt_out.json()

    detach = client.post(path, json={**base, "operation": "detach"})
    assert detach.status_code == 200 and detach.json()["session"]["activation"]["behavior"] == "passive"


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_context_batch_loss_restores_only_anchor_then_collects_expired_sibling(
    client, monkeypatch, relay_admission_clock,
):
    import storage.sqlite_relay as sqlite_relay

    real_now = sqlite_relay._now
    clock = [datetime.now(timezone.utc)]
    monkeypatch.setattr(sqlite_relay, "_now", lambda value=None: real_now(value) if value is not None else clock[0])
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    anchor = _send(client, base, payload="anchor", relay_admission_clock=relay_admission_clock).json()
    clock[0] += timedelta(seconds=1)
    sibling = _send(client, base, payload="sibling", relay_admission_clock=relay_admission_clock).json()
    wake = _wake(client, base, "poll").json()["wake"]
    assert wake["delivery_id"] == anchor["deliveries"][0]["delivery_id"]
    snap = _snapshot(base, wake)
    assert _wake(client, base, "poll", max_messages=1).status_code == 422
    assert _wake(client, base, "context", **snap, max_messages=True).status_code == 422
    result = _wake(client, base, "context", **snap, max_messages=3)
    assert result.status_code == 200, result.text
    first, second = result.json()["deliveries"]
    assert [first["message_id"], second["message_id"]] == [anchor["message_id"], sibling["message_id"]]
    repeated = _wake(client, base, "context", **snap, max_messages=3).json()
    recovered_anchor, = repeated["deliveries"]
    assert repeated["wake"]["generation"] == wake["generation"]
    assert repeated["remaining_count"] == 0
    assert recovered_anchor["claim_token"] == first["claim_token"]
    assert recovered_anchor["attempts"] == first["attempts"] == 1
    ack = client.post("/relay/deliveries/ack", json={
        "delivery_id": first["delivery_id"], "claim_token": first["claim_token"], **SCOPE,
    })
    assert ack.status_code == 200, ack.text
    assert _wake(client, base, "terminal", **snap, terminal_message_id="msg_terminal_anchor").status_code == 200
    clock[0] += timedelta(seconds=61)
    store = client.app.state.pallium_service._storage
    with relay_admission_clock(store, expected_admissions=1):
        recovered, = _turn(client)["deliveries"]
    assert recovered["delivery_id"] == second["delivery_id"] and recovered["attempts"] == 2
    assert recovered["claim_token"] != second["claim_token"]
    ack = client.post("/relay/deliveries/ack", json={
        "delivery_id": recovered["delivery_id"], "claim_token": recovered["claim_token"], **SCOPE,
    })
    assert ack.status_code == 200, ack.text
    assert client.get("/relay/messages/" + sibling["message_id"], params=SCOPE).json()["deliveries"][0]["state"] == "delivered"


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_idle_then_pending_backlog_is_drained_one_at_a_time(client, relay_admission_clock):
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    assert _activation(client, base)["behavior"] == "busy_queue"
    idle = _wake(client, base, "poll").json()
    assert idle["wake"] is None
    sent = [_send(client, base, str(i), relay_admission_clock=relay_admission_clock).json() for i in range(4)]
    for index, message in enumerate(sent):
        wake = _wake(client, base, "poll").json()["wake"]
        assert wake["delivery_id"] == message["deliveries"][0]["delivery_id"]
        snap = _snapshot(base, wake)
        context = _wake(client, base, "context", **snap)
        assert context.status_code == 200, context.text
        delivery = context.json()["deliveries"][0]
        assert delivery["message_id"] == message["message_id"]
        ack = client.post("/relay/deliveries/ack", json={
            "delivery_id": delivery["delivery_id"], "claim_token": delivery["claim_token"], **SCOPE,
        })
        assert ack.status_code == 200, ack.text
        terminal = _wake(client, base, "terminal", **snap, terminal_message_id=f"msg_terminal_{index}")
        assert terminal.status_code == 200, terminal.text
        assert terminal.json()["wake"]["delivery_id"] == wake["delivery_id"]
    assert _wake(client, base, "poll").json()["wake"] is None


@pytest.mark.parametrize("original_state", ["delivered", "pending", "claimed", "expired"])
@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_activation_settlement_preserves_original_authority_before_backlog(
    client, monkeypatch, relay_admission_clock, original_state,
):
    """HTTP contract after plugin-proven settlement; HTTP does not prove native correlation."""
    from types import SimpleNamespace

    import core.relay as relay_module
    import storage.sqlite_relay as sqlite_relay

    real_now = sqlite_relay._now
    clock = [real_now()]
    monkeypatch.setattr(sqlite_relay, "_now", lambda value=None: real_now(value) if value is not None else clock[0])
    monkeypatch.setattr(relay_module, "datetime", SimpleNamespace(now=lambda _tz: clock[0]))
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    original = _send(client, base, "original_שלום", expires_in_seconds=60 if original_state == "expired" else 86400,
                     relay_admission_clock=relay_admission_clock).json()
    wake = _wake(client, base, "poll").json()["wake"]
    snap = _snapshot(base, wake)
    assert _wake(client, base, "admitted", **snap).status_code == 200

    def status(message):
        response = client.get("/relay/messages/" + message["message_id"], params=SCOPE)
        assert response.status_code == 200, response.text
        return response.json()["deliveries"][0]

    def attach_and_ack(binding):
        response = _wake(client, base, "context", **binding)
        assert response.status_code == 200, response.text
        delivery, = response.json()["deliveries"]
        ack = client.post("/relay/deliveries/ack", json={**SCOPE,
            "delivery_id": delivery["delivery_id"], "claim_token": delivery["claim_token"]})
        assert ack.status_code == 200, ack.text
        return delivery

    if original_state == "delivered":
        attach_and_ack(snap)
    elif original_state == "claimed":
        assert _wake(client, base, "context", **snap).status_code == 200
    backlog = []
    for index in range(4):
        clock[0] += timedelta(seconds=1)
        backlog.append(_send(client, base, f"backlog_{index}_界", relay_admission_clock=relay_admission_clock).json())
    renewed = _wake(client, base, "poll")
    assert renewed.status_code == 200, renewed.text
    assert renewed.json()["wake"] == {**wake, "admitted": True}
    if original_state == "expired":
        assert status(original)["state"] == "pending"
    # Admission, ACK, live/expired claims and time alone never retire the anchor.
    for _ in range(5):
        clock[0] += timedelta(seconds=12)
        held = _wake(client, base, "poll")
        assert held.status_code == 200, held.text
        assert held.json()["wake"] == {**wake, "admitted": True}
        if original_state != "expired":
            break
    terminal = _wake(client, base, "terminal", **snap, terminal_message_id="msg_coalesced_outcome")
    assert terminal.status_code == 200, terminal.text
    assert terminal.json()["wake"]["terminal"] is True
    # A committed response loss reconciles idempotently at the existing operation.
    repeated = _wake(client, base, "terminal", **snap, terminal_message_id="msg_coalesced_outcome")
    assert repeated.status_code == 200 and repeated.json()["wake"] == terminal.json()["wake"]
    if original_state in ("pending", "claimed"):
        if original_state == "claimed":
            assert _wake(client, base, "poll").json()["wake"] == terminal.json()["wake"]
            assert status(original)["state"] == "claimed"
            for _ in range(4):
                clock[0] += timedelta(seconds=12)
                assert _wake(client, base, "poll").status_code == 200
        clock[0] += timedelta(seconds=3)
        retried = _wake(client, base, "poll").json()["wake"]
        assert retried["delivery_id"] == wake["delivery_id"]
        assert retried["generation"] == wake["generation"] + 1
        assert retried["native_input_id"] != wake["native_input_id"]
        snap = _snapshot(base, retried)
        recovered = attach_and_ack(snap)
        assert recovered["attempts"] == (2 if original_state == "claimed" else 1)
        assert _wake(client, base, "terminal", **snap, terminal_message_id="msg_original_retry_done").status_code == 200
    assert status(original)["state"] == ("expired" if original_state == "expired" else "delivered")
    assert status(original)["attempts"] == (0 if original_state == "expired" else 2 if original_state == "claimed" else 1)
    native_ids = {wake["native_input_id"], snap["native_input_id"]}
    for index, message in enumerate(backlog):
        selected = _wake(client, base, "poll").json()["wake"]
        assert selected["delivery_id"] == message["deliveries"][0]["delivery_id"]
        assert selected["native_input_id"] not in native_ids
        native_ids.add(selected["native_input_id"])
        binding = _snapshot(base, selected)
        assert attach_and_ack(binding)["message_id"] == message["message_id"]
        assert _wake(client, base, "terminal", **binding, terminal_message_id=f"msg_backlog_done_{index}").status_code == 200
        assert status(message)["state"] == "delivered" and status(message)["attempts"] == 1
    assert _wake(client, base, "poll").json()["wake"] is None


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_admit_terminal_retains_anchor_until_poll_then_retries(client, monkeypatch, relay_admission_clock):
    import storage.sqlite_relay as sqlite_relay

    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    snap = _snapshot(base, wake)
    assert _wake(client, base, "admitted", **snap).status_code == 200
    terminal = _wake(client, base, "terminal", **snap, terminal_message_id="msg_terminal_1")
    assert terminal.status_code == 200, terminal.text
    assert terminal.json()["wake"]["delivery_id"] == wake["delivery_id"]
    real_now = sqlite_relay._now
    clock = [datetime.now(timezone.utc)]
    monkeypatch.setattr(sqlite_relay, "_now", lambda value=None: real_now(value) if value is not None else clock[0])
    clock[0] += timedelta(seconds=3)
    assert _wake(client, base, "poll").json()["wake"]["generation"] == wake["generation"] + 1


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_terminal_before_claim_suppresses_context_until_poll_rotates(client, monkeypatch, relay_admission_clock):
    import storage.sqlite_relay as sqlite_relay

    base = _setup(client, relay_admission_clock=relay_admission_clock)
    sent = _send(client, base, relay_admission_clock=relay_admission_clock).json()
    wake = _wake(client, base, "poll").json()["wake"]
    snap = _snapshot(base, wake)
    terminal = _wake(client, base, "terminal", **snap, terminal_message_id="msg_terminal_unclaimed")
    assert terminal.status_code == 200, terminal.text
    blocked = _wake(client, base, "context", **snap)
    assert blocked.status_code == 200, blocked.text
    assert blocked.json()["deliveries"] == []
    assert client.get("/relay/messages/" + sent["message_id"], params=SCOPE).json()["deliveries"][0]["state"] == "pending"
    real_now = sqlite_relay._now
    clock = [datetime.now(timezone.utc)]
    monkeypatch.setattr(sqlite_relay, "_now", lambda value=None: real_now(value) if value is not None else clock[0])
    clock[0] += timedelta(seconds=3)
    rotated = _wake(client, base, "poll").json()["wake"]
    assert rotated["generation"] == wake["generation"] + 1
    assert rotated["delivery_id"] == wake["delivery_id"]


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_context_exact_claim_ack_and_response_loss_are_idempotent(client, monkeypatch, relay_admission_clock):
    from threading import local

    from sqlalchemy import event

    store = client.app.state.pallium_service._storage
    original_binding = store._opencode_binding
    active = local()
    select_counts = []

    def count_binding(*args, **kwargs):
        active.selects = 0
        try:
            return original_binding(*args, **kwargs)
        finally:
            select_counts.append(active.selects)
            del active.selects

    def observe(_conn, _cursor, statement, _parameters, _context, _executemany):
        if hasattr(active, "selects") and statement.lstrip().upper().startswith("SELECT"):
            active.selects += 1

    monkeypatch.setattr(store, "_opencode_binding", count_binding)
    event.listen(store._relay_engine, "before_cursor_execute", observe)
    try:
        base = _setup(client, relay_admission_clock=relay_admission_clock, enroll=False)
        missing = _wake(client, base, "poll")
        assert missing.status_code == 409, missing.text
        assert missing.json()["detail"] == "OpenCode registration is missing or stale"
        enrolled = _wake(client, base, "enroll")
        assert enrolled.status_code == 200, enrolled.text
        sent = _send(client, base, relay_admission_clock=relay_admission_clock).json()
        wake = _wake(client, base, "poll").json()["wake"]
        snap = _snapshot(base, wake)
        stale = _wake(client, base, "context", **{**snap, "native_input_id": "msg_wrong_snapshot"})
        assert stale.status_code == 409, stale.text
        assert stale.json()["detail"] == "OpenCode native wake snapshot is stale"
        claimed = _wake(client, base, "context", **snap)
        assert claimed.status_code == 200, claimed.text
        assert claimed.json()["deliveries"][0]["delivery_id"] == wake["delivery_id"]
        delivery = claimed.json()["deliveries"][0]
        ack = client.post("/relay/deliveries/ack", json={"delivery_id": delivery["delivery_id"], "claim_token": delivery["claim_token"], **SCOPE})
        assert ack.status_code == 200, ack.text
        restored = _wake(client, base, "context", **snap)
        assert restored.status_code == 200, restored.text
        assert restored.json()["restored"] is True
        assert _wake(client, base, "context", **snap).json()["restored"] is True
        assert client.get("/relay/messages/" + sent["message_id"], params=SCOPE).json()["deliveries"][0]["state"] == "delivered"
    finally:
        event.remove(store._relay_engine, "before_cursor_execute", observe)
    assert select_counts == [1] * 7


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
@pytest.mark.parametrize("alphabet", ["ascii", "unicode"])
@pytest.mark.parametrize("truncated", [False, True], ids=["full", "prefix"])
@pytest.mark.parametrize("attempt", [1, 2], ids=["first", "redelivery"])
@pytest.mark.parametrize("acked", [False, True], ids=["claimed", "acked"])
def test_context_restore_preserves_exact_envelope_budget(
    client, monkeypatch, relay_admission_clock, alphabet, truncated, attempt, acked,
):
    from integrations.codex.hooks.common import format_relay
    import storage.sqlite_relay as sqlite_relay

    real_now = sqlite_relay._now
    clock = [real_now()]
    monkeypatch.setattr(sqlite_relay, "_now", lambda value=None: real_now(value) if value is not None else clock[0])
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    unit = "x" if alphabet == "ascii" else "界😀"
    payload = unit * (3000 if truncated else 4)
    sent = _send(client, base, payload, relay_admission_clock=relay_admission_clock)
    assert sent.status_code == 200, sent.text
    message = sent.json()
    wake = _wake(client, base, "poll").json()["wake"]
    snap = _snapshot(base, wake)
    first = _wake(client, base, "context", **snap, max_chars=2400)
    assert first.status_code == 200, first.text
    delivery, = first.json()["deliveries"]
    if attempt == 2:
        # Recover a genuine expired claim through the existing HTTP lifecycle.
        for _ in range(4):
            clock[0] += timedelta(seconds=14)
            assert _wake(client, base, "poll").status_code == 200
        clock[0] += timedelta(seconds=5)
        assert _wake(client, base, "poll").status_code == 200
        assert _wake(client, base, "context", **snap).json()["deliveries"] == []
        assert _wake(client, base, "terminal", **snap, terminal_message_id="msg_expired_prefix").status_code == 200
        clock[0] += timedelta(seconds=3)
        wake = _wake(client, base, "poll").json()["wake"]
        assert wake["generation"] == snap["generation"] + 1
        snap = _snapshot(base, wake)
        recovered = _wake(client, base, "context", **snap, max_chars=2400)
        assert recovered.status_code == 200, recovered.text
        previous = delivery
        delivery, = recovered.json()["deliveries"]
        assert delivery["delivery_id"] == previous["delivery_id"]
        assert delivery["claim_token"] != previous["claim_token"]
    assert delivery["attempts"] == attempt
    assert delivery["content_truncated"] is truncated
    assert delivery["payload"] == payload[:len(delivery["payload"])]
    assert delivery["payload_offset"] == 0 and delivery["payload_total_chars"] == len(payload)
    assert delivery["next_offset"] == (len(delivery["payload"]) if truncated else None)
    rendered, emitted = format_relay([delivery])
    assert emitted == [delivery]
    budget = len(rendered)  # Independent caller renderer, not storage's sizing helper.
    assert 0 < budget <= 2400
    if truncated:
        assert budget == 2400, "long-prefix witness must fill the initial budget"
    assert f"claim_attempt: {attempt}\npossible_redelivery: {str(attempt > 1).lower()}" in rendered
    if acked:
        ack = client.post("/relay/deliveries/ack", json={
            "delivery_id": delivery["delivery_id"], "claim_token": delivery["claim_token"], **SCOPE,
        })
        assert ack.status_code == 200, ack.text

    path = "/relay/messages/" + message["message_id"]
    before = client.get(path, params=SCOPE)
    assert before.status_code == 200, before.text
    status, = before.json()["deliveries"]
    assert status["state"] == ("delivered" if acked else "claimed")
    assert status["attempts"] == attempt
    assert status["claim_token"] == (None if acked else delivery["claim_token"])
    offset = delivery["next_offset"] if truncated else 0
    page = client.get(path, params={**SCOPE, "offset": offset, "page_size": 31})
    assert page.status_code == 200, page.text
    assert page.json()["payload_offset"] == offset
    assert page.json()["payload"] == payload[offset:offset + 31]
    below = _wake(client, base, "context", **snap, max_chars=budget - 1)
    assert below.status_code == 200, below.text
    assert below.json()["deliveries"] == [] and below.json()["restored"] is False
    assert _wake(client, base, "context", **snap, max_chars=2401).status_code == 422

    stable = ("delivery_id", "message_id", "attempts", "payload", "payload_offset",
              "payload_total_chars", "content_truncated", "next_offset", "created_at")
    for _ in range(3):
        restored = _wake(client, base, "context", **snap, max_chars=budget)
        assert restored.status_code == 200, restored.text
        rows = restored.json()["deliveries"]
        assert len(rows) == 1, "exact-budget saved envelope must be reusable without a new claim"
        current, = rows
        assert restored.json()["restored"] is acked
        assert {key: current[key] for key in stable} == {key: delivery[key] for key in stable}
        assert current["claim_token"] == (None if acked else delivery["claim_token"])
        assert current["receipt"] == (None if acked else delivery["receipt"])
        # Formatting-only copy: an old token is neither displayed nor submitted as authority.
        text, _ = format_relay([{**current, "claim_token": delivery["claim_token"]}])
        assert text == rendered
        assert client.get(path, params=SCOPE).json() == before.json(), "restore/status reads must not mutate delivery state"
    if not acked:
        assert client.post("/relay/deliveries/ack", json={
            "delivery_id": delivery["delivery_id"], "claim_token": delivery["claim_token"], **SCOPE,
        }).status_code == 200
    final, = client.get(path, params=SCOPE).json()["deliveries"]
    assert final["state"] == "delivered" and final["attempts"] == attempt
    assert _wake(client, base, "terminal", **snap, terminal_message_id="msg_prefix_finished").status_code == 200
    assert _wake(client, base, "context", **snap, max_chars=budget).json()["deliveries"] == []
    assert _wake(client, base, "detach").status_code == 200


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_expired_claim_lease_can_be_recovered_through_context(client, monkeypatch, relay_admission_clock):
    import storage.sqlite_relay as sqlite_relay

    real_now = sqlite_relay._now
    clock = [datetime.now(timezone.utc)]
    monkeypatch.setattr(sqlite_relay, "_now", lambda value=None: real_now(value) if value is not None else clock[0])
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    snap = _snapshot(base, wake)
    first = _wake(client, base, "context", **snap).json()["deliveries"][0]
    for _ in range(4):
        clock[0] += timedelta(seconds=14)
        polled = _wake(client, base, "poll")
        assert polled.status_code == 200, polled.text
    clock[0] += timedelta(seconds=5)
    assert _wake(client, base, "poll").status_code == 200
    stale = _wake(client, base, "context", **snap)
    assert stale.status_code == 200, stale.text
    assert stale.json()["deliveries"] == []
    terminal = _wake(client, base, "terminal", **snap, terminal_message_id="msg_terminal_expired_lease")
    assert terminal.status_code == 200, terminal.text
    clock[0] += timedelta(seconds=3)
    rotated = _wake(client, base, "poll").json()["wake"]
    assert rotated["generation"] == wake["generation"] + 1
    recovered = _wake(client, base, "context", **_snapshot(base, rotated))
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["deliveries"][0]["delivery_id"] == first["delivery_id"]
    assert recovered.json()["deliveries"][0]["attempts"] == first["attempts"] + 1


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_expired_claim_lease_recovery_survives_delayed_context_response(client, monkeypatch, tmp_path, relay_admission_clock):
    import json
    import sys
    import time

    original_wake = _wake
    delays, polls = [], []

    def delayed_wake(client, base, operation, **extra):
        response = original_wake(client, base, operation, **extra)
        if operation == "context" and not delays:
            assert response.status_code == 200, response.text
            started = time.monotonic()
            time.sleep(1.2)
            delays.append(time.monotonic() - started)
            assert delays[0] >= 1.1
        elif operation == "poll" and delays:
            detail = response.json().get("detail")
            polls.append({"status": response.status_code, "detail": detail})
            if response.status_code == 409:
                assert detail == "OpenCode registration is missing or stale"
        return response

    monkeypatch.setattr(sys.modules[__name__], "_wake", delayed_wake)
    try:
        test_expired_claim_lease_can_be_recovered_through_context(client, monkeypatch, relay_admission_clock)
        assert len(delays) == 1 and len(polls) == 6
        assert all(poll["status"] == 200 for poll in polls)
    finally:
        (tmp_path / "lease-clock-control.json").write_text(
            json.dumps({"delay_seconds": delays, "post_context_polls": polls}), encoding="utf-8",
        )


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_owner_lease_expiry_allows_rebind_without_losing_anchor(client, monkeypatch, relay_admission_clock):
    import storage.sqlite_relay as sqlite_relay

    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    real_now = sqlite_relay._now
    clock = [datetime.now(timezone.utc)]
    monkeypatch.setattr(sqlite_relay, "_now", lambda value=None: real_now(value) if value is not None else clock[0])
    next_owner = {**base, "owner_id": "opencode-owner-abcdef0123456789abcdef0123456789"}
    clock[0] += timedelta(seconds=16)
    assert _activation(client, base)["behavior"] == "passive"
    enrolled = _wake(client, next_owner, "enroll")
    assert enrolled.status_code == 200, enrolled.text
    rebound = _wake(client, next_owner, "poll").json()["wake"]
    assert rebound["delivery_id"] == wake["delivery_id"]


@pytest.mark.parametrize("overrides,status_code", [
    ({"session_ref": "elsewhere"}, 404),
    ({"container_ref": "git:example.test/other/repo"}, 404),
    ({"endpoint_id": "relay-session-00000000000000000000000000000000"}, 404),
    ({"scope_generation": 99}, 409),
    ({"native_location": "C:/other/session.json"}, 409),
    ({"owner_id": "opencode-owner-ffffffffffffffffffffffffffffffff"}, 409),
    ({"container_ref": "git:example.test/other/repo", "scope_generation": 99}, 404),
])
@pytest.mark.parametrize("operation", ["poll", "admitted", "terminal"])
@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_stale_or_wrong_binding_is_rejected(client, overrides, status_code, operation, relay_admission_clock):
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    extra = {}
    if operation != "poll":
        _send(client, base, relay_admission_clock=relay_admission_clock)
        wake = _wake(client, base, "poll").json()["wake"]
        extra = {key: wake[key] for key in ("generation", "delivery_id", "native_input_id")}
        if operation == "terminal":
            extra["terminal_message_id"] = "msg_rejected_terminal"
    response = _wake(client, {**base, **overrides}, operation, **extra)
    assert response.status_code == status_code, response.text
    if operation != "poll":
        assert _wake(client, base, "poll").json()["wake"] == wake


@pytest.mark.parametrize("body", [
    {}, {"operation": "unknown"}, {"operation": "enroll", "scope_generation": True},
    {"operation": "enroll", "scope_generation": 1.5},
    {"operation": "enroll", "scope_generation": 2**63},
    {"operation": "context", "generation": 1},
    {"operation": "terminal", "terminal_message_id": "msg_same"},
    {"operation": "detach", "unexpected": True},
])
def test_invalid_or_incomplete_requests_are_rejected(client, body):
    base = {
        **SCOPE,
        "session_ref": "native",
        "endpoint_id": "relay-session-0123456789abcdef0123456789abcdef",
        "scope_generation": 1,
        "native_location": "C:/work/session.json",
        "owner_id": "opencode-owner-0123456789abcdef0123456789abcdef",
    }
    assert client.post("/relay/opencode/wake", json={**base, **body}).status_code == 422


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_max_chars_boundary_and_unicode_payload(client, relay_admission_clock):
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, "界" * 2400, relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    assert _wake(client, base, "context", **_snapshot(base, wake), max_chars=2400).status_code == 200
    assert _wake(client, base, "context", **_snapshot(base, wake), max_chars=2401).status_code == 422


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_detach_blocks_old_owner_and_reenroll_allows_same_anchor(client, relay_admission_clock):
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    assert _wake(client, base, "detach").status_code == 200
    assert _activation(client, base)["behavior"] == "passive"
    assert _wake(client, base, "poll").status_code == 409
    enrolled = _wake(client, base, "enroll")
    assert enrolled.status_code == 200, enrolled.text
    rebound = _wake(client, base, "poll").json()["wake"]
    assert rebound["delivery_id"] == wake["delivery_id"]


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_scope_move_invalidates_old_context(client, relay_admission_clock):
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    moved = client.post("/relay/turn", json={"runtime": "opencode", "session_ref": base["session_ref"],
        "container_ref": "git:example.test/team/moved", "previous_container_ref": SCOPE["container_ref"],
        "previous_endpoint_id": base["endpoint_id"], "previous_scope_generation": base["scope_generation"]})
    assert moved.status_code == 200, moved.text
    assert _wake(client, base, "context", **_snapshot(base, wake)).status_code in (404, 409, 422)


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_closed_reopened_session_cannot_restore_old_wake(client, relay_admission_clock):
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    snap = _snapshot(base, wake)
    delivery = _wake(client, base, "context", **snap).json()["deliveries"][0]
    assert client.post("/relay/deliveries/ack", json={**SCOPE,
        "delivery_id": delivery["delivery_id"], "claim_token": delivery["claim_token"]}).status_code == 200
    assert client.post("/relay/sessions/close", json={**SCOPE,
        "runtime": "opencode", "session_ref": base["session_ref"]}).status_code == 200
    assert _wake(client, base, "context", **snap).status_code == 409
    _turn(client)
    assert _wake(client, base, "enroll").status_code == 200
    assert _wake(client, base, "context", **snap).status_code == 409
    assert _wake(client, base, "poll").json()["wake"] is None


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_claim_response_loss_reuses_token_but_not_after_expiry(client, monkeypatch, relay_admission_clock):
    import storage.sqlite_relay as sqlite_relay

    base = _setup(client, relay_admission_clock=relay_admission_clock)
    sent = _send(client, base, expires_in_seconds=60, relay_admission_clock=relay_admission_clock).json()
    real_now = sqlite_relay._now
    clock = [real_now(datetime.fromisoformat(sent["expires_at"])) - timedelta(seconds=10)]
    monkeypatch.setattr(sqlite_relay, "_now", lambda value=None: real_now(value) if value is not None else clock[0])
    assert _wake(client, base, "enroll").status_code == 200
    wake = _wake(client, base, "poll").json()["wake"]
    snap = _snapshot(base, wake)
    first = _wake(client, base, "context", **snap).json()["deliveries"][0]
    repeated = _wake(client, base, "context", **snap).json()["deliveries"][0]
    assert (repeated["claim_token"], repeated["attempts"]) == (first["claim_token"], first["attempts"])
    # Message expiry and owner expiry are independent: reenroll before expiry,
    # then assert the earlier finite claim cannot return an expired envelope.
    assert _wake(client, base, "enroll").status_code == 200
    clock[0] += timedelta(seconds=11)
    result = _wake(client, base, "context", **snap)
    assert result.status_code == 200 and result.json()["deliveries"] == []
    status = client.get("/relay/messages/" + sent["message_id"], params=SCOPE).json()
    assert status["deliveries"][0]["state"] == "expired"


# Negotiated ownership (test-only until qualified): a capability proves the owner, and submit
# authority is recorded before native issuance so only an issued flight fences move/close/rebind.
OTHER_OWNER = "opencode-owner-fedcba9876543210fedcba9876543210"


@pytest.fixture
def negotiated(monkeypatch):
    import storage.sqlite_relay as sqlite_relay

    monkeypatch.setattr(sqlite_relay, "OPENCODE_NEGOTIATED_MODE_ENABLED", True)
    # The host's live-activation answer; real HTTP proof is covered in test_opencode_host.py.
    host = {"key": "host-key", "drained": ("host-key", "msg_terminal_x"), "receipt": None}  # the host's own answers
    host["revokes"] = []  # every native side effect Relay asked for

    def revoke(owner_id, pid, binding, native_input_id, host_key):
        if host_key != host.get("store", "host-key"):
            return None  # the real call compares the pinned store before invoking anything
        host["revokes"].append({**binding, "native_input_id": native_input_id, "host_key": host_key})
        if host.get("during_revoke"):
            host.pop("during_revoke")()
        return host["receipt"] if pid == HOST_PID else None

    monkeypatch.setattr("core.opencode_host.revoke_input", revoke)
    monkeypatch.setattr("core.opencode_host.prove_live_owner",
                        lambda owner_id, pid, binding: host["key"] if pid == HOST_PID else None)
    monkeypatch.setattr("core.opencode_host.read_drained", lambda *_args: host["drained"])
    return host


HOST_PID = 4242


def _negotiate(client, base):
    response = _wake(client, base, "negotiate", host_pid=HOST_PID)
    assert response.status_code == 200, response.text
    return {**base, "capability": response.json()["capability"]}


def _move(client, base):
    return client.post("/relay/turn", json={"runtime": "opencode", "session_ref": base["session_ref"],
        "container_ref": "git:example.test/team/moved", "previous_container_ref": SCOPE["container_ref"],
        "previous_endpoint_id": base["endpoint_id"], "previous_scope_generation": base["scope_generation"]})


def _close(client, base):
    return client.post("/relay/sessions/close", json={**SCOPE, "runtime": "opencode", "session_ref": base["session_ref"]})


def _binding(client, base):
    """Read-only binding view (an ordinary turn would pick up the mail)."""
    rows = client.get("/relay/sessions", params={**SCOPE, "runtime": "opencode", "include_inactive": True}).json()
    row = next(row for row in rows if row["endpoint_id"] == base["endpoint_id"])
    return {key: row[key] for key in ("endpoint_id", "container_ref", "scope_generation", "closed_at")}


def test_negotiation_is_off_by_default(client):
    base = _setup(client)
    assert _wake(client, base, "negotiate", host_pid=HOST_PID).status_code == 501


def test_negotiation_requires_the_host_to_prove_the_live_activation(client, negotiated):
    base = _setup(client)
    assert _wake(client, base, "negotiate", host_pid=HOST_PID + 1).status_code == 409  # host did not confirm
    assert _wake(client, base, "negotiate").status_code == 409  # no host to ask
    assert _wake(client, base, "poll", host_pid=HOST_PID).status_code == 422  # proof input is negotiate-only


def test_negotiated_owner_requires_its_capability_and_blocks_legacy_downgrade(client, negotiated):
    base = _setup(client)
    owner = _negotiate(client, base)
    assert _wake(client, base, "poll").status_code == 409  # owner_id alone is not proof
    assert _wake(client, {**base, "capability": "x" * 43}, "poll").status_code == 409
    assert _wake(client, owner, "poll").status_code == 200
    assert _wake(client, base, "enroll").status_code == 409  # no legacy downgrade
    assert _wake(client, {**base, "owner_id": OTHER_OWNER}, "enroll").status_code == 409
    store = client.app.state.pallium_service._storage
    import sqlite3
    with sqlite3.connect(store._relay_engine.url.database) as db:
        stored, = db.execute("SELECT capability_hash FROM relay_opencode_wakes").fetchone()
    assert stored and owner["capability"] not in stored


def test_negotiation_requires_a_quiescent_endpoint(client, negotiated):
    base = _setup(client)
    _send(client, base)
    assert _wake(client, base, "poll").json()["wake"] is not None
    assert _wake(client, base, "negotiate", host_pid=HOST_PID).status_code == 409


@pytest.mark.parametrize("change", ["move", "close"])
def test_unissued_reservation_never_wedges_the_chat(client, negotiated, change):
    owner = _negotiate(client, _setup(client))
    _send(client, owner)
    assert _wake(client, owner, "poll").json()["wake"] is not None
    assert (_move if change == "move" else _close)(client, owner).status_code == 200


@pytest.mark.parametrize("change", ["move", "close", "takeover"])
def test_issued_flight_refuses_changes_without_mutation_until_exact_settlement(client, negotiated, change):
    owner = _negotiate(client, _setup(client))
    _send(client, owner)
    wake = _wake(client, owner, "poll").json()["wake"]
    snap = {**_snapshot(owner, wake), "capability": owner["capability"]}
    assert _wake(client, owner, "issue", **_snapshot(owner, wake)).status_code == 200
    before = _binding(client, owner)
    if change == "takeover":
        assert _wake(client, owner, "detach").status_code == 200
        refused = _wake(client, {**owner, "owner_id": OTHER_OWNER, "capability": None}, "negotiate", host_pid=HOST_PID)
    else:
        refused = (_move if change == "move" else _close)(client, owner)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "opencode_flight_unresolved"
    assert refused.json()["detail"]["retryable"] is True
    assert _binding(client, owner) == before
    owner = _negotiate(client, owner)  # the same owner reconnects with its capability
    snap["capability"] = owner["capability"]
    delivery = _wake(client, owner, "context", **{k: snap[k] for k in ("generation", "delivery_id", "native_input_id")}).json()["deliveries"][0]
    assert client.post("/relay/deliveries/ack", json={**SCOPE,
        "delivery_id": delivery["delivery_id"], "claim_token": delivery["claim_token"]}).status_code == 200
    if change != "takeover":
        assert (_move if change == "move" else _close)(client, owner).status_code == 409  # ACK alone is not drain
    assert _wake(client, owner, "terminal", **_snapshot(owner, wake), terminal_message_id="msg_terminal_x").status_code == 200
    assert _wake(client, owner, "poll").json()["wake"] is None
    if change == "takeover":
        assert _wake(client, owner, "detach").status_code == 200
        assert _wake(client, {**owner, "owner_id": OTHER_OWNER, "capability": None}, "negotiate", host_pid=HOST_PID).status_code == 200
        assert _wake(client, owner, "poll").status_code == 409  # the old capability is revoked
    else:
        assert (_move if change == "move" else _close)(client, owner).status_code == 200


def test_issue_is_only_for_negotiated_owners(client):
    base = _setup(client)
    _send(client, base)
    wake = _wake(client, base, "poll").json()["wake"]
    assert _wake(client, base, "issue", **_snapshot(base, wake)).status_code == 409
    assert _move(client, base).status_code == 200  # legacy behavior is unchanged


def test_existing_opencode_wake_rows_upgrade_to_legacy_mode(tmp_path):
    import sqlite3
    from sqlalchemy import create_engine

    from storage.sqlite_schema import SQLiteSchemaMixin

    path = tmp_path / "relay.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE relay_codex_wake_reservations (recipient_endpoint_id VARCHAR PRIMARY KEY, retry_not_before FLOAT)")
        db.execute("CREATE TABLE relay_opencode_wakes (endpoint_id VARCHAR PRIMARY KEY, generation INTEGER)")
        db.execute("INSERT INTO relay_opencode_wakes VALUES ('relay-session-0', 3)")
    SQLiteSchemaMixin._ensure_relay_wake_columns(create_engine(f"sqlite:///{path}"))
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT mode, capability_hash, issued FROM relay_opencode_wakes").fetchall() == [("legacy", None, 0)]


def test_issue_grants_submit_authority_exactly_once(client, negotiated):
    owner = _negotiate(client, _setup(client))
    _send(client, owner)
    wake = _wake(client, owner, "poll").json()["wake"]
    assert wake["issued"] is False
    assert _wake(client, owner, "issue", **_snapshot(owner, wake)).status_code == 200
    repeated = _wake(client, owner, "issue", **_snapshot(owner, wake))
    assert repeated.status_code == 409 and repeated.json()["detail"]["code"] == "opencode_already_issued"
    assert repeated.json()["detail"]["retryable"] is False
    assert _wake(client, owner, "poll").json()["wake"]["issued"] is True  # readback, not new authority


@pytest.mark.parametrize("path", ["move", "close-reopen"])
def test_unissued_negotiated_endpoint_rebinds_after_move_or_reopen_and_wakes_again(client, negotiated, path):
    owner = _negotiate(client, _setup(client))
    _send(client, owner)
    assert _wake(client, owner, "poll").json()["wake"] is not None  # reserved, never issued
    if path == "move":
        moved = _move(client, owner)
        assert moved.status_code == 200, moved.text
        session = moved.json()["session"]
        rebound = {**owner, "container_ref": session["container_ref"], "scope_generation": session["scope_generation"]}
    else:
        assert _close(client, owner).status_code == 200
        reopened = _turn(client)["session"]
        rebound = {**owner, "scope_generation": reopened["scope_generation"]}
    assert _wake(client, {**rebound, "owner_id": OTHER_OWNER, "capability": None}, "enroll").status_code == 409
    rebound = _negotiate(client, rebound)  # authenticated rebind by its owner
    scope = {"container_ref": rebound["container_ref"]}
    client.post("/relay/turn", json={"runtime": "codex", "session_ref": "sender", **scope})
    sent = client.post("/relay/messages", json={"sender_runtime": "codex", "sender_session_ref": "sender",
        "recipient": "opencode:" + rebound["session_ref"], "payload": "after", **scope})
    assert sent.status_code == 200, sent.text
    wake = _wake(client, rebound, "poll").json()["wake"]
    assert wake is not None and wake["scope_generation"] == rebound["scope_generation"]
    assert _wake(client, rebound, "issue", **_snapshot(rebound, wake)).status_code == 200


@contextlib.contextmanager
def _restarted(test_db_url):
    """A fresh service process on the same database (no in-memory state carried over)."""
    from app.config import AppConfig
    from app.main import create_app
    from storage.vector_index import VectorIndexConfig
    from tests.config_helpers import DEMO_SEMANTIC_PACKAGES

    app = create_app(AppConfig(storage_backend="sqlite", sqlite_url=test_db_url, default_use_case="demo_agent_memory",
        semantic_packages=DEMO_SEMANTIC_PACKAGES, vector_index=VectorIndexConfig(enabled=False)))
    try:
        with TestClient(app) as restarted:
            yield restarted
    finally:
        app.state.pallium_service.close()


@pytest.mark.parametrize("issued", [True, False])
def test_negotiated_custody_survives_a_service_restart(client, negotiated, test_db_url, issued):
    owner = _negotiate(client, _setup(client))
    _send(client, owner)
    wake = _wake(client, owner, "poll").json()["wake"]
    if issued:
        assert _wake(client, owner, "issue", **_snapshot(owner, wake)).status_code == 200
    with _restarted(test_db_url) as again:
        assert _wake(again, {**owner, "capability": None}, "poll").status_code == 409  # owner_id alone
        assert _wake(again, owner, "detach").status_code == 200  # the restarted host lost its lease
        if issued:
            # The original flight is retained: no move or takeover, and authority is not re-granted.
            assert _move(again, owner).json()["detail"]["code"] == "opencode_flight_unresolved"
            assert _wake(again, {**owner, "owner_id": OTHER_OWNER, "capability": None}, "negotiate", host_pid=HOST_PID).status_code == 409
            owner = _negotiate(again, owner)  # only the capability holder reconnects
            view = _wake(again, owner, "poll").json()["wake"]
            assert (view["generation"], view["delivery_id"], view["issued"]) == (wake["generation"], wake["delivery_id"], True)
            assert _wake(again, owner, "issue", **_snapshot(owner, wake)).json()["detail"]["code"] == "opencode_already_issued"
        else:
            assert _move(again, owner).status_code == 200  # an unissued reservation never wedges


def test_opt_in_and_issue_each_take_one_bounded_writer_admission(client, negotiated, relay_admission_clock):
    base = _setup(client)
    store = client.app.state.pallium_service._storage
    with relay_admission_clock(store, expected_admissions=1):
        owner = _negotiate(client, base)
    _send(client, owner)
    wake = _wake(client, owner, "poll").json()["wake"]
    with relay_admission_clock(store, expected_admissions=1):
        assert _wake(client, owner, "issue", **_snapshot(owner, wake)).status_code == 200


@pytest.mark.parametrize("drained", [None, ("other-host", "msg_terminal_x"), ("host-key", "msg_terminal_y")])
def test_issued_flight_settles_only_on_the_pinned_hosts_exact_drain(client, negotiated, drained):
    owner = _negotiate(client, _setup(client))
    _send(client, owner)
    wake = _wake(client, owner, "poll").json()["wake"]
    assert _wake(client, owner, "issue", **_snapshot(owner, wake)).status_code == 200
    delivery = _wake(client, owner, "context", **_snapshot(owner, wake)).json()["deliveries"][0]
    assert client.post("/relay/deliveries/ack", json={**SCOPE,
        "delivery_id": delivery["delivery_id"], "claim_token": delivery["claim_token"]}).status_code == 200
    negotiated["drained"] = drained  # absent, another host (restart), or a different idle
    refused = _wake(client, owner, "terminal", **_snapshot(owner, wake), terminal_message_id="msg_terminal_x")
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "opencode_drain_unproven"
    assert refused.json()["detail"]["retryable"] is True
    assert _wake(client, owner, "poll").json()["wake"]["issued"] is True
    assert _move(client, owner).status_code == 409  # caller assertion plus ACK is not drain
    forged = _wake(client, owner, "terminal", **_snapshot(owner, wake), terminal_message_id="msg_terminal_x",
                   drain_proof=["host-key", "msg_terminal_x"])
    assert forged.status_code == 422  # a caller cannot supply the host's proof
    negotiated["drained"] = ("host-key", "msg_terminal_x")
    assert _wake(client, owner, "terminal", **_snapshot(owner, wake), terminal_message_id="msg_terminal_x").status_code == 200
    assert _wake(client, owner, "poll").json()["wake"] is None
    assert _move(client, owner).status_code == 200


def test_reconnect_cannot_move_an_issued_flight_to_another_host(client, negotiated):
    owner = _negotiate(client, _setup(client))
    _send(client, owner)
    wake = _wake(client, owner, "poll").json()["wake"]
    assert _wake(client, owner, "issue", **_snapshot(owner, wake)).status_code == 200
    negotiated["key"] = "restarted-host"  # same owner and capability, different host
    refused = _wake(client, owner, "negotiate", host_pid=HOST_PID)
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "opencode_flight_unresolved"
    assert _wake(client, owner, "poll").status_code == 200  # the original capability still holds the flight


def _issued(client):
    owner = _negotiate(client, _setup(client))
    _send(client, owner)
    wake = _wake(client, owner, "poll").json()["wake"]
    assert _wake(client, owner, "issue", **_snapshot(owner, wake)).status_code == 200
    return owner, wake


def test_a_natively_revoked_input_ends_the_flight_and_keeps_ordinary_delivery(client, negotiated):
    owner, wake = _issued(client)
    negotiated["receipt"] = ("host-key", "revoked")
    resolved = _wake(client, owner, "resolve", **_snapshot(owner, wake), host_pid=HOST_PID)
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["wake"] is None
    # The message was never admitted natively, so it is still ordinary mail for the session.
    assert [d["payload"] for d in _turn(client, owner["session_ref"])["deliveries"]] == ["hello"]
    assert _move(client, owner).status_code == 200


def test_a_natively_accepted_input_still_needs_the_exact_drain(client, negotiated):
    owner, wake = _issued(client)
    negotiated["receipt"] = ("host-key", "accepted")
    resolved = _wake(client, owner, "resolve", **_snapshot(owner, wake), host_pid=HOST_PID)
    assert resolved.status_code == 200 and resolved.json()["wake"]["admitted"] is True
    assert resolved.json()["wake"]["issued"] is True
    assert _move(client, owner).status_code == 409


@pytest.mark.parametrize("receipt", [None, ("other-host", "revoked")])
def test_no_or_foreign_host_decision_keeps_the_flight_held(client, negotiated, receipt):
    owner, wake = _issued(client)
    negotiated["receipt"] = receipt
    refused = _wake(client, owner, "resolve", **_snapshot(owner, wake), host_pid=HOST_PID)
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "opencode_receipt_unproven"
    assert refused.json()["detail"]["retryable"] is True
    assert _move(client, owner).status_code == 409
    forged = _wake(client, owner, "resolve", **_snapshot(owner, wake), host_pid=HOST_PID,
                   receipt_proof=["host-key", "revoked"])
    assert forged.status_code == 422  # a caller cannot supply the host's decision


def test_a_new_activation_can_resolve_a_lost_owners_flight_then_take_over(client, negotiated):
    owner, wake = _issued(client)
    assert _wake(client, owner, "detach").status_code == 200  # the original activation is gone
    successor = {**owner, "owner_id": OTHER_OWNER, "capability": None}
    negotiated["receipt"] = ("host-key", "revoked")
    resolved = _wake(client, _snapshot(successor, wake), "resolve", host_pid=HOST_PID)
    assert resolved.status_code == 200, resolved.text
    assert negotiated["revokes"][-1]["session_ref"] == owner["session_ref"]  # asked through the successor
    assert _wake(client, successor, "negotiate", host_pid=HOST_PID).status_code == 200


@pytest.mark.parametrize("case", ["unissued", "wrong_generation", "legacy", "disabled"])
def test_a_refused_resolve_never_reaches_the_host(client, negotiated, monkeypatch, case):
    negotiated["receipt"] = ("host-key", "revoked")
    if case == "legacy":
        base = _setup(client)
        _send(client, base)
        wake = _wake(client, base, "poll").json()["wake"]
        refused = _wake(client, base, "resolve", **_snapshot(base, wake), host_pid=HOST_PID)
    elif case == "unissued":
        owner = _negotiate(client, _setup(client))
        _send(client, owner)
        wake = _wake(client, owner, "poll").json()["wake"]
        refused = _wake(client, owner, "resolve", **_snapshot(owner, wake), host_pid=HOST_PID)
    else:
        owner, wake = _issued(client)
        if case == "disabled":
            monkeypatch.setattr("storage.sqlite_relay.OPENCODE_NEGOTIATED_MODE_ENABLED", False)
        else:
            wake = {**wake, "generation": wake["generation"] + 1}
        refused = _wake(client, owner, "resolve", **_snapshot(owner, wake), host_pid=HOST_PID)
    assert refused.status_code in {409, 501}, refused.text
    assert negotiated["revokes"] == []  # no native tombstone from a refused request


def test_the_native_call_carries_the_exact_flight_and_pinned_store(client, negotiated):
    owner, wake = _issued(client)
    negotiated["receipt"] = ("host-key", "revoked")
    assert _wake(client, owner, "resolve", **_snapshot(owner, wake), host_pid=HOST_PID).status_code == 200
    call, = negotiated["revokes"]
    assert (call["generation"], call["delivery_id"], call["native_input_id"], call["host_key"]) == (
        wake["generation"], wake["delivery_id"], wake["native_input_id"], "host-key")


def test_the_activation_confirms_only_the_current_authorization_for_itself(client, negotiated):
    owner, wake = _issued(client)
    seen = {}

    def plugin_checks():
        token = negotiated["revokes"][-1]["resolve_token"]
        verify = lambda who, tok: _wake(client, _snapshot({**owner, "owner_id": who, "capability": None}, wake),
                                        "verify_resolve", resolve_token=tok)
        seen["own"] = verify(owner["owner_id"], token)
        seen["other_owner"] = verify(OTHER_OWNER, token).status_code
        seen["wrong_token"] = verify(owner["owner_id"], "x" * 32).status_code

    negotiated["during_revoke"] = plugin_checks
    negotiated["receipt"] = ("host-key", "accepted")
    assert _wake(client, owner, "resolve", **_snapshot(owner, wake), host_pid=HOST_PID).status_code == 200
    assert seen["own"].status_code == 200 and seen["own"].json()["resolve_host_key"] == "host-key"
    assert (seen["other_owner"], seen["wrong_token"]) == (409, 409)
    # Settlement consumed the authorization: it cannot be confirmed or replayed again.
    token = negotiated["revokes"][-1]["resolve_token"]
    assert _wake(client, {**owner, "capability": None}, "verify_resolve", **_snapshot(owner, wake),
                 resolve_token=token).status_code == 409


def test_a_stale_resolve_cannot_settle_or_touch_the_successor_flight(client, negotiated):
    owner, wake = _issued(client)
    outcome = {}

    def newer_resolve_wins():
        negotiated["receipt"] = ("host-key", "revoked")
        outcome["newer"] = _wake(client, owner, "resolve", **_snapshot(owner, wake), host_pid=HOST_PID).status_code

    negotiated["during_revoke"] = newer_resolve_wins
    negotiated["receipt"] = ("host-key", "revoked")
    stale = _wake(client, owner, "resolve", **_snapshot(owner, wake), host_pid=HOST_PID)
    assert outcome["newer"] == 200
    assert stale.status_code == 409  # its authorization was superseded and then voided
    _send(client, owner, payload="next")
    successor = _wake(client, owner, "poll").json()["wake"]
    assert successor["generation"] > wake["generation"] and successor["issued"] is False


def test_a_fresh_activation_in_the_same_host_discovers_and_resolves_the_lost_owners_flight(client, negotiated):
    owner, wake = _issued(client)
    assert _wake(client, owner, "detach").status_code == 200  # the old activation was disposed
    fresh = {**owner, "owner_id": OTHER_OWNER, "capability": None}
    assert _wake(client, fresh, "enroll").status_code == 409  # discovery: the row is negotiated
    blocked = _wake(client, fresh, "negotiate", host_pid=HOST_PID)
    assert blocked.json()["detail"]["code"] == "opencode_flight_unresolved"
    negotiated["receipt"] = ("host-key", "revoked")
    resolved = _wake(client, fresh, "resolve", host_pid=HOST_PID)  # Relay's own flight, no snapshot needed
    assert resolved.status_code == 200, resolved.text
    assert negotiated["revokes"][-1]["generation"] == wake["generation"]
    assert _wake(client, fresh, "negotiate", host_pid=HOST_PID).status_code == 200


def test_a_restarted_host_cannot_resolve_or_take_over_an_issued_flight(client, negotiated):
    owner, wake = _issued(client)
    assert _wake(client, owner, "detach").status_code == 200
    negotiated["key"] = negotiated["store"] = "restarted-host"  # a new host process and store identity
    fresh = {**owner, "owner_id": OTHER_OWNER, "capability": None}
    assert _wake(client, fresh, "negotiate", host_pid=HOST_PID).json()["detail"]["code"] == "opencode_flight_unresolved"
    negotiated["receipt"] = ("restarted-host", "revoked")
    held = _wake(client, fresh, "resolve", host_pid=HOST_PID)
    assert held.json()["detail"]["code"] == "opencode_receipt_unproven"
    assert negotiated["revokes"] == []  # nothing was asked of the new host
    assert _move(client, owner).status_code == 409


def test_an_owner_that_lost_its_negotiate_response_reconnects_with_host_proof(client, negotiated):
    owner = _negotiate(client, _setup(client))
    again = _wake(client, {**owner, "capability": None}, "negotiate", host_pid=HOST_PID)
    assert again.status_code == 200 and again.json()["capability"] != owner["capability"]
    assert _wake(client, owner, "poll").status_code == 409  # the lost capability is rotated away


def test_resolve_round_trip_completes_while_relay_workers_are_saturated(client, negotiated, monkeypatch):
    """3 of the 4 Relay workers are held; resolve's nested verify_resolve must still get through."""
    import threading
    import time as clock

    from core.relay import RelayService

    owner, wake = _issued(client)
    held, release = threading.Semaphore(0), threading.Event()
    original = RelayService.list_sessions

    def blocking_list(self, *args, **kwargs):
        if threading.current_thread().name != "MainThread" and kwargs.get("runtime") == "hold":
            held.release()
            release.wait(30)
        return original(self, *args, **{k: v for k, v in kwargs.items() if k != "runtime"})

    monkeypatch.setattr(RelayService, "list_sessions", blocking_list)
    holders = [threading.Thread(target=lambda: client.get("/relay/sessions", params={**SCOPE, "runtime": "hold"}))
               for _ in range(3)]
    for holder in holders:
        holder.start()
    try:
        for _ in holders:
            assert held.acquire(timeout=10), "could not saturate the Relay workers"
        verified = {}

        def plugin_confirms():  # the activation's real HTTP call back into Relay, mid-resolve
            token = negotiated["revokes"][-1]["resolve_token"]
            verified["status"] = _wake(client, _snapshot({**owner, "capability": None}, wake), "verify_resolve",
                                       resolve_token=token).status_code

        negotiated["during_revoke"] = plugin_confirms
        negotiated["receipt"] = ("host-key", "revoked")
        started = clock.monotonic()
        resolved = _wake(client, owner, "resolve", host_pid=HOST_PID)
        assert resolved.status_code == 200, resolved.text
        assert verified["status"] == 200 and clock.monotonic() - started < 2  # no starvation wait
    finally:
        release.set()
        for holder in holders:
            holder.join(10)
