"""Real stdio MCP coverage: Claude's tools follow the session that is open now, not the one at launch."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

pytest.importorskip("mcp")
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


@pytest.mark.skipif(sys.platform not in ("win32", "linux"), reason="no process list to look past a launcher")
def test_address_and_receive_follow_clear_through_a_launcher(tmp_path) -> None:
    asked: list[tuple[str, str]] = []

    class Relay(BaseHTTPRequestHandler):
        def answer(self, body) -> None:
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            session = parse_qs(urlparse(self.path).query)["session_ref"][0]
            asked.append(("address", session))
            self.answer([{"endpoint_id": "relay-session-" + "a" * 32, "runtime": "claude-code", "session_ref": session, "alias": None}])

        def do_POST(self) -> None:  # noqa: N802
            asked.append(("receive", json.loads(self.rfile.read(int(self.headers["content-length"])))["session_ref"]))
            self.answer({"deliveries": []})

        def log_message(self, *_args) -> None:
            return

    record = tmp_path / "sessions" / f"{os.getpid()}.json"  # this test is the Claude process
    record.parent.mkdir()

    def open_session(session: str) -> None:
        record.write_text(json.dumps({"pid": os.getpid(), "sessionId": session, "messagingSocketPath": "own"}), encoding="utf-8")

    relay = HTTPServer(("127.0.0.1", 0), Relay)
    threading.Thread(target=relay.serve_forever, daemon=True).start()
    root = str(Path(__file__).parents[1])
    env = {key: value for key, value in os.environ.items() if not key.startswith("PALLIUM_")} | {
        "PYTHONPATH": os.pathsep.join(filter(None, (root, os.environ.get("PYTHONPATH")))),
        "PALLIUM_BASE_URL": f"http://127.0.0.1:{relay.server_port}", "PALLIUM_MCP_TRANSPORT": "stdio",
        "PALLIUM_AGENT_REF": "claude-code", "PALLIUM_CONTAINER_REF": "project",
        "CLAUDE_CONFIG_DIR": str(tmp_path), "CLAUDE_CODE_SESSION_ID": "launched", "CLAUDE_CODE_MESSAGING_SOCKET": "own",
    }
    launcher = "import subprocess, sys; sys.exit(subprocess.call([sys.executable, '-m', 'app.run', 'mcp']))"

    async def run() -> None:
        params = StdioServerParameters(command=sys.executable, args=["-c", launcher], env=env)
        async with stdio_client(params) as (read, write), ClientSession(read, write) as tools:
            await tools.initialize()
            for tool in ("pallium_relay_address", "pallium_relay_receive"):
                assert (await tools.call_tool(tool, {})).isError, "no file yet"
            assert asked == []
            for session in ("launched", "after-clear", "launched"):
                open_session(session)
                for tool in ("pallium_relay_address", "pallium_relay_receive"):
                    assert not (await tools.call_tool(tool, {})).isError
                assert asked == [("address", session), ("receive", session)]
                asked.clear()
            record.unlink()
            for tool in ("pallium_relay_address", "pallium_relay_receive"):
                assert (await tools.call_tool(tool, {})).isError
            assert asked == [], "an unknown session must reach neither mailbox"

    try:
        asyncio.run(asyncio.wait_for(run(), 60))
    finally:
        relay.shutdown()
        relay.server_close()
