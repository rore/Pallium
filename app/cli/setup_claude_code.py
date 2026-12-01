"""Setup command for Claude Code integration.

Registers Pallium hooks + MCP server in Claude Code's settings,
and appends agent instructions to global CLAUDE.md.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from app.claude_wake_binding import (
    binding_fingerprint, binding_for_relay_database, claim_wake_directory, hook_binding_path, read_binding,
    service_marker_path, write_json_atomic,
)


def _pallium_repo_root() -> Path:
    """Walk up from this file to find the repo root (contains app/run.py)."""
    current = Path(__file__).resolve().parent
    while current != current.parent:
        if (current / "app" / "run.py").exists():
            return current
        current = current.parent
    return Path(__file__).resolve().parent.parent.parent


def _python_executable() -> str:
    return sys.executable


def _hooks_dir() -> Path:
    return _pallium_repo_root() / "integrations" / "claude-code" / "hooks"


def _claude_settings_path() -> Path:
    return Path.home() / ".claude" / "settings.json"


def _claude_md_path() -> Path:
    return Path.home() / ".claude" / "CLAUDE.md"


def _claude_skill_src() -> Path:
    """Source SKILL.md for the pallium-memory skill (in-repo)."""
    return (
        _pallium_repo_root()
        / "integrations"
        / "claude-code"
        / "skills"
        / "pallium-memory"
        / "SKILL.md"
    )


def _claude_skill_dir() -> Path:
    """User-level skill-discovery directory for the pallium-memory skill."""
    return Path.home() / ".claude" / "skills" / "pallium-memory"


def _install_skill() -> None:
    """Stage and atomically activate the complete Pallium-managed skill tree."""
    source_dir = _claude_skill_src().parent
    dest_dir = _claude_skill_dir()
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix=".pallium-memory-", dir=dest_dir.parent))
    staged = temp_dir / "skill"
    previous = temp_dir / "previous"
    remove_staging = True
    primary_error = None
    try:
        shutil.copytree(source_dir, staged)
        if not (staged / "SKILL.md").is_file():
            raise FileNotFoundError("staged Pallium skill has no SKILL.md")
        had_previous = dest_dir.exists()
        if had_previous:
            # A failed move or restoration must leave recovery files intact.
            remove_staging = False
            dest_dir.rename(previous)
        try:
            staged.rename(dest_dir)
        except BaseException as activation_error:
            if had_previous:
                try:
                    previous.rename(dest_dir)
                except BaseException as restoration_error:
                    activation_error.add_note(
                        f"Restoration failed: {restoration_error!r}. "
                        f"Previous installation retained at {previous}."
                    )
                    raise activation_error from restoration_error
                remove_staging = True
            raise
        remove_staging = True
    except BaseException as error:
        primary_error = error
        if not remove_staging:
            error.add_note(f"Installer recovery directory retained at {temp_dir}.")
        raise
    finally:
        if remove_staging:
            try:
                shutil.rmtree(temp_dir)
            except BaseException as cleanup_error:
                if primary_error is None:
                    cleanup_error.add_note(f"Installer staging directory retained at {temp_dir}.")
                    raise
                primary_error.add_note(
                    f"Could not remove staging directory {temp_dir}: {cleanup_error!r}."
                )

def _remove_skill() -> None:
    """Remove the deployed pallium-memory skill directory (if present)."""
    skill_dir = _claude_skill_dir()
    if skill_dir.exists():
        shutil.rmtree(skill_dir, ignore_errors=True)


def _read_json(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _hook_command(script_name: str) -> str:
    python = _python_executable().replace("\\", "/")
    script = str(_hooks_dir() / script_name).replace("\\", "/")
    return f"{python} {script}"


def _register_mcp(port: int) -> None:
    subprocess.run(["claude", "mcp", "remove", "--scope", "user", "pallium"], check=False)
    pythonpath = str(_pallium_repo_root())
    if existing := os.environ.get("PYTHONPATH"):
        pythonpath += os.pathsep + existing
    subprocess.run(
        [
            "claude", "mcp", "add", "--scope", "user", "pallium",
            "-e", "PALLIUM_MCP_TRANSPORT=stdio",
            "-e", f"PALLIUM_BASE_URL=http://127.0.0.1:{port}",
            "-e", "PALLIUM_AGENT_REF=claude-code",
            "-e", f"PYTHONPATH={pythonpath}",
            "--", _python_executable(), "-m", "app.run", "mcp",
        ],
        check=True,
    )


def _unregister_mcp() -> None:
    subprocess.run(["claude", "mcp", "remove", "--scope", "user", "pallium"], check=False)


def _register_hooks(settings: dict) -> dict:
    if "hooks" not in settings:
        settings["hooks"] = {}

    hook_defs = [
        ("SessionStart", "session_start.py", 8),
        ("SessionEnd", "session_end.py", 8),
        ("UserPromptSubmit", "user_prompt_submit.py", 12),
        ("Stop", "stop.py", 15),
        ("StopFailure", "stop_failure.py", 8),
        ("PreCompact", "pre_compact.py", 8),
    ]

    for event, script, timeout in hook_defs:
        if event not in settings["hooks"]:
            settings["hooks"][event] = []

        existing = settings["hooks"][event]
        command = _hook_command(script)

        managed = []
        for entry in existing:
            if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
                continue
            for hook in entry["hooks"]:
                if not isinstance(hook, dict):
                    continue
                configured = hook.get("command")
                if (
                    isinstance(configured, str)
                    and configured.replace("\\", "/") == command
                ):
                    hook["timeout"] = timeout
                    managed.append(hook)
        if not managed:
            existing.append({
                "matcher": "",
                "hooks": [{"type": "command", "command": command, "timeout": timeout}],
            })

    _reconcile_posttool_hook(settings)
    return settings


def _reconcile_posttool_hook(settings: dict) -> None:
    """Install Pallium PostToolUse only when explicitly enabled."""
    event = "PostToolUse"
    command = _hook_command("post_tool_use.py")
    hooks = settings.setdefault("hooks", {})
    existing = hooks.setdefault(event, [])
    if not isinstance(existing, list):
        return
    def managed(value: object) -> bool:
        return isinstance(value, str) and value.replace("\\", "/") == command
    if os.environ.get("PALLIUM_POSTTOOL_TRIGGERS") == "1":
        already_registered = any(
            isinstance(entry, dict)
            and isinstance(entry.get("hooks"), list)
            and any(isinstance(hook, dict) and managed(hook.get("command")) for hook in entry["hooks"])
            for entry in existing
        )
        if not already_registered:
            existing.append({"matcher": "", "hooks": [{"type": "command", "command": command, "timeout": 8}]})
        return
    filtered_entries = []
    for entry in existing:
        if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
            filtered_entries.append(entry)
            continue
        remaining = [hook for hook in entry["hooks"] if not (isinstance(hook, dict) and managed(hook.get("command")))]
        if remaining:
            updated = dict(entry)
            updated["hooks"] = remaining
            filtered_entries.append(updated)
    if filtered_entries: hooks[event] = filtered_entries
    else: hooks.pop(event, None)


def _unregister_hooks(settings: dict) -> dict:
    hooks_dir_normalized = str(_hooks_dir()).replace("\\", "/")
    if "hooks" not in settings:
        return settings

    for event in list(settings["hooks"].keys()):
        entries = settings["hooks"][event]
        filtered = [
            entry for entry in entries
            if not any(
                hooks_dir_normalized in h.get("command", "").replace("\\", "/")
                for h in entry.get("hooks", [])
            )
        ]
        if filtered:
            settings["hooks"][event] = filtered
        else:
            del settings["hooks"][event]

    if not settings["hooks"]:
        del settings["hooks"]
    return settings


#: Deprecated guidance-strength aliases -> canonical arm. ``tool-only`` was a
#: misnomer: the base block already carries a block-level permit nudge, so the
#: arm is not "tool description only". Kept as a non-breaking alias.
_GUIDANCE_STRENGTH_ALIASES = {"tool-only": "base"}
_GUIDANCE_STRENGTH_CHOICES = ["base", "strong", "tool-only"]


def _normalize_guidance_strength(strength: str) -> str:
    """Map a deprecated guidance-strength alias to its canonical arm.

    Prints a one-line deprecation note when an alias is used so existing
    scripts passing ``tool-only`` keep working (they now install the ``base``
    arm) while surfacing the rename.
    """
    canonical = _GUIDANCE_STRENGTH_ALIASES.get(strength)
    if canonical is not None:
        print(
            f"  NOTE: --guidance-strength '{strength}' is deprecated; "
            f"using '{canonical}' (both arms carry a block-level permit nudge)."
        )
        return canonical
    return strength


def _get_claude_md_block(strength: str = "base") -> str:
    block_file = _pallium_repo_root() / "integrations" / "claude-code" / "claude_md_block.py"
    ns: dict = {}
    exec(compile(block_file.read_text(encoding="utf-8"), block_file, "exec"), ns)
    return ns["get_claude_md_block"](strength)


def _replace_claude_md_block(content: str, block: str) -> str:
    """Replace the marker-bounded Pallium block in ``content`` with ``block``.

    Appends the block if no existing markers are found. Mirrors the Codex
    replace behaviour so re-installing with a different --guidance-strength
    rewrites the block instead of silently no-op'ing.
    """
    start_marker = "<!-- pallium:start -->"
    end_marker = "<!-- pallium:end -->"

    start_idx = content.find(start_marker)
    end_idx = content.find(end_marker)
    if start_idx == -1 or end_idx == -1:
        separator = "\n\n" if content.strip() else ""
        return content + separator + block

    end_idx += len(end_marker)
    before = content[:start_idx].rstrip("\n")
    after = content[end_idx:].lstrip("\n")
    separator_before = "\n\n" if before else ""
    separator_after = "\n\n" if after else ""
    return before + separator_before + block + separator_after + after


def _append_claude_md_block(strength: str = "base") -> None:
    block = _get_claude_md_block(strength)

    path = _claude_md_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    existing = ""
    if path.exists():
        existing = path.read_text(encoding="utf-8")

    if "<!-- pallium:start -->" in existing:
        path.write_text(_replace_claude_md_block(existing, block), encoding="utf-8")
        return

    separator = "\n\n" if existing.strip() else ""
    path.write_text(existing + separator + block, encoding="utf-8")


def _remove_claude_md_block() -> None:
    path = _claude_md_path()
    if not path.exists():
        return

    content = path.read_text(encoding="utf-8")
    start_marker = "<!-- pallium:start -->"
    end_marker = "<!-- pallium:end -->"

    start_idx = content.find(start_marker)
    end_idx = content.find(end_marker)
    if start_idx == -1 or end_idx == -1:
        return

    end_idx += len(end_marker)
    before = content[:start_idx].rstrip("\n")
    after = content[end_idx:].lstrip("\n")
    separator = "\n\n" if before and after else ""
    path.write_text(before + separator + after, encoding="utf-8")


def _ensure_state_dir() -> None:
    state_dir = Path.home() / ".pallium" / "hooks" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)


def _verify_service(port: int) -> bool:
    url = f"http://localhost:{port}/status"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            if resp.status != 200:
                return False
            try:
                status_data = json.loads(resp.read())
                funnel = status_data.get("historical_lookup_funnel")
                if isinstance(funnel, dict):
                    armed = "armed" if funnel.get("armed") else "not armed"
                    print(f"  Historical-lookup reuse funnel: {armed}")
            except Exception:
                pass
            return True
    except Exception:
        return False


def _service_binding_id(port: int) -> str | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
            value = json.load(response).get("claude_wake_binding_id")
        return value if isinstance(value, str) and len(value) == 64 else None
    except (OSError, ValueError, AttributeError):
        return None


def _resolve_wake_binding(port: int, *, online: bool) -> dict[str, object] | None:
    if online:
        marker = read_binding(service_marker_path(port))
        return marker if marker is not None and binding_fingerprint(marker) == _service_binding_id(port) else None
    relay_url = os.environ.get("PALLIUM_RELAY_SQLITE_URL")
    if relay_url is None and port == 19836:
        relay_url = f"sqlite:///{Path.home() / '.pallium' / 'data' / 'pallium-relay.db'}"
    binding = binding_for_relay_database(relay_url) if relay_url else None
    return {"port": port, **binding} if binding is not None else None


def install(port: int = 19836, guidance_strength: str = "base") -> int:
    print(f"Setting up Pallium Claude Code integration (port {port})...")
    online = _verify_service(port)
    try:
        binding = _resolve_wake_binding(port, online=online)
        if binding is None:
            print("  Error: Claude wake target is unbound; start the service or provide PALLIUM_RELAY_SQLITE_URL for offline setup.", file=sys.stderr)
            return 1
        claim_wake_directory(binding)
    except (OSError, ValueError) as exc:
        print(f"  Error: Claude wake binding rejected: {exc}", file=sys.stderr)
        return 1

    _register_mcp(port)
    print(f"  Registered MCP server (user scope)")

    settings_path = _claude_settings_path()
    settings = _read_json(settings_path)
    settings = _register_hooks(settings)
    _write_json(settings_path, settings)
    print(f"  Registered hooks in {settings_path}")

    _append_claude_md_block(guidance_strength)
    print(f"  Appended Pallium instructions to {_claude_md_path()}")
    print(f"  Guidance-strength arm: {guidance_strength}")

    _install_skill()
    print(f"  Installed pallium-memory skill to {_claude_skill_dir()}")

    _ensure_state_dir()
    print("  Created hook state directory")

    if online:
        print(f"  Pallium service verified at port {port}")
    else:
        print(f"  WARNING: Pallium service not reachable at port {port}")
        print(f"  Start it with: python -m app.run all --port {port}")

    write_json_atomic(hook_binding_path(), binding)
    print("\nDone. Pallium is now integrated with Claude Code.")
    return 0


def uninstall() -> int:
    hook_binding_path().unlink(missing_ok=True)
    print("Removing Pallium Claude Code integration...")

    _unregister_mcp()
    print("  Removed MCP server")

    settings_path = _claude_settings_path()
    settings = _read_json(settings_path)
    settings = _unregister_hooks(settings)
    _write_json(settings_path, settings)
    print(f"  Removed hooks from {settings_path}")

    _remove_claude_md_block()
    print(f"  Removed Pallium instructions from {_claude_md_path()}")

    _remove_skill()
    print(f"  Removed pallium-memory skill from {_claude_skill_dir()}")

    state_dir = Path.home() / ".pallium" / "hooks" / "state"
    if state_dir.exists():
        import shutil
        shutil.rmtree(state_dir, ignore_errors=True)
        print("  Removed hook state directory")

    print("\nDone. Pallium integration removed.")
    return 0


def main(args: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Setup Pallium integration")
    parser.add_argument(
        "target",
        choices=["claude-code"],
        help="Integration target",
    )
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove the integration",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=19836,
        help="Pallium service port (default: 19836)",
    )
    parser.add_argument(
        "--guidance-strength",
        choices=_GUIDANCE_STRENGTH_CHOICES,
        default="base",
        help=(
            "Which memory-guidance block variant to install: 'base' "
            "(block-level permit nudge, default) or 'strong' (base plus a "
            "'call it first' resume directive). Both arms carry a permit "
            "nudge — the contrast is call-first, not guidance presence. "
            "'tool-only' is a deprecated alias for 'base'. Records the arm in "
            "setup output and inside the installed block."
        ),
    )
    parsed = parser.parse_args(args)

    if parsed.uninstall:
        return uninstall()
    guidance_strength = _normalize_guidance_strength(parsed.guidance_strength)
    return install(port=parsed.port, guidance_strength=guidance_strength)
