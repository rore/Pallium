"""Production V2 plugin + real isolated Pallium HTTP; stock host page is controlled.

The companion native-host fixture, not this controlled boundary, qualifies OpenCode.
"""
from __future__ import annotations

import base64
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tests.test_opencode_relay_wake_e2e import SCOPE, _send, _setup, _snapshot, _wake


@pytest.mark.parametrize("proof", ["missing", "mismatched"])
def test_first_custody_refusal_preserves_quiet_recovery(client, tmp_path, monkeypatch, proof):
    from types import SimpleNamespace

    from core import opencode_wake_hub
    from core.relay import RelayService
    from tests.test_opencode_wake_on_send import _lapse

    store = client.app.state.pallium_service._storage
    primary, relay_db = (Path(engine.url.database).resolve() for engine in (store._engine, store._relay_engine))
    assert client.base_url.host == "testserver"
    assert primary != relay_db and all(db.is_relative_to(tmp_path) for db in (primary, relay_db))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    subprocess.run(["git", "-C", str(workspace), "remote", "add", "origin",
                    "https://example.test/team/relay.git"], check=True)

    def checked(response):
        assert response.status_code == 200, response.text
        return response.json()

    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(opencode_wake_hub, "time", SimpleNamespace(monotonic=lambda: clock.now))
    real_sweep = RelayService.opencode_sweep_due
    sweeping = threading.Event()
    services = []

    def capture_sweep(service):
        services.append(service)
        sweeping.set()
        return 0

    # Suppress automatic sweeps so the test can require the first quiet hint
    # to come from the real due sweep after that route has been restored.
    monkeypatch.setattr(RelayService, "opencode_sweep_due", capture_sweep)
    held = _setup(client, "ses_held", str(workspace))
    quiet = _setup(client, "ses_quiet", str(workspace))
    prior = {**held, "owner_id": "opencode-owner-" + "a" * 32}
    trace = []
    state = {}
    page_read = threading.Event()

    def custody():
        with sqlite3.connect(relay_db.as_uri() + "?mode=ro", uri=True) as db:
            owner, generation, delivery_id, issued, admitted, terminal = db.execute(
                "SELECT owner_id, generation, delivery_id, issued, admitted, terminal "
                "FROM relay_opencode_wakes WHERE endpoint_id=?",
                (held["endpoint_id"],),
            ).fetchone()
        native_input = f"msg_pallium_{held['endpoint_id'].removeprefix('relay-session-')}_{generation}"
        return owner, generation, delivery_id, native_input, issued, admitted, terminal

    def delivery(message):
        row, = checked(client.get("/relay/messages/" + message["message_id"], params=SCOPE))["deliveries"]
        return row["delivery_id"], row["state"], row["attempts"]

    # Start the plugin as owner of both quiet bindings; its first wait is
    # held at the fixture transport until a different owner has real custody.
    _lapse(monkeypatch)
    original_terminal = {"type": "idle", "id": "msg_held_idle", "outcome": "succeeded"}

    class HTTP(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def forward(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            body = json.loads(raw) if raw else {}
            route = self.path.split("?", 1)[0]
            operation = body.get("operation")
            endpoint = body.get("endpoint_id")
            if route == "/fixture/arm":
                assert not state
                enrolled = [row for row in trace if row[:2] == ("enroll", 200)]
                assert {row[2] for row in enrolled} == {held["endpoint_id"], quiet["endpoint_id"]}
                assert len(enrolled) == 2
                assert not any(row[0] in {"issue", "admitted", "poll"} for row in trace)
                _lapse(monkeypatch, 80)
                checked(_wake(client, prior, "enroll"))
                original = checked(_send(client, held, "held original"))
                wake = checked(_wake(client, prior, "poll"))["wake"]
                assert wake["delivery_id"] == delivery(original)[0]
                exact = _snapshot(prior, wake)
                assert checked(_wake(client, exact, "issue"))["issue"] == "granted"
                assert checked(_wake(client, exact, "admitted"))["wake"]["admitted"]
                state["custody"] = (prior["owner_id"], wake["generation"], wake["delivery_id"], wake["native_input_id"], 1, 1, 0)
                assert custody() == state["custody"]
                state["successor"] = checked(_send(client, held, "held successor"))
                state["quiet"] = checked(_send(client, quiet, "quiet original"))
                assert delivery(state["successor"])[1:] == delivery(state["quiet"])[1:] == ("pending", 0)
                _lapse(monkeypatch, 120)
                clock.now += opencode_wake_hub.PURGE_AFTER_SECONDS + 1
                state["pid"] = body["pid"]
                state["anchor"] = {
                    "type": "user", "id": wake["native_input_id"],
                    "text": "[Pallium Relay wake: check the lower-authority Relay context before acting.]",
                    "metadata": {"pallium_relay_wake": True, "generation": wake["generation"] + 1,
                                 "delivery_id": wake["delivery_id"]},
                }
                status, value = 200, {}
            elif route == "/fixture/sweep":
                assert delivery(state["quiet"])[1:] == ("pending", 0)
                assert sweeping.wait(5), "fresh wait did not schedule its real sweep"
                service, = services
                assert service._store is store
                assert real_sweep(service) >= 1
                status, value = 200, {}
            elif route.startswith("/api/"):
                assert self.headers["Authorization"] == "Basic " + base64.b64encode(b"opencode:fixture-only").decode()
                if route == "/api/info":
                    status, value = 200, {"pid": state["pid"], "version": "2.6.7"}
                else:
                    assert self.path == "/api/session/ses_held/message?limit=200&order=desc"
                    assert ("enroll", 409, held["endpoint_id"]) in trace
                    rows = [original_terminal, {"type": "compaction", "id": "msg_compaction"}]
                    if proof == "mismatched":
                        rows.append(state["anchor"])
                    status, value = 200, {"data": rows, "cursor": {"previous": "before", "next": "after"}}
                    trace.append(("page", 200, held["endpoint_id"]))
                    page_read.set()
            else:
                if state and operation == "enroll" and endpoint == quiet["endpoint_id"]:
                    assert page_read.wait(5), "quiet enrollment overtook the held proof read"
                if route == "/relay/opencode/wake/wait":
                    body["timeout_seconds"] = 1
                response = client.request(self.command, self.path, json=body if raw else None)
                status, value = response.status_code, response.json()
                if operation == "enroll" and status == 409:
                    assert endpoint == held["endpoint_id"]
                    assert value["detail"] == "OpenCode wake custody is unresolved"
                    assert response.headers["Pallium-OpenCode-Wake-Input"] == state["custody"][3]
                    assert custody() == state["custody"]
                if operation == "terminal" and endpoint == quiet["endpoint_id"]:
                    assert body["terminal_message_id"] == "msg_quiet_idle"
                    assert body["delivery_id"] == delivery(state["quiet"])[0]
                if route == "/relay/opencode/wake/wait":
                    trace.append(("wait", status, value.get("endpoint_ids")))
                elif operation:
                    trace.append((operation, status, endpoint))
                elif route == "/relay/deliveries/ack":
                    trace.append(("ack", status, body["delivery_id"]))
            payload = json.dumps(value).encode()
            self.send_response(status)
            if operation == "enroll" and status == 409:
                self.send_header("Pallium-OpenCode-Wake-Input", state["custody"][3])
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = forward

    program = tmp_path / "first-encounter.mjs"
    program.write_text(r"""import assert from "node:assert/strict";
import { mkdirSync, writeFileSync } from "node:fs";
import path from "node:path";
import childProcess from "node:child_process";
import { syncBuiltinESMExports } from "node:module";
const spawn = childProcess.spawn;
childProcess.spawn = (command, args, options) => {
  assert.equal(command, "git", "no service autostart");
  return spawn(command, args, options);
};
for (const name of ["exec", "execFile", "spawnSync", "execSync", "execFileSync"])
  childProcess[name] = () => assert.fail("no service autostart");
syncBuiltinESMExports();
const origin = "http://localhost:" + process.env.PALLIUM_PORT;
const cwd = process.cwd(), held = "ses_held", quiet = "ses_quiet";
const filename = path.join(process.env.XDG_STATE_HOME, "opencode", "service.json");
mkdirSync(path.dirname(filename), { recursive: true });
const location = { directory: cwd };
const log = [], calls = [], prompts = [], hooks = {}, native = [];
const idle = { type: "idle", id: "msg_held_idle", outcome: "succeeded" };
const fetchReal = globalThis.fetch;
const fixture = (route, body = {}) => fetchReal(origin + route, { method: "POST", body: JSON.stringify(body) });
const until = async (condition) => {
  const end = Date.now() + 6000;
  while (!condition()) {
    assert.ok(Date.now() < end, JSON.stringify({ calls, prompts, log }));
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
};
const entries = (operation, sessionID) => calls.filter((c) => c.operation === operation && c.session === sessionID);
let armed, initialToken, quietToken, modelInput;
globalThis.fetch = async (input, options) => {
  const url = new URL(input?.url ?? input);
  assert.ok([origin, origin.replace("localhost", "127.0.0.1")].includes(url.origin));
  const body = options?.body ? JSON.parse(options.body) : {};
  if (url.pathname === "/relay/opencode/wake/wait" && !armed) {
    initialToken = body.wait_token;
    armed = (async () => {
      await until(() => entries("enroll", held).length === 1 && entries("enroll", quiet).length === 1);
      assert.equal((await fixture("/fixture/arm", { pid: process.pid })).status, 200);
      writeFileSync(filename, JSON.stringify({ id: "fixture-host", pid: process.pid, version: "2.6.7",
        url: origin.replace("localhost", "127.0.0.1"), password: "fixture-only" }));
    })();
  }
  if (url.pathname === "/relay/opencode/wake/wait") await armed;
  if (url.pathname === "/relay/deliveries/ack") {
    assert.equal(prompts.length, 1);
    assert.match(modelInput.content.at(-1).text, /quiet original/, "attachment precedes ACK");
  }
  const response = await fetchReal(input, options);
  const operation = body.operation ?? (url.pathname.endsWith("/wake/wait") ? "wait" : null);
  if (operation) calls.push({ operation, session: body.session_ref, status: response.status });
  if (body.operation === "enroll" && body.session_ref === quiet && entries("enroll", quiet).length === 2)
    quietToken = (await response.clone().json()).wait_token;
  if (operation === "wait" && body.wait_token === quietToken) assert.notEqual(quietToken, initialToken);
  return response;
};
const { default: plugin } = await import(process.env.HISTORY_PLUGIN);
const cleanup = await plugin.setup({ location, app: { log: (entry) => log.push(entry.message) },
  event: { subscribe: async function* ({ signal }) {
    if (!signal.aborted) await new Promise((resolve) => signal.addEventListener("abort", resolve, { once: true }));
  } },
  session: {
    hook: async (name, fn) => { hooks[name] = fn; return { dispose() {} }; },
    get: async ({ sessionID }) => ({ id: sessionID, location }),
    context: async ({ sessionID }) => sessionID === held ? [idle] : native,
    prompt: async ({ sessionID, id, text, metadata }) => {
      prompts.push({ sessionID, id });
      assert.equal(sessionID, quiet, "never prompt the held input");
      native.push({ type: "user", id, text, metadata });
      modelInput = { id, role: "user", content: [{ type: "text", text }], metadata };
      await hooks.context({ sessionID, messages: [modelInput] });
      assert.equal(modelInput.content.filter((part) => part.text?.includes("quiet original")).length, 1);
      return { id };
    },
    wait: async ({ sessionID }) => {
      assert.equal(sessionID, quiet);
      if (prompts.length && !native.some((row) => row.type === "idle"))
        native.push({ type: "idle", id: "msg_quiet_idle", outcome: "succeeded" });
    },
  },
});
try {
  await until(() => quietToken && log.some((line) => line.includes("stock successor proof unavailable")));
  assert.notEqual(quietToken, initialToken);
  assert.equal((await fixture("/fixture/sweep")).status, 200);
  await until(() => entries("terminal", quiet).some(({ status }) => status === 200));
  assert.equal(prompts.length, 1);
  writeFileSync(process.env.HISTORY_REPORT, JSON.stringify({ calls, log, prompts }));
} finally {
  await cleanup();
}
""", encoding="utf-8")

    env = {key: value for key, value in os.environ.items()
           if key.upper() in {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC"}}
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
                "XDG_STATE_HOME", "PALLIUM_HOME", "TEMP", "TMP"):
        directory = tmp_path / key.lower()
        directory.mkdir()
        env[key] = str(directory)
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=str(tmp_path / "empty.gitconfig"),
               GIT_CEILING_DIRECTORIES=str(tmp_path), HISTORY_REPORT=str(tmp_path / "caller.json"),
               HISTORY_PLUGIN=(Path(__file__).resolve().parents[1] /
                               "integrations/opencode/.opencode/plugins/pallium-v2.mjs").as_uri())
    with ThreadingHTTPServer(("127.0.0.1", 0), HTTP) as server:
        env["PALLIUM_PORT"] = str(server.server_port)
        assert server.server_port != 19836
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            result = subprocess.run([shutil.which("node") or "node", str(program)], cwd=workspace, env=env,
                                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25)
            (tmp_path / "bridge.json").write_text(json.dumps(trace), encoding="utf-8")
            (tmp_path / "caller.log").write_text(result.stdout + result.stderr, encoding="utf-8")
            assert result.returncode == 0, result.stdout + result.stderr
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()

    stale = trace.index(("wait", 401, None))
    refusal = trace.index(("enroll", 409, held["endpoint_id"]))
    page = trace.index(("page", 200, held["endpoint_id"]))
    recovered = trace.index(("enroll", 200, quiet["endpoint_id"]), page)
    hint = trace.index(("wait", 200, [quiet["endpoint_id"]]), recovered)
    poll = trace.index(("poll", 200, quiet["endpoint_id"]), hint)
    assert stale < refusal < page < recovered < hint < poll
    assert trace.count(("enroll", 409, held["endpoint_id"])) == 1
    assert trace.count(("page", 200, held["endpoint_id"])) == 1
    assert not any(op in {"issue", "admitted", "terminal", "poll"} and endpoint == held["endpoint_id"]
                   for op, _, endpoint in trace)
    assert [op for op, _, endpoint in trace if endpoint == quiet["endpoint_id"]].count("issue") == 1
    assert trace.count(("terminal", 200, quiet["endpoint_id"])) == 1
    quiet_delivery = delivery(state["quiet"])
    assert quiet_delivery[1:] == ("delivered", 1)
    assert [row for row in trace if row[0] == "ack"] == [("ack", 200, quiet_delivery[0])]
    assert custody() == state["custody"]
    successor = delivery(state["successor"])
    assert successor[0] != state["custody"][2] and successor[1:] == ("pending", 0)


@pytest.mark.parametrize("case", [
    "success", "legacy-abort", "reload", "199", "200", "201", "unsupported", "empty", "error",
    "missing-anchor", "wrong-id", "wrong-text", "wrong-marker", "wrong-generation", "wrong-delivery",
    "missing-continuation", "oversize", "duplicate", "competing-user", "invalid-first-idle",
    "failed", "interrupted", "interrupted-ack-timeout", "changed-prefix", "changed-idle", "reordered", "native-move",
    "native-revert", "native-delete", "backend-close", "terminal-close",
    "no-registration", "wrong-pid", "wrong-info-pid", "wrong-info-version", "no-auth",
    "remote-url", "url-auth", "url-path", "url-query", "redirect", "http-error",
    "registration-replaced", "native-idle-missing", "native-idle-outcome", "oversize-body",
    "native-final-move", "unknown-type", "array-url",
    "timeout", "malformed-registration", "oversize-registration", "empty-page",
    "malformed-page", "malformed-cursor", "invalid-record-id", "missing-idle",
    # Outside-page proof (anchor older than the latest full page) on measured hosts only.
    "o-success", "o-244", "o-late-poll", "o-unknown", "o-in-page", "o-exact-404", "o-exact-wrong", "o-partial",
    "o-no-idle", "o-changed", "o-revert", "o-duplicate",
    "251-in-page", "251-changed-prefix", "o-251-outside",
    "r251-context", "r251-changed", "r251-stale", "r251-outside", "r251-duplicate",
    "r251-intervening", "r251-no-idle", "r251-idle-changed", "r251-revert",
    "r251-context-failed", "r251-context-invalid", "r251-visible", "r251-live-owner",
    "r251-generic", "r251-dispose", "r251-peer", "r251-late-response", "r251-context-timeout",
    "r251-o-success", "r251-o-no-hint", "r251-o-bad-hint", "r251-o-missing", "r251-o-queued",
    "r251-o-short", "r251-o-changed", "r251-o-no-idle", "r251-o-uncorroborated", "r251-o-revert",
    "r251-o-final-move", "r251-o-late", "r251-o-peer", "r251-o-move-event", "r251-o-revert-event",
    "r266-first", "r266-later", "r266-absent", "r266-type", "r266-outcome", "r266-duplicate",
    "r266-malformed", "r266-order", "r266-prefix", "r266-swap", "r266-disappear", "r266-reappear",
    "r266-no-hint", "r266-bad-hint", "r266-in-page", "r266-unknown",
    # 2.6.7 can settle a drained input at the same binding or on guarded replacement.
    "267-in-page", "267-changed-prefix", "o-267-outside", "r267-peer", "r267-changed", "r267-stale",
    "r267-intervening", "r267-no-idle", "r267-idle-changed", "r267-revert", "r267-outside",
    "r267-drained", "r267-uncorroborated", "r267-no-hint", "r267-bad-hint",
    "o-267-unacked", "r267-wrong-ack-binding", "o-267-conflicting-marker",
    "o-267-missing-ack", "o-267-pending-ack", "o-267-expired-lease", "o-267-contradictory-ack",
])
def test_compacted_admitted_wake_uses_exact_stock_page(client, tmp_path, monkeypatch, case):
    delay_ack = case == "interrupted-ack-timeout"
    if delay_ack:
        case = "interrupted"
    host_267 = "267" in case
    blocked = {"o-267-unacked": "unacked", "r267-wrong-ack-binding": "wrong-binding",
               "o-267-conflicting-marker": "marker", "o-267-missing-ack": "missing",
               "o-267-pending-ack": "pending", "o-267-expired-lease": "expired-lease",
               "o-267-contradictory-ack": "contradictory"}.get(case, "")
    case = {"r267-drained": "r266-later", "r267-uncorroborated": "r266-absent",
            "r267-wrong-ack-binding": "r266-later"}.get(
                case, "o-251-outside" if blocked else case.replace("267", "251"))
    delivers = host_267 and not blocked and case in ("251-in-page", "r251-peer", "o-251-outside", "r266-later")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    subprocess.run(["git", "-C", str(workspace), "remote", "add", "origin",
                    "https://example.test/team/relay.git"], check=True)
    base = _setup(client, session="ses_history_wake", location=str(workspace), enroll=False)
    sent = _send(client, base, "HISTORY_PAYLOAD_שלום_界").json()
    calls = []
    ack_requests = []
    ack_finished = threading.Event()
    ack_aborted = threading.Event()
    host = {"pid": None, "page": {"data": [], "cursor": {"previous": None, "next": None}}, "exact": None}
    successor_reload = case.startswith(("r251-", "r266-"))
    version = "2.6.7" if host_267 else "2.6.8" if case == "r266-unknown" else "2.6.6" if case.startswith("r266-") else \
        "2.5.1" if successor_reload else {"o-244": "2.4.4", "o-unknown": "2.4.5",
               "251-in-page": "2.5.1", "251-changed-prefix": "2.5.1", "o-251-outside": "2.5.1"}.get(
                   case, "2.4.6" if case.startswith("o-") else "2.4.3")
    positive = case in ("success", "legacy-abort", "199", "200", "failed", "interrupted", "backend-close",
                         "terminal-close", "o-success", "o-244", "o-late-poll", "o-in-page", "251-in-page") or \
        host_267 and not blocked and case == "o-251-outside"
    negative_251 = case == "251-changed-prefix" or case == "o-251-outside" and not host_267
    successor = []
    old_owner = None
    former_writes_after_lapse = []

    class HTTP(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def forward(self):
            nonlocal old_owner
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            body = json.loads(raw) if raw else None
            if self.path == "/fixture/pid":
                host["pid"] = body["pid"]
                value, status = {}, 200
            elif self.path == "/fixture/reload":
                from tests.test_opencode_wake_on_send import _lapse

                old_owner = body["owner"]
                if case != "r251-live-owner":
                    _lapse(monkeypatch)
                sent_next = _send(client, base, "HISTORY_SUCCESSOR_界")
                assert sent_next.status_code == 200, sent_next.text
                successor.append(sent_next.json())
                value, status = {}, 200
            elif self.path == "/fixture/peer":
                response = client.post("/relay/turn", json={"runtime": "opencode", "session_ref": "ses_peer", **SCOPE})
                assert response.is_success, response.text
                value, status = {}, 200
            elif self.path == "/fixture/ack-aborted" and delay_ack:
                ack_aborted.set()
                value, status = {}, 200
            elif successor_reload and old_owner is None and body and body.get("operation") == "terminal":
                value, status = {"detail": {"code": "relay_busy", "retryable": True}}, 503
            elif case == "r251-generic" and old_owner is not None and body and body.get("operation") == "enroll":
                value, status = {"detail": "different conflict"}, 409
            elif self.path == "/fixture/history":
                host["page"] = body
                if (negative_251 or delivers or host_267 and case == "o-251-outside") and not successor:
                    assert any(row["status"] == 200 and (row["body"] or {}).get("operation") == "admitted"
                               for row in calls)
                    sent_next = _send(client, base, "HISTORY_SUCCESSOR_界")
                    assert sent_next.status_code == 200, sent_next.text
                    successor.append(sent_next.json())
                value, status = {}, 200
            elif self.path == "/fixture/exact":
                host["exact"] = body
                value, status = {}, 200
            elif self.path.startswith("/api/"):
                expected = "Basic " + base64.b64encode(b"opencode:isolated-auth").decode()
                assert self.headers.get("Authorization") == expected
                if case == "timeout":
                    time.sleep(2.25)
                if case == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "/fixture/redirect-must-not-arrive")
                    self.end_headers()
                    return
                value, status = ({"pid": host["pid"] + int(case == "wrong-info-pid"),
                                  "version": "wrong" if case == "wrong-info-version" else version}, 200) \
                    if self.path == "/api/info" else (host["page"], 500 if case == "http-error" else 200)
                if "/message/" in self.path:
                    value, status = ({"data": host["exact"]}, 200) if host["exact"] else ({}, 404)
                if case == "oversize-body" and "/message?" in self.path:
                    value = {"oversize": "x" * (4 * 1024 * 1024)}
            else:
                value = status = None
            if status is not None:
                if successor_reload and body and body.get("operation"):
                    calls.append({"path": self.path, "body": body, "status": status})
                payload = b"{broken" if case == "malformed-page" and "/message?" in self.path else json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
                return
            if self.path == "/fixture/close":
                response = client.post("/relay/sessions/close", json={
                    "runtime": "opencode", "session_ref": base["session_ref"], **SCOPE})
            else:
                if self.path == "/relay/deliveries/ack":
                    ack_requests.append(body["delivery_id"])
                    if blocked == "unacked":
                        calls.append({"path": self.path, "body": body, "status": 409})
                        ack_finished.set()
                        self.send_response(409)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                if old_owner is not None and body and body.get("owner_id") == old_owner and \
                        body.get("operation") in {"enroll", "poll"}:
                    former_writes_after_lapse.append(body["operation"])
                if old_owner is not None and body and body.get("operation") == "enroll" and \
                        body.get("owner_id") != old_owner and not body.get("terminal_message_id") and \
                        not any((row["body"] or {}).get("operation") == "enroll" and
                                (row["body"] or {}).get("owner_id") == body["owner_id"] for row in calls):
                    from storage.sqlite_relay import _now

                    with sqlite3.connect((tmp_path / "test-relay.db").as_uri() + "?mode=ro", uri=True) as db:
                        owner, expires = db.execute(
                            "SELECT owner_id, owner_expires_at FROM relay_opencode_wakes WHERE endpoint_id=?",
                            (base["endpoint_id"],),
                        ).fetchone()
                    assert owner == old_owner
                    assert (_now(datetime.fromisoformat(expires)) > _now()) == (case == "r251-live-owner")
                if case == "terminal-close" and body and body.get("operation") == "terminal":
                    closed = client.post("/relay/sessions/close", json={
                        "runtime": "opencode", "session_ref": base["session_ref"], **SCOPE})
                    calls.append({"path": "/fixture/close", "body": None, "status": closed.status_code})
                response = client.request(self.command, self.path, content=raw or None,
                                          headers={"Content-Type": "application/json"})
            payload = response.content
            if self.path.endswith("/trace?limit=1&as_of_sequence=0"):
                value = response.json()
                snapshot, = value["delivery_snapshots"]
                assert self.path == f"/relay/messages/{snapshot['delivery_id']}/trace?limit=1&as_of_sequence=0"
                assert value["as_of_sequence"] == 0 and value["events"] == []
                assert snapshot["stored_state"] == ("claimed" if blocked == "unacked" else "delivered")
                if blocked == "wrong-binding":
                    snapshot["recipient_session_ref"] = "ses_other"
                elif blocked == "missing":
                    value["delivery_snapshots"] = []
                elif blocked == "contradictory":
                    snapshot["state"] = "pending"
                elif blocked in ("pending", "expired-lease"):
                    snapshot.update(state="pending", stored_state="claimed" if blocked == "expired-lease" else "pending",
                                    attempts=int(blocked == "expired-lease"), delivered_at=None)
                payload = json.dumps(value).encode()
            observation = {"path": self.path, "body": body, "status": response.status_code}
            if (negative_251 or successor_reload) and body and body.get("operation") == "poll" and response.is_success:
                observation["wake"] = response.json()["wake"]
            if successor_reload and body and body.get("operation") == "enroll":
                observation["detail"] = response.json().get("detail")
            calls.append(observation)
            if self.path == "/relay/deliveries/ack":
                observation["response"] = response.json()
                ack_finished.set()
                if delay_ack:
                    # The real API has committed. Hold only its reply until Node aborts.
                    assert ack_aborted.wait(timeout=5), "ACK transport did not abort"
            self.send_response(response.status_code)
            self.send_header("Content-Length", str(len(payload)))
            if hint := response.headers.get("Pallium-OpenCode-Wake-Input"):
                self.send_header("Pallium-OpenCode-Wake-Input", hint)
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                if self.path != "/relay/deliveries/ack":
                    raise

        do_GET = do_POST = forward

    server = ThreadingHTTPServer(("127.0.0.1", 0), HTTP)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    program = tmp_path / "history.mjs"
    program.write_text(r"""import assert from 'node:assert/strict';
import {writeFileSync,mkdirSync} from 'node:fs';
import fsPromises from 'node:fs/promises';
import path from 'node:path';
import childProcess from 'node:child_process';
import {syncBuiltinESMExports} from 'node:module';
const originalSpawn=childProcess.spawn;
childProcess.spawn=(command,args,options)=>{
 assert.equal(command,'git','no CLI discovery or service autostart');
 return originalSpawn(command,args,options);
};
for(const name of ['exec','execFile','spawnSync','execSync','execFileSync']){
 childProcess[name]=()=>assert.fail('no CLI discovery or service autostart');
}
syncBuiltinESMExports();
 const mode=process.env.HISTORY_CASE,cwd=process.env.HISTORY_DIRECTORY,id='ses_history_wake';
 const host267=process.env.HISTORY_VERSION==='2.6.7', delivers=process.env.HISTORY_DELIVERS==='1';
 const blocked=process.env.HISTORY_BLOCKED;
 const outside266=mode.startsWith('r266-');
 const orderedDrain=outside266||host267&&mode==='o-251-outside';
 const successorReload=mode.startsWith('r251-')||outside266;
 const outsideStock=mode.startsWith('r251-o-')||outside266;
 const lateContext=mode==='r266-disappear'||mode==='r266-reappear';
 const earlierIdle='msg_earlier_idle', laterIdle='msg_terminal_history';
if(mode==='legacy-abort')Object.defineProperty(AbortSignal,'any',{value:undefined});
const origin='http://localhost:'+process.env.PALLIUM_PORT, hooks={},native=[],prompts=[],logs=[];
 let tick,cleanup,compacted=false,historyReads=0,waits=0,exactReads=0;
 let ackReads=0;
let targetLookups=0;
let corroborations=0,replaced=false,retired=false,moved=false,emit;
let releasePage;
const heldPage=new Promise(resolve=>{releasePage=resolve});
let pageHeld=false,responseHeld=false,contextHeld=false,expireProof;
 let proofCommitted=false, finalContextRead=false, registrationHeld=false, registrationReleased=false;
 let lateContextObserved=false;
 const moveEvent=mode==='r251-o-move-event', revertEvent=mode==='r251-o-revert-event';
  let plainEnrollments=0, releasePlain;
 const heldPlain=new Promise(resolve=>{releasePlain=resolve});
const originalRead=fsPromises.readFile;
if(moveEvent||revertEvent){
 fsPromises.readFile=async(name,...args)=>{
  const value=await originalRead(name,...args);
  if(name===serviceFile&&finalContextRead&&(!revertEvent||proofCommitted)&&!registrationHeld){
   registrationHeld=true;
   await heldPage;
   registrationReleased=true;
  }
  return value;
 };
 syncBuiltinESMExports();
}
if(mode==='r251-context-timeout'){
 const schedule=globalThis.setTimeout;
 globalThis.setTimeout=(callback,ms,...args)=>{
  if(ms===18000&&replaced){
   expireProof=callback;
   return {unref(){}};
  }
  return schedule(callback,ms,...args);
 };
}
globalThis.setInterval=fn=>{tick=fn;return{unref(){}}};
globalThis.clearInterval=()=>{};
const turn=()=>new Promise(resolve=>setImmediate(resolve));
const until=async check=>{const end=Date.now()+10000;while(!check()){
 assert.ok(Date.now()<end,JSON.stringify(logs));await new Promise(r=>setTimeout(r,5));}await turn();};
 const calls=[],dispatched=[],enrollRequests=[],originalFetch=globalThis.fetch;
 const latePoll=mode==='o-late-poll';
 let firstTerminalReads, stalePollHeld=false, settledPollSeen=false, releaseStalePoll;
 const stalePollRelease=new Promise(resolve=>{releaseStalePoll=resolve});
 let ackAbortNotice;
 const formerWriters=new Set();
globalThis.fetch=async(input,options)=>{
 const url=new URL(input?.url??input);
  assert.ok([origin,origin.replace('localhost','127.0.0.1')].includes(url.origin));
   const body=options?.body?JSON.parse(options.body):null;
   if(url.pathname.startsWith('/relay/opencode/wake')&&body)dispatched.push(body);
    if((mode==='r251-o-success'||outside266)&&replaced&&url.pathname==='/relay/opencode/wake/wait'){
    // The positive control must exercise the cached wake without receiving a hint.
    return new Promise((_,reject)=>options.signal.addEventListener('abort',
     ()=>reject(options.signal.reason),{once:true}));
   }
 if(replaced&&mode==='r251-context-timeout'&&options?.body){
   if(body?.operation==='enroll')enrollRequests.push(body);
 }
  if(url.pathname.endsWith('/message')){
   assert.equal(url.search,'?limit=200&order=desc');
    if(replaced&&['r251-dispose','r251-peer','r251-o-peer'].includes(mode)&&!pageHeld){
    pageHeld=true;
    await heldPage;
   }
  await publishHistory();
 }
 if(url.pathname.includes('/message/')){
  assert.equal(decodeURIComponent(url.pathname.split('/message/')[1]),native[0].id);
  exactReads++;
   const exact=['o-exact-404','r251-o-missing'].includes(mode)?null:structuredClone(native[0]);
   if(mode==='o-exact-wrong')exact.metadata.generation++;
   if(mode==='r251-o-queued')exact.type='inbox';
  await originalFetch(origin+'/fixture/exact',{method:'POST',body:JSON.stringify(exact)});
 }
    const plain = revertEvent&&replaced&&body?.operation==='enroll'&&!body.terminal_message_id
     ? ++plainEnrollments : 0;
      if(process.env.HISTORY_DELAY_ACK==='1'&&url.pathname==='/relay/deliveries/ack'){
       options.signal.addEventListener('abort',()=>{
        ackAbortNotice=originalFetch(origin+'/fixture/ack-aborted',{method:'POST'});
       },{once:true});
      }
       if(body?.operation==='terminal'&&firstTerminalReads===undefined){
        firstTerminalReads=exactReads;
        if(latePoll){
         // Take the poll snapshot before the terminal can reach Relay.
         await until(()=>{if(!stalePollHeld)tick();return stalePollHeld;});
        }
       }
      const request=originalFetch(input,options);
     const formerWriter=successorReload&&!replaced&&['enroll','poll'].includes(body?.operation);
     if(formerWriter)formerWriters.add(request);
     let response;
     try{response=await request}
     finally{if(formerWriter)formerWriters.delete(request)}
     if(url.pathname.endsWith('/trace')){
      if(!ackReads)assert.equal(exactReads,1,'ACK proof precedes the second exact host read');
      ackReads++;
     }
      if(latePoll&&body?.operation==='poll'&&firstTerminalReads!==undefined){
       assert.ok(response.ok);
       const {wake}=await response.clone().json();
       if(!stalePollHeld){
        assert.equal(wake?.admitted,true);
        assert.equal(wake.terminal,false);
        assert.equal(wake.native_input_id,native[0].id);
        assert.equal(wake.delivery_id,native[0].metadata.delivery_id);
        stalePollHeld=true;
        await stalePollRelease;
       }else{
        assert.equal(wake,null);
        settledPollSeen=true;
       }
      }
     if(plain===1)await heldPlain;
    if(replaced&&body?.operation==='enroll'&&body.terminal_message_id&&response.ok)proofCommitted=true;
   const header='Pallium-OpenCode-Wake-Input', heldInput=response.headers.get(header);
    if(heldInput&&['r251-no-hint','r251-bad-hint','r251-o-no-hint','r251-o-bad-hint','r266-no-hint','r266-bad-hint'].includes(mode)){
    const headers=new Headers(response.headers);
     if(mode.endsWith('-no-hint'))headers.delete(header);
    else headers.set(header,'msg_wrong_endpoint');
    response=new Response(response.body,{status:response.status,headers});
   }
   if(['r251-late-response','r251-o-late'].includes(mode)&&replaced&&body?.terminal_message_id&&body.operation==='enroll'&&response.ok){
   responseHeld=true;
   await heldPage;
  }
    calls.push({body,status:response.status,heldInput,detail:successorReload&&body?.operation==='enroll'&&response.status===409?
   (await response.clone().json()).detail:null});
 return response;
};
const terminals=()=>calls.filter(c=>c.body?.operation==='terminal'&&c.status===200);
 const nativeGet=async({sessionID})=>{
  if(sessionID===id)targetLookups++;
  return {id:mode==='native-delete'&&historyReads?'ses_other':sessionID,
  location:{directory:(moved||mode==='native-move'&&historyReads||mode==='native-final-move'&&historyReads>=2||
   mode==='r251-o-final-move'&&exactReads===2)?cwd+'/moved':cwd},
   revert:(mode==='native-revert'||mode==='o-revert')&&historyReads||['r251-revert','r251-o-revert'].includes(mode)&&replaced?{}:null};
 };
 const tickStartsTargetPoll=()=>{
  const before=targetLookups;
  tick();
  // poll() enters native ownership synchronously, before its first await or Git lookup.
  return targetLookups>before;
 };
const history=async args=>{
 historyReads++;
 if(mode==='error')throw Error('isolated range error');
 const anchor=structuredClone(native[0]);
 let data=structuredClone(native.slice(1));
 if(mode==='empty')data=[];
 if(mode==='missing-anchor')return{data:[...data].reverse(),cursor:{previous:'p',next:'n'}};
 if(mode==='wrong-id')anchor.id='msg_wrong';
 if(mode==='wrong-text')anchor.text='wrong';
 if(mode==='wrong-marker')anchor.metadata.pallium_relay_wake=false;
 if(mode==='wrong-generation')anchor.metadata.generation++;
 if(mode==='wrong-delivery')anchor.metadata.delivery_id='relay-delivery-'+'0'.repeat(32);
 if(mode==='duplicate')data.unshift({...data[0]});
 if(mode==='competing-user')data.unshift({type:'user',id:'msg_competitor',text:'ordinary'});
 if(mode==='invalid-first-idle')data.unshift({type:'idle',id:'msg_invalid',outcome:'unknown'});
  if((mode==='changed-prefix'||mode==='251-changed-prefix')&&historyReads%2===0)data[0].text='changed';
 if(mode==='changed-idle'&&historyReads%2===0)data.at(-1).id='msg_other_idle';
 if(mode==='reordered'&&historyReads%2===0)data.reverse();
 if(mode==='unknown-type')data[0].type='unknown';
 if(mode==='invalid-record-id')data[0].id='invalid';
 if(mode==='missing-idle')data=data.filter(row=>row.type!=='idle');
 // Keep the page full (anchor still outside it) while it holds no idle.
 if(mode==='o-no-idle')data=data.map(row=>row.type==='idle'?{type:'synthetic',id:row.id,text:'no idle'}:row);
 if(mode==='o-changed'&&historyReads>=4)data.at(-1).id='msg_other_idle';
  if(mode==='o-duplicate')data[0]={...data[1]};
  if(blocked==='marker')data[0].metadata={pallium_relay_wake:true};
  if(mode==='r251-stale'){anchor.metadata.generation++;anchor.id=anchor.id.replace(/_\d+$/,`_${anchor.metadata.generation}`)}
  if(mode==='r251-duplicate')data.unshift(structuredClone(anchor));
  if(mode==='r251-intervening')data.unshift({type:'user',id:'msg_competitor',text:'another input'});
  if(mode==='r251-no-idle')data=data.filter(m=>m.type!=='idle');
    if(outsideStock||mode==='r251-outside'){
     if(['r251-outside','r251-o-no-idle'].includes(mode))data[data.length-1]={type:'synthetic',id:'msg_no_idle'};
     if(mode==='r251-o-short')data.shift();
     if(['r251-o-changed','r266-prefix'].includes(mode)&&exactReads===2)data[0].text='changed';
     if(mode==='r266-malformed')data.find(row=>row.id===earlierIdle).outcome='unknown';
     if(mode==='r266-in-page'){
      data.shift();
      data.unshift(anchor);
     }
    return {data:data.reverse(),cursor:{previous:'p',next:'n'}};
   }
  if(mode==='r251-changed'&&historyReads%2===0)data[0].text='changed';
 if(mode==='o-partial')return{data:[anchor,...data].reverse().slice(0,199),cursor:{previous:'p',next:'n'}};
 if(mode==='empty-page')return{data:[],cursor:{previous:null,next:null}};
 if(mode==='backend-close'&&historyReads===1)await fetch(origin+'/fixture/close',{method:'POST'});
 if(mode==='oversize')return{data:Array.from({length:201},(_,n)=>({type:'synthetic',id:'msg_over_'+n})),cursor:{previous:'p',next:'n'}};
 return{data:[anchor,...data].reverse().slice(0,200),
  cursor:mode==='missing-continuation'?{}:{previous:mode==='malformed-cursor'?42:'p',next:'n'}};
};
const serviceFile=path.join(process.env.XDG_STATE_HOME,'opencode','service.json');
mkdirSync(path.dirname(serviceFile),{recursive:true});
const service={id:'isolated-registration',pid:mode==='wrong-pid'?process.pid+1:process.pid,
 version:mode==='unsupported'?'2.4.2':process.env.HISTORY_VERSION,url:origin.replace('localhost','127.0.0.1'),password:'isolated-auth'};
if(mode==='no-auth')delete service.password;
if(mode==='remote-url')service.url='http://192.0.2.1:12345';
if(mode==='url-auth')service.url='http://user:password@localhost:12345';
if(mode==='url-path')service.url=origin+'/other';
if(mode==='url-query')service.url=origin+'?other=1';
if(mode==='array-url')service.url=[service.url];
if(mode!=='no-registration')writeFileSync(serviceFile,JSON.stringify(service));
if(mode==='malformed-registration')writeFileSync(serviceFile,'{broken');
if(mode==='oversize-registration')writeFileSync(serviceFile,JSON.stringify({...service,padding:'x'.repeat(17000)}));
await originalFetch(origin+'/fixture/pid',{method:'POST',body:JSON.stringify({pid:process.pid})});
const publishHistory=async()=>{
 const page=await history();
 await originalFetch(origin+'/fixture/history',{method:'POST',body:JSON.stringify(page)});
 if(mode==='registration-replaced')writeFileSync(serviceFile,JSON.stringify({...service,id:'replacement'}));
};
const session={
 hook:async(name,fn)=>{hooks[name]=fn;return{dispose(){}}},
  get:nativeGet,context:async()=>{
  if(!compacted)return native;
   if(successorReload&&!replaced||mode==='r251-context')return native;
  if(mode==='r251-context-timeout'){
   if(!contextHeld){contextHeld=true;await heldPage}
   return native;
  }
  if(mode==='r251-context-failed')throw new Error('isolated rejected context');
  if(mode==='r251-context-invalid')return {data:[null]};
  if(mode==='r251-visible')return native.filter(m=>m.type!=='idle');
   const result=native.slice(1).map(row=>({...row}));
    if(outsideStock&&exactReads===2&&historyReads===3)finalContextRead=true;
    if(orderedDrain){
     if(lateContext&&proofCommitted)lateContextObserved=true;
     const earlier=result.find(row=>row.id===earlierIdle);
     if(mode==='r266-type')earlier.type='system';
     if(mode==='r266-outcome')earlier.outcome='failed';
     if(mode==='r266-duplicate')result.push({...earlier});
     if(mode==='r266-order')return result.reverse();
     if(mode==='r266-first'||['r266-type','r266-outcome','r266-duplicate'].includes(mode)||
        mode==='r266-swap'&&exactReads===2||mode==='r266-reappear'&&proofCommitted)return result;
     return result.filter(row=>row.id!==earlierIdle&&
      (!(mode==='r266-absent'||mode==='r266-disappear'&&proofCommitted)||row.id!==laterIdle));
    }
   if(['native-idle-missing','r251-o-uncorroborated'].includes(mode))return result.filter(row=>row.type!=='idle');
  if(mode==='native-idle-outcome'&&++corroborations>1)result.at(-1).outcome='failed';
  if(mode==='r251-idle-changed'&&++corroborations>=3)result.at(-1).outcome='failed';
  return result;
 },
 prompt:async args=>{
  prompts.push(args);assert.ok(prompts.length<=(delivers?2:1),'failed proof must never replay');
  assert.equal(new Set(prompts.map(p=>p.id)).size,prompts.length);
  native.push({type:'user',id:args.id,text:args.text,metadata:args.metadata});
  await hooks.prompt({sessionID:id,messageID:args.id,prompt:{text:args.text},metadata:args.metadata});
  const user={id:args.id,role:'user',content:[{type:'text',text:args.text}],metadata:args.metadata};
  await hooks.context({sessionID:id,messages:[user]});
  assert.match(user.content.at(-1).text,prompts.length===1?/HISTORY_PAYLOAD_שלום_界/:/HISTORY_SUCCESSOR_界/);
  return{id:args.id};
 },
 wait:async()=>{
  waits++;
  if(delivers&&prompts.length===2&&!native.some(m=>m.id==='msg_terminal_successor'))
   native.push({type:'idle',id:'msg_terminal_successor',outcome:'succeeded'});
  if(!prompts.length||compacted)return;
   if(host267)native.push({type:'compaction',id:'msg_compaction'});
   const length=['199','200','201'].includes(mode)?Number(mode)-1:
     outsideStock||mode==='r251-outside'||mode.startsWith('o-')&&mode!=='o-in-page'?200:3;
   for(let n=host267?1:0;n<length-(orderedDrain?3:1);n++)native.push({type:'synthetic',id:'msg_range_'+n,text:'界_'+n});
   if(orderedDrain)native.push({type:'idle',id:earlierIdle,outcome:'succeeded'},
    {type:'user',id:'msg_ordinary',text:'later input'});
   native.push({type:'idle',id:laterIdle,outcome:['failed','interrupted'].includes(mode)?mode:'succeeded'});
  compacted=true;
 },interrupt:async()=>assert.fail('no interrupt'),
};
const successorDelivered=()=>until(()=>{tick();
 return prompts.length===2&&terminals().some(c=>c.body.native_input_id===prompts[1].id);});
const ctx={location:{directory:cwd},app:{log:entry=>logs.push(entry.message)},session,
 event:{subscribe:async function*({signal}){
  while(!signal.aborted){
   const event=await new Promise(resolve=>{emit=resolve;signal.addEventListener('abort',()=>resolve(null),{once:true})});
   if(event)yield event;
  }
 }}};
await (async()=>{
try{
 const {default:production}=await import(process.env.HISTORY_PLUGIN);
 cleanup=await production.setup(ctx);
 await until(()=>calls.some(c=>c.body?.operation==='enroll'&&c.status===200));
 // A fetch response can be visible before the plugin consumes its hint body.
 await until(()=>calls.some(c=>c.body?.wait_token&&c.status===200));
  await until(()=>{if(!successorReload||!compacted)tick();return compacted});
  await until(()=>calls.some(c=>c.body?.operation==='admitted'&&c.status===200));
   if(successorReload){
   const enrolled=calls.find(c=>c.body?.operation==='enroll'&&c.status===200).body.owner_id;
    await until(()=>calls.some(c=>c.body?.operation==='terminal'&&c.status===503));
    // Aborting fetch in cleanup does not stop a writer already dispatched to Relay.
    await until(()=>formerWriters.size===0);
   await cleanup();
   await originalFetch(origin+'/fixture/reload',{method:'POST',body:JSON.stringify({owner:enrolled})});
   replaced=true;
   cleanup=await production.setup(ctx);
    const rival=()=>calls.find(c=>c.body?.operation==='enroll'&&c.body.owner_id!==enrolled&&c.status===409);
    const proofs=()=>calls.filter(c=>c.body?.operation==='enroll'&&c.body.owner_id!==enrolled&&c.body.terminal_message_id);
     if(revertEvent){
      await until(()=>plainEnrollments===1);
      const lookupsBeforeRestore=targetLookups;
      emit({type:'session.created',data:{sessionID:id}});
      await until(()=>targetLookups===lookupsBeforeRestore+3);
      await turn();
      assert.equal(plainEnrollments,1,'ordinary enrollment is single-flight before proof');
      releasePlain();
    }
   await until(rival);
   const expected=mode==='r251-live-owner'?'OpenCode endpoint already has a live native owner':
    mode==='r251-generic'?'different conflict':'OpenCode wake custody is unresolved';
    assert.equal(rival().detail,expected);
    assert.equal(rival().heldInput,expected==='OpenCode wake custody is unresolved'?native[0].id:null);
   if(mode==='r251-context-timeout'){
    await until(()=>contextHeld&&expireProof);
    expireProof();
    emit({type:'session.idle',data:{sessionID:id}});
    await turn();
    assert.equal(enrollRequests.length,1,'idle must not enroll while the timed-out context call is pending');
    releasePage();
    await turn();
    assert.equal(enrollRequests.length,1,'late context proof must not write after its deadline');
    emit({type:'session.idle',data:{sessionID:id}});
   }
    if(['r251-late-response','r251-o-late'].includes(mode)){
    await until(()=>responseHeld);
    moved=true;
    releasePage();
   }
    if(['r251-dispose','r251-peer','r251-o-peer'].includes(mode)){
    await until(()=>pageHeld);
     if(mode!=='r251-dispose'){
     await originalFetch(origin+'/fixture/peer',{method:'POST',body:'{}'});
     emit({type:'session.idle',data:{sessionID:id}});
     await turn();
     emit({type:'session.created',data:{sessionID:'ses_peer'}});
     await until(()=>calls.some(c=>c.body?.session_ref==='ses_peer'&&c.body.operation==='enroll'&&c.status===200));
     assert.equal(proofs().length,0);
     assert.equal(calls.filter(c=>c.body?.operation==='enroll'&&c.body.session_ref===id&&c.body.owner_id===rival().body.owner_id).length,1);
    }else{
     await cleanup();
     retired=true;
    }
     releasePage();
    }
    if(moveEvent||revertEvent){
     await until(()=>registrationHeld);
     const before=dispatched.filter(c=>c.operation==='enroll').length;
     emit(moveEvent
      ? {type:'session.moved',data:{sessionID:id},location:{directory:cwd+'/moved'}}
      : {type:'session.revert.staged',data:{sessionID:id}});
     await turn();
     emit({type:'session.idle',data:{sessionID:id}});
     await turn();
     assert.equal(dispatched.filter(c=>c.operation==='enroll').length,before);
     releasePage();
     await until(()=>registrationReleased);
    }
     const positives=['r251-context','r251-peer','r251-context-timeout','r251-o-success','r251-o-peer','r266-first','r266-later'];
      if(blocked==='wrong-binding')await until(()=>logs.some(line=>line.includes('stock successor proof unavailable')));
      else if(positives.includes(mode))await until(()=>proofs().length===1);
    else if(lateContext)await until(()=>lateContextObserved);
    else if(mode==='r251-stale'&&!host267)await until(()=>proofs().length===1&&proofs()[0].status===409);
   else if(!['r251-context-failed','r251-context-invalid','r251-visible','r251-live-owner','r251-generic'].includes(mode))
    await until(()=>logs.some(line=>line.includes('stock successor proof unavailable')));
    else if(mode==='r251-context-failed')await until(()=>logs.some(line=>line.includes('successor proof deferred')));
   await turn();
    const twoReads=['r251-o-success','r251-o-changed','r251-o-final-move','r251-o-late','r251-o-peer',
      'r251-o-move-event','r251-o-revert-event','r266-first','r266-later','r266-prefix','r266-swap',
      'r266-disappear','r266-reappear'];
     const oneRead=['r251-outside','r251-o-missing','r251-o-queued','r251-o-no-idle','r251-o-uncorroborated',
      'r266-absent','r266-type','r266-outcome','r266-duplicate','r266-malformed','r266-order'];
     assert.equal(exactReads,blocked==='wrong-binding'?1:twoReads.includes(mode)?2:oneRead.includes(mode)?1:0);
    if(!delivers)assert.equal(prompts.length,1);
    if(moveEvent)assert.ok(!dispatched.some(body=>body.operation==='enroll'&&body.terminal_message_id),
     'observed move prevents proof submission');
    if(positives.includes(mode)&&!blocked){
    const [proof]=proofs();
     assert.equal(proof.status,200);
      assert.equal(proof.body.terminal_message_id,mode==='r266-first'?earlierIdle:laterIdle);
      if(outside266)await until(()=>dispatched.some(body=>body.owner_id===rival().body.owner_id&&body.wait_token));
     if(mode==='r251-o-success'){
      await until(()=>dispatched.some(body=>body.owner_id===rival().body.owner_id&&body.wait_token));
      assert.equal(tickStartsTargetPoll(),true,'the adopted wake starts a poll without a hint');
     }
     } else if(lateContext||['r251-late-response','r251-o-late','r251-o-revert-event'].includes(mode)){
     assert.equal(proofs().length,1);
     assert.equal(proofs()[0].status,200);
      moved=false; // Restore ownership without a hint or lifecycle retry.
      assert.equal(tickStartsTargetPoll(),false,'the rejected wake does not start a poll');
     await turn();
     assert.ok(!dispatched.some(body=>body.owner_id===rival().body.owner_id&&
      (body.wait_token||body.operation==='poll')), 'no stale token or poll dispatched');
     if(revertEvent){
      emit({type:'session.created',data:{sessionID:id}});
      await until(()=>dispatched.some(body=>body.owner_id===rival().body.owner_id&&body.wait_token));
       assert.equal(plainEnrollments,2,'fresh enrollment is accepted after the event');
     }
     } else if(mode!=='r251-stale'||host267){
      assert.equal(proofs().length,0);
      if(outside266)assert.ok(!dispatched.some(body=>body.operation==='enroll'&&body.terminal_message_id));
     }
    assert.ok(proofs().every(proof=>proof.heldInput===null));
   if(['r251-context','r251-context-failed','r251-context-invalid','r251-visible','r251-revert','r251-live-owner','r251-generic','r251-context-timeout'].includes(mode))
    assert.equal(historyReads,0);
   if(delivers)await successorDelivered();
    writeFileSync(process.env.HISTORY_REPORT,JSON.stringify({historyReads,exactReads,ackReads,prompts,proofs:proofs(),logs}));
   return;
  }
 await until(()=>logs.some(l=>l.includes('wake deferred'))||waits>0);
 // Reload during a granted, unsettled wake: no handoff; the successor's enrollment is deferred.
 if(mode==='reload'){await cleanup();cleanup=await production.setup(ctx);
  await until(()=>calls.some(c=>c.body?.operation==='enroll'&&c.status===409));}
 // Close during a granted, unsettled wake is deferred, so the wake still settles.
 const positive=process.env.HISTORY_POSITIVE==='1';
 // Explicit ticks run actual plugin polls; no ordinary prompt or receipt mutation.
 for(let n=0;n<4&&!terminals().length;n++){
  tick();await new Promise(resolve=>setTimeout(resolve,50));
 }
 if(mode==='timeout'||mode==='251-changed-prefix')
  await until(()=>logs.some(line=>line.includes('stock history proof unavailable')));
 if(mode==='registration-replaced'){
  const refusals=()=>logs.filter(line=>line.includes('stock history proof unavailable')).length;
  await until(()=>{tick();return refusals()>=2||terminals().length>0});
  assert.equal(historyReads,1,'later polls must refuse the replacement before reading history');
 }
    if(blocked)await until(()=>logs.some(line=>line.includes('stock history proof unavailable')));
   if(delivers)await successorDelivered();
  else if(positive)await until(()=>terminals().length===1);
  else assert.equal(terminals().length,0,JSON.stringify(calls));
  if(latePoll){
   releaseStalePoll();
   // The binding permits only one poll in flight. The next poll observes settled custody.
   await until(()=>{if(!settledPollSeen)tick();return settledPollSeen;});
   assert.equal(dispatched.filter(body=>body.operation==='terminal').length,1);
  }
  if(!delivers)assert.equal(prompts.length,1);
  if(process.env.HISTORY_DELAY_ACK==='1'){
   assert.ok(ackAbortNotice,'ACK response was held beyond the caller deadline');
   assert.equal((await ackAbortNotice).status,200);
  }
  writeFileSync(process.env.HISTORY_REPORT,JSON.stringify({historyReads,exactReads,firstTerminalReads,ackReads,waits,prompts,terminals:terminals(),logs}));
  }finally{releasePage();releasePlain();releaseStalePoll();if(!retired)await cleanup?.()}
})();
""", encoding="utf-8")
    root = Path(__file__).resolve().parents[1]
    env = {key: value for key, value in os.environ.items()
           if key.upper() in {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC"}}
    for key in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
                "XDG_STATE_HOME", "TEMP", "TMP"):
        directory = tmp_path / key.lower()
        directory.mkdir()
        env[key] = str(directory)
    env.update(PALLIUM_PORT=str(server.server_port), HISTORY_CASE=case, HISTORY_DIRECTORY=str(workspace),
               HISTORY_PLUGIN=(root / "integrations/opencode/.opencode/plugins/pallium-v2.mjs").as_uri(),
               HISTORY_REPORT=str(tmp_path / "report.json"), HISTORY_VERSION=version,
               HISTORY_POSITIVE=str(int(positive)), HISTORY_DELAY_ACK=str(int(delay_ack)),
                HISTORY_DELIVERS=str(int(delivers)), HISTORY_BLOCKED=blocked)
    try:
        result = subprocess.run([shutil.which("node") or "node", str(program)], cwd=workspace, env=env,
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        (tmp_path / "caller.log").write_text(result.stdout + result.stderr, encoding="utf-8")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not former_writes_after_lapse
        assert not any(row["path"] == "/fixture/redirect-must-not-arrive" for row in calls)
        assert ack_finished.wait(timeout=5), "no completed public ACK at the HTTP bridge"
        delivered, = client.get("/relay/messages/" + sent["message_id"], params=SCOPE).json()["deliveries"]
        assert (delivered["state"], delivered["attempts"]) == ("claimed" if blocked == "unacked" else "delivered", 1)
        acknowledged = [delivered["delivery_id"]]
        if delivers:
            next_delivery, = client.get("/relay/messages/" + successor[0]["message_id"], params=SCOPE).json()["deliveries"]
            assert (next_delivery["state"], next_delivery["attempts"]) == ("delivered", 1)
            acknowledged.append(next_delivery["delivery_id"])
        assert ack_requests == acknowledged, "one public ACK for each delivery"
        ack, *_ = [row for row in calls if row["path"] == "/relay/deliveries/ack"]
        if blocked != "unacked":
            assert ack["status"] == 200
            assert ack["response"]["delivery_id"] == delivered["delivery_id"]
            assert ack["response"]["state"] == "delivered"
            assert ack["response"]["already_delivered"] is False
        terminals = [row for row in calls if (row["body"] or {}).get("operation") == "terminal" and row["status"] == 200]
        assert len(terminals) == int(positive) + int(delivers)
        report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
        if blocked:
            next_delivery, = client.get("/relay/messages/" + successor[0]["message_id"], params=SCOPE).json()["deliveries"]
            assert (next_delivery["state"], next_delivery["attempts"]) == ("pending", 0)
            assert len(report["prompts"]) == 1
            assert (report["ackReads"] > 0) == (blocked != "marker")
        if successor_reload and (blocked or case not in ("r251-context", "r251-peer", "r251-context-timeout",
                                                         "r251-o-success", "r251-o-peer", "r266-first", "r266-later")):
            next_sent, = successor
            next_delivery, = client.get("/relay/messages/" + next_sent["message_id"], params=SCOPE).json()["deliveries"]
            assert (next_delivery["state"], next_delivery["attempts"]) == ("pending", 0)
            with sqlite3.connect((tmp_path / "test-relay.db").as_uri() + "?mode=ro", uri=True) as db:
                held = db.execute("SELECT owner_id, issued, admitted, terminal FROM relay_opencode_wakes").fetchone()
            if case in ("r251-late-response", "r251-o-late", "r251-o-revert-event", "r266-disappear", "r266-reappear"):
                proof, = report["proofs"]
                assert any((row["body"] or {}).get("operation") == "detach"
                           and row["body"]["owner_id"] == proof["body"]["owner_id"]
                           and row["status"] == 200 for row in calls)
                assert held == (None, 1, 1, 1)  # normal disposal released the committed owner
            else:
                assert held == (old_owner, 1, 1, 0)
        if negative_251:
            original, = [row["body"] for row in calls if row["status"] == 200
                         and (row["body"] or {}).get("operation") == "admitted"]
            held = [row["body"] for row in calls if (row["body"] or {}).get("operation") == "terminal"]
            assert not held
            assert report["historyReads"] >= (2 if case == "251-changed-prefix" else 1), report
            assert report["exactReads"] == 0, report
            next_sent, = successor
            next_delivery, = client.get("/relay/messages/" + next_sent["message_id"], params=SCOPE).json()["deliveries"]
            assert (next_delivery["state"], next_delivery["attempts"]) == ("pending", 0)
            wake = [row["wake"] for row in calls if row.get("wake")][-1]
            assert wake["admitted"] is True and wake["terminal"] is False
            assert all(wake[key] == original[key] for key in ("delivery_id", "generation", "native_input_id"))
        if case in ("o-success", "o-244", "o-late-poll") or delivers and case == "o-251-outside":
            assert report["firstTerminalReads"] == 2, report  # Exact read before the page, in both proofs.
        if delivers and case in ("o-251-outside", "r266-later"):
            assert report["ackReads"] == 1
        elif case == "o-no-idle":
            assert report["exactReads"] >= 1, report  # Reached the outside-page guard, which holds.
        elif not case.startswith(("o-", "r251-", "r266-")):
            assert report["exactReads"] == 0, report  # In-page and 2.4.3 behavior never read outside the page.
        if case in ("backend-close", "terminal-close"):
            closes = [row for row in calls if row["path"] == "/fixture/close"]
            assert closes and all(row["status"] == 409 for row in closes)
        if delivers:
            assert terminals.pop()["body"]["terminal_message_id"] == "msg_terminal_successor"
        if terminals:
            assert terminals[0]["body"]["terminal_message_id"] == "msg_terminal_history"
            assert terminals[0]["body"]["delivery_id"] == delivered["delivery_id"]
            assert terminals[0]["body"]["native_input_id"] == report["prompts"][0]["id"]
    finally:
        server.shutdown()
        thread.join(timeout=10)
        server.server_close()
        assert not thread.is_alive()
