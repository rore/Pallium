"""The reply of a Claude wake turn reaches History, and no other unlinked reply does: real hooks, isolated service."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import uuid

import pytest

from storage.sqlite_schema import SourceItemRecord

ROOT = Path(__file__).resolve().parents[1]
WAKE = "Pallium Relay wake notice: new messages available. [pallium-wake:v1:" + "a" * 32 + "]"
QUESTION = "What does the queue do when the service restarts?"
REPLY = "It keeps every message. é"


@pytest.mark.parametrize("case, statuses, linked", [
    ("wake", [200], False),
    ("wake with mail", [200], False),
    ("ordinary", [200], True),
    ("ordinary after a wake", [200], True),
    ("lost prompt", [409], None),
    ("forgotten prompt", [409], None),
    ("moved", [409], None),
    ("forgotten and moved", [409], None),
    ("wake and moved", [409], None),
])
def test_only_the_reply_of_a_wake_turn_is_saved_without_a_link(client, tmp_path, case, statuses, linked):
    original, lose, posts = client.request, threading.Event(), []

    class HTTP(BaseHTTPRequestHandler):
        def _answer(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if lose.is_set() and self.path in {"/items", "/item-and-query"}:
                status, content = 503, b"{}"
            else:
                answer = original(self.command, self.path, content=raw, headers={"Content-Type": "application/json"})
                status, content = answer.status_code, answer.content
            if self.path == "/items":
                posts.append(status)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(content)

        do_GET = do_POST = _answer

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), HTTP)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    profile, project, other = (tmp_path / name for name in ("profile", "project", "other"))
    profile.mkdir()
    for folder in (project, other):
        subprocess.run(["git", "init", "-q", str(folder)], check=True)
        subprocess.run(["git", "-C", str(folder), "remote", "add", "origin",
                        f"https://example.test/team/{folder.name}.git"], check=True)
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("CLAUDE_CODE_", "PALLIUM_", "CODEX_"))}
    env.update({"USERPROFILE": str(profile), "HOME": str(profile), "PALLIUM_PORT": str(server.server_port),
                "PALLIUM_CLAUDE_WAKE_DIR": str(tmp_path / "wake"), "PYTHONDONTWRITEBYTECODE": "1"})

    def run(script, turn, cwd=project, **extra):
        done = subprocess.run(
            [sys.executable, str(ROOT / "integrations" / "claude-code" / "hooks" / script)], env=env, cwd=cwd,
            input=json.dumps({"cwd": str(cwd), "session_id": "target", "prompt_id": turn, **extra}),
            text=True, encoding="utf-8", capture_output=True, timeout=40)
        assert done.returncode == 0, done.stderr
        return done.stdout

    def saved():
        with client.app.state.pallium_service._storage._session_factory() as db:
            return [(row.role, row.source_turn_id, row.content, row.container_ref) for row in
                    db.query(SourceItemRecord).filter_by(thread_ref="target").order_by(SourceItemRecord.created_at)]

    try:
        turn, here = str(uuid.uuid4()), "git:example.test/team/project"
        if case == "ordinary after a wake":
            run("user_prompt_submit.py", str(uuid.uuid4()), prompt=WAKE)
        if case == "wake with mail":
            namespace = subprocess.run(
                [sys.executable, "-c", "import common; print(common.SESSION_NAMESPACE)"], env=env, text=True,
                cwd=ROOT / "integrations" / "claude-code" / "hooks", capture_output=True, check=True).stdout.strip()
            window = {"runtime": "claude-code", "session_ref": "target", "container_ref": here,
                      "session_namespace": namespace}
            assert original("POST", "/relay/turn", json={**window, "max_chars": 1}).status_code == 200
            sender = {"runtime": "claude-code", "session_ref": "sender", "container_ref": here}
            assert original("POST", "/relay/turn", json={**sender, "max_chars": 1}).status_code == 200
            mailbox, = (item["endpoint_id"] for item in original(
                "GET", "/relay/sessions", params=window).json())
            sent = original("POST", "/relay/messages", json={
                "sender_runtime": "claude-code", "sender_session_ref": "sender", "recipient": mailbox,
                "payload": "Please check the queue.", "container_ref": here})
            assert sent.status_code == 200, sent.text
        if case == "lost prompt":
            lose.set()
        shown = run("user_prompt_submit.py", turn, prompt=WAKE if "wake" in case and "after" not in case else QUESTION)
        lose.clear()
        if case == "wake with mail":
            assert "Please check the queue." in shown and "claim_attempt: 1" in shown
            status = original("GET", "/relay/messages/" + sent.json()["message_id"], params={"container_ref": here}).json()
            assert [item["state"] for item in status["deliveries"]] == ["delivered"]
        prompts = [] if case in {"wake", "wake with mail", "wake and moved", "lost prompt"} else [("user", turn, QUESTION, here)]
        assert saved() == prompts
        if "forgotten" in case:
            with client.app.state.pallium_service._storage._session_factory() as db:
                item, = db.query(SourceItemRecord).filter_by(thread_ref="target")
            assert original("POST", "/source/forget", json={"source_item_id": item.id, "reason": "asked"}).status_code == 200
        posts.clear()
        run("stop.py", turn, cwd=other if "moved" in case else project, last_assistant_message=REPLY)
        assert posts == statuses
        if linked is False:
            with client.app.state.pallium_service._storage._session_factory() as db:
                reply, = db.query(SourceItemRecord).filter_by(thread_ref="target")
            assert (reply.relay_name, reply.relay_attribution_state) == (None, "unavailable")
        replies = [row for row in saved() if row[0] == "assistant"]
        assert replies == ([] if linked is None else [("assistant", turn if linked else None, REPLY, here)])
        for container in (here, here.replace("project", "other")):
            found = original("POST", "/query", json={
                "text": "keeps every message", "limit": 10, "source_only": True,
                "container_ref": container, "visibility": "private"})
            assert found.status_code == 200, found.text
            assert (REPLY in json.dumps(found.json(), ensure_ascii=False)) is (linked is not None and container == here)
    finally:
        server.shutdown()
