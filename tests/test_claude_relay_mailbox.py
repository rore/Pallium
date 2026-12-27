"""A Claude session has one Relay mailbox, whatever project it works in."""
import asyncio
import json
import os
import threading
import time
from pathlib import Path

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from app.claude_wake import drain_claude_relay_wakes, recover_claude_relay_wakes
from app.mcp import context
from app.mcp.server import create_server
from storage.sqlite_schema import RelaySessionRecord
from tests.test_claude_code_integration import _load_claude_hook
from tests.test_claude_wake_scope_move import A, B, CRED, SID, _saved_move, _state, harness  # noqa: F401
from tests.test_relay_mcp_tools import _SCOPE, asgi_get, asgi_post, relay_app  # noqa: F401


def _tools(h, monkeypatch) -> list:
    """Real tools of this verified session over the harness routes. Returns the requests they make."""
    monkeypatch.setenv("PALLIUM_AGENT_REF", "claude-code")
    monkeypatch.setenv("PALLIUM_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.delenv("PALLIUM_CONTAINER_REF", raising=False)
    monkeypatch.delenv("PALLIUM_THREAD_REF", raising=False)
    monkeypatch.setattr(context, "_host_claude_session", lambda _: SID)
    monkeypatch.setattr(context, "_hook_state_dir", lambda: Path(h.common["SESSIONS_DIR"]).parent)
    async_client, requests = httpx.AsyncClient, []

    class Recorded(httpx.ASGITransport):
        async def handle_async_request(self, request):
            requests.append((request.method, request.url.path))
            return await super().handle_async_request(request)

    def bind_client(**kwargs):
        kwargs.setdefault("transport", Recorded(app=h.http.app))
        return async_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", bind_client)
    return requests


def _call(tool, **arguments) -> str:
    async def call():
        result, _ = await create_server().call_tool(f"pallium_relay_{tool}", arguments)
        return result[0].text

    try:
        return asyncio.run(call())
    except ToolError as refused:
        return str(refused)


def _state_file(h) -> Path:
    return Path(h.common["SESSIONS_DIR"]) / f"{SID}.json"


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
        other = post("/relay/turn", runtime="claude-code", session_ref=SID, container_ref=B)["session"]
        secondary = post("/relay/messages", sender_runtime="codex", sender_session_ref="sender",
                         container_ref=A, recipient=other["endpoint_id"], payload="second mailbox only")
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


@pytest.mark.parametrize("damage", ["not-json", "list", "no-endpoint", "no-generation", "boolean-generation"])
def test_damaged_state_uses_no_project_at_all(harness, monkeypatch, damage):
    h = harness
    state = json.loads(_state_file(h).read_text(encoding="utf-8"))
    if damage == "no-endpoint":
        state.pop("last_confirmed_endpoint_id")
    elif damage == "no-generation":
        state.pop("last_confirmed_scope_generation")
    elif damage == "boolean-generation":
        state["last_confirmed_scope_generation"] = True
    _state_file(h).write_text({"not-json": "{", "list": "[]"}.get(damage) or json.dumps(state), encoding="utf-8")
    before = _addresses(h)
    requests = _tools(h, monkeypatch)
    for tool, arguments in (("receive", {}), ("send", {
        "message": "x", "recipient": before[0][0], "sender_runtime": "claude-code", "sender_session_ref": SID,
    })):
        assert "not confirmed" in _call(tool, container_ref=B, **arguments)
    assert requests == []
    h.cwd[0] = B
    h.common["resolve_container_ref"](str(Path(__file__).parent), SID, True, False)  # a later save keeps it damaged
    h.natural_prompt()
    h.run_stop()
    assert h.turns == [] and _addresses(h) == before


@pytest.mark.parametrize("reached", [True, False])
def test_first_project_asked_for_keeps_the_mailbox_when_its_answer_is_lost(harness, reached):
    h = harness
    turn, sid = h.common["relay_turn"], "first-answer-lost"
    asked = []

    def request(method, path, body, **_):
        asked.append((method, body["container_ref"]))
        if len(asked) == 1 and not reached:
            return None
        response = h.http.request(method, path, **({"params": body} if method == "GET" else {"json": body}))
        return response.json() if len(asked) > 1 else None

    assert turn("claude-code", sid, A, request=request) is None
    assert turn("claude-code", sid, B, request=request)["session"]["container_ref"] == A
    assert asked == [("POST", A), ("GET", A), ("POST", A)]


def test_concurrent_first_prompts_create_one_address(harness):
    h = harness
    sid, asked, gate = "two-first-prompts", [], threading.Barrier(2)

    def request(method, path, body, **_):
        asked.append(body["container_ref"])
        return h.http.request(method, path, **({"params": body} if method == "GET" else {"json": body})).json()

    def first(project):
        gate.wait(5)
        h.common["relay_turn"]("claude-code", sid, project, request=request)

    threads = [threading.Thread(target=first, args=(project,)) for project in (A, B)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert asked and len(set(asked)) == 1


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
    h.common["close_claude_wake"](SID, A, ending=True)
    window(new)
    recover_claude_relay_wakes(h.registry, h.relay)
    assert _state(h.registry, A) == "idle"
    h.send()
    assert h.woke.wait(5)
    drain_claude_relay_wakes(h.registry)
    assert h.transport[0][:2] == (new["CLAUDE_CODE_MESSAGING_SOCKET"], "replacement-token")
    assert h.natural_prompt().count("D-payload") == 1


def test_the_window_that_ends_still_closes_its_own_enrollment(harness):
    h = harness
    h.common["close_claude_wake"](SID, A, ending=True)
    assert _state(h.registry, A) is None


def test_old_state_that_names_a_mailbox_is_never_swept(harness):
    h = harness
    old = time.time() - 400 * 86400
    plain = _state_file(h).with_name("no-mailbox.json")
    plain.write_text(json.dumps({"container_ref": A}), encoding="utf-8")
    broken = _state_file(h).with_name("broken.json")
    broken.write_text("{", encoding="utf-8")
    for path in (_state_file(h), plain, broken):
        os.utime(path, (old, old))
    h.common["_sweep_old_session_pins"]()
    assert _state_file(h).exists() and broken.exists() and not plain.exists()


# --- the service refuses a write to anything but the named endpoint ----------

WRITES = {
    "/relay/sessions/name": {"alias": "guarded"},
    "/relay/sessions/work-refs/attach": {"scope_ref": "git:example.test/x/y", "local_ref": "branch:one"},
    "/relay/sessions/work-refs/detach": {"scope_ref": "git:example.test/x/y", "local_ref": "branch:one"},
    "/relay/sessions/close": {},
    "/relay/messages": {"payload": "guarded"},
}


def _write(h, route, **expected):
    own = {"runtime": "claude-code", "session_ref": SID}
    if route == "/relay/messages":
        own = {"sender_runtime": "claude-code", "sender_session_ref": SID, "recipient": _addresses(h)[0][0]}
    return h.http.post(route, json={**own, "container_ref": A, **WRITES[route], **expected}).status_code


@pytest.mark.parametrize("route", WRITES)
def test_a_write_names_its_exact_endpoint(harness, route):
    h = harness
    (endpoint, _, _), = _addresses(h)
    exact = {"expected_endpoint_id": endpoint, "expected_scope_generation": 0}

    def saved():
        with h.relay._store._relay_session_factory() as db:
            return "\n".join(line for line in db.connection().connection.driver_connection.iterdump()
                             if "INSERT" in line)

    before = saved()
    assert _write(h, route, **{**exact, "expected_endpoint_id": "relay-session-" + "0" * 32}) == 409
    assert _write(h, route, **{**exact, "expected_scope_generation": 1}) == 409
    for key in exact:
        assert _write(h, route, **{key: exact[key]}) == 422
    assert saved() == before
    with h.relay._store._relay_session_factory.begin() as db:
        db.get(RelaySessionRecord, endpoint).state = "unreachable"
    assert _write(h, route, **exact) == 409 and _addresses(h) == [(endpoint, A, "unreachable")]
    with h.relay._store._relay_session_factory.begin() as db:
        db.get(RelaySessionRecord, endpoint).state = "active"
    assert _write(h, route, **exact) == 200


@pytest.mark.parametrize("state,project,status", [
    ("active", A, 200), ("unreachable", A, 409), ("closed", A, 409), ("active", B, 409),
])
def test_a_reading_turn_never_moves_or_revives_an_address(harness, state, project, status):
    h = harness
    (endpoint, _, _), = _addresses(h)
    with h.relay._store._relay_session_factory.begin() as db:
        db.get(RelaySessionRecord, endpoint).state = state
    response = h.http.post("/relay/turn", json={
        "runtime": "claude-code", "session_ref": SID, "container_ref": project, "register_session": False,
        "previous_container_ref": A, "previous_endpoint_id": endpoint, "previous_scope_generation": 0,
    })
    assert response.status_code == status, response.text
    assert _addresses(h) == [(endpoint, A, state)]


# --- a session is only ever itself -------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["send", "name"])
async def test_managed_tools_refuse_an_identity_mismatch_before_writing(
    operation, monkeypatch, tmp_path, relay_app, asgi_post,
):
    scope = _SCOPE["container_ref"]
    other = await asgi_post("/relay/turn", {
        **_SCOPE, "runtime": "claude-code", "session_ref": "other-session",
    })
    endpoint = other["session"]["endpoint_id"]
    monkeypatch.setenv("PALLIUM_AGENT_REF", "claude-code")
    monkeypatch.setenv("PALLIUM_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.delenv("PALLIUM_CONTAINER_REF", raising=False)
    monkeypatch.delenv("PALLIUM_THREAD_REF", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "fixture-socket")
    monkeypatch.setattr(context, "_host_claude_session", lambda _: "current-session")
    monkeypatch.setattr(context, "_hook_state_dir", lambda: tmp_path)
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "other-session.json").write_text(json.dumps({
        "last_confirmed_container_ref": scope,
        "last_confirmed_endpoint_id": endpoint,
        "last_confirmed_scope_generation": 0,
    }), encoding="utf-8")

    writes = []

    class RecordWrites(httpx.ASGITransport):
        async def handle_async_request(self, request):
            if request.method == "POST":
                writes.append(request.url.path)
            return await super().handle_async_request(request)

    async_client = httpx.AsyncClient

    def bind_client(**kwargs):
        kwargs.setdefault("transport", RecordWrites(app=relay_app))
        return async_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", bind_client)
    server = create_server()
    if operation == "send":
        args = {"sender_runtime": "claude-code", "sender_session_ref": "other-session",
                "recipient": endpoint, "message": "fixture"}
    else:
        args = {"current_runtime": "claude-code", "current_session_ref": "other-session", "name": "fixture"}
    try:
        await server.call_tool(f"pallium_relay_{operation}", {**_SCOPE, **args})
    except ToolError:
        if writes:
            raise
    assert writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["managed", "hookless", "configured-hookless"])
async def test_mcp_first_receive_uses_the_right_registration_path(
    mode, monkeypatch, relay_app, asgi_get, asgi_post,
):
    session_ref = "new-session"
    first_project = "git:example.test/first"
    second_project = "git:example.test/second"
    hook = _load_claude_hook("session_start", monkeypatch)
    common = hook.resolve_container_ref.__globals__
    if mode == "managed":
        assert common["_cache_provisional_identity_context"](session_ref, {
            "cwd": "fixture-cwd", "repo_config_fingerprint": "fixture-fingerprint",
        })
        assert "last_confirmed_endpoint_id" not in common["_read_session_state"](session_ref)
    else:
        assert common["_read_session_state"](session_ref) is None
    monkeypatch.setattr(context, "_hook_state_dir", lambda: common["SESSIONS_DIR"].parent)
    monkeypatch.setattr(context, "_host_claude_session", lambda _: session_ref)
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "fixture-socket")
    monkeypatch.setenv("PALLIUM_AGENT_REF", "claude-code")
    monkeypatch.setenv("PALLIUM_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.delenv("PALLIUM_CONTAINER_REF", raising=False)
    monkeypatch.delenv("PALLIUM_THREAD_REF", raising=False)
    if mode == "configured-hookless":
        monkeypatch.setenv("PALLIUM_CONTAINER_REF", second_project)
        monkeypatch.setenv("PALLIUM_THREAD_REF", session_ref)

    async_client = httpx.AsyncClient

    def bind_client(**kwargs):
        kwargs.setdefault("transport", httpx.ASGITransport(app=relay_app))
        return async_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", bind_client)
    identity = {"runtime": "claude-code", "session_ref": session_ref}
    second_scope = {**identity, "container_ref": second_project}
    server = create_server()
    if mode == "managed":
        with pytest.raises(ToolError, match="not confirmed"):
            await server.call_tool("pallium_relay_receive", {"container_ref": second_project})
        first_scope = {**identity, "container_ref": first_project}
        await asgi_post("/relay/turn", first_scope)
        assert len(await asgi_get("/relay/sessions", first_scope)) == 1
        assert await asgi_get("/relay/sessions", second_scope) == []
    else:
        await server.call_tool("pallium_relay_receive", {"container_ref": second_project})
        created, = await asgi_get("/relay/sessions", second_scope)
        await asgi_post("/relay/sessions/close", second_scope)
        closed, = await asgi_get("/relay/sessions", second_scope)
        assert closed["closed_at"] is not None
        await server.call_tool("pallium_relay_receive", {"container_ref": second_project})
        reopened, = await asgi_get("/relay/sessions", second_scope)
        assert reopened["endpoint_id"] == created["endpoint_id"]
        assert reopened["closed_at"] is None
