"""Tests for MCP environment-based context resolution."""

from __future__ import annotations

import subprocess
import sys

import pytest

from app.mcp.context import PalliumContext, _canonicalize_container_ref, resolve_context

def test_server_module_import_does_not_require_optional_mcp_package() -> None:
    script = """
import builtins
original_import = builtins.__import__
def without_mcp(name, *args, **kwargs):
    if name == 'mcp' or name.startswith('mcp.'):
        raise ModuleNotFoundError(name)
    return original_import(name, *args, **kwargs)
builtins.__import__ = without_mcp
import app.mcp.server
"""
    subprocess.run([sys.executable, "-c", script], check=True)


class TestResolveContext:
    """resolve_context merges explicit params with env var defaults."""

    def test_all_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PALLIUM_BASE_URL", "http://localhost:8000")
        monkeypatch.setenv("PALLIUM_CONTAINER_REF", "slack:channel:C04ABC")
        monkeypatch.setenv("PALLIUM_THREAD_REF", "slack:thread:C04ABC:123")
        monkeypatch.setenv("PALLIUM_ACTOR_REF", "slack:user:U789")
        monkeypatch.setenv("PALLIUM_AGENT_REF", "claude-code")
        monkeypatch.setenv("PALLIUM_VISIBILITY", "container")

        ctx = resolve_context()
        assert ctx.base_url == "http://localhost:8000"
        assert ctx.container_ref == "slack:channel:C04ABC"
        assert ctx.thread_ref == "slack:thread:C04ABC:123"
        assert ctx.actor_ref == "slack:user:U789"
        assert ctx.agent_ref == "claude-code"
        assert ctx.visibility == "container"

    def test_explicit_overrides_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PALLIUM_CONTAINER_REF", "env-container")
        monkeypatch.setenv("PALLIUM_BASE_URL", "http://localhost:8000")

        ctx = resolve_context(container_ref="explicit-container")
        assert ctx.container_ref == "explicit-container"

    def test_explicit_none_falls_through_to_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PALLIUM_CONTAINER_REF", "env-container")
        monkeypatch.setenv("PALLIUM_BASE_URL", "http://localhost:8000")

        ctx = resolve_context(container_ref=None)
        assert ctx.container_ref == "env-container"

    def test_missing_env_returns_none_fields(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PALLIUM_BASE_URL", "http://localhost:8000")
        monkeypatch.delenv("PALLIUM_CONTAINER_REF", raising=False)
        monkeypatch.delenv("PALLIUM_THREAD_REF", raising=False)
        monkeypatch.delenv("PALLIUM_ACTOR_REF", raising=False)
        monkeypatch.delenv("PALLIUM_AGENT_REF", raising=False)
        monkeypatch.delenv("PALLIUM_VISIBILITY", raising=False)

        ctx = resolve_context()
        assert ctx.base_url == "http://localhost:8000"
        assert ctx.container_ref is None
        assert ctx.thread_ref is None
        assert ctx.actor_ref is None
        assert ctx.agent_ref is None
        assert ctx.visibility is None

    def test_missing_base_url_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("PALLIUM_BASE_URL", raising=False)

        ctx = resolve_context()
        assert ctx.base_url is None


class TestPalliumContext:
    """PalliumContext.is_configured checks base_url presence."""

    def test_configured_when_base_url_set(self) -> None:
        ctx = PalliumContext(base_url="http://localhost:8000")
        assert ctx.is_configured is True

    def test_not_configured_when_base_url_none(self) -> None:
        ctx = PalliumContext(base_url=None)
        assert ctx.is_configured is False
@pytest.mark.parametrize(
    "value",
    [
        "git:github.com/Owner/Repo",
        "GIT:GITHUB.COM/Owner/Repo/",
        "Git:GitHub.Com/Owner/Repo.git",
        "git:github.com/Owner/Repo.git/",
    ],
)
def test_github_container_forms_canonicalize(value: str) -> None:
    assert _canonicalize_container_ref(value) == "git:github.com/owner/repo"


def test_github_container_canonicalization_is_idempotent() -> None:
    canonical = "git:github.com/owner/repo"
    assert _canonicalize_container_ref(_canonicalize_container_ref(canonical)) == canonical


def test_github_container_canonicalization_applies_to_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PALLIUM_BASE_URL", "http://localhost:8000")
    monkeypatch.setenv("PALLIUM_CONTAINER_REF", "GIT:GITHUB.COM/Owner/Repo.GIT/")
    assert resolve_context().container_ref == "git:github.com/owner/repo"


@pytest.mark.parametrize(
    "value",
    [
        "git:gitlab.com/Owner/Repo.git",
        "GitHub:Owner/Repo.git",
        "git:github.com/Owner/Repo/extra",
        "slack:Channel:CaseSensitive",
    ],
)
def test_unknown_container_refs_are_preserved(value: str) -> None:
    assert _canonicalize_container_ref(value) == value


def test_codex_thread_ref_ignores_runtime_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PALLIUM_AGENT_REF", "codex")
    monkeypatch.delenv("PALLIUM_THREAD_REF", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "codex-session-123")
    assert resolve_context().thread_ref is None


def test_codex_thread_ref_ignores_session_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PALLIUM_AGENT_REF", "codex")
    monkeypatch.delenv("PALLIUM_THREAD_REF", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setenv("CODEX_SESSION_ID", "codex-session-456")
    assert resolve_context().thread_ref is None


def test_explicit_thread_ref_overrides_runtime_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PALLIUM_AGENT_REF", "codex")
    monkeypatch.setenv("PALLIUM_THREAD_REF", "pallium-session")
    monkeypatch.setenv("CODEX_THREAD_ID", "codex-session")
    assert resolve_context().thread_ref == "pallium-session"


def test_claude_thread_ref_comes_from_parent_session_registry(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import json
    import app.mcp.context as context

    registry = tmp_path / ".claude" / "sessions"
    registry.mkdir(parents=True)
    (registry / "123.json").write_text(
        json.dumps({"pid": 123, "sessionId": "claude-session-456"}), encoding="utf-8"
    )
    monkeypatch.setenv("PALLIUM_AGENT_REF", "claude-code")
    monkeypatch.delenv("PALLIUM_THREAD_REF", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(context.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(context.os, "getppid", lambda: 123)
    assert resolve_context().thread_ref == "claude-session-456"


def test_claude_registry_pid_mismatch_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import json
    import app.mcp.context as context

    registry = tmp_path / ".claude" / "sessions"
    registry.mkdir(parents=True)
    (registry / "123.json").write_text(
        json.dumps({"pid": 999, "sessionId": "wrong-session"}), encoding="utf-8"
    )
    monkeypatch.setenv("PALLIUM_AGENT_REF", "claude-code")
    monkeypatch.delenv("PALLIUM_THREAD_REF", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(context.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(context.os, "getppid", lambda: 123)
    assert resolve_context().thread_ref is None


@pytest.fixture
def claude(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """A running Claude (PID 50) that started this server for session "launched", through launcher 40."""
    import json
    import app.mcp.context as context

    profile = tmp_path / "profile"
    (profile / "sessions").mkdir(parents=True)
    for name in ("PALLIUM_THREAD_REF", "PALLIUM_CONTAINER_REF"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PALLIUM_AGENT_REF", "claude-code")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "launched")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "own-socket")
    monkeypatch.setattr(context, "_ancestor_pids", lambda: [40, 50, 60])
    monkeypatch.setattr(context, "_claude_host_pid", {})
    monkeypatch.setattr(context.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(context.time, "sleep", lambda _seconds: None)

    def write(session="current", *, name=50, folder=profile, **changes):
        (folder / "sessions").mkdir(parents=True, exist_ok=True)
        (folder / "sessions" / f"{name}.json").write_text(json.dumps(
            {"pid": name, "sessionId": session, "messagingSocketPath": "own-socket", **changes}), encoding="utf-8")

    write.path = profile / "sessions" / "50.json"
    return write


def test_claude_session_follows_clear_and_resume_in_a_running_process(claude) -> None:
    for session in ("launched", "after-clear", "launched", "任务-α"):
        claude(session)
        assert resolve_context().thread_ref == session


def test_claude_session_uses_the_default_profile_when_none_is_set(claude, monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    claude("elsewhere")
    claude("default", folder=tmp_path / "home" / ".claude")
    assert resolve_context().thread_ref == "default"


def test_claude_session_skips_files_of_other_processes(claude) -> None:
    claude("left-by-a-crash", name=40, messagingSocketPath="old-socket")  # the launcher reuses its PID
    claude("outer-claude", name=60, messagingSocketPath="outer-socket")
    claude("unrelated", name=70)
    claude("current")
    assert resolve_context().thread_ref == "current"


@pytest.mark.parametrize("change", [
    {"pid": 51}, {"pid": "50"}, {"messagingSocketPath": "other"}, {"messagingSocketPath": None},
    {"session": None}, {"session": ""}, {"session": " x"}, {"session": "x" * 256}, "[]", "{", "gone",
])
@pytest.mark.parametrize("known", [True, False])
def test_claude_session_is_refused_rather_than_stale(claude, change, known) -> None:
    claude("current")
    if known:
        assert resolve_context().thread_ref == "current"
    if change == "gone":
        claude.path.unlink()
    elif isinstance(change, str):
        claude.path.write_text(change, encoding="utf-8")
    else:
        claude(**change)
    assert resolve_context().thread_ref is None, "never the ID inherited at launch"
    claude("later")
    assert resolve_context().thread_ref == "later", "each call looks again"


@pytest.mark.parametrize("session", ["current", "different"])
def test_two_parents_claiming_the_same_socket_name_no_session(claude, session) -> None:
    claude("current")
    claude(session, name=60)
    assert resolve_context().thread_ref is None
    (claude.path.parent / "60.json").unlink()
    assert resolve_context().thread_ref == "current"


def test_a_lost_claude_is_never_replaced_by_another_parent(claude) -> None:
    claude("current")
    assert resolve_context().thread_ref == "current"
    claude.path.unlink()
    claude("other", name=60)
    assert resolve_context().thread_ref is None
    claude("back")
    assert resolve_context().thread_ref == "back"


def test_claude_session_survives_a_file_being_replaced(claude, monkeypatch) -> None:
    import app.mcp.context as context

    claude.path.write_text("{", encoding="utf-8")
    monkeypatch.setattr(context.time, "sleep", lambda _seconds: claude("current"))
    assert resolve_context().thread_ref == "current"


def test_claude_session_is_refused_while_its_parents_are_unknown(claude, monkeypatch) -> None:
    import app.mcp.context as context

    def fail():
        raise RuntimeError("no process list")

    with monkeypatch.context() as broken:
        broken.setattr(context, "_ancestor_pids", fail)
        assert resolve_context().thread_ref is None
    claude("current")
    assert resolve_context().thread_ref == "current"


def test_claude_without_a_socket_keeps_the_inherited_session(claude, monkeypatch) -> None:
    claude("current")
    monkeypatch.delenv("CLAUDE_CODE_MESSAGING_SOCKET")
    assert resolve_context().thread_ref == "launched"


def test_configured_and_supplied_threads_still_win_over_claudes_file(claude, monkeypatch) -> None:
    claude("current")
    assert resolve_context(thread_ref="supplied").thread_ref == "supplied"
    monkeypatch.setenv("PALLIUM_THREAD_REF", "configured")
    assert resolve_context().thread_ref == "configured"


def test_other_runtimes_never_read_claudes_file(claude) -> None:
    claude("current")
    assert resolve_context(agent_ref="codex").thread_ref is None
    assert resolve_context(agent_ref="opencode").thread_ref is None


def test_ancestors_reach_past_a_launcher() -> None:
    import os
    import subprocess
    import sys

    probe = "import os; from app.mcp.context import _ancestor_pids as a; print(*a())"
    launcher = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {probe!r}])"
    found = subprocess.run([sys.executable, "-c", launcher], capture_output=True, text=True, timeout=30)
    pids = [int(pid) for pid in found.stdout.split()]
    assert found.returncode == 0 and pids and len(pids) == len(set(pids)), found.stderr
    if sys.platform in ("win32", "linux"):
        assert os.getpid() in pids[1:]


@pytest.mark.skipif(not __import__("sys").platform.startswith("linux"), reason="reads /proc")
def test_a_partly_readable_parent_chain_is_an_error(monkeypatch) -> None:
    import app.mcp.context as context

    monkeypatch.setattr(context.os, "getppid", lambda: 2**22 + 1)  # above the largest Linux PID
    with pytest.raises(OSError):
        context._ancestor_pids()


@pytest.mark.parametrize("session_id", ["ses_a", "任务-α", "ü" * 255])
def test_opencode_request_session_identity_is_opaque(session_id):
    from app.mcp.context import resolve_opencode_thread_ref

    assert resolve_opencode_thread_ref({"ai.opencode/sessionID": session_id}) == (session_id, None)


@pytest.mark.parametrize("metadata", [None, {}, {"threadId": "codex-task"}, {"unrelated": "value"}])
def test_absent_opencode_metadata_does_not_claim_another_runtime(metadata):
    from app.mcp.context import resolve_opencode_thread_ref

    assert resolve_opencode_thread_ref(metadata) == (None, None)


@pytest.mark.parametrize("session_id", [None, "", " ", " leading", "trailing ", "a\nb", "a\x00b", 3, False, [], {}, "x" * 256])
def test_invalid_opencode_request_identity_fails_closed(session_id):
    from app.mcp.context import resolve_opencode_thread_ref

    identity, error = resolve_opencode_thread_ref({"ai.opencode/sessionID": session_id})
    assert identity is None
    assert error == "invalid OpenCode session identity metadata"


@pytest.mark.parametrize("field", ["threadId", "turnId", "x-codex-turn-metadata", "pallium_hermes"])
def test_mixed_opencode_runtime_metadata_fails_closed(field):
    from app.mcp.context import resolve_opencode_thread_ref

    assert resolve_opencode_thread_ref({"ai.opencode/sessionID": "ses_a", field: {}}) == (
        None, "conflicting OpenCode runtime metadata",
    )


def test_opencode_request_accepts_sdk_metadata_without_changing_it():
    from pydantic import BaseModel, ConfigDict
    from app.mcp.context import resolve_opencode_thread_ref

    class Metadata(BaseModel):
        model_config = ConfigDict(extra="allow")

    metadata = Metadata.model_validate({"ai.opencode/sessionID": "ses_a", "progressToken": "progress"})
    before = metadata.model_dump()
    assert resolve_opencode_thread_ref(metadata) == ("ses_a", None)
    assert metadata.model_dump() == before
