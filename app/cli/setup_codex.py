"""Setup command for Codex integration.

Registers Pallium hooks + MCP server in Codex's config,
and appends agent instructions to global AGENTS.md.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

from app import codex_readiness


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
    return _pallium_repo_root() / "integrations" / "codex" / "hooks"


def _codex_config_path() -> Path:
    return Path.home() / ".codex" / "config.toml"

def _codex_relay_profile_path() -> Path:
    return Path.home() / ".codex" / "pallium-relay.config.toml"


def _codex_hooks_path() -> Path:
    return Path.home() / ".codex" / "hooks.json"


def _codex_agents_md_path() -> Path:
    return Path.home() / ".codex" / "AGENTS.md"


def _codex_skill_src() -> Path:
    """Source SKILL.md for the pallium-memory skill (in-repo)."""
    return (
        _pallium_repo_root()
        / "integrations"
        / "codex"
        / "skills"
        / "pallium-memory"
        / "SKILL.md"
    )


def _codex_skill_dir() -> Path:
    """User-level skill-discovery directory for the pallium-memory skill.

    ``pallium setup codex`` is the primary install path and does not install
    the Codex plugin (the plugin channel is experimental — see
    docs/codex-integration.md), so the plugin's declared ``skills`` dir is not
    deployed by this path. Copy the skill here so the guidance reference in
    AGENTS.md resolves on a plain ``setup codex`` install.
    """
    return Path.home() / ".codex" / "skills" / "pallium-memory"


def _same_skill_tree(left: Path, right: Path) -> bool:
    try:
        left_stat, right_stat = left.lstat(), right.lstat()
        for info in (left_stat, right_stat):
            if stat.S_ISLNK(info.st_mode) or (
                getattr(info, "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
            ):
                return False
        if stat.S_ISREG(left_stat.st_mode) and stat.S_ISREG(right_stat.st_mode):
            return left.read_bytes() == right.read_bytes()
        if not (stat.S_ISDIR(left_stat.st_mode) and stat.S_ISDIR(right_stat.st_mode)):
            return False
        left_entries = {item.name: item for item in left.iterdir()}
        right_entries = {item.name: item for item in right.iterdir()}
        return left_entries.keys() == right_entries.keys() and all(
            _same_skill_tree(item, right_entries[name])
            for name, item in left_entries.items()
        )
    except OSError:
        return False


def _install_skill() -> None:
    """Stage and atomically activate the complete Pallium-managed skill tree."""
    source_dir = _codex_skill_src().parent
    dest_dir = _codex_skill_dir()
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
        if _same_skill_tree(staged, dest_dir):
            return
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
    skill_dir = _codex_skill_dir()
    if skill_dir.exists():
        shutil.rmtree(skill_dir, ignore_errors=True)


def _quote_hook_arg(value: str) -> str:
    if sys.platform == "win32":
        if any(c.isspace() or c in "'&|;<>()^`" for c in value):
            return f'"{value}"'
        return value
    return shlex.quote(value)


def _hook_command(script_name: str) -> str:
    python = _python_executable().replace("\\", "/")
    script = str(_hooks_dir() / script_name).replace("\\", "/")
    return f"{_quote_hook_arg(python)} {_quote_hook_arg(script)}"


def _mcp_command() -> str:
    return _python_executable().replace("\\", "/")


def _path_for_env(path: Path) -> str:
    return str(path).replace("\\", "/")


def _mcp_pythonpath_entries() -> list[str]:
    """Paths needed when Codex launches MCP via `python -P -m app.run mcp`."""
    entries: list[Path] = [_pallium_repo_root()]

    local_site = _pallium_repo_root() / ".local" / "test-env" / "site-packages"
    if local_site.exists():
        entries.append(local_site)

    for parent in Path(sys.executable).resolve().parents:
        candidate = parent / "pallium-venv" / "Lib" / "site-packages"
        if candidate.exists():
            entries.append(candidate)
            win32 = candidate / "win32"
            win32_lib = win32 / "lib"
            if win32.exists():
                entries.append(win32)
            if win32_lib.exists():
                entries.append(win32_lib)
            break

    existing = os.environ.get("PYTHONPATH")
    if existing:
        for part in existing.split(os.pathsep):
            if part:
                entries.append(Path(part))

    out: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        text = _path_for_env(entry)
        key = text.lower() if sys.platform == "win32" else text
        if key not in seen:
            seen.add(key)
            out.append(text)
    return out


def _mcp_path_entries() -> list[str]:
    entries: list[str] = []
    for py_path in _mcp_pythonpath_entries():
        pywin32 = Path(py_path) / "pywin32_system32"
        if pywin32.exists():
            entries.append(_path_for_env(pywin32))
    return entries


def _toml_inline_string(value: str) -> str:
    # TOML allows Unicode scalars but still requires DEL to be escaped.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _mcp_env_toml(port: int, existing: dict[str, str] | None = None) -> str:
    """Render process-wide MCP settings without pinning one project scope.

    Standard setup serves Codex tasks across projects. Hooks inject each task's
    trusted container scope into its turn for Relay callers to copy; an
    intentional hookless integration may configure PALLIUM_CONTAINER_REF.
    """
    values = dict(existing or {})
    values.update(
        {
            "PALLIUM_MCP_TRANSPORT": "stdio",
            "PALLIUM_BASE_URL": f"http://localhost:{port}",
            "PALLIUM_AGENT_REF": "codex",
            "PYTHONPATH": os.pathsep.join(_mcp_pythonpath_entries()),
        }
    )
    path_value = os.pathsep.join(_mcp_path_entries())
    if path_value:
        values["PATH"] = path_value
    pairs = [
        f"{_toml_key(key)} = {_toml_inline_string(value)}"
        for key, value in values.items()
    ]
    return "{ " + ", ".join(pairs) + " }"


# -- TOML helpers (minimal, stdlib-only) --


def _read_toml(path: Path) -> str:
    """Read TOML file as raw text. Returns empty string if not exists."""
    if path.exists():
        return path.read_text(encoding="utf-8")
    return ""


def _write_toml(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _parse_toml(content: str) -> dict:
    try:
        return tomllib.loads(content)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError("Codex config candidate is invalid TOML") from exc


def _pallium_server_from_toml(content: str) -> dict:
    parsed = _parse_toml(content)
    servers = parsed.get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise ValueError("Codex mcp_servers must be a table")
    server = servers.get("pallium", {})
    if not isinstance(server, dict):
        raise ValueError("Codex Pallium MCP configuration must be a table")
    return server


def _toml_key(value: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]+", value):
        return value
    return _toml_inline_string(value)


def _mcp_tools_toml(existing: dict, *, managed: tuple[str, ...] = (
    "pallium_relay_send", "pallium_relay_reply",
    "pallium_relay_ack", "pallium_relay_receive",
)) -> str:
    values = {name: {"approval_mode": "approve"} for name in managed}
    values.update(existing)
    tools = []
    for name, settings in values.items():
        if (not isinstance(name, str) or not isinstance(settings, dict)
                or set(settings) != {"approval_mode"}
                or settings["approval_mode"] not in ("auto", "prompt", "writes", "approve")):
            raise ValueError("Unsupported custom Pallium MCP tool configuration")
        tools.append(
            f"{_toml_key(name)} = {{ approval_mode = "
            f"{_toml_inline_string(settings['approval_mode'])} }}"
        )
    return "{ " + ", ".join(tools) + " }"


_MCP_ENV_VARS = ("CODEX_APP_TOOLS_PIPE_PATH", "CODEX_HOME")


def _mcp_settings_toml(existing: dict, defaults: dict) -> str:
    """Preserve supported local settings; refuse forms setup cannot round-trip."""
    strings = {"cwd", "startup_readiness", "default_tools_approval_mode"}
    lists = {"env_vars", "enabled_tools", "disabled_tools"}
    booleans = {"required", "enabled"}
    numbers = {"startup_timeout_sec", "startup_timeout_ms", "tool_timeout_sec"}
    if set(existing) - strings - lists - booleans - numbers - {"command", "args", "env", "tools"}:
        raise ValueError("Unsupported custom Pallium MCP server setting")
    command = existing.get("command", "")
    args = existing.get("args", [])
    name = command.replace("\\", "/").rsplit("/", 1)[-1] if isinstance(command, str) else ""
    legacy = name.lower() in ("pallium-mcp", "pallium-mcp.exe")
    if (not isinstance(command, str) or not isinstance(args, list)
            or ("command" in existing and not command)
            or (command and not legacy and not re.fullmatch(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?", name, re.IGNORECASE))
            or (legacy and args not in ([], ["--stdio"]))
            or (not legacy and args not in (["-m", "app.run", "mcp"], ["-P", "-m", "app.run", "mcp"])
                and (command or args))):
        raise ValueError("Unsupported custom Pallium MCP executor")
    if "startup_timeout_sec" in existing and "startup_timeout_ms" in existing:
        raise ValueError("Conflicting Pallium MCP startup timeouts")
    values = {**defaults, **{key: value for key, value in existing.items()
                            if key in strings | lists | booleans | numbers}}
    if "startup_timeout_ms" in existing:
        values.pop("startup_timeout_sec", None)
    for key, value in values.items():
        valid = (
            (key in strings and isinstance(value, str))
            or (key in lists and isinstance(value, list) and all(isinstance(item, str) for item in value))
            or (key in booleans and type(value) is bool)
            or (key in numbers and type(value) in (int, float) and 0 < value < float("inf"))
        )
        if (not valid or (key == "cwd" and not value.strip())
                or (key == "startup_readiness" and value not in ("connection", "catalog"))
                or (key == "default_tools_approval_mode" and value not in ("auto", "prompt", "writes", "approve"))):
            raise ValueError("Unsupported custom Pallium MCP setting value")
    if "env_vars" in values:
        values["env_vars"] = [*values["env_vars"], *(
            name for name in _MCP_ENV_VARS if name not in values["env_vars"])]
    return "".join(f"{key} = {json.dumps(value, ensure_ascii=False, allow_nan=False)}\n" for key, value in values.items()).replace("\x7f", "\\u007f")


def _toml_multiline_delimiter(line: str, active: str | None) -> str | None:
    """Track multiline TOML strings so their contents cannot look like headers."""
    index = 0
    while index < len(line):
        if active is not None:
            quote = active[0]
            if quote == '"' and line[index] == "\\":
                index += 2
                continue
            if line[index] == quote:
                run_end = index
                while run_end < len(line) and line[run_end] == quote:
                    run_end += 1
                if run_end - index >= 3:
                    # TOML permits one or two quote characters immediately
                    # before a multiline delimiter; the whole run closes it.
                    index = run_end
                    active = None
                    continue
                index = run_end
                continue
            index += 1
            continue

        if line[index] == "#":
            return None
        if line.startswith(('"""', "'''"), index):
            active = line[index:index + 3]
            index += 3
            continue
        if line[index] == '"':
            index += 1
            while index < len(line):
                if line[index] == "\\":
                    index += 2
                elif line[index] == '"':
                    index += 1
                    break
                else:
                    index += 1
            continue
        if line[index] == "'":
            closing = line.find("'", index + 1)
            if closing < 0:
                return None
            index = closing + 1
            continue
        index += 1
    return active


def _features_section(content: str) -> slice | None:
    start, offset, multiline = None, 0, None
    for line in content.splitlines(keepends=True):
        if multiline is None and line.lstrip().startswith("["):
            try:
                tomllib.loads(content[:offset])
                header = tomllib.loads(line)
            except tomllib.TOMLDecodeError:
                header = {}
            if header:
                if start is not None:
                    return slice(start, offset)
                if header == {"features": {}}:
                    start = offset
        multiline = _toml_multiline_delimiter(line, multiline)
        offset += len(line)
    return slice(start, offset) if start is not None else None


def _update_feature_flag_body(body: str, *, enable_hooks: bool) -> str:
    """Change only actual managed assignments, never multiline string content."""
    kept, multiline, hooks_present = [], None, False
    for line in body.splitlines(keepends=True):
        if multiline is None:
            try:
                values = tomllib.loads(line)
            except tomllib.TOMLDecodeError:
                values = {}
            if "codex_hooks" in values:
                if type(values["codex_hooks"]) is not bool:
                    raise ValueError("Unsupported Codex legacy hook feature value")
                continue
            if enable_hooks and "hooks" in values:
                if type(values["hooks"]) is not bool:
                    raise ValueError("Unsupported Codex hook feature value")
                hooks_present = True
                if values["hooks"] is False:
                    line = line.replace("false", "true", 1)
        kept.append(line)
        multiline = _toml_multiline_delimiter(line, multiline)
    if enable_hooks and not hooks_present:
        kept.insert(0, "hooks = true\n")
    return "".join(kept)


def _ensure_feature_flag(content: str) -> str:
    """Migrate Pallium's legacy feature flag within Codex's features section."""
    section = _features_section(content)
    if section is None:
        if content and not content.endswith("\n"):
            content += "\n"
        return content + "\n[features]\nhooks = true\n"
    header, _, body = content[section].partition("\n")
    body = _update_feature_flag_body(body, enable_hooks=True)
    return content[:section.start] + header + "\n" + body + content[section.stop:]


def _ensure_mcp_server(content: str, port: int = 19836) -> str:
    """Ensure [mcp_servers.pallium] section exists in config.toml with correct port."""
    existing_server = _pallium_server_from_toml(content)
    existing_env = existing_server.get("env", {})
    existing_tools = existing_server.get("tools", {})
    if not isinstance(existing_env, dict) or any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in existing_env.items()
    ):
        raise ValueError("Unsupported custom Pallium MCP environment")
    if not isinstance(existing_tools, dict):
        raise ValueError("Unsupported custom Pallium MCP tools")
    if existing_env.get("PALLIUM_MCP_TRANSPORT", "stdio") != "stdio":
        raise ValueError("Unsupported custom Pallium MCP transport")
    settings = _mcp_settings_toml(existing_server, {
        "env_vars": list(_MCP_ENV_VARS),
        "cwd": _codex_config_path().parent.resolve().as_posix(),
        "required": True,
        "startup_timeout_sec": 10,
        "tool_timeout_sec": 30,
        "default_tools_approval_mode": "prompt",
    })
    content = _remove_mcp_server(content)

    mcp_block = (
        '\n[mcp_servers.pallium]\n'
        f'command = "{_mcp_command()}"\n'
        'args = ["-P", "-m", "app.run", "mcp"]\n'
        + settings
        + f'env = {_mcp_env_toml(port, existing=existing_env)}\n'
        + f'tools = {_mcp_tools_toml(existing_tools)}\n'
    )

    if content and not content.endswith("\n"):
        content += "\n"
    content += mcp_block
    _parse_toml(content)
    return content


def _remove_mcp_server(content: str) -> str:
    """Remove the Pallium table and every descendant while preserving siblings."""
    kept: list[str] = []
    in_pallium_subtree = False
    multiline_string: str | None = None
    offset = 0
    for line in content.splitlines(keepends=True):
        line_start = offset
        offset += len(line)
        stripped = line.strip()
        if multiline_string is None and stripped.startswith("["):
            try:
                tomllib.loads(content[:line_start])
                header = tomllib.loads(line)
            except tomllib.TOMLDecodeError:
                header = {}
            if header:
                servers = header.get("mcp_servers", {})
                is_pallium_table = isinstance(servers, dict) and "pallium" in servers
                in_pallium_subtree = is_pallium_table
                if is_pallium_table:
                    if kept and not kept[-1].strip():
                        kept.pop()
                    multiline_string = _toml_multiline_delimiter(line, multiline_string)
                    continue
        if not in_pallium_subtree:
            kept.append(line)
        multiline_string = _toml_multiline_delimiter(line, multiline_string)
    return "".join(kept)


def _remove_feature_flag(content: str) -> str:
    """Remove only Pallium's deprecated flag; modern hooks are shared state."""
    section = _features_section(content)
    if section is None:
        return content
    header, _, body = content[section].partition("\n")
    body = _update_feature_flag_body(body, enable_hooks=False)
    replacement = header + "\n" + body if body.strip() else ""
    return content[:section.start] + replacement + content[section.stop:]


def _relay_profile_content(content: str, base_server: dict) -> str:
    managed = (
        "pallium_relay_send", "pallium_relay_reply", "pallium_relay_ack", "pallium_relay_receive",
        "pallium_relay_trace", "pallium_search_history_by_work_ref", "pallium_search_history", "pallium_expand_source",
    )
    existing = _pallium_server_from_toml(content)
    settings = _mcp_settings_toml(existing, {
        "required": base_server.get("required", True),
        "enabled_tools": list(managed),
        "default_tools_approval_mode": base_server.get("default_tools_approval_mode", "prompt"),
    })
    enabled = existing.get("enabled_tools", list(managed))
    if set(enabled) - set(managed) or "command" in existing or "args" in existing:
        raise ValueError("Unsupported custom Pallium Relay profile transport or tool exposure")
    env = existing.get("env", {})
    tools = existing.get("tools", {})
    if not isinstance(env, dict) or any(not isinstance(value, str) for value in env.values()):
        raise ValueError("Unsupported custom Pallium MCP environment")
    if not isinstance(tools, dict):
        raise ValueError("Unsupported custom Pallium MCP tools")
    if env.get("PALLIUM_MCP_TRANSPORT", "stdio") != "stdio":
        raise ValueError("Unsupported custom Pallium MCP transport")
    block = "\n[mcp_servers.pallium]\n" + settings
    if env:
        block += "env = { " + ", ".join(f"{_toml_key(key)} = {_toml_inline_string(value)}" for key, value in env.items()) + " }\n"
    inherited_tools = {name: value for name, value in base_server.get("tools", {}).items() if name in managed}
    block += f"tools = {_mcp_tools_toml({**inherited_tools, **tools}, managed=managed)}\n"
    result = _remove_mcp_server(content).rstrip("\n") + block
    _parse_toml(result)
    return result


def _install_relay_profile(content: str | None = None) -> None:
    """Install the prevalidated dedicated overlay, or prepare it for direct callers."""
    if content is None:
        content = _relay_profile_content(
            _read_toml(_codex_relay_profile_path()),
            _pallium_server_from_toml(_read_toml(_codex_config_path())),
        )
    _write_toml(_codex_relay_profile_path(), content)


def _remove_relay_profile() -> None:
    _codex_relay_profile_path().unlink(missing_ok=True)

# -- Hooks JSON --


def _read_json(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8-sig"))
    return {}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _parsed_managed_hook(hook: object) -> tuple[str, str, str] | None:
    """Return the script name, Python, and path for one owned direct hook."""
    if not isinstance(hook, dict) or hook.get("type") != "command":
        return None
    command = hook.get("command")
    if not isinstance(command, str) or "\r" in command or "\n" in command:
        return None
    try:
        lexer = shlex.shlex(
            command.replace("\\", "/"),
            posix=True,
            punctuation_chars="&|;<>()^`",
        )
        lexer.whitespace_split = True
        lexer.commenters = ""
        parts = list(lexer)
    except ValueError:
        return None
    if len(parts) != 2:
        return None

    python, script = parts
    python_name = python.rsplit("/", 1)[-1]
    if "/" in python and not re.match(r"^(?:[A-Za-z]:/|/)", python):
        return None
    if not re.fullmatch(
        r"python(?:w)?(?:\d+(?:\.\d+)*)?(?:\.exe)?",
        python_name,
        flags=re.IGNORECASE,
    ):
        return None
    if not re.match(r"^(?:[A-Za-z]:/|/)", script):
        return None

    normalized_script = script.casefold()
    for script_name in ("session_start.py", "user_prompt_submit.py", "stop.py"):
        suffix = f"/integrations/codex/hooks/{script_name}"
        if normalized_script.endswith(suffix):
            return script_name, python, script
    return None


def _managed_hook_script(hook: object) -> str | None:
    """Return the Pallium script owned by a direct Python hook command."""
    parsed = _parsed_managed_hook(hook)
    return parsed[0] if parsed else None


def _file_state(path: Path) -> str:
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unknown"
    return "live" if stat.S_ISREG(mode) else "missing"


def _executable_state(command: str) -> str:
    if "/" not in command:
        try:
            resolved = shutil.which(command)
        except OSError:
            return "unknown"
        return "unknown" if resolved is None else _file_state(Path(resolved))
    return _file_state(Path(command))


def _checkout_identity(script: str, script_name: str) -> str | None:
    suffix = f"/integrations/codex/hooks/{script_name}"
    if not script.casefold().endswith(suffix):
        return None
    try:
        root = Path(script[: -len(suffix)]).resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None
    return os.path.normcase(os.path.normpath(str(root)))


def _existing_hook_checkout_state(hooks_data: dict) -> tuple[bool, bool]:
    """Return (live foreign checkout found, inspection uncertain)."""
    desired = _checkout_identity(
        str(_hooks_dir() / "user_prompt_submit.py").replace("\\", "/"),
        "user_prompt_submit.py",
    )
    if desired is None:
        return False, True

    foreign = False
    hooks_by_event = hooks_data.get("hooks", {})
    if not isinstance(hooks_by_event, dict):
        return False, False
    for entries in hooks_by_event.values():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get("hooks"), list)
            ):
                continue
            for hook in entry["hooks"]:
                parsed = _parsed_managed_hook(hook)
                if parsed is None:
                    continue
                script_name, python, script = parsed
                source = _checkout_identity(script, script_name)
                if source is None:
                    return False, True
                if source == desired:
                    continue
                script_state = _file_state(Path(script))
                if script_state == "missing":
                    continue
                python_state = _executable_state(python)
                if python_state == "missing":
                    continue
                if "unknown" in {python_state, script_state}:
                    return False, True
                if python_state == script_state == "live":
                    foreign = True
    return foreign, False

def _without_managed_hooks(entries: list) -> list:
    """Remove Pallium hook objects while preserving peer wrappers and order."""
    cleaned: list = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
            cleaned.append(entry)
            continue
        hooks = entry["hooks"]
        remaining = [hook for hook in hooks if _managed_hook_script(hook) is None]
        if len(remaining) == len(hooks):
            cleaned.append(entry)
        elif remaining:
            updated = dict(entry)
            updated["hooks"] = remaining
            cleaned.append(updated)
    return cleaned


def _register_hooks(hooks_data: dict) -> dict:
    """Reconcile Pallium hooks in Codex hooks.json across checkout paths."""
    hooks_by_event = hooks_data.setdefault("hooks", {})
    hook_defs = [
        ("SessionStart", "session_start.py", 8, "Loading memory", "startup|resume|compact"),
        ("UserPromptSubmit", "user_prompt_submit.py", 8, "Retrieving memory", None),
        ("Stop", "stop.py", 15, None, None),
    ]
    expected_events = {event for event, *_ in hook_defs}

    for event in list(hooks_by_event):
        if event not in expected_events:
            cleaned = _without_managed_hooks(hooks_by_event[event])
            if cleaned:
                hooks_by_event[event] = cleaned
            else:
                del hooks_by_event[event]

    for event, script, timeout, status_msg, matcher in hook_defs:
        desired_hook: dict = {
            "type": "command",
            "command": _hook_command(script),
            "timeout": timeout,
        }
        if status_msg:
            desired_hook["statusMessage"] = status_msg

        current_kept = False
        reconciled: list = []
        for entry in hooks_by_event.get(event, []):
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get("hooks"), list)
            ):
                reconciled.append(entry)
                continue
            entry_matcher = entry.get("matcher")
            matcher_matches = (
                entry_matcher == matcher
                if matcher is not None
                else "matcher" not in entry
            )
            original_hooks = entry["hooks"]
            remaining: list = []
            for hook in original_hooks:
                managed_script = _managed_hook_script(hook)
                if managed_script is None:
                    remaining.append(hook)
                elif (
                    not current_kept
                    and managed_script == script
                    and hook == desired_hook
                    and matcher_matches
                ):
                    remaining.append(hook)
                    current_kept = True

            if len(remaining) == len(original_hooks):
                reconciled.append(entry)
            elif remaining:
                updated = dict(entry)
                updated["hooks"] = remaining
                reconciled.append(updated)

        if not current_kept:
            wrapper: dict = {"hooks": [desired_hook]}
            if matcher is not None:
                wrapper["matcher"] = matcher
            reconciled.append(wrapper)
        hooks_by_event[event] = reconciled

    return hooks_data


def _unregister_hooks(hooks_data: dict) -> dict:
    """Remove Pallium hooks from Codex hooks.json across checkout paths."""
    if "hooks" not in hooks_data:
        return hooks_data

    for event in list(hooks_data["hooks"]):
        cleaned = _without_managed_hooks(hooks_data["hooks"][event])
        if cleaned:
            hooks_data["hooks"][event] = cleaned
        else:
            del hooks_data["hooks"][event]

    if not hooks_data["hooks"]:
        del hooks_data["hooks"]
    return hooks_data


# -- AGENTS.md --


def _get_agents_md_block() -> str:
    """Read the AGENTS.md block from the integration directory."""
    block_path = _pallium_repo_root() / "integrations" / "codex" / "AGENTS.md"
    return block_path.read_text(encoding="utf-8")


# Appended to the base AGENTS.md block for the "strong" guidance-strength arm.
# Authored to avoid the token "MANDATORY" and the banned legacy strings so the
# Codex block invariants still hold on the strong variant.
_STRONG_DIRECTIVE = (
    "\n## Resuming prior work\n\n"
    "When you resume or continue prior work on this task, call\n"
    "`pallium_search_history_by_work_ref` first when a valid structural work ref\n"
    "is known; otherwise call `pallium_search_history` before assuming that earlier context is\n"
    "gone. Pull the raw prior turns (a past discussion, an earlier attempt, the\n"
    "original context of a decision) and read them before acting, rather than\n"
    "starting cold.\n\n"
)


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


def _build_agents_md_block(strength: str = "base") -> str:
    """Return the AGENTS.md block variant for the given guidance strength.

    - ``"base"`` (default): the block as-is. It already carries a block-level
      permit nudge; it is NOT a zero-guidance baseline.
    - ``"strong"``: the base block plus an appended "call it first" resume
      directive. The measured contrast is *permit-nudge* vs *permit-nudge +
      call-first*, not presence-vs-absence of guidance.

    An arm-marker comment recording the chosen arm is embedded inside the
    marker-bounded block so an operator can read which arm was installed.
    """
    if strength not in ("base", "strong"):
        raise ValueError(f"unknown guidance strength: {strength!r}")

    block = _get_agents_md_block()
    arm_marker = f"<!-- pallium:guidance-strength={strength} -->"
    block = block.replace(
        "<!-- pallium:start -->\n",
        f"<!-- pallium:start -->\n{arm_marker}\n",
        1,
    )
    if strength == "strong":
        block = block.replace(
            "<!-- pallium:end -->",
            _STRONG_DIRECTIVE + "<!-- pallium:end -->",
            1,
        )
    return block


def _append_agents_md_block(strength: str = "base") -> None:
    path = _codex_agents_md_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    existing = ""
    if path.exists():
        existing = path.read_text(encoding="utf-8")

    block = _build_agents_md_block(strength)
    if "<!-- pallium:start -->" in existing:
        path.write_text(_replace_agents_md_block(existing, block), encoding="utf-8")
        return

    separator = "\n\n" if existing.strip() else ""
    path.write_text(existing + separator + block, encoding="utf-8")


def _replace_agents_md_block(content: str, block: str) -> str:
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


def _remove_agents_md_block() -> None:
    path = _codex_agents_md_path()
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


# -- State dir + service verification --


def _ensure_state_dir() -> None:
    state_dir = Path.home() / ".pallium" / "hooks" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)


def _verify_service(port: int) -> bool:
    url = f"http://localhost:{port}/status"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status == 200
    except Exception:
        return False


# -- Main install/uninstall --


def install(
    port: int = 19836,
    guidance_strength: str = "base",
    *,
    replace_existing_checkout: bool = False,
) -> int:
    print(f"Setting up Pallium Codex integration (port {port})...")

    hooks_path = _codex_hooks_path()
    hooks_data = _read_json(hooks_path)
    foreign, uncertain = _existing_hook_checkout_state(hooks_data)
    if uncertain:
        print(
            "ERROR: Could not safely inspect an existing Pallium Codex hook. "
            "No configuration was changed.",
            file=sys.stderr,
        )
        return 2
    if foreign and not replace_existing_checkout:
        print(
            "ERROR: Existing live Pallium Codex hooks use another checkout. "
            "No configuration was changed. Re-run with "
            "--replace-existing-checkout only for an intentional move.",
            file=sys.stderr,
        )
        return 2

    # 1. Feature flag + MCP in config.toml
    config_path = _codex_config_path()
    config_content = _read_toml(config_path)
    try:
        _parse_toml(config_content)
        config_content = _ensure_feature_flag(config_content)
        config_content = _ensure_mcp_server(config_content, port=port)
        profile_content = _relay_profile_content(
            _read_toml(_codex_relay_profile_path()),
            _pallium_server_from_toml(config_content),
        )
    except ValueError as exc:
        print(
            f"ERROR: Could not safely update Codex MCP configuration: {exc}",
            file=sys.stderr,
        )
        return 2
    _write_toml(config_path, config_content)
    _install_relay_profile(profile_content)
    print(f"  Configured feature flags and MCP server in {config_path}")

    # 2. Register hooks in hooks.json

    hooks_before = json.dumps(hooks_data, sort_keys=True)
    hooks_data = _register_hooks(hooks_data)
    hooks_changed = json.dumps(hooks_data, sort_keys=True) != hooks_before

    def install_hook_definition() -> bool:
        if hooks_changed:
            _write_json(hooks_path, hooks_data)
        return hooks_changed

    hooks_changed, readiness = codex_readiness.reconcile_setup(
        python=_python_executable(),
        script=str(_hooks_dir() / "user_prompt_submit.py"),
        install_definition=install_hook_definition,
    )
    if hooks_changed:
        print(f"  Registered hooks in {hooks_path}")
    else:
        print(f"  Hooks already current in {hooks_path}")

    # 3. Append AGENTS.md block
    _append_agents_md_block(guidance_strength)
    print(f"  Appended Pallium instructions to {_codex_agents_md_path()}")
    print(f"  Guidance-strength arm: {guidance_strength}")

    # 3b. Deploy the pallium-memory skill referenced by the guidance block
    _install_skill()
    print(f"  Installed pallium-memory skill to {_codex_skill_dir()}")

    # 4. Create hook state directory
    _ensure_state_dir()
    print("  Created hook state directory")

    # 5. Verify service
    if _verify_service(port):
        print(f"  Pallium service verified at port {port}")
    else:
        print(f"  WARNING: Pallium service not reachable at port {port}")
        print(f"  Start it with: python -m app.run all --port {port}")

    print("\nConfiguration installed.")
    print("Service reachability was checked above.")
    print("Hook execution state: " + str(readiness.get("state", "unknown")) + " (execution-observed only).")
    print("Codex-owned hook trust: unknown; MCP tool exposure: unknown until Codex confirms both.")
    print("Restart Codex to load this configuration.")
    if hooks_changed:
        print("Hook configuration changed. Review and restart Codex are required.")
        print("Approve the Pallium hook review if prompted.")
        print("Relay wake is ready only after that review.")
        print("Matching hook execution is the readiness evidence; review alone is not verification.")
    elif readiness["state"] == "review_required":
        print("Hook configuration is unchanged, but its existing review and restart are still required.")
    elif readiness["state"] == "verified":
        print("Hook configuration is unchanged; matching UserPromptSubmit execution was observed.")
    else:
        print("Hook configuration is unchanged; execution remains unverified and no new review was created.")
    return 0


def uninstall() -> int:
    print("Removing Pallium Codex integration...")

    # Remove MCP + feature flag from config.toml
    config_path = _codex_config_path()
    if config_path.exists():
        config_content = _read_toml(config_path)
        try:
            _parse_toml(config_content)
            config_content = _remove_mcp_server(config_content)
            config_content = _remove_feature_flag(config_content)
            _parse_toml(config_content)
        except ValueError as exc:
            print(f"ERROR: Could not safely update Codex configuration: {exc}", file=sys.stderr)
            return 2
        _write_toml(config_path, config_content)
        print(f"  Removed MCP server and feature flags from {config_path}")
    _remove_relay_profile()

    # Remove hooks from hooks.json and the readiness marker as one transition.
    hooks_path = _codex_hooks_path()

    def uninstall_hook_definition() -> None:
        if hooks_path.exists():
            hooks_data = _read_json(hooks_path)
            hooks_data = _unregister_hooks(hooks_data)
            _write_json(hooks_path, hooks_data)
            print(f"  Removed hooks from {hooks_path}")

    try:
        codex_readiness.reconcile_uninstall(
            uninstall_definition=uninstall_hook_definition,
        )
    except OSError as exc:
        print(
            f"  Warning: could not remove Codex readiness marker: {exc}",
            file=sys.stderr,
        )

    # Remove AGENTS.md block
    _remove_agents_md_block()
    print(f"  Removed Pallium instructions from {_codex_agents_md_path()}")

    # Remove the deployed pallium-memory skill
    _remove_skill()
    print(f"  Removed pallium-memory skill from {_codex_skill_dir()}")

    # Clean hook state directory
    state_dir = Path.home() / ".pallium" / "hooks" / "state"
    if state_dir.exists():
        import shutil
        shutil.rmtree(state_dir, ignore_errors=True)
        print("  Removed hook state directory")

    print("\nDone. Pallium integration removed.")
    return 0


def main(args: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Setup Pallium Codex integration")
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
    parser.add_argument(
        "--replace-existing-checkout",
        action="store_true",
        help=(
            "Replace live Pallium hooks owned by another checkout. "
            "Requires Codex hook review and restart."
        ),
    )
    parser.add_argument(
        "--bridge-shadow-provision", type=Path,
        help="Provision an explicitly approved shadow-only pair policy; do not install or activate MCP",
    )
    parser.add_argument("--expected-policy-revision", type=int, default=None)
    parsed = parser.parse_args(args)

    if parsed.bridge_shadow_provision is not None:
        if (parsed.uninstall or parsed.replace_existing_checkout or parsed.port != 19836
                or parsed.guidance_strength != "base"):
            parser.error("shadow policy provisioning cannot be combined with integration setup options")
        from app.codex_bridge_pipe import ShadowUnavailable, provision_policy

        try:
            provision_policy(
                parsed.bridge_shadow_provision,
                expected_revision=parsed.expected_policy_revision or 0,
            )
        except ShadowUnavailable as exc:
            print(f"Shadow policy not provisioned: {exc.category}", file=sys.stderr)
            return 2
        except Exception:
            print("Shadow policy not provisioned: provisioning-failed", file=sys.stderr)
            return 2
        print("Shadow-only policy provisioned. MCP configuration and delivery behavior are unchanged.")
        return 0
    if parsed.expected_policy_revision is not None:
        parser.error("--expected-policy-revision requires --bridge-shadow-provision")
    if parsed.uninstall:
        return uninstall()
    guidance_strength = _normalize_guidance_strength(parsed.guidance_strength)
    return install(
        port=parsed.port,
        guidance_strength=guidance_strength,
        replace_existing_checkout=parsed.replace_existing_checkout,
    )
