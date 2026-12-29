from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest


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


@pytest.mark.parametrize(("boundary", "guarded"), [
    ("message", True), ("owner", True), ("residual-lease", True), ("terminal", True), ("stale", True),
    ("message", False), ("owner", False),
])
@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_first_context_checks_written_state_at_acquisition(client, monkeypatch, relay_admission_clock, boundary, guarded):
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
    guard = {"require_unclaimed": True} if guarded else {}
    result = _wake(client, base, "context", **exact, max_messages=3, **guard)
    expected = {
        "owner": "OpenCode registration is missing or stale",
        "stale": "OpenCode native wake snapshot is stale",
    }.get(boundary, "OpenCode wake anchor is not unclaimed")
    expired = boundary == "message" and not guarded
    if expired:
        assert result.status_code == 200
        assert result.json()["deliveries"] == []
    else:
        assert result.status_code == 409
        assert result.json() == {"detail": expected}
    with store._relay_session_factory() as db:
        row = db.get(RelayDeliveryRecord, wake["delivery_id"])
        assert row.state == ("expired" if expired else "pending")
        assert row.attempts == 0 and row.claim_token is None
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


@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
def test_first_issue_after_owner_lease_lapse_keeps_the_anchor_unissued(client, monkeypatch, relay_admission_clock):
    from storage import sqlite_relay

    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    assert wake["unissued"] is True
    snapshot = _snapshot(base, wake)
    real_now = sqlite_relay._now
    expired = datetime.now(timezone.utc) + timedelta(seconds=16)
    monkeypatch.setattr(sqlite_relay, "_now", lambda value=None: real_now(value) if value is not None else expired)

    refused = _wake(client, base, "issue", **snapshot)
    assert refused.status_code == 409
    assert refused.json() == {"detail": "OpenCode registration is missing or stale"}
    reacquired = _wake(client, base, "poll")
    assert reacquired.status_code == 200, reacquired.text
    assert reacquired.json()["wake"] == wake
    granted = _wake(client, base, "issue", **snapshot)
    assert granted.status_code == 200, granted.text
    assert granted.json()["issue"] == "granted"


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
        storage = client.app.state.pallium_service._storage
        with relay_admission_clock(storage, expected_admissions=1):
            readback = _wake(client, base, "poll")
        assert readback.status_code == 200, readback.text
        assert readback.json()["wake"] == wake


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


def _ordinary_ack(client, relay_admission_clock):
    store = client.app.state.pallium_service._storage
    with relay_admission_clock(store, expected_admissions=1):
        delivery, = _turn(client)["deliveries"]
    assert client.post("/relay/deliveries/ack", json={
        "delivery_id": delivery["delivery_id"], "claim_token": delivery["claim_token"], **SCOPE}).status_code == 200


def test_ordinary_ack_before_issue_skips_the_wake_and_the_next_delivery_wakes(client, relay_admission_clock):
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, "first", relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    _ordinary_ack(client, relay_admission_clock)  # races ahead of the plugin's submit
    skipped = _wake(client, base, "issue", **_snapshot(base, wake))
    assert skipped.status_code == 200 and skipped.json()["issue"] == "skipped"
    assert _wake(client, base, "poll").json()["wake"] is None
    second = _send(client, base, "second", relay_admission_clock=relay_admission_clock).json()
    nxt = _wake(client, base, "poll").json()["wake"]
    assert nxt["delivery_id"] == second["deliveries"][0]["delivery_id"] and nxt["generation"] > wake["generation"]
    assert _wake(client, base, "issue", **_snapshot(base, nxt)).json()["issue"] == "granted"
    context = _wake(client, base, "context", **_snapshot(base, nxt))
    claimed, = context.json()["deliveries"]
    assert client.post("/relay/deliveries/ack", json={
        "delivery_id": claimed["delivery_id"], "claim_token": claimed["claim_token"], **SCOPE}).status_code == 200


def test_a_possibly_issued_flight_keeps_main_submit_and_is_never_skipped(client, relay_admission_clock):
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    assert _wake(client, base, "issue", **_snapshot(base, wake)).json()["issue"] == "granted"
    _ordinary_ack(client, relay_admission_clock)
    again = _wake(client, base, "issue", **_snapshot(base, wake))  # a lost grant: same stable-ID submit as main
    assert again.status_code == 200 and again.json()["issue"] == "legacy"
    assert _wake(client, base, "poll").json()["wake"]["delivery_id"] == wake["delivery_id"]


def test_a_flight_from_before_the_issued_column_keeps_legacy_submit_and_is_never_skipped(client, relay_admission_clock):
    from storage.sqlite_schema import RelayOpenCodeWakeRecord

    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    store = client.app.state.pallium_service._storage
    with store._relay_session_factory() as db:
        db.get(RelayOpenCodeWakeRecord, base["endpoint_id"]).issued = None  # as migrated
        db.commit()
    _ordinary_ack(client, relay_admission_clock)
    for _ in range(2):
        assert _wake(client, base, "issue", **_snapshot(base, wake)).json()["issue"] == "legacy"
    assert _wake(client, base, "poll").json()["wake"]["delivery_id"] == wake["delivery_id"]


@pytest.mark.parametrize("held_by", [None, "unexpired", "admitted", "wake claim", "granted", "missing delivery"])
def test_an_expired_wake_from_before_the_issued_column_lets_newer_mail_through(client, monkeypatch, held_by):
    from storage import sqlite_relay
    from storage.sqlite_schema import RelayDeliveryRecord, RelayOpenCodeWakeRecord

    store = client.app.state.pallium_service._storage
    base = _setup(client)
    _send(client, base, "old", expires_in_seconds=60)
    wake = _wake(client, base, "poll").json()["wake"]
    old = _snapshot(base, wake)
    if held_by == "wake claim":
        delivery, = _wake(client, base, "context", **old).json()["deliveries"]
    else:
        delivery, = _turn(client)["deliveries"]
    assert client.post("/relay/deliveries/ack", json={
        "delivery_id": delivery["delivery_id"], "claim_token": delivery["claim_token"], **SCOPE}).status_code == 200
    if held_by == "admitted":
        assert _wake(client, base, "admitted", **old).status_code == 200
    with store._relay_session_factory.begin() as db:
        db.get(RelayOpenCodeWakeRecord, base["endpoint_id"]).issued = 1 if held_by == "granted" else None  # as migrated
        if held_by == "missing delivery":
            db.delete(db.get(RelayDeliveryRecord, wake["delivery_id"]))
    newer = _send(client, base, "newer").json()["deliveries"][0]["delivery_id"]
    if held_by != "unexpired":
        real_now, later = sqlite_relay._now, datetime.now(timezone.utc) + timedelta(seconds=61)
        monkeypatch.setattr(sqlite_relay, "_now", lambda value=None: real_now(value) if value is not None else later)

    picked = _wake(client, base, "poll").json()["wake"]
    if held_by is not None:
        assert picked["delivery_id"] == wake["delivery_id"] and picked["generation"] == wake["generation"]
        return
    assert picked["delivery_id"] == newer and picked["generation"] == wake["generation"] + 1
    assert picked["native_input_id"] != wake["native_input_id"] and picked["unissued"] is True

    # The old input may still arrive. It gets nothing and changes nothing for the newer mail.
    late = _wake(client, base, "context", **old)
    assert late.status_code == 409 and late.json()["detail"] == "OpenCode native wake snapshot is stale"
    for operation, extra in (("issue", {}), ("admitted", {}), ("terminal", {"terminal_message_id": "msg_late"})):
        assert _wake(client, base, operation, **old, **extra).status_code == 409
    assert _wake(client, base, "poll").json()["wake"] == picked

    # A restarted OpenCode takes over the newer wake, and it runs once.
    assert _wake(client, base, "detach").status_code == 200
    successor = {**base, "owner_id": "opencode-owner-" + "e" * 32}
    assert _wake(client, successor, "enroll").status_code == 200
    current = _wake(client, successor, "poll").json()["wake"]
    assert current["delivery_id"] == newer
    snap = _snapshot(successor, current)
    assert _wake(client, successor, "issue", **snap).json()["issue"] == "granted"
    received, = _wake(client, successor, "context", **snap).json()["deliveries"]
    assert received["payload"].endswith("newer")


@pytest.mark.parametrize("case", ["admitted", "terminal", "incomplete", "stale", "other_owner"])
def test_issue_rejections_leave_the_wake_unchanged(client, relay_admission_clock, case):
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    snap = _snapshot(base, wake)
    if case == "admitted":
        assert _wake(client, base, "admitted", **snap).status_code == 200
    if case == "terminal":
        assert _wake(client, base, "terminal", **snap, terminal_message_id="msg_terminal_issue").status_code == 200
    before = _wake(client, base, "poll").json()["wake"]
    request = {
        "incomplete": {k: v for k, v in snap.items() if k != "native_input_id"},
        "stale": {**snap, "generation": wake["generation"] + 1},
        "other_owner": {**snap, "owner_id": "opencode-owner-" + "f" * 32},
    }.get(case, snap)
    refused = _wake(client, base, "issue", **request)
    assert refused.status_code == (422 if case == "incomplete" else 409), refused.text
    assert _wake(client, base, "poll").json()["wake"] == before


def _anchor_unchanged(client, base, wake):
    again = _wake(client, base, "poll").json()["wake"]
    assert (again["delivery_id"], again["generation"]) == (wake["delivery_id"], wake["generation"])
    return again


def test_unsubmitted_proof_releases_an_acked_anchor_and_the_next_delivery_wakes(client, relay_admission_clock):
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, "first", relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    assert wake["unissued"] is True
    assert _wake(client, base, "issue", **_snapshot(base, wake)).json()["issue"] == "granted"
    assert _wake(client, base, "poll").json()["wake"]["unissued"] is False
    _ordinary_ack(client, relay_admission_clock)
    skipped = _wake(client, base, "issue", **_snapshot(base, wake), unsubmitted=True)
    assert skipped.status_code == 200 and skipped.json()["issue"] == "skipped"
    assert _wake(client, base, "poll").json()["wake"] is None
    second = _send(client, base, "second", relay_admission_clock=relay_admission_clock).json()
    nxt = _wake(client, base, "poll").json()["wake"]
    assert nxt["delivery_id"] == second["deliveries"][0]["delivery_id"] and nxt["generation"] > wake["generation"]
    assert nxt["unissued"] is True
    assert _wake(client, base, "issue", **_snapshot(base, nxt)).json()["issue"] == "granted"


@pytest.mark.parametrize("case", ["marker_absent", "anchor_pending", "claimed", "issued_null"])
def test_unsubmitted_never_authorizes_unless_every_release_condition_holds(client, relay_admission_clock, case):
    from storage.sqlite_schema import RelayOpenCodeWakeRecord

    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    snap = _snapshot(base, wake)
    if case == "issued_null":
        store = client.app.state.pallium_service._storage
        with store._relay_session_factory() as db:
            db.get(RelayOpenCodeWakeRecord, base["endpoint_id"]).issued = None
            db.commit()
        _ordinary_ack(client, relay_admission_clock)
    else:
        assert _wake(client, base, "issue", **snap).json()["issue"] == "granted"
        if case == "claimed":
            assert _wake(client, base, "context", **snap).status_code == 200  # wake-claimed
            # delivery stays claimed (not acked): anchor is not delivered either way
        elif case != "anchor_pending":
            _ordinary_ack(client, relay_admission_clock)
    extra = {} if case == "marker_absent" else {"unsubmitted": True}
    result = _wake(client, base, "issue", **snap, **extra)
    expected = "legacy" if case in ("marker_absent", "anchor_pending") else "unreleased"
    assert result.status_code == 200 and result.json()["issue"] == expected, result.text
    _anchor_unchanged(client, base, wake)


def test_claimed_then_acked_anchor_is_never_released_by_the_marker(client, relay_admission_clock):
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    snap = _snapshot(base, wake)
    assert _wake(client, base, "issue", **snap).json()["issue"] == "granted"
    claimed, = _wake(client, base, "context", **snap).json()["deliveries"]
    assert client.post("/relay/deliveries/ack", json={
        "delivery_id": claimed["delivery_id"], "claim_token": claimed["claim_token"], **SCOPE}).status_code == 200
    assert _wake(client, base, "issue", **snap, unsubmitted=True).json()["issue"] == "unreleased"
    _anchor_unchanged(client, base, wake)


@pytest.mark.parametrize("bad", [False, "true", 1, None])
def test_unsubmitted_schema_requires_strict_true(client, relay_admission_clock, bad):
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    assert _wake(client, base, "issue", **_snapshot(base, wake), unsubmitted=bad).status_code == 422


@pytest.mark.parametrize("operation", ["poll", "context", "admitted", "terminal", "enroll"])
def test_unsubmitted_on_a_non_issue_operation_is_422(client, relay_admission_clock, operation):
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    extra = {} if operation in ("poll", "enroll") else _snapshot(base, wake)
    if operation == "terminal":
        extra["terminal_message_id"] = "msg_x"
    assert _wake(client, base, operation, **extra, unsubmitted=True).status_code == 422


def test_unsubmitted_with_a_stale_generation_is_rejected_as_today(client, relay_admission_clock):
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    assert _wake(client, base, "issue", **_snapshot(base, wake)).json()["issue"] == "granted"
    _ordinary_ack(client, relay_admission_clock)
    stale = {**_snapshot(base, wake), "generation": wake["generation"] + 1}
    assert _wake(client, base, "issue", **stale, unsubmitted=True).status_code == 409
    _anchor_unchanged(client, base, wake)


def test_marked_issue_at_issued_zero_with_a_pending_anchor_grants(client, relay_admission_clock):
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    snap = _snapshot(base, wake)
    marked = _wake(client, base, "issue", **snap, unsubmitted=True)
    assert marked.status_code == 200 and marked.json()["issue"] == "granted", marked.text
    assert _wake(client, base, "poll").json()["wake"]["unissued"] is False


def test_marked_issue_skips_a_never_granted_settled_anchor_and_fences_a_late_unmarked_issue(
    client, relay_admission_clock
):
    # First unmarked issue never committed, marker outcome unknown to the plugin, ordinary ACK:
    # issued=0 plus a delivered anchor means no grant exists, so a marked retry takes the
    # never-issued skip; a delayed unmarked issue for the cleared binding is stale.
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    snap = _snapshot(base, wake)
    assert wake["unissued"] is True
    _ordinary_ack(client, relay_admission_clock)
    marked = _wake(client, base, "issue", **snap, unsubmitted=True)
    assert marked.status_code == 200 and marked.json()["issue"] == "skipped", marked.text
    late = _wake(client, base, "issue", **snap)
    assert late.status_code == 409 and "stale" in late.text, late.text
    _send(client, base, relay_admission_clock=relay_admission_clock)
    nxt = _wake(client, base, "poll").json()["wake"]
    assert nxt["generation"] > wake["generation"] and nxt["unissued"] is True
    assert _wake(client, base, "issue", **_snapshot(base, nxt)).json()["issue"] == "granted"


def test_marked_issue_ordering_server_cannot_tell_a_stale_marker(client, relay_admission_clock):
    # Documents why the plugin's owner-lifetime open-marker fence is the guard: once the anchor is ACKed, a late
    # marked issue is skipped whoever sent it.
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    snap = _snapshot(base, wake)
    assert _wake(client, base, "issue", **snap).json()["issue"] == "granted"
    assert _wake(client, base, "issue", **snap, unsubmitted=True).json()["issue"] == "legacy"  # anchor pending
    _ordinary_ack(client, relay_admission_clock)
    assert _wake(client, base, "issue", **snap, unsubmitted=True).json()["issue"] == "skipped"


def test_marked_issue_authorizes_atomically_so_a_later_ack_cannot_reopen_legacy(client, relay_admission_clock):
    base = _setup(client, relay_admission_clock=relay_admission_clock)
    _send(client, base, relay_admission_clock=relay_admission_clock)
    wake = _wake(client, base, "poll").json()["wake"]
    snap = _snapshot(base, wake)
    assert _wake(client, base, "issue", **snap).json()["issue"] == "granted"
    assert _wake(client, base, "issue", **snap, unsubmitted=True).json()["issue"] == "legacy"
    _ordinary_ack(client, relay_admission_clock)
    assert _wake(client, base, "issue", **snap, unsubmitted=True).json()["issue"] == "skipped"
    late = _wake(client, base, "issue", **snap)
    assert late.status_code == 409 and "stale" in late.text, late.text
