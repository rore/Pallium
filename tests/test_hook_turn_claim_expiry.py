"""Mail is not claimed for a hook that has already stopped waiting: real hook scripts, isolated service."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from storage.sqlite_schema import RelayDeliveryRecord
from tests.test_agent_relay_hooks import ROOT, _load

LATE, LATE_WAKE = 1.2, 3.4  # Longer than the 0.75 s that an ordinary hook turn waits, and the 3 s of a Claude wake.
WAKE = "Pallium Relay wake notice: new messages available. [pallium-wake:v1:" + "a" * 32 + "]"
MOVED = "git:example.test/team/moved"
HOOKS = {
    "claude-prompt": ("claude-code", "integrations/claude-code/hooks/user_prompt_submit.py"),
    "claude-stop": ("claude-code", "integrations/claude-code/hooks/stop.py"),
    "codex-prompt": ("codex", "integrations/codex/hooks/user_prompt_submit.py"),
}


@pytest.mark.parametrize("name, late, special", [
    *((name, late, None) for name in HOOKS for late in ("admission", "final-flush")),
    ("claude-prompt", "final-flush", "wake"),
    ("claude-prompt", "final-flush", "saved move"),
    ("codex-prompt", "final-flush", "saved move"),
])
def test_a_turn_that_is_too_late_for_its_hook_leaves_the_mail_pending(client, monkeypatch, tmp_path, name, late, special):
    runtime, script = HOOKS[name]
    storage = client.app.state.pallium_service._storage
    slow, answers, asked = threading.Event(), [], {"path": None}
    original_begin, original_request = storage._begin_relay_immediate, client.request

    def delay(stage):
        if stage == late and asked["path"] == "/relay/turn" and slow.is_set():
            slow.clear()
            time.sleep(LATE_WAKE if special == "wake" else LATE)

    class HTTP(BaseHTTPRequestHandler):
        def _answer(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            asked["path"] = self.path
            response = original_request(self.command, self.path, content=raw, headers={"Content-Type": "application/json"})
            if self.path == "/relay/turn":
                answers.append((response.status_code, json.loads(raw)))
            try:
                self.send_response(response.status_code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(response.content)
            except OSError:
                pass  # The hook is gone.

        do_GET = do_POST = _answer

        def log_message(self, *_args):
            pass

    @contextmanager
    def begin(*args, **kwargs):
        with original_begin(*args, **kwargs) as db:
            delay("admission")
            yield db

    monkeypatch.setattr(storage, "_begin_relay_immediate", begin)

    def after_flush(db, _context):
        if any(isinstance(row, RelayDeliveryRecord) and row.state == "claimed" for row in db.dirty):
            delay("final-flush")

    event.listen(storage._relay_session_factory, "after_flush", after_flush)
    server = ThreadingHTTPServer(("127.0.0.1", 0), HTTP)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    profile, project = tmp_path / "profile", tmp_path / "project"
    profile.mkdir()
    project.mkdir()
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("CLAUDE_CODE_", "PALLIUM_", "CODEX_"))}
    env.update({"USERPROFILE": str(profile), "HOME": str(profile), "PALLIUM_PORT": str(server.server_port),
                "PALLIUM_CLAUDE_WAKE_DIR": str(tmp_path / "wake"), "PYTHONDONTWRITEBYTECODE": "1"})
    prompts = iter(range(100))

    def run(relative=script, prompt=None):
        payload = {"cwd": str(project), "session_id": "target",
                   "prompt": prompt or f"ordinary question number {next(prompts)}",
                   "hook_event_name": "Stop" if relative.endswith("stop.py") else "UserPromptSubmit"}
        done = subprocess.run([sys.executable, str(ROOT / relative)], input=json.dumps(payload), env=env, cwd=project,
                              text=True, encoding="utf-8", capture_output=True, timeout=40)
        return done.stdout + done.stderr

    def send(text):
        sent = original_request("POST", "/relay/messages", json={
            "sender_runtime": "codex", "sender_session_ref": "sender", "recipient": mailbox["endpoint_id"],
            "payload": text, **scope})
        assert sent.status_code == 200, sent.text
        return sent.json()["message_id"]

    def delivery(message_id):
        found, = original_request("GET", f"/relay/messages/{message_id}", params=scope).json()["deliveries"]
        return found["state"], found["attempts"]

    try:
        run("/".join((*script.split("/")[:-1], "user_prompt_submit.py")))  # Only a prompt opens the mailbox.
        status, opened = answers[-1]
        assert status == 200
        scope = {"container_ref": opened["container_ref"]}
        assert original_request("POST", "/relay/turn", json={
            "runtime": "codex", "session_ref": "sender", **scope}).status_code == 200
        mailbox, = [row for row in original_request("GET", "/relay/sessions", params={
            "runtime": runtime, "session_ref": "target", **scope}).json()]

        first = send("FIRST_é")
        if special == "saved move":  # As an interrupted project switch of an earlier version left it.
            state, = (path for path in profile.rglob("target.json") if "last_confirmed" in path.read_text(encoding="utf-8"))
            state.write_text(json.dumps(json.loads(state.read_text(encoding="utf-8")) | {"relay_turn_intent": {
                "runtime": runtime, "source_container_ref": opened["container_ref"], "scope_generation": 0,
                "destination_container_ref": MOVED, "endpoint_id": mailbox["endpoint_id"]}}), encoding="utf-8")
        answers.clear()
        slow.set()
        assert "FIRST_é" not in run(prompt=WAKE if special == "wake" else None)
        deadline = time.monotonic() + 10
        while not answers and time.monotonic() < deadline:
            time.sleep(.02)
        assert not slow.is_set(), "the turn was never delayed"
        assert delivery(first) == ("pending", 0)
        assert [status for status, _ in answers] == [409]
        if special == "saved move":
            assert "relay_turn_intent" in json.loads(state.read_text(encoding="utf-8")), "the move is still to be made"

        assert "FIRST_é" in run()
        if special == "saved move":
            saved = json.loads(state.read_text(encoding="utf-8"))
            assert "relay_turn_intent" not in saved and [
                saved["last_confirmed_" + key] for key in ("container_ref", "endpoint_id", "scope_generation")
            ] == [MOVED, mailbox["endpoint_id"], 1]
            assert [body.get("max_chars") == 1 for _, body in answers] == [False, False, True], "one move, once"
        assert delivery(first) == ("delivered", 1)
        second = send("SECOND_界")
        assert "SECOND_界" in run()
        assert (delivery(first), delivery(second)) == (("delivered", 1), ("delivered", 1))
    finally:
        event.remove(storage._relay_session_factory, "after_flush", after_flush)
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("runtime", ["claude-code", "codex"])
def test_only_a_turn_that_reads_mail_says_how_long_its_hook_waits(monkeypatch, runtime):
    common = _load("claim_expiry_" + runtime.replace("-", "_"), f"integrations/{runtime}/hooks/common.py")
    bodies = []

    class Answer:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read(self):
            return b"{}"

    monkeypatch.setattr(common, "_urlopen", lambda request, timeout: bodies.append(json.loads(request.data)) or Answer())

    def expiry(path="/relay/turn", deadline=None, **body):
        began = time.time() * 1000
        common.relay_request("POST", path, {"runtime": runtime, **body}, timeout=.75, deadline=deadline)
        sent = bodies.pop().get("claim_expires_at_ms")
        return None if sent is None else sent - began

    assert 740 <= expiry(max_chars=2000) <= 1000
    assert 740 <= expiry(max_chars=0) <= 1000  # No limit still reads mail.
    assert 140 <= expiry(max_chars=2000, deadline=common.HookDeadline(time.monotonic() + .2)) <= 200
    # A clock read that stalls uses up the budget. It never moves the expiry past the hook's own deadline.
    elapsed = [0.0]

    def stalled():
        elapsed[0] += .15
        return 1000 + elapsed[0]

    with monkeypatch.context() as virtual:
        virtual.setattr(common, "time", SimpleNamespace(time=stalled, monotonic=lambda: elapsed[0]))
        common.relay_request("POST", "/relay/turn", {"runtime": runtime, "max_chars": 2000}, timeout=.75,
                             deadline=common.HookDeadline(.2, clock=lambda: elapsed[0]))
    assert 1_000_150 <= bodies.pop()["claim_expires_at_ms"] <= 1_000_200
    # A saved move and a registration read no mail; an exact Codex wake already says it.
    assert expiry(max_chars=1, previous_endpoint_id="relay-session-x") is None
    assert expiry(max_chars=2000, wake_delivery_id="relay-delivery-" + "0" * 32) is None
    assert expiry(path="/relay/deliveries/ack") is None
