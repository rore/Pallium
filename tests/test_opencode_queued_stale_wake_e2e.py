"""Reporting-only stock OpenCode reproduction: wake issued while an ordinary turn is held busy.

Prints a timeline (ms from the Relay send); asserts nothing about the product.
"""

import base64
import json
import os
import shutil
import sqlite3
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


def test_wake_issued_while_ordinary_turn_busy_report(client, tmp_path):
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

    def note(label):
        timeline.append((time.monotonic(), time.time(), label))

    class RelayHTTP(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _relay(self, method):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0))) if method == "POST" else None
            body = json.loads(raw) if raw and self.path.startswith("/relay/opencode/wake") else {}
            waiting = None
            if self.path == "/relay/opencode/wake/wait":
                waiting = {"op": "wait", "status": None, "owner": body.get("owner_id"), "at": time.monotonic()}
                ops.append(waiting)
            response = client.request(method, self.path, content=raw or None, headers={"Content-Type": "application/json"})
            if waiting is not None:
                waiting["status"] = response.status_code
            elif body:
                ops.append({"op": body["operation"], "status": response.status_code, "owner": body.get("owner_id"),
                            "issue": response.json().get("issue") if response.is_success else None,
                            "text": response.text if body["operation"] == "context" else None, "at": time.monotonic()})
                note(f"relay op {body['operation']} status={response.status_code}" + (
                    f" issue={ops[-1]['issue']}" if body["operation"] == "issue" else ""))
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
            if kind == "ordinary" and tools:  # tool-less ordinary request = title generation: answer at once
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
        url = service["url"].rstrip("/")
        auth = base64.b64encode(("opencode:" + service["password"]).encode()).decode()

        def api(method, path, body=None):
            request = Request(url + path, method=method, data=None if body is None else json.dumps(body).encode(),
                              headers={"Authorization": "Basic " + auth, "Content-Type": "application/json"})
            with urlopen(request, timeout=90) as response:
                raw = response.read()
                return json.loads(raw) if raw else None

        directory = str(workspace).replace("\\", "/")
        eventually(lambda: any(row.get("id") == "pallium-v2" and row.get("state", {}).get("status") == "active"
                               for row in api("GET", "/api/plugin?" + urlencode({"location[directory]": directory}))["data"]))
        session = api("POST", "/api/session", {"location": {"directory": directory}})["data"]["id"]
        assert client.post("/relay/turn", json={"runtime": "opencode", "session_ref": session, **scope}).is_success
        assert client.post("/relay/turn", json={"runtime": "codex", "session_ref": "sender", **scope}).is_success

        def waiter_held():
            enrolled = [o["owner"] for o in ops if o["op"] == "enroll" and o["status"] == 200]
            return bool(enrolled) and any(
                o["op"] == "wait" and o["owner"] == enrolled[-1]
                and (o["status"] == 200 or o["status"] is None and time.monotonic() - o["at"] > 1) for o in ops)

        eventually(waiter_held)

        # Ordinary turn, held busy by the mock provider.
        threading.Thread(target=lambda: api("POST", f"/api/session/{session}/prompt",
                         {"text": "Please read fixture.txt", "delivery": "queue"}), daemon=True).start()
        assert prov["held"].wait(30), "the ordinary turn never reached the model; logs=" + str(logs[-10:])

        sent_box = {}
        seen = {"inbox": set(), "msg": {}, "acked": False}

        def monitor():
            while not stop.is_set():
                try:
                    con = sqlite3.connect("file:" + str(dbpath).replace("\\", "/") + "?mode=ro", uri=True, timeout=1)
                    con.row_factory = sqlite3.Row
                    try:
                        for r in con.execute("select * from session_inbox"):
                            r = dict(r)
                            key = json.dumps(r, default=str, sort_keys=True)
                            if key not in seen["inbox"]:
                                seen["inbox"].add(key)
                                note("session_inbox " + json.dumps({k: r.get(k) for k in (
                                    "type", "delivery", "time_created", "enqueued_seq") if k in r}, default=str))
                        for r in con.execute("select * from session_message"):
                            r = dict(r)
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
                            note("relay delivery state=delivered (ACK)")
                    except Exception:
                        pass
                time.sleep(.1)

        threading.Thread(target=monitor, daemon=True).start()
        time.sleep(.5)
        t0 = time.monotonic()
        note("SEND relay message")
        response = client.post("/relay/messages", json={"sender_runtime": "codex", "sender_session_ref": "sender",
            "recipient": "opencode:" + session, "payload": "QUEUED_WAKE_PAYLOAD", **scope})
        assert response.status_code == 200, response.text
        sent_box.update(response.json())

        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not any(o["op"] == "issue" for o in ops):
            time.sleep(.1)
        note("RELEASE model hold (issue seen=%s)" % any(o["op"] == "issue" for o in ops))
        prov["hold"].set()

        def done():
            idles = [m for m in seen["msg"].values() if m.get("type") == "idle"]
            wake = [m for m in seen["msg"].values() if "wake" in str(m.get("data")).lower() and m.get("type") == "user"]
            return bool(wake) and len(idles) >= 2 and seen["acked"]
        end = time.monotonic() + 60
        while time.monotonic() < end and not done():
            time.sleep(.2)
        time.sleep(3)
        stop.set()
        print("\n=== TIMELINE (ms from send; model requests: %s) ===" % prov["requests"])
        for mono, wall, label in sorted(timeline):
            print(f"{(mono - t0) * 1000:9.0f} ms  wall={time.strftime('%H:%M:%S', time.localtime(wall))}.{int(wall * 1000) % 1000:03d}  {label}")
        print("=== END TIMELINE; context ops:",
              [(o["status"], (o["text"] or "")[:200]) for o in ops if o["op"] == "context"])
    finally:
        stop.set()
        prov["hold"].set()
        if host.poll() is None:
            host.kill()
            host.wait(10)
        relay.shutdown()
        provider.shutdown()
