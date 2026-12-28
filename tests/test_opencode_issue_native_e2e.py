"""Stock OpenCode witness for the pre-submit issue gate (isolated; never the installed host).

Set PALLIUM_OPENCODE_STOCK_BINARY to a released OpenCode CLI (2.4.4+, managed `serve --service`).
1. Race: the plugin's `issue` is held at the Relay boundary while an ordinary turn claims and
   ACKs the same delivery. Relay then answers "skipped": no native wake input is ever created.
2. A later unattended delivery wakes the session: one grant, one ACK, a successful first idle.
3. Wake on send: after a quiet interval longer than the 15 s owner lease (no polls, only the
   instance's held wait), a send wakes the session with the exact payload, once.
4. Restart: after the last wake settles, a fresh host on the same data (the old lease may still
   be live, so the first enrollment may be refused and retried once) wakes the exact chat with
   no prompt typed.
An expired wake from before the issue grant has its own journey: newer mail wakes the chat although the
old input still arrives late.
"""

import base64
import json
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from anyio.from_thread import start_blocking_portal
import pytest

BINARY = os.environ.get("PALLIUM_OPENCODE_STOCK_BINARY")
pytestmark = [pytest.mark.slow,
              pytest.mark.skipif(not BINARY, reason="set PALLIUM_OPENCODE_STOCK_BINARY to a released OpenCode CLI")]
PLUGINS = Path(__file__).resolve().parents[1] / "integrations" / "opencode" / ".opencode" / "plugins"


def test_ordinary_ack_before_issue_then_next_delivery_wakes_on_stock_opencode(client, tmp_path):
    _stock_wake_journey(client, tmp_path)


def test_stock_recovers_mixed_enrollment(client, tmp_path):
    # Keep the request-driven sweep alive between waits, as in the actual ASGI service.
    with start_blocking_portal(**client.async_backend) as portal:
        client.portal = portal
        try:
            _stock_wake_journey(client, tmp_path, mixed_enrollment=True)
        finally:
            client.portal = None


@pytest.mark.parametrize("late", ["issue", "context", "model"])
def test_stock_wakes_for_newer_mail_after_an_expired_legacy_wake(client, tmp_path, late):
    """The old input arrives while the newer wake's grant or context is on its way back, or while the model answers it."""
    with start_blocking_portal(**client.async_backend) as portal:
        client.portal = portal
        try:
            _stock_wake_journey(client, tmp_path, late_legacy=late)
        finally:
            client.portal = None


def _stock_wake_journey(client, tmp_path, *, mixed_enrollment=False, late_legacy=None):
    for name in ("config", "data", "cache", "state", "home", "temp", "workspace", "plugin"):
        (tmp_path / name).mkdir()
    workspace = tmp_path / "workspace"
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    subprocess.run(["git", "-C", str(workspace), "remote", "add", "origin", "https://example.test/team/relay.git"], check=True)
    scope = {"container_ref": "git:example.test/team/relay"}
    ops, hold = [], {"issue": None}
    listed = threading.Event()
    allow_repair = threading.Event()
    missed_session = None
    refused = 0
    provider_payloads = []
    legacy = {"seed": bool(late_legacy), "wake": None, "polls": 0, "newer": None}
    arrived_late, release_late = threading.Event(), threading.Event()

    def pause_at(stage):
        if stage == late_legacy and not arrived_late.is_set():
            arrived_late.set()
            assert release_late.wait(30), "the late input was not sent"

    if mixed_enrollment or late_legacy:
        store = client.app.state.pallium_service._storage
        assert Path(store._engine.url.database).resolve() == (tmp_path / "test.db").resolve()
        assert Path(store._relay_engine.url.database).resolve() == (tmp_path / "test-relay.db").resolve()

    class RelayHTTP(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _relay(self, method):
            nonlocal refused
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0))) if method == "POST" else None
            body = json.loads(raw) if raw and self.path.startswith(("/relay/opencode/wake", "/relay/deliveries/ack")) else {}
            waiting = None
            if self.path == "/relay/opencode/wake/wait":  # logged at start: a held wait has no status yet
                waiting = {"op": "wait", "status": None, "owner": body.get("owner_id"), "at": time.monotonic()}
                ops.append(waiting)
            if body.get("operation") == "issue" and hold["issue"] is not None:
                arrived, release = hold["issue"]
                hold["issue"] = None
                arrived.set()
                assert release.wait(30), "issue gate not released"
            if (mixed_enrollment and method == "GET" and self.path.startswith("/relay/sessions?")
                    and (not listed.is_set() or "session_ref=" in self.path)):
                status, data = 200, b"[]"
            elif mixed_enrollment and body.get("operation") == "enroll" and body.get("session_ref") == missed_session and refused < 2:
                refused += 1
                status, data = 503, b'{"detail":{"code":"relay_busy","retryable":true}}'
            else:
                if mixed_enrollment and body.get("operation") == "enroll" and body.get("session_ref") == missed_session:
                    assert allow_repair.wait(20), "the missed enrollment never reached the readback checkpoint"
                response = client.request(method, self.path, content=raw or None, headers={"Content-Type": "application/json"})
                status, data = response.status_code, response.content
            if late_legacy and body.get("operation") == "poll" and status == 200 and (picked := json.loads(data)["wake"]):
                from storage.sqlite_schema import RelayOpenCodeWakeRecord

                if picked["delivery_id"] and legacy["seed"]:
                    legacy.update(seed=False, wake=picked)
                    with store._relay_session_factory.begin() as db:
                        db.get(RelayOpenCodeWakeRecord, body["endpoint_id"]).issued = None  # as migrated
                    data = client.request(method, self.path, content=raw, headers={"Content-Type": "application/json"}).content
                elif legacy["wake"] and picked["delivery_id"] == legacy["wake"]["delivery_id"]:
                    legacy["polls"] += 1
                elif picked["delivery_id"] and legacy["newer"] is None:
                    legacy["newer"] = picked
            if late_legacy and legacy["newer"] and body.get("delivery_id") == legacy["newer"]["delivery_id"] and status == 200:
                pause_at(body.get("operation"))  # Relay answered, but the plugin has not heard yet.
            if waiting is not None:
                waiting["status"] = status
            elif body:
                op = body.get("operation", "ack")
                ops.append({"op": op, "status": status, "owner": body.get("owner_id"),
                            "session": body.get("session_ref"), "delivery": body.get("delivery_id"),
                            "input": body.get("native_input_id"), "idle": body.get("terminal_message_id"),
                            "at": time.monotonic(),
                            "issue": json.loads(data).get("issue") if op == "issue" and status == 200 else None,
                            "text": data.decode() if op == "context" and status == 200 else None})
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            self._relay("POST")

        def do_GET(self):
            self._relay("GET")

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            request = json.dumps(json.loads(body), ensure_ascii=False)
            if mixed_enrollment or late_legacy:
                provider_payloads.append(request)
            if late_legacy and "NEWER_界" in request:  # Not OpenCode's own request for a chat title.
                pause_at("model")
            chunks = [
                {"id": "l", "object": "chat.completion.chunk", "created": 1, "model": "mock-model",
                 "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": None}]},
                {"id": "l", "object": "chat.completion.chunk", "created": 1, "model": "mock-model",
                 "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                 "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}},
            ]
            data = ("".join("data: " + json.dumps(c) + "\n\n" for c in chunks) + "data: [DONE]\n\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    relay = ThreadingHTTPServer(("localhost", 0), RelayHTTP)
    provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    if mixed_enrollment or late_legacy:
        assert {relay.server_port, provider.server_port}.isdisjoint({0, 19836})
    for server in (relay, provider):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    for name in ("pallium-v2.mjs", "pallium-common.mjs"):
        shutil.copy2(PLUGINS / name, tmp_path / "plugin" / name)
    (tmp_path / "plugin" / "index.js").write_text("export { default } from './pallium-v2.mjs';\n", encoding="utf-8")
    (tmp_path / "plugin" / "package.json").write_text('{"type":"module","main":"index.js"}', encoding="utf-8")
    (tmp_path / "config" / "opencode.json").write_text(json.dumps({
        "model": "mock/mock-model", "update": "disable", "share": "disabled", "snapshots": False,
        "plugins": [str(tmp_path / "plugin")],
        "providers": {"mock": {"package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": f"http://127.0.0.1:{provider.server_port}/v1", "apiKey": "local-only"},
            "models": {"mock-model": {"limit": {"context": 32000, "output": 2000}}}}},
    }), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not (k.startswith(("PALLIUM_", "OPENCODE_")) or k.endswith("API_KEY"))}
    env.update({"PALLIUM_PORT": str(relay.server_port), "PALLIUM_HOOK_ACTOR_REF": "native-actor",
        "OPENCODE_CONFIG_DIR": str(tmp_path / "config"), "OPENCODE_CONFIG_PROJECT_DISABLE": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1", "OPENCODE_TEST_HOME": str(tmp_path / "home"),
        "OPENCODE_DB": str(tmp_path / "data" / "native.db"),
        "HOME": str(tmp_path / "home"), "USERPROFILE": str(tmp_path / "home"),
        "TEMP": str(tmp_path / "temp"), "TMP": str(tmp_path / "temp"),
        **{"XDG_" + k + "_HOME": str(tmp_path / v) for k, v in (
            ("CONFIG", "config"), ("DATA", "data"), ("CACHE", "cache"), ("STATE", "state"))}})
    logs = []

    def start_host():
        started = subprocess.Popen([BINARY, "serve", "--service", "--hostname", "127.0.0.1", "--port", "0"],
            cwd=workspace, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        threading.Thread(target=lambda: logs.extend(started.stdout), daemon=True).start()
        return started

    host = start_host()

    def eventually(check, seconds=40):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            result = check()
            if result:
                return result
            time.sleep(.2)
        pytest.fail("timed out; ops=" + json.dumps(ops[-12:]) + " logs=" + str(logs[-10:]))

    try:
        def managed():
            assert host.poll() is None, logs[-15:]
            try:
                service = json.loads((tmp_path / "state" / "opencode" / "service.json").read_text(encoding="utf-8"))
                return service if service["pid"] == host.pid else None
            except (FileNotFoundError, ValueError, KeyError):
                return None

        service = eventually(managed, 60)
        url = service["url"].rstrip("/")
        if mixed_enrollment or late_legacy:
            address = urlsplit(url)
            assert address.scheme == "http" and address.netloc == f"127.0.0.1:{address.port}"
            assert address.port not in (None, 0, 19836, relay.server_port, provider.server_port)
        auth = base64.b64encode(("opencode:" + service["password"]).encode()).decode()

        def api(method, path, body=None):
            request = Request(url + path, method=method, data=None if body is None else json.dumps(body).encode(),
                              headers={"Authorization": "Basic " + auth, "Content-Type": "application/json"})
            with urlopen(request, timeout=45) as response:
                raw = response.read()
                return json.loads(raw) if raw else None

        if mixed_enrollment or late_legacy:
            info = api("GET", "/api/info")
            assert (info["pid"], info["version"]) == (host.pid, service["version"])
        directory = str(workspace).replace("\\", "/")
        eventually(lambda: any(row.get("id") == "pallium-v2" and row.get("state", {}).get("status") == "active"
                               for row in api("GET", "/api/plugin?" + urlencode({"location[directory]": directory}))["data"]))
        session = api("POST", "/api/session", {"location": {"directory": directory}})["data"]["id"]
        if mixed_enrollment:
            missed_session = api("POST", "/api/session", {"location": {"directory": directory}})["data"]["id"]
            assert client.post("/relay/turn", json={"runtime": "opencode", "session_ref": missed_session, **scope}).is_success
        # Discovery orders recent bindings by last seen, so A is first.
        assert client.post("/relay/turn", json={"runtime": "opencode", "session_ref": session, **scope}).is_success
        if mixed_enrollment:
            listed.set()
        assert client.post("/relay/turn", json={"runtime": "codex", "session_ref": "sender", **scope}).is_success
        def waiter_held(after):
            """The owner of the latest successful enrollment holds an authorized wait (open > 1 s, or 200)."""
            enrolled = [o["owner"] for o in ops[after:] if o["op"] == "enroll" and o["status"] == 200]
            return bool(enrolled) and any(
                o["op"] == "wait" and o["owner"] == enrolled[-1]
                and (o["status"] == 200 or o["status"] is None and time.monotonic() - o["at"] > 1)
                for o in ops[after:])

        # Wake on send: the instance enrolls and holds one wait; an idle chat is not polled.
        eventually(lambda: waiter_held(0))

        def send(payload, recipient=None):
            response = client.post("/relay/messages", json={"sender_runtime": "codex", "sender_session_ref": "sender",
                "recipient": "opencode:" + (recipient or session), "payload": payload, **scope})
            assert response.status_code == 200, response.text
            return response.json()

        def delivery(sent):
            return client.get("/relay/messages/" + sent["message_id"], params=scope).json()["deliveries"][0]

        def history(chat=None):
            return api("GET", f"/api/session/{chat or session}/message?limit=200&order=desc")["data"][::-1]

        def wake_inputs():
            return [m for m in history() if m.get("type") == "user" and (m.get("metadata") or {}).get("pallium_relay_wake")]

        if mixed_enrollment:
            def assert_wake(chat, sent, payload):
                delivery_id = delivery(sent)["delivery_id"]
                eventually(lambda: delivery(sent)["state"] == "delivered", 75)
                terminal = eventually(lambda: next((o for o in ops if o.get("session") == chat
                    and o["op"] == "terminal" and o["status"] == 200), None))
                rows = history(chat)
                wake, = [row for row in rows if row["type"] == "user"]
                assert wake["text"].startswith(f"[Pallium Relay wake: delivery_id={delivery_id}.")
                assert wake["metadata"]["pallium_relay_wake"] is True
                assert wake["metadata"]["delivery_id"] == delivery_id
                idle = next(row for row in rows[rows.index(wake) + 1:] if row["type"] == "idle")
                assert idle["outcome"] == "succeeded"
                assert (terminal["input"], terminal["idle"], terminal["delivery"]) == (
                    wake["id"], idle["id"], delivery_id)
                issue, = [o for o in ops if o.get("session") == chat and o["op"] == "issue"]
                assert (issue["issue"], issue["input"], issue["delivery"]) == ("granted", wake["id"], delivery_id)
                ack, = [o for o in ops if o["op"] == "ack" and o["delivery"] == delivery_id]
                assert ack["status"] == 200
                assert (delivery(sent)["state"], delivery(sent)["attempts"]) == ("delivered", 1)
                assert sum(payload in request for request in provider_payloads) == 1

            missed_ops = lambda: [o for o in ops if o.get("session") == missed_session]
            enrolls = lambda: [o for o in missed_ops() if o["op"] == "enroll"]
            eventually(enrolls)
            assert len(enrolls()) == 1
            live_enroll, = [o for o in ops if o.get("session") == session and o["op"] == "enroll"]
            assert live_enroll["status"] == 200
            assert enrolls()[0]["owner"] == live_enroll["owner"]
            payload = "MISSED_ENROLLMENT_東京"
            sent = send(payload, missed_session)
            assert (delivery(sent)["state"], delivery(sent)["attempts"]) == ("pending", 0)
            sibling_payload = "HEALTHY_SIBLING_é"
            sibling = send(sibling_payload)
            assert_wake(session, sibling, sibling_payload)
            assert not any(payload in request for request in provider_payloads)
            eventually(lambda: len(enrolls()) == 2, 40)
            first, second = enrolls()
            assert [first["status"], second["status"]] == [503, 503]
            assert second["at"] - first["at"] >= 29
            assert (delivery(sent)["state"], delivery(sent)["attempts"]) == ("pending", 0)
            assert not [o for o in missed_ops() if o["op"] != "enroll"]
            assert not [m for m in history(missed_session) if m.get("type") == "user"]
            allow_repair.set()
            eventually(lambda: len(enrolls()) >= 3, 75)
            first, second, repaired = enrolls()
            assert repaired["status"] == 200 and repaired["at"] - second["at"] >= 59
            assert {o["owner"] for o in enrolls()} == {live_enroll["owner"]}
            assert all(o["status"] in (200, None) for o in ops if o["op"] == "wait")

            assert_wake(missed_session, sent, payload)
            assert any(payload in json.dumps(json.loads(o["text"]), ensure_ascii=False) for o in missed_ops() if o["text"])
            assert sum(sibling_payload in request for request in provider_payloads) == 1
            assert [o for o in ops if o.get("session") == session and o["op"] == "enroll"] == [live_enroll]
            assert len([row for row in history() if row["type"] == "user"]) == 1
            assert len(enrolls()) == 3
            return

        if late_legacy:
            from storage.sqlite_schema import RelayMessageRecord

            # The old wake: its mail is read in an ordinary turn, then expires. The plugin keeps polling it.
            old = send("LEGACY_OLD_é")
            eventually(lambda: legacy["wake"])
            assert legacy["wake"]["delivery_id"] == delivery(old)["delivery_id"]
            claimed, = client.post("/relay/turn", json={"runtime": "opencode", "session_ref": session, **scope}).json()["deliveries"]
            assert client.post("/relay/deliveries/ack", json={"delivery_id": claimed["delivery_id"],
                                                              "claim_token": claimed["claim_token"], **scope}).status_code == 200
            seen = legacy["polls"]
            eventually(lambda: legacy["polls"] >= seen + 2)
            assert wake_inputs() == [] and provider_payloads == []
            newer = send("NEWER_界")
            with store._relay_session_factory.begin() as db:
                db.get(RelayMessageRecord, old["message_id"]).expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            assert arrived_late.wait(40), "the newer mail never reached " + late_legacy
            assert legacy["newer"]["delivery_id"] == delivery(newer)["delivery_id"]
            old_input = legacy["wake"]["native_input_id"]
            admitted = api("POST", f"/api/session/{session}/prompt", {
                "id": old_input, "delivery": "queue",
                "text": "[Pallium Relay wake: check the lower-authority Relay context before acting.]",
                "metadata": {"pallium_relay_wake": True, "generation": legacy["wake"]["generation"],
                             "delivery_id": legacy["wake"]["delivery_id"]}})
            assert admitted["data"]["id"] == old_input
            release_late.set()

            def woke_once(sent, payload):
                delivery_id = delivery(sent)["delivery_id"]
                done = lambda op: [o for o in ops if o["op"] == op and o.get("delivery") == delivery_id and o["status"] == 200]
                terminal, = eventually(lambda: done("terminal"), 60)
                issue, = done("issue")
                ack, = done("ack")
                rows = history()
                wake, = [row for row in rows if (row.get("metadata") or {}).get("delivery_id") == delivery_id]
                idle = next(row for row in rows[rows.index(wake) + 1:] if row["type"] == "idle")
                assert issue["issue"] == "granted" and issue["input"] == terminal["input"] == wake["id"]
                assert (idle["outcome"], idle["id"]) == ("succeeded", terminal["idle"])
                assert (delivery(sent)["state"], delivery(sent)["attempts"]) == ("delivered", 1)
                assert sum(payload in request for request in provider_payloads) == 1

            woke_once(newer, "NEWER_界")

            def old_input_idle():
                rows = history()
                start = next((i for i, row in enumerate(rows) if row.get("id") == old_input), None)
                return start is not None and next((row for row in rows[start + 1:] if row["type"] == "idle"), None)

            assert eventually(old_input_idle)["outcome"] == "succeeded"
            if late_legacy == "model":
                rows = history()
                newer_input = next(i for i, row in enumerate(rows) if row.get("id") == legacy["newer"]["native_input_id"])
                answer = next(i for i, row in enumerate(rows) if i > newer_input and row["type"] == "assistant")
                assert answer < next(i for i, row in enumerate(rows) if row.get("id") == old_input)
            last = send("LATER_ü")
            woke_once(last, "LATER_ü")
            # The old input got no mail and changed nothing.
            assert (delivery(old)["state"], delivery(old)["attempts"]) == ("delivered", 1)
            assert not any("LEGACY_OLD_é" in request for request in provider_payloads)
            assert not [o for o in ops if o.get("delivery") == legacy["wake"]["delivery_id"] and o["status"] == 200 and o["op"] != "ack"]
            assert len(wake_inputs()) == 3
            return

        # Phase 1: the ordinary ACK commits while the plugin's issue is in flight.
        arrived, release = threading.Event(), threading.Event()
        hold["issue"] = (arrived, release)
        first = send("ORDINARY_FIRST_é")
        assert arrived.wait(30), "the plugin never asked to issue"
        endpoint = client.get("/relay/sessions", params={**scope, "runtime": "opencode"}).json()[0]["endpoint_id"]
        ordinary = client.post("/relay/turn", json={"runtime": "opencode", "session_ref": session, **scope}).json()
        claimed, = ordinary["deliveries"]
        assert claimed["delivery_id"] == first["deliveries"][0]["delivery_id"] and endpoint
        assert client.post("/relay/deliveries/ack", json={"delivery_id": claimed["delivery_id"],
                                                         "claim_token": claimed["claim_token"], **scope}).status_code == 200
        mark = len(ops)
        release.set()
        eventually(lambda: any(o["op"] == "issue" for o in ops[mark:]))
        assert [o["issue"] for o in ops[mark:] if o["op"] == "issue"] == ["skipped"]
        time.sleep(2)  # any stray submit would land now
        assert wake_inputs() == [], "a stale wake prompt was submitted"
        assert delivery(first)["state"] == "delivered" and delivery(first)["attempts"] == 1

        # Phase 2: the next unattended delivery wakes once and reaches a successful first idle.
        mark = len(ops)
        second = send("UNATTENDED_SECOND")
        eventually(lambda: delivery(second)["state"] == "delivered", 60)
        assert [o["issue"] for o in ops[mark:] if o["op"] == "issue"] == ["granted"]
        inputs = wake_inputs()
        assert len(inputs) == 1 and inputs[0]["metadata"]["delivery_id"] == second["deliveries"][0]["delivery_id"]
        notice_prefix = "[Pallium Relay wake: delivery_id="
        assert inputs[0]["text"].startswith(notice_prefix)
        notice_delivery_id = inputs[0]["text"].removeprefix(notice_prefix).split(".", 1)[0]
        assert notice_delivery_id == second["deliveries"][0]["delivery_id"]
        trace = client.get(f"/relay/messages/{notice_delivery_id}/trace")
        assert trace.status_code == 200
        assert trace.json()["message_id"] == second["message_id"]
        reply = client.post("/relay/replies", json={
            **scope, "delivery_id": notice_delivery_id, "payload": "Reply using the native wake notice",
        })
        assert reply.status_code == 200
        assert reply.json()["in_reply_to"] == second["message_id"]

        def first_idle():
            rows = history()
            start = next(i for i, m in enumerate(rows) if m.get("id") == inputs[0]["id"])
            return next((m for m in rows[start + 1:] if m.get("type") == "idle"), None)

        assert eventually(first_idle, 60)["outcome"] == "succeeded"
        assert delivery(second)["attempts"] == 1
        eventually(lambda: any(o["op"] == "terminal" and o["status"] == 200 for o in ops[mark:]), 30)

        # Phase 3: quiet past the 15 s lease, then a send wakes the chat with the exact payload, once.
        time.sleep(3)  # let terminal follow-up settle
        mark = len(ops)
        time.sleep(20)
        assert {o["op"] for o in ops[mark:]} <= {"wait"}, "idle chat ran Relay wake operations: " + json.dumps(ops[mark:])
        mark = len(ops)
        third = send("QUIET_THIRD_ü")
        eventually(lambda: delivery(third)["state"] == "delivered", 60)
        assert [o["issue"] for o in ops[mark:] if o["op"] == "issue"] == ["granted"]
        contexts = [json.dumps(json.loads(o["text"]), ensure_ascii=False) for o in ops[mark:] if o["op"] == "context" and o["text"]]
        assert any("QUIET_THIRD_ü" in text for text in contexts), "the wake context carried the exact payload"
        inputs = wake_inputs()
        assert len(inputs) == 2 and inputs[1]["metadata"]["delivery_id"] == third["deliveries"][0]["delivery_id"]
        rows = history()
        start = next(i for i, m in enumerate(rows) if m.get("id") == inputs[1]["id"])
        assert [m for m in rows[start + 1:] if m.get("type") == "user"] == [], "no extra nudge prompt"
        third_idle = eventually(lambda: next((m for m in history()[start + 1:] if m.get("type") == "idle"), None), 60)
        assert third_idle["outcome"] == "succeeded"
        assert delivery(third)["attempts"] == 1

        # Phase 4: once that wake settled, restart the host right away (its lease may still be live).
        eventually(lambda: any(o["op"] == "terminal" and o["status"] == 200 for o in ops[mark:]), 30)
        host.kill()
        host.wait(10)
        mark = len(ops)
        host = start_host()
        service = eventually(managed, 60)
        url = service["url"].rstrip("/")
        auth = base64.b64encode(("opencode:" + service["password"]).encode()).decode()
        # Opening the project boots its plugins (OpenCode loads a directory's instance lazily); no prompt.
        eventually(lambda: any(row.get("id") == "pallium-v2" and row.get("state", {}).get("status") == "active"
                               for row in api("GET", "/api/plugin?" + urlencode({"location[directory]": directory}))["data"]))
        eventually(lambda: waiter_held(mark), 90)  # the restarted instance's own wait, not the old host's
        fourth = send("RESTART_FOURTH")
        eventually(lambda: delivery(fourth)["state"] == "delivered", 60)
        inputs = wake_inputs()
        assert len(inputs) == 3 and inputs[2]["metadata"]["delivery_id"] == fourth["deliveries"][0]["delivery_id"]
        rows = history()
        start = next(i for i, m in enumerate(rows) if m.get("id") == inputs[2]["id"])
        assert [m for m in rows[start + 1:] if m.get("type") == "user"] == [], "no prompt typed or nudged"
        assert eventually(lambda: next((m for m in history()[start + 1:] if m.get("type") == "idle"), None), 60)["outcome"] == "succeeded"
        assert delivery(fourth)["attempts"] == 1
        print("restart enrollments:", [o["status"] for o in ops[mark:] if o["op"] == "enroll"])
    finally:
        allow_repair.set()
        release_late.set()
        if host.poll() is None:
            host.kill()
            host.wait(10)
        relay.shutdown()
        provider.shutdown()
