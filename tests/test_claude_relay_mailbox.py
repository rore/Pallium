"""A session has one Relay mailbox per host profile, whatever project it works in: real hooks, tools and wakes."""
import asyncio
import json
from dataclasses import replace

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from app.claude_wake import drain_claude_relay_wakes, recover_claude_relay_wakes
from app.mcp import context
from app.mcp.server import create_server
from storage.sqlite_schema import RelaySessionRecord
from tests.test_claude_code_integration import _load_claude_hook
from tests.test_claude_wake_scope_move import _KEY, A, B, CRED, SID, _older_address, _row, harness  # noqa: F401
from tests.test_relay_mcp_tools import _SCOPE, asgi_get, asgi_post, relay_app  # noqa: F401


def _tools(h, monkeypatch) -> None:
    """The real tools of this session, over the harness routes."""
    monkeypatch.setenv("PALLIUM_AGENT_REF", "claude-code")
    monkeypatch.setenv("PALLIUM_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.delenv("PALLIUM_CONTAINER_REF", raising=False)
    monkeypatch.delenv("PALLIUM_THREAD_REF", raising=False)
    monkeypatch.setattr(context, "_host_claude_session", lambda _: SID)
    async_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(
        **{"transport": httpx.ASGITransport(app=h.http.app), **kwargs}))


def _call(tool, **arguments) -> str:
    async def call():
        result, _ = await create_server().call_tool(f"pallium_relay_{tool}", arguments)
        return result[0].text

    try:
        return asyncio.run(call())
    except ToolError as refused:
        return str(refused)


def _typed_prompt(h) -> str:
    """The harness prompt is a wake notice. This one comes from a person."""
    with pytest.MonkeyPatch.context() as scoped:
        scoped.setattr(h.prompt, "read_hook_input", lambda: {"session_id": SID, "cwd": ".", "prompt": "a typed prompt"})
        return h.natural_prompt()


def _addresses(h) -> list:
    with h.relay._store._relay_session_factory() as db:
        return sorted((row.id, row.container_ref, row.state) for row in db.query(RelaySessionRecord)
                      .filter(RelaySessionRecord.session_ref == SID))


@pytest.mark.parametrize("occupied", [False, True])
def test_exact_send_and_reply_wake_the_same_mailbox_from_another_project(harness, monkeypatch, occupied):
    h = harness

    def post(route, **payload):
        response = h.http.post(route, json=payload)
        assert response.status_code == 200, response.text
        return response.json()

    def sessions(project):
        response = h.http.get("/relay/sessions", params={
            "runtime": "claude-code", "session_ref": SID, "container_ref": project,
        })
        assert response.status_code == 200, response.text
        return response.json()

    def delivery(message):
        response = h.http.get(f"/relay/messages/{message['message_id']}", params={
            "container_ref": A,
        })
        assert response.status_code == 200, response.text
        return response.json()["deliveries"][0]

    mailbox = sessions(A)[0]
    peer = post("/relay/turn", runtime="codex", session_ref="sender", container_ref=A)["session"]
    secondary = None
    if occupied:
        other = _older_address(h)
        secondary = post("/relay/messages", sender_runtime="codex", sender_session_ref="sender",
                         container_ref=A, recipient=other, payload="second mailbox only")
    before = sessions(B)

    h.cwd[0] = B
    h.run_stop()
    first = post("/relay/messages", sender_runtime="codex", sender_session_ref="sender",
                 container_ref=A, recipient=mailbox["endpoint_id"], payload="message for the original mailbox")
    assert h.woke.wait(5), "exact-address send must wake the original mailbox"
    drain_claude_relay_wakes(h.registry)
    output = h.natural_prompt()
    assert output.count("message for the original mailbox") == 1
    assert "second mailbox only" not in output
    assert (delivery(first)["state"], delivery(first)["attempts"]) == ("delivered", 1)
    assert len(h.transport) == 1
    h.run_stop()

    _tools(h, monkeypatch)

    async def send_from_second_project():
        result, _ = await create_server().call_tool("pallium_relay_send", {
            "message": "outbound from the work project", "recipient": peer["endpoint_id"],
            "sender_runtime": "claude-code", "sender_session_ref": SID, "container_ref": B,
        })
        return json.loads(result[0].text)

    outbound = asyncio.run(send_from_second_project())
    assert outbound["sender_endpoint_id"] == mailbox["endpoint_id"]
    claimed = post("/relay/turn", runtime="codex", session_ref="sender", container_ref=A)["deliveries"]
    assert [item["message_id"] for item in claimed] == [outbound["message_id"]]
    h.woke.clear()
    returned = post("/relay/replies", delivery_id=claimed[0]["delivery_id"], receipt=claimed[0]["receipt"],
                    container_ref=A, payload="reply for the original mailbox")
    assert h.woke.wait(5), "reply must wake the same mailbox"
    drain_claude_relay_wakes(h.registry)
    output = h.natural_prompt()
    assert output.count("reply for the original mailbox") == 1
    assert "second mailbox only" not in output
    assert (delivery(returned)["state"], delivery(returned)["attempts"]) == ("delivered", 1)
    assert len(h.transport) == 2
    assert sessions(A)[0]["endpoint_id"] == mailbox["endpoint_id"]
    assert sessions(A)[0]["scope_generation"] == mailbox["scope_generation"]
    assert sessions(B) == before
    if secondary:
        assert (delivery(secondary)["state"], delivery(secondary)["attempts"]) == ("pending", 0)


@pytest.mark.parametrize("tool,arguments", [
    ("name", {"current_runtime": "claude-code", "current_session_ref": SID, "name": "renamed"}),
    ("attach_work_ref", {"scope_ref": "git:example.test/x/y", "local_ref": "branch:one"}),
    ("receive", {}),
    ("address", {}),
])
def test_every_own_session_tool_uses_the_mailbox_from_another_project(harness, monkeypatch, tool, arguments):
    h = harness
    (endpoint, _, _), = _addresses(h)
    _tools(h, monkeypatch)
    answer = _call(tool, container_ref=B, **arguments)
    assert "Error" not in answer and (tool == "receive" or endpoint in answer or A in answer), answer
    assert _addresses(h) == [(endpoint, A, "active")]


@pytest.mark.parametrize("same_socket", [True, False])
def test_a_replaced_window_ending_leaves_the_new_window_wakeable(harness, monkeypatch, same_socket):
    h = harness
    old = {"CLAUDE_CODE_MESSAGING_SOCKET": CRED["socket_path"], "CLAUDE_CODE_MESSAGING_TOKEN": CRED["token"]}
    new = {**old, "CLAUDE_CODE_MESSAGING_TOKEN": "replacement-token"}
    if not same_socket:
        new["CLAUDE_CODE_MESSAGING_SOCKET"] = CRED["socket_path"] + "-new"

    def window(env):
        for key, value in env.items():
            monkeypatch.setenv(key, value)

    window(new)
    h.cwd[0] = B
    h.run_stop()                                   # the new window is idle, working in B
    window(old)
    h.common["close_claude_wake"](SID, credential_loss=False, ending=True)
    window(new)
    recover_claude_relay_wakes(h.registry, h.relay)
    assert _row(h.registry).state == "idle"
    h.send()
    assert h.woke.wait(5)
    drain_claude_relay_wakes(h.registry)
    assert h.transport[0][:2] == (new["CLAUDE_CODE_MESSAGING_SOCKET"], "replacement-token")
    assert h.natural_prompt().count("D-payload") == 1


def test_the_window_that_ends_still_closes_its_own_enrollment(harness):
    h = harness
    h.common["close_claude_wake"](SID, credential_loss=False, ending=True)
    assert _row(h.registry) is None


def test_a_wake_that_arrives_after_the_close_leaves_the_mailbox_closed(harness):
    h = harness
    endpoint = _addresses(h)[0][0]
    delivery = h.send()
    assert h.http.post("/relay/sessions/close", json={
        "runtime": "claude-code", "session_ref": SID, "container_ref": A,
        "session_namespace": h.common["SESSION_NAMESPACE"]}).status_code == 200
    assert "D-payload" not in h.natural_prompt()
    h.run_stop()
    assert _addresses(h) == [(endpoint, A, "closed")] and h.deliveries() == [("pending", 0, A)]
    assert _typed_prompt(h).count("D-payload") == 1
    assert _addresses(h) == [(endpoint, A, "active")] and h.acks == [(delivery, 200)]


def _make_unreachable(h) -> None:
    with h.relay._store._relay_session_factory.begin() as db:
        db.query(RelaySessionRecord).filter(RelaySessionRecord.session_ref == SID).update({"state": "unreachable"})


@pytest.mark.parametrize("waiting", [False, True], ids=["empty", "mail waiting"])
def test_a_tool_never_revives_an_unreachable_mailbox_but_its_own_window_does(harness, monkeypatch, waiting):
    """Only the registration of the window itself shows that a wake can reach it again."""
    h = harness
    endpoint = _addresses(h)[0][0]
    delivery = h.send() if waiting else None
    _make_unreachable(h)
    h.cwd[0] = B
    _tools(h, monkeypatch)
    assert '"deliveries":[]' in _call("receive", container_ref=B).replace(" ", "")
    assert _addresses(h) == [(endpoint, A, "unreachable")]
    assert h.deliveries() == ([("pending", 0, A)] if waiting else [])

    output = h.natural_prompt()  # A wake notice: its hook registers the window before it reads mail.
    assert output.count("D-payload") == int(waiting)
    assert _addresses(h) == [(endpoint, A, "active")]
    assert h.acks == ([(delivery, 200)] if waiting else [])


def test_a_tool_that_reads_mail_leaves_a_waiting_window_wakeable(harness, monkeypatch):
    """A background task may read mail after the turn ended. No Stop follows to make the window idle again."""
    h = harness
    h.run_stop()
    _tools(h, monkeypatch)
    assert '"deliveries":[]' in _call("receive", container_ref=B).replace(" ", "")
    assert _row(h.registry).state == "idle"
    h.send()
    assert h.woke.wait(5)
    drain_claude_relay_wakes(h.registry)
    assert h.natural_prompt().count("D-payload") == 1 and len(h.transport) == 1


def _unsavable(h, monkeypatch, tmp_path):
    """No hook can save state. Returns a function that starts the next hook, each a process of its own."""
    blocked = tmp_path / "a file, not a folder"
    blocked.write_text("", encoding="utf-8")
    commons = [getattr(h, name).relay_turn.__globals__ for name in ("stop", "prompt")]
    for common in commons:
        monkeypatch.setitem(common, "SESSIONS_DIR", blocked / "sessions")

    def fresh():
        assert blocked.read_text(encoding="utf-8") == "" and h.common["_read_session_state"](SID) is None
        for common in commons:
            common["_unsaved_mailboxes"].clear()
    fresh()
    return fresh


def test_a_session_whose_state_cannot_be_saved_still_wakes(harness, monkeypatch, tmp_path):
    h = harness
    fresh = _unsavable(h, monkeypatch, tmp_path)
    h.registry._registrations.clear()
    h.natural_prompt()
    fresh()
    h.run_stop()
    for number in (1, 2):
        delivery = h.send()
        assert h.woke.wait(5), number
        h.woke.clear()
        drain_claude_relay_wakes(h.registry)
        fresh()
        assert h.natural_prompt().count("D-payload") == 1 and h.acks[-1] == (delivery, 200)
        fresh()
        h.run_stop()
    assert len(h.transport) == 2 and h.deliveries() == [("delivered", 1, A)] * 2


@pytest.mark.parametrize("known", [True, False], ids=["", "profile without a mailbox"])
def test_hooks_without_a_turn_find_a_mailbox_that_could_not_be_saved(harness, monkeypatch, tmp_path, known):
    """A turn that ends on an API error, and the end of the session, ask only for this profile's own mailbox."""
    h = harness
    fresh = _unsavable(h, monkeypatch, tmp_path)
    if not known:
        with h.relay._store._relay_session_factory.begin() as db:
            db.query(RelaySessionRecord).filter(RelaySessionRecord.session_ref == SID).update({"session_namespace": None})
    for name, state in (("stop_failure", "idle"), ("session_end", None)):
        fresh()
        hook = _load_claude_hook(name, monkeypatch)
        for function in ("register_claude_wake", "close_claude_wake", "start_hook_deadline"):
            if hasattr(hook, function):
                monkeypatch.setattr(hook, function, h.common[function])
        monkeypatch.setattr(hook, "read_hook_input", lambda: {"session_id": SID, "cwd": "."})
        try:
            hook.main()
        except SystemExit as exited:
            assert exited.code == 0
        row = _row(h.registry)
        assert (row and row.state) == (state if known else "busy"), name


# --- an address from before profiles were recorded ---------------------------

def _before_profiles(h) -> str:
    """Make this session's address and wake row the ones an earlier version left."""
    (endpoint, _, _), = _addresses(h)
    with h.relay._store._relay_session_factory.begin() as db:
        db.get(RelaySessionRecord, endpoint).session_namespace = None
    (h.common["SESSIONS_DIR"] / f"{SID}.json").unlink()
    row = h.registry._registrations.pop(_KEY(h))
    h.registry._registrations[_KEY(h)[:3]] = replace(row, session_namespace=None)
    return endpoint


def _bind(h, endpoint) -> int:
    return h.relay._store.relay_bind_sessions([{
        "endpoint_id": endpoint, "runtime": "claude-code", "session_ref": SID, "scope_generation": 0,
        "session_namespace": h.common["SESSION_NAMESPACE"]}])


@pytest.mark.parametrize("project", [A, B])
def test_a_session_left_off_the_list_keeps_its_mail_and_works_once_it_is_added(harness, project):
    h = harness
    endpoint = _before_profiles(h)
    delivery = h.send(recipient=endpoint)
    h.cwd[0] = project
    for typed in (True, False):  # A wake notice only looks for mail. A typed prompt gets the refusal.
        assert "D-payload" not in (_typed_prompt(h) if typed else h.natural_prompt())
        h.run_stop()
    assert h.turn_statuses[0] == 409
    assert h.deliveries() == [("pending", 0, A)] and h.acks == [] and _addresses(h) == [(endpoint, A, "active")]

    assert _bind(h, endpoint) == 1
    assert h.natural_prompt().count("D-payload") == 1
    assert h.deliveries() == [("delivered", 1, A)] and h.acks == [(delivery, 200)]
    h.run_stop()
    assert list(h.registry._registrations) == [_KEY(h)] and h.registry._registrations[_KEY(h)].idle
    h.transport.clear()
    h.woke.clear()
    h.send(recipient=endpoint)
    assert h.woke.wait(5)
    drain_claude_relay_wakes(h.registry)
    assert h.natural_prompt().count("D-payload") == 1
    assert len(h.transport) == 1 and h.deliveries() == [("delivered", 1, A)] * 2
    assert _addresses(h) == [(endpoint, A, "active")]


def test_a_wake_sent_before_the_binding_is_settled_after_it(harness):
    h = harness
    h.run_stop()
    h.send()
    assert h.woke.wait(5)
    drain_claude_relay_wakes(h.registry)
    assert _row(h.registry).state == "wake_inflight"
    endpoint = _before_profiles(h)
    assert _bind(h, endpoint) == 1
    assert h.natural_prompt().count("D-payload") == 1
    assert list(h.registry._registrations) == [_KEY(h)] and h.registry._registrations[_KEY(h)].state == "busy"
    recover_claude_relay_wakes(h.registry, h.relay)
    assert len(h.transport) == 1 and h.deliveries() == [("delivered", 1, A)]


def test_two_profiles_with_one_session_id_wake_apart(harness, monkeypatch, tmp_path):
    h = harness
    h.run_stop()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "second-profile"))
    second = _load_claude_hook("stop", monkeypatch).relay_turn.__globals__
    assert second["SESSION_NAMESPACE"] != h.common["SESSION_NAMESPACE"]
    monkeypatch.setitem(second, "SESSIONS_DIR", h.common["SESSIONS_DIR"] / second["SESSION_NAMESPACE"][:16])
    for name in ("_build_opener", "relay_request"):
        monkeypatch.setitem(second, name, h.common[name])
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "second-socket")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "second-token")
    second["start_hook_deadline"](15, host_reserve=1)
    theirs = second["relay_turn"]("claude-code", SID, A, request=h.common["relay_request"])["session"]["endpoint_id"]
    assert second["register_claude_wake"](SID, idle=True) is True
    mine = h.common["session_mailbox"](SID)[1]
    assert mine != theirs and len(h.registry._registrations) == 2
    assert all(row.idle for row in h.registry._registrations.values())
    for recipient, socket in ((theirs, "second-socket"), (mine, CRED["socket_path"])):
        h.transport.clear()
        h.woke.clear()
        h.send(recipient=recipient)
        assert h.woke.wait(5)
        drain_claude_relay_wakes(h.registry)
        assert [args[0] for args in h.transport] == [socket]
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", CRED["socket_path"])
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", CRED["token"])
    assert h.natural_prompt().count("D-payload") == 1
    assert sorted(h.deliveries()) == [("delivered", 1, A), ("pending", 0, A)]


# --- a session is only ever itself -------------------------------------------

@pytest.mark.parametrize("owner", ["another profile", "an unlisted address"])
def test_a_managed_tool_cannot_act_for_an_address_outside_its_profile(harness, monkeypatch, owner):
    h = harness
    profile = {} if owner == "an unlisted address" else {"session_namespace": "b" * 64}
    other = h.relay.turn(runtime="claude-code", session_ref="other", container_ref=A, max_chars=1, **profile)["session"]

    def saved():
        with h.relay._store._relay_session_factory() as db:
            return sorted((row.id, row.alias, row.state) for row in db.query(RelaySessionRecord))

    before = saved()
    _tools(h, monkeypatch)
    for tool, arguments in (
        ("send", {"sender_runtime": "claude-code", "sender_session_ref": "other", "recipient": other["endpoint_id"], "message": "x"}),
        ("name", {"current_runtime": "claude-code", "current_session_ref": "other", "name": "taken-over"}),
    ):
        assert "are not this session" in _call(tool, container_ref=A, **arguments)
    assert saved() == before
    assert h.relay.pending_candidate(runtime="claude-code", session_ref="other", container_ref=A, **profile) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["managed", "configured project", "configured session"])
async def test_only_a_hookless_receive_opens_a_mailbox(mode, monkeypatch, relay_app, asgi_get, asgi_post):
    """A project or session id written into the tool's settings marks a setup without hooks."""
    session, project = "new-session", "git:example.test/second"
    monkeypatch.setattr(context, "_host_claude_session", lambda _: session)
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "fixture-socket")
    monkeypatch.setenv("PALLIUM_AGENT_REF", "claude-code")
    monkeypatch.setenv("PALLIUM_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.delenv("PALLIUM_CONTAINER_REF", raising=False)
    monkeypatch.delenv("PALLIUM_THREAD_REF", raising=False)
    if mode == "configured project":
        monkeypatch.setenv("PALLIUM_CONTAINER_REF", project)
    elif mode == "configured session":
        monkeypatch.setenv("PALLIUM_THREAD_REF", session)
    async_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(
        **{"transport": httpx.ASGITransport(app=relay_app), **kwargs}))
    own = {"runtime": "claude-code", "session_ref": session, "container_ref": project}
    server = create_server()
    await server.call_tool("pallium_relay_receive", {"container_ref": project})
    found = await asgi_get("/relay/sessions", own)
    if mode == "managed":
        assert found == []
        return
    await asgi_post("/relay/sessions/close", own)
    await server.call_tool("pallium_relay_receive", {"container_ref": project})
    reopened, = await asgi_get("/relay/sessions", own)
    assert reopened["endpoint_id"] == found[0]["endpoint_id"] and reopened["closed_at"] is None
