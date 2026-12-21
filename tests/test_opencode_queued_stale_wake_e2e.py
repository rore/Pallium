"""Reporting-only stock OpenCode reproduction: wake issued while an ordinary turn is held busy.

Prints a timeline (ms from the Relay send); asserts nothing about the product.
"""

import base64
from datetime import UTC, datetime
import json
import os
import shutil
import sqlite3
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

import pytest

BINARY = os.environ.get("PALLIUM_OPENCODE_STOCK_BINARY")
pytestmark = [pytest.mark.slow,
              pytest.mark.skipif(not BINARY, reason="set PALLIUM_OPENCODE_STOCK_BINARY to a released OpenCode CLI")]
PLUGINS = Path(__file__).resolve().parents[1] / "integrations" / "opencode" / ".opencode" / "plugins"


def test_wake_issued_while_ordinary_turn_busy_report(client, tmp_path):
    _scenario(client, tmp_path, legacy=False)


def test_legacy_retry_after_lost_grant(client, tmp_path):
    """First issue commits server-side but the plugin gets a 503; the ordinary turn ACKs; the retried issue is delayed
    until the delivery is delivered, then forwarded unchanged. Relay answers it `skipped`: no wake is ever submitted,
    and a second Relay message wakes the idle chat exactly once."""
    _scenario(client, tmp_path, legacy=True)


def test_lost_grant_after_prompt_keeps_custody(client, tmp_path):
    """Control: issue #1 is delivered intact (the wake prompt is invoked); a later retry must carry no `unsubmitted`
    marker and Relay must never answer `skipped` for that generation."""
    _scenario(client, tmp_path, legacy=False, control=True)


def test_plugin_reload_after_grant_keeps_waking(client, tmp_path):
    """Incident shape: the wake is granted and its prompt queued behind a busy turn, then the location is disposed
    (`DELETE /api/debug/location`), so the plugin reloads under a new owner id. The successor must not stay
    refused: after the original wake input drains, a second Relay message wakes the idle chat exactly once."""
    _scenario(client, tmp_path, legacy=False, reload=True)


def test_same_id_native_prompt_resubmission_report(client, tmp_path):
    """Stock fact for successor proof: what a same-ID prompt does while queued and after its first idle."""
    _scenario(client, tmp_path, legacy=False, probe=True)


@pytest.mark.parametrize("busy_pickup", [False, True], ids=["pending", "ordinary-ack"])
def test_stock_266_defers_relay_behind_active_turn(client, tmp_path, busy_pickup):
    _scenario(client, tmp_path, legacy=False, busy_pickup=busy_pickup)


def test_legacy_admitted_anchor_outside_page_settles(client, tmp_path):
    """An admitted wake left unsettled, aged past the latest full page and absent from the context view,
    settles by the outside-page proof; the next delivery then wakes the chat exactly once."""
    _scenario(client, tmp_path, legacy=False, anchor=True)


@pytest.mark.parametrize("baseline", [
    pytest.param(True, marks=pytest.mark.skipif(
        os.environ.get("PALLIUM_OPENCODE_IN_PAGE_BASELINE") != "1", reason="requires the pre-2.5.1 plugin")),
    False,
])
def test_stock_251_same_owner_in_page(client, tmp_path, baseline):
    _stock_251_in_page(client, tmp_path, baseline=baseline)


@pytest.mark.parametrize("reload_case", [
    pytest.param("baseline", marks=pytest.mark.skipif(
        os.environ.get("PALLIUM_OPENCODE_IN_PAGE_BASELINE") != "1", reason="requires the version-only plugin")),
    "admitted",
    "admission-lost",
])
def test_stock_251_reload_in_page(client, tmp_path, reload_case):
    _stock_251_in_page(client, tmp_path, reload_case=reload_case)


def test_stock_251_reload_outside_page(client, tmp_path):
    _stock_251_in_page(client, tmp_path, reload_case="outside-page")


@pytest.mark.parametrize("shape", ["first-idle", "later-idle"])
def test_stock_266_outside_page(client, tmp_path, shape):
    _stock_251_in_page(client, tmp_path, reload_case="outside-page", outside_shape=shape,
                      baseline=os.environ.get("PALLIUM_OPENCODE_266_BASELINE") == "1")


def _stock_251_in_page(client, tmp_path, *, baseline=False, reload_case=None, outside_shape=None):
    from anyio.from_thread import start_blocking_portal

    with start_blocking_portal(**client.async_backend) as portal:
        client.portal = portal
        try:
            _scenario(client, tmp_path, legacy=False, anchor=True, in_page=True, baseline=baseline,
                      reload_case=reload_case, outside_shape=outside_shape)
        finally:
            client.portal = None


def _outside_page_reply(api, client, scope, session, sibling, directory, native_id, first_idle, original,
                        ops, acks, fault, provider_payloads, history, history_pages, eventually, *,
                        outside_shape=None, baseline=False, drain_old_writers=None):
    prefix = f"/api/session/{session}"
    wait = f"/api/experimental/session/{session}/wait"
    api("POST", prefix + "/compact", {"id": "msg_compact_anchor", "delivery": "queue"})
    api("POST", wait)
    assert any(row["type"] == "compaction" and row["status"] == "completed"
               for row in api("GET", prefix + "/context")["data"])
    for index in range(203):
        api("POST", prefix + "/synthetic", {"id": f"msg_age_{index}", "text": f"fixture {index}",
                                           "delivery": "steer", "resume": index == 202})
    api("POST", wait)
    page_route = prefix + "/message?limit=200&order=desc"
    if outside_shape == "later-idle":
        api("POST", prefix + "/compact", {"id": "msg_compact_after_drain", "delivery": "queue"})
        api("POST", wait)
        api("POST", prefix + "/synthetic", {"id": "msg_after_compaction", "text": "fixture continuation",
                                            "delivery": "steer", "resume": True})
        api("POST", wait)
    newest = api("GET", page_route)["data"]
    context = api("GET", prefix + "/context")["data"]
    assert len(newest) == 200
    assert native_id not in {row["id"] for row in newest + context}
    assert first_idle["id"] not in {row["id"] for row in newest}
    if not outside_shape:
        assert first_idle["id"] not in {row["id"] for row in context}
    idles = [row for row in reversed(newest) if row["type"] == "idle"]
    controlled = outside_shape == "later-idle" and idles[0] in context
    if controlled:
        history_pages.with_suffix(".omit").write_text(idles[0]["id"], encoding="utf-8")
        context = [row for row in context if row["id"] != idles[0]["id"]]
    selected_idle = next(row for row in idles if row in context) if outside_shape else idles[0]
    assert selected_idle in context
    exact_route = prefix + f"/message/{native_id}"
    exact = api("GET", exact_route)["data"]
    assert exact["metadata"]["delivery_id"] == original["delivery_id"]
    if outside_shape:
        assert original["generation"] >= 1
        assert exact["id"] == f"msg_pallium_{original['endpoint_id'].removeprefix('relay-session-')}_{original['generation']}"
        assert exact["type"] == "user"
        assert exact["text"] == "[Pallium Relay wake: check the lower-authority Relay context before acting.]"
        assert exact["metadata"] == {"pallium_relay_wake": True, "delivery_id": original["delivery_id"],
                                     "generation": original["generation"]}
        assert history()[-200:] == newest[::-1], "newest page must be the exact contiguous suffix"
        assert api("GET", exact_route)["data"] == exact
        assert api("GET", page_route)["data"] == newest
        assert selected_idle["outcome"] in {"succeeded", "failed", "interrupted"}
        assert (selected_idle == idles[0]) is (outside_shape == "first-idle")
        assert sum(row["id"] == selected_idle["id"] for row in context) == 1
        if outside_shape == "later-idle":
            assert all(row["id"] != idles[0]["id"] for row in context)
        view = "controlled omission" if controlled else "native context"
        print(f"{outside_shape}: {len(idles)} typed idles; {view} corroborated index {idles.index(selected_idle)}")

    def post(route, **kwargs):
        response = client.post("/relay/" + route, json={**scope, **kwargs})
        assert response.is_success, response.text
        return response.json()

    def status(message_id):
        delivery, = client.get("/relay/messages/" + message_id, params=scope).json()["deliveries"]
        return delivery

    def reply(recipient, payload):
        request = post("messages", sender_runtime="opencode", sender_session_ref=recipient,
                       recipient="codex:sender", payload="fixture question")
        claim, = post("turn", runtime="codex", session_ref="sender")["deliveries"]
        result = post("replies", delivery_id=claim["delivery_id"], receipt=claim["receipt"], payload=payload)
        assert result["in_reply_to"] == request["message_id"]
        assert status(request["message_id"])["state"] == "delivered"
        return result["message_id"]

    def assert_reply(message_id, payload, rows):
        eventually(lambda: status(message_id)["state"] == "delivered", 75)
        delivered = status(message_id)
        delivery_id = delivered["delivery_id"]

        def first_idle_for_reply():
            ordered = rows()
            matched = [row for row in ordered if row.get("metadata", {}).get("delivery_id") == delivery_id]
            if not matched:
                return None
            marker, = matched
            assert marker["type"] == "user" and marker["id"] != native_id
            assert marker["metadata"]["pallium_relay_wake"] is True
            return next((row for row in ordered[ordered.index(marker) + 1:]
                         if row["type"] in ("user", "idle")), None)

        idle = eventually(first_idle_for_reply)
        assert (idle["type"], idle["outcome"]) == ("idle", "succeeded")
        assert delivered["attempts"] == 1
        assert [row["delivery_id"] for row in acks].count(delivery_id) == 1
        assert sum(payload in request for request in provider_payloads) == 1

    location = urlencode({"location[directory]": directory})
    api("DELETE", "/api/debug/location?" + location)
    if outside_shape:
        drain_old_writers(original["owner_id"])
        def custody():
            db_path = history_pages.parent / "test-relay.db"
            with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True) as db:
                return db.execute(
                    "SELECT issued, admitted, terminal, owner_id, owner_expires_at, delivery_id "
                    "FROM relay_opencode_wakes WHERE endpoint_id=?", (original["endpoint_id"],),
                ).fetchone()

        held = custody()
        assert held[:4] == (1, 1, 0, original["owner_id"]) and held[5] == original["delivery_id"]
        expires = datetime.fromisoformat(held[4])
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        eventually(lambda: datetime.now(UTC) >= expires, 20)
    history_pages.unlink(missing_ok=True)
    reads = history_pages.with_suffix(".reads")
    reads.unlink(missing_ok=True)
    proof_gate = history_pages.with_suffix(".gate")
    if not baseline:
        proof_gate.write_text(session, encoding="utf-8")
    target_payload, sibling_payload = "OUTSIDE_TARGET_界", "HEALTHY_SIBLING_界"
    target = reply(session, target_payload)
    assert (status(target)["state"], status(target)["attempts"]) == ("pending", 0)
    fault["terminal_open"] = True
    boundary = len(ops)
    eventually(lambda: any(row.get("id") == "pallium-v2" and row.get("state", {}).get("status") == "active"
                           for row in api("GET", "/api/plugin?" + location)["data"]))

    def successor_enrollments():
        return [op for op in ops[boundary:] if op["op"] == "enroll" and op["body"]["session_ref"] == session
                and op["owner"] != original["owner_id"]]

    refusal = eventually(lambda: next((op for op in successor_enrollments()
                                      if op["held_input"] == native_id), None), 65)
    assert refusal["status"] == 409 and json.loads(refusal["text"]) == {"detail": "OpenCode wake custody is unresolved"}
    if baseline:
        eventually(lambda: any(op["op"] == "enroll" and op["status"] == 200
                               and op["body"]["session_ref"] == sibling and op["owner"] == refusal["owner"]
                               for op in ops[boundary:]))
        control = reply(sibling, sibling_payload)
        assert_reply(control, sibling_payload, lambda: api("GET", f"/api/session/{sibling}/message?order=asc&limit=200")["data"])
        assert (status(target)["state"], status(target)["attempts"]) == ("pending", 0)
        assert all(op["status"] == 409 and not op["body"].get("terminal_message_id")
                   for op in successor_enrollments())
        assert not reads.exists()
        assert custody() == held
        # The test's public old-message readback is checked before entering this helper.
        assert [row["delivery_id"] for row in acks].count(original["delivery_id"]) == 1
        assert len([row for row in history() if row["id"] == native_id]) == 1
        assert sum(target_payload in request for request in provider_payloads) == 0
        return
    try:
        eventually(proof_gate.with_suffix(".held").is_file)
        eventually(lambda: [op for op in ops[boundary:] if op["op"] == "enroll" and op["status"] == 200
                            and op["body"]["session_ref"] == sibling and op["owner"] == refusal["owner"]])
        control = reply(sibling, sibling_payload)
        assert_reply(control, sibling_payload, lambda: api("GET", f"/api/session/{sibling}/message?order=asc&limit=200")["data"])
        assert not reads.exists()  # Target proof is still stopped at its initial context read.
        assert not any(op["op"] == "poll" and op["owner"] == refusal["owner"]
                       and op["body"]["session_ref"] == session for op in ops[boundary:])
        assert (status(target)["state"], status(target)["attempts"]) == ("pending", 0)
        if outside_shape:
            assert custody() == held
    finally:
        proof_gate.unlink(missing_ok=True)
    assert_reply(target, target_payload, history)
    proof, = [op for op in successor_enrollments() if op["status"] == 200 and op["body"].get("terminal_message_id")]
    assert proof["held_input"] is None
    assert proof["body"]["terminal_message_id"] == selected_idle["id"] != first_idle["id"]
    assert all(proof["body"][key] == original[key] for key in (
        "endpoint_id", "scope_generation", "native_input_id", "generation", "delivery_id"))
    page = "/message?limit=200&order=desc"
    exact = f"/message/{native_id}"
    assert reads.read_text(encoding="utf-8").splitlines() == [page, exact, page, exact, page]
    assert [row["delivery_id"] for row in acks].count(original["delivery_id"]) == 1
    old, fresh = [row for row in history() if row["type"] == "user"
                  and (not outside_shape or row.get("metadata", {}).get("pallium_relay_wake") is True)]
    assert old["id"] == native_id
    assert fresh["metadata"]["delivery_id"] == status(target)["delivery_id"]


def _scenario(client, tmp_path, legacy, control=False, reload=False, probe=False, anchor=False,
              in_page=False, baseline=False, reload_case=None, outside_shape=None, busy_pickup=None):
    outside_page = reload_case == "outside-page"
    defer_probe = busy_pickup is not None
    late_busy = legacy or control or reload
    for name in ("config", "data", "cache", "state", "home", "temp", "workspace", "plugin"):
        (tmp_path / name).mkdir()
    workspace = tmp_path / "workspace"
    (workspace / "fixture.txt").write_text("hello fixture\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    subprocess.run(["git", "-C", str(workspace), "remote", "add", "origin", "https://example.test/team/relay.git"], check=True)
    scope = {"container_ref": "git:example.test/team/relay"}
    ops = []
    timeline = []  # (monotonic, wall, label)
    prov = {"hold": threading.Event(), "held": threading.Event(), "requests": []}
    provider_payloads = []
    seen = {"inbox": set(), "msg": {}, "acked": False, "leaks": [], "polls": 0}
    fault = {"n": 0, "first": None, "second": None, "ack_by": None}
    old_writer_lock = threading.Lock()
    drained_owner = None
    late_writes = []

    def drain_old_writers(owner):
        nonlocal drained_owner
        with old_writer_lock:
            drained_owner = owner
    issues = []  # every issue op as the app saw it: marker present, app answer
    issue_requests = []
    acks = []  # successful ordinary ACK responses
    history_pages = tmp_path / "in-page-evidence.jsonl"
    hide_observed = tmp_path / "in-page-context-hidden"
    if in_page or defer_probe:
        store = client.app.state.pallium_service._storage
        assert Path(store._engine.url.database).resolve() == (tmp_path / "test.db").resolve()
        assert Path(store._relay_engine.url.database).resolve() == (tmp_path / "test-relay.db").resolve()

    def note(label):
        timeline.append((time.monotonic(), time.time(), label))

    class RelayHTTP(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _relay(self, method):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0))) if method == "POST" else None
            body = json.loads(raw) if raw and self.path.startswith("/relay/opencode/wake") else {}
            if defer_probe and body.get("operation") == "issue":
                issue_requests.append((body["generation"], body["native_input_id"], body["delivery_id"]))
            if reload_case == "admission-lost" and body.get("operation") == "admitted" and not fault.get("terminal_open"):
                ops.append({"op": "admitted", "status": 503, "owner": body["owner_id"], "body": body})
                data = b'{"detail":{"code":"relay_busy","retryable":true}}'
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if anchor and body.get("operation") == "terminal" and not fault.get("terminal_open"):
                ops.append({"op": "terminal-refused", "status": 503, "owner": body.get("owner_id"), "at": time.monotonic()})
                data = json.dumps({"detail": {"code": "relay_busy", "retryable": True}}).encode()
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            waiting = None
            if self.path == "/relay/opencode/wake/wait":
                waiting = {"op": "wait", "status": None, "owner": body.get("owner_id"), "at": time.monotonic()}
                ops.append(waiting)
            is_issue = legacy and not control and body.get("operation") == "issue"
            if is_issue:
                fault["n"] += 1
                nth = fault["n"]
                if nth == 2:
                    fault["held"] = True  # delay (not alter) the retried request until the delivery is delivered
                    note("issue #2 arrived at proxy: HOLDING until delivery state=delivered")
                    end = time.monotonic() + 60
                    while not seen["acked"] and time.monotonic() < end:
                        time.sleep(.05)
                    note("issue #2 released to app (acked=%s)" % seen["acked"])
            if outside_shape and body.get("operation") not in (None, "context"):
                with old_writer_lock:
                    if drained_owner is not None and body.get("owner_id") == drained_owner:
                        late_writes.append(body["operation"])
                        raise AssertionError("former owner dispatched after the writer barrier")
                    response = client.request(method, self.path, content=raw or None,
                                              headers={"Content-Type": "application/json"})
            else:
                response = client.request(method, self.path, content=raw or None,
                                          headers={"Content-Type": "application/json"})
            if self.path == "/relay/deliveries/ack" and response.is_success:
                acks.append(response.json())
            if body.get("operation") == "issue":
                issues.append({"gen": body.get("generation"), "nid": body.get("native_input_id"), "unsubmitted": body.get("unsubmitted"),
                               "status": response.status_code, "issue": response.json().get("issue") if response.is_success else None})
            if waiting is not None:
                waiting["status"] = response.status_code
            elif body:
                ops.append({"op": body["operation"], "status": response.status_code, "owner": body.get("owner_id"),
                            "issue": response.json().get("issue") if response.is_success else None,
                             "text": response.text if body["operation"] in ("context", "enroll") else None, "at": time.monotonic(),
                             "held_input": response.headers.get("Pallium-OpenCode-Wake-Input"),
                             "body": body if body["operation"] in ("enroll", "terminal", "admitted") or
                             outside_page and body["operation"] == "poll" else None,
                             "wake": response.json().get("wake") if in_page and body["operation"] == "poll"
                             and response.is_success else None})
                note(f"relay op {body['operation']} status={response.status_code}" + (
                    f" issue={ops[-1]['issue']}" if body["operation"] == "issue" else ""))
                if is_issue and nth <= 2:
                    info = {"gen": body.get("generation"), "nid": body.get("native_input_id"), "issue": response.json().get("issue"), "resp": response.text[:60]}
                    fault["first" if nth == 1 else "second"] = info
                    note(f"issue #{nth} request generation={info['gen']} native_input_id={info['nid']} app_response={info['resp']}")
                if is_issue and nth == 1:
                    note("FAULT: returning 503 relay_busy to plugin instead of the app response")
                    data = json.dumps({"detail": {"code": "relay_busy", "retryable": True}}).encode()
                    self.send_response(503)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
            data = response.content
            self.send_response(response.status_code)
            if hint := response.headers.get("Pallium-OpenCode-Wake-Input"):
                self.send_header("Pallium-OpenCode-Wake-Input", hint)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            self._relay("POST")

        def do_GET(self):
            self._relay("GET")

    def sse(chunks):
        return ("".join("data: " + json.dumps(c) + "\n\n" for c in chunks) + "data: [DONE]\n\n").encode()

    def chunk(delta, finish=None, usage=None):
        c = {"id": "l", "object": "chat.completion.chunk", "created": 1, "model": "mock-model",
             "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        if usage:
            c["usage"] = usage
        return c

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if in_page or probe or defer_probe:
                provider_payloads.append(json.dumps(req, ensure_ascii=False))
            msgs = req.get("messages", [])
            last = msgs[-1] if msgs else {}
            users = [m for m in msgs if m.get("role") == "user"]
            utext = json.dumps(users[-1].get("content")) if users else ""
            tools = [t["function"]["name"] for t in req.get("tools", [])]
            kind = ("tool-result" if last.get("role") == "tool"
                    else "wake" if "[Pallium Relay wake" in utext else "ordinary")
            prov["requests"].append(kind)
            note(f"model request #{len(prov['requests'])} kind={kind} tools={tools}")
            usage = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
            if outside_page and "<template>" in json.dumps(req):
                summary = """## Objective
- Continue the fixture.
## Requirements
- (none)
## Decisions
- (none)
## Work State
### Completed
- Initial fixture response.
### Active
- (none)
### Blocked
- (none)
## Next Move
1. Continue the fixture.
## Relevant Files
- (none)
## Important Context
- (none)
"""
                chunks = [chunk({"role": "assistant", "content": summary}), chunk({}, "stop", usage)]
            elif kind == "ordinary" and tools and not outside_page and (not defer_probe or not prov["held"].is_set()):
                prov["held"].set()
                prov["hold"].wait(60)
                name = "read" if "read" in tools else tools[0]
                args = {"filePath": str(workspace / "fixture.txt")} if name == "read" else {}
                chunks = [chunk({"role": "assistant", "tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                 "function": {"name": name, "arguments": json.dumps(args)}}]}),
                          chunk({}, "tool_calls", usage)]
            else:
                chunks = [chunk({"role": "assistant", "content": "ok"}), chunk({}, "stop", usage)]
            data = sse(chunks)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    relay = ThreadingHTTPServer(("localhost", 0), RelayHTTP)
    provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    if in_page or defer_probe:
        assert {relay.server_port, provider.server_port}.isdisjoint({0, 19836})
    for server in (relay, provider):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    plugin_source = Path(os.environ.get("PALLIUM_OPENCODE_NATIVE_PLUGIN_DIR", PLUGINS))
    for name in ("pallium-v2.mjs", "pallium-common.mjs"):
        shutil.copy2(plugin_source / name, tmp_path / "plugin" / name)
    hide = tmp_path / "hide_from_context"
    (tmp_path / "plugin" / "index.js").write_text("export { default } from './pallium-v2.mjs';\n" if not anchor else (
        # Test-only view: production's context no longer showed the old input. Everything else is the stock host.
        "import base from './pallium-v2.mjs';\nimport { appendFileSync, existsSync, readFileSync, writeFileSync } from 'node:fs';\n"
        f"const flag = {json.dumps(str(hide))};\n"
        + (f"const gate = {json.dumps(str(history_pages.with_suffix('.gate')))};\n"
           f"const held = {json.dumps(str(history_pages.with_suffix('.held')))};\n" if outside_page else "")
        + (f"const omittedIdle = {json.dumps(str(history_pages.with_suffix('.omit')))};\n" if outside_shape else "")
        + ((f"const observed = {json.dumps(str(hide_observed))}, pages = {json.dumps(str(history_pages))};\n"
            "const observer = Symbol.for(pages);\n"
            "if (!globalThis.fetch[observer]) {\n"
            "const fetchOriginal = globalThis.fetch;\n"
            "globalThis.fetch = async (input, options) => {\n"
            "  const response = await fetchOriginal(input, options), url = new URL(input?.url ?? input);\n"
            + (f"  if (url.pathname.includes('/message') && url.pathname.startsWith('/api/session/'))\n"
               f"    appendFileSync({json.dumps(str(history_pages.with_suffix('.reads')))}, "
               "url.pathname.slice(url.pathname.indexOf('/message')) + url.search + '\\n');\n" if outside_page else "") +
            "  if (response.ok && url.pathname.endsWith('/message') && url.search === '?limit=200&order=desc')\n"
            "    appendFileSync(pages, JSON.stringify(await response.clone().json()) + '\\n');\n"
            "  return response;\n"
            "};\n"
            "globalThis.fetch[observer] = true;\n"
            "}\n") if in_page else "const observed = null;\n")
        +
        "const view = (session) => new Proxy(session, { get(target, key) {\n"
        "  const value = target[key];\n"
        "  if (key !== 'context') return typeof value === 'function' ? value.bind(target) : value;\n"
        "  return async (...args) => {\n"
        + ("    if (existsSync(gate) && !existsSync(held) && args[0]?.sessionID === readFileSync(gate, 'utf8')) {\n"
           "      writeFileSync(held, '');\n"
           "      const deadline = performance.now() + 16000;\n"
           "      while (existsSync(gate) && performance.now() < deadline) await new Promise(r => setTimeout(r, 20));\n"
           "      if (existsSync(gate)) throw new Error('target proof gate timed out');\n"
           "    }\n" if outside_page else "") +
        "    const result = await value.apply(target, args);\n"
          + ("    const hideFile = existsSync(omittedIdle) ? omittedIdle : flag;\n" if outside_shape
            else "    const hideFile = flag;\n") +
         "    if (!existsSync(hideFile)) return result;\n"
         "    const hidden = readFileSync(hideFile, 'utf8'), list = Array.isArray(result?.data) ? result.data : result;\n"
        "    const kept = list.filter((m) => m?.id !== hidden);\n"
        "    if (observed && kept.length !== list.length) writeFileSync(observed, hidden);\n"
        "    return Array.isArray(result?.data) ? { ...result, data: kept } : kept;\n"
        "  };\n} });\n"
        "export default { ...base, setup: (ctx) => base.setup(new Proxy(ctx, { get(target, key) {\n"
        "  const value = target[key];\n"
        "  return key === 'session' ? view(value) : typeof value === 'function' ? value.bind(target) : value;\n"
        "} })) };\n"), encoding="utf-8")
    (tmp_path / "plugin" / "package.json").write_text('{"type":"module","main":"index.js"}', encoding="utf-8")
    (tmp_path / "config" / "opencode.json").write_text(json.dumps({
        "model": "mock/mock-model", "update": "disable", "share": "disabled", "snapshots": False,
        "plugins": [str(tmp_path / "plugin")],
        "providers": {"mock": {"package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": f"http://127.0.0.1:{provider.server_port}/v1", "apiKey": "local-only"},
            "models": {"mock-model": {"limit": {"context": 32000, "output": 2000}}}}},
    }), encoding="utf-8")
    native_wait = tmp_path / "native-wait-entered"
    if defer_probe or late_busy:
        (tmp_path / "plugin" / "index.js").write_text(
            "import base from './pallium-v2.mjs';\n"
            "import { existsSync, writeFileSync } from 'node:fs';\n"
            "export default { ...base, setup(ctx) {\n"
            "  const session = new Proxy(ctx.session, { get(target, key) {\n"
            "    const method = target[key];\n"
            "    if (key === 'wait') return (...args) => {\n"
            + (f"      writeFileSync({json.dumps(str(native_wait))}, '');\n"
               "      return method.apply(target, args);\n" if defer_probe else
               f"      const entered = {json.dumps(str(native_wait))};\n"
               "      if (!existsSync(entered)) {\n"
               "        writeFileSync(entered, '');\n"
               "        return Promise.resolve();\n"
               "      }\n"
               "      return method.apply(target, args);\n") +
            "    };\n"
            "    return typeof method === 'function' ? method.bind(target) : method;\n"
            "  }});\n"
            "  return base.setup(new Proxy(ctx, { get(target, key) {\n"
            "    if (key === 'session') return session;\n"
            "    const value = target[key];\n"
            "    return typeof value === 'function' ? value.bind(target) : value;\n"
            "  }}));\n"
            "}};\n", encoding="utf-8")
    dbpath = tmp_path / "data" / "native.db"
    env = {k: v for k, v in os.environ.items() if not (k.startswith(("PALLIUM_", "OPENCODE_")) or k.endswith("API_KEY"))}
    env.update({"PALLIUM_PORT": str(relay.server_port), "PALLIUM_HOOK_ACTOR_REF": "native-actor",
        "OPENCODE_CONFIG_DIR": str(tmp_path / "config"), "OPENCODE_CONFIG_PROJECT_DISABLE": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1", "OPENCODE_TEST_HOME": str(tmp_path / "home"),
        "OPENCODE_DB": str(dbpath),
        "HOME": str(tmp_path / "home"), "USERPROFILE": str(tmp_path / "home"),
        "TEMP": str(tmp_path / "temp"), "TMP": str(tmp_path / "temp"),
        **{"XDG_" + k + "_HOME": str(tmp_path / v) for k, v in (
            ("CONFIG", "config"), ("DATA", "data"), ("CACHE", "cache"), ("STATE", "state"))}})
    if outside_page or defer_probe:
        for key in ("PALLIUM_HOME", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA"):
            env[key] = str(tmp_path / "home" / key)
            Path(env[key]).mkdir()
    logs = []
    host = subprocess.Popen([BINARY, "serve", "--service", "--hostname", "127.0.0.1", "--port", "0"],
        cwd=workspace, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    threading.Thread(target=lambda: logs.extend(host.stdout), daemon=True).start()

    def eventually(check, seconds=40):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            result = check()
            if result:
                return result
            time.sleep(.2)
        pytest.fail("timed out; ops=" + json.dumps(ops[-12:], default=str) + " logs=" + str(logs[-10:]))

    stop = threading.Event()
    try:
        def managed():
            assert host.poll() is None, logs[-15:]
            try:
                service = json.loads((tmp_path / "state" / "opencode" / "service.json").read_text(encoding="utf-8"))
                return service if service["pid"] == host.pid else None
            except (FileNotFoundError, ValueError, KeyError):
                return None

        service = eventually(managed, 60)
        if in_page or defer_probe:
            address = urlsplit(service["url"])
            assert address.scheme == "http" and address.netloc == f"127.0.0.1:{address.port}"
            assert address.port not in (None, 0, 19836, relay.server_port, provider.server_port)
        url = service["url"].rstrip("/")
        auth = base64.b64encode(("opencode:" + service["password"]).encode()).decode()

        def api(method, path, body=None):
            request = Request(url + path, method=method, data=None if body is None else json.dumps(body).encode(),
                              headers={"Authorization": "Basic " + auth, "Content-Type": "application/json"})
            with urlopen(request, timeout=90) as response:
                raw = response.read()
                return json.loads(raw) if raw else None

        if in_page or defer_probe:
            info = api("GET", "/api/info")
            assert (info["pid"], info["version"]) == (host.pid, service["version"])
            expected_version = "2.6.6" if outside_shape or defer_probe else "2.5.1"
            if info["version"] != expected_version:
                pytest.skip(f"requires stock OpenCode {expected_version}, got {info['version']}")
        directory = str(workspace).replace("\\", "/")
        eventually(lambda: any(row.get("id") == "pallium-v2" and row.get("state", {}).get("status") == "active"
                               for row in api("GET", "/api/plugin?" + urlencode({"location[directory]": directory}))["data"]))
        session = api("POST", "/api/session", {"location": {"directory": directory}})["data"]["id"]
        assert client.post("/relay/turn", json={"runtime": "opencode", "session_ref": session, **scope}).is_success
        assert client.post("/relay/turn", json={"runtime": "codex", "session_ref": "sender", **scope}).is_success
        if outside_page:
            sibling = api("POST", "/api/session", {"location": {"directory": directory}})["data"]["id"]
            assert client.post("/relay/turn", json={"runtime": "opencode", "session_ref": sibling, **scope}).is_success

        def waiter_held():
            enrolled = [o["owner"] for o in ops if o["op"] == "enroll" and o["status"] == 200]
            return bool(enrolled) and any(
                o["op"] == "wait" and o["owner"] == enrolled[-1]
                and (o["status"] == 200 or o["status"] is None and time.monotonic() - o["at"] > 1) for o in ops)

        eventually(waiter_held)

        if anchor:
            prov["hold"].set()  # Ordinary turns run straight through.

            def history():
                out, page = [], api("GET", f"/api/session/{session}/message?limit=200&order=asc")
                while True:
                    out += page["data"]
                    nxt = page["cursor"].get("next")
                    if not nxt or not page["data"]:
                        return out
                    page = api("GET", f"/api/session/{session}/message?" + urlencode({"limit": 200, "cursor": nxt}))

            def idle_now():
                inbox = api("GET", f"/api/session/{session}/inbox")
                items = inbox.get("data", []) if isinstance(inbox, dict) else inbox
                last = api("GET", f"/api/session/{session}/message?limit=1&order=desc")["data"]
                return not items and last and last[0]["type"] == "idle"

            def wake_inputs():
                return [m for m in history() if m["type"] == "user" and (m.get("metadata") or {}).get("pallium_relay_wake")]

            def first_idle_after(native_id):
                rows = history()
                at = next(i for i, m in enumerate(rows) if m["id"] == native_id)
                nxt = next(m for m in rows[at + 1:] if m["type"] in ("user", "idle"))
                assert nxt["type"] == "idle", f"user input between {native_id} and its idle"
                return nxt

            first = client.post("/relay/messages", json={"sender_runtime": "codex", "sender_session_ref": "sender",
                "recipient": "opencode:" + session, "payload": "OLD_ANCHOR_PAYLOAD", **scope})
            assert first.status_code == 200, first.text
            eventually(lambda: any(o["op"] == "terminal-refused" for o in ops), 60)
            nid = issues[0]["nid"]
            eventually(idle_now, 30)
            if in_page:
                original = next(o["body"] for o in ops if o["op"] == "admitted")
                normalized = first.json()["deliveries"][0]
                first_idle = first_idle_after(nid)
                assert first_idle["outcome"] == "succeeded"
                page_path = f"/api/session/{session}/message?limit=200&order=desc"
                anchor_input, = [row for row in api("GET", page_path)["data"] if row["id"] == nid]
                assert anchor_input["metadata"] == {"pallium_relay_wake": True, "generation": original["generation"],
                                                     "delivery_id": normalized["delivery_id"]}
                if outside_page:
                    if outside_shape:
                        status, = client.get("/relay/messages/" + first.json()["message_id"],
                                             params=scope).json()["deliveries"]
                        assert (status["state"], status["attempts"]) == ("delivered", 1)
                    _outside_page_reply(api, client, scope, session, sibling, directory, nid, first_idle, original,
                                        ops, acks, fault, provider_payloads, history, history_pages, eventually,
                                        outside_shape=outside_shape, baseline=baseline, drain_old_writers=drain_old_writers)
                    assert not late_writes
                    if outside_shape:
                        old_delivery, = client.get("/relay/messages/" + first.json()["message_id"],
                                                   params=scope).json()["deliveries"]
                        assert (old_delivery["state"], old_delivery["attempts"]) == ("delivered", 1)
                    return
                hide.write_text(nid, encoding="utf-8")
                eventually(hide_observed.is_file, 20)
                second = client.post("/relay/messages", json={"sender_runtime": "codex", "sender_session_ref": "sender",
                    "recipient": "opencode:" + session, "payload": "IN_PAGE_SUCCESSOR_界", **scope})
                assert second.status_code == 200, second.text
                message_id = second.json()["message_id"]

                def next_status():
                    delivery, = client.get("/relay/messages/" + message_id, params=scope).json()["deliveries"]
                    return delivery

                assert (next_status()["state"], next_status()["attempts"]) == ("pending", 0)
                boundary = len(ops)
                old_provider_requests = len(provider_payloads)
                if reload_case:
                    assert issues[0]["issue"] == "granted"
                    with sqlite3.connect((tmp_path / "test-relay.db").as_uri() + "?mode=ro", uri=True) as db:
                        custody = db.execute(
                            "SELECT issued, admitted, terminal, owner_id FROM relay_opencode_wakes WHERE endpoint_id=?",
                            (original["endpoint_id"],),
                        ).fetchone()
                    assert custody == (1, int(reload_case != "admission-lost"), 0, original["owner_id"])
                    api("DELETE", "/api/debug/location?" + urlencode({"location[directory]": directory}))
                    if history_pages.exists():
                        history_pages.unlink()  # Separate old-owner reads from the replacement proof.
                    fault["terminal_open"] = True
                    eventually(lambda: any(row.get("id") == "pallium-v2" and row.get("state", {}).get("status") == "active"
                        for row in api("GET", "/api/plugin?" + urlencode({"location[directory]": directory}))["data"]))
                    refusal = eventually(lambda: next((o for o in ops[boundary:] if o["op"] == "enroll"
                        and o["status"] == 409 and o.get("text")
                         and json.loads(o["text"]) == {"detail": "OpenCode wake custody is unresolved"}), None), 65)
                    assert refusal["owner"] != original["owner_id"]
                    assert refusal["held_input"] == (None if reload_case == "admission-lost" else nid)
                    if reload_case == "baseline":
                        assert (next_status()["state"], next_status()["attempts"]) == ("pending", 0)
                        assert not any(o.get("body") and o["body"].get("terminal_message_id")
                                       for o in ops[boundary:] if o["op"] == "enroll")
                        assert not any(o["op"] == "terminal" and o["status"] == 200 for o in ops[boundary:])
                        assert [m["id"] for m in wake_inputs()] == [nid]
                        assert len(provider_payloads) == old_provider_requests
                        return
                fault["terminal_open"] = True
                if baseline:
                    def held():
                        return [o["wake"] for o in ops[boundary:] if o.get("wake")]

                    eventually(lambda: len(held()) >= 3, 18)
                    assert all(w["native_input_id"] == nid and w["admitted"] is True and w["terminal"] is False
                               for w in held())
                    assert not any(o["op"] == "terminal" for o in ops)
                    assert (next_status()["state"], next_status()["attempts"]) == ("pending", 0)
                    assert not history_pages.exists()
                    assert [m["id"] for m in wake_inputs()] == [nid]
                    return

                eventually(lambda: next_status()["state"] == "delivered", 60)
                eventually(lambda: len(wake_inputs()) == 2 and idle_now(), 60)
                if reload_case:
                    terminal, = [o for o in ops[boundary:] if o["op"] == "enroll" and o["status"] == 200
                                 and o["body"].get("terminal_message_id")]
                    assert terminal["owner"] == refusal["owner"]
                else:
                    terminal = next(o for o in ops if o["op"] == "terminal" and o["status"] == 200)
                    assert terminal["owner"] == original["owner_id"]
                assert terminal["body"]["terminal_message_id"] == first_idle["id"]
                assert all(terminal["body"][key] == original[key] for key in (
                    "endpoint_id", "scope_generation", "native_input_id", "generation", "delivery_id"))
                pages = [json.loads(line)["data"][::-1] for line in history_pages.read_text(encoding="utf-8").splitlines()]
                pairs = []
                for page in pages:
                    ids = [row["id"] for row in page]
                    if nid in ids and first_idle["id"] in ids:
                        pairs.append(page[ids.index(nid):ids.index(first_idle["id"]) + 1])
                assert len(pairs) >= 2 and pairs[-1] == pairs[-2]
                old_input, successor_input = wake_inputs()
                assert old_input["id"] == nid
                assert successor_input["metadata"]["delivery_id"] == next_status()["delivery_id"]
                assert first_idle_after(successor_input["id"])["outcome"] == "succeeded"
                assert [m["id"] for m in history() if m["type"] == "user"] == [nid, successor_input["id"]]
                assert next_status()["attempts"] == 1
                assert [receipt["delivery_id"] for receipt in acks] == [
                    normalized["delivery_id"], next_status()["delivery_id"]]
                actual = provider_payloads[old_provider_requests:]
                assert sum("IN_PAGE_SUCCESSOR_界" in payload for payload in actual) == 1
                # The prior payload may still be in conversational history. It must not have
                # caused another request before the new wake or another native input.
                assert actual and "IN_PAGE_SUCCESSOR_界" in actual[0]
                return
            turns = 0
            while True:  # Age the admitted input past the latest full page with ordinary turns.
                newest = api("GET", f"/api/session/{session}/message?limit=200&order=desc")["data"]
                if len(newest) == 200 and nid not in [m["id"] for m in newest]:
                    break
                assert turns < 150, "could not age the anchor"
                api("POST", f"/api/session/{session}/prompt", {"text": f"ordinary {turns}", "delivery": "queue"})
                turns += 1
                eventually(idle_now, 30)
            first_status = client.get("/relay/messages/" + first.json()["message_id"], params=scope).json()["deliveries"][0]
            assert (first_status["state"], first_status["attempts"]) == ("delivered", 1), first_status
            # Production precondition: a pre-column row (issued NULL) held by an instance that never saw the wake.
            # Test database only; the old instance keeps its own fresh witness, so it is replaced by a reload.
            con = sqlite3.connect(str(tmp_path / "test-relay.db"), timeout=10)
            try:
                rows = con.execute("select endpoint_id, generation, delivery_id, admitted, terminal, issued from relay_opencode_wakes").fetchall()
                changed = con.execute("update relay_opencode_wakes set issued = null where generation = ? and delivery_id = ? "
                                      "and admitted = 1 and terminal = 0", (issues[0]["gen"], first_status["delivery_id"])).rowcount
                assert changed == 1, (rows, issues[0]["gen"], first_status["delivery_id"], sorted(x.name for x in tmp_path.glob("*.db*")))
                con.commit()
            finally:
                con.close()
            hide.write_text(nid, encoding="utf-8")
            first_owner = next(o["owner"] for o in reversed(ops) if o["op"] == "admitted")
            api("DELETE", "/api/debug/location?" + urlencode({"location[directory]": directory}))
            eventually(lambda: any(row.get("id") == "pallium-v2" and row.get("state", {}).get("status") == "active"
                for row in api("GET", "/api/plugin?" + urlencode({"location[directory]": directory}))["data"]))
            successor = eventually(lambda: next((o["owner"] for o in ops if o["op"] == "enroll" and o["status"] == 200
                                                 and o["owner"] != first_owner), None), 60)
            fault["terminal_open"] = True
            opened = time.monotonic()
            settled = eventually(lambda: [o for o in ops if o["op"] == "terminal" and o["status"] == 200], 60)
            assert settled[0]["owner"] == successor, (settled[0]["owner"], successor)
            rows = history()
            ids = [m["id"] for m in rows]
            proof = settled[0]["body"]
            assert (proof["native_input_id"], proof["generation"], proof["delivery_id"]) == (
                nid, issues[0]["gen"], first_status["delivery_id"]), proof
            terminal_row = rows[ids.index(proof["terminal_message_id"])]
            assert terminal_row["type"] == "idle" and ids.index(terminal_row["id"]) > ids.index(nid), terminal_row
            print(f"anchor aged by {turns} ordinary turns ({len(rows)} messages); settled "
                  f"{int((time.monotonic() - opened) * 1000)} ms after the refusal was lifted, with a later idle "
                  f"{len(rows) - 1 - ids.index(terminal_row['id'])} messages from the newest")
            second = client.post("/relay/messages", json={"sender_runtime": "codex", "sender_session_ref": "sender",
                "recipient": "opencode:" + session, "payload": "NEXT_WAKE_PAYLOAD", **scope})
            assert second.status_code == 200, second.text
            eventually(lambda: len(wake_inputs()) == 2 and idle_now(), 60)
            status = client.get("/relay/messages/" + second.json()["message_id"], params=scope).json()["deliveries"][0]
            new_input = wake_inputs()[-1]
            assert (status["state"], status["attempts"]) == ("delivered", 1), status
            assert new_input["metadata"]["delivery_id"] == status["delivery_id"], new_input
            assert first_idle_after(new_input["id"])["outcome"] == "succeeded"
            print("next delivery: one wake input, ACKed once, first idle succeeded")
            return

        def start_held_turn():
            threading.Thread(target=lambda: api("POST", f"/api/session/{session}/prompt",
                             {"text": "Please read fixture.txt", "delivery": "queue"}), daemon=True).start()
            assert prov["held"].wait(30), "the ordinary turn never reached the model; logs=" + str(logs[-10:])

        if late_busy:
            # The first fixture wait returns this earlier idle observation
            # after ordinary work has started, forcing the potential race.
            api("POST", f"/api/experimental/session/{session}/wait")
        start_held_turn()

        if defer_probe:
            route = f"/api/session/{session}"

            def send(payload):
                response = client.post("/relay/messages", json={
                    "sender_runtime": "codex", "sender_session_ref": "sender",
                    "recipient": f"opencode:{session}", "payload": payload, **scope,
                })
                assert response.is_success, response.text
                return response.json()["message_id"]

            def status(message_id):
                delivery, = client.get(f"/relay/messages/{message_id}", params=scope).json()["deliveries"]
                return delivery

            def rows():
                return api("GET", route + "/message?order=asc&limit=50")["data"]

            def markers(delivery_id):
                return [row for row in rows() if row.get("metadata", {}).get("delivery_id") == delivery_id]

            def delivered_wake(message_id, payload):
                delivery = status(message_id)
                matched = markers(delivery["delivery_id"])
                if not matched or delivery["state"] != "delivered":
                    return
                marker, = matched
                history = rows()
                boundary = next((row for row in history[history.index(marker) + 1:]
                                 if row["type"] in ("user", "idle")), None)
                if boundary is None:
                    return
                assert marker["metadata"]["pallium_relay_wake"] is True
                assert (boundary["type"], boundary["outcome"]) == ("idle", "succeeded")
                assert delivery["attempts"] == 1
                assert sum(ack["delivery_id"] == delivery["delivery_id"] for ack in acks) == 1
                assert sum(payload in request for request in provider_payloads) == 1
                return True

            first_payload = "ORIGINAL_DEFERRED_界"
            first = send(first_payload)
            delivery_id = status(first)["delivery_id"]
            eventually(lambda: native_wait.is_file() or issue_requests)
            assert not issue_requests, "an issue reached the writer while the ordinary turn was held"
            assert api("GET", route + "/inbox")["data"] == []
            assert (status(first)["state"], status(first)["attempts"]) == ("pending", 0)
            if busy_pickup:
                # Exact competing ordinary Relay pickup; no native turn or resubmission.
                ordinary = client.post("/relay/turn", json={
                    "runtime": "opencode", "session_ref": session, **scope,
                })
                assert ordinary.is_success, ordinary.text
                claim, = ordinary.json()["deliveries"]
                assert claim["delivery_id"] == delivery_id
                receipt = client.post("/relay/deliveries/ack", json={
                    "delivery_id": delivery_id, "claim_token": claim["claim_token"], **scope,
                })
                assert receipt.is_success and receipt.json()["state"] == "delivered"

            prov["hold"].set()
            if busy_pickup:
                eventually(lambda: any(issue["issue"] == "skipped" for issue in issues))
                [(generation, native_input, seen_delivery)] = issue_requests
                [skipped] = issues
                assert (skipped["gen"], skipped["nid"], skipped["issue"]) == (generation, native_input, "skipped")
                assert seen_delivery == delivery_id
                assert not markers(delivery_id)
                assert (status(first)["state"], status(first)["attempts"]) == ("delivered", 1)
                assert not any(first_payload in request for request in provider_payloads)
            else:
                eventually(lambda: delivered_wake(first, first_payload))

            next_payload = "NEXT_UNATTENDED_界"
            second = send(next_payload)
            eventually(lambda: delivered_wake(second, next_payload))
            if busy_pickup:
                assert not markers(delivery_id)
            assert all(row["outcome"] == "succeeded" for row in rows() if row["type"] == "idle")
            return

        sent_box = {}

        def monitor():
            while not stop.is_set():
                try:
                    con = sqlite3.connect("file:" + str(dbpath).replace("\\", "/") + "?mode=ro", uri=True, timeout=1)
                    con.row_factory = sqlite3.Row
                    try:
                        if fault["first"] and not seen["acked"]:
                            seen["polls"] += 1
                        for r in con.execute("select * from session_inbox"):
                            r = dict(r)
                            key = json.dumps(r, default=str, sort_keys=True)
                            nid = (fault["first"] or {}).get("nid")
                            if nid and nid in key and not seen["acked"] and key not in seen["inbox"]:
                                seen["leaks"].append("inbox " + key[:200])
                            if key not in seen["inbox"]:
                                seen["inbox"].add(key)
                                note(("[native_input_id match] " if nid and nid in key else "") + "session_inbox " + json.dumps({k: r.get(k) for k in (
                                    "type", "delivery", "time_created", "enqueued_seq") if k in r}, default=str))
                        for r in con.execute("select * from session_message"):
                            r = dict(r)
                            nid = (fault["first"] or {}).get("nid")
                            if nid and r["id"] == nid and not seen["acked"]:
                                seen["leaks"].append("session_message " + r["id"])
                            if r["id"] not in seen["msg"]:
                                data = str(r.get("data"))
                                seen["msg"][r["id"]] = r
                                extra = ""
                                if r.get("type") == "idle":
                                    extra = " data=" + data[:600]
                                elif "wake" in data.lower():
                                    extra = " (wake)"
                                note(f"session_message id={r['id']} type={r.get('type')} time_created={r.get('time_created')}{extra}")
                    finally:
                        con.close()
                except Exception as exc:  # table may not exist yet / locked
                    if not seen.get("err"):
                        seen["err"] = True
                        note("sqlite poll error (first only): " + repr(exc))
                if sent_box and not seen["acked"]:
                    try:
                        d = client.get("/relay/messages/" + sent_box["message_id"], params=scope).json()["deliveries"][0]
                        if d["state"] == "delivered":
                            seen["acked"] = True
                            note(f"relay delivery state=delivered (ACK); model requests so far={prov['requests']}")
                    except Exception:
                        pass
                time.sleep(.1)

        threading.Thread(target=monitor, daemon=True).start()
        time.sleep(.5)
        t0 = time.monotonic()
        if probe:
            nid = "msg_pallium_" + "0" * 32 + "_1"
            body = {"id": nid, "text": "SAME_ID_PROBE", "delivery": "queue", "metadata": {"probe": True}}
            def submit(label):
                result = api("POST", f"/api/session/{session}/prompt", body)
                assert result["data"]["id"] == nid
                note(f"{label}: {json.dumps(result, default=str)[:160]}")
            submit("same-ID prompt #1 (queued)")
            time.sleep(1)
            submit("same-ID prompt #2 (still queued)")
            time.sleep(1)
            note("RELEASE model hold")
            prov["hold"].set()
            eventually(lambda: nid in seen["msg"] and [m for m in seen["msg"].values() if m.get("type") == "idle"
                                                       and m["time_created"] >= seen["msg"][nid]["time_created"]], 30)
            time.sleep(1)
            before = len(provider_payloads)
            submit("same-ID prompt #3 (after its first idle)")
            time.sleep(6)
            stop.set()
            for mono, wall, label in sorted(timeline):
                print(f"{(mono - t0) * 1000:9.0f} ms  {label}")
            inbox = [k for k in seen["inbox"] if nid in k]
            assert len(inbox) == 1 and nid in seen["msg"]
            assert len(provider_payloads) == before
            print("PROBE inbox rows with id:", len(inbox), "message rows with id:", int(nid in seen["msg"]),
                  "model requests:", prov["requests"],
                  "idles:", [str(m.get("data"))[:90] for m in seen["msg"].values() if m.get("type") == "idle"])
            return
        note("SEND relay message")
        response = client.post("/relay/messages", json={"sender_runtime": "codex", "sender_session_ref": "sender",
            "recipient": "opencode:" + session, "payload": "QUEUED_WAKE_PAYLOAD", **scope})
        assert response.status_code == 200, response.text
        sent_box.update(response.json())
        if legacy:
            # Keep the busy turn held until the plugin's retried (2nd) issue is parked in the proxy, so the
            # whole hold window stays inside the plugin's 6 s request timeout.
            end = time.monotonic() + 20
            while time.monotonic() < end and not fault.get("held"):
                time.sleep(.05)
            note("non-forwarding check before release: leaks=%s polls=%d" % (seen["leaks"], seen["polls"]))
        else:
            # Control: wait for a retried issue as well (the plugin retries on later polls) before releasing.
            deadline = time.monotonic() + (15 if not control else 12)
            while time.monotonic() < deadline and len(issues) < (2 if control else 1):
                time.sleep(.1)
            if reload:
                assert issues and issues[0]["issue"] == "granted", issues
                first_owner = next(o["owner"] for o in reversed(ops) if o["op"] == "issue")
                note("RELOAD: DELETE /api/debug/location")
                try:
                    api("DELETE", "/api/debug/location?" + urlencode({"location[directory]": directory}))
                except Exception as exc:
                    note("location delete error " + repr(exc))
                # A connected client re-creates the location at once (incident: 1.6 s); here, ask for it.
                eventually(lambda: any(row.get("id") == "pallium-v2" and row.get("state", {}).get("status") == "active"
                    for row in api("GET", "/api/plugin?" + urlencode({"location[directory]": directory}))["data"]))
                note("successor plugin active")
                # Incident order: keep the busy turn past the successor's one-shot 30 s retry, so only the
                # drained input's idle (not a startup retry) can settle it.
                reloaded_at = time.monotonic()
                eventually(lambda: time.monotonic() - reloaded_at > 36 and [
                    o for o in ops if o["op"] == "enroll" and o["owner"] != first_owner], 50)
                note("successor refusals during hold: %s" % [(o["status"], (o["text"] or "")[11:60]) for o in ops
                                                             if o["op"] == "enroll" and o["owner"] != first_owner])
        note("RELEASE model hold (issue seen=%s)" % any(o["op"] == "issue" for o in ops))
        release_at = time.monotonic()
        prov["hold"].set()
        if legacy:
            end = time.monotonic() + 1.5
            while time.monotonic() < end and not seen["acked"]:
                time.sleep(.05)
            if not seen["acked"]:
                note("busy turn did not ACK; sending NEW ordinary user prompt")
                try:
                    api("POST", f"/api/session/{session}/prompt", {"text": "second ordinary prompt", "delivery": "queue"})
                except Exception as exc:
                    note("second prompt error " + repr(exc))
                fault["ack_by"] = "second ordinary prompt"
            else:
                fault["ack_by"] = "busy turn"

        def after_wake(idles):
            wake_row = seen["msg"].get((fault["first"] or {}).get("nid"))
            return [m for m in idles if wake_row and m["time_created"] >= wake_row["time_created"]]

        def done():
            idles = [m for m in seen["msg"].values() if m.get("type") == "idle"]
            wake = [m for m in seen["msg"].values() if "wake" in str(m.get("data")).lower() and m.get("type") == "user"]
            if legacy:
                return bool(fault["second"]) and seen["acked"]
            return bool(wake) and len(idles) >= 2 and seen["acked"]
        end = time.monotonic() + 60
        while time.monotonic() < end and not done():
            time.sleep(.2)
        time.sleep(4)  # settle: a leaked wake or a failed idle would show up here
        print("\n=== TIMELINE (ms from send; model requests: %s) ===" % prov["requests"])
        for mono, wall, label in sorted(timeline):
            print(f"{(mono - t0) * 1000:9.0f} ms  wall={time.strftime('%H:%M:%S', time.localtime(wall))}.{int(wall * 1000) % 1000:03d}  {label}")
        print("issues:", issues, "acks:", len(acks))
        wake_rows = lambda: [m for m in seen["msg"].values() if "[Pallium Relay wake" in str(m.get("data"))]
        idle_outcomes = lambda: [str(m.get("data")).replace(" ", "") for m in seen["msg"].values() if m.get("type") == "idle"]
        if control:
            assert issues and issues[0]["issue"] == "granted", issues
            nid = issues[0]["nid"]
            assert nid and nid.startswith("msg_pallium_") and nid in seen["msg"], (nid, sorted(seen["msg"]))
            retries = [i for i in issues[1:] if i["gen"] == issues[0]["gen"] and not i["unsubmitted"] and i["issue"] == "legacy"]
            assert retries, "control vacuous: no same-generation unmarked legacy retry observed: %s" % issues
            assert all(i["issue"] != "skipped" for i in issues), issues
            assert all(not i["unsubmitted"] for i in issues[1:]), "a retry after the prompt carried the marker: %s" % issues
            print("control: %d issue request(s); retries marked: 0; skipped answers: 0" % len(issues))
        if legacy:
            f1, f2 = fault["first"] or {}, fault["second"] or {}
            nid = f1.get("nid")
            print("first grant:", f1)
            print("second issue:", f2)
            print("ACK by:", fault["ack_by"], "; pre-ACK leaks:", seen["leaks"], "polls before ack:", seen["polls"])
            assert (f1.get("gen"), nid) == (f2.get("gen"), f2.get("nid")) and nid, (f1, f2)
            assert f2["issue"] == "skipped", f2
            assert not issues[0]["unsubmitted"] and issues[1]["unsubmitted"] is True, issues  # #1 unmarked, retry #2 marked
            assert not seen["leaks"], seen["leaks"]
            assert not any(nid in k for k in seen["inbox"]), "wake input reached session_inbox"
            assert nid not in seen["msg"] and not wake_rows(), "wake native input exists"
            assert "wake" not in prov["requests"], prov["requests"]
            assert not any('"outcome":"failed"' in d or "no matching delivery" in d for d in idle_outcomes()), idle_outcomes()
            assert len(acks) == 1 and acks[0]["state"] == "delivered" and not acks[0]["already_delivered"], acks
            print("PHASE 1 OK: issue#2=skipped, no wake input/inbox/model request, no failed idle, one ACK")
            # Phase 2: a second Relay message must wake the idle chat exactly once.
            seen["acked2"] = False
            before_idles = set(k for k, m in seen["msg"].items() if m.get("type") == "idle")
            t2 = time.monotonic()
            note("SEND second relay message")
            second = client.post("/relay/messages", json={"sender_runtime": "codex", "sender_session_ref": "sender",
                "recipient": "opencode:" + session, "payload": "SECOND_WAKE_PAYLOAD", **scope})
            assert second.status_code == 200, second.text

            def wake_idle():
                rows = wake_rows()
                if not rows:
                    return None
                at = min(r["time_created"] for r in rows)
                found = [m for k, m in seen["msg"].items() if m.get("type") == "idle" and k not in before_idles
                         and m["time_created"] >= at]
                return found or None

            deadline = time.monotonic() + 45
            while time.monotonic() < deadline and not wake_idle():
                time.sleep(.2)
            time.sleep(3)
            first_idle = sorted(wake_idle() or [], key=lambda m: m["time_created"])
            status = client.get("/relay/messages/" + second.json()["message_id"], params=scope).json()["deliveries"][0]
            print("second wake rows:", len(wake_rows()), "first idle:", str(first_idle[0].get("data")) if first_idle else None,
                  "delivery:", status["state"], "ms after send:", int((time.monotonic() - t2) * 1000))
            assert len(wake_rows()) == 1, "second message must wake exactly once: %s" % wake_rows()
            assert first_idle and '"outcome":"succeeded"' in str(first_idle[0].get("data")).replace(" ", ""), first_idle
            assert status["state"] == "delivered", status
        if reload:
            nid = issues[0]["nid"]
            successor = [o for o in ops if o["op"] in ("enroll", "poll") and o["owner"] != first_owner]
            print("reload: original input present:", nid in seen["msg"], "successor ops:",
                  [(o["op"], o["status"]) for o in successor][:8], "idles:", idle_outcomes())
            assert nid in seen["msg"], "the original queued wake input never drained"
            successor_enrolls = [o for o in ops if o["op"] == "enroll" and o["owner"] != first_owner]
            assert successor_enrolls and all(o["status"] == 409 for o in successor_enrolls if o["at"] < release_at), successor_enrolls
            settled = [o for o in successor_enrolls if o["status"] == 200]
            assert settled and settled[0]["at"] > release_at, "the successor never settled the drained input"
            assert settled[0]["at"] - release_at < 25, "settlement must follow the drained input's idle, not a later turn"

            def first_idle_after(native_id):
                ordered = sorted(seen["msg"].values(), key=lambda m: (m["time_created"], m.get("seq") or 0))
                at = next(i for i, m in enumerate(ordered) if m["id"] == native_id)
                nxt = next(m for m in ordered[at + 1:] if m.get("type") in ("user", "idle"))
                assert nxt.get("type") == "idle", f"user input between {native_id} and its idle"
                return nxt
            original_idle = first_idle_after(nid)
            proof = settled[0]["body"]
            assert {k: proof.get(k) for k in ("generation", "delivery_id", "native_input_id", "terminal_message_id")} == {
                "generation": issues[0]["gen"], "delivery_id": client.get("/relay/messages/" + sent_box["message_id"], params=scope).json()["deliveries"][0]["delivery_id"],
                "native_input_id": nid, "terminal_message_id": original_idle["id"]}, proof
            t2 = time.monotonic()
            note("SEND second relay message")
            second = client.post("/relay/messages", json={"sender_runtime": "codex", "sender_session_ref": "sender",
                "recipient": "opencode:" + session, "payload": "SECOND_WAKE_PAYLOAD", **scope})
            assert second.status_code == 200, second.text
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline and len(wake_rows()) < 2:
                time.sleep(.2)
            time.sleep(3)
            status = client.get("/relay/messages/" + second.json()["message_id"], params=scope).json()["deliveries"][0]
            for mono, wall, label in sorted(timeline):
                if mono >= t2:
                    print(f"{(mono - t0) * 1000:9.0f} ms  {label}")
            print("reload phase 2: wake rows:", len(wake_rows()), "delivery:", status["state"],
                  "successor ops:", [(o["op"], o["status"]) for o in ops if o["owner"] != first_owner][-6:])
            assert len(wake_rows()) == 2, "the second message must wake the idle chat exactly once"
            assert status["state"] == "delivered" and status["attempts"] == 1, status
            second_issue = [i for i in issues if i["gen"] != issues[0]["gen"]]
            assert len({i["nid"] for i in second_issue}) == 1 and second_issue[0]["issue"] == "granted", issues
            second_nid = second_issue[0]["nid"]
            second_row = seen["msg"][second_nid]
            assert status["delivery_id"] in str(second_row.get("data")), "the second wake input carries its own delivery"
            assert '"outcome":"succeeded"' in str(first_idle_after(second_nid).get("data")).replace(" ", "")
        stop.set()
        print("=== END; context ops:",
              [(o["status"], (o["text"] or "")[:200]) for o in ops if o["op"] == "context"])
    finally:
        stop.set()
        prov["hold"].set()
        if host.poll() is None:
            host.kill()
            host.wait(10)
        relay.shutdown()
        provider.shutdown()
