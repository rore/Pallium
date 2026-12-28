"""Regression tests for Codex integration setup and hooks."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.transport_isolation_helpers import isolated_hook_transport

from app.cli import setup_codex
from app import codex_readiness


def test_shadow_provision_is_separate_from_integration_setup(monkeypatch, tmp_path, capsys):
    from app import codex_bridge_pipe

    calls = []
    monkeypatch.setattr(codex_bridge_pipe, "provision_policy", lambda path, **kw: calls.append((path, kw)))
    monkeypatch.setattr(setup_codex, "install", lambda **kw: pytest.fail("ordinary install called"))
    monkeypatch.setattr(setup_codex, "uninstall", lambda: pytest.fail("ordinary uninstall called"))
    source = tmp_path / "approved.json"
    assert setup_codex.main(["--bridge-shadow-provision", str(source), "--expected-policy-revision", "2"]) == 0
    assert calls == [(source, {"expected_revision": 2})]
    assert "unchanged" in capsys.readouterr().out


@pytest.mark.parametrize("extra", [
    ["--uninstall"], ["--replace-existing-checkout"], ["--port", "1234"],
    ["--guidance-strength", "strong"],
])
def test_shadow_provision_rejects_mixed_setup(monkeypatch, extra):
    from app import codex_bridge_pipe

    monkeypatch.setattr(codex_bridge_pipe, "provision_policy", lambda *a, **kw: pytest.fail("provision called"))
    with pytest.raises(SystemExit) as error:
        setup_codex.main(["--bridge-shadow-provision", "approved.json", *extra])
    assert error.value.code == 2


def test_shadow_revision_without_provision_is_rejected():
    with pytest.raises(SystemExit) as error:
        setup_codex.main(["--expected-policy-revision", "1"])
    assert error.value.code == 2


def test_shadow_provision_reports_only_fixed_failure(monkeypatch, capsys):
    from app import codex_bridge_pipe

    def fail(*args, **kwargs):
        raise OSError("private runtime path and native stderr")

    monkeypatch.setattr(codex_bridge_pipe, "provision_policy", fail)
    assert setup_codex.main(["--bridge-shadow-provision", "approved.json"]) == 2
    assert capsys.readouterr().err.strip() == "Shadow policy not provisioned: provisioning-failed"


@pytest.mark.parametrize("fault", ["start", "stop"])
def test_optional_shadow_service_fault_keeps_normal_http_healthy(monkeypatch, request, fault):
    from app import codex_bridge_pipe

    class BrokenWorker:
        def stop(self):
            raise RuntimeError("private optional shutdown fault")

    def start(_storage):
        if fault == "start":
            raise RuntimeError("private optional startup fault")
        return BrokenWorker()

    monkeypatch.setattr(codex_bridge_pipe, "start_shadow_service", start)
    with request.getfixturevalue("client") as client:
        assert client.get("/health").status_code == 200
        assert client.get("/status").status_code == 200


def test_shadow_service_rejects_remote_drive_before_policy_stat(monkeypatch):
    from app import codex_bridge_pipe

    class RemoteDirectory:
        anchor = "Z:\\"

        def __truediv__(self, _name):
            pytest.fail("remote policy path accessed")

    monkeypatch.setattr(codex_bridge_pipe.sys, "platform", "win32")
    monkeypatch.setattr(codex_bridge_pipe, "shadow_directory", RemoteDirectory)
    monkeypatch.setattr(codex_bridge_pipe, "native_available", lambda: True)
    monkeypatch.setattr(codex_bridge_pipe, "_native", lambda: SimpleNamespace(
        file=SimpleNamespace(GetDriveType=lambda _root: 4),
        con=SimpleNamespace(DRIVE_FIXED=3),
    ))
    assert codex_bridge_pipe.start_shadow_service(None) is None


def test_codex_mcp_config_uses_python_module_launch_and_base_url(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(setup_codex.sys, "platform", "win32")
    monkeypatch.setattr(
        setup_codex.sys,
        "executable",
        r"C:\Users\me\AppData\Roaming\uv\python\cpython-3.13.14-windows-x86_64-none\python.exe",
    )
    monkeypatch.setattr(setup_codex, "_pallium_repo_root", lambda: tmp_path)
    monkeypatch.setattr(setup_codex, "_codex_config_path", lambda: tmp_path / ".codex" / "config.toml")
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("PATH", r"C:\Windows")

    content = setup_codex._ensure_mcp_server(
        """
[mcp_servers.pallium]
command = "pallium-mcp"
args = ["--stdio"]
env = { PALLIUM_MCP_TRANSPORT = "stdio" }
""",
        port=19836,
    )

    assert content.count("[mcp_servers.pallium]") == 1
    assert 'pallium_relay_reply = { approval_mode = "approve" }' in content
    assert 'pallium_relay_ack = { approval_mode = "approve" }' in content
    assert 'pallium_relay_send = { approval_mode = "approve" }' in content
    assert content.count('approval_mode = "approve"') == 4
    assert 'pallium_relay_receive = { approval_mode = "approve" }' in content
    assert (
        'command = "C:/Users/me/AppData/Roaming/uv/python/'
        'cpython-3.13.14-windows-x86_64-none/python.exe"'
    ) in content
    assert 'args = ["-P", "-m", "app.run", "mcp"]' in content
    assert 'required = true' in content
    assert 'enabled_tools' not in content
    assert 'disabled_tools' not in content
    assert 'startup_timeout_sec = 10' in content
    assert 'tool_timeout_sec = 30' in content
    assert f'cwd = {json.dumps((tmp_path / ".codex").resolve().as_posix(), ensure_ascii=False)}' in content
    assert 'PALLIUM_BASE_URL = "http://localhost:19836"' in content
    assert 'PALLIUM_AGENT_REF = "codex"' in content
    assert "PALLIUM_CONTAINER_REF" not in content
    assert 'env_vars = ["CODEX_THREAD_ID", "CODEX_SESSION_ID"]' not in content
    assert setup_codex._ensure_mcp_server(content) == content
    assert f'PYTHONPATH = "{tmp_path.as_posix()}"' in content


@pytest.mark.parametrize("delimiter", ['"""', "'''"])
def test_codex_setup_migrates_nested_pallium_tables_and_preserves_siblings(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    delimiter: str,
) -> None:
    import tomllib

    nested_array = ('[\n ["[", "]", "# ["], # brackets in values and comments: [ ]\n [\n'
                    + delimiter + "\n[mcp_servers.fake]\n" + delimiter + '],\n ["features"]\n]\n')
    feature_notes = "[other]\nhooks = false\ncodex_hooks = true\n"
    features_config = ('["features"] # retained header\nnames = ' + nested_array
                       + 'codex_hooks = false\nhooks = false # retained value comment\nother_feature = true\nnotes = '
                       + delimiter + "\n" + feature_notes + delimiter + "\n")
    config_path = tmp_path / ".codex" / "config.toml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        '[mcp_servers.other]\ncommand = "other"\nnotes = """\n'
        '[mcp_servers.pallium.env]\n'
        'This header-looking line is string content.\n[features]\nhooks = false\ncodex_hooks = true\n"""\n'
        'quote_edge_four = """\n'
        + r'ends after an escaped quote: \""""'
        + '\nquote_edge_five = """\nends after two quotes: """""\n'
        + 'nested = ' + nested_array
        + '[mcp_servers.pallium]\ncommand = "pallium-mcp"\nargs = ["--stdio"]\n'
        '[mcp_servers.other_fake]\ncommand = "keep too"\n\n'
        '[mcp_servers.pallium.env]\n'
        'PALLIUM_BASE_URL = "http://old.invalid"\n'
        'CUSTOM_SETTING = "preserve-me"\n\n'
        '[mcp_servers.pallium.tools.custom_tool]\n'
        'approval_mode = "prompt"\n\n'
        '[mcp_servers.pallium_extra]\ncommand = "sibling"\n\n'
        '[other]\nvalue = "keep"\n' + features_config,
        encoding="utf-8",
    )
    original = tomllib.loads(config_path.read_text(encoding="utf-8"))
    original_notes = original["mcp_servers"]["other"]["notes"]
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(setup_codex, "_codex_config_path", lambda: config_path)
    monkeypatch.setattr(setup_codex, "_codex_relay_profile_path", lambda: tmp_path / ".codex" / "relay-profile.toml")
    monkeypatch.setattr(setup_codex, "_codex_hooks_path", lambda: tmp_path / ".codex" / "hooks.json")
    monkeypatch.setattr(setup_codex, "_verify_service", lambda _port: False)
    monkeypatch.setattr(setup_codex, "_append_agents_md_block", lambda _strength: None)
    monkeypatch.setattr(setup_codex, "_install_skill", lambda: None)
    monkeypatch.setattr(setup_codex, "_ensure_state_dir", lambda: None)
    monkeypatch.setattr(setup_codex.codex_readiness, "reconcile_setup", lambda **_kwargs: (False, {"state": "verified"}))
    monkeypatch.setattr(setup_codex, "_remove_relay_profile", lambda: None)
    monkeypatch.setattr(setup_codex, "_remove_agents_md_block", lambda: None)
    monkeypatch.setattr(setup_codex, "_remove_skill", lambda: None)
    monkeypatch.setattr(setup_codex.codex_readiness, "reconcile_uninstall", lambda **kwargs: kwargs["uninstall_definition"]())

    assert setup_codex.install() == 0
    installed = config_path.read_text(encoding="utf-8")
    assert setup_codex.install() == 0
    assert config_path.read_text(encoding="utf-8") == installed

    parsed = tomllib.loads(installed)
    assert parsed["mcp_servers"]["other"]["notes"] == original_notes
    assert parsed["features"]["notes"] == feature_notes
    assert parsed["features"]["names"] == original["features"]["names"]
    assert parsed["mcp_servers"]["other"] == original["mcp_servers"]["other"]
    assert parsed["features"]["hooks"] is True and parsed["features"]["other_feature"] is True
    assert "codex_hooks" not in parsed["features"]
    assert '["features"] # retained header' in installed
    assert "hooks = true # retained value comment" in installed
    servers = parsed["mcp_servers"]
    pallium = servers["pallium"]
    assert pallium["env"]["CUSTOM_SETTING"] == "preserve-me"
    assert pallium["env"]["PALLIUM_BASE_URL"] == "http://localhost:19836"
    assert pallium["tools"]["custom_tool"] == {"approval_mode": "prompt"}
    assert "[mcp_servers.pallium.env]" in servers["other"]["notes"]
    assert servers["other"]["quote_edge_four"].endswith('"')
    assert servers["other"]["quote_edge_five"].endswith('""')
    assert servers["other"]["command"] == "other"
    assert servers["other_fake"]["command"] == "keep too"
    assert servers["pallium_extra"]["command"] == "sibling"
    assert parsed["other"]["value"] == "keep"

    hand_edited = installed.replace(
        'args = ["-P", "-m", "app.run", "mcp"]\n', 'args = ' + nested_array, 1,
    )
    assert hand_edited != installed
    tomllib.loads(hand_edited)
    config_path.write_text(hand_edited, encoding="utf-8")
    assert setup_codex.uninstall() == 0
    removed = tomllib.loads(config_path.read_text(encoding="utf-8"))
    assert "pallium" not in removed["mcp_servers"]
    assert removed["mcp_servers"]["other"]["command"] == "other"
    assert removed["mcp_servers"]["pallium_extra"]["command"] == "sibling"
    assert removed["other"]["value"] == "keep"
    assert removed["mcp_servers"]["other"]["notes"] == original_notes
    assert removed["features"]["notes"] == feature_notes
    assert removed["features"]["names"] == original["features"]["names"]
    assert removed["mcp_servers"]["other"] == original["mcp_servers"]["other"]
    assert removed["features"]["hooks"] is True and "codex_hooks" not in removed["features"]


def test_codex_setup_rejects_invalid_generated_toml_without_writing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config_path = tmp_path / ".codex" / "config.toml"
    config_path.parent.mkdir(parents=True)
    original = b'[mcp_servers.other]\ncommand = "keep"\n'
    config_path.write_bytes(original)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(setup_codex, "_codex_config_path", lambda: config_path)
    monkeypatch.setattr(setup_codex, "_codex_hooks_path", lambda: tmp_path / ".codex" / "hooks.json")
    monkeypatch.setattr(setup_codex, "_mcp_env_toml", lambda *_args, **_kwargs: "[")
    monkeypatch.setattr(setup_codex, "_write_toml", lambda *_args, **_kwargs: pytest.fail("invalid candidate was written"))

    assert setup_codex.install() == 2
    assert config_path.read_bytes() == original


@pytest.mark.parametrize(
    "pallium_settings",
    [
        '[mcp_servers.pallium.env]\nCUSTOM_SETTING = 42\n',
        '[mcp_servers.pallium.tools.custom_tool]\nenabled = true\n',
        '[features]\nhooks = "unsupported"\n',
        '[features]\ncodex_hooks = "unsupported"\n',
    ],
)
def test_codex_setup_rejects_unsupported_nested_settings_without_writing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    pallium_settings: str,
) -> None:
    config_path = tmp_path / ".codex" / "config.toml"
    config_path.parent.mkdir(parents=True)
    original = ('[mcp_servers.other]\ncommand = "keep"\n' + pallium_settings).encode()
    config_path.write_bytes(original)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(setup_codex, "_codex_config_path", lambda: config_path)
    monkeypatch.setattr(setup_codex, "_codex_hooks_path", lambda: tmp_path / ".codex" / "hooks.json")
    monkeypatch.setattr(setup_codex, "_write_toml", lambda *_args, **_kwargs: pytest.fail("unsupported config was written"))

    assert setup_codex.install() == 2
    assert config_path.read_bytes() == original


@pytest.mark.parametrize("fault", ["malformed-original", "unsupported-feature", "malformed-candidate"])
def test_codex_uninstall_rejects_unsafe_config_before_writes_or_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys, fault: str,
) -> None:
    config_path = tmp_path / ".codex" / "config.toml"
    config_path.parent.mkdir(parents=True)
    original = (
        b"[" if fault == "malformed-original"
        else b'[features]\ncodex_hooks = "unsupported"\n' if fault == "unsupported-feature"
        else b'[mcp_servers.pallium]\ncommand = "old"\n'
    )
    config_path.write_bytes(original)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(setup_codex, "_codex_config_path", lambda: config_path)
    if fault == "malformed-candidate":
        monkeypatch.setattr(setup_codex, "_remove_mcp_server", lambda _content: "[")
    for name in ("_write_toml", "_remove_relay_profile", "_remove_agents_md_block", "_remove_skill"):
        monkeypatch.setattr(
            setup_codex, name, lambda *_args, **_kwargs: pytest.fail("unsafe uninstall mutated state"),
        )
    monkeypatch.setattr(
        setup_codex.codex_readiness, "reconcile_uninstall",
        lambda **_kwargs: pytest.fail("unsafe uninstall removed hooks/readiness"),
    )
    assert setup_codex.uninstall() == 2
    assert config_path.read_bytes() == original
    assert "Could not safely update" in capsys.readouterr().err


def test_codex_mcp_config_adds_repo_local_and_uv_venv_paths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "Pallium"
    local_site = repo / ".local" / "test-env" / "site-packages"
    local_site.mkdir(parents=True)
    uv_root = tmp_path / "uv"
    py_dir = uv_root / "python" / "cpython-3.13.14-windows-x86_64-none"
    py_dir.mkdir(parents=True)
    pallium_site = uv_root / "pallium-venv" / "Lib" / "site-packages"
    (pallium_site / "win32" / "lib").mkdir(parents=True)
    (pallium_site / "pywin32_system32").mkdir(parents=True)

    monkeypatch.setattr(setup_codex.sys, "platform", "win32")
    monkeypatch.setattr(setup_codex.sys, "executable", str(py_dir / "python.exe"))
    monkeypatch.setattr(setup_codex, "_pallium_repo_root", lambda: repo)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("PATH", r"C:\Windows")

    content = setup_codex._ensure_mcp_server("", port=19836)

    for expected in (
        repo,
        local_site,
        pallium_site,
        pallium_site / "win32",
        pallium_site / "win32" / "lib",
    ):
        assert str(expected).replace("\\", "/") in content
    assert str(pallium_site / "pywin32_system32").replace("\\", "/") in content


def test_codex_feature_flag_migrates_legacy_without_touching_shared_hooks() -> None:
    initial = "[features]\ncodex_hooks = false\nother_feature = true\n[other]\nhooks = false\n"

    migrated = setup_codex._ensure_feature_flag(initial)

    assert "codex_hooks" not in migrated
    assert migrated.count("hooks = true") == 1
    assert "other_feature = true" in migrated
    assert "[other]\nhooks = false" in migrated
    assert setup_codex._ensure_feature_flag(migrated) == migrated
    removed = setup_codex._remove_feature_flag(migrated)
    assert "[features]\nhooks = true\nother_feature = true" in removed
    assert "[other]\nhooks = false" in removed


def test_codex_feature_flag_keeps_preexisting_shared_hooks() -> None:
    existing = "[features]\nhooks = true\npeer_feature = true\n"

    assert setup_codex._ensure_feature_flag(existing) == existing
    assert setup_codex._remove_feature_flag(existing) == existing


def test_codex_install_reports_hook_review_boundary_and_preserves_codex_trust(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(setup_codex, "_verify_service", lambda _port: True)

    assert setup_codex.install() == 0
    first_output = capsys.readouterr().out
    config_path = tmp_path / ".codex" / "config.toml"
    config = config_path.read_text(encoding="utf-8")
    assert "[hooks.state]" not in config
    assert "Configuration installed." in first_output
    assert "Restart Codex to load this configuration." in first_output
    assert "Hook configuration changed." in first_output
    assert "Approve the Pallium hook review if prompted." in first_output
    assert "Relay wake is ready only after that review." in first_output
    assert "Pallium is now integrated with Codex" not in first_output

    sentinel = (
        "\n[hooks.state]\n"
        "\n[hooks.state.'codex-owned-sentinel']\n"
        'trusted_hash = "sha256:owned-by-codex"\n'
    )
    config_path.write_text(config + sentinel, encoding="utf-8")

    assert setup_codex.install() == 0
    second_output = capsys.readouterr().out
    reinstalled = config_path.read_text(encoding="utf-8")
    assert reinstalled.count("[hooks.state]") == 1
    assert 'trusted_hash = "sha256:owned-by-codex"' in reinstalled
    assert "Hook configuration is unchanged" in second_output
    assert "Approve the Pallium hook review if prompted." not in second_output
    assert (tmp_path / ".codex" / "hooks.json").is_file()
    assert (tmp_path / ".pallium" / "hooks" / "state").is_dir()


def test_codex_setup_docs_require_owned_hook_review() -> None:
    docs = Path("docs/codex-integration.md").read_text(encoding="utf-8")

    assert "Restart Codex after setup." in docs
    assert "Approve the Pallium hooks if" in docs
    assert "prompted. Until that review" in docs
    assert "Do not use `--dangerously-bypass-hook-trust`" in docs
    assert "persisted hashes are owned by Codex" in docs
    assert "setup stops before changing any Codex/Pallium configuration" in docs
    assert "`--replace-existing-checkout`" in docs

def test_codex_hooks_use_absolute_commands_without_literal_quotes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        setup_codex.sys,
        "executable",
        r"C:\Projects\ExampleRepo\.venv\Scripts\python.exe",
    )
    monkeypatch.setattr(
        setup_codex,
        "_hooks_dir",
        lambda: Path(r"C:\Projects\ExampleRepo\integrations\codex\hooks"),
    )

    hooks_data = setup_codex._register_hooks({})
    commands = [
        hook["command"]
        for entries in hooks_data["hooks"].values()
        for entry in entries
        for hook in entry["hooks"]
    ]

    assert len(commands) == 3
    assert all(command.startswith("C:/Projects/ExampleRepo/.venv/Scripts/python.exe ") for command in commands)
    assert all('"' not in command for command in commands)
    assert any(command.endswith("/session_start.py") for command in commands)
    assert any(command.endswith("/user_prompt_submit.py") for command in commands)
    assert any(command.endswith("/stop.py") for command in commands)


def test_codex_hook_registration_self_heals_stale_pallium_hooks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        setup_codex.sys,
        "executable",
        r"C:\Projects\ExampleRepo\.venv\Scripts\python.exe",
    )
    monkeypatch.setattr(
        setup_codex,
        "_hooks_dir",
        lambda: Path(r"C:\Projects\ExampleRepo\integrations\codex\hooks"),
    )

    stale_hooks = {
        "hooks": {
            "Stop": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": '"C:/Projects/ExampleRepo/.venv/Scripts/python.exe" "C:/Projects/ExampleRepo/integrations/codex/hooks/stop.py"',
                            "timeout": 15,
                        }
                    ]
                },
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": "C:/other/tool.exe",
                            "timeout": 15,
                        }
                    ]
                },
            ]
        }
    }

    cleaned = setup_codex._unregister_hooks(stale_hooks)
    registered = setup_codex._register_hooks(cleaned)

    stop_commands = [
        hook["command"]
        for entry in registered["hooks"]["Stop"]
        for hook in entry["hooks"]
    ]
    assert "C:/other/tool.exe" in stop_commands
    expected_stop = (
        "C:/Projects/ExampleRepo/.venv/Scripts/python.exe "
        "C:/Projects/ExampleRepo/integrations/codex/hooks/stop.py"
    )
    assert stop_commands.count(expected_stop) == 1
    assert all(command.count("stop.py") == 1 for command in stop_commands if "ExampleRepo" in command)


def test_codex_agents_block_is_replaced_when_setup_runs_again() -> None:
    existing = "\n".join([
        "before",
        "<!-- pallium:start -->",
        "old mandatory instructions",
        "<!-- pallium:end -->",
        "after",
    ])
    replacement = "\n".join([
        "<!-- pallium:start -->",
        "new thin-client instructions",
        "<!-- pallium:end -->",
    ])

    updated = setup_codex._replace_agents_md_block(existing, replacement)

    assert "before" in updated
    assert "after" in updated
    assert "old mandatory instructions" not in updated
    assert "new thin-client instructions" in updated


@pytest.mark.parametrize(
    ("turn_id", "expected_turn_key"),
    [(None, None), ("turn-123", "turn-123")],
)
def test_codex_stop_hook_ingests_quietly(
    monkeypatch: pytest.MonkeyPatch,
    isolated_hook_transport: list[str],
    turn_id: str | None,
    expected_turn_key: str | None,
) -> None:
    from integrations.codex.hooks import stop

    calls: list[dict] = []

    monkeypatch.setattr(
        stop,
        "read_hook_input",
        lambda: {
            "cwd": r"C:\Projects\ExampleRepo",
            "session_id": "session-1",
            "transcript_path": "transcript.jsonl",
            "turn_id": turn_id,
        },
    )
    monkeypatch.setattr(stop, "read_turn", lambda _: stop._common.TurnData(
        assistant_text="assistant response",
        tool_calls=[],
        has_productive_action=False,
    ))
    monkeypatch.setattr(stop, "build_work_trace_metadata", lambda _: None)
    monkeypatch.setattr(stop, "build_work_refs_metadata", lambda *_, **_kwargs: {})
    monkeypatch.setattr(stop, "resolve_container_ref", lambda _cwd, _session_id: "git:github.com/rore/pallium")
    monkeypatch.setattr(stop, "derive_actor_ref", lambda *_: "sample-user")
    monkeypatch.setattr(stop._common, "relay_request", lambda *_a, **_k: None)

    def fake_request(method: str, path: str, payload: object, *, quiet: bool = False) -> None:
        calls.append({"method": method, "path": path, "payload": payload, "quiet": quiet})

    monkeypatch.setattr(stop, "pallium_request", fake_request)

    with pytest.raises(SystemExit) as exc:
        stop.main()

    assert exc.value.code == 0
    # Stop only performs the durable ingest; audit population is server-owned.
    ingest_calls = [c for c in calls if c["path"] == "/items"]
    assert len(calls) == len(ingest_calls) == 1
    call = ingest_calls[0]
    assert call["method"] == "POST"
    assert call["path"] == "/items"
    assert call["quiet"] is True

    payload = call["payload"]
    assert isinstance(payload, list)
    assert len(payload) == 1
    item = payload[0]
    assert item["source_id"].startswith("cdx-")
    expected_item = {
        "source_type": "codex",
        "source_id": item["source_id"],
        "content_type": "text/plain",
        "content": "assistant response",
        "role": "assistant",
        "agent_ref": "codex",
        "container_ref": "git:github.com/rore/pallium",
        "thread_ref": "session-1",
        "actor_ref": "sample-user",
        "visibility": "private",
        "artifact_kind": "message",
    }
    if expected_turn_key is not None:
        expected_item["source_turn_id"] = expected_turn_key
    assert item == expected_item


@pytest.mark.parametrize(
    "case",
    [
        "template", "alternate-template", "quoted", "edited", "sent-suggestion",
        "later-user", "later-user-without-reply", "ambiguous-new-turn",
        "malformed-record", "malformed-user", "malformed-legacy-user",
    ],
)
def test_codex_composer_suggestion_capture(
    case, client, monkeypatch, tmp_path, isolated_hook_transport,
) -> None:
    from integrations.codex.hooks import stop, user_prompt_submit as submit

    opening = "This is an app-generated request for a suggested next user message."
    template = opening + "\n\nSynthetic composer fixture."
    alternate = opening + "\n\nSynthetic alternate fixture."
    fingerprints = frozenset(
        hashlib.sha256(text.encode()).hexdigest() for text in (template, alternate)
    )
    thread = "composer-test"
    container = "git:example.test/composer"
    genuine = "Please show the résumé checklist."
    reply = "Here is the checklist."

    def entry(role, text):
        return json.dumps({"type": "response_item", "payload": {
            "type": "message", "role": role,
            "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}],
        }})

    prompt, expected_reply = template, None
    earlier = [entry("user", genuine), entry("assistant", "Earlier unrelated answer.")]
    later = [entry("assistant", '{"suggestion":"Please show the checklist."}')]
    if case == "alternate-template":
        prompt = alternate.replace("\n", "\r\n") + "\r\n"
    elif case == "quoted":
        prompt, later, expected_reply = "What does this prompt do?\n" + template, [entry("assistant", reply)], reply
    elif case == "edited":
        prompt, later, expected_reply = template + "\nExtra user context.", [entry("assistant", reply)], reply
    elif case == "sent-suggestion":
        prompt, later, expected_reply = genuine, [entry("assistant", reply)], reply
    elif case in ("later-user", "later-user-without-reply"):
        later.append(entry("user", genuine))
        if case == "later-user":
            later.append(entry("assistant", reply))
            expected_reply = reply
    elif case in ("ambiguous-new-turn", "malformed-record", "malformed-user", "malformed-legacy-user"):
        boundary = {
            "ambiguous-new-turn": '{"type":"event_msg","payload":{"type":"task_started"}}',
            "malformed-record": '{"incomplete":',
            "malformed-user": '{"type":"response_item","payload":{"type":"message","role":"user"}}',
            "malformed-legacy-user": '{"message":{"role":"user","content":null}}',
        }[case]
        later, expected_reply = [boundary, entry("assistant", reply)], reply

    transcript = tmp_path / "turn.jsonl"
    user_record = (
        json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": prompt}})
        if case == "alternate-template" else entry("user", prompt)
    )
    transcript.write_text("\n".join([*earlier, user_record, *later]), encoding="utf-8")
    payload = {"cwd": str(tmp_path), "session_id": thread, "turn_id": "turn",
               "prompt": prompt, "transcript_path": str(transcript)}
    requests, relay, context = [], [], []

    def request(method, path, body, **_kwargs):
        requests.append(path)
        response = client.request(method, path, json=body)
        assert response.status_code == 200, response.text
        return response.json()

    for hook in (submit, stop):
        monkeypatch.setattr(hook._common, "_COMPOSER_SUGGESTION_DIGESTS", fingerprints)
        monkeypatch.setattr(hook, "read_hook_input", lambda: payload)
        monkeypatch.setattr(hook, "pallium_request", request)
        monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: container)
        monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "test-actor")
    monkeypatch.setattr(submit, "record_codex_hook_execution", lambda **_: None)
    monkeypatch.setattr(submit, "relay_turn", lambda *_, **_kw: relay.append("check-in"))
    monkeypatch.setattr(submit, "check_dedup", lambda *_: False)
    monkeypatch.setattr(submit, "emit_context", lambda *_: context.append("scope"))
    monkeypatch.setattr(stop, "fetch_confirmed_work_refs", lambda *_: ([], "complete"))

    def run_submit():
        submit._HOOK_STARTED_AT = time.monotonic()
        try:
            submit.main()
        except SystemExit as exc:
            assert exc.code == 0

    run_submit()
    genuine_submit = case in ("quoted", "edited", "sent-suggestion")
    assert requests == (["/item-and-query"] if genuine_submit else [])
    assert bool(relay) == bool(context) == genuine_submit

    expected = [("user", prompt)] if genuine_submit else []
    if case in ("later-user", "later-user-without-reply"):
        payload.update(prompt=genuine, turn_id="later-turn")
        run_submit()
        expected.append(("user", genuine))
    elif case in ("ambiguous-new-turn", "malformed-record", "malformed-user", "malformed-legacy-user"):
        # Legacy Stop payloads have no turn ID or server-side snapshot.
        payload.pop("turn_id")

    with pytest.raises(SystemExit) as exc:
        stop.main()
    assert exc.value.code == 0
    assert requests.count("/items") == int(expected_reply is not None)
    found = client.get("/dashboard/api/sources", params={
        "container_ref": container, "query_visibility": "private", "thread_ref": thread,
    })
    assert found.status_code == 200
    if expected_reply is not None:
        expected.append(("assistant", expected_reply))
    assert sorted((row["role"], row["content"]) for row in found.json()["sources"]) == sorted(expected)


def test_codex_transcript_parser_reads_desktop_response_item_shape(tmp_path: Path) -> None:
    from integrations.codex.hooks.common import read_last_assistant_turn

    transcript = tmp_path / "codex.jsonl"
    transcript.write_text(
        "\n".join([
            '{"type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"question"}]}}',
            '{"type":"response_item","payload":{"type":"function_call","name":"shell_command","arguments":"{}"}}',
            '{"type":"response_item","payload":{"type":"message","role":"assistant","content":[{"type":"output_text","text":"first answer"}]}}',
            '{"type":"response_item","payload":{"type":"message","role":"assistant","content":[{"type":"output_text","text":"final answer"}]}}',
        ]),
        encoding="utf-8",
    )

    assert read_last_assistant_turn(str(transcript)) == "final answer"


def test_codex_agents_block_keeps_manual_memory_tools_optional() -> None:
    agents_block = Path("integrations/codex/AGENTS.md").read_text(encoding="utf-8")

    assert "MANDATORY" not in agents_block
    assert "MUST call `pallium_rate_memory` for EACH injected memory block" not in agents_block
    assert "If an injected card has `[+source]` and you rated it relevant" not in agents_block
    assert "Load the `pallium-memory` skill when any applies" in agents_block
    assert "Derived memory is optional and private by default" in agents_block
    assert "`pallium_query`" not in agents_block
    assert "`pallium_expand`" not in agents_block

def test_codex_agents_block_permits_deliberate_historical_pull() -> None:
    agents_block = Path("integrations/codex/AGENTS.md").read_text(encoding="utf-8")

    assert "Picking up prior work?" in agents_block
    assert "Search the injected exact `work_ref` when present; otherwise search broadly" in agents_block
    assert "Never guess a History search filter" in agents_block
    assert "`request_source_item_id`" in agents_block
    assert all(token in agents_block for token in (
        "`source_item_id`",
        "`lookup_event_id`",
        "`parent_lookup_id`",
    ))

    assert "Query every turn" not in agents_block
    assert "re-query content already injected" in agents_block

def test_codex_mcp_json_has_no_stdio_noop() -> None:
    mcp_json = json.loads(Path("integrations/codex/.mcp.json").read_text(encoding="utf-8"))
    args = mcp_json["mcp_servers"]["pallium"].get("args", [])
    assert "--stdio" not in args


def test_windows_service_restart_preserves_codex_mcp_bridge() -> None:
    script = Path("scripts/restart-service.ps1").read_text(encoding="utf-8")
    signatures = script.split("$signatures = @(", 1)[1].split(")", 1)[0]

    assert '"app.run mcp"' not in signatures
    # The launcher is the supervisor. It is matched exactly, not by this loose list.
    assert "service_launcher.py" not in signatures and "service_launcher.py" in script
    for service_process in (
        "app.processor",
        "app.cleaner",
        "app.snapshot",
        "app.run serve",
        "app.run all",
    ):
        assert f'"{service_process}"' in signatures


def test_codex_guidance_strength_selects_block_variant() -> None:
    base = setup_codex._build_agents_md_block("base")
    strong = setup_codex._build_agents_md_block("strong")

    assert len(base) <= 2859
    assert len(strong) <= 3274
    assert "<!-- pallium:guidance-strength=base -->" in base
    assert "<!-- pallium:guidance-strength=strong -->" in strong

    assert "## Resuming prior work" in strong
    assert "## Resuming prior work" not in base
    assert "`pallium_search_history_by_work_ref` first when a valid structural work ref" in strong
    assert "`pallium_search_history` first —" not in strong
    assert strong != base

    for variant in (base, strong):
        assert "MANDATORY" not in variant
        assert "Load the `pallium-memory` skill when any applies" in variant
        assert "pass its supplied `relay-delivery-*` identifier as Relay trace's `message_id`; do not receive or resend" in variant
        assert "`pallium_query`" not in variant
        assert "`pallium_expand`" not in variant

def test_codex_tool_only_alias_normalizes_to_base(capsys: pytest.CaptureFixture) -> None:
    # The deprecated `tool-only` alias resolves to `base` (non-breaking for
    # scripts) and emits a deprecation note.
    assert setup_codex._normalize_guidance_strength("tool-only") == "base"
    assert setup_codex._normalize_guidance_strength("strong") == "strong"
    assert setup_codex._normalize_guidance_strength("base") == "base"
    out = capsys.readouterr().out
    assert "deprecated" in out
    # The alias produces the same block as `base`.
    aliased = setup_codex._normalize_guidance_strength("tool-only")
    assert setup_codex._build_agents_md_block(aliased) == setup_codex._build_agents_md_block("base")


def test_codex_build_block_rejects_unknown_strength() -> None:
    with pytest.raises(ValueError):
        setup_codex._build_agents_md_block("aggressive")


def test_codex_reinstall_replaces_block_on_strength_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agents_path = tmp_path / "AGENTS.md"
    monkeypatch.setattr(setup_codex, "_codex_agents_md_path", lambda: agents_path)

    setup_codex._append_agents_md_block("base")
    first = agents_path.read_text(encoding="utf-8")
    assert "<!-- pallium:guidance-strength=base -->" in first
    assert "## Resuming prior work" not in first

    setup_codex._append_agents_md_block("strong")
    second = agents_path.read_text(encoding="utf-8")
    assert "<!-- pallium:guidance-strength=strong -->" in second
    assert "## Resuming prior work" in second
    # Marker block is replaced, not duplicated.
    assert second.count("<!-- pallium:start -->") == 1
    assert first != second


def test_codex_setup_deploys_and_removes_skill(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    skill_dir = tmp_path / ".codex" / "skills" / "pallium-memory"
    monkeypatch.setattr(setup_codex, "_codex_skill_dir", lambda: skill_dir)
    source_dir = setup_codex._codex_skill_src().parent
    expected = {
        item.relative_to(source_dir): item.read_bytes()
        for item in source_dir.rglob("*")
        if item.is_file()
    }

    setup_codex._install_skill()
    assert "- Reconcile work/state; keep late findings." in (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    assert {
        item.relative_to(skill_dir): item.read_bytes()
        for item in skill_dir.rglob("*")
        if item.is_file()
    } == expected

    working = skill_dir / "SKILL.md"
    working.write_text("working", encoding="utf-8")
    with monkeypatch.context() as failure:
        failure.setattr(setup_codex, "_codex_skill_src", lambda: tmp_path / "missing" / "SKILL.md")
        with pytest.raises(FileNotFoundError):
            setup_codex._install_skill()
    assert working.read_text(encoding="utf-8") == "working"

    original_rename = Path.rename

    def fail_activation(path: Path, target: Path) -> Path:
        if path.name == "skill":
            raise OSError("activation failed")
        return original_rename(path, target)

    with monkeypatch.context() as failure:
        failure.setattr(Path, "rename", fail_activation)
        with pytest.raises(OSError, match="activation failed"):
            setup_codex._install_skill()
    assert working.read_text(encoding="utf-8") == "working"

    (skill_dir / "SKILL.md").write_text("outdated", encoding="utf-8")
    stale = skill_dir / "references" / "stale.md"
    stale.write_text("obsolete", encoding="utf-8")
    setup_codex._install_skill()
    assert "- Reconcile work/state; keep late findings." in (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    assert not stale.exists()
    with monkeypatch.context() as identical:
        identical.setattr(Path, "rename", lambda *_args, **_kwargs: pytest.fail("identical skill must not be renamed"))
        setup_codex._install_skill()
    assert {
        item.relative_to(skill_dir): item.read_bytes()
        for item in skill_dir.rglob("*")
        if item.is_file()
    } == expected

    setup_codex._remove_skill()
    assert not skill_dir.exists()


@pytest.mark.parametrize("change", ("bytes", "missing", "extra_file", "extra_directory", "file_kind", "directory_kind"))
def test_codex_skill_reinstall_replaces_nonidentical_complete_tree(monkeypatch, tmp_path, change):
    source, installed = tmp_path / "source", tmp_path / "installed"
    source.mkdir()
    (source / "SKILL.md").write_bytes(b"managed")
    (source / "reference.txt").write_bytes(b"same-size")
    (source / "empty").mkdir()
    monkeypatch.setattr(setup_codex, "_codex_skill_src", lambda: source / "SKILL.md")
    monkeypatch.setattr(setup_codex, "_codex_skill_dir", lambda: installed)
    setup_codex._install_skill()
    reference = installed / "reference.txt"
    if change == "bytes":
        reference.write_bytes(b"different")
        source_stat = (source / "reference.txt").stat()
        os.utime(reference, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
    elif change == "missing":
        reference.unlink()
    elif change == "extra_file":
        (installed / "extra").write_bytes(b"extra")
    elif change == "extra_directory":
        (installed / "extra").mkdir()
    elif change == "file_kind":
        reference.unlink()
        reference.mkdir()
    else:
        (installed / "empty").rmdir()
        (installed / "empty").write_bytes(b"wrong kind")
    setup_codex._install_skill()
    assert {item.relative_to(installed) for item in installed.rglob("*")} == {
        item.relative_to(source) for item in source.rglob("*")
    }
    assert reference.read_bytes() == b"same-size"
    assert (installed / "empty").is_dir()
    setup_codex._remove_skill()
    assert not installed.exists()


def test_codex_skill_tree_comparison_rejects_reparse_root_before_traversal(monkeypatch, tmp_path):
    import stat

    class ReparseRoot:
        def lstat(self):
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)

        def iterdir(self):
            pytest.fail("reparse root must not be traversed")

    monkeypatch.setattr(setup_codex, "stat", SimpleNamespace(**dict(vars(stat), FILE_ATTRIBUTE_REPARSE_POINT=0x400)))
    assert not setup_codex._same_skill_tree(tmp_path, ReparseRoot())


def test_codex_skill_reinstall_replaces_link_without_touching_target(monkeypatch, tmp_path):
    source, installed = tmp_path / "source", tmp_path / "installed"
    source.mkdir()
    (source / "SKILL.md").write_bytes(b"managed")
    (source / "reference.txt").write_bytes(b"reference")
    monkeypatch.setattr(setup_codex, "_codex_skill_src", lambda: source / "SKILL.md")
    monkeypatch.setattr(setup_codex, "_codex_skill_dir", lambda: installed)
    setup_codex._install_skill()
    reference = installed / "reference.txt"
    reference.unlink()
    try:
        reference.symlink_to(source / "reference.txt")
    except OSError as error:
        if getattr(error, "winerror", None) == 1314:
            pytest.skip("native symlink privilege unavailable")
        raise
    setup_codex._install_skill()
    assert not reference.is_symlink() and reference.read_bytes() == b"reference"
    assert (source / "reference.txt").read_bytes() == b"reference"


def test_codex_skill_historical_lookup_documents_scope_params() -> None:
    skill = Path(
        "integrations/codex/skills/pallium-memory/SKILL.md"
    ).read_text(encoding="utf-8")

    # The historical-lookup section names both scope params for the P1 tools
    # and preserves the global-scope exception wording.
    assert "`pallium_search_history_by_work_ref`" in skill
    assert "`pallium_search_history`" in skill
    assert "`pallium_expand_source`" in skill
    assert "`container_ref`" in skill
    assert "`thread_ref`" in skill
    assert "`request_source_item_id`" in skill
    assert '`visibility: "private"`' in skill
    assert '`visibility: "global"` with `actor_ref`' in skill


@pytest.mark.parametrize(
    "hook_name,stdin_payload",
    [
        (
            "session_start.py",
            {"session_id": "regression-test", "cwd": ".", "source": "startup"},
        ),
        (
            "user_prompt_submit.py",
            {"session_id": "regression-test", "cwd": ".", "prompt": "x"},
        ),
        (
            "stop.py",
            {"session_id": "regression-test", "cwd": ".", "transcript_path": ""},
        ),
    ],
)
def test_codex_hooks_import_cleanly_as_subprocess(
    hook_name: str, stdin_payload: dict, tmp_path: Path
) -> None:
    """Each hook must import cleanly when run as a subprocess (the way Codex invokes it).

    Regression for a silent hook crash: importlib.util.spec_from_file_location loads
    common.py without registering it in sys.modules, but @dataclass needs the module
    in sys.modules during class creation on Python 3.13. Missing the registration
    line crashes hooks at import time, before main() runs — and Codex Desktop swallows
    stderr, so the failure is invisible. user_prompt_submit.py was missing this line
    for ~3 weeks before being noticed.

    The bug is unreachable via `from integrations.codex.hooks import X`, so this test
    invokes each hook the way Codex actually does: subprocess + stdin.
    """
    hook_path = Path("integrations/codex/hooks") / hook_name
    assert hook_path.exists()

    stdin_payload = {**stdin_payload, "cwd": str(tmp_path)}

    private_home = tmp_path / "home"
    bootstrap = tmp_path / "bootstrap"
    bootstrap.mkdir()
    ledger_path = tmp_path / "network-attempts.jsonl"
    (bootstrap / "sitecustomize.py").write_text(
        "import io, json, os, socket, urllib.parse, urllib.request\n"
        "_ledger = os.environ['PALLIUM_TEST_NETWORK_LEDGER']\n"
        "open(os.environ['PALLIUM_TEST_BOOTSTRAP_MARKER'], 'w', encoding='utf-8').write('active')\n"
        "def _deny(name):\n"
        " def blocked(*args, **kwargs):\n"
        "  with open(_ledger, 'a', encoding='utf-8') as stream: stream.write(json.dumps(name) + '\\n')\n"
        "  raise OSError('network disabled in hook test')\n"
        " return blocked\n"
        "socket.socket.connect = _deny('socket.connect')\n"
        "socket.getaddrinfo = _deny('socket.getaddrinfo')\n"
        "def _urlopen(request, *args, **kwargs):\n"
        " url = request.full_url if hasattr(request, 'full_url') else str(request)\n"
        " parsed = urllib.parse.urlsplit(url)\n"
        " if parsed.scheme != 'http' or parsed.hostname != '127.0.0.1' or parsed.path not in {'/relay/turn', '/query', '/item-and-query'}:\n"
        "  return _deny('urlopen ' + url)(request, *args, **kwargs)\n"
        " return io.BytesIO(b'{}')\n"
        "urllib.request.urlopen = _urlopen\n"
        "urllib.request.OpenerDirector.open = lambda self, request, *args, **kwargs: _urlopen(request, *args, **kwargs)\n",
        encoding="utf-8",
    )
    child_env = {
        **os.environ,
        "HOME": str(private_home),
        "USERPROFILE": str(private_home),
        "PALLIUM_BASE_URL": "http://localhost:19836",
        "PALLIUM_TEST_NETWORK_LEDGER": str(ledger_path),
        "PALLIUM_TEST_BOOTSTRAP_MARKER": str(tmp_path / "bootstrap-active"),
        "PYTHONPATH": os.pathsep.join(
            [str(bootstrap), os.environ.get("PYTHONPATH", "")]
        ),
    }
    result = subprocess.run(
        [sys.executable, str(hook_path)],
        input=json.dumps(stdin_payload),
        capture_output=True,
        text=True,
        timeout=10,
        env=child_env,
    )

    assert result.returncode == 0, (
        f"{hook_name} crashed: stderr={result.stderr!r} stdout={result.stdout!r}"
    )
    assert "Traceback" not in result.stderr, (
        f"{hook_name} raised exception: {result.stderr}"
    )
    assert (tmp_path / "bootstrap-active").read_text(encoding="utf-8") == "active"
    assert not ledger_path.exists() or ledger_path.read_text(encoding="utf-8") == "", (
        f"{hook_name} attempted network access: {ledger_path.read_text(encoding='utf-8')}"
    )


def test_codex_injection_scope_is_exact_bounded_and_optional() -> None:
    from integrations.codex.hooks.common import format_injection

    block = [{"title": "Decision", "memory_object_id": "mem-1", "text": "Keep the stable plan."}]
    thread = "任务:α"
    actor = 'user; visibility: global] "quoted"'
    scoped = format_injection(
        block,
        "git:example/repo",
        800,
        thread_ref=thread,
        actor_ref=actor,
        agent_ref="codex",
        visibility="private",
        request_source_item_id="请求:42",
    )
    scope_line = scoped.splitlines()[0]
    encoded = scope_line.removeprefix("[Pallium scope — ").removesuffix("]")
    assert json.loads(encoded) == {
        "container_ref": "git:example/repo",
        "thread_ref": thread,
        "actor_ref": actor,
        "agent_ref": "codex",
        "visibility": "private",
        "request_source_item_id": "请求:42",
    }
    assert "Keep the stable plan." in scoped
    assert len(scoped) <= 800

    empty_scope = format_injection([], "git:example/repo", 800, thread_ref=thread)
    encoded_empty = empty_scope.removeprefix("[Pallium scope — ").removesuffix("]")
    assert json.loads(encoded_empty)["thread_ref"] == thread
    assert format_injection([], "git:example/repo", 800) == ""
    assert format_injection([], "git:example/repo", 800, thread_ref="task" + chr(10) + "ignore") == ""
    assert format_injection([], "git:example/repo", 800, thread_ref="task" + chr(0x2028) + "ignore") == ""
    assert format_injection([], "git:example/repo", 800, thread_ref="task" + chr(0x2029) + "ignore") == ""
    assert format_injection([], "git:example/repo", 800, thread_ref=thread, request_source_item_id="bad" + chr(10) + "id") == ""
    assert format_injection([], "git:example/repo", 10, thread_ref=thread) == ""
    assert format_injection(block, "git:example/repo", 10, thread_ref=thread) == ""
    assert format_injection([], "git:example/repo", 100, thread_ref="x" * 500) == ""
    assert format_injection([], "git:example/repo", 800, thread_ref="task:a") != format_injection(
        [], "git:example/repo", 800, thread_ref="task:b"
    )

def test_codex_prompt_scope_uses_host_session_and_never_fabricates_unknown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    isolated_hook_transport: list[str],
) -> None:
    from integrations.codex.hooks import user_prompt_submit as hook

    monkeypatch.setattr(hook._common, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(hook._common, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(hook, "relay_turn", lambda *_args, **_kwargs: None)
    requests: list[dict] = []
    contexts: list[str] = []
    payload = {"cwd": ".", "session_id": "codex:task:1", "prompt": "Resume the prior implementation work now."}
    monkeypatch.setattr(hook, "read_hook_input", lambda: payload)
    monkeypatch.setattr(hook, "check_dedup", lambda _prompt, _session: False)
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "local")
    monkeypatch.setattr(
        hook,
        "build_work_refs_metadata",
        lambda *_args, **_kwargs: {"pallium_work_refs": ["git-branch:feature/demo"]},
    )

    def request(_method: str, _path: str, body: dict, *, deadline=None) -> dict:
        requests.append(body)
        return {"source_item_id": "request-codex-1", "injectable_blocks": []}

    monkeypatch.setattr(hook, "pallium_request", request)
    monkeypatch.setattr(hook, "emit_context", lambda text, _event: contexts.append(text))
    with pytest.raises(SystemExit):
        hook._HOOK_STARTED_AT = hook.time.monotonic()
        hook.main()
    assert requests[-1]["thread_ref"] == "codex:task:1"
    assert requests[-1]["metadata"] == {
        "pallium_work_refs": ["git-branch:feature/demo"]
    }
    scope = contexts[-1].splitlines()[0]
    scope_values = json.loads(scope[scope.index("{"):-1])
    assert scope_values["thread_ref"] == "codex:task:1"
    assert scope_values["request_source_item_id"] == "request-codex-1"

    payload = {"cwd": ".", "prompt": "Resume the prior implementation work now."}
    monkeypatch.setattr(hook, "check_dedup", lambda *_args: pytest.fail("missing identity must skip dedup"))
    with pytest.raises(SystemExit):
        hook._HOOK_STARTED_AT = hook.time.monotonic()
        hook.main()
    assert requests[-1]["thread_ref"] is None
    assert len(contexts) == 1


def test_codex_relay_delivery_bypasses_identical_prompt_dedup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from integrations.codex.hooks import user_prompt_submit as hook

    monkeypatch.setitem(
        hook.relay_turn.__globals__, "SESSIONS_DIR", tmp_path / "sessions"
    )
    events: list[str] = []
    delivery = {"delivery_id": "delivery-1"}
    monkeypatch.setattr(
        hook,
        "read_hook_input",
        lambda: {"cwd": ".", "session_id": "codex-delivery-session", "prompt": "same wake signal"},
    )
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "local")
    monkeypatch.setattr(
        hook,
        "relay_request",
        lambda *_args, **_kwargs: events.append("relay") or {"session": {"endpoint_id": "relay-session-codex-session-1", "container_ref": "git:example/repo", "scope_generation": 0}, "deliveries": [delivery], "has_more": False, "remaining_count": 0},
    )
    monkeypatch.setattr(hook, "format_relay", lambda _deliveries, **_kwargs: ("relay block", [delivery]))
    monkeypatch.setattr(
        hook, "check_dedup", lambda *_: events.append("dedup") or True
    )
    monkeypatch.setattr(
        hook, "emit_context", lambda *_: events.append("emit")
    )
    monkeypatch.setattr(
        hook, "acknowledge_relay", lambda *_args, **_kwargs: events.append("ack")
    )
    monkeypatch.setattr(
        hook, "pallium_request", lambda *_args, **_kwargs: pytest.fail("ingestion ran")
    )

    with pytest.raises(SystemExit):
        hook._HOOK_STARTED_AT = hook.time.monotonic()
        hook.main()

    assert events == ["relay", "emit", "ack"]


def test_codex_no_relay_still_dedups_before_ingestion(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from integrations.codex.hooks import user_prompt_submit as hook

    monkeypatch.setitem(
        hook.relay_turn.__globals__, "SESSIONS_DIR", tmp_path / "sessions"
    )
    events: list[str] = []
    monkeypatch.setattr(
        hook,
        "read_hook_input",
        lambda: {"cwd": ".", "session_id": "codex-dedup-session", "prompt": "same normal prompt"},
    )
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "local")
    monkeypatch.setattr(
        hook,
        "relay_request",
        lambda *_args, **_kwargs: events.append("relay") or {"session": {"endpoint_id": "relay-session-codex-session-1", "container_ref": "git:example/repo", "scope_generation": 0}, "deliveries": [], "has_more": False, "remaining_count": 0},
    )
    monkeypatch.setattr(hook, "format_relay", lambda _deliveries, **_kwargs: ("", []))
    monkeypatch.setattr(
        hook, "check_dedup", lambda *_: events.append("dedup") or True
    )
    monkeypatch.setattr(
        hook, "pallium_request", lambda *_args, **_kwargs: pytest.fail("ingestion ran")
    )

    hook._HOOK_STARTED_AT = hook.time.monotonic()
    hook.main()

    assert events == ["relay", "dedup"]


def test_codex_stop_missing_session_stays_unattributed(monkeypatch: pytest.MonkeyPatch) -> None:
    from integrations.codex.hooks import stop

    calls: list[list[dict]] = []
    monkeypatch.setattr(stop, "read_hook_input", lambda: {"cwd": ".", "transcript_path": "turn.jsonl"})
    monkeypatch.setattr(stop, "read_turn", lambda _path: stop._common.TurnData(
        assistant_text="A completed assistant response.", tool_calls=[], has_productive_action=False
    ))
    monkeypatch.setattr(stop, "build_work_trace_metadata", lambda _turn: None)
    monkeypatch.setattr(
        stop,
        "build_work_refs_metadata",
        lambda *_args, **_kwargs: {"pallium_work_refs": ["git-branch:feature/demo"]},
    )
    monkeypatch.setattr(stop, "resolve_container_ref", lambda _cwd, _session: "git:example/repo")
    monkeypatch.setattr(stop, "derive_actor_ref", lambda *_: "local")
    monkeypatch.setattr(stop, "pallium_request", lambda _method, _path, body, **_kwargs: calls.append(body))
    with pytest.raises(SystemExit):
        stop.main()
    assert calls[0][0]["thread_ref"] is None
    assert calls[0][0]["metadata"]["pallium_work_refs"] == [
        "git-branch:feature/demo"
    ]


def test_codex_managed_hook_command_requires_exact_direct_python_shape() -> None:
    accepted = (
        r'"C:\Python 3.13\python.exe" "C:\Old Work\integrations\codex\hooks\stop.py"',
        '"C:/Python/python.exe" "C:/Old Work/integrations/codex/hooks/stop.py"',
        'python "C:/Old Work/integrations/codex/hooks/stop.py"',
        r'python "C:\Old Work\integrations\codex\hooks\stop.py"',
        "PYTHON3.13.EXE /tmp/old/integrations/codex/hooks/stop.py",
        "python /tmp/équipe/integrations/codex/hooks/stop.py",
    )
    rejected = (
        {"command": accepted[0]},
        {"type": "command", "command": "bash /tmp/integrations/codex/hooks/stop.py"},
        {
            "type": "command",
            "command": "python /tmp/integrations/codex/hooks/stop.py --extra",
        },
        {
            "type": "command",
            "command": "python /tmp/integrations/codex/hooks/stop.py && echo bad",
        },
        {
            "type": "command",
            "command": "python /tmp/integrations/codex/hooks/stop.py.bak",
        },
        {
            "type": "command",
            "command": "echo /tmp/integrations/codex/hooks/stop.py",
        },
        {"type": "command", "command": "python /tmp/other/hooks/stop.py"},
        {"type": "command", "command": "python\n/repo/integrations/codex/hooks/stop.py"},
        {
            "type": "command",
            "command": "cmd /c C:/Python/python.exe C:/Old/integrations/codex/hooks/stop.py",
        },
        {
            "type": "command",
            "command": "python /tmp/peer.py /repo/integrations/codex/hooks/stop.py",
        },
        {
            "type": "command",
            "command": "/usr/bin/echo /usr/bin/python /repo/integrations/codex/hooks/stop.py",
        },
        {
            "type": "command",
            "command": "python /tmp/peer.py --file=/repo/integrations/codex/hooks/stop.py",
        },
    )

    for command in accepted:
        assert (
            setup_codex._managed_hook_script(
                {"type": "command", "command": command}
            )
            == "stop.py"
        )
    for hook in rejected:
        assert setup_codex._managed_hook_script(hook) is None


def test_codex_hook_reconciliation_preserves_mixed_peer_wrappers_and_matchers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(setup_codex.sys, "executable", r"C:\New Work\python.exe")
    monkeypatch.setattr(
        setup_codex,
        "_hooks_dir",
        lambda: Path(r"C:\New Work\integrations\codex\hooks"),
    )
    peer_a = {"type": "command", "command": "peer-a", "timeout": 1, "extra": "a"}
    peer_b = {"type": "command", "command": "peer-b", "timeout": 2, "extra": "b"}
    empty_peer_wrapper = {"hooks": [], "peerField": "empty"}
    stale = {
        "type": "command",
        "command": "python C:/Old/integrations/codex/hooks/session_start.py",
        "timeout": 8,
    }
    hooks = {
        "hooks": {
            "SessionStart": [
                empty_peer_wrapper,
                {"matcher": "startup|resume", "hooks": [peer_a]},
                {
                    "matcher": "startup|resume",
                    "peerField": "keep",
                    "hooks": [stale, peer_b, dict(stale)],
                },
                {"matcher": "wrong", "hooks": [dict(stale)]},
            ]
        }
    }

    entries = setup_codex._register_hooks(hooks)["hooks"]["SessionStart"]

    assert entries[0] == empty_peer_wrapper
    assert entries[1]["hooks"] == [peer_a]
    assert entries[2] == {
        "matcher": "startup|resume",
        "peerField": "keep",
        "hooks": [peer_b],
    }
    assert all(entry.get("matcher") != "wrong" for entry in entries)
    managed = [
        hook
        for entry in entries
        for hook in entry["hooks"]
        if setup_codex._managed_hook_script(hook) == "session_start.py"
    ]
    assert len(managed) == 1
    assert entries[-1]["matcher"] == "startup|resume|compact"


def test_codex_setup_refuses_accidental_live_checkout_replacement(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from app.run import run

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(setup_codex, "_verify_service", lambda _port: True)
    stable = tmp_path / "Stable Checkout"
    development = tmp_path / "Dévelopment Checkout"
    for root in (stable, development):
        hooks = root / "integrations" / "codex" / "hooks"
        hooks.mkdir(parents=True)
        for name in ("session_start.py", "user_prompt_submit.py", "stop.py"):
            (hooks / name).write_text("# synthetic\n", encoding="utf-8")

    current = [stable]
    monkeypatch.setattr(
        setup_codex,
        "_hooks_dir",
        lambda: current[0] / "integrations" / "codex" / "hooks",
    )
    monkeypatch.setattr(
        setup_codex,
        "_mcp_pythonpath_entries",
        lambda: [str(current[0])],
    )

    assert run(["setup", "codex"]) == 0
    assert codex_readiness.observe_execution(
        python=sys.executable,
        script=str(stable / "integrations/codex/hooks/user_prompt_submit.py"),
        home=tmp_path,
    )

    def snapshot() -> dict[str, bytes]:
        return {
            str(path.relative_to(tmp_path)): path.read_bytes()
            for path in tmp_path.rglob("*")
            if path.is_file()
        }

    before = snapshot()
    current[0] = development
    assert run(["setup", "codex"]) == 2
    assert snapshot() == before
    error = capsys.readouterr().err
    assert "another checkout" in error
    assert "--replace-existing-checkout" in error
    assert codex_readiness.read(tmp_path)["state"] == "verified"

    hooks_path = tmp_path / ".codex" / "hooks.json"
    hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
    for entries in hooks["hooks"].values():
        for entry in entries:
            for hook in entry["hooks"]:
                parsed = setup_codex._parsed_managed_hook(hook)
                assert parsed is not None
                _, _, script = parsed
                hook["command"] = f"python {setup_codex._quote_hook_arg(script)}"
    hooks_path.write_text(json.dumps(hooks, indent=2) + "\n", encoding="utf-8")
    before = snapshot()
    monkeypatch.setattr(setup_codex.shutil, "which", lambda _name: None)
    assert run(["setup", "codex"]) == 2
    assert snapshot() == before
    monkeypatch.setattr(
        setup_codex.shutil, "which", lambda _name: sys.executable
    )

    assert run(["setup", "codex", "--replace-existing-checkout"]) == 0
    hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
    commands = [
        hook["command"]
        for entries in hooks["hooks"].values()
        for entry in entries
        for hook in entry["hooks"]
    ]
    assert all(
        str(development).replace("\\", "/") in command
        for command in commands
    )
    assert all(
        str(stable).replace("\\", "/") not in command for command in commands
    )
    assert codex_readiness.read(tmp_path)["state"] == "review_required"
    assert codex_readiness.observe_execution(
        python=sys.executable,
        script=str(
            development / "integrations/codex/hooks/user_prompt_submit.py"
        ),
        home=tmp_path,
    )
    assert codex_readiness.read(tmp_path)["state"] == "verified"


def test_codex_checkout_preflight_covers_partial_mixed_and_broken_hooks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    desired = tmp_path / "Desired Checkout"
    foreign = tmp_path / "F\u00f8reign Checkout"
    for root in (desired, foreign):
        hooks = root / "integrations" / "codex" / "hooks"
        hooks.mkdir(parents=True)
        for name in ("session_start.py", "user_prompt_submit.py", "stop.py"):
            (hooks / name).write_text("# synthetic\n", encoding="utf-8")
    monkeypatch.setattr(
        setup_codex,
        "_hooks_dir",
        lambda: desired / "integrations" / "codex" / "hooks",
    )

    def hook(root: Path, name: str, python: str = sys.executable) -> dict:
        script = root / "integrations" / "codex" / "hooks" / name
        return {
            "type": "command",
            "command": (
                f"{setup_codex._quote_hook_arg(python)} "
                f"{setup_codex._quote_hook_arg(str(script))}"
            ),
        }

    def config(*hooks: dict) -> dict:
        return {"hooks": {"UnexpectedEvent": [{"hooks": list(hooks)}]}}

    partial = setup_codex._existing_hook_checkout_state(
        config(hook(foreign, "stop.py"))
    )
    mixed = setup_codex._existing_hook_checkout_state(
        config(
            hook(desired, "session_start.py"),
            hook(foreign, "user_prompt_submit.py"),
        )
    )
    assert partial == (True, False)
    assert mixed == (True, False)

    (foreign / "integrations/codex/hooks/stop.py").unlink()
    assert setup_codex._existing_hook_checkout_state(
        config(hook(foreign, "stop.py"))
    ) == (False, False)

    live_script = foreign / "integrations/codex/hooks/user_prompt_submit.py"
    missing_python = tmp_path / "missing" / "python3"
    assert setup_codex._existing_hook_checkout_state(
        config(hook(foreign, "user_prompt_submit.py", str(missing_python)))
    ) == (False, False)

    monkeypatch.setattr(setup_codex.shutil, "which", lambda _name: sys.executable)
    bare = {
        "type": "command",
        "command": f"python {setup_codex._quote_hook_arg(str(live_script))}",
    }
    assert setup_codex._existing_hook_checkout_state(config(bare)) == (
        True,
        False,
    )

    monkeypatch.setattr(setup_codex, "_file_state", lambda _path: "unknown")
    assert setup_codex._existing_hook_checkout_state(config(bare)) == (
        False,
        True,
    )

    monkeypatch.setattr(setup_codex.shutil, "which", lambda _name: None)
    assert setup_codex._existing_hook_checkout_state(config(bare)) == (
        False,
        True,
    )


def test_codex_public_lifecycle_converges_across_checkouts_and_uninstall(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from app.run import run

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(setup_codex.sys, "platform", "win32")
    monkeypatch.setattr(setup_codex, "_verify_service", lambda _port: True)
    old_root, new_root, third_root = (
        Path(rf"C:\{name} Checkout") for name in ("Old", "New R&D O'Connor", "Third")
    )
    monkeypatch.setattr(
        setup_codex,
        "_hooks_dir",
        lambda: old_root / "integrations/codex/hooks",
    )
    assert run(["setup", "codex"]) == 0

    hooks_path = tmp_path / ".codex" / "hooks.json"
    hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
    peer_wrapper = {
        "matcher": "peer",
        "peerField": "keep",
        "hooks": [{"type": "command", "command": "peer", "timeout": 3}],
    }
    hooks["hooks"]["Stop"].insert(0, peer_wrapper)
    hooks["hooks"]["Stop"].append(
        {
            "hooks": [
                {
                    "type": "command",
                    "command": "python C:/Stale/integrations/codex/hooks/stop.py",
                    "timeout": 15,
                }
            ]
        }
    )
    hooks_path.write_text(json.dumps(hooks, indent=2) + "\n", encoding="utf-8")
    config_path = tmp_path / ".codex" / "config.toml"
    sentinel = (
        "\n[hooks.state]\n\n[hooks.state.'sentinel']\n"
        'trusted_hash = "sha256:owned"\n'
    )
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + sentinel,
        encoding="utf-8",
    )

    monkeypatch.setattr(
        setup_codex,
        "_hooks_dir",
        lambda: new_root / "integrations/codex/hooks",
    )
    assert run(["setup", "codex"]) == 0
    first = hooks_path.read_bytes()
    assert run(["setup", "codex"]) == 0

    assert hooks_path.read_bytes() == first
    assert str(old_root).replace("\\", "/").encode() not in first
    assert b"C:/Stale/integrations/codex/hooks/stop.py" not in first
    migrated = json.loads(first)
    assert migrated["hooks"]["Stop"][0] == peer_wrapper
    assert 'trusted_hash = "sha256:owned"' in config_path.read_text(encoding="utf-8")

    monkeypatch.setattr(
        setup_codex,
        "_hooks_dir",
        lambda: third_root / "integrations/codex/hooks",
    )
    assert run(["setup", "codex", "--uninstall"]) == 0
    after_uninstall = json.loads(hooks_path.read_text(encoding="utf-8"))
    assert after_uninstall["hooks"]["Stop"] == [peer_wrapper]
    assert run(["setup", "codex", "--uninstall"]) == 0
    assert json.loads(hooks_path.read_text(encoding="utf-8")) == after_uninstall
    assert 'trusted_hash = "sha256:owned"' in config_path.read_text(encoding="utf-8")

def test_codex_readiness_publish_error_survives_temporary_cleanup_error(monkeypatch, tmp_path):
    script = str(tmp_path / "hook-δ.py")
    codex_readiness.setup(python=sys.executable, script=script, changed=True, home=tmp_path)
    marker = codex_readiness.marker_path(tmp_path)
    original = marker.read_bytes()
    publication_error = OSError("publication refused")
    publications, cleanups = [], []

    def refuse_publication(temporary, target):
        assert Path(target) == marker
        publications.append(Path(temporary))
        raise publication_error

    def refuse_cleanup(temporary):
        path = Path(temporary)
        assert path.parent == marker.parent and path.name.startswith("codex-")
        assert path.exists()
        cleanups.append(path)
        raise PermissionError("temporary cleanup refused")

    local_os = SimpleNamespace(**vars(codex_readiness.os))
    local_os.replace, local_os.unlink = refuse_publication, refuse_cleanup
    monkeypatch.setattr(codex_readiness, "os", local_os)
    with pytest.raises(OSError) as caught:
        codex_readiness._write({**json.loads(original), "updated_at": "unpublished"}, tmp_path)
    assert caught.value is publication_error
    assert not codex_readiness.record_wake_event(
        python=sys.executable, script=script, delivery_id="relay-delivery-" + "a" * 32,
        stage="hook_started", home=tmp_path,
    )
    assert marker.read_bytes() == original
    assert codex_readiness.read(tmp_path).get("relay_wake_evidence", []) == []
    assert len(publications) == 2 and cleanups == publications


def test_codex_readiness_committed_event_survives_temporary_cleanup_error(monkeypatch, tmp_path):
    script = str(tmp_path / "hook-δ.py")
    delivery_id = "relay-delivery-" + "b" * 32
    codex_readiness.setup(python=sys.executable, script=script, changed=True, home=tmp_path)
    assert codex_readiness.record_wake_event(
        python=sys.executable, script=script, delivery_id=delivery_id,
        stage="hook_started", home=tmp_path,
    )
    marker = codex_readiness.marker_path(tmp_path)
    cleanups = []

    def refuse_cleanup(temporary):
        path = Path(temporary)
        assert path.parent == marker.parent and path.name.startswith("codex-")
        assert not path.exists(), "native replacement must already have consumed the temporary file"
        cleanups.append(path)
        raise PermissionError("temporary cleanup refused")

    local_os = SimpleNamespace(**vars(codex_readiness.os))
    local_os.unlink = refuse_cleanup
    monkeypatch.setattr(codex_readiness, "os", local_os)
    assert codex_readiness.record_wake_event(
        python=sys.executable, script=script, delivery_id=delivery_id,
        stage="relay_request_completed", outcome="unavailable", elapsed_ms=30000, home=tmp_path,
    )
    events = codex_readiness.read(tmp_path)["relay_wake_evidence"]
    assert len(events) == 2 and len(cleanups) == 1
    assert {key: value for key, value in events[-1].items() if key != "recorded_at"} == {
        "delivery_id": delivery_id, "stage": "relay_request_completed", "reason": None,
        "outcome": "unavailable", "elapsed_ms": 30000,
    }


def test_codex_readiness_public_reader_serializes_setup(monkeypatch, tmp_path):
    from contextlib import contextmanager

    old_script, new_script = str(tmp_path / "old.py"), str(tmp_path / "new.py")
    codex_readiness.setup(python=sys.executable, script=old_script, changed=True, home=tmp_path)
    assert codex_readiness.observe_execution(python=sys.executable, script=old_script, home=tmp_path)
    marker = codex_readiness.marker_path(tmp_path)
    original_open, original_lock = Path.open, codex_readiness._marker_lock
    opened, release, writer_attempted = threading.Event(), threading.Event(), threading.Event()
    reads, writes, published, errors = [], [], [], []

    @contextmanager
    def held_open(path, *args, **kwargs):
        with original_open(path, *args, **kwargs) as handle:
            opened.set()
            if not release.wait(5):
                errors.append("reader release watchdog expired")
            yield handle

    def observe_open(path, *args, **kwargs):
        if path == marker and args == ("rb",) and threading.current_thread() is reader:
            return held_open(path, *args, **kwargs)
        return original_open(path, *args, **kwargs)

    @contextmanager
    def observe_lock(*args, **kwargs):
        if threading.current_thread() is writer:
            writer_attempted.set()
        with original_lock(*args, **kwargs):
            yield

    def read():
        try:
            reads.append(codex_readiness.read(tmp_path))
        except BaseException as error:
            errors.append(error)

    def write():
        try:
            writes.append(codex_readiness.reconcile_setup(
                python=sys.executable, script=new_script, home=tmp_path,
                install_definition=lambda: published.append("definition") or True,
            ))
        except BaseException as error:
            errors.append(error)

    reader, writer = threading.Thread(target=read), threading.Thread(target=write)
    monkeypatch.setattr(Path, "open", observe_open)
    monkeypatch.setattr(codex_readiness, "_marker_lock", observe_lock)
    try:
        reader.start()
        assert opened.wait(5)
        # Witness actual exclusion before starting the publisher, not scheduler delay.
        with pytest.raises(TimeoutError):
            with original_lock(tmp_path, wait_seconds=0):
                pass
        writer.start()
        assert writer_attempted.wait(5)
        assert not published and not writes and not errors
    finally:
        release.set()
        reader.join(5)
        if writer.ident is not None:
            writer.join(5)
    assert not reader.is_alive() and not writer.is_alive()
    for error in errors:
        if isinstance(error, BaseException):
            raise error
    assert not errors, errors
    assert reads[0]["state"] == "verified"
    assert published == ["definition"] and writes[0][0] is True
    assert writes[0][1]["state"] == "review_required"
    assert codex_readiness.read(tmp_path)["state"] == "review_required"
    assert codex_readiness.observe_execution(python=sys.executable, script=new_script, home=tmp_path)
    assert codex_readiness.read(tmp_path)["state"] == "verified"


def test_codex_readiness_public_read_refuses_writer_lock(monkeypatch, tmp_path):
    script = str(tmp_path / "hook.py")
    codex_readiness.setup(python=sys.executable, script=script, changed=True, home=tmp_path)
    assert codex_readiness.observe_execution(python=sys.executable, script=script, home=tmp_path)
    original_read = codex_readiness._read
    with codex_readiness._marker_lock(tmp_path, wait_seconds=0):
        with monkeypatch.context() as patch:
            patch.setattr(codex_readiness, "_read", lambda _path: pytest.fail("busy marker opened"))
            patch.setattr(codex_readiness, "time", SimpleNamespace(**vars(time)))
            patch.setattr(codex_readiness.time, "sleep", lambda _seconds: pytest.fail("public read waited"))
            assert codex_readiness.read(tmp_path) == {
                "state": "unknown", "hook_trust": "unknown", "mcp_tool_exposure": "unknown",
            }
    assert codex_readiness._read is original_read
    assert codex_readiness.read(tmp_path)["state"] == "verified"


def test_codex_readiness_public_read_resolves_default_home_once(monkeypatch, tmp_path):
    codex_readiness.setup(python=sys.executable, script=str(tmp_path / "hook.py"),
                          changed=True, home=tmp_path)
    calls = []

    def home():
        calls.append("home")
        assert len(calls) == 1, "home was resolved again during the same read"
        return tmp_path

    monkeypatch.setattr(Path, "home", home)
    assert codex_readiness.read()["state"] == "review_required"
    assert calls == ["home"]


@pytest.mark.parametrize("failure", ["missing", "malformed", "open", "lock"])
def test_codex_readiness_public_read_uncertainty_is_unknown(monkeypatch, tmp_path, failure):
    marker = codex_readiness.marker_path(tmp_path)
    if failure != "missing":
        codex_readiness.setup(python=sys.executable, script=str(tmp_path / "hook.py"),
                              changed=True, home=tmp_path)
    if failure == "malformed":
        marker.write_text("{", encoding="utf-8")
    elif failure in ("open", "lock"):
        original_open = Path.open
        blocked = marker if failure == "open" else marker.with_suffix(".lock")

        def fail_open(path, *args, **kwargs):
            if path == blocked:
                raise PermissionError("controlled private read refusal")
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", fail_open)
    assert codex_readiness.read(tmp_path) == {
        "state": "unknown", "hook_trust": "unknown", "mcp_tool_exposure": "unknown",
    }
    if failure == "missing":
        assert not (tmp_path / ".pallium").exists()


def test_codex_readiness_marker_transitions_and_stale_unicode_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    python = str(tmp_path / "пython.exe")
    script = str(tmp_path / "hooks" / "user_prompt_submit.py")
    changed = codex_readiness.setup(python=python, script=script, changed=True, home=tmp_path)
    assert changed["state"] == "review_required"
    assert not codex_readiness.observe_execution(
        python=python, script=str(tmp_path / "hooks" / "stale.py"), home=tmp_path
    )
    assert codex_readiness.read(tmp_path)["state"] == "review_required"
    assert codex_readiness.observe_execution(python=python, script=script, home=tmp_path)
    assert codex_readiness.read(tmp_path)["state"] == "verified"
    preserved = codex_readiness.setup(python=python, script=script, changed=False, home=tmp_path)
    assert preserved["state"] == "verified"
    changed_again = codex_readiness.setup(
        python=python, script=str(tmp_path / "hooks" / "new.py"), changed=True, home=tmp_path
    )
    assert changed_again["state"] == "review_required"
    codex_readiness.marker_path(tmp_path).write_text("{", encoding="utf-8")
    assert codex_readiness.read(tmp_path)["state"] == "unknown"
    monkeypatch.setattr(codex_readiness, "_write", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("blocked")))
    assert codex_readiness.setup(python=python, script=script, changed=True, home=tmp_path)["state"] == "review_required"
    assert codex_readiness.observe_execution(python=python, script=script, home=tmp_path) is False


@pytest.mark.parametrize(
    "contents",
    [
        b"{",
        b"[]",
        json.dumps({"state": "verified", "definition": {}}).encode(),
        b"x" * (32 * 1024 + 1),
    ],
    ids=["malformed", "wrong_type", "missing_definition", "oversize"],
)
def test_codex_readiness_invalid_marker_is_public_unknown_without_paths(
    tmp_path: Path, contents: bytes
) -> None:
    path = codex_readiness.marker_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_bytes(contents)
    assert not codex_readiness.observe_execution(
        python=sys.executable, script=str(tmp_path / "stale.py"), home=tmp_path
    )
    public = codex_readiness.read(tmp_path)
    assert public == {
        "state": "unknown",
        "hook_trust": "unknown",
        "mcp_tool_exposure": "unknown",
    }
    assert str(tmp_path) not in json.dumps(public)


def test_codex_missing_marker_cannot_self_verify(
    tmp_path: Path,
) -> None:
    assert not codex_readiness.observe_execution(
        python=sys.executable,
        script=str(tmp_path / "stale.py"),
        home=tmp_path,
    )
    assert codex_readiness.read(tmp_path)["state"] == "unknown"

def test_codex_setup_output_separates_config_execution_and_host_owned_unknowns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(setup_codex, "_verify_service", lambda _port: True)
    assert setup_codex.install() == 0
    output = capsys.readouterr().out
    assert "Configuration installed." in output
    assert "Service reachability was checked above." in output
    assert "Hook execution state:" in output
    assert "Codex-owned hook trust: unknown; MCP tool exposure: unknown" in output
    assert "Hook configuration changed. Review and restart Codex are required." in output


def test_codex_uninstall_removes_readiness_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    marker = codex_readiness.marker_path()
    marker.parent.mkdir(parents=True)
    marker.write_text("{}", encoding="utf-8")
    assert setup_codex.uninstall() == 0
    assert not marker.exists()


def test_codex_uninstall_warns_when_readiness_marker_cleanup_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(
        codex_readiness,
        "reconcile_uninstall",
        lambda **_kwargs: (_ for _ in ()).throw(OSError("cleanup blocked")),
    )

    assert setup_codex.uninstall() == 0

    assert "could not remove Codex readiness marker" in capsys.readouterr().err

def test_codex_setup_then_actual_hook_execution_verifies_matching_entrypoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from integrations.codex.hooks import user_prompt_submit as hook

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    marker = codex_readiness.setup(
        python=sys.executable,
        script=hook.__file__,
        changed=True,
        home=tmp_path,
    )
    assert marker["state"] == "review_required"
    monkeypatch.setattr(hook, "read_hook_input", lambda: {"prompt": ""})

    diagnostic = {"marker_lock": "not_attempted", "marker_presence_check_passed": False}
    definition = codex_readiness.expected(sys.executable, hook.__file__)
    run_before_deadline = hook._common._run_before_deadline
    record_execution = hook.record_codex_hook_execution
    observer_results = []

    def track_deadline(operation, deadline=None):
        def observe():
            result = None
            try:
                result = operation()
                return result
            finally:
                observer_results.append(result)

        return run_before_deadline(observe, deadline)

    def track_execution(*, script):
        result = record_execution(script=script)
        diagnostic["observer_return"] = result
        return result

    marker_lock = codex_readiness._marker_lock
    read_marker = codex_readiness._read

    @contextmanager
    def track_lock(*args, **kwargs):
        diagnostic["marker_presence_check_passed"] = True
        try:
            with marker_lock(*args, **kwargs):
                diagnostic["marker_lock"] = "acquired"
                yield
        except TimeoutError:
            diagnostic["marker_lock"] = "timeout"
            raise
        except Exception:
            diagnostic["marker_lock"] = "error"
            raise

    def track_read(path):
        value = read_marker(path)
        diagnostic["marker_parsed_and_validated"] = value is not None
        diagnostic["marker_definition_matches"] = value is not None and value["definition"] == definition
        return value

    monkeypatch.setattr(codex_readiness, "_marker_lock", track_lock)
    monkeypatch.setattr(codex_readiness, "_read", track_read)

    monkeypatch.setattr(hook._common, "_run_before_deadline", track_deadline)
    monkeypatch.setattr(hook, "record_codex_hook_execution", track_execution)
    hook._HOOK_STARTED_AT = hook.time.monotonic()
    hook.main()
    completed = tuple(observer_results)
    diagnostic["observer_completed_at_hook_return"] = bool(completed)
    diagnostic["observer_operation_return"] = completed[0] if completed else None
    assert codex_readiness.read(tmp_path)["state"] == "verified", diagnostic


def test_codex_user_prompt_marker_failure_does_not_block_relay_delivery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from integrations.codex.hooks import user_prompt_submit as hook

    monkeypatch.setitem(
        hook.relay_turn.__globals__, "SESSIONS_DIR", tmp_path / "sessions"
    )
    marker = codex_readiness.setup(
        python=sys.executable,
        script=hook.__file__,
        changed=True,
        home=tmp_path,
    )
    assert marker["state"] == "review_required"
    monkeypatch.setattr(
        codex_readiness,
        "_write",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("blocked")),
    )
    events: list[str] = []
    delivery = {"delivery_id": "delivery-marker-failure"}
    monkeypatch.setattr(
        hook,
        "record_codex_hook_execution",
        lambda **_kwargs: events.append("marker")
        or codex_readiness.observe_execution(
            python=sys.executable,
            script=hook.__file__,
            home=tmp_path,
        ),
    )
    monkeypatch.setattr(
        hook,
        "read_hook_input",
        lambda: {
            "cwd": ".",
            "session_id": "codex-marker-failure",
            "prompt": "deliver despite marker write failure",
        },
    )
    monkeypatch.setattr(hook, "resolve_container_ref", lambda *_: "git:example/repo")
    monkeypatch.setattr(hook, "derive_actor_ref", lambda *_: "local")
    monkeypatch.setattr(
        hook,
        "relay_request",
        lambda *_args, **_kwargs: events.append("relay") or {
            "session": {
                "endpoint_id": "relay-session-" + "a" * 32,
                "container_ref": "git:example/repo",
                "scope_generation": 0,
            },
            "deliveries": [delivery],
            "has_more": False,
            "remaining_count": 0,
        },
    )
    monkeypatch.setattr(
        hook,
        "format_relay",
        lambda _deliveries, **_kwargs: ("relay block", [delivery]),
    )
    monkeypatch.setattr(hook, "emit_context", lambda *_: events.append("emit"))
    monkeypatch.setattr(
        hook,
        "acknowledge_relay",
        lambda *_args, **_kwargs: events.append("ack"),
    )

    with pytest.raises(SystemExit) as exc:
        hook._HOOK_STARTED_AT = hook.time.monotonic()
        hook.main()

    assert exc.value.code == 0
    assert events == ["marker", "relay", "emit", "ack"]
    assert codex_readiness.read(tmp_path)["state"] == "review_required"

def test_codex_user_prompt_entrypoint_observes_execution_before_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from integrations.codex.hooks import user_prompt_submit

    calls: list[str] = []
    monkeypatch.setattr(
        user_prompt_submit,
        "record_codex_hook_execution",
        lambda **_kwargs: calls.append("observed"),
    )
    monkeypatch.setattr(
        user_prompt_submit,
        "read_hook_input",
        lambda: calls.append("input") or {"prompt": ""},
    )
    user_prompt_submit._HOOK_STARTED_AT = user_prompt_submit.time.monotonic()
    user_prompt_submit.main()
    assert calls == ["observed", "input"]


@pytest.mark.parametrize("operation", ["setup", "uninstall"])
def test_codex_setup_and_uninstall_wait_for_process_lock(
    tmp_path: Path, operation: str,
) -> None:
    python = sys.executable
    script = str(tmp_path / "user_prompt_submit.py")
    codex_readiness.setup(
        python=python,
        script=script,
        changed=True,
        home=tmp_path,
    )
    assert codex_readiness.observe_execution(
        python=python,
        script=script,
        home=tmp_path,
    )

    child_code = """
import sys
from pathlib import Path
from app import codex_readiness

with codex_readiness._marker_lock(Path(sys.argv[1]), wait_seconds=None):
    print("locked", flush=True)
    sys.stdin.readline()
"""
    process = subprocess.Popen(
        [sys.executable, "-c", child_code, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    callback = threading.Event()
    completed = threading.Event()
    result: list[tuple[str, object]] = []

    def reconcile() -> None:
        try:
            if operation == "setup":
                value = codex_readiness.reconcile_setup(
                    python=python,
                    script=script,
                    install_definition=lambda: callback.set() or True,
                    home=tmp_path,
                )
            else:
                value = codex_readiness.reconcile_uninstall(
                    uninstall_definition=callback.set,
                    home=tmp_path,
                )
            result.append(("completed", value))
        except BaseException as exc:
            result.append(("error", exc))
        finally:
            completed.set()

    worker = threading.Thread(target=reconcile)
    started = False
    released = False
    blocked_before_release = False
    finished_after_release = False
    callback_before_release = False
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "locked"
        worker.start()
        started = True
        # Windows LK_LOCK gives up after about ten one-second attempts.
        worker.join(timeout=11.2 if os.name == "nt" else 2.1)
        blocked_before_release = worker.is_alive()
        callback_before_release = callback.is_set()

        assert process.stdin is not None
        process.stdin.write("\n")
        process.stdin.flush()
        released = True
        process.wait(timeout=5)
        # Observe reconciliation completion before checking thread settlement.
        assert completed.wait(5)
        worker.join(timeout=2)
        finished_after_release = not worker.is_alive()
    finally:
        if process.poll() is None and not released and process.stdin is not None:
            try:
                process.stdin.write("\n")
                process.stdin.flush()
            except OSError:
                pass
        if process.poll() is None:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        if started:
            worker.join(timeout=5)
        if process.stdin is not None:
            process.stdin.close()
        if process.stdout is not None:
            process.stdout.close()

    assert not worker.is_alive()
    assert blocked_before_release, result
    assert finished_after_release
    assert not callback_before_release
    assert callback.is_set()
    assert result[0][0] == "completed", result
    if operation == "setup":
        assert result[0][1][0] is True
        assert result[0][1][1]["state"] == "review_required"
        assert codex_readiness.read(tmp_path)["state"] == "review_required"
    else:
        assert result[0][1] is None
        assert not codex_readiness.marker_path(tmp_path).exists()


def test_codex_indefinite_windows_marker_lock_propagates_other_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    calls = 0

    def locking(_fd: int, _mode: int, _length: int) -> None:
        nonlocal calls
        calls += 1
        raise OSError(errno.EACCES, "permission denied")

    monkeypatch.setattr(
        codex_readiness,
        "os",
        SimpleNamespace(name="nt", SEEK_END=os.SEEK_END),
    )
    monkeypatch.setitem(
        sys.modules,
        "msvcrt",
        SimpleNamespace(LK_LOCK=1, LK_UNLCK=2, LK_NBLCK=3, locking=locking),
    )

    with pytest.raises(OSError) as raised:
        with codex_readiness._marker_lock(tmp_path, wait_seconds=None):
            pytest.fail("lock acquisition unexpectedly succeeded")

    assert raised.value.errno == errno.EACCES
    assert calls == 1


def test_codex_uninstall_waits_for_observer_before_removing_marker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    python = sys.executable
    script = str(tmp_path / "user_prompt_submit.py")
    codex_readiness.setup(
        python=python,
        script=script,
        changed=True,
        home=tmp_path,
    )

    original_write = codex_readiness._write
    execution_writing = threading.Event()
    release_execution = threading.Event()

    def delayed_write(value, home=None):
        if value.get("state") == "verified" and not execution_writing.is_set():
            execution_writing.set()
            assert release_execution.wait(timeout=2)
        original_write(value, home)

    monkeypatch.setattr(codex_readiness, "_write", delayed_write)
    observer = threading.Thread(
        target=lambda: codex_readiness.observe_execution(
            python=python,
            script=script,
            home=tmp_path,
        )
    )
    observer.start()
    assert execution_writing.wait(timeout=1)

    removed = threading.Event()
    uninstall = threading.Thread(
        target=lambda: codex_readiness.reconcile_uninstall(
            uninstall_definition=removed.set,
            home=tmp_path,
        )
    )
    uninstall.start()
    assert not removed.wait(timeout=0.05)

    release_execution.set()
    observer.join(timeout=2)
    uninstall.join(timeout=2)

    assert not observer.is_alive()
    assert not uninstall.is_alive()
    assert removed.is_set()
    assert not codex_readiness.marker_path(tmp_path).exists()

def test_codex_hook_execution_readiness_budget_is_independent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from integrations.codex.hooks import common

    started = threading.Event()
    release = threading.Event()

    class SlowLoader:
        def exec_module(self, _module) -> None:
            started.set()
            release.wait(timeout=2)

    spec = SimpleNamespace(loader=SlowLoader())
    monkeypatch.setattr(
        common.importlib.util,
        "spec_from_file_location",
        lambda *_args, **_kwargs: spec,
    )
    monkeypatch.setattr(
        common.importlib.util,
        "module_from_spec",
        lambda _spec: SimpleNamespace(),
    )

    before = time.monotonic()
    try:
        assert not common.record_codex_hook_execution(script=__file__)
    finally:
        release.set()
    elapsed = time.monotonic() - before

    assert started.is_set()
    assert elapsed < 0.75

def test_codex_setup_forwards_desktop_capability_by_default(monkeypatch):
    import tomllib

    monkeypatch.setenv("CODEX_APP_TOOLS_PIPE_PATH", "private-pipe-value-sentinel")
    content = setup_codex._ensure_mcp_server("", port=19837)
    server = tomllib.loads(content)["mcp_servers"]["pallium"]
    assert server["env_vars"] == ["CODEX_APP_TOOLS_PIPE_PATH", "CODEX_HOME"]
    assert "CODEX_APP_TOOLS_PIPE_PATH" not in server["env"]
    assert "PALLIUM_CODEX_AUTOMATIC_WAKE" not in server["env"]
    assert "private-pipe-value-sentinel" not in content
    assert server["env"]["PALLIUM_BASE_URL"] == "http://localhost:19837"
    assert setup_codex._ensure_mcp_server(content, port=19837) == content


def test_codex_generated_mcp_launch_uses_configured_installation_from_conflicting_cwd(monkeypatch, tmp_path):
    import os
    import tomllib

    installed = tmp_path / "配置 installation 😀"
    conflicting = tmp_path / "other-checkout"
    config_path = tmp_path / "配置 home 😀" / ".codex" / "config.toml"
    for root, marker in ((installed, "configured-installation"), (conflicting, "other-checkout")):
        package = root / "app"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "run.py").write_text(f"print({marker!r})\n", encoding="utf-8")
    monkeypatch.setattr(setup_codex, "_pallium_repo_root", lambda: installed)
    monkeypatch.setattr(setup_codex, "_codex_config_path", lambda: config_path)
    content = setup_codex._ensure_mcp_server("")
    assert setup_codex._ensure_mcp_server(content) == content
    setup_codex._write_toml(config_path, content)
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))["mcp_servers"]["pallium"]
    assert Path(config["cwd"]) == config_path.parent.resolve()
    # Retain the conflicting-module control as well as the generated launch.
    completed = subprocess.run([config["command"], *config["args"]], cwd=conflicting,
        env={**os.environ, **config["env"]}, capture_output=True, text=True, timeout=5)
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "configured-installation"
    saved_chat = tmp_path / "deleted chat 任务"
    saved_chat.mkdir()
    saved_chat.rmdir()
    assert not saved_chat.exists()
    completed = subprocess.run([config["command"], *config["args"]], cwd=config["cwd"],
        env={**os.environ, **config["env"]}, capture_output=True, text=True, timeout=5)
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "configured-installation"


@pytest.mark.parametrize("required", [True, False])
@pytest.mark.parametrize("timeout_key, timeout", [("startup_timeout_sec", 12.5), ("startup_timeout_ms", 12500)])
def test_codex_setup_preserves_explicit_local_mcp_settings(monkeypatch, tmp_path, required, timeout_key, timeout):
    import tomllib

    config_path = tmp_path / "配置 home 😀" / "config.toml"
    config_path.parent.mkdir()
    explicit_cwd = (tmp_path / "explicit 任务 😀\x7f").as_posix()
    unicode_key = "CREDENTIAL_😀"
    unicode_value = 'retained 😀 "quoted" \\ path\tline\nnext\x7f'
    cwd_toml = json.dumps(explicit_cwd, ensure_ascii=False).replace("\x7f", "\\u007f")
    original = (
        '[mcp_servers.pallium]\ncommand = "python"\nargs = ["-P", "-m", "app.run", "mcp"]\n'
        f'cwd = {cwd_toml}\nrequired = {json.dumps(required)}\n'
        f'{timeout_key} = {timeout}\ntool_timeout_sec = 47.5\nstartup_readiness = "catalog"\n'
        'enabled = false\nenabled_tools = ["pallium_relay_address"]\ndisabled_tools = []\n'
        'env_vars = ["CREDENTIAL_SENTINEL"]\ndefault_tools_approval_mode = "writes"\n'
        'env = { CREDENTIAL_SENTINEL = "retained-value", "CREDENTIAL_😀" = "retained 😀 \\"quoted\\" \\\\ path\\tline\\nnext\\u007f" }\n'
        'tools = { pallium_relay_send = { approval_mode = "prompt" } }\n'
        '[mcp_servers.other]\ncommand = "keep"\n'
    )
    monkeypatch.setattr(setup_codex, "_codex_config_path", lambda: config_path)
    candidate = setup_codex._ensure_mcp_server(original)
    assert setup_codex._ensure_mcp_server(candidate) == candidate
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(setup_codex, "_verify_service", lambda _port: False)
    monkeypatch.setattr(setup_codex, "_append_agents_md_block", lambda _strength: None)
    monkeypatch.setattr(setup_codex, "_install_skill", lambda: None)
    monkeypatch.setattr(setup_codex, "_ensure_state_dir", lambda: None)
    monkeypatch.setattr(setup_codex.codex_readiness, "reconcile_setup", lambda **_kwargs: (False, {"state": "verified"}))
    monkeypatch.setattr(setup_codex, "_remove_agents_md_block", lambda: None)
    monkeypatch.setattr(setup_codex, "_remove_skill", lambda: None)
    monkeypatch.setattr(setup_codex.codex_readiness, "reconcile_uninstall", lambda **kwargs: kwargs["uninstall_definition"]())
    config_path.write_text(original, encoding="utf-8")
    assert setup_codex.install() == 0
    installed = config_path.read_bytes()
    assert setup_codex.install() == 0
    assert config_path.read_bytes() == installed
    parsed = tomllib.loads(installed.decode())
    server = parsed["mcp_servers"]["pallium"]
    before = tomllib.loads(original)["mcp_servers"]["pallium"]
    for key in ("cwd", "required", timeout_key, "tool_timeout_sec", "startup_readiness", "enabled", "enabled_tools", "disabled_tools", "default_tools_approval_mode", "tools"):
        if key == "tools":
            assert server[key]["pallium_relay_send"] == before[key]["pallium_relay_send"]
        else:
            assert server[key] == before[key]
    assert server["env"]["CREDENTIAL_SENTINEL"] == "retained-value"
    assert server["env"][unicode_key] == unicode_value
    assert server["env_vars"] == ["CREDENTIAL_SENTINEL", "CODEX_APP_TOOLS_PIPE_PATH", "CODEX_HOME"]
    assert ("startup_timeout_sec" in server) == (timeout_key == "startup_timeout_sec")
    assert parsed["mcp_servers"]["other"] == {"command": "keep"}
    profile_path = tmp_path / ".codex" / "pallium-relay.config.toml"
    profile = tomllib.loads(profile_path.read_text(encoding="utf-8"))["mcp_servers"]["pallium"]
    assert profile["required"] is required
    assert profile["tools"]["pallium_relay_send"] == {"approval_mode": "prompt"}
    assert len(profile["enabled_tools"]) == 8
    assert setup_codex.uninstall() == 0
    assert "pallium" not in tomllib.loads(config_path.read_text(encoding="utf-8"))["mcp_servers"]
    assert not profile_path.exists()


@pytest.mark.parametrize("location", ["base", "profile"])
@pytest.mark.parametrize("settings", [
    '[',
    '[mcp_servers.pallium]\nurl = "https://example.test/mcp"\n',
    '[mcp_servers.pallium]\ncommand = "ssh"\nargs = ["executor"]\n',
    '[mcp_servers.pallium]\ncommand = "python"\nargs = ["custom.py"]\n',
    '[mcp_servers.pallium]\ncommand = "python"\n',
    '[mcp_servers.pallium]\ncommand = ""\n',
    '[mcp_servers.pallium]\nrequired = "false"\n',
    '[mcp_servers.pallium]\ncwd = 7\n',
    '[mcp_servers.pallium]\ncwd = ""\n',
    '[mcp_servers.pallium]\nstartup_readiness = "unknown"\n',
    '[mcp_servers.pallium]\nstartup_timeout_sec = true\n',
    '[mcp_servers.pallium]\nstartup_timeout_sec = -1\n',
    '[mcp_servers.pallium]\nstartup_timeout_sec = 0\n',
    '[mcp_servers.pallium]\nstartup_timeout_sec = nan\n',
    '[mcp_servers.pallium]\nstartup_timeout_sec = inf\n',
    '[mcp_servers.pallium]\nstartup_timeout_sec = 10\nstartup_timeout_ms = 10000\n',
    '[mcp_servers.pallium]\nenv_vars = [7]\n',
    '[mcp_servers.pallium]\nenabled_tools = "all"\n',
    '[mcp_servers.pallium]\ndefault_tools_approval_mode = "unknown"\n',
    '[mcp_servers.pallium.env]\nPALLIUM_MCP_TRANSPORT = "streamable-http"\n',
    '[mcp_servers.pallium.env]\nCREDENTIAL_SENTINEL = 7\n',
    '[mcp_servers.pallium.tools.pallium_relay_send]\napproval_mode = "unknown"\n',
])
def test_codex_setup_prevalidates_both_mcp_files_before_any_write(monkeypatch, tmp_path, location, settings):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    config_path = tmp_path / ".codex" / "config.toml"
    profile_path = tmp_path / ".codex" / "pallium-relay.config.toml"
    config_path.parent.mkdir()
    config_path.write_text(settings if location == "base" else '[mcp_servers.other]\ncommand = "keep"\n', encoding="utf-8")
    profile_path.write_text(settings if location == "profile" else '# retain profile\n', encoding="utf-8")
    before = {path: path.read_bytes() for path in (config_path, profile_path)}
    monkeypatch.setattr(setup_codex, "_write_toml", lambda *_args: pytest.fail("validation wrote a candidate"))
    monkeypatch.setattr(setup_codex, "_write_json", lambda *_args: pytest.fail("validation wrote hooks"))
    monkeypatch.setattr(setup_codex, "_install_skill", lambda: pytest.fail("validation installed a skill"))
    assert setup_codex.install() == 2
    assert {path: path.read_bytes() for path in before} == before


def test_codex_setup_rejects_invalid_generated_profile_before_base_write(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    render_tools = setup_codex._mcp_tools_toml

    def invalid_profile_tools(existing, **kwargs):
        return "[" if len(kwargs.get("managed", ())) == 8 else render_tools(existing, **kwargs)

    monkeypatch.setattr(setup_codex, "_mcp_tools_toml", invalid_profile_tools)
    monkeypatch.setattr(setup_codex, "_write_toml", lambda *_args: pytest.fail("invalid profile wrote a candidate"))
    assert setup_codex.install() == 2
    assert not (tmp_path / ".codex" / "config.toml").exists()
    assert not (tmp_path / ".codex" / "pallium-relay.config.toml").exists()


@pytest.mark.parametrize("names", [[], ["CUSTOM"], ["CODEX_HOME", "CUSTOM"]])
def test_codex_relay_profile_with_its_own_environment_names_gets_the_needed_ones(names):
    content = setup_codex._relay_profile_content(f"[mcp_servers.pallium]\nenv_vars = {json.dumps(names)}\n", {})
    result = setup_codex._pallium_server_from_toml(content)["env_vars"]
    assert result[:len(names)] == names
    assert sorted(result) == sorted({*names, "CODEX_APP_TOOLS_PIPE_PATH", "CODEX_HOME"})


@pytest.mark.parametrize("settings", [
    'enabled_tools = ["pallium_query"]\n',
    'command = "python"\nargs = ["-P", "-m", "app.run", "mcp"]\n',
])
def test_codex_setup_rejects_unsupported_profile_overrides_before_base_write(monkeypatch, tmp_path, settings):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    profile_path = tmp_path / ".codex" / "pallium-relay.config.toml"
    profile_path.parent.mkdir()
    profile_path.write_text('[mcp_servers.pallium]\n' + settings, encoding="utf-8")
    before = profile_path.read_bytes()
    monkeypatch.setattr(setup_codex, "_write_toml", lambda *_args: pytest.fail("unsupported profile wrote a candidate"))
    assert setup_codex.install() == 2
    assert profile_path.read_bytes() == before
    assert not (tmp_path / ".codex" / "config.toml").exists()
