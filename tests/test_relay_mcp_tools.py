"""FastMCP tool-layer tests for pallium_relay_receive and pallium_relay_ack.

Tests the FastMCP tool wrapper behaviors that HTTP-layer tests cannot reach:
- Identity guard (PALLIUM_AGENT_REF / PALLIUM_THREAD_REF env var checks)
- claim_token secrecy (stripped before the model sees the result)
- One-delivery bounded receive and continuation paging
- Stale receipt rejection at tool level
- hook/MCP race (delivery claimed by hook is not reclaimed by MCP receive)
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

pytest.importorskip("mcp", reason="mcp[cli] not installed")

from app.config import AppConfig
from app.main import create_app
from app.mcp.client import PalliumMcpClient, _relay_transport_error
from app.mcp.server import create_server
from tests.config_helpers import DEMO_SEMANTIC_PACKAGES


@pytest.mark.asyncio
async def test_registered_send_message_id_schema():
    tool = next(item for item in await create_server().list_tools() if item.name == "pallium_relay_send")
    assert "message_id" not in tool.inputSchema.get("required", [])
    field = tool.inputSchema["properties"]["message_id"]
    assert {part.get("type") for part in field["anyOf"]} == {"string", "null"}
    string = next(part for part in field["anyOf"] if part.get("type") == "string")
    assert string["minLength"] == 1 and string["maxLength"] == 128
    assert "same ID after an uncertain response" in tool.description


@pytest.mark.asyncio
@pytest.mark.parametrize("expiry", ["omitted", None, 60, 604800])
async def test_registered_send_same_id_recovers_lost_committed_response(
    monkeypatch, relay_app, asgi_post, asgi_get, expiry,
):
    sender = "retry-sender"
    await asgi_post("/relay/turn", {"runtime": "codex", "session_ref": sender, **_SCOPE})
    target = (await asgi_post("/relay/turn", {"runtime": _RUNTIME, "session_ref": _SESSION, **_SCOPE}))["session"]
    lost = False
    requests = []

    class LoseCommittedResponse(httpx.ASGITransport):
        async def handle_async_request(self, request):
            nonlocal lost
            response = await super().handle_async_request(request)
            if request.method == "POST" and request.url.path == "/relay/messages":
                requests.append(json.loads(request.content))
                if not lost:
                    assert response.is_success
                    await response.aread()
                    await response.aclose()
                    lost = True
                    raise httpx.ReadError("committed response lost", request=request)
            return response

    async_client = httpx.AsyncClient

    def client(**kwargs):
        kwargs.setdefault("transport", LoseCommittedResponse(app=relay_app))
        return async_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    server = create_server()
    arguments = {
        "message": "תשובה → 你好 🌍", "recipient": target["endpoint_id"],
        "sender_runtime": "codex", "sender_session_ref": sender, "message_id": "retry-שלום",
    }
    if expiry != "omitted":
        arguments["expires_in_seconds"] = expiry
    error = tool_error_payload(await assert_tool_error(server, "pallium_relay_send", arguments))
    assert error["error_kind"] == "transport_unavailable"
    assert error["action"] == "check delivery status before retrying"
    assert lost and len(requests) == 1
    before = await asgi_get("/relay/messages/retry-שלום", _SCOPE)
    assert before["payload"] == arguments["message"]
    assert len(before["deliveries"]) == 1
    content, _ = await server.call_tool("pallium_relay_send", arguments)
    assert json.loads(content[0].text)["message_id"] == arguments["message_id"]
    assert requests[0] == requests[1]
    # Omission on an existing identity preserves its explicit finite/durable expiry.
    await server.call_tool("pallium_relay_send", {key: value for key, value in arguments.items() if key != "expires_in_seconds"})
    assert await asgi_get("/relay/messages/retry-שלום", _SCOPE) == before
    received, _ = await server.call_tool("pallium_relay_receive", {})
    deliveries = json.loads(received[0].text)["deliveries"]
    assert [delivery["message_id"] for delivery in deliveries] == [arguments["message_id"]]
    delivery = deliveries[0]
    assert delivery["delivery_id"] == before["deliveries"][0]["delivery_id"]
    await server.call_tool("pallium_relay_ack", {"delivery_id": delivery["delivery_id"], "receipt": delivery["receipt"]})
    await server.call_tool("pallium_relay_send", arguments)
    after = await asgi_get("/relay/messages/retry-שלום", _SCOPE)
    assert len(after["deliveries"]) == 1
    assert after["deliveries"][0]["state"] == "delivered"
    received, _ = await server.call_tool("pallium_relay_receive", {})
    assert json.loads(received[0].text)["deliveries"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [
    {"sender_session_ref": "other-sender"}, {"sender_runtime": "claude-code"},
    {"message": "changed"}, {"recipient": "other"}, {"expires_in_seconds": 60},
])
async def test_registered_send_same_id_conflicts_do_not_mutate(
    monkeypatch, asgi_post, asgi_get, changed,
):
    bind_asgi_work_refs(monkeypatch, asgi_post, asgi_get)
    for runtime, session in [("codex", "retry-sender"), ("codex", "other-sender"),
                             ("claude-code", "retry-sender"), (_RUNTIME, _SESSION)]:
        await asgi_post("/relay/turn", {"runtime": runtime, "session_ref": session, **_SCOPE})
    other = (await asgi_post("/relay/turn", {
        "runtime": _RUNTIME, "session_ref": "other-target", **_SCOPE,
    }))["session"]["endpoint_id"]
    arguments = {
        "message": "שלום 🌍", "recipient": f"{_RUNTIME}:{_SESSION}",
        "sender_runtime": "codex", "sender_session_ref": "retry-sender",
        "message_id": "retry-conflict", "expires_in_seconds": None,
    }
    server = create_server()
    await server.call_tool("pallium_relay_send", arguments)
    before = await asgi_get("/relay/messages/retry-conflict", _SCOPE)
    if "recipient" in changed:
        changed = {"recipient": other}
    error = tool_error_payload(await assert_tool_error(server, "pallium_relay_send", {**arguments, **changed}))
    assert error["status_code"] == 409
    assert await asgi_get("/relay/messages/retry-conflict", _SCOPE) == before
    received = await asgi_post("/relay/turn", {"runtime": _RUNTIME, "session_ref": _SESSION, **_SCOPE})
    assert [item["message_id"] for item in received["deliveries"]] == ["retry-conflict"]
    other_inbox = await asgi_post("/relay/turn", {"runtime": _RUNTIME, "session_ref": "other-target", **_SCOPE})
    assert other_inbox["deliveries"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", ["", "י" * 129, "י", "🌍" * 128, "omitted", None])
async def test_registered_send_identity_boundaries_and_generated_ids(
    monkeypatch, asgi_post, asgi_get, identity,
):
    bind_asgi_work_refs(monkeypatch, asgi_post, asgi_get)
    await asgi_post("/relay/turn", {"runtime": "codex", "session_ref": "boundary-sender", **_SCOPE})
    target = (await asgi_post("/relay/turn", {"runtime": _RUNTIME, "session_ref": _SESSION, **_SCOPE}))["session"]
    arguments = {
        "message": "שלום 🌍", "recipient": target["endpoint_id"],
        "sender_runtime": "codex", "sender_session_ref": "boundary-sender",
    }
    if identity != "omitted":
        arguments["message_id"] = identity
    server = create_server()
    if identity == "" or (identity is not None and len(identity) > 128):
        await assert_tool_error(server, "pallium_relay_send", arguments)
        received = await asgi_post("/relay/turn", {"runtime": _RUNTIME, "session_ref": _SESSION, **_SCOPE})
        assert received["deliveries"] == []
        return
    identifiers = []
    for _ in range(2):
        content, _ = await server.call_tool("pallium_relay_send", arguments)
        message_id = json.loads(content[0].text)["message_id"]
        identifiers.append(message_id)
        assert (await asgi_get(f"/relay/messages/{message_id}", _SCOPE))["payload"] == arguments["message"]
    generated = identity in ("omitted", None)
    assert (identifiers[0] != identifiers[1]) is generated
    if not generated:
        assert identifiers == [identity, identity]
    received = await asgi_post("/relay/turn", {"runtime": _RUNTIME, "session_ref": _SESSION, **_SCOPE})
    assert {item["message_id"] for item in received["deliveries"]} == set(identifiers)
    assert len(received["deliveries"]) == (2 if generated else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["pallium_relay_send", "pallium_relay_reply"])
async def test_registered_expiry_schema_is_optional_nullable_bounded_integer(tool):
    registered = next(item for item in await create_server().list_tools() if item.name == tool)
    schema = registered.inputSchema
    assert "expires_in_seconds" not in schema.get("required", [])
    field = schema["properties"]["expires_in_seconds"]
    assert "default" not in field
    assert {part.get("type") for part in field["anyOf"]} == {"integer", "null"}
    integer = next(part for part in field["anyOf"] if part.get("type") == "integer")
    assert integer["minimum"] == 60 and integer["maximum"] == 604800


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["pallium_relay_send", "pallium_relay_reply"])
@pytest.mark.parametrize("expiry", ["omitted", None, 60, 604800])
@pytest.mark.parametrize("relay_admission_clock", ["semantic"], indirect=True)
async def test_registered_expiry_presence_reaches_http_and_public_status(
    monkeypatch, asgi_post, asgi_get, tool, expiry, relay_app, relay_admission_clock,
):
    from storage import sqlite_queue

    recorded = []

    async def post(_client, path, payload, **kwargs):
        recorded.append((path, dict(payload)))
        return await asgi_post(path, payload)

    monkeypatch.setattr(PalliumMcpClient, "_post_or_error", post)
    storage = relay_app.state.pallium_service._storage
    native_time, native_begin = sqlite_queue.time, storage._begin_relay_immediate
    with relay_admission_clock(storage, expected_admissions=2):
        await asgi_post("/relay/turn", {"runtime": "codex", "session_ref": "expiry-sender", **_SCOPE})
        await asgi_post("/relay/turn", {"runtime": _RUNTIME, "session_ref": _SESSION, **_SCOPE})
    assert sqlite_queue.time is native_time
    assert storage._begin_relay_immediate == native_begin
    arguments = {"message": "תשובה → 你好"}
    if tool == "pallium_relay_send":
        arguments.update(recipient=f"{_RUNTIME}:{_SESSION}", sender_runtime="codex", sender_session_ref="expiry-sender")
    else:
        await asgi_post("/relay/messages", {
            "sender_runtime": "codex", "sender_session_ref": "expiry-sender",
            "recipient": f"{_RUNTIME}:{_SESSION}", "payload": "question", "expires_in_seconds": None, **_SCOPE,
        })
        claimed = (await asgi_post("/relay/turn", {"runtime": _RUNTIME, "session_ref": _SESSION, **_SCOPE}))["deliveries"][0]
        arguments.update(delivery_id=claimed["delivery_id"], receipt=claimed["receipt"])
    if expiry != "omitted":
        arguments["expires_in_seconds"] = expiry
    await create_server().call_tool(tool, arguments)
    path, payload = recorded[-1]
    assert ("expires_in_seconds" in payload) is (expiry != "omitted")
    if expiry != "omitted":
        assert payload["expires_in_seconds"] == expiry
    # Read state through the same HTTP status surface the caller uses.
    if tool == "pallium_relay_send":
        message_id = payload["message_id"]
    else:
        import hashlib
        message_id = "relay-reply-" + hashlib.sha256(arguments["delivery_id"].encode()).hexdigest()
    status = await asgi_get(f"/relay/messages/{message_id}", _SCOPE)
    if expiry is None:
        assert status["expires_at"] is None
    else:
        created = datetime.fromisoformat(status["created_at"])
        expires = datetime.fromisoformat(status["expires_at"])
        assert (expires - created).total_seconds() == (604800 if expiry == "omitted" else expiry)
    assert status["payload"] == arguments["message"]


_SCOPE = {
    "container_ref": "git:example.test/relay-tools",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("expiry", [None, 600, 86400])  # 86400: the default before it became 7 days
async def test_registered_omitted_existing_reply_preserves_ttl_and_explicit_changes_conflict(
    monkeypatch, asgi_post, asgi_get, expiry,
):
    bind_asgi_work_refs(monkeypatch, asgi_post, asgi_get)
    await asgi_post("/relay/turn", {"runtime": "codex", "session_ref": "legacy-sender", **_SCOPE})
    await asgi_post("/relay/turn", {"runtime": _RUNTIME, "session_ref": _SESSION, **_SCOPE})
    await asgi_post("/relay/messages", {
        "sender_runtime": "codex", "sender_session_ref": "legacy-sender",
        "recipient": f"{_RUNTIME}:{_SESSION}", "payload": "question", "expires_in_seconds": None, **_SCOPE,
    })
    claimed = (await asgi_post("/relay/turn", {"runtime": _RUNTIME, "session_ref": _SESSION, **_SCOPE}))["deliveries"][0]
    original = await asgi_post("/relay/replies", {
        "delivery_id": claimed["delivery_id"], "receipt": claimed["receipt"],
        "payload": "legacy answer", "expires_in_seconds": expiry, **_SCOPE,
    })
    original = await asgi_get(f"/relay/messages/{original['message_id']}", _SCOPE)
    server = create_server()
    arguments = {"delivery_id": claimed["delivery_id"], "receipt": claimed["receipt"], "message": "legacy answer"}
    await server.call_tool("pallium_relay_reply", arguments)
    status = await asgi_get(f"/relay/messages/{original['message_id']}", _SCOPE)
    assert status["expires_at"] == original["expires_at"]
    assert status["deliveries"][0]["delivery_id"] == original["deliveries"][0]["delivery_id"]
    changed = 86400 if expiry is None else None
    error = await assert_tool_error(server, "pallium_relay_reply", {**arguments, "expires_in_seconds": changed})
    assert "different parameters" in error
    error = await assert_tool_error(server, "pallium_relay_reply", {**arguments, "message": "different"})
    assert "different parameters" in error
    received = await asgi_post("/relay/turn", {"runtime": "codex", "session_ref": "legacy-sender", **_SCOPE})
    assert [item["message_id"] for item in received["deliveries"]] == [original["message_id"]]
_RUNTIME = "claude-code"
_SESSION = "mcp-tool-session"
async def assert_tool_error(server, tool, arguments):
    with pytest.raises(ToolError) as raised:
        await server.call_tool(tool, arguments)
    text = str(raised.value)
    assert len(text) <= 2000
    return text


def tool_error_payload(text: str) -> dict:
    marker = ": "
    return json.loads(text[text.index(marker, text.index("tool ")) + len(marker):])

_MISSING_SCOPE_ERROR = (
    "Error: Relay scope requires container_ref. Copy the injected container_ref "
    "exactly. If none was injected, check that Pallium hooks are enabled and trusted, "
    "or configure PALLIUM_CONTAINER_REF for an intentional hookless MCP integration. "
    "Do not infer Relay scope from the working directory or session IDs."
)


@pytest.fixture()
def relay_app(test_db_url: str, monkeypatch: pytest.MonkeyPatch, request):
    from storage.vector_index import VectorIndexConfig
    # Direct app construction must ignore a stale child-factory handoff.
    monkeypatch.setenv("_PALLIUM_API_BIND_HOST", "127.0.0.1")
    # MCP contracts do not exercise native wake workers or their trace writes.
    monkeypatch.setattr("app.dependencies.schedule_claude_relay_wake", lambda *_args, **_kwargs: None)
    app = create_app(
        AppConfig(
            storage_backend="sqlite",
            sqlite_url=test_db_url,
            default_use_case="demo_agent_memory",
            semantic_packages=DEMO_SEMANTIC_PACKAGES,
            vector_index=VectorIndexConfig(enabled=False),
        ),
        **getattr(request, "param", {}),
    )
    app.state._lifespan_complete = True
    service = app.state.pallium_service
    try:
        yield app
    finally:
        try:
            service.close()
        finally:
            service._storage.close()


@pytest.fixture()
def asgi_post(relay_app):
    async def _post(path, payload):
        transport = httpx.ASGITransport(app=relay_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=30.0) as http:
            response = await http.post(path, json=payload)
            response.raise_for_status()
            return response.json()
    return _post


@pytest.fixture()
def asgi_get(relay_app):
    async def _get(path, params):
        transport = httpx.ASGITransport(app=relay_app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            timeout=30.0,
        ) as http:
            response = await http.get(path, params=params)
            response.raise_for_status()
            return response.json()
    return _get


def bind_global_discovery(monkeypatch: pytest.MonkeyPatch, asgi_get, *, url="http://127.0.0.1:19836"):
    monkeypatch.setenv("PALLIUM_BASE_URL", url)
    requests = []

    async def _get(_client, path, params):
        requests.append((path, dict(params)))
        return await asgi_get(path, params)

    monkeypatch.setattr(PalliumMcpClient, "_get_or_error", _get)
    return requests


async def _mounted_rpc(http, method, params):
    response = await http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    response.raise_for_status()
    if response.headers["content-type"].startswith("application/json"):
        payload = response.json()
    else:
        payload = json.loads(next(line[5:].strip() for line in response.text.splitlines() if line.startswith("data:")))
    assert "error" not in payload, payload
    return payload["result"]


@asynccontextmanager
async def _mounted_mcp(relay_app):
    # Enter the real MCP mount's lifespan, not native wake/model workers.
    mounted = next(route.app for route in relay_app.routes if getattr(route, "path", None) == "")
    async with mounted.router.lifespan_context(mounted):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=relay_app), base_url="http://127.0.0.1",
            headers={"Accept": "application/json, text/event-stream"},
        ) as http:
            await _mounted_rpc(http, "initialize", {
                "protocolVersion": "2025-03-26", "capabilities": {},
                "clientInfo": {"name": "isolated-mcp-test", "version": "1"},
            })
            initialized = await http.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
            assert initialized.status_code == 202
            yield http


@pytest.mark.asyncio
@pytest.mark.parametrize("relay_app,url", [
    ({"bind_host": "127.0.0.1"}, "http://127.0.0.1:19836"),
    ({"bind_host": "localhost"}, "http://localhost:19836"),
    ({"bind_host": "::1"}, "http://[::1]:19836"),
], indirect=["relay_app"])
async def test_mounted_local_global_tools_preserve_scoped_reads_and_message_state(
    monkeypatch, relay_app, asgi_post, asgi_get, url,
):
    bind_asgi_work_refs(monkeypatch, asgi_post, asgi_get)
    requests = bind_global_discovery(monkeypatch, asgi_get, url=url)
    async with _mounted_mcp(relay_app) as http:
        async def call(tool, **arguments):
            result = await _mounted_rpc(http, "tools/call", {"name": tool, "arguments": arguments})
            assert not result.get("isError"), result
            return json.loads(result["content"][0]["text"])

        assert (await call("pallium_relay_discover_recipients"))["recipients"] == []
        other = {"container_ref": "git:example.test/other"}
        for scope in (_SCOPE, other):
            await asgi_post("/relay/turn", {"runtime": "codex", "session_ref": "会話-α", "title": "מפתח", **scope})
        matches = await call("pallium_relay_discover_recipients", runtime="codex", session_ref="会話-α")
        assert matches["match_status"] == "ambiguous"
        assert {row["container_ref"] for row in matches["recipients"]} == {_SCOPE["container_ref"], other["container_ref"]}
        scoped = await call("pallium_relay_recipients", runtime="codex")
        assert len(scoped["recipients"]) == 1

        target = next(row["exact_selector"] for row in matches["recipients"] if row["container_ref"] == other["container_ref"])
        sent = await asgi_post("/relay/messages", {
            "sender_runtime": "codex", "sender_session_ref": "会話-α", "recipient": target,
            "payload": "read-only trace", "message_id": "mounted-message", **_SCOPE,
        })
        before = await asgi_get("/relay/messages/mounted-message", _SCOPE)
        monkeypatch.delenv("PALLIUM_CONTAINER_REF")
        for identifier in (sent["message_id"], sent["deliveries"][0]["delivery_id"]):
            trace = await call("pallium_relay_trace", message_id=identifier)
            assert trace["message_id"] == "mounted-message"
        assert await asgi_get("/relay/messages/mounted-message", _SCOPE) == before
        assert all("container_ref" not in params for path, params in requests if path == "/dashboard/api/relay/sessions")
        for scope in (_SCOPE, other):
            await asgi_post("/relay/sessions/close", {"runtime": "codex", "session_ref": "会話-α", **scope})
        closed = await call("pallium_relay_discover_recipients", runtime="codex", session_ref="会話-α")
        assert all(row["lifecycle"] == "closed" for row in closed["recipients"])


@pytest.mark.asyncio
@pytest.mark.parametrize("relay_app,url", [
    ({}, "http://127.0.0.1:19836"),
    ({"bind_host": None}, "http://127.0.0.1:19836"),
    ({"bind_host": ""}, "http://127.0.0.1:19836"),
    ({"bind_host": "0.0.0.0"}, "http://127.0.0.1:19836"),
    ({"bind_host": "::"}, "http://127.0.0.1:19836"),
    ({"bind_host": "192.0.2.1"}, "http://127.0.0.1:19836"),
    ({"bind_host": "127.0.0.1"}, "https://remote.example.test"),
    ({"bind_host": "127.0.0.1"}, "http://user:pass@127.0.0.1:19836"),
    ({"bind_host": "127.0.0.1"}, "ftp://127.0.0.1:19836"),
], indirect=["relay_app"])
async def test_mounted_global_tools_refuse_unsafe_bind_or_existing_url_cases_before_backend(
    monkeypatch, relay_app, url,
):
    monkeypatch.setenv("PALLIUM_BASE_URL", url)
    monkeypatch.setenv("_PALLIUM_API_BIND_HOST", "127.0.0.1")
    monkeypatch.setenv("PALLIUM_MCP_TRANSPORT", "stdio")
    monkeypatch.delenv("PALLIUM_CONTAINER_REF")
    backend = AsyncMock(side_effect=AssertionError("denied caller reached backend"))
    monkeypatch.setattr(PalliumMcpClient, "_get_or_error", backend)
    async with _mounted_mcp(relay_app) as http:
        http.headers["X-Forwarded-Host"] = "localhost"
        for tool, arguments in (
            ("pallium_relay_discover_recipients", {}),
            ("pallium_relay_trace", {"message_id": "mounted-message"}),
        ):
            result = await _mounted_rpc(http, "tools/call", {
                "name": tool, "arguments": arguments, "_meta": {"ai.opencode/sessionID": "local-session"},
            })
            assert result["isError"] is True
            assert "trusted local service and MCP bind" in result["content"][0]["text"]
    backend.assert_not_awaited()


@pytest.mark.asyncio
async def test_standalone_default_is_distinct_from_explicit_unknown_mount(monkeypatch):
    monkeypatch.setenv("PALLIUM_BASE_URL", "http://127.0.0.1:19836")
    request = AsyncMock(return_value={"sessions": [], "total": 0, "offset": 0, "as_of": "now"})
    monkeypatch.setattr(PalliumMcpClient, "relay_discover_recipients", request)
    await create_server().call_tool("pallium_relay_discover_recipients", {})
    request.assert_awaited_once()
    request.reset_mock()
    await assert_tool_error(create_server(relay_bind_host=""), "pallium_relay_discover_recipients", {})
    request.assert_not_awaited()


@pytest.mark.parametrize("url,expected", [
    ("http://127.0.0.1:0", True),
    ("http://127.0.0.1:65536", True),
    ("http://127.0.0.1:\t19836", True),
    ("https://[::1]:19836/prefix", True),
    ("http://user:pass@127.0.0.1:19836", False),
    ("http://remote.example.test", False),
])
def test_global_url_predicate_preserves_existing_acceptance(url, expected):
    from app.mcp.server import _relay_global_discovery_local

    # Predicate acceptance does not promise that an HTTP client accepts this URL.
    assert _relay_global_discovery_local(url, "127.0.0.1") is expected


@pytest.mark.asyncio
async def test_global_recipient_discovery_is_read_only_paginated_and_keeps_scoped_lookup(
    monkeypatch: pytest.MonkeyPatch, relay_app, asgi_post, asgi_get,
):
    bind_asgi_work_refs(monkeypatch, asgi_post, asgi_get)
    requests = bind_global_discovery(monkeypatch, asgi_get)
    server = create_server()

    async def discover(**arguments):
        content, _ = await server.call_tool("pallium_relay_discover_recipients", arguments)
        assert len(content[0].text) <= 2000
        return json.loads(content[0].text)

    empty = await discover()
    assert empty["scope"] == "service_global"
    assert empty["match_status"] == "candidates"
    assert empty["recipients"] == [] and empty["next_offset"] is None

    shared_ref = "shared-session"
    registrations = [
        ("codex", shared_ref, _SCOPE["container_ref"], "מפתח 日本語"),
        ("codex", shared_ref, "git:example.test/second", None),
        ("claude-code", shared_ref, "git:example.test/third", None),
        ("codex", "dormant-session", "git:example.test/dormant", None),
        ("codex", "closed-session", "git:example.test/closed", None),
    ]
    registrations.extend(
        ("codex", f"page-{index:02d}", f"git:example.test/page-{index:02d}", None)
        for index in range(12)
    )
    for runtime, session_ref, container_ref, title in registrations:
        payload = {"runtime": runtime, "session_ref": session_ref, "container_ref": container_ref}
        if title:
            payload["title"] = title
        await asgi_post("/relay/turn", payload)
    await asgi_post("/relay/sessions/close", {
        "runtime": "codex", "session_ref": "closed-session",
        "container_ref": "git:example.test/closed",
    })

    from datetime import datetime, timedelta, timezone
    from sqlalchemy import select
    from storage.sqlite_schema import RelaySessionRecord

    storage = relay_app.state.pallium_service._storage
    with storage._begin_relay_immediate() as db:
        dormant = db.execute(select(RelaySessionRecord).where(
            RelaySessionRecord.container_ref == "git:example.test/dormant",
            RelaySessionRecord.session_ref == "dormant-session",
        )).scalar_one()
        dormant.last_seen_at = datetime.now(timezone.utc) - timedelta(days=2)

    broad_pages = []
    offset = 0
    while True:
        page = await discover(offset=offset)
        assert page["offset"] == offset
        broad_pages.extend(page["recipients"])
        if page["next_offset"] is None:
            break
        assert page["has_more"] is True
        assert page["next_offset"] == offset + len(page["recipients"])
        offset = page["next_offset"]
    assert len(broad_pages) == 15
    assert len({row["exact_selector"] for row in broad_pages}) == 15
    assert all(row["lifecycle"] == "recent" for row in broad_pages)
    assert all(row["session_ref"] not in {"dormant-session", "closed-session"} for row in broad_pages)
    assert any(row.get("title_hint") == "מפתח 日本語" for row in broad_pages)

    exact = await discover(runtime="codex", session_ref=shared_ref)
    assert exact["match_status"] == "ambiguous"
    assert exact["total_count"] == 2
    assert {row["container_ref"] for row in exact["recipients"]} == {
        _SCOPE["container_ref"], "git:example.test/second",
    }
    assert all(row["runtime"] == "codex" for row in exact["recipients"])
    exact_dormant = await discover(runtime="codex", session_ref="dormant-session")
    assert exact_dormant["match_status"] == "single_candidate"
    assert exact_dormant["recipients"][0]["lifecycle"] == "dormant"
    exact_closed = await discover(runtime="codex", session_ref="closed-session")
    assert exact_closed["recipients"][0]["lifecycle"] == "closed"
    assert exact_closed["recipients"][0]["destination_health"] is None
    assert (await discover(runtime="claude-code", session_ref=shared_ref))["total_count"] == 1
    assert (await discover(runtime="codex", session_ref="missing-session"))["match_status"] == "no_match"

    # The existing address book remains bound to the injected container.
    scoped, _ = await server.call_tool("pallium_relay_recipients", {"runtime": "codex"})
    assert json.loads(scoped[0].text)["recipients"]
    global_requests = [(path, params) for path, params in requests if path == "/dashboard/api/relay/sessions"]
    scoped_requests = [(path, params) for path, params in requests if path == "/relay/sessions"]
    assert global_requests and all("container_ref" not in params for _, params in global_requests)
    assert len(scoped_requests) == 1
    assert scoped_requests[0][1]["container_ref"] == _SCOPE["container_ref"]
    with storage._relay_session_factory() as db:
        from sqlalchemy import func
        from storage.sqlite_schema import RelayMessageRecord
        assert db.scalar(select(func.count()).select_from(RelayMessageRecord)) == 0


@pytest.mark.asyncio
async def test_global_recipient_discovery_rejects_invalid_inputs_and_untrusted_destinations(
    monkeypatch: pytest.MonkeyPatch, asgi_get,
):
    bind_global_discovery(monkeypatch, asgi_get)
    server = create_server()
    for arguments in (
        {"session_ref": "session-without-runtime"},
        {"runtime": "unknown-runtime"},
        {"runtime": "codex", "session_ref": ""},
        {"runtime": "codex", "session_ref": "x" * 256},
        {"offset": -1},
    ):
        error = await assert_tool_error(server, "pallium_relay_discover_recipients", arguments)
        assert "error" in tool_error_payload(error)
    with pytest.raises(ToolError):
        await server.call_tool("pallium_relay_discover_recipients", {"offset": 1.5})

    with patch.object(PalliumMcpClient, "_get_or_error", new_callable=AsyncMock) as request:
        monkeypatch.setenv("PALLIUM_MCP_TRANSPORT", "stdio")
        nonlocal_bind = await assert_tool_error(
            create_server(host="0.0.0.0"), "pallium_relay_discover_recipients", {},
        )
        assert "trusted local service" in nonlocal_bind
        request.assert_not_awaited()
        monkeypatch.delenv("PALLIUM_MCP_TRANSPORT")
        monkeypatch.setenv("PALLIUM_BASE_URL", "https://example.test:19836")
        remote = await assert_tool_error(
            create_server(), "pallium_relay_discover_recipients", {},
        )
        assert "trusted local service" in remote
        request.assert_not_awaited()


@pytest.mark.asyncio
async def test_global_recipient_discovery_transport_error_is_safe(monkeypatch: pytest.MonkeyPatch):
    bind_global_discovery(monkeypatch, None)
    diagnostic = _relay_transport_error("GET", httpx.ConnectError("secret-host"))
    with patch.object(PalliumMcpClient, "relay_discover_recipients", new=AsyncMock(return_value=diagnostic)):
        error = await assert_tool_error(
            create_server(), "pallium_relay_discover_recipients", {},
        )
    payload = tool_error_payload(error)
    assert payload == {
        "error": "global Relay discovery failed",
        "error_kind": "transport_unavailable",
        "retryable": True,
    }
    assert "secret-host" not in error

def bind_asgi_post(monkeypatch: pytest.MonkeyPatch, asgi_post) -> None:
    async def _post(_client, path, payload, **_kwargs):
        try:
            return await asgi_post(path, payload)
        except httpx.HTTPStatusError as exc:
            return {
                "error": str(exc),
                "status_code": exc.response.status_code,
                "detail": exc.response.json(),
            }

    monkeypatch.setattr(PalliumMcpClient, "_post_or_error", _post)

def bind_asgi_work_refs(monkeypatch, asgi_post, asgi_get) -> None:
    bind_asgi_post(monkeypatch, asgi_post)

    async def _get(_client, path, params):
        try:
            return await asgi_get(path, params)
        except httpx.HTTPStatusError as exc:
            return {
                "error": str(exc),
                "status_code": exc.response.status_code,
                "detail": exc.response.json(),
            }

    monkeypatch.setattr(PalliumMcpClient, "_get_or_error", _get)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message_id",
    [".", "..", "stable/message?part#fragment", "unicode-שלום space", "x" * 128],
)
async def test_registered_trace_preserves_opaque_message_id_as_one_path_segment(
    monkeypatch: pytest.MonkeyPatch,
    asgi_post,
    asgi_get,
    message_id: str,
) -> None:
    bind_asgi_work_refs(monkeypatch, asgi_post, asgi_get)
    await asgi_post(
        "/relay/turn",
        {"runtime": "codex", "session_ref": "trace-sender", **_SCOPE},
    )
    await asgi_post(
        "/relay/turn",
        {"runtime": _RUNTIME, "session_ref": _SESSION, **_SCOPE},
    )
    sent = await asgi_post(
        "/relay/messages",
        {
            "sender_runtime": "codex",
            "sender_session_ref": "trace-sender",
            "recipient": f"{_RUNTIME}:{_SESSION}",
            "payload": "trace path encoding",
            "message_id": message_id,
            **_SCOPE,
        },
    )

    server = create_server()
    content, _ = await server.call_tool(
        "pallium_relay_trace", {"message_id": message_id}
    )
    trace = json.loads(content[0].text)
    assert trace["message_id"] == message_id

    content, _ = await server.call_tool(
        "pallium_relay_trace",
        {"message_id": sent["deliveries"][0]["delivery_id"]},
    )
    assert json.loads(content[0].text)["message_id"] == message_id


@pytest.mark.asyncio
async def test_registered_trace_without_configured_scope_is_local_read_only(
    monkeypatch, relay_app, asgi_post, asgi_get,
):
    bind_asgi_work_refs(monkeypatch, asgi_post, asgi_get)
    monkeypatch.delenv("PALLIUM_CONTAINER_REF", raising=False)
    monkeypatch.setenv("PALLIUM_BASE_URL", "http://127.0.0.1:19836")
    await asgi_post(
        "/relay/turn",
        {"runtime": "codex", "session_ref": "trace-sender", **_SCOPE},
    )
    await asgi_post(
        "/relay/turn",
        {"runtime": _RUNTIME, "session_ref": _SESSION, **_SCOPE},
    )
    sent = await asgi_post(
        "/relay/messages",
        {
            "sender_runtime": "codex",
            "sender_session_ref": "trace-sender",
            "recipient": f"{_RUNTIME}:{_SESSION}",
            "payload": "scope-less local trace",
            **_SCOPE,
        },
    )
    delivery_id = sent["deliveries"][0]["delivery_id"]
    before = await asgi_get(f"/relay/messages/{sent['message_id']}", _SCOPE)

    content, _ = await create_server().call_tool(
        "pallium_relay_trace", {"message_id": delivery_id}
    )

    trace = json.loads(content[0].text)
    after = await asgi_get(f"/relay/messages/{sent['message_id']}", _SCOPE)
    assert trace["message_id"] == sent["message_id"]
    assert before == after

    unknown = await assert_tool_error(
        create_server(),
        "pallium_relay_trace",
        {"message_id": "relay-delivery-" + "0" * 32},
    )
    assert tool_error_payload(unknown)["status_code"] == 404
    assert await asgi_get(f"/relay/messages/{sent['message_id']}", _SCOPE) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_url", "host"),
    [
        ("https://relay.example.test", "127.0.0.1"),
        ("http://127.0.0.1:19836", "0.0.0.0"),
        ("https://relay.example.test", "0.0.0.0"),
        ("ftp://127.0.0.1:19836", "127.0.0.1"),
        ("http://user:pass@127.0.0.1:19836", "127.0.0.1"),
    ],
)
async def test_registered_trace_without_scope_denies_remote_service_or_bind(
    monkeypatch, base_url, host,
):
    monkeypatch.delenv("PALLIUM_CONTAINER_REF", raising=False)
    monkeypatch.setenv("PALLIUM_BASE_URL", base_url)
    request = AsyncMock(return_value={})
    with patch.object(PalliumMcpClient, "relay_trace", new=request):
        text = await assert_tool_error(
            create_server(host=host), "pallium_relay_trace", {"message_id": "m"}
        )
    assert "trusted local service and MCP bind" in text
    request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_url", "host"),
    [
        ("http://localhost:19836", "localhost"),
        ("https://[::1]:19836", "::1"),
    ],
)
async def test_registered_trace_without_scope_allows_local_alias_and_ipv6(
    monkeypatch, base_url, host,
):
    monkeypatch.delenv("PALLIUM_CONTAINER_REF", raising=False)
    monkeypatch.setenv("PALLIUM_BASE_URL", base_url)
    response = {
        "contract": "relay-delivery-trace/v1",
        "message_id": "m",
        "events": [],
        "delivery_snapshots": [],
        "as_of_sequence": 0,
        "has_more": False,
    }
    request = AsyncMock(return_value=response)
    with patch.object(PalliumMcpClient, "relay_trace", new=request):
        content, _ = await create_server(host=host).call_tool(
            "pallium_relay_trace", {"message_id": "m"}
        )
    assert json.loads(content[0].text)["message_id"] == "m"
    request.assert_awaited_once()


@pytest.mark.asyncio
async def test_registered_trace_without_scope_is_not_configured_without_http(monkeypatch):
    monkeypatch.delenv("PALLIUM_CONTAINER_REF", raising=False)
    monkeypatch.delenv("PALLIUM_BASE_URL", raising=False)
    request = AsyncMock(return_value={})
    with patch.object(PalliumMcpClient, "relay_trace", new=request):
        text = await assert_tool_error(
            create_server(), "pallium_relay_trace", {"message_id": "m"}
        )
    assert "not configured" in text.lower()
    request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured", "arguments", "expected"),
    [
        ("", {}, "Error: Configured Relay scope is invalid."),
        (" ", {}, "Error: Configured Relay scope is invalid."),
        ("x" * 513, {}, "Error: Configured Relay scope is invalid."),
        ("git:example.test/relay-tools", {"container_ref": ""}, "non-blank container_ref"),
        ("git:example.test/relay-tools", {"container_ref": "git:example.test/\nbad"}, "non-blank container_ref"),
        (
            "git:example.test/relay-tools",
            {"container_ref": "git:example.test/other"},
            "conflicts with configured trusted scope",
        ),
    ],
)
async def test_registered_trace_preserves_present_scope_validation(
    monkeypatch, configured, arguments, expected,
):
    monkeypatch.setenv("PALLIUM_CONTAINER_REF", configured)
    request = AsyncMock(return_value={})
    with patch.object(PalliumMcpClient, "relay_trace", new=request):
        text = await assert_tool_error(
            create_server(),
            "pallium_relay_trace",
            {"message_id": "m", **arguments},
        )
    assert expected in text
    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_registered_trace_validates_cursor_before_scope_fallback(monkeypatch):
    monkeypatch.delenv("PALLIUM_CONTAINER_REF", raising=False)
    request = AsyncMock(return_value={})
    with patch.object(PalliumMcpClient, "relay_trace", new=request):
        text = await assert_tool_error(
            create_server(), "pallium_relay_trace", {"message_id": "m", "cursor": "bad"}
        )
    assert "cursor must be the exact next_cursor" in text
    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_registered_trace_consumes_paged_cursor_without_scope(monkeypatch):
    monkeypatch.delenv("PALLIUM_CONTAINER_REF", raising=False)
    monkeypatch.setenv("PALLIUM_BASE_URL", "http://127.0.0.1:19836")
    request = AsyncMock(side_effect=[
        {
            "contract": "relay-delivery-trace/v1",
            "events": [{"sequence": 1}],
            "delivery_snapshots": [],
            "as_of_sequence": 2,
            "has_more": True,
        },
        {
            "contract": "relay-delivery-trace/v1",
            "events": [{"sequence": 2}],
            "delivery_snapshots": [],
            "as_of_sequence": 2,
            "has_more": False,
        },
    ])
    with patch.object(PalliumMcpClient, "relay_trace", new=request):
        server = create_server()
        first, _ = await server.call_tool(
            "pallium_relay_trace", {"message_id": "m"}
        )
        first_page = json.loads(first[0].text)
        assert first_page["next_cursor"] == "2:1"
        second, _ = await server.call_tool(
            "pallium_relay_trace",
            {"message_id": "m", "cursor": first_page["next_cursor"]},
        )
    assert json.loads(second[0].text)["has_more"] is False
    assert request.await_args_list[0].kwargs["after_sequence"] == 0
    assert request.await_args_list[0].kwargs["as_of_sequence"] is None
    assert request.await_args_list[1].kwargs["after_sequence"] == 1
    assert request.await_args_list[1].kwargs["as_of_sequence"] == 2


@pytest.mark.asyncio
async def test_registered_delivery_alias_trace_is_nonmutating_across_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
    relay_app,
    asgi_post,
    asgi_get,
) -> None:
    import storage.sqlite_relay as sqlite_relay
    from storage.sqlite_schema import RelayDeliveryRecord

    bind_asgi_work_refs(monkeypatch, asgi_post, asgi_get)
    clock = [datetime(2030, 1, 1, tzinfo=timezone.utc)]

    def controlled_now(value=None):
        current = value or clock[0]
        return (
            current
            if current.tzinfo is not None
            else current.replace(tzinfo=timezone.utc)
        )

    monkeypatch.setattr(sqlite_relay, "_now", controlled_now)
    await asgi_post(
        "/relay/turn",
        {"runtime": "codex", "session_ref": "trace-sender", **_SCOPE},
    )
    targets = ("lease", "expired", "reply")
    for target in targets:
        await asgi_post(
            "/relay/turn",
            {"runtime": _RUNTIME, "session_ref": target, **_SCOPE},
        )

    async def send(target: str, *, expiry=None):
        body = {
            "sender_runtime": "codex",
            "sender_session_ref": "trace-sender",
            "recipient": f"{_RUNTIME}:{target}",
            "payload": target,
            **_SCOPE,
        }
        if expiry is not None:
            body["expires_in_seconds"] = expiry
        elif target in {"lease", "reply"}:
            body["expires_in_seconds"] = None
        return await asgi_post("/relay/messages", body)

    monkeypatch.setenv("PALLIUM_CONTAINER_REF", "git:example.test/other-container")
    server = create_server()
    storage = relay_app.state.pallium_service._storage

    def stored(delivery_id: str) -> tuple:
        with storage._relay_session_factory() as db:
            row = db.get(RelayDeliveryRecord, delivery_id)
            return (
                row.state,
                row.attempts,
                row.claim_token,
                row.claimed_at,
                row.lease_expires_at,
                row.delivered_at,
            )

    async def trace(identifier: str) -> dict:
        content, _ = await server.call_tool(
            "pallium_relay_trace",
            {
                "message_id": identifier,
                "container_ref": "git:example.test/other-container",
            },
        )
        return json.loads(content[0].text)

    lease = await send("lease")
    lease_id = lease["deliveries"][0]["delivery_id"]
    assert (await trace(lease_id))["delivery_snapshots"][0]["state"] == "pending"
    claimed = (
        await asgi_post(
            "/relay/turn",
            {"runtime": _RUNTIME, "session_ref": "lease", **_SCOPE},
        )
    )["deliveries"][0]
    assert claimed["delivery_id"] == lease_id
    assert (await trace(lease_id))["delivery_snapshots"][0]["state"] == "claimed"
    claimed_stored = stored(lease_id)
    assert claimed_stored[0] == "claimed" and claimed_stored[1] == 1
    clock[0] += timedelta(seconds=61)
    for _ in range(2):
        lease_trace = await trace(lease_id)
        assert lease_trace["delivery_snapshots"][0]["state"] == "pending"
        assert lease_trace["delivery_snapshots"][0]["stored_state"] == "claimed"
    assert stored(lease_id) == claimed_stored

    expiring = await send("expired", expiry=60)
    expiring_id = expiring["deliveries"][0]["delivery_id"]
    pending_stored = stored(expiring_id)
    assert pending_stored[0] == "pending" and pending_stored[1] == 0
    clock[0] += timedelta(seconds=61)
    expired_trace = await trace(expiring_id)
    assert expired_trace["delivery_snapshots"][0]["state"] == "expired"
    assert expired_trace["delivery_snapshots"][0]["stored_state"] == "pending"
    assert stored(expiring_id) == pending_stored

    reply_source = await send("reply")
    reply_delivery_id = reply_source["deliveries"][0]["delivery_id"]
    reply_claim = (
        await asgi_post(
            "/relay/turn",
            {"runtime": _RUNTIME, "session_ref": "reply", **_SCOPE},
        )
    )["deliveries"][0]
    reply = await asgi_post(
        "/relay/replies",
        {
            "delivery_id": reply_delivery_id,
            "receipt": reply_claim["receipt"],
            "payload": "done",
            **_SCOPE,
        },
    )
    assert (await trace(reply_delivery_id))["delivery_snapshots"][0][
        "state"
    ] == "delivered"
    assert (await trace(reply["message_id"]))["message_id"] == reply["message_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message_id", "status_code"),
    [
        ("relay-delivery-" + "0" * 32, 404),
        ("relay-delivery-" + "g" * 32, 404),
        ("x" * 129, 422),
    ],
)
async def test_registered_trace_rejects_unknown_malformed_and_over_max_ids(
    monkeypatch: pytest.MonkeyPatch,
    asgi_post,
    asgi_get,
    message_id: str,
    status_code: int,
) -> None:
    bind_asgi_work_refs(monkeypatch, asgi_post, asgi_get)
    error = await assert_tool_error(
        create_server(), "pallium_relay_trace", {"message_id": message_id}
    )
    assert tool_error_payload(error)["status_code"] == status_code

@pytest.fixture(autouse=True)
def base_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PALLIUM_BASE_URL", "http://testserver")
    monkeypatch.setenv("PALLIUM_CONTAINER_REF", _SCOPE["container_ref"])
    monkeypatch.setenv("PALLIUM_ACTOR_REF", "actor-ref")
    monkeypatch.setenv("PALLIUM_AGENT_REF", _RUNTIME)
    monkeypatch.setenv("PALLIUM_THREAD_REF", _SESSION)


class TestIdentityGuard:
    @pytest.mark.asyncio
    async def test_receive_fails_without_agent_ref(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("PALLIUM_AGENT_REF", raising=False)
        text = await assert_tool_error(create_server(), "pallium_relay_receive", {})
        assert "PALLIUM_AGENT_REF" in text

    @pytest.mark.asyncio
    async def test_receive_fails_without_thread_ref(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("PALLIUM_THREAD_REF", raising=False)
        text = await assert_tool_error(create_server(), "pallium_relay_receive", {})
        assert "PALLIUM_THREAD_REF" in text

    @pytest.mark.asyncio
    async def test_receive_uses_codex_runtime_identity(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("PALLIUM_AGENT_REF", "codex")
        monkeypatch.delenv("PALLIUM_THREAD_REF", raising=False)
        monkeypatch.setenv("CODEX_THREAD_ID", "codex-runtime-session")
        with patch.object(PalliumMcpClient, "relay_receive", new_callable=AsyncMock) as receive:
            text = await assert_tool_error(create_server(), "pallium_relay_receive", {})
        assert "metadata" in text
        receive.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_receive_missing_scope_is_actionable_before_identity(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("PALLIUM_CONTAINER_REF", raising=False)
        monkeypatch.delenv("PALLIUM_ACTOR_REF", raising=False)
        monkeypatch.delenv("PALLIUM_THREAD_REF", raising=False)
        with patch.object(PalliumMcpClient, "relay_receive", new_callable=AsyncMock) as receive:
            text = await assert_tool_error(create_server(), "pallium_relay_receive", {})
        assert "requires container_ref" in text
        assert "PALLIUM_THREAD_REF" not in text
        receive.assert_not_awaited()
    @pytest.mark.asyncio
    async def test_codex_receive_fails_without_runtime_identity(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("PALLIUM_AGENT_REF", "codex")
        monkeypatch.delenv("PALLIUM_THREAD_REF", raising=False)
        monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
        monkeypatch.delenv("CODEX_SESSION_ID", raising=False)
        text = await assert_tool_error(create_server(), "pallium_relay_receive", {})
        assert "metadata" in text

    @pytest.mark.asyncio
    async def test_receive_fails_when_not_configured(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("PALLIUM_BASE_URL", raising=False)
        text = await assert_tool_error(create_server(), "pallium_relay_receive", {})
        assert "not configured" in text.lower()


class TestClaimTokenSecrecy:
    @pytest.mark.asyncio
    async def test_claim_token_stripped_from_mcp_result(self, monkeypatch: pytest.MonkeyPatch):
        """claim_token must never appear in the model-facing MCP response."""
        delivery_with_token = {
            "delivery_id": "d-secret",
            "claim_token": "super-secret-claim-token",
            "receipt": "safe-receipt-for-model",
            "message_id": "m-1",
            "payload": "hello",
            "sender_runtime": "codex",
            "sender_session_ref": "sender",
            "created_at": "2026-08-27T00:00:00Z",
        }
        mock_result = {"deliveries": [delivery_with_token], "has_more": False, "remaining_count": 0}

        with patch.object(PalliumMcpClient, "relay_receive", new_callable=AsyncMock, return_value=mock_result):
            server = create_server()
            content, _ = await server.call_tool("pallium_relay_receive", {})
            text = content[0].text
            assert "super-secret-claim-token" not in text
            assert "safe-receipt-for-model" in text

    @pytest.mark.asyncio
    async def test_receipt_present_in_mcp_result(self, monkeypatch: pytest.MonkeyPatch, asgi_post, relay_app):
        """receipt is visible in the MCP response; delivery_id is present for ACK."""
        from tests.test_relay_capacity_isolation import _observe_setup_writer

        bind_asgi_post(monkeypatch, asgi_post)

        # register both sessions first
        with _observe_setup_writer(relay_app.state.pallium_service._storage, monkeypatch):
            await asgi_post("/relay/turn", {"runtime": _RUNTIME, "session_ref": _SESSION, **_SCOPE})
            await asgi_post("/relay/turn", {"runtime": "codex", "session_ref": "tool-sender", **_SCOPE})
        await asgi_post("/relay/messages", {
            "sender_runtime": "codex", "sender_session_ref": "tool-sender",
            "recipient": f"{_RUNTIME}:{_SESSION}", "payload": "test message", **_SCOPE,
        })

        server = create_server()
        content, _ = await server.call_tool("pallium_relay_receive", {})
        text = content[0].text
        data = json.loads(text)
        assert "deliveries" in data, data
        assert len(data["deliveries"]) == 1
        d = data["deliveries"][0]
        assert "claim_token" not in d
        assert d["receipt"] is not None
        assert d["delivery_id"]


class TestBoundedReceive:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("attempts", "expected"), [
        (None, None), (True, None), ("2", None), (0, None), (-1, None),
        (1.5, None), (float("inf"), None), (float("nan"), None),
        (1.0, 1), (2, 2), (2**53 - 1, 2**53 - 1), (2**53, None),
    ])
    async def test_attempt_metadata_is_descriptive_and_fitted_before_pagination(self, attempts, expected):
        delivery = {
            "delivery_id": "relay-delivery-" + "d" * 32,
            "message_id": "m" * 128, "claim_token": "private-claim-token", "receipt": "r" * 32,
            "sender_runtime": "codex", "sender_session_ref": '"' * 255,
            "created_at": "2026-09-29T00:00:00Z", "attempts": attempts,
            "payload": '😀"\\' * 2000, "payload_offset": 0, "payload_total_chars": 6000,
            "content_truncated": False, "next_offset": None,
        }
        receive = AsyncMock(return_value={"deliveries": [delivery], "has_more": False, "remaining_count": 0})
        with patch.object(PalliumMcpClient, "relay_receive", new=receive):
            content, _ = await create_server().call_tool("pallium_relay_receive", {})
        text = content[0].text
        assert len(text) <= 2000
        result = json.loads(text)["deliveries"][0]
        assert result["claim_attempt"] == expected
        assert result["possible_redelivery"] is (None if expected is None else expected > 1)
        assert "ACK: receipt, not completion" in result["redelivery_guidance"]
        assert result["receipt"] == delivery["receipt"]
        assert result["delivery_id"] == delivery["delivery_id"]
        assert result["payload"] and result["content_truncated"] is True
        assert result["next_offset"] == len(result["payload"])
        assert "private-claim-token" not in text

    @pytest.mark.asyncio
    async def test_receive_returns_one_delivery_per_bounded_call(self, monkeypatch: pytest.MonkeyPatch, asgi_post):
        bind_asgi_post(monkeypatch, asgi_post)

        await asgi_post("/relay/turn", {"runtime": _RUNTIME, "session_ref": _SESSION, **_SCOPE})
        for i in range(4):
            sender = f"drain-tool-{i}"
            await asgi_post("/relay/turn", {"runtime": "codex", "session_ref": sender, **_SCOPE})
            await asgi_post("/relay/messages", {
                "sender_runtime": "codex", "sender_session_ref": sender,
                "recipient": f"{_RUNTIME}:{_SESSION}",
                "payload": f"message-{i}: " + "x" * 700,
                **_SCOPE,
            })

        server = create_server()
        results = []
        for _ in range(4):
            content, _ = await server.call_tool("pallium_relay_receive", {})
            assert len(content[0].text) <= 2000
            results.append(json.loads(content[0].text))
        assert all(len(result["deliveries"]) == 1 for result in results)
        assert all(
            {"behavior", "availability", "qualification", "fallback"}
            <= result["deliveries"][0]["activation"].keys()
            for result in results
        )
        assert [result["has_more"] for result in results] == [True, True, True, False]
        assert [result["remaining_count"] for result in results] == [3, 2, 1, 0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("requested", "effective"), [(0, 2000), (256, 256), (9999, 2000)])
    async def test_receive_defaults_and_clamps_budget(self, requested, effective):
        receive = AsyncMock(return_value={"deliveries": [], "has_more": False, "remaining_count": 0})
        with patch.object(PalliumMcpClient, "relay_receive", new=receive):
            content, _ = await create_server().call_tool("pallium_relay_receive", {"max_chars": requested})
        assert len(content[0].text) <= effective
        receive.assert_awaited_once_with(
            runtime=_RUNTIME, session_ref=_SESSION, max_response_chars=effective,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("requested", [-1, 1, 255])
    async def test_receive_rejects_too_small_budget_before_claim(self, requested):
        receive = AsyncMock()
        with patch.object(PalliumMcpClient, "relay_receive", new=receive):
            text = await assert_tool_error(create_server(), "pallium_relay_receive", {"max_chars": requested})
        assert tool_error_payload(text)["min_max_chars"] == 256
        receive.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_minimum_budget_keeps_max_identity_delivery_pending(
        self, monkeypatch: pytest.MonkeyPatch, asgi_post, asgi_get,
    ):
        bind_asgi_post(monkeypatch, asgi_post)
        session = '"' * 255
        monkeypatch.setenv("PALLIUM_THREAD_REF", session)
        await asgi_post("/relay/turn", {"runtime": _RUNTIME, "session_ref": session, "title": '"' * 255, **_SCOPE})
        await asgi_post("/relay/turn", {"runtime": "codex", "session_ref": "min-sender", **_SCOPE})
        sent = await asgi_post("/relay/messages", {
            "sender_runtime": "codex", "sender_session_ref": "min-sender",
            "recipient": f"{_RUNTIME}:{session}", "payload": "still visible in queue", **_SCOPE,
        })

        content, _ = await create_server().call_tool("pallium_relay_receive", {"max_chars": 256})
        assert len(content[0].text) <= 256
        result = json.loads(content[0].text)
        assert result["deliveries"] == []
        assert result["has_more"] is True
        assert result["remaining_count"] == 1
        status = await asgi_get(f"/relay/messages/{sent['message_id']}", _SCOPE)
        assert status["deliveries"][0]["state"] == "pending"


class TestAck:
    @pytest.mark.asyncio
    async def test_ack_with_valid_receipt(self, monkeypatch: pytest.MonkeyPatch, asgi_post):
        import time
        from itertools import count
        from types import SimpleNamespace
        from storage import sqlite_queue

        bind_asgi_post(monkeypatch, asgi_post)

        native_queue_time, native_monotonic = sqlite_queue.time, time.monotonic
        # Endpoint registration prepares the receipt/ACK journey, not an admission SLA.
        with monkeypatch.context() as registration:
            registration_time = SimpleNamespace(**vars(native_queue_time))
            registration_time.monotonic = count(step=.001).__next__
            registration.setattr(sqlite_queue, "time", registration_time)
            await asgi_post("/relay/turn", {"runtime": _RUNTIME, "session_ref": _SESSION, **_SCOPE})
            await asgi_post("/relay/turn", {"runtime": "codex", "session_ref": "ack-sender", **_SCOPE})
        assert sqlite_queue.time is native_queue_time
        assert sqlite_queue.time.monotonic is native_monotonic
        assert time.monotonic is native_monotonic
        await asgi_post("/relay/messages", {
            "sender_runtime": "codex", "sender_session_ref": "ack-sender",
            "recipient": f"{_RUNTIME}:{_SESSION}", "payload": "ack me", **_SCOPE,
        })

        server = create_server()
        recv, _ = await server.call_tool("pallium_relay_receive", {})
        d = json.loads(recv[0].text)["deliveries"][0]

        ack, _ = await server.call_tool("pallium_relay_ack", {
            "delivery_id": d["delivery_id"], "receipt": d["receipt"],
        })
        data = json.loads(ack[0].text)
        assert data["state"] == "delivered"
        assert data["already_delivered"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("relay_admission_clock", ["native", "semantic"], indirect=True)
    async def test_ack_with_wrong_receipt_fails(
        self, monkeypatch: pytest.MonkeyPatch, asgi_post, asgi_get, relay_app, relay_admission_clock,
    ):
        bind_asgi_post(monkeypatch, asgi_post)

        with relay_admission_clock(relay_app.state.pallium_service._storage):
            await asgi_post("/relay/turn", {"runtime": _RUNTIME, "session_ref": _SESSION, **_SCOPE})
            await asgi_post("/relay/turn", {"runtime": "codex", "session_ref": "wrong-ack-sender", **_SCOPE})
            message = await asgi_post("/relay/messages", {
                "sender_runtime": "codex", "sender_session_ref": "wrong-ack-sender",
                "recipient": f"{_RUNTIME}:{_SESSION}", "payload": "bad ack", **_SCOPE,
            })

            server = create_server()
            recv, _ = await server.call_tool("pallium_relay_receive", {})
            d = json.loads(recv[0].text)["deliveries"][0]

        prepared = await asgi_get("/relay/messages/" + message["message_id"], _SCOPE)
        assert prepared["deliveries"][0]["state"] == "claimed"

        text = await assert_tool_error(server, "pallium_relay_ack", {
            "delivery_id": d["delivery_id"], "receipt": "wrong-receipt",
        })
        assert "conflict" in text.lower() or "409" in text


class TestFullLifecycle:
    @pytest.mark.asyncio
    async def test_two_session_isolation_unicode_and_atomic_redacted_reply(
        self, monkeypatch: pytest.MonkeyPatch, asgi_post
    ):
        import time
        from itertools import count
        from types import SimpleNamespace
        import storage.sqlite_queue as sqlite_queue

        bind_asgi_post(monkeypatch, asgi_post)
        session_a = "tool-session-a"
        session_b = "tool-session-b"
        sender = "tool-isolation-sender"
        original_time, original_monotonic = sqlite_queue.time, time.monotonic
        private_time = SimpleNamespace(**vars(original_time))
        private_time.monotonic = count(step=0.001).__next__
        # Registration is setup for isolation/redaction, without a wall-time claim.
        with monkeypatch.context() as setup:
            setup.setattr(sqlite_queue, "time", private_time)
            for runtime, session in (
                (_RUNTIME, session_a),
                (_RUNTIME, session_b),
                ("codex", sender),
            ):
                await asgi_post("/relay/turn", {"runtime": runtime, "session_ref": session, **_SCOPE})
        assert sqlite_queue.time is original_time
        assert time.monotonic is original_monotonic
        assert private_time.sleep is time.sleep
        await asgi_post("/relay/messages", {
            "sender_runtime": "codex",
            "sender_session_ref": sender,
            "recipient": f"{_RUNTIME}:{session_a}",
            "payload": "日本語 🦾 résumé",
            **_SCOPE,
        })

        monkeypatch.setenv("PALLIUM_THREAD_REF", session_b)
        content, _ = await create_server().call_tool("pallium_relay_receive", {})
        assert json.loads(content[0].text)["deliveries"] == []

        monkeypatch.setenv("PALLIUM_THREAD_REF", session_a)
        content, _ = await create_server().call_tool("pallium_relay_receive", {})
        delivery = json.loads(content[0].text)["deliveries"][0]
        assert delivery["payload"] == "日本語 🦾 résumé"

        reply, _ = await create_server().call_tool("pallium_relay_reply", {
            "delivery_id": delivery["delivery_id"],
            "receipt": delivery["receipt"],
            "message": "Authorization: Bearer secret-tool-reply",
        })
        result = json.loads(reply[0].text)
        assert result["redacted"] is True
        assert "secret-tool-reply" not in result["payload"]

    @pytest.mark.asyncio
    async def test_restart_lease_redelivery_idempotent_ack_and_hook_race(
        self, monkeypatch: pytest.MonkeyPatch, asgi_post, relay_app
    ):
        bind_asgi_post(monkeypatch, asgi_post)
        await asgi_post("/relay/turn", {"runtime": _RUNTIME, "session_ref": _SESSION, **_SCOPE})
        await asgi_post("/relay/turn", {"runtime": "codex", "session_ref": "lifecycle-sender", **_SCOPE})
        await asgi_post("/relay/messages", {
            "sender_runtime": "codex",
            "sender_session_ref": "lifecycle-sender",
            "recipient": f"{_RUNTIME}:{_SESSION}",
            "payload": "redeliver me",
            **_SCOPE,
        })

        first_server = create_server()
        first, _ = await first_server.call_tool("pallium_relay_receive", {})
        first_delivery = json.loads(first[0].text)["deliveries"][0]
        assert first_delivery["claim_attempt"] == 1
        assert first_delivery["possible_redelivery"] is False
        assert "exact delivery_id" in first_delivery["redelivery_guidance"]
        assert "ACK: receipt, not completion" in first_delivery["redelivery_guidance"]
        assert "do not prove emission/actions" in first_delivery["redelivery_guidance"]
        second, _ = await create_server().call_tool("pallium_relay_receive", {})
        assert json.loads(second[0].text)["deliveries"] == []

        from datetime import datetime, timedelta, timezone
        from storage.sqlite_schema import RelayDeliveryRecord

        storage = relay_app.state.pallium_service._storage
        with storage._begin_relay_immediate() as db:
            record = db.get(RelayDeliveryRecord, first_delivery["delivery_id"])
            record.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)

        redelivered, _ = await create_server().call_tool("pallium_relay_receive", {})
        current = json.loads(redelivered[0].text)["deliveries"][0]
        assert current["receipt"] != first_delivery["receipt"]
        assert current["delivery_id"] == first_delivery["delivery_id"]
        assert current["message_id"] == first_delivery["message_id"]
        assert current["claim_attempt"] == 2
        assert current["possible_redelivery"] is True
        assert current["redelivery_guidance"] == first_delivery["redelivery_guidance"]

        stale = await assert_tool_error(create_server(), "pallium_relay_ack", {
            "delivery_id": current["delivery_id"],
            "receipt": first_delivery["receipt"],
        })
        assert tool_error_payload(stale)["status_code"] == 409
        for _ in range(2):
            ack, _ = await create_server().call_tool("pallium_relay_ack", {
                "delivery_id": current["delivery_id"],
                "receipt": current["receipt"],
            })
            assert json.loads(ack[0].text)["state"] == "delivered"

        await asgi_post("/relay/messages", {
            "sender_runtime": "codex",
            "sender_session_ref": "lifecycle-sender",
            "recipient": f"{_RUNTIME}:{_SESSION}",
            "payload": "redeliver me",
            **_SCOPE,
        })
        hook_claim = await asgi_post("/relay/turn", {
            "runtime": _RUNTIME,
            "session_ref": _SESSION,
            **_SCOPE,
        })
        assert len(hook_claim["deliveries"]) == 1
        assert hook_claim["deliveries"][0]["delivery_id"] != current["delivery_id"]
        assert hook_claim["deliveries"][0]["payload"] == current["payload"]
        mcp_after_hook, _ = await create_server().call_tool("pallium_relay_receive", {})
        assert json.loads(mcp_after_hook[0].text)["deliveries"] == []

@pytest.fixture()
def asgi_get(relay_app):
    async def _get(path, params):
        transport = httpx.ASGITransport(app=relay_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=30.0) as http:
            response = await http.get(path, params=params)
            response.raise_for_status()
            return response.json()
    return _get


@pytest.mark.asyncio
async def test_long_mcp_preview_status_pages_and_ack_reconstruct_stored_body(
    monkeypatch: pytest.MonkeyPatch, asgi_post, asgi_get,
):
    bind_asgi_post(monkeypatch, asgi_post)

    async def get_from_app(_client, path, params):
        return await asgi_get(path, params)

    monkeypatch.setattr(PalliumMcpClient, "_get_or_error", get_from_app)
    await asgi_post("/relay/turn", {"runtime": _RUNTIME, "session_ref": _SESSION, **_SCOPE})
    await asgi_post("/relay/turn", {"runtime": "codex", "session_ref": "long-sender", **_SCOPE})
    pattern = '😀"\\\nאב'
    raw = ("Authorization: Bearer super-secret\n" + pattern * 4000)[:16000]
    assert len(raw) == 16000
    sent = await asgi_post("/relay/messages", {
        "sender_runtime": "codex", "sender_session_ref": "long-sender",
        "recipient": f"{_RUNTIME}:{_SESSION}", "payload": raw, **_SCOPE,
    })
    assert sent["redacted"] is True
    assert "super-secret" not in sent["payload"]

    server = create_server()
    content, _ = await server.call_tool("pallium_relay_receive", {})
    assert len(content[0].text) <= 2000
    delivery = json.loads(content[0].text)["deliveries"][0]
    assert delivery["message_id"] == sent["message_id"]
    assert delivery["payload_offset"] == 0
    assert delivery["content_truncated"] is True
    assert delivery["next_offset"] == len(delivery["payload"])
    assert delivery["payload_total_chars"] == len(sent["payload"])

    rebuilt = delivery["payload"]
    offset = delivery["next_offset"]
    while offset is not None:
        page_content, _ = await server.call_tool(
            "pallium_relay_status", {"message_id": sent["message_id"], "offset": offset},
        )
        assert len(page_content[0].text) <= 2000
        page = json.loads(page_content[0].text)
        assert page["payload_offset"] == offset
        rebuilt += page["payload"]
        if page["next_offset"] is not None:
            assert page["next_offset"] > offset
        offset = page["next_offset"]
    assert rebuilt == sent["payload"]

    final_content, _ = await server.call_tool(
        "pallium_relay_status",
        {"message_id": sent["message_id"], "offset": len(sent["payload"])},
    )
    final_page = json.loads(final_content[0].text)
    assert final_page["payload"] == ""
    assert final_page["next_offset"] is None

    ack, _ = await server.call_tool("pallium_relay_ack", {
        "delivery_id": delivery["delivery_id"], "receipt": delivery["receipt"],
    })
    assert json.loads(ack[0].text)["state"] == "delivered"


class TestRelayWorkRefTools:
    @pytest.mark.asyncio
    async def test_attach_list_participants_detach_lifecycle(
        self, monkeypatch, asgi_post, asgi_get
    ):
        bind_asgi_work_refs(monkeypatch, asgi_post, asgi_get)
        await asgi_post(
            "/relay/turn",
            {"runtime": _RUNTIME, "session_ref": _SESSION, **_SCOPE},
        )
        server = create_server()
        value = {
            "scope_ref": "roadmap:v1:git:example.test/relay-tools#roadmap",
            "local_ref": "feature:relay-work-refs",
        }

        attached, _ = await server.call_tool(
            "pallium_relay_attach_work_ref", value
        )
        attached_body = json.loads(attached[0].text)
        assert attached_body["attached"]["scope_ref"] == value["scope_ref"]
        assert attached_body["attached"]["work_ref"].startswith("work:v1:")

        listed, _ = await server.call_tool("pallium_relay_work_refs", {})
        listed_body = json.loads(listed[0].text)
        assert listed_body["work_refs"][0]["local_ref"] == value["local_ref"]

        found, _ = await server.call_tool(
            "pallium_relay_participants", value
        )
        found_body = json.loads(found[0].text)
        assert found_body["participants"][0]["session_ref"] == _SESSION
        assert found_body["next_offset"] is None

        detached, _ = await server.call_tool(
            "pallium_relay_detach_work_ref", value
        )
        assert json.loads(detached[0].text)["detached"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "tool,method",
        [
            ("pallium_relay_attach_work_ref", "relay_attach_work_ref"),
            ("pallium_relay_detach_work_ref", "relay_detach_work_ref"),
        ],
    )
    async def test_mutation_errors_strip_rejected_input(self, tool, method):
        error = {
            "error": "validation failed",
            "status_code": 422,
            "detail": {"detail": [{"loc": ["body"], "input": "secret", "url": "https://errors.test", "msg": "invalid"}]},
        }
        with patch.object(PalliumMcpClient, method, new=AsyncMock(return_value=error)):
            text = await assert_tool_error(create_server(), tool, {"scope_ref": "scope", "local_ref": "local"})
        body = tool_error_payload(text)
        assert body["status_code"] == 422
        assert body["detail"]["detail"] == [{"loc": ["body"], "msg": "invalid"}]
        assert "secret" not in text
        assert "errors.test" not in text

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "tool,method,args",
        [
            ("pallium_relay_work_refs", "relay_work_refs", {}),
            (
                "pallium_relay_attach_work_ref",
                "relay_attach_work_ref",
                {"scope_ref": "scope", "local_ref": "local"},
            ),
            (
                "pallium_relay_detach_work_ref",
                "relay_detach_work_ref",
                {"scope_ref": "scope", "local_ref": "local"},
            ),
        ],
    )
    async def test_current_session_tools_fail_closed_without_thread_identity(
        self, monkeypatch, tool, method, args
    ):
        monkeypatch.delenv("PALLIUM_THREAD_REF", raising=False)
        with patch.object(PalliumMcpClient, method, new_callable=AsyncMock) as request:
            text = await assert_tool_error(create_server(), tool, args)
        assert "PALLIUM_THREAD_REF" in text
        request.assert_not_awaited()

@pytest.mark.asyncio
async def test_relay_address_lifecycle_uses_trusted_current_session(
    monkeypatch: pytest.MonkeyPatch, asgi_post, asgi_get,
):
    bind_asgi_work_refs(monkeypatch, asgi_post, asgi_get)
    session = (await asgi_post("/relay/turn", {
        "runtime": _RUNTIME, "session_ref": _SESSION, **_SCOPE,
    }))["session"]
    server = create_server()

    async def address():
        content, _ = await server.call_tool("pallium_relay_address", {})
        return json.loads(content[0].text)

    expected = {
        "runtime": _RUNTIME,
        "session_ref": _SESSION,
        "exact_selector": session["endpoint_id"],
        "relay_name_state": "unnamed",
    }
    assert await address() == expected

    await asgi_post("/relay/sessions/name", {
        "runtime": _RUNTIME,
        "session_ref": _SESSION,
        "alias": "relay-dev",
        **_SCOPE,
    })
    expected["relay_name_state"] = "named"
    expected["relay_name"] = "relay-dev"
    expected["alias_selector"] = "@relay-dev"
    assert await address() == expected

    await asgi_post("/relay/sessions/close", {
        "runtime": _RUNTIME,
        "session_ref": _SESSION,
        **_SCOPE,
    })
    expected.pop("relay_name")
    expected.pop("alias_selector")
    expected["relay_name_state"] = "unnamed"
    assert await address() == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ([], "not registered"),
        ({}, "did not resolve to one endpoint"),
        ([{}, {}], "did not resolve to one endpoint"),
        ([{
            "endpoint_id": "relay-session-" + ("a" * 32),
            "runtime": "codex",
            "session_ref": _SESSION,
        }], "invalid current Relay endpoint response"),
        ([{
            "endpoint_id": "relay-session-" + ("a" * 32),
            "runtime": _RUNTIME,
            "session_ref": "different-session",
        }], "invalid current Relay endpoint response"),
        ([{
            "endpoint_id": "not-an-endpoint",
            "runtime": _RUNTIME,
            "session_ref": _SESSION,
        }], "invalid current Relay endpoint response"),
        ([{
            "endpoint_id": "relay-session-" + ("a" * 32),
            "runtime": _RUNTIME,
            "session_ref": _SESSION,
            "alias": "Invalid",
        }], "invalid current Relay endpoint response"),
    ],
)
async def test_relay_address_rejects_missing_ambiguous_or_malformed_endpoint(
    result, expected,
):
    request = AsyncMock(return_value=result)
    with patch.object(PalliumMcpClient, "relay_recipients", new=request):
        text = await assert_tool_error(
            create_server(), "pallium_relay_address", {},
        )
    assert expected in text
    request.assert_awaited_once_with(
        runtime=_RUNTIME,
        session_ref=_SESSION,
        include_inactive=True,
        current_session=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["PALLIUM_AGENT_REF", "PALLIUM_THREAD_REF"])
async def test_relay_address_fails_closed_without_integration_identity(
    monkeypatch, missing,
):
    monkeypatch.delenv(missing, raising=False)
    with patch.object(
        PalliumMcpClient, "relay_recipients", new_callable=AsyncMock,
    ) as request:
        text = await assert_tool_error(
            create_server(), "pallium_relay_address", {},
        )
    assert missing in text
    request.assert_not_awaited()


_RELAY_SCOPE_TOOL_METHODS = {
    "pallium_relay_address": ("relay_recipients", {}),
    "pallium_relay_recipients": ("relay_recipients", {}),
    "pallium_relay_work_refs": ("relay_work_refs", {}),
    "pallium_relay_attach_work_ref": ("relay_attach_work_ref", {"scope_ref": "scope", "local_ref": "local"}),
    "pallium_relay_detach_work_ref": ("relay_detach_work_ref", {"scope_ref": "scope", "local_ref": "local"}),
    "pallium_relay_participants": ("relay_work_ref_participants", {"scope_ref": "scope", "local_ref": "local"}),
    "pallium_relay_name": (
        "relay_name",
        {"current_runtime": _RUNTIME, "current_session_ref": _SESSION, "name": "review"},
    ),
    "pallium_relay_send": (
        "relay_send",
        {
            "message": "hello",
            "recipient": "@review",
            "sender_runtime": _RUNTIME,
            "sender_session_ref": _SESSION,
        },
    ),
    "pallium_relay_status": ("relay_status", {"message_id": "message"}),
    "pallium_relay_receive": ("relay_receive", {}),
    "pallium_relay_ack": ("relay_mcp_ack", {"delivery_id": "delivery", "receipt": "receipt"}),
    "pallium_relay_reply": ("relay_reply", {"delivery_id": "delivery", "message": "reply"}),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", _RELAY_SCOPE_TOOL_METHODS)
async def test_configured_relay_scope_accepts_matching_pair(monkeypatch, tool):
    client_method, arguments = _RELAY_SCOPE_TOOL_METHODS[tool]
    http_call = AsyncMock(return_value={})
    with patch.object(PalliumMcpClient, client_method, new=http_call):
        if tool in {"pallium_relay_address", "pallium_relay_recipients", "pallium_relay_status", "pallium_relay_receive"}:
            text = await assert_tool_error(create_server(), tool, {**arguments, **_SCOPE})
            assert "Relay scope" not in text
        else:
            content, _ = await create_server().call_tool(tool, {**arguments, **_SCOPE})
            assert "Relay scope" not in content[0].text
    http_call.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", _RELAY_SCOPE_TOOL_METHODS)
async def test_missing_relay_scope_is_actionable_and_never_calls_http(monkeypatch, tool):
    monkeypatch.delenv("PALLIUM_CONTAINER_REF", raising=False)
    client_method, arguments = _RELAY_SCOPE_TOOL_METHODS[tool]
    http_call = AsyncMock(return_value={})
    with patch.object(PalliumMcpClient, client_method, new=http_call):
        text = await assert_tool_error(create_server(), tool, arguments)
    assert _MISSING_SCOPE_ERROR in text
    http_call.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", _RELAY_SCOPE_TOOL_METHODS)
async def test_invalid_configured_relay_scope_never_calls_http(monkeypatch, tool):
    monkeypatch.setenv("PALLIUM_CONTAINER_REF", " ")
    client_method, arguments = _RELAY_SCOPE_TOOL_METHODS[tool]
    http_call = AsyncMock(return_value={})
    with patch.object(PalliumMcpClient, client_method, new=http_call):
        text = await assert_tool_error(create_server(), tool, arguments)
    assert "Error: Configured Relay scope is invalid." in text
    http_call.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", _RELAY_SCOPE_TOOL_METHODS)
@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        (
            {"container_ref": " "},
            "Error: Relay scope requires a non-blank container_ref.",
        ),
        (
            {"container_ref": "git:example.test/other"},
            "Error: Relay scope conflicts with configured trusted scope.",
        ),
    ],
)
async def test_partial_or_conflicting_relay_scope_never_calls_http(
    monkeypatch, tool, scope, expected,
):
    client_method, arguments = _RELAY_SCOPE_TOOL_METHODS[tool]
    http_call = AsyncMock(return_value={})
    with patch.object(PalliumMcpClient, client_method, new=http_call):
        text = await assert_tool_error(create_server(), tool, {**arguments, **scope})
    assert expected in text
    http_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_configured_actor_is_irrelevant_to_relay_scope(monkeypatch):
    monkeypatch.delenv("PALLIUM_ACTOR_REF", raising=False)
    captured = {}

    async def capture(_client, path, payload, **_kwargs):
        captured.update(path=path, payload=payload)
        return {}

    with patch.object(PalliumMcpClient, "_post_or_error", new=capture):
        text = await assert_tool_error(create_server(), "pallium_relay_receive", _SCOPE)
    assert "invalid relay receive response" in text
    assert captured["path"] == "/relay/turn"
    assert captured["payload"]["container_ref"] == _SCOPE["container_ref"]
    assert "actor_ref" not in captured["payload"]


@pytest.mark.asyncio
async def test_unconfigured_paired_scope_receive_to_reply_is_atomic(monkeypatch, asgi_post, asgi_get):
    scope = {"container_ref": "git:example.test/unconfigured-relay",}
    monkeypatch.delenv("PALLIUM_CONTAINER_REF", raising=False)
    monkeypatch.delenv("PALLIUM_ACTOR_REF", raising=False)
    bind_asgi_post(monkeypatch, asgi_post)
    await asgi_post("/relay/turn", {"runtime": _RUNTIME, "session_ref": _SESSION, **scope})
    await asgi_post("/relay/turn", {"runtime": "codex", "session_ref": "paired-sender", **scope})
    sent = await asgi_post("/relay/messages", {
        "sender_runtime": "codex",
        "sender_session_ref": "paired-sender",
        "recipient": f"{_RUNTIME}:{_SESSION}",
        "payload": "paired scope",
        **scope,
    })

    received, _ = await create_server().call_tool("pallium_relay_receive", scope)
    delivery = json.loads(received[0].text)["deliveries"][0]
    replied, _ = await create_server().call_tool("pallium_relay_reply", {
        "delivery_id": delivery["delivery_id"],
        "receipt": delivery["receipt"],
        "message": "paired reply",
        **scope,
    })
    assert json.loads(replied[0].text)["in_reply_to"] == sent["message_id"]
    status = await asgi_get(f"/relay/messages/{sent['message_id']}", scope)
    assert status["deliveries"][0]["state"] == "delivered"


@pytest.mark.asyncio
async def test_cross_container_fastmcp_relay_lifecycle_and_bare_runtime_rejection(
    monkeypatch: pytest.MonkeyPatch, relay_app, asgi_post, asgi_get,
):
    """FastMCP callers can route by endpoint or global alias across containers."""
    monkeypatch.setattr("core.relay_activation.sys.platform", "darwin")
    monkeypatch.setattr("app.dependencies.current_platform", lambda: "windows")
    bind_asgi_post(monkeypatch, asgi_post)

    async def get_from_app(_client, path, params):
        return await asgi_get(path, params)

    monkeypatch.setattr(PalliumMcpClient, "_get_or_error", get_from_app)
    monkeypatch.delenv("PALLIUM_CONTAINER_REF", raising=False)
    monkeypatch.delenv("PALLIUM_ACTOR_REF", raising=False)
    source = {"container_ref": "git:example.test/source",}
    target = {"container_ref": "git:example.test/target",}
    sender = (await asgi_post("/relay/turn", {
        "runtime": "codex", "session_ref": "mcp-source", **source,
    }))["session"]
    recipient = (await asgi_post("/relay/turn", {
        "runtime": "claude-code", "session_ref": "mcp-target", **target,
    }))["session"]

    monkeypatch.setenv("PALLIUM_AGENT_REF", "claude-code")
    monkeypatch.setenv("PALLIUM_THREAD_REF", "mcp-target")
    server = create_server()
    named, _ = await server.call_tool("pallium_relay_name", {
        "current_runtime": "claude-code", "current_session_ref": "mcp-target",
        "name": "global-review", **target,
    })
    assert json.loads(named[0].text)["alias"] == "global-review"

    sent, _ = await server.call_tool("pallium_relay_send", {
        "message": "canonical cross-container " + ("x" * 4_000),
        "recipient": recipient["endpoint_id"],
        "sender_runtime": "codex", "sender_session_ref": "mcp-source", **source,
    })
    sent_data = json.loads(sent[0].text)
    message_id = sent_data["message_id"]
    sent_delivery = sent_data["deliveries"][0]
    assert len(sent[0].text) <= 2_000
    assert {key: value for key, value in sent_delivery.items() if key != "activation"} == {
        "recipient_endpoint_id": recipient["endpoint_id"],
        "recipient_runtime": "claude-code",
        "recipient_session_ref": "mcp-target",
        "recipient_container_ref": target["container_ref"],
        "state": "pending",
        "destination_health": "active",
    }
    assert sent_delivery["activation"]["behavior"] == "idle_wake"
    assert sent_delivery["activation"]["fallback"] == "next_natural_turn"
    assert "payload" not in sent_data
    assert "claim_token" not in sent[0].text

    stored = await asgi_get(f"/relay/messages/{message_id}", source)
    assert stored["deliveries"][0]["state"] == "pending"

    received, _ = await server.call_tool("pallium_relay_receive", {**target})
    delivery = json.loads(received[0].text)["deliveries"][0]
    assert delivery["message_id"] == message_id
    acked, _ = await server.call_tool("pallium_relay_ack", {
        "delivery_id": delivery["delivery_id"], "receipt": delivery["receipt"], **target,
    })
    assert json.loads(acked[0].text)["state"] == "delivered"

    aliased, _ = await server.call_tool("pallium_relay_send", {
        "message": "alias cross-container",
        "recipient": "@global-review",
        "sender_runtime": "codex", "sender_session_ref": "mcp-source", **source,
    })
    alias_data = json.loads(aliased[0].text)
    alias_delivery = alias_data["deliveries"][0]
    received_alias, _ = await server.call_tool("pallium_relay_receive", {**target})
    alias_claim = json.loads(received_alias[0].text)["deliveries"][0]
    reply_secret = "ghp_" + ("R" * 36)
    reply_args = {
        "delivery_id": alias_claim["delivery_id"], "receipt": alias_claim["receipt"],
        "message": ("z" * 4_000) + f" Authorization: Bearer {reply_secret}", **target,
    }
    replied, _ = await server.call_tool("pallium_relay_reply", reply_args)
    repeated, _ = await server.call_tool("pallium_relay_reply", reply_args)
    reply_data = json.loads(replied[0].text)
    repeated_data = json.loads(repeated[0].text)
    assert len(replied[0].text) <= 2_000
    assert reply_secret not in replied[0].text
    assert reply_data["message_id"] == repeated_data["message_id"]
    assert reply_data["in_reply_to"] == alias_data["message_id"]
    assert {key: value for key, value in reply_data["deliveries"][0].items() if key != "activation"} == {
        "recipient_endpoint_id": sender["endpoint_id"],
        "recipient_runtime": "codex",
        "recipient_session_ref": "mcp-source",
        "recipient_container_ref": source["container_ref"],
        "state": "pending",
        "destination_health": "active",
    }
    assert reply_data["deliveries"][0]["activation"]["behavior"] == "busy_queue"
    assert reply_data["deliveries"][0]["activation"]["fallback"] == "next_natural_turn"
    assert "claim_token" not in replied[0].text
    assert alias_delivery["recipient_endpoint_id"] == recipient["endpoint_id"]

    long_reply_delivery = (await asgi_post("/relay/turn", {
        "runtime": "codex", "session_ref": "mcp-source", **source,
    }))["deliveries"][0]
    assert long_reply_delivery["message_id"] == reply_data["message_id"]
    acked_long, _ = await server.call_tool("pallium_relay_ack", {
        "delivery_id": long_reply_delivery["delivery_id"],
        "receipt": long_reply_delivery["receipt"],
        **source,
    })
    assert json.loads(acked_long[0].text)["state"] == "delivered"

    short_seed, _ = await server.call_tool("pallium_relay_send", {
        "message": "short retry seed",
        "recipient": "@global-review",
        "sender_runtime": "codex",
        "sender_session_ref": "mcp-source",
        **source,
    })
    received_short, _ = await server.call_tool("pallium_relay_receive", target)
    short_inbound = json.loads(received_short[0].text)["deliveries"][0]
    assert short_inbound["message_id"] == json.loads(short_seed[0].text)["message_id"]
    short_reply_args = {
        "delivery_id": short_inbound["delivery_id"],
        "receipt": short_inbound["receipt"],
        "message": "short claimed reply",
        **target,
    }
    short_reply, _ = await server.call_tool("pallium_relay_reply", short_reply_args)
    short_reply_data = json.loads(short_reply[0].text)
    short_outbound = (await asgi_post("/relay/turn", {
        "runtime": "codex", "session_ref": "mcp-source", **source,
    }))["deliveries"][0]
    assert short_outbound["message_id"] == short_reply_data["message_id"]

    retried, _ = await server.call_tool("pallium_relay_reply", short_reply_args)
    retried_data = json.loads(retried[0].text)
    assert retried_data["message_id"] == short_reply_data["message_id"]
    assert retried_data["deliveries"][0]["receipt"] == short_outbound["receipt"]
    assert "claim_token" not in retried[0].text

    acked_short, _ = await server.call_tool("pallium_relay_ack", {
        "delivery_id": short_outbound["delivery_id"],
        "receipt": short_outbound["receipt"],
        **source,
    })
    assert json.loads(acked_short[0].text)["state"] == "delivered"

    from sqlalchemy import func, select
    from storage.sqlite_schema import RelayDeliveryRecord, RelayMessageRecord

    with relay_app.state.pallium_service._storage._relay_session_factory() as db:
        before = (
            db.scalar(select(func.count()).select_from(RelayMessageRecord)),
            db.scalar(select(func.count()).select_from(RelayDeliveryRecord)),
        )
    rejected = await assert_tool_error(server, "pallium_relay_send", {
        "message": "must not broadcast", "recipient": "codex",
        "sender_runtime": "codex", "sender_session_ref": "mcp-source", **source,
    })
    assert "422" in rejected
    with relay_app.state.pallium_service._storage._relay_session_factory() as db:
        after = (
            db.scalar(select(func.count()).select_from(RelayMessageRecord)),
            db.scalar(select(func.count()).select_from(RelayDeliveryRecord)),
        )
    assert after == before

@pytest.mark.asyncio
async def test_redacted_send_and_reply_summaries_are_safe_and_bounded(
    monkeypatch: pytest.MonkeyPatch, relay_app, asgi_post, asgi_get,
):
    from itertools import count
    from threading import get_ident
    from types import SimpleNamespace
    from storage import sqlite_queue
    import time

    bind_asgi_work_refs(monkeypatch, asgi_post, asgi_get)
    sender = "s" * 255
    storage = relay_app.state.pallium_service._storage
    native_turn, native_time = storage.relay_turn, sqlite_queue.time
    native_monotonic = time.monotonic

    def setup_turn(**kwargs):
        provider_thread = get_ident()
        logical_monotonic = count(step=.001).__next__
        qualified_time = SimpleNamespace(**vars(native_time))
        qualified_time.monotonic = lambda: (
            logical_monotonic() if get_ident() == provider_thread else native_monotonic())
        with monkeypatch.context() as setup:
            setup.setattr(sqlite_queue, "time", qualified_time)
            return native_turn(**kwargs)

    with monkeypatch.context() as setup:
        setup.setattr(storage, "relay_turn", setup_turn)
        for runtime, session in ((_RUNTIME, _SESSION), ("codex", sender)):
            await asgi_post("/relay/turn", {"runtime": runtime, "session_ref": session, **_SCOPE})
    assert storage.relay_turn == native_turn and sqlite_queue.time is native_time
    assert time.monotonic is native_monotonic

    server = create_server()

    async def send(message: str, recipient: str = f"{_RUNTIME}:{_SESSION}", **extra):
        content, _ = await server.call_tool("pallium_relay_send", {
            "message": message,
            "recipient": recipient,
            "sender_runtime": "codex",
            "sender_session_ref": sender,
            **extra,
        })
        return content[0].text, json.loads(content[0].text)

    repro = "session_id: wake uses socket/pipe+token+scope after restart"
    _, repro_result = await send(repro)
    assert repro_result["redacted"] is False
    assert repro_result["payload"] == repro

    unicode_payload = "日本語 🦾 résumé"
    _, unicode_result = await send(unicode_payload)
    assert unicode_result["payload"] == unicode_payload

    secret = "ghp_" + ("A" * 36)
    secret_text, secret_result = await send(f"credential: {secret} for Relay")
    assert secret_result["redacted"] is True
    assert secret not in secret_text
    assert secret_result["payload"] != f"credential: {secret} for Relay"

    received, _ = await server.call_tool("pallium_relay_receive", {})
    deliveries = json.loads(received[0].text)["deliveries"]
    assert len(received[0].text) <= 2000
    assert len(deliveries) == 1, received[0].text
    reply_delivery = deliveries[0]
    assert reply_delivery["payload"] and repro.startswith(reply_delivery["payload"])
    recovered = reply_delivery["payload"]
    offset = reply_delivery["next_offset"]
    while offset is not None:
        page, _ = await server.call_tool("pallium_relay_status", {"message_id": reply_delivery["message_id"], "offset": offset})
        assert len(page[0].text) <= 2000
        body = json.loads(page[0].text)
        recovered += body["payload"]
        offset = body["next_offset"]
    assert recovered == repro
    original_status = await asgi_get(f"/relay/messages/{reply_delivery['message_id']}", _SCOPE)
    assert original_status["deliveries"][0]["state"] == "claimed"
    reply_args = {
        "delivery_id": reply_delivery["delivery_id"],
        "receipt": reply_delivery["receipt"],
        "message": f"Authorization: Bearer {secret}",
    }
    first_reply, _ = await server.call_tool("pallium_relay_reply", reply_args)
    second_reply, _ = await server.call_tool("pallium_relay_reply", reply_args)
    assert secret not in first_reply[0].text
    assert secret not in second_reply[0].text

    escaped = chr(34) + chr(92)
    long_session = (escaped * 128 + chr(34))[:255]
    long_container = (escaped * 256)[:512]
    long_target = (await asgi_post("/relay/turn", {
        "runtime": _RUNTIME,
        "session_ref": long_session,
        "container_ref": long_container,
    }))["session"]
    oversized = "Bearer " + ("A" * 20) + " " + ("z" * 1472)
    oversized_text, oversized_result = await send(
        oversized, long_target["endpoint_id"], expires_in_seconds=60,
    )
    oversized_delivery = oversized_result["deliveries"][0]
    assert len(oversized_text) <= 2000
    assert oversized_result["redacted"] is True
    assert oversized_result["payload_truncated"] is True
    assert "[truncated]" in oversized_result["payload"]
    assert oversized_delivery["recipient_endpoint_id"] == long_target["endpoint_id"]
    assert oversized_delivery["recipient_runtime"] == _RUNTIME
    assert oversized_delivery["recipient_container_ref"] == long_container
    assert oversized_delivery["state"] == "pending"
    assert oversized_delivery["destination_health"] == "active"
    assert oversized_delivery["omitted_fields"] == ["recipient_session_ref"]
    assert oversized not in oversized_text
    assert "A" * 20 not in oversized_text
    assert "claim_token" not in oversized_text

@pytest.mark.asyncio
async def test_recipient_address_book_pages_selectors_filters_and_lifecycle(
    monkeypatch: pytest.MonkeyPatch, relay_app, asgi_post, asgi_get,
):
    bind_asgi_work_refs(monkeypatch, asgi_post, asgi_get)
    server = create_server()

    async def page(**arguments):
        content, _ = await server.call_tool("pallium_relay_recipients", arguments)
        assert len(content[0].text) <= 2000
        return json.loads(content[0].text)

    assert await page() == {
        "recipients": [], "offset": 0, "next_offset": None,
        "has_more": False, "total_count": 0,
    }

    sender = "address-book-sender"
    await asgi_post("/relay/turn", {"runtime": "codex", "session_ref": sender, **_SCOPE})
    targets = [f"target-{index:02d}" for index in range(14)]
    for index, session in enumerate(targets):
        await asgi_post("/relay/turn", {
            "runtime": "codex", "session_ref": session,
            "title": f"מפתח 日本語 {index}", **_SCOPE,
        })
    await asgi_post("/relay/turn", {
        "runtime": "claude-code", "session_ref": "claude-target", **_SCOPE,
    })
    await asgi_post("/relay/sessions/name", {
        "runtime": "codex", "session_ref": targets[0], "alias": "review", **_SCOPE,
    })
    await asgi_post("/relay/sessions/name", {
        "runtime": "codex", "session_ref": targets[1], "alias": "review",
        "replace_existing": True, **_SCOPE,
    })
    await asgi_post("/relay/sessions/close", {
        "runtime": "codex", "session_ref": targets[2], **_SCOPE,
    })

    seen: list[dict] = []
    offset = 0
    total = None
    while True:
        current = await page(runtime="codex", offset=offset)
        total = current["total_count"] if total is None else total
        assert current["total_count"] == total
        seen.extend(current["recipients"])
        if not current["has_more"]:
            assert current["next_offset"] is None
            break
        assert current["next_offset"] > offset
        offset = current["next_offset"]

    repeated: list[str] = []
    offset = 0
    while True:
        current = await page(runtime="codex", offset=offset)
        repeated.extend(item["session_ref"] for item in current["recipients"])
        if not current["has_more"]:
            break
        offset = current["next_offset"]
    refs = [item["session_ref"] for item in seen]
    assert len(refs) == len(set(refs)) == len(targets)
    assert repeated == refs
    assert targets[2] not in refs
    assert all(item["runtime"] == "codex" for item in seen)
    assert all(item["exact_selector"] == item["endpoint_id"] for item in seen)
    holder = next(item for item in seen if item["session_ref"] == targets[1])
    released = next(item for item in seen if item["session_ref"] == targets[0])
    assert holder["alias_selector"] == "@review"
    assert "alias_selector" not in released
    assert any(item["title"].startswith("מפתח 日本語") for item in seen)

    all_sessions: list[dict] = []
    offset = 0
    while True:
        current = await page(runtime="codex", include_inactive=True, offset=offset)
        all_sessions.extend(current["recipients"])
        if not current["has_more"]:
            break
        offset = current["next_offset"]
    closed = next(item for item in all_sessions if item["session_ref"] == targets[2])
    assert closed["state"] == "closed"
    assert "alias_selector" not in closed
    assert (await page(runtime="codex", offset=999))["recipients"] == []

    shared_ref = "same-ref"
    outside_only = "outside-only"
    cutoff_ref = "at-cutoff"
    before_cutoff_ref = "before-cutoff"
    dormant_active_ref = "dormant-active"
    closed_ref = "closed-exact"
    long_ref = "界" * 255
    other_scope = {"container_ref": "git:example.test/other"}
    for runtime, session_ref, scope in (
        ("codex", shared_ref, _SCOPE),
        ("claude-code", shared_ref, _SCOPE),
        ("codex", shared_ref, other_scope),
        ("codex", outside_only, other_scope),
        ("codex", cutoff_ref, _SCOPE),
        ("codex", before_cutoff_ref, _SCOPE),
        ("codex", dormant_active_ref, _SCOPE),
        ("codex", closed_ref, _SCOPE),
        ("codex", long_ref, _SCOPE),
    ):
        await asgi_post("/relay/turn", {
            "runtime": runtime, "session_ref": session_ref, **scope,
        })
    await asgi_post("/relay/sessions/close", {
        "runtime": "codex", "session_ref": closed_ref, **_SCOPE,
    })

    from datetime import datetime, timedelta, timezone
    from sqlalchemy import select
    from core.relay import RELAY_RECENT_SECONDS
    from storage.sqlite_schema import RelaySessionRecord
    import storage.sqlite_relay as sqlite_relay

    fixed_now = datetime.now(timezone.utc)
    storage = relay_app.state.pallium_service._storage
    with storage._begin_relay_immediate() as db:
        for session_ref, delta in (
            (cutoff_ref, timedelta(seconds=RELAY_RECENT_SECONDS)),
            (before_cutoff_ref, timedelta(
                seconds=RELAY_RECENT_SECONDS, microseconds=1,
            )),
            (dormant_active_ref, timedelta(
                seconds=RELAY_RECENT_SECONDS, microseconds=1,
            )),
        ):
            row = db.execute(select(RelaySessionRecord).where(
                RelaySessionRecord.container_ref == _SCOPE["container_ref"],
                RelaySessionRecord.runtime == "codex",
                RelaySessionRecord.session_ref == session_ref,
            )).scalar_one()
            row.last_seen_at = fixed_now - delta
    assert storage.relay_mark_unreachable(
        runtime="codex", session_ref=shared_ref,
        container_ref=_SCOPE["container_ref"],
        attempt_started_at=fixed_now + timedelta(seconds=1),
    )
    assert storage.relay_mark_unreachable(
        runtime="codex", session_ref=before_cutoff_ref,
        container_ref=_SCOPE["container_ref"],
        attempt_started_at=fixed_now + timedelta(seconds=1),
    )
    real_now = sqlite_relay._now
    monkeypatch.setattr(
        sqlite_relay,
        "_now",
        lambda value=None: fixed_now if value is None else real_now(value),
    )

    watched_refs = (
        shared_ref, cutoff_ref, before_cutoff_ref, dormant_active_ref, closed_ref,
    )
    with storage._relay_session_factory() as db:
        before_reads = db.execute(select(
            RelaySessionRecord.session_ref,
            RelaySessionRecord.state,
            RelaySessionRecord.last_seen_at,
            RelaySessionRecord.closed_at,
        ).where(
            RelaySessionRecord.container_ref == _SCOPE["container_ref"],
            RelaySessionRecord.runtime == "codex",
            RelaySessionRecord.session_ref.in_(watched_refs),
        ).order_by(RelaySessionRecord.session_ref)).all()

    exact = await page(runtime="codex", session_ref=shared_ref)
    assert [(row["runtime"], row["session_ref"]) for row in exact["recipients"]] == [
        ("codex", shared_ref)
    ]
    assert exact["total_count"] == 1
    assert (await page(
        runtime="codex", session_ref=shared_ref, offset=1,
    )) == {
        "recipients": [], "offset": 1, "next_offset": None,
        "has_more": False, "total_count": 1,
    }
    assert [
        row["runtime"]
        for row in (await page(
            runtime="claude-code", session_ref=shared_ref,
        ))["recipients"]
    ] == ["claude-code"]
    assert (await page(
        runtime="codex", session_ref=outside_only,
    ))["recipients"] == []
    assert (await page(
        runtime="codex", session_ref=cutoff_ref,
    ))["recipients"][0]["session_ref"] == cutoff_ref
    before_cutoff = await page(runtime="codex", session_ref=before_cutoff_ref)
    before_cutoff_inactive = await page(
        runtime="codex", session_ref=before_cutoff_ref, include_inactive=True,
    )
    assert before_cutoff == before_cutoff_inactive
    dormant_unreachable = before_cutoff["recipients"][0]
    assert dormant_unreachable["state"] == "dormant"
    assert dormant_unreachable["destination_health"] == "unreachable"
    dormant_active = await page(runtime="codex", session_ref=dormant_active_ref)
    dormant_active_inactive = await page(
        runtime="codex", session_ref=dormant_active_ref, include_inactive=True,
    )
    assert dormant_active == dormant_active_inactive
    assert dormant_active["recipients"][0]["state"] == "dormant"
    assert dormant_active["recipients"][0]["destination_health"] == "active"
    recent_unreachable = (await page(
        runtime="codex", session_ref=shared_ref,
    ))["recipients"][0]
    assert recent_unreachable["state"] == "recent"
    assert recent_unreachable["destination_health"] == "unreachable"
    closed = await page(runtime="codex", session_ref=closed_ref)
    closed_inactive = await page(
        runtime="codex", session_ref=closed_ref, include_inactive=True,
    )
    assert closed == closed_inactive
    assert closed["recipients"][0]["state"] == "closed"
    assert closed["recipients"][0]["destination_health"] is None
    last_seen_by_ref = {
        row.session_ref: row.last_seen_at.isoformat() for row in before_reads
    }
    assert dormant_unreachable["last_seen_at"] == last_seen_by_ref[before_cutoff_ref]
    assert dormant_active["recipients"][0]["last_seen_at"] == last_seen_by_ref[dormant_active_ref]
    assert recent_unreachable["last_seen_at"] == last_seen_by_ref[shared_ref]
    assert closed["recipients"][0]["last_seen_at"] == last_seen_by_ref[closed_ref]
    assert (await page(
        runtime="codex", session_ref=long_ref,
    ))["recipients"][0]["session_ref"] == long_ref

    recent_refs: list[str] = []
    offset = 0
    while True:
        current = await page(runtime="codex", offset=offset)
        recent_refs.extend(item["session_ref"] for item in current["recipients"])
        if not current["has_more"]:
            break
        offset = current["next_offset"]
    assert cutoff_ref in recent_refs
    assert before_cutoff_ref not in recent_refs
    assert dormant_active_ref not in recent_refs
    assert shared_ref not in recent_refs
    with storage._relay_session_factory() as db:
        after_reads = db.execute(select(
            RelaySessionRecord.session_ref,
            RelaySessionRecord.state,
            RelaySessionRecord.last_seen_at,
            RelaySessionRecord.closed_at,
        ).where(
            RelaySessionRecord.container_ref == _SCOPE["container_ref"],
            RelaySessionRecord.runtime == "codex",
            RelaySessionRecord.session_ref.in_(watched_refs),
        ).order_by(RelaySessionRecord.session_ref)).all()
    assert after_reads == before_reads

    invalid_exact = (
        ({"session_ref": shared_ref}, "runtime is required"),
        ({"runtime": "invalid", "session_ref": shared_ref}, "unknown runtime"),
        ({"runtime": "codex", "session_ref": ""}, "session_ref is required"),
        ({"runtime": "codex", "session_ref": " padded "}, "surrounding whitespace"),
        ({"runtime": "codex", "session_ref": "line\nbreak"}, "control characters"),
        ({"runtime": "codex", "session_ref": "界" * 256}, None),
    )
    for arguments, expected in invalid_exact:
        error = await assert_tool_error(
            server, "pallium_relay_recipients", arguments,
        )
        payload = tool_error_payload(error)
        assert payload["status_code"] == 422
        if expected is not None:
            assert expected in error

    sent, _ = await server.call_tool("pallium_relay_send", {
        "message": "canonical alias works", "recipient": holder["alias_selector"],
        "sender_runtime": "codex", "sender_session_ref": sender,
    })
    delivery = json.loads(sent[0].text)["deliveries"][0]
    assert delivery["recipient_session_ref"] == targets[1]

    exact, _ = await server.call_tool("pallium_relay_send", {
        "message": "exact fallback works", "recipient": released["exact_selector"],
        "sender_runtime": "codex", "sender_session_ref": sender,
    })
    exact_delivery = json.loads(exact[0].text)["deliveries"][0]
    assert exact_delivery["recipient_session_ref"] == targets[0]

    conflict = await assert_tool_error(server, "pallium_relay_recipients", {
        "container_ref": "git:example.test/other",
    })
    assert "Relay scope conflicts" in conflict
    other_actor, _ = await server.call_tool("pallium_relay_recipients", {
        "container_ref": _SCOPE["container_ref"],
    })
    assert json.loads(other_actor[0].text)["recipients"]


@pytest.mark.asyncio
async def test_participant_pages_trim_to_budget_with_truthful_continuation():
    rows = [
        {
            "endpoint_id": f"relay-session-{index:032x}",
            "session_ref": '"' * 3_000 + str(index),
        }
        for index in range(5)
    ]

    async def page(_client, *, offset, limit, **_kwargs):
        return {
            "contract": "relay-session-work-associations/v1",
            "participants": rows[offset:offset + limit],
        }

    seen = []
    offset = 0
    with patch.object(PalliumMcpClient, "relay_work_ref_participants", new=page):
        server = create_server()
        while True:
            content, _ = await server.call_tool(
                "pallium_relay_participants",
                {"scope_ref": "scope", "local_ref": "local", "offset": offset},
            )
            assert len(content[0].text) <= 12_000
            body = json.loads(content[0].text)
            page_rows = body["participants"]
            seen.extend(row["endpoint_id"] for row in page_rows)
            if body["next_offset"] is None:
                break
            assert body["next_offset"] == offset + len(page_rows)
            offset = body["next_offset"]

    assert seen == [row["endpoint_id"] for row in rows]
@pytest.mark.asyncio
async def test_participant_secret_is_rejected_before_transport():
    secret = "ghp_" + "A" * 36
    with patch.object(
        PalliumMcpClient, "relay_work_ref_participants", new_callable=AsyncMock
    ) as request:
        text = await assert_tool_error(create_server(), "pallium_relay_participants", {"scope_ref": "tracker:v1:example.test#project", "local_ref": secret})
    assert secret not in text
    assert "invalid readable work reference" in text
    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_transport_redacts_secret_from_http_error(monkeypatch):
    from app.mcp.context import PalliumContext

    secret = "ghp_" + "A" * 36
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            422,
            json={"detail": [{"input": secret}]},
            request=request,
        )
    )
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *args, **kwargs: real_client(*args, transport=transport, **kwargs),
    )
    result = await PalliumMcpClient(
        PalliumContext(base_url="http://testserver")
    )._get_or_error(
        "/relay/work-refs/participants",
        {"scope_ref": "scope", "local_ref": secret},
    )
    rendered = json.dumps(result)
    assert secret not in rendered
    assert result["error"] == "HTTP 422 from /relay/work-refs/participants"

@pytest.mark.parametrize(
    ("method", "exc", "category"),
    [
        ("GET", httpx.ConnectError("secret-endpoint"), "connect"),
        ("GET", httpx.ReadTimeout("secret-read"), "read_timeout"),
        ("POST", httpx.WriteTimeout("secret-write"), "write_timeout"),
        ("POST", httpx.PoolTimeout("secret-pool"), "pool_timeout"),
    ],
)
def test_relay_transport_diagnostic_is_allowlisted(method, exc, category):
    result = _relay_transport_error(method, exc)
    assert result == {
        "error": f"Relay {method} {category} failure",
        "error_kind": "transport_timeout" if category.endswith("timeout") else "transport_unavailable",
        "retryable": method == "GET" or category == "connect",
        "action": "check service health and retry once" if (method == "GET" or category == "connect") else "check delivery status before retrying",
    }
    assert "secret" not in json.dumps(result)
@pytest.mark.asyncio
async def test_relay_transport_diagnostic_survives_tool_error():
    diagnostic = _relay_transport_error("GET", httpx.ConnectError("secret endpoint"))
    with patch.object(PalliumMcpClient, "relay_recipients", new=AsyncMock(return_value=diagnostic)):
        text = await assert_tool_error(create_server(), "pallium_relay_recipients", _SCOPE)
    assert tool_error_payload(text) == diagnostic


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runtime", "session"),
    [("codex", "trace-codex"), ("claude-code", "trace-claude")],
)
async def test_registered_trace_preserves_actionable_uncertain_guidance(
    monkeypatch: pytest.MonkeyPatch,
    relay_app,
    asgi_post,
    asgi_get,
    runtime,
    session,
) -> None:
    bind_asgi_work_refs(monkeypatch, asgi_post, asgi_get)
    await asgi_post(
        "/relay/turn",
        {"runtime": "codex", "session_ref": "trace-sender", **_SCOPE},
    )
    await asgi_post(
        "/relay/turn",
        {"runtime": runtime, "session_ref": session, **_SCOPE},
    )
    from core.relay import RelayService

    service = RelayService(relay_app.state.pallium_service._storage)
    sent = service.send(
        sender_runtime="codex",
        sender_session_ref="trace-sender",
        recipient=f"{runtime}:{session}",
        payload="trace guidance",
        **_SCOPE,
    )
    storage = service._store
    assert storage.relay_record_trace_event(
        {
            "attempt_id": "relay-activation-" + "d" * 32,
            "delivery_id": sent["deliveries"][0]["delivery_id"],
            "stage": "completed",
            "outcome": "uncertain",
            "reason": "nonzero_exit",
            "evidence": ["submission_attempted"],
            "native_retry_safe": False,
        }
    )
    content, _ = await create_server().call_tool(
        "pallium_relay_trace", {"message_id": sent["message_id"]}
    )
    trace = json.loads(content[0].text)
    assert trace["explanation"].startswith("Needs intervention:")
    if runtime == "codex":
        assert (
            "normal user prompt directly in the existing Codex recipient task"
            in trace["explanation"]
        )
        assert "UserPromptSubmit" in trace["explanation"]
        assert "ordinary turn" not in trace["explanation"]
    else:
        assert "ordinary turn" in trace["explanation"]
        assert "UserPromptSubmit" not in trace["explanation"]
    assert "do not resend" in trace["explanation"]
    snapshot = trace["delivery_snapshots"][0]
    assert snapshot["state"] == "pending" and snapshot["attempts"] == 0
    assert trace["events"][-1]["native_retry_safe"] is False
