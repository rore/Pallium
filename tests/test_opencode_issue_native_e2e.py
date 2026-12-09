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
"""

import base64
import json
import os
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pytest

BINARY = os.environ.get("PALLIUM_OPENCODE_STOCK_BINARY")
pytestmark = [pytest.mark.slow,
              pytest.mark.skipif(not BINARY, reason="set PALLIUM_OPENCODE_STOCK_BINARY to a released OpenCode CLI")]
PLUGINS = Path(__file__).resolve().parents[1] / "integrations" / "opencode" / ".opencode" / "plugins"
WAKE_TEXT = "[Pallium Relay wake: check the lower-authority Relay context before acting.]"


def test_ordinary_ack_before_issue_then_next_delivery_wakes_on_stock_opencode(client, tmp_path):
    for name in ("config", "data", "cache", "state", "home", "temp", "workspace", "plugin"):
        (tmp_path / name).mkdir()
    workspace = tmp_path / "workspace"
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    subprocess.run(["git", "-C", str(workspace), "remote", "add", "origin", "https://example.test/team/relay.git"], check=True)
    scope = {"container_ref": "git:example.test/team/relay"}
    ops, hold = [], {"issue": None}

    class RelayHTTP(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _relay(self, method):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0))) if method == "POST" else None
            body = json.loads(raw) if raw and self.path.startswith("/relay/opencode/wake") else {}
            waiting = None
            if self.path == "/relay/opencode/wake/wait":  # logged at start: a held wait has no status yet
                waiting = {"op": "wait", "status": None, "owner": body.get("owner_id"), "at": time.monotonic()}
                ops.append(waiting)
            if body.get("operation") == "issue" and hold["issue"] is not None:
                arrived, release = hold["issue"]
                hold["issue"] = None
                arrived.set()
                assert release.wait(30), "issue gate not released"
            response = client.request(method, self.path, content=raw or None, headers={"Content-Type": "application/json"})
            if waiting is not None:
                waiting["status"] = response.status_code
            elif body:
                ops.append({"op": body["operation"], "status": response.status_code, "owner": body.get("owner_id"),
                            "issue": response.json().get("issue") if response.is_success else None,
                            "text": response.text if body["operation"] == "context" else None})
            data = response.content
            self.send_response(response.status_code)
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
            self.rfile.read(int(self.headers["Content-Length"]))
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
        auth = base64.b64encode(("opencode:" + service["password"]).encode()).decode()

        def api(method, path, body=None):
            request = Request(url + path, method=method, data=None if body is None else json.dumps(body).encode(),
                              headers={"Authorization": "Basic " + auth, "Content-Type": "application/json"})
            with urlopen(request, timeout=45) as response:
                raw = response.read()
                return json.loads(raw) if raw else None

        directory = str(workspace).replace("\\", "/")
        eventually(lambda: any(row.get("id") == "pallium-v2" and row.get("state", {}).get("status") == "active"
                               for row in api("GET", "/api/plugin?" + urlencode({"location[directory]": directory}))["data"]))
        session = api("POST", "/api/session", {"location": {"directory": directory}})["data"]["id"]
        assert client.post("/relay/turn", json={"runtime": "opencode", "session_ref": session, **scope}).is_success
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

        def send(payload):
            response = client.post("/relay/messages", json={"sender_runtime": "codex", "sender_session_ref": "sender",
                "recipient": "opencode:" + session, "payload": payload, **scope})
            assert response.status_code == 200, response.text
            return response.json()

        def delivery(sent):
            return client.get("/relay/messages/" + sent["message_id"], params=scope).json()["deliveries"][0]

        def history():
            return api("GET", f"/api/session/{session}/message?limit=200&order=desc")["data"][::-1]

        def wake_inputs():
            return [m for m in history() if m.get("type") == "user" and (m.get("metadata") or {}).get("pallium_relay_wake")]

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
        if host.poll() is None:
            host.kill()
            host.wait(10)
        relay.shutdown()
        provider.shutdown()
