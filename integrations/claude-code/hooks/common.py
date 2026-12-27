"""Shared utilities for Claude Code hook scripts.

Standalone — stdlib only, no imports from Pallium core.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

@dataclass(frozen=True)
class HookDeadline:
    """One monotonic budget shared by all work in a hook process."""

    deadline: float
    reserve: float = 0.0
    clock: Callable[[], float] = time.monotonic

    def remaining(self) -> float:
        return max(0.0, self.deadline - self.clock() - self.reserve)

    def timeout(self, cap: float) -> float:
        return min(max(0.0, cap), self.remaining())


_HOOK_DEADLINE: HookDeadline | None = None


def start_hook_deadline(
    budget: float,
    *,
    host_reserve: float = 0.0,
    clock: Callable[[], float] = time.monotonic,
) -> HookDeadline:
    global _HOOK_DEADLINE
    _HOOK_DEADLINE = HookDeadline(
        clock() + max(0.0, budget),
        max(0.0, host_reserve),
        clock,
    )
    return _HOOK_DEADLINE


def hook_deadline() -> HookDeadline | None:
    return _HOOK_DEADLINE


def remaining_safe_time(deadline: HookDeadline | None = None) -> float:
    current = deadline or _HOOK_DEADLINE
    return current.remaining() if current is not None else float("inf")


def _bounded_timeout(
    cap: float,
    deadline: HookDeadline | None = None,
) -> float:
    current = deadline or _HOOK_DEADLINE
    return current.timeout(cap) if current is not None else cap


def _run_before_deadline(
    operation: Callable[[], Any],
    deadline: HookDeadline | None = None,
) -> Any:
    """Run one blocking operation without letting it outlive the hook budget."""
    timeout = remaining_safe_time(deadline)
    if timeout <= 0:
        raise TimeoutError("hook deadline expired")
    if timeout == float("inf"):
        return operation()

    result: list[Any] = []
    failure: list[BaseException] = []

    def run() -> None:
        try:
            result.append(operation())
        except BaseException as exc:
            failure.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise TimeoutError("hook deadline expired")
    if failure:
        raise failure[0]
    return result[0]


def _read_wake_binding() -> dict[str, object] | None:
    path = Path.home() / ".pallium" / "hooks" / "claude-wake-binding.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or set(value) != {"port", "relay_id", "wake_dir"}:
        return None
    if not isinstance(value["port"], int) or not 1 <= value["port"] <= 65535:
        return None
    if not isinstance(value["relay_id"], str) or len(value["relay_id"]) != 64:
        return None
    if not isinstance(value["wake_dir"], str) or not Path(value["wake_dir"]).is_absolute():
        return None
    return value


_WAKE_BINDING = _read_wake_binding()
_WAKE_PORT_OVERRIDE = os.environ.get("PALLIUM_PORT")
_WAKE_PORT_CONFLICT = (
    _WAKE_BINDING is not None and _WAKE_PORT_OVERRIDE is not None
    and _WAKE_PORT_OVERRIDE != str(_WAKE_BINDING["port"])
)
PALLIUM_PORT = int(_WAKE_BINDING["port"]) if _WAKE_BINDING else int(_WAKE_PORT_OVERRIDE or "19836")
PALLIUM_BASE_URL = f"http://localhost:{PALLIUM_PORT}"
HTTP_TIMEOUT = 6
SUBPROCESS_TIMEOUT = 3
STATE_DIR = Path.home() / ".pallium" / "hooks" / "state"
DEDUP_EXPIRY_SECONDS = 300
RELAY_OUTPUT_BUDGET = 2400
RELAY_NOTICE_RESERVE = len("[Relay: 999+ more; Pallium continues.]") + 2
RELAY_TURN_BUDGET = RELAY_OUTPUT_BUDGET - RELAY_NOTICE_RESERVE
CLAUDE_WAKE_REGISTER_PATH = "/internal/claude-wake/register"
_WAKE_DIR_OVERRIDE = os.environ.get("PALLIUM_CLAUDE_WAKE_DIR")
_WAKE_DIR_CONFLICT = (
    _WAKE_BINDING is not None and _WAKE_DIR_OVERRIDE is not None
    and Path(_WAKE_DIR_OVERRIDE).resolve() != Path(str(_WAKE_BINDING["wake_dir"])).resolve()
)
CLAUDE_WAKE_DIR = Path(str(_WAKE_BINDING["wake_dir"])) if _WAKE_BINDING else (Path(_WAKE_DIR_OVERRIDE) if _WAKE_DIR_OVERRIDE else None)
CLAUDE_WAKE_INTENTS_DIR = CLAUDE_WAKE_DIR / "intents" if CLAUDE_WAKE_DIR else None
_CREDENTIAL_HTTP_TIMEOUT = 1
_CREDENTIAL_BODY_MAX_BYTES = 16_384
_CREDENTIAL_LIMITS = (32, 512, 512, 4096, 8192)
_WORK_REF_PREFIXES = ("slice/", "feat/", "feature/", "fix/", "bug/", "chore/", "demo/")
_BASE_BRANCHES = frozenset({"main", "master", "develop", "trunk", "head"})
_GIT_PATH_ENV = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CEILING_DIRECTORIES",
)
_WORK_REF_SECRET_RE = re.compile(
    r"(?:\bgh[pousr]_[A-Za-z0-9]{30,255}\b|"
    r"\bxox(?:[abpr]-\d{6,20}-\d{6,20}-[A-Za-z0-9]{20,64}|[a-z]-[A-Za-z0-9-]{20,255})\b|"
    r"\bsk-(?:(?:ant-api\d{2}|proj)-)?[A-Za-z0-9_-]{20,255}\b|"
    r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|"
    r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class WorkRefDiscovery:
    structural_refs: tuple[str, ...] = ()


def _explicit_work_refs(explicit_refs: object) -> list[str]:
    if not isinstance(explicit_refs, list):
        return []
    return [value for value in explicit_refs if isinstance(value, str)]


def _windows_drive_is_local(value: str) -> bool:
    if os.name != "nt":
        return True
    drive, _ = os.path.splitdrive(value)
    if not drive:
        return False
    try:
        import ctypes

        drive_type = ctypes.windll.kernel32.GetDriveTypeW(drive + "\\")
    except (AttributeError, OSError, ValueError):
        return False
    return drive_type not in {0, 1, 4}  # unknown, unavailable, or remote


def _is_local_absolute_path(value: object) -> bool:
    if not isinstance(value, str) or not value or len(value) > 4096:
        return False
    backslash = chr(92)
    normalized = value.replace("/", backslash)
    if normalized.startswith(
        (backslash * 2, backslash * 2 + "?" + backslash, backslash * 2 + "." + backslash)
    ):
        return False
    try:
        return Path(value).is_absolute() and _windows_drive_is_local(value)
    except (OSError, ValueError):
        return False

def _safe_lstat(path: Path) -> os.stat_result:
    info = path.lstat()
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) & reparse):
        raise OSError("unsafe reparse point")
    return info

def _safe_directory_chain(path: Path) -> None:
    for component in (*reversed(path.parents), path):
        info = _safe_lstat(component)
        if not stat.S_ISDIR(info.st_mode):
            raise OSError("unsafe path component")



def _bounded_text(path: Path, limit: int) -> str:
    before = _safe_lstat(path)
    if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
        raise OSError("unsafe metadata file")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    descriptor = os.open(path, flags)
    try:
        opened = os.fstat(descriptor)
        signature = lambda info: (
            info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
        )
        if not stat.S_ISREG(opened.st_mode) or signature(opened) != signature(before):
            raise OSError("metadata file changed")
        raw = os.read(descriptor, limit + 1)
        if signature(os.fstat(descriptor)) != signature(opened):
            raise OSError("metadata file changed")
    finally:
        os.close(descriptor)
    if len(raw) > limit:
        raise OSError("metadata file too large")
    return raw.decode("utf-8", errors="strict")


def _single_line(text: str) -> str | None:
    if text.endswith("\r\n"):
        text = text[:-2]
    elif text.endswith("\n"):
        text = text[:-1]
    return None if "\r" in text or "\n" in text else text


def _valid_branch(branch: str) -> bool:
    if not branch or len(branch) > 1024 or branch.startswith(("/", ".")) or branch.endswith(("/", ".")):
        return False
    if "//" in branch or ".." in branch or "@{" in branch or "\\" in branch:
        return False
    if any(ord(char) < 32 or ord(char) == 127 or char in " ~^:?*[" for char in branch):
        return False
    return all(
        part and not part.startswith(".") and not part.endswith(".lock")
        for part in branch.split("/")
    )


def _find_repo(cwd: object) -> tuple[Path, Path] | None:
    if any(os.environ.get(name) for name in _GIT_PATH_ENV):
        return None
    if not _is_local_absolute_path(cwd):
        return None
    current = Path(os.path.normpath(cwd))
    try:
        _safe_directory_chain(current)
    except (OSError, ValueError):
        return None

    for _ in range(64):
        marker = current / ".git"
        try:
            marker_info = _safe_lstat(marker)
        except FileNotFoundError:
            parent = current.parent
            if parent == current:
                return None
            current = parent
            continue
        except (OSError, ValueError):
            return None

        try:
            if stat.S_ISDIR(marker_info.st_mode):
                git_dir = marker
            elif stat.S_ISREG(marker_info.st_mode):
                pointer = _single_line(_bounded_text(marker, 4096))
                if pointer is None or not pointer.startswith("gitdir: "):
                    return None
                target = pointer[len("gitdir: "):]
                if not target:
                    return None
                git_dir = Path(target)
                if not git_dir.is_absolute():
                    git_dir = marker.parent / git_dir
                git_dir = Path(os.path.abspath(os.path.normpath(git_dir)))
                if not _is_local_absolute_path(str(git_dir)):
                    return None
                _safe_directory_chain(git_dir)
            else:
                return None
            return current, git_dir
        except (OSError, UnicodeError, ValueError):
            return None
    return None


def _structural_work_refs(cwd: object) -> list[str]:
    repo = _find_repo(cwd)
    if repo is None:
        return []
    root, git_dir = repo
    head_path = git_dir / "HEAD"
    try:
        head = _single_line(_bounded_text(head_path, 4096))
        prefix = "ref: refs/heads/"
        if head is None or not head.startswith(prefix):
            return []
        branch = head[len(prefix):]
        if not _valid_branch(branch) or branch.lower() in _BASE_BRANCHES:
            return []
    except (OSError, UnicodeError, ValueError):
        return []

    refs = [f"git-branch:{branch}"]
    slug = branch
    for work_prefix in _WORK_REF_PREFIXES:
        if slug.startswith(work_prefix):
            slug = slug[len(work_prefix):]
            break
    slug = slug.replace("/", "-")
    try:
        workflow = root / ".agent-workflow"
        tasks = workflow / "tasks"
        record = tasks / f"{slug}.md"
        for directory in (workflow, tasks):
            info = _safe_lstat(directory)
            if not stat.S_ISDIR(info.st_mode):
                raise OSError("unsafe workflow path")
        record_info = _safe_lstat(record)
        if not stat.S_ISREG(record_info.st_mode):
            raise OSError("unsafe work record")
        resolved_tasks = tasks.resolve(strict=True)
        resolved_record = record.resolve(strict=True)
        if resolved_record.parent != resolved_tasks:
            raise OSError("escaping work record")
        text = _bounded_text(resolved_record, 256 * 1024)
        start = text.find("<!-- agent-workflow:start -->")
        finish = text.find("<!-- agent-workflow:end -->", start + 1)
        if start >= 0 and finish > start:
            refs.append(f"agent-workflow:{slug}")
    except (OSError, UnicodeError, ValueError):
        pass

    try:
        if _single_line(_bounded_text(head_path, 4096)) != head:
            return []
    except (OSError, UnicodeError, ValueError):
        return []
    return refs

def discover_work_refs(cwd: object) -> WorkRefDiscovery:
    try:
        return WorkRefDiscovery(tuple(_structural_work_refs(cwd)))
    except Exception:
        return WorkRefDiscovery()


def structural_work_refs_payload(
    container_ref: str, discovery: WorkRefDiscovery, cwd: str | None = None
) -> list[dict[str, str]]:
    if not discovery.structural_refs:
        return []
    repository_ref = repository_scope_ref(cwd) if cwd else None
    if cwd and not repository_ref:
        return []
    repository_ref = repository_ref or container_ref
    roadmap_ref = roadmap_scope_ref(repository_ref, "roadmap")
    return [{"scope_ref": roadmap_ref if ref.startswith("agent-workflow:") else repository_ref, "local_ref": ref} for ref in discovery.structural_refs]


def canonical_git_remote(url: str) -> str | None:
    if not isinstance(url, str) or not url.strip():
        return None
    raw = url.strip()
    if "\\" in raw:
        return None
    if any(
        0xD800 <= ord(char) <= 0xDFFF
        or ord(char) < 0x20
        or 0x7F <= ord(char) <= 0x9F
        for char in raw
    ):
        return None

    scp = re.fullmatch(
        r"(?P<user>[^/@:]+)@(?P<host>[^/:]+):(?P<path>.+)", raw
    )
    if scp:
        if any(char.isspace() for char in scp.group("user") + scp.group("host")):
            return None
        scheme, host, port, path = (
            "ssh",
            scp.group("host"),
            None,
            scp.group("path"),
        )
    else:
        try:
            parsed = urllib.parse.urlsplit(raw)
            if parsed.netloc.rsplit("@", 1)[-1].endswith(":"):
                return None
            if parsed.scheme not in {"https", "ssh"} or not parsed.hostname:
                return None
            if parsed.password is not None or (
                parsed.username is not None and parsed.scheme != "ssh"
            ):
                return None
            if parsed.username is not None and not re.fullmatch(
                r"[A-Za-z0-9._-]+", parsed.username
            ):
                return None
            if re.search(
                r"%(?![0-9A-Fa-f]{2})",
                parsed.path + parsed.query + parsed.fragment,
            ):
                return None
            suffix = urllib.parse.unquote(
                "&".join(part for part in (parsed.query, parsed.fragment) if part),
                errors="strict",
            )
            if suffix and (
                redact_sensitive(suffix) != suffix
                or re.search(r"(?i)(?:token|password|secret|api[_-]?key)=", suffix)
            ):
                return None
            scheme, host, port, path = (
                parsed.scheme,
                parsed.hostname,
                parsed.port,
                urllib.parse.unquote(parsed.path, errors="strict"),
            )
            port = str(port) if port is not None else None
        except (ValueError, UnicodeError):
            return None

    if (
        not host
        or not host.isascii()
        or "%" in host
        or not path
        or redact_sensitive(path) != path
        or _WORK_REF_SECRET_RE.search(path)
        or any(ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F for char in path)
    ):
        return None
    try:
        if port is not None and not 1 <= int(port) <= 65535:
            return None
        default = "22" if scheme == "ssh" else "443"
    except ValueError:
        return None
    authority = host.lower()
    if port is not None and port != default:
        authority += f":{int(port)}"
    path = unicodedata.normalize("NFC", path).strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if not path or any(part in {"", ".", ".."} for part in path.split("/")):
        return None
    if host.lower() == "github.com":
        path = path.lower()
    return f"git:{authority}/{path}"

def repository_scope_ref(cwd: str) -> str | None:
    try:
        timeout = _bounded_timeout(SUBPROCESS_TIMEOUT)
        if timeout <= 0:
            return None
        remote = subprocess.run(["git", "remote", "get-url", "origin"], capture_output=True, text=True, cwd=cwd, timeout=timeout)
        if remote.returncode == 0:
            value = canonical_git_remote(remote.stdout.strip())
            if value:
                return value
        timeout = _bounded_timeout(SUBPROCESS_TIMEOUT)
        if timeout <= 0:
            return None
        root = subprocess.run(["git", "rev-list", "--max-parents=0", "HEAD"], capture_output=True, text=True, cwd=cwd, timeout=timeout)
        if root.returncode == 0:
            value = root.stdout.strip().splitlines()[0]
            if re.fullmatch(r"[0-9a-fA-F]{40,64}", value):
                return f"repo:{value.lower()}"
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError, IndexError):
        pass
    return None


def roadmap_scope_ref(repository_ref: str, root: str = "roadmap") -> str:
    if not isinstance(root, str) or not root:
        raise ValueError("roadmap root is required")
    root = root.replace("\\", "/")
    if root == ".":
        encoded = "."
    else:
        if root.startswith("/") or re.match(r"^[A-Za-z]:/", root):
            raise ValueError("roadmap root must be repository-relative")
        parts = root.split("/")
        if any(not part or part in {".", ".."} for part in parts):
            raise ValueError("roadmap root contains an invalid segment")
        encoded = "/".join(urllib.parse.quote(unicodedata.normalize("NFC", part), safe="-._~") for part in parts)
    return f"roadmap:v1:{repository_ref}#{encoded}"


def _confirmed_work_ref(value: object) -> bool:
    return isinstance(value, str) and bool(
        re.fullmatch(r"work:v1:[0-9a-f]{64}", value)
    )


def confirmed_registry_work_refs(response: object) -> list[str]:
    if not isinstance(response, dict):
        return []
    rows = response.get("work_refs")
    if not isinstance(rows, list):
        return []
    result = []
    for row in rows:
        if not isinstance(row, dict) or row.get("origin") != "explicit":
            continue
        key = row.get("work_ref")
        if _confirmed_work_ref(key) and key not in result:
            result.append(key)
        if len(result) == 3:
            break
    return result


def build_work_refs_metadata(
    cwd: str,
    explicit_refs: object = None,
    discovery: WorkRefDiscovery | None = None,
    confirmed_refs: object = None,
    relay_status: str | None = None,
) -> dict[str, object]:
    callers = _explicit_work_refs(explicit_refs)
    found = discovery if discovery is not None else discover_work_refs(cwd)
    structural = list(found.structural_refs)
    confirmed = []
    if isinstance(confirmed_refs, list):
        for ref in confirmed_refs:
            if _confirmed_work_ref(ref) and ref not in confirmed:
                confirmed.append(ref)
    refs = structural + callers
    for ref in confirmed:
        if ref not in refs:
            refs.append(ref)
    metadata: dict[str, object] = {}
    if refs:
        metadata["pallium_work_refs"] = refs
    if relay_status in {"complete", "partial", "unavailable"}:
        metadata["pallium_work_ref_sources"] = (
            ["structural"] * len(structural)
            + ["caller"] * len(callers)
            + ["registry"] * (len(refs) - len(structural) - len(callers))
        )
        metadata["pallium_relay_work_refs_status"] = relay_status
    return metadata


def _warning_work_ref(value: object) -> str | None:
    if not isinstance(value, str) or redact_sensitive(value) != value or "[REDACTED" in value:
        return None
    normalized = value.strip().casefold()
    if not normalized or len(normalized) > 128:
        return None
    normalized = re.sub(r"[\s_-]+", "-", normalized).strip("-")
    return normalized or None

def work_ref_warning(metadata: object) -> str:
    if not isinstance(metadata, dict):
        return ""
    status = metadata.get("pallium_relay_work_refs_status")
    if status == "unavailable":
        return (
            "[Pallium work refs: Relay association enrichment was unavailable; "
            "branch, Work Record, and supplied refs were still recorded.]"
        )

    diagnostics = metadata.get("pallium_work_refs_diagnostics")
    if isinstance(diagnostics, dict):
        omitted_registry = metadata.get("pallium_work_refs_omitted_registry", [])
        if not isinstance(omitted_registry, list):
            omitted_registry = []
        omitted_valid_count = diagnostics.get("omitted_valid_count", 0)
        invalid_count = diagnostics.get("invalid_count", 0)
        caller_input_count = diagnostics.get("caller_input_count", 0)
        caller_examined_count = diagnostics.get("caller_examined_count", 0)
        if not all(
            isinstance(value, int) and not isinstance(value, bool) and value >= 0
            for value in (
                omitted_valid_count,
                invalid_count,
                caller_input_count,
                caller_examined_count,
            )
        ):
            return ""
        registry = [
            value
            for value in omitted_registry[:3]
            if isinstance(value, str)
        ]
        unexamined = max(0, caller_input_count - caller_examined_count)
        if not omitted_valid_count and not invalid_count and not unexamined:
            return ""
        details = []
        if registry:
            details.append(
                "associated "
                + ", ".join(registry)
                + " not searchable from this turn"
            )
        additional = max(0, omitted_valid_count - len(registry))
        if additional:
            details.append(f"{additional} additional valid ref(s) omitted")
        if invalid_count:
            details.append(f"{invalid_count} invalid ref(s) ignored")
        if unexamined:
            details.append(
                f"{unexamined} caller ref(s) beyond the 20-item diagnostic bound"
            )
        return "[Pallium work refs: " + "; ".join(details) + ".]"

    refs = metadata.get("pallium_work_refs")
    sources = metadata.get("pallium_work_ref_sources")
    if status not in {"complete", "partial"} or not isinstance(refs, list) or not isinstance(sources, list) or len(refs) != len(sources):
        return ""

    selected: list[str] = []
    for value in refs:
        normalized = _warning_work_ref(value)
        if normalized is not None and normalized not in selected and len(selected) < 5:
            selected.append(normalized)

    normalized_rows: list[tuple[str, str]] = []
    invalid_count = 0
    caller_seen = 0
    caller_unexamined = 0
    for value, source in zip(refs, sources):
        if source == "caller":
            caller_seen += 1
            if caller_seen > 20:
                caller_unexamined += 1
                continue
        normalized = _warning_work_ref(value)
        if normalized is None:
            invalid_count += 1
            continue
        normalized_rows.append((normalized, source if isinstance(source, str) else "unknown"))

    omitted = []
    for normalized, _source in normalized_rows:
        if normalized not in selected and normalized not in omitted:
            omitted.append(normalized)
    omitted_registry = [
        normalized for normalized, source in normalized_rows
        if source == "registry" and normalized in omitted
    ][:3]
    if not omitted and not invalid_count and not caller_unexamined:
        return ""
    details = []
    if omitted_registry:
        details.append("associated " + ", ".join(omitted_registry) + " not searchable from this turn")
    if len(omitted) > len(omitted_registry):
        details.append(f"{len(omitted) - len(omitted_registry)} additional valid ref(s) omitted")
    if invalid_count:
        details.append(f"{invalid_count} invalid ref(s) ignored")
    if caller_unexamined:
        details.append(f"{caller_unexamined} caller ref(s) beyond the 20-item diagnostic bound")
    return "[Pallium work refs: " + "; ".join(details) + ".]"

def fetch_confirmed_work_refs(
    runtime: str, session_ref: str, container_ref: str
) -> tuple[list[str], str | None]:
    response = relay_request(
        "GET",
        "/relay/sessions/work-refs",
        {
            "runtime": runtime,
            "session_ref": session_ref,
            "container_ref": container_ref,
        },
        timeout=0.5,
    )
    if not isinstance(response, dict) or not isinstance(
        response.get("work_refs"), list
    ):
        return [], "unavailable"
    return confirmed_registry_work_refs(response), "complete"

def _safe_injected_work_ref(ref: object) -> bool:
    if not isinstance(ref, str) or not ref or len(ref) > 128:
        return False
    if any(unicodedata.category(c) in {"Cc", "Zl", "Zp"} for c in ref):
        return False
    if "[REDACTED" in ref or redact_sensitive(ref) != ref or _WORK_REF_SECRET_RE.search(ref):
        return False
    return bool(re.sub(r"[\s_\-]+", "-", ref.casefold()).strip("-"))


def injected_work_ref(discovery: WorkRefDiscovery) -> str | None:
    for ref in discovery.structural_refs:
        if _safe_injected_work_ref(ref):
            return ref
    return None


def read_hook_input() -> dict:
    """Read one bounded JSON payload from stdin; fail closed on bad input."""
    try:
        data = _run_before_deadline(lambda: sys.stdin.read(4 * 1024 * 1024 + 1))
        if len(data) > 4 * 1024 * 1024 or not data.strip():
            return {}
        return json.loads(data)
    except Exception:
        return {}


def source_turn_key(value: object) -> str | None:
    """Accept Claude's documented prompt UUID only in canonical UUID form."""
    if not isinstance(value, str):
        return None
    try:
        parsed = uuid.UUID(value)
    except (AttributeError, TypeError, ValueError):
        return None
    canonical = str(parsed)
    return canonical if value.lower() == canonical else None


def relay_name_snapshot(response: object) -> tuple[str, str | None]:
    """Read only the validated Relay name returned by the current turn."""
    if not isinstance(response, dict):
        return "unavailable", None
    session = response.get("session")
    if not isinstance(session, dict) or "alias" not in session:
        return "unavailable", None
    alias = session.get("alias")
    if alias is None:
        return "unnamed", None
    if not isinstance(alias, str) or re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", alias) is None:
        return "unavailable", None
    return "named", alias


def emit_utf8(text: str, *, stream=None) -> bool:
    """Write and flush one UTF-8 line before callers perform side effects."""
    if remaining_safe_time() <= 0:
        return False
    target = stream or sys.stdout
    try:
        buffer = getattr(target, "buffer", None)
        if buffer is not None:
            buffer.write((text + "\n").encode("utf-8"))
            buffer.flush()
        else:
            target.write(text + "\n")
            target.flush()
        return True
    except (OSError, UnicodeError, ValueError):
        return False


def derive_container_ref(cwd: str) -> str:
    """Derive container_ref from working directory.

    Priority:
    1. Git remote URL -> "git:<normalized>"
    2. Git repo, no remote -> "repo:<root-commit-hash-prefix>"
    3. Not a git repo -> "path:<sanitized-dirname>:<hash-of-cwd>" (or "path:<hash>" if dirname is empty)
    """
    timeout = _bounded_timeout(SUBPROCESS_TIMEOUT)
    if timeout <= 0:
        return _path_container(cwd)
    try:
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            capture_output=True, text=True, cwd=cwd, timeout=timeout,
        )
        if result.returncode == 0 and result.stdout.strip():
            return "git:" + _normalize_remote_url(result.stdout.strip())
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return _path_container(cwd)

    timeout = _bounded_timeout(SUBPROCESS_TIMEOUT)
    if timeout <= 0:
        return _path_container(cwd)
    try:
        result = subprocess.run(
            ["git", "rev-list", "--max-parents=0", "HEAD"],
            capture_output=True, text=True, cwd=cwd, timeout=timeout,
        )
        if result.returncode == 0 and result.stdout.strip():
            root_hash = result.stdout.strip().splitlines()[0][:12]
            return f"repo:{root_hash}"
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass

    return _path_container(cwd)


def _normalize_remote_url(url: str) -> str:
    """Normalize a git remote URL to a canonical form.

    git@github.com:user/repo.git -> github.com/user/repo
    https://github.com/user/repo.git -> github.com/user/repo
    """
    url = url.strip().lower()
    if url.startswith("git@"):
        url = url[4:]
        url = url.replace(":", "/", 1)
    elif "://" in url:
        url = url.split("://", 1)[1]
    if url.endswith(".git"):
        url = url[:-4]
    url = url.rstrip("/")
    if "@" in url.split("/")[0]:
        url = url.split("@", 1)[1]
    return url


def _path_container(cwd: str) -> str:
    norm = os.path.normcase(os.path.normpath(cwd))
    h = hashlib.sha256(norm.encode()).hexdigest()[:12]
    label = _sanitize_path_label(Path(norm).name)
    if label:
        return f"path:{label}:{h}"
    return f"path:{h}"


def _sanitize_path_label(name: str) -> str:
    """Lowercase, collapse non-[a-z0-9._-] to '_', trim, cap at 32 chars."""
    name = name.strip().lower()
    name = re.sub(r"[^a-z0-9._-]+", "_", name)
    name = name.strip("._-")
    return name[:32]


# --- Per-session container pinning ---
#
# SessionStart pins (session_id -> container_ref) so subsequent hooks in the
# same session use the same container regardless of mid-session cwd changes
# (e.g. agent runs `cd subdir` and Claude Code tracks the new cwd).
#
# State files: STATE_DIR/sessions/<session_id>.json
# Sticky on resume/clear, atomic write via tmp+os.replace, opportunistic
# 30-day sweep on every pin call.

SESSIONS_DIR = STATE_DIR / "sessions"
SESSION_PIN_TTL_SECONDS = 30 * 24 * 3600
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_RESUME_SOURCES = frozenset({"resume", "clear"})


def _safe_session_id(session_id: str | None) -> str | None:
    if not session_id or not isinstance(session_id, str):
        return None
    if not _SESSION_ID_RE.fullmatch(session_id):
        return None
    return session_id


def _sweep_old_session_pins() -> None:
    """Best-effort cleanup of pin files older than SESSION_PIN_TTL_SECONDS."""
    try:
        if not SESSIONS_DIR.exists():
            return
        cutoff = time.time() - SESSION_PIN_TTL_SECONDS
        for entry in SESSIONS_DIR.glob("*.json"):
            try:
                if entry.is_file() and entry.stat().st_mtime < cutoff:
                    state = _read_session_state(entry.stem)
                    if state is None or state.get("last_confirmed_endpoint_id"):
                        # The only record of a mailbox. ponytail: small files stay; looked at every 30 days.
                        os.utime(entry)
                    else:
                        entry.unlink()
            except OSError:
                continue
    except OSError:
        pass


@contextmanager
def _open_atomic_state_file(path: Path):
    if os.name != "nt":
        with path.open("r", encoding="utf-8") as stream:
            yield stream
        return
    filename = os.fspath(path)
    if "\0" in filename:
        raise ValueError("embedded null character")
    import ctypes
    from ctypes import wintypes
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                       wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    # Atomic replacement must not be blocked by an ordinary state reader.
    handle = create(filename, 0x80000000, 0x1 | 0x2 | 0x4, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        close(handle)
        raise
    try:
        with os.fdopen(descriptor, "r", encoding="utf-8", closefd=False) as stream:
            yield stream
    finally:
        os.close(descriptor)


def _replace_atomic_state_file(source: Path, destination: Path) -> None:
    if os.name != "nt":
        os.replace(source, destination)
        return
    import ctypes
    from ctypes import wintypes

    source_name, destination_name = os.fspath(source), os.fspath(destination)
    if "\0" in source_name or "\0" in destination_name:
        raise ValueError("embedded null character")
    destination_name = os.path.abspath(destination_name)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                       wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    rename = kernel.SetFileInformationByHandle
    rename.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    rename.restype = wintypes.BOOL

    class RenameInfo(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("RootDirectory", wintypes.HANDLE),
                    ("FileNameLength", wintypes.DWORD), ("FileName", wintypes.WCHAR * 1)]

    filename = destination_name.encode("utf-16-le", errors="surrogatepass")
    buffer = ctypes.create_string_buffer(ctypes.sizeof(RenameInfo) + len(filename) + 2)
    info = ctypes.cast(buffer, ctypes.POINTER(RenameInfo)).contents
    info.Flags, info.RootDirectory, info.FileNameLength = 3, None, len(filename)
    ctypes.memmove(ctypes.addressof(buffer) + RenameInfo.FileName.offset, filename, len(filename))
    # DELETE access; rename the source entry itself, including a reparse point.
    handle = create(source_name, 0x10000, 7, None, 3, 0x80 | 0x00200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    failure = None
    try:
        if not rename(handle, 22, buffer, len(buffer)):
            failure = ctypes.WinError(ctypes.get_last_error())
    finally:
        if not close(handle):
            raise ctypes.WinError(ctypes.get_last_error())
    if failure is not None:
        if failure.winerror in {1, 50, 87}:
            # Preserve the original platform semantics when the extended call is rejected.
            os.replace(source_name, destination_name)
        else:
            raise failure


def _mailbox(state: dict[str, Any], container_ref: str) -> str:
    """The project of this session's one Relay mailbox, whatever project it works in; "" if uncertain."""
    if state.get("mailbox_lost"):
        return ""
    confirmed = state.get("last_confirmed_container_ref")
    endpoint_id = state.get("last_confirmed_endpoint_id")
    if confirmed or endpoint_id:
        generation = state.get("last_confirmed_scope_generation")
        return confirmed if (
            _is_project_ref(confirmed) and type(generation) is int and generation >= 0
            and isinstance(endpoint_id, str) and endpoint_id
        ) else ""
    # No turn was ever answered. The first project asked for may already hold the mailbox.
    intent = state.get("relay_turn_intent")
    first = intent.get("destination_container_ref") if isinstance(intent, dict) else state.get("container_ref")
    return first if isinstance(first, str) and first else container_ref


def claude_mailbox(session_id: object, container_ref: str) -> str:
    """The mailbox project before a turn. relay_turn decides again under the session lock."""
    sid = _safe_session_id(session_id if isinstance(session_id, str) else None)
    if sid is None:
        return container_ref
    state = _read_session_state(sid)
    if state is None:
        return "" if (SESSIONS_DIR / f"{sid}.json").exists() else container_ref
    return _mailbox(state, container_ref)


def turn_mailbox(response: object, mailbox: str) -> str:
    """The project an accepted turn confirmed; a saved move may have finished in it."""
    session = response.get("session") if isinstance(response, dict) else None
    confirmed = session.get("container_ref") if isinstance(session, dict) else None
    return confirmed if isinstance(confirmed, str) and confirmed else mailbox


def _work_pin(state: dict[str, Any]) -> object:
    """The project the session works in. Never a Relay move source."""
    return state.get("work_container_ref") or state.get("container_ref")


def _read_session_state(session_id: str) -> dict[str, Any] | None:
    try:
        with _open_atomic_state_file(SESSIONS_DIR / f"{session_id}.json") as stream:
            text = stream.read()
        data = json.loads(text)
    except (json.JSONDecodeError, OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _session_state_to_update(session_id: str) -> dict[str, Any]:
    """The state to change under the lock. A damaged file keeps saying so: it may have named a mailbox."""
    try:
        with _open_atomic_state_file(SESSIONS_DIR / f"{session_id}.json") as stream:
            data = json.loads(stream.read())
    except FileNotFoundError:
        return {}
    except ValueError:
        data = None
    return data if isinstance(data, dict) else {"mailbox_lost": True}


def _report_session_state_failure(phase: str, error: BaseException | None = None) -> None:
    try:
        errno = error.errno if type(getattr(error, "errno", None)) is int else None
        winerror = error.winerror if type(getattr(error, "winerror", None)) is int else None
        print(
            f"pallium hook: session_state_write_failed phase={phase} "
            f"error={type(error).__name__ if error is not None else None} errno={errno} winerror={winerror}",
            file=sys.stderr,
        )
    except Exception:
        pass


def _acquire_file_lock(lock_path: Path, wait_budget: float):
    if wait_budget <= 0:
        _report_session_state_failure("lock_budget_exhausted")
        return None
    deadline = time.monotonic() + wait_budget
    lock_file = None
    phase = "lock_setup"
    native_attempted, last_native_error = False, None
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = open(lock_path, "a+b")
        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write(b"0")
            lock_file.flush()
        if wait_budget <= 0:
            _report_session_state_failure("lock_budget_exhausted")
            phase = "lock_close"
            lock_file.close()
            return None
        while True:
            if time.monotonic() >= deadline:
                _report_session_state_failure(
                    "native_wait_exhausted" if native_attempted else "pre_attempt_deadline",
                    last_native_error,
                )
                last_native_error = None
                try:
                    phase = "lock_close"
                    lock_file.close()
                except OSError as error:
                    _report_session_state_failure(phase, error)
                return None
            try:
                phase = "native_prepare"
                lock_file.seek(0)
                if sys.platform == "win32":
                    import msvcrt
                    phase = "native_lock"
                    native_attempted = True
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    phase = "native_lock"
                    native_attempted = True
                    fcntl.flock(
                        lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB
                    )
                last_native_error = None
                return lock_file
            except OSError as error:
                if phase == "native_lock":
                    last_native_error = error
                if time.monotonic() >= deadline:
                    _report_session_state_failure(
                        "native_wait_exhausted" if phase == "native_lock" else phase,
                        error,
                    )
                    last_native_error = None
                    phase = "lock_close"
                    lock_file.close()
                    return None
                time.sleep(min(0.01, max(0.0, deadline - time.monotonic())))
    except OSError as error:
        _report_session_state_failure(phase, error)
        last_native_error = None
        if lock_file is not None:
            try:
                lock_file.close()
            except OSError:
                pass
        return None


def _release_file_lock(lock_file) -> None:
    try:
        lock_file.seek(0)
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        lock_file.close()


def _acquire_session_lock(session_id: str):
    return _acquire_file_lock(
        SESSIONS_DIR / f"{session_id}.lock",
        min(0.1, remaining_safe_time()),
    )


def _release_session_lock(lock_file) -> None:
    _release_file_lock(lock_file)


def _update_session_state(
    session_id: str,
    update: Callable[[dict[str, Any]], dict[str, Any] | None],
) -> bool:
    lock_file = _acquire_session_lock(session_id)
    if lock_file is None:
        return False
    temporary: Path | None = None
    phase = "state_read"
    try:
        current = _session_state_to_update(session_id)
        phase = "state_update"
        updated = update(dict(current))
        if updated is None:
            return True
        phase = "temporary_write"  # Includes JSON encoding and the native write.
        temporary = SESSIONS_DIR / (
            f".{session_id}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        temporary.write_text(json.dumps(updated), encoding="utf-8")
        phase = "atomic_replace"
        _replace_atomic_state_file(temporary, SESSIONS_DIR / f"{session_id}.json")
        return True
    except (OSError, TypeError, ValueError) as error:
        _report_session_state_failure(phase, error)
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        _release_session_lock(lock_file)


def _identity_context(cwd: object) -> dict[str, str] | None:
    repo = _find_repo(cwd)
    if repo is None:
        if not _is_local_absolute_path(cwd):
            return None
        return {
            "identity_cwd": os.path.normcase(os.path.normpath(str(cwd))),
            "repo_config_fingerprint": "",
        }

    root, git_dir = repo
    common_dir = git_dir
    try:
        common_dir_text = _single_line(
            _bounded_text(git_dir / "commondir", 4096)
        )
        if common_dir_text:
            common_dir = Path(common_dir_text)
            if not common_dir.is_absolute():
                common_dir = git_dir / common_dir
            common_dir = Path(
                os.path.abspath(os.path.normpath(common_dir))
            )
            _safe_directory_chain(common_dir)
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError, ValueError):
        return None

    digest = hashlib.sha256()
    config_paths = tuple(dict.fromkeys((
        common_dir / "config",
        git_dir / "config",
        git_dir / "config.worktree",
    )))
    for config_path in config_paths:
        digest.update(str(config_path).encode("utf-8"))
        try:
            config_text = _bounded_text(config_path, 256 * 1024)
        except FileNotFoundError:
            config_text = ""
        except (OSError, UnicodeError, ValueError):
            return None
        digest.update(config_text.encode("utf-8"))
    return {
        "identity_cwd": os.path.normcase(os.path.normpath(str(root))),
        "repo_config_fingerprint": digest.hexdigest(),
    }


def _identity_context_matches(
    state: dict[str, Any],
    context: dict[str, str],
) -> bool:
    return all(state.get(key) == value for key, value in context.items())


def _cache_identity_context(
    session_id: str | None,
    context: dict[str, str] | None,
    *,
    actor_ref: str | None = None,
    expected_container_ref: str | None = None,
) -> bool:
    sid = _safe_session_id(session_id)
    if sid is None or context is None:
        return False

    def update(state: dict[str, Any]) -> dict[str, Any] | None:
        if expected_container_ref is not None and _work_pin(state) != expected_container_ref:
            return None
        if not _identity_context_matches(state, context):
            state.pop("actor_ref", None)
        state.update(context)
        if expected_container_ref is not None:
            state["identity_container_ref"] = {
                "container_ref": expected_container_ref,
                "identity_cwd": context.get("identity_cwd"),
                "repo_config_fingerprint": context.get("repo_config_fingerprint"),
            }
        else:
            state.pop("identity_container_ref", None)
        state.pop("provisional_identity_context", None)
        if actor_ref:
            state["actor_ref"] = actor_ref
        return state

    return _update_session_state(sid, update)


def _cache_provisional_identity_context(
    session_id: str | None,
    context: dict[str, str] | None,
) -> bool:
    sid = _safe_session_id(session_id)
    if sid is None or context is None:
        return False

    def update(state: dict[str, Any]) -> dict[str, Any]:
        state["provisional_identity_context"] = dict(context)
        return state

    return _update_session_state(sid, update)


def pin_container(
    session_id: str | None,
    container_ref: str,
    source: str | None = None,
    pending_relay_closes: list[str] | None = None,
) -> bool:
    """Merge a session container pin without losing concurrent hook state."""
    sid = _safe_session_id(session_id)
    if sid is None or not container_ref or not isinstance(container_ref, str):
        return False

    pending = list(dict.fromkeys(
        ref for ref in (pending_relay_closes or [])
        if isinstance(ref, str) and ref and ref != container_ref
    ))

    def update(state: dict[str, Any]) -> dict[str, Any] | None:
        if (
            source in _RESUME_SOURCES
            and isinstance(state.get("container_ref"), str)
            and state["container_ref"]
        ):
            state["ts"] = time.time()
            return state
        previous_container = state.get("container_ref")
        container_changed = previous_container != container_ref
        existing = state.get("pending_relay_closes")
        if container_changed:
            candidates = [
                *(existing if isinstance(existing, list) else []),
                *pending,
                previous_container,
            ]
        elif pending_relay_closes is not None:
            candidates = pending
        else:
            candidates = existing if isinstance(existing, list) else []
        merged_pending = list(dict.fromkeys(
            ref for ref in candidates
            if isinstance(ref, str) and ref and ref != container_ref
        ))
        if container_changed:
            generation = state.get("container_generation", 0)
            state["container_generation"] = (
                generation + 1 if isinstance(generation, int) else 1
            )
        state["container_ref"] = container_ref
        state["ts"] = time.time()
        if container_changed or pending_relay_closes is not None:
            if merged_pending:
                state["pending_relay_closes"] = merged_pending
            else:
                state.pop("pending_relay_closes", None)
        if container_changed or (
            source is not None and source not in _RESUME_SOURCES
        ):
            state.pop("identity_cwd", None)
            state.pop("repo_config_fingerprint", None)
            state.pop("identity_container_ref", None)
            state.pop("actor_ref", None)
        return state

    updated = _update_session_state(sid, update)
    _sweep_old_session_pins()
    return updated


def get_pinned_container(session_id: str | None) -> str | None:
    """Return the pinned container_ref for session_id, or None if absent/invalid."""
    sid = _safe_session_id(session_id)
    if sid is None:
        return None
    data = _read_session_state(sid)
    ref = _work_pin(data) if data is not None else None
    return ref if isinstance(ref, str) and ref else None


def _pin_work_project(session_id: str | None, container_ref: str) -> bool:
    """Save the project a session with a mailbox now works in, whether or not Relay answers."""
    sid = _safe_session_id(session_id)
    state = _read_session_state(sid) if sid is not None else None
    if not state:
        return False

    def update(state: dict[str, Any]) -> dict[str, Any] | None:
        for key in ("identity_cwd", "repo_config_fingerprint", "identity_container_ref", "actor_ref",
                    "provisional_identity_context"):
            state.pop(key, None)
        state["work_container_ref"] = container_ref
        return state

    return _update_session_state(sid, update)


def get_pending_relay_closes(session_id: str | None) -> list[str]:
    """Return project registrations that still need best-effort closure."""
    sid = _safe_session_id(session_id)
    if sid is None:
        return []
    data = _read_session_state(sid)
    refs = data.get("pending_relay_closes") if data is not None else None
    if not isinstance(refs, list):
        return []
    return list(dict.fromkeys(ref for ref in refs if isinstance(ref, str) and ref))


def get_pending_relay_close_batch(
    session_id: str | None,
) -> tuple[list[str], int]:
    """Read pending closes and their project-transition generation together."""
    sid = _safe_session_id(session_id)
    if sid is None:
        return [], 0
    state = _read_session_state(sid)
    if state is None:
        return [], 0
    refs = state.get("pending_relay_closes")
    pending = (
        list(dict.fromkeys(ref for ref in refs if isinstance(ref, str) and ref))
        if isinstance(refs, list)
        else []
    )
    generation = state.get("container_generation", 0)
    return pending, generation if isinstance(generation, int) else 0


def complete_relay_closes(
    session_id: str | None,
    completed_refs: list[str],
    expected_generation: int,
) -> bool:
    """Remove completed closes only if no newer project switch occurred."""
    sid = _safe_session_id(session_id)
    completed = {
        ref for ref in completed_refs if isinstance(ref, str) and ref
    }
    if sid is None or not completed:
        return False

    def update(state: dict[str, Any]) -> dict[str, Any] | None:
        generation = state.get("container_generation", 0)
        if not isinstance(generation, int) or generation != expected_generation:
            return None
        refs = state.get("pending_relay_closes")
        if not isinstance(refs, list):
            return None
        remaining = [
            ref for ref in refs
            if not (isinstance(ref, str) and ref in completed)
        ]
        if remaining:
            state["pending_relay_closes"] = remaining
        else:
            state.pop("pending_relay_closes", None)
        return state

    return _update_session_state(sid, update)


def resolve_container_ref(
    cwd: str,
    session_id: str | None,
    allow_project_switch: bool = False,
    persist_switch: bool = True,
) -> str:
    """Keep transient cwd drift pinned; optionally follow a recognized Git project."""
    pinned = get_pinned_container(session_id)
    if not allow_project_switch:
        return pinned or derive_container_ref(cwd)

    context = _identity_context(cwd)
    sid = _safe_session_id(session_id)
    state = _read_session_state(sid) if sid is not None else None
    binding = state.get("identity_container_ref") if state is not None else None
    if (
        pinned
        and context is not None
        and state is not None
        and _identity_context_matches(state, context)
        and isinstance(binding, dict)
        and binding.get("container_ref") == pinned
        and _identity_context_matches(binding, context)
    ):
        return pinned
    if (
        pinned
        and context is not None
        and not context["repo_config_fingerprint"]
    ):
        return pinned

    current = derive_container_ref(cwd)
    if current.startswith(("git:", "repo:")) and current != pinned:
        if not persist_switch:
            if not _pin_work_project(session_id, current):
                _cache_provisional_identity_context(session_id, context)
                return current
        elif not pin_container(session_id, current):
            return pinned or current
        pinned = current
    _cache_identity_context(session_id, context, expected_container_ref=pinned or current)
    return pinned or current


def derive_actor_ref(
    cwd: str | None = None,
    session_id: str | None = None,
    expected_container_ref: str | None = None,
) -> str:
    """Get actor_ref from the session cache or Git, falling back to 'local'."""
    context = _identity_context(cwd) if cwd is not None else None
    sid = _safe_session_id(session_id)
    state = _read_session_state(sid) if sid is not None else None
    binding = state.get("identity_container_ref") if state is not None else None
    # A non-persisting project switch is provisional until Relay confirms it.
    # Do not cache its identity context, or the next failed turn will make the
    # old pin look current and bounce the provisional scope back.
    provisional_context = state.get("provisional_identity_context") if state is not None else None
    transient_scope = (
        isinstance(provisional_context, dict)
        and context is not None
        and _identity_context_matches(provisional_context, context)
    )
    if state is not None:
        cached = state.get("actor_ref")
        if (
            isinstance(cached, str)
            and cached
            and context is not None
            and _identity_context_matches(state, context)
            and (
                expected_container_ref is None
                or (
                    isinstance(binding, dict)
                    and binding.get("container_ref") == _work_pin(state) == expected_container_ref
                    and _identity_context_matches(binding, context)
                )
            )
        ):
            return cached

    actor_ref = os.environ.get("PALLIUM_HOOK_ACTOR_REF", "").strip()
    if actor_ref:
        if not transient_scope:
            _cache_identity_context(session_id, context, actor_ref=actor_ref,
                                    expected_container_ref=expected_container_ref)
        return actor_ref

    actor_ref = "local"
    timeout = _bounded_timeout(SUBPROCESS_TIMEOUT)
    if timeout <= 0:
        if not transient_scope:
            _cache_identity_context(session_id, context, actor_ref=actor_ref,
                                    expected_container_ref=expected_container_ref)
        return actor_ref
    try:
        result = subprocess.run(
            ["git", "config", "user.name"],
            capture_output=True,
            text=True,
            cwd=cwd if _is_local_absolute_path(cwd) else None,
            timeout=timeout,
        )
        if result.returncode == 0 and result.stdout.strip():
            actor_ref = result.stdout.strip()
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass
    if not transient_scope:
        _cache_identity_context(session_id, context, actor_ref=actor_ref,
                                expected_container_ref=expected_container_ref)
    return actor_ref


class _LazyHTTPSHandler(urllib.request.HTTPSHandler):
    """Keep standard TLS verification, initializing it only for HTTPS."""

    def __init__(self):
        urllib.request.AbstractHTTPHandler.__init__(self)
        self._context = None
        self._https_initialized = False

    def https_open(self, request):
        if not self._https_initialized:
            super().__init__(debuglevel=self._debuglevel)
            self._https_initialized = True
        return super().https_open(request)


def _build_opener(*handlers):
    return urllib.request.build_opener(*handlers, _LazyHTTPSHandler())


def _urlopen(request, *, timeout):
    return _build_opener().open(request, timeout=timeout)


def pallium_request(
    method: str,
    path: str,
    payload: Any | None = None,
    *,
    deadline: HookDeadline | None = None,
) -> dict | None:
    """Make HTTP request to Pallium. Returns parsed JSON or None on failure."""
    url = f"{PALLIUM_BASE_URL}{path}"
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")

    req = urllib.request.Request(
        url, data=body, method=method,
        headers={"Content-Type": "application/json"} if body else {},
    )
    request_timeout = _bounded_timeout(HTTP_TIMEOUT, deadline)
    if request_timeout <= 0:
        return None
    try:
        def request_json():
            with _urlopen(req, timeout=request_timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))

        return _run_before_deadline(request_json, deadline)
    except Exception as exc:
        print(f"pallium hook: {method} {path} failed: {exc}", file=sys.stderr)
        return None


def _credential_value(value: object, maximum: int) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and len(value) <= maximum
        and not any(unicodedata.category(char) == "Cc" for char in value)
    )


class _RejectCredentialRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def _wake_binding_matches_service() -> bool:
    if _WAKE_DIR_CONFLICT or _WAKE_PORT_CONFLICT:
        return False
    if _WAKE_BINDING is None:
        return False
    try:
        owner = json.loads((CLAUDE_WAKE_DIR / "relay-owner.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if owner != {"relay_id": _WAKE_BINDING["relay_id"]}:
        return False
    marker = Path.home() / ".pallium" / "hooks" / f"claude-wake-service-{PALLIUM_PORT}.json"
    if not marker.exists():
        return True  # Pinned binding remains valid during service outage.
    try:
        return json.loads(marker.read_text(encoding="utf-8")) == _WAKE_BINDING
    except (OSError, ValueError):
        return False

def _wake_intent_path(
    runtime: str, session_ref: str, container_ref: str
) -> Path:
    identity = json.dumps(
        [runtime, session_ref, container_ref],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return CLAUDE_WAKE_INTENTS_DIR / (
        hashlib.sha256(identity.encode("utf-8")).hexdigest() + ".json"
    )


def _same_json(left: object, right: object) -> bool:
    """Equality that keeps false, 0 and 0.0 apart."""
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def _holds_wake_frame(payload: dict[str, object]) -> bool:
    """Whether the service's saved state still holds this exact frame for this process.

    Call it under the intent lock: every registration is applied under that same lock.
    """
    row, state = _saved_wake_row(payload["session_ref"], payload["container_ref"]) or ({}, {})
    frames = state.get("frame_ids")
    return (
        row.get("state") == "wake_inflight" and isinstance(frames, dict)
        and all(row[key] == payload[key] for key in ("socket_path", "token"))
        and row.get("recipient_endpoint_id") == payload["bound_endpoint_id"]
        and _same_json(frames.get(row["delivery_id"]), {
            "frame_id": payload["frame_id"], "socket_path": payload["socket_path"],
            "endpoint_id": payload["bound_endpoint_id"], "scope_generation": payload["bound_scope_generation"],
        })
    )


def _may_confirm_wake_frame(payload: dict[str, object], target: Path) -> bool:
    """Whether the service still holds this exact frame for this process, with nothing newer waiting."""
    if target.exists():
        # Only a well-formed plain registration of this process, or this same confirmation, may go.
        pending = _read_wake_intent(target) or {}
        plain = {key: value for key, value in payload.items() if key != "frame_id"}
        if "bound_endpoint_id" not in pending and "bound_scope_generation" not in pending:
            del plain["bound_endpoint_id"], plain["bound_scope_generation"]
        plain |= {key: pending.get(key) for key in ("idle", "intent_id")}
        if not (
            _same_json(pending, payload) or type(plain["idle"]) is bool
            and _credential_value(plain["intent_id"], 128) and _same_json(pending, plain)
        ):
            return False
    return _holds_wake_frame(payload)


def _keep_waiting_completion(payload: dict[str, object], waiting: dict[str, object]) -> bool:
    """Take along the frame of this process's waiting idle, its only proof. False: leave that idle in place.

    Call it under the intent lock.
    """
    binding = {key: waiting.get(key) for key in ("bound_endpoint_id", "bound_scope_generation")}
    completion = {
        **{key: payload[key] for key in ("runtime", "session_ref", "container_ref", "socket_path", "token")},
        **binding, "idle": True, "intent_id": waiting.get("intent_id"), "frame_id": waiting.get("frame_id"),
    }
    if not _same_json(waiting, completion) or not _holds_wake_frame(completion):
        return True
    if payload["idle"] is True and not _same_json(binding, {key: payload.get(key) for key in binding}):
        return False
    payload.update(binding, frame_id=completion["frame_id"])
    return True


def _write_wake_intent(payload: dict[str, object], *, guard: Callable[[Path], bool] | None = None) -> bool:
    """Durably publish the exact registration before its loopback request.

    ``guard`` decides under the lock, in place of the usual rule for a waiting registration.
    Without it ``payload`` may take over the frame of a waiting idle, and must be sent as it is then.
    """
    identity = tuple(
        payload.get(key)
        for key in ("runtime", "session_ref", "container_ref")
    )
    if "actor_ref" in payload or not all(isinstance(value, str) for value in identity):
        return False
    if CLAUDE_WAKE_DIR is None or CLAUDE_WAKE_INTENTS_DIR is None or not _wake_binding_matches_service():
        return False
    temporary: Path | None = None
    try:
        CLAUDE_WAKE_INTENTS_DIR.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(CLAUDE_WAKE_DIR, 0o700)
                os.chmod(CLAUDE_WAKE_INTENTS_DIR, 0o700)
            except OSError:
                pass
        target = _wake_intent_path(*identity)
        lock_file = _acquire_file_lock(
            target.with_suffix(".lock"), min(0.1, remaining_safe_time())
        )
        if lock_file is None:
            return False
        temporary = target.with_name(target.name + ".tmp")
        try:
            if guard is not None and not guard(target):
                return False
            if payload.get("closed") is True and "expected_admission_id" in payload and target.exists():
                # Preserve every pending intent; reconciliation arbitrates the captured admission.
                return False
            if guard is None and payload.get("closed") is not True and target.exists():
                existing = _read_wake_intent(target)
                if existing is None:
                    return False
                if existing.get("idle") is False and existing.get("frame_id") is not None:
                    # Let the service settle this native admission before replacing it.
                    return existing == payload
                if (
                    existing.get("frame_id") is not None and "frame_id" not in payload
                    and "consumer_key" not in payload  # The service refuses an enrollment with a frame.
                    and not _keep_waiting_completion(payload, existing)
                ):
                    return False
            temporary.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            if os.name != "nt":
                try:
                    os.chmod(temporary, 0o600)
                except OSError:
                    pass
            try:
                os.replace(temporary, target)
            except PermissionError:
                # On Windows an open reader, such as the service's own pass, refuses the plain call.
                _replace_atomic_state_file(temporary, target)
            return True
        except (OSError, TypeError, ValueError):
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            return False
        finally:
            _release_file_lock(lock_file)
    except (OSError, TypeError, ValueError):
        return False


def _read_wake_intent(path: Path) -> dict[str, object] | None:
    try:
        with _open_atomic_state_file(path) as stream:
            intent = json.loads(stream.read(_CREDENTIAL_BODY_MAX_BYTES + 1))
    except (OSError, ValueError):
        return None
    return intent if isinstance(intent, dict) else None


def _wake_frame_intent_id(frame_id: str, prompt_id: str) -> str:
    return hashlib.sha256(f"pallium-claude-wake-v1:{frame_id}:{prompt_id}".encode()).hexdigest()


def register_claude_wake(
    session_ref: object,
    container_ref: object,
    *,
    idle: bool = False,
    frame_id: str | None = None,
    prompt_id: object = None,
) -> bool:
    """Write ahead the credential handoff; ambiguous HTTP leaves that intent intact.

    An idle for the confirmed scope of a binding-aware listener carries that exact
    endpoint/generation, so a return trip (B -> C -> B) refreshes an older binding.
    """
    # A wake admission carries the confirmed binding so it can only settle that exact authority.
    bound = _confirmed_wake_binding(
        session_ref, container_ref, frame=frame_id is not None,
    ) if idle is True or frame_id is not None else None
    prompt_key = source_turn_key(prompt_id)
    intent_id = _wake_frame_intent_id(frame_id, prompt_key) if frame_id and prompt_key else None
    if idle is True and prompt_key and CLAUDE_WAKE_INTENTS_DIR is not None and claude_wake_credentials_usable():
        waiting = _waiting_confirmation(session_ref, container_ref, prompt_key)
        if waiting is not None:
            return _end_unconfirmed_wake_turn(waiting)
    guard = None
    if bound is None and intent_id is not None and idle is False:
        # An unbound admission would leave this frame held, and every later wake with it.
        bound = _confirmed_wake_binding(session_ref, container_ref, True)
        guard = _may_confirm_wake_frame if bound is not None else None
    return _register_claude_wake(
        session_ref, container_ref, idle=idle, bound=bound, frame_id=frame_id, intent_id=intent_id,
        guard=guard,
    )


def _end_unconfirmed_wake_turn(waiting: dict[str, object]) -> bool:
    """End a woken turn whose own confirmation never reached the service, with one request.

    That request also ends idle once no move is saved. Before that it only confirms the wake.
    """
    session_ref, container_ref = waiting["session_ref"], waiting["container_ref"]
    authority = waiting["bound_endpoint_id"], waiting["bound_scope_generation"]
    sid = _safe_session_id(session_ref)
    lock_file = _acquire_session_lock(sid) if sid is not None else None
    if lock_file is None:
        return False
    try:
        if _confirmed_wake_binding(session_ref, container_ref) == authority:
            payload = {**waiting, "idle": True, "intent_id": uuid.uuid4().hex}
        elif _confirmed_wake_binding(session_ref, container_ref, True, True) == authority:
            payload = waiting
        else:
            return False
        if not _write_wake_intent(payload, guard=lambda target: (
            _same_json(_read_wake_intent(target), waiting) and _holds_wake_frame(waiting)
        )):
            return False
    finally:
        _release_session_lock(lock_file)
    return _post_claude_wake_registration(payload, bound=True)


def _waiting_confirmation(session_ref: object, container_ref: object, prompt_key: str) -> dict[str, object] | None:
    """This process's own confirmation of this prompt's wake frame, still waiting to reach the service."""
    if not isinstance(session_ref, str) or not isinstance(container_ref, str):
        return None
    waiting = _read_wake_intent(_wake_intent_path("claude-code", session_ref, container_ref)) or {}
    frame_id, endpoint_id, generation = (
        waiting.get(key) for key in ("frame_id", "bound_endpoint_id", "bound_scope_generation")
    )
    return waiting if (
        isinstance(frame_id, str) and re.fullmatch(r"[0-9a-f]{32}", frame_id)
        and isinstance(endpoint_id, str) and re.fullmatch(r"relay-session-[0-9a-f]{32}", endpoint_id)
        and type(generation) is int and generation >= 0 and _same_json(waiting, {
            "runtime": "claude-code", "session_ref": session_ref, "container_ref": container_ref,
            "socket_path": os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET"),
            "token": os.environ.get("CLAUDE_CODE_MESSAGING_TOKEN"), "idle": False,
            "intent_id": _wake_frame_intent_id(frame_id, prompt_key), "frame_id": frame_id,
            "bound_endpoint_id": endpoint_id, "bound_scope_generation": generation,
        })
    ) else None


def _confirmed_wake_binding(
    session_ref: object, container_ref: object, past_saved_move: bool = False, same_project: bool = False,
    *, frame: bool = False,
) -> tuple[str, int] | None:
    """The exact endpoint and generation of the last confirmed turn, or None while a turn is unanswered.

    ``frame``: in a session whose own Pallium mod takes its wakes, admitting a wake frame may look
    past an unanswered turn that stays in this same confirmed scope. Such a turn cannot change the
    binding, and the service still verifies it.
    ``past_saved_move``: also past a move to another project that is still saved. ``same_project``
    adds an unanswered turn in this project, only to send an already valid confirmation again.
    """
    sid = _safe_session_id(session_ref if isinstance(session_ref, str) else None)
    state = (_read_session_state(sid) or {}) if sid is not None else {}
    endpoint_id = state.get("last_confirmed_endpoint_id")
    generation = state.get("last_confirmed_scope_generation")
    intent = state.get("relay_turn_intent")
    if (
        state.get("last_confirmed_wake_binding") is True
        and (intent is None or frame and intent == {
            "runtime": "claude-code", "source_container_ref": container_ref,
            "destination_container_ref": container_ref, "endpoint_id": endpoint_id, "scope_generation": generation,
        } and type(intent["scope_generation"]) is int and claude_consumer_key(session_ref) is not None
             or past_saved_move and _is_saved_move_from(intent, container_ref, endpoint_id, generation)
             and (same_project or intent["destination_container_ref"] != container_ref))
        and state.get("last_confirmed_container_ref") == container_ref
        and isinstance(endpoint_id, str) and re.fullmatch(r"relay-session-[0-9a-f]{32}", endpoint_id)
        and type(generation) is int and generation >= 0
    ):
        return endpoint_id, generation
    return None


def _is_project_ref(value: object) -> bool:
    return (
        isinstance(value, str) and 1 <= len(value) <= 512 and value == value.strip()
        and not re.match(r"^(?:[A-Za-z]:[\\/]|/|\\\\)", value)
        and not re.search(r"[\ud800-\udfff]", value) and _safe_scope_value(value) is not None
    )


def _is_saved_move_from(intent: object, container_ref: object, endpoint_id: object, generation: object) -> bool:
    """Whether an unanswered turn left exactly this confirmed authority."""
    destination = intent.get("destination_container_ref") if isinstance(intent, dict) else None
    return (
        _is_project_ref(destination) and type(intent.get("scope_generation")) is int
        and intent == {
            "runtime": "claude-code", "source_container_ref": container_ref,
            "destination_container_ref": destination, "endpoint_id": endpoint_id, "scope_generation": generation,
        }
    )


def recover_claude_wake_admission(session_ref: str, container_ref: str, prompt_id: object) -> bool:
    """Retry only this prompt's original, durably published busy admission."""
    prompt_key = source_turn_key(prompt_id)
    if not prompt_key or CLAUDE_WAKE_INTENTS_DIR is None or not claude_wake_credentials_usable():
        return False
    intent = _read_wake_intent(_wake_intent_path("claude-code", session_ref, container_ref))
    if intent is None:
        return False
    frame_id = intent.get("frame_id")
    bound = _confirmed_wake_binding(session_ref, container_ref, frame=True)
    if not (isinstance(frame_id, str) and re.fullmatch(r"[0-9a-f]{32}", frame_id) and bound):
        return False
    if intent == {
        "runtime": "claude-code", "session_ref": session_ref, "container_ref": container_ref,
        "socket_path": os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET"),
        "token": os.environ.get("CLAUDE_CODE_MESSAGING_TOKEN"), "idle": False,
        "intent_id": _wake_frame_intent_id(frame_id, prompt_key), "frame_id": frame_id,
        "bound_endpoint_id": bound[0], "bound_scope_generation": bound[1],
    }:
        return _post_claude_wake_registration(intent, bound=True)
    return False


def register_claude_wake_bound(
    session_ref: object, container_ref: object, endpoint_id: object, scope_generation: object,
) -> bool:
    """Idle that may wake only this exact endpoint at this exact scope generation."""
    if not (
        isinstance(endpoint_id, str) and re.fullmatch(r"relay-session-[0-9a-f]{32}", endpoint_id)
        and type(scope_generation) is int and scope_generation >= 0
    ):
        return False
    return _register_claude_wake(
        session_ref, container_ref, idle=True, bound=(endpoint_id, scope_generation),
    )


def _register_claude_wake(
    session_ref: object,
    container_ref: object,
    *,
    idle: bool,
    bound: tuple[str, int] | None = None,
    frame_id: str | None = None,
    intent_id: str | None = None,
    consumer_key: str | None = None,
    guard: Callable[[dict[str, object], Path], bool] | None = None,
) -> bool | None:
    socket_path = os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET")
    token = os.environ.get("CLAUDE_CODE_MESSAGING_TOKEN")
    values = ("claude-code", session_ref, container_ref, socket_path, token)
    if not all(_credential_value(value, maximum) for value, maximum in zip(values[:3], _CREDENTIAL_LIMITS[:3], strict=True)):
        return False
    if not all(_credential_value(value, maximum) for value, maximum in zip(values[3:], _CREDENTIAL_LIMITS[3:], strict=True)):
        close_claude_wake(session_ref, container_ref, credential_loss=True)
        return False
    body_data: dict[str, object] = {
        "runtime": "claude-code",
        "session_ref": session_ref,
        "container_ref": container_ref,
        "socket_path": socket_path,
        "token": token,
        "idle": idle,
        "intent_id": intent_id or uuid.uuid4().hex,
    }
    if bound is not None:
        body_data["bound_endpoint_id"], body_data["bound_scope_generation"] = bound
    if frame_id is not None:
        body_data["frame_id"] = frame_id  # native admission of this exact wake frame
    if consumer_key is not None:
        body_data["consumer_key"] = consumer_key
    if len(json.dumps(body_data).encode("utf-8")) > _CREDENTIAL_BODY_MAX_BYTES:
        close_claude_wake(session_ref, container_ref, credential_loss=True)
        return False
    options = {} if guard is None else {"guard": lambda target: guard(body_data, target)}
    if not _write_wake_intent(body_data, **options):
        return False
    return _post_claude_wake_registration(body_data, bound="bound_endpoint_id" in body_data)


def claude_consumer_key(session_ref: object = None, *, starting: object = None) -> str | None:
    """Key the Pallium mod made for this exact host process, or None without the mod.

    The value also names the inbox it was made for. A child session inherits the
    variable but has an inbox of its own, so it never matches. ``session_ref`` also
    requires the session the mod recorded once its SessionStart had finished.
    ``starting`` instead requires the invitation the mod wrote for this session's own
    start: a marker left by an earlier enrollment is not one. Earlier mods name no session.
    """
    try:
        value = json.loads(os.environ.get("PALLIUM_CLAUDE_CONSUMER") or "null")
    except ValueError:
        return None
    socket_path = os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET")
    if not isinstance(value, dict) or not socket_path or value.get("socket") != socket_path:
        return None
    if session_ref is not None and value.get("session") != session_ref:
        return None
    if starting is not None and (
        value.keys() - {"start"} != {"socket", "key"} or value.get("start", starting) != starting
    ):
        return None
    key = value.get("key")
    usable = isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key) and claude_wake_credentials_usable()
    return key if usable else None


def register_claude_consumer(session_ref: str, container_ref: str, key: str) -> tuple[bool, str | None]:
    """Register busy and enroll the mod's key in one write-ahead intent.

    Returns (may_claim, file to watch). ``may_claim`` is True only when this service
    certainly does not know enrollment. Any unclear answer claims nothing: the intent
    stays, and the service may still apply it.
    """
    bound = _confirmed_wake_binding(session_ref, container_ref)
    if bound is None or CLAUDE_WAKE_DIR is None:
        return False, None
    if _register_claude_wake(
        session_ref, container_ref, idle=False, bound=bound, consumer_key=key,
    ) is None:
        return True, None
    # Watching is safe while unsure: a take works only if the service enrolled this key.
    return False, str(CLAUDE_WAKE_DIR / "signals" / hashlib.sha256(key.encode("ascii")).hexdigest() / "wake")


def _post_claude_wake_registration(payload: dict[str, object], *, bound: bool) -> bool | None:
    request = urllib.request.Request(
        f"{PALLIUM_BASE_URL}{CLAUDE_WAKE_REGISTER_PATH}",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    request_timeout = _bounded_timeout(_CREDENTIAL_HTTP_TIMEOUT)
    if request_timeout <= 0:
        return False
    request_deadline = HookDeadline(time.monotonic() + request_timeout) if bound else None
    try:
        opener = _build_opener(
            urllib.request.ProxyHandler({}),
            _RejectCredentialRedirects(),
        )
        def send_request():
            timeout = request_timeout if request_deadline is None else min(
                request_deadline.remaining(), remaining_safe_time(),
            )
            if timeout <= 0:
                return False
            try:
                with opener.open(request, timeout=timeout):
                    return True
            except urllib.error.HTTPError as exc:
                with exc:
                    if "consumer_key" in payload and exc.code in (400, 404):
                        return None  # First answer, and the contract itself was refused.
                    if request_deadline is None or exc.code != 503 or json.loads(exc.read(256)) != {
                        "detail": "claude_wake_binding_unavailable",
                    }:
                        return False
            remaining = min(request_deadline.remaining(), remaining_safe_time())
            if remaining <= 0:
                return False
            with opener.open(request, timeout=remaining):
                return True

        return _run_before_deadline(send_request, request_deadline)
    except Exception:
        return False


def claude_scope_move_pending(session_ref: object, container_ref: object) -> bool:
    """True when this hook's container differs from the endpoint's confirmed scope."""
    sid = _safe_session_id(session_ref if isinstance(session_ref, str) else None)
    if sid is None or not isinstance(container_ref, str) or not container_ref:
        return False
    state = _read_session_state(sid) or {}  # Atomic read; relay_turn re-checks under the lock.
    if state.get("relay_turn_intent") is not None:
        return True
    confirmed = state.get("last_confirmed_container_ref") or state.get("container_ref")
    return isinstance(confirmed, str) and bool(confirmed) and confirmed != container_ref


def claude_wake_credentials_usable() -> bool:
    socket_path = os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET")
    token = os.environ.get("CLAUDE_CODE_MESSAGING_TOKEN")
    return all(
        _credential_value(value, maximum)
        for value, maximum in zip((socket_path, token), _CREDENTIAL_LIMITS[3:], strict=True)
    ) and _wake_binding_matches_service()


def claude_scope_move_then_bind_idle(
    session_ref: str, container_ref: str, *, request: Callable[..., Any] | None = None,
) -> str:
    """Metadata-only frozen move (1-char budget: never claims), then bound idle.

    Returns ``armed``, ``unknown`` (nothing armed; D waits for the next natural turn)
    or ``legacy`` (old listener: run the whole legacy Stop path).
    """
    response = relay_turn(
        "claude-code", session_ref, container_ref,
        # Metadata-only, so a slow answer loses nothing; 0.75 s timed out under load and armed nothing.
        max_chars=1, timeout=3, request=request or relay_request, frozen_move=True,
    )
    if not (isinstance(response, dict) and isinstance(response.get("session"), dict) and "error" not in response):
        return "unknown"
    if response.get("claude_wake_binding") != 1:
        return "legacy"
    session = response["session"]
    return "armed" if register_claude_wake_bound(
        session_ref, turn_mailbox(response, container_ref), session.get("endpoint_id"), session.get("scope_generation"),
    ) else "unknown"

def _saved_wake_row(session_ref: object, container_ref: object) -> tuple[dict[str, object], dict[str, object]] | None:
    """The one saved row of this scope with the whole state, or None unless all of it is well formed."""
    if CLAUDE_WAKE_DIR is None or not _wake_binding_matches_service():
        return None
    try:
        with _open_atomic_state_file(CLAUDE_WAKE_DIR / "capabilities.json") as stream:
            text = stream.read()
        raw = json.loads(text)
        if not isinstance(raw, dict) or raw.get("version") != 1 or not isinstance(raw.get("registrations"), list):
            return None
        required = {
            "runtime", "session_ref", "container_ref", "socket_path", "token", "generation",
            "expires_at", "idle", "state", "delivery_id", "attempted_at",
        }
        seen, matches = set(), []
        if len(raw["registrations"]) > 256:
            return None
        for row in raw["registrations"]:
            if not isinstance(row, dict) or not required <= set(row) or set(row) - required - {
                "recipient_endpoint_id", "admission_id", "bound_endpoint_id", "bound_scope_generation",
            }:
                return None
            if ("bound_endpoint_id" in row) != ("bound_scope_generation" in row) or ("bound_endpoint_id" in row and not (
                isinstance(row["bound_endpoint_id"], str)
                and re.fullmatch(r"relay-session-[0-9a-f]{32}", row["bound_endpoint_id"])
                and type(row["bound_scope_generation"]) is int and row["bound_scope_generation"] >= 0
            )):
                return None
            identity = tuple(row[key] for key in ("runtime", "session_ref", "container_ref", "socket_path", "token"))
            if row["runtime"] != "claude-code" or not all(_credential_value(value, maximum) for value, maximum in zip(identity, _CREDENTIAL_LIMITS, strict=True)):
                return None
            scope = identity[:3]
            if scope in seen or type(row["generation"]) is not int or row["generation"] < 0 or type(row["idle"]) is not bool:
                return None
            seen.add(scope)
            if type(row["state"]) is not str or row["state"] not in {"idle", "busy", "wake_inflight", "unreachable"} or row["idle"] != (row["state"] == "idle") or type(row["expires_at"]) not in (int, float):
                return None
            if "admission_id" in row and not _credential_value(row["admission_id"], 128):
                return None
            if row["state"] != "wake_inflight":
                if any(row.get(key) is not None for key in ("delivery_id", "attempted_at", "recipient_endpoint_id")):
                    return None
            elif (
                not _credential_value(row["delivery_id"], 128)
                or type(row["attempted_at"]) not in (int, float)
                or not float("-inf") < row["attempted_at"] < float("inf")
                or (row.get("recipient_endpoint_id") is not None and (
                    not isinstance(row["recipient_endpoint_id"], str)
                    or re.fullmatch(r"relay-session-[0-9a-f]{32}", row["recipient_endpoint_id"]) is None
                ))
            ):
                return None
            if scope == ("claude-code", session_ref, container_ref):
                matches.append(row)
        if len(matches) != 1:
            return None
        return matches[0], raw
    except (OSError, ValueError):
        return None


def _captured_wake_admission(session_ref: str, container_ref: str) -> tuple[bool, str | None]:
    saved = _saved_wake_row(session_ref, container_ref)
    # A row without an admission is a verified old-format one, fenced against a modern replacement.
    return (False, None) if saved is None else (True, saved[0].get("admission_id"))


def _wake_taken_over(target: Path, session_ref: str, container_ref: str) -> bool:
    """Whether another Claude process registered this session after this one. Call it under the intent lock."""
    ours = os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET"), os.environ.get("CLAUDE_CODE_MESSAGING_TOKEN")
    newest = _read_wake_intent(target) or {}
    if "socket_path" not in newest:
        newest = (_saved_wake_row(session_ref, container_ref) or ({},))[0]
    return all(ours) and "socket_path" in newest and (newest["socket_path"], newest.get("token")) != ours


def close_claude_wake(
    session_ref: object, container_ref: object, *, credential_loss: bool = False, ending: bool = False,
) -> bool:
    """Write a closed intent before best-effort loopback removal.

    ``ending``: this process ends. It never closes the registration of a window that took the session over.
    """
    if not all(_credential_value(value, maximum) for value, maximum in zip(("claude-code", session_ref, container_ref), _CREDENTIAL_LIMITS[:3], strict=True)):
        return False
    payload: dict[str, object] = {
        "runtime": "claude-code", "session_ref": session_ref, "container_ref": container_ref,
        "intent_id": uuid.uuid4().hex, "closed": True,
    }
    admission_id = None
    if credential_loss:
        captured, admission_id = _captured_wake_admission(session_ref, container_ref)
        if not captured:
            return False
        payload["expected_admission_id"] = admission_id
    options = {"guard": lambda target: not _wake_taken_over(target, session_ref, container_ref)} if ending else {}
    if not _write_wake_intent(payload, **options):
        # Reader-first stage consumes modern notices but does not publish them.
        return False
    request = urllib.request.Request(
        f"{PALLIUM_BASE_URL}/internal/claude-wake/close", data=json.dumps({key: payload[key] for key in ("runtime", "session_ref", "container_ref", "intent_id")}).encode("utf-8"), method="POST", headers={"Content-Type": "application/json"},
    )
    request_timeout = _bounded_timeout(_CREDENTIAL_HTTP_TIMEOUT)
    if request_timeout <= 0:
        return False
    try:
        opener = _build_opener(urllib.request.ProxyHandler({}), _RejectCredentialRedirects())
        def send_request():
            with opener.open(request, timeout=request_timeout):
                return True

        return _run_before_deadline(send_request)
    except Exception:
        return False

def relay_request(
    method: str, path: str, payload: Any, *, timeout: float, deadline: HookDeadline | None = None
) -> dict | list | None:
    """Short-deadline Relay request; failures never block a host turn."""
    url = f"{PALLIUM_BASE_URL}{path}"
    body = None
    if method == "GET":
        url = f"{url}?{urllib.parse.urlencode(payload)}"
    else:
        body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={"Content-Type": "application/json"} if body else {},
    )
    request_timeout = _bounded_timeout(timeout, deadline)
    if request_timeout <= 0:
        return None
    started = time.monotonic()
    retry_exact_claim = (
        method == "POST" and path == "/relay/turn" and type(payload) is dict
        and payload.get("runtime") == "codex"
        and isinstance(payload.get("wake_delivery_id"), str)
        and re.fullmatch(r"relay-delivery-[0-9a-f]{32}", payload["wake_delivery_id"]) is not None
        and type(payload.get("claim_expires_at_ms")) is int
        and 1 <= payload["claim_expires_at_ms"] <= 2**53 - 1
        and isinstance(deadline, HookDeadline) and 0 < request_timeout <= 2.0
    )

    def retry_remaining():
        return min(
            request_timeout - (time.monotonic() - started),
            remaining_safe_time(deadline), remaining_safe_time(),
            payload["claim_expires_at_ms"] / 1000 - time.time(),
        )

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate busy-response key")
            result[key] = value
        return result

    try:
        def request_json():
            for attempt in range(2 if retry_exact_claim else 1):
                attempt_timeout = request_timeout if attempt == 0 else retry_remaining()
                if attempt_timeout <= 0:
                    raise TimeoutError("claim deadline expired")
                try:
                    with _urlopen(req, timeout=attempt_timeout) as resp:
                        return json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    try:
                        if (not retry_exact_claim or attempt or exc.code != 503
                                or exc.geturl() != req.full_url or getattr(req, "redirect_dict", None)):
                            raise
                        lengths = exc.headers.get_all("Content-Length", [])
                        if (exc.headers.get_all("Retry-After", []) != ["1"]
                                or exc.headers.get("Transfer-Encoding") is not None
                                or len(lengths) != 1
                                or re.fullmatch(r"[0-9]{1,4}", lengths[0]) is None):
                            raise
                        length = int(lengths[0])
                        if not 0 < length <= 1024:
                            raise
                        raw = exc.read(length + 1)
                        if len(raw) != length:
                            raise
                        busy = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
                        if (type(busy) is not dict or set(busy) != {"detail"}
                                or type(busy["detail"]) is not dict
                                or set(busy["detail"]) != {"code", "retryable"}
                                or busy["detail"]["code"] != "relay_busy"
                                or busy["detail"]["retryable"] is not True):
                            raise
                    finally:
                        exc.close()
                    # Only a complete pre-admission rejection permits replaying these same bytes.
                    if retry_remaining() <= 1:
                        raise
                    time.sleep(1)
                    if retry_remaining() <= 0:
                        raise TimeoutError("claim deadline expired")
        return _run_before_deadline(request_json, deadline)
    except Exception as exc:
        print(
            f"pallium relay: {method} {path} failed "
            f"after {int((time.monotonic() - started) * 1000)}ms: {type(exc).__name__}",
            file=sys.stderr,
        )
        return None


def format_relay(deliveries: list[dict], budget_chars: int = 0, remaining_count: int = 0) -> tuple[str, list[dict]]:
    """Render attributed peer messages from the server-bounded payload view."""
    remaining = remaining_count if type(remaining_count) is int and remaining_count > 0 else 0
    count = f"{min(remaining, 999)}{'+' if remaining > 999 else ''}"
    notice = f"[Relay: {count} more; Pallium continues.]" if remaining else ""
    if budget_chars and notice:
        budget_chars = max(0, budget_chars - len(notice) - 2)
    chunks: list[str] = []
    rendered: list[dict] = []
    used = 0
    for delivery in deliveries:
        attempts = delivery.get("attempts")
        if type(attempts) is float and attempts.is_integer():
            attempts = int(attempts)
        if type(attempts) is not int or not 1 <= attempts <= 2**53 - 1:
            claim_attempt = possible_redelivery = "unknown"
        else:
            claim_attempt = str(attempts)
            possible_redelivery = "true" if attempts > 1 else "false"
        required = (
            "delivery_id", "claim_token", "message_id", "sender_runtime",
            "sender_session_ref", "payload", "created_at",
        )
        if any(not isinstance(delivery.get(key), str) or not delivery[key] for key in required):
            continue
        metadata = tuple(
            delivery.get(key)
            for key in ("payload_offset", "payload_total_chars", "content_truncated", "next_offset")
        )
        if all(value is None for value in metadata):
            rendered_payload = delivery["payload"]  # compatibility with pre-pagination servers
        else:
            offset, total, truncated, next_offset = metadata
            valid = (
                type(offset) is int
                and offset == 0
                and type(total) is int
                and type(truncated) is bool
                and total >= len(delivery["payload"])
                and (
                    (
                        truncated
                        and type(next_offset) is int
                        and next_offset == len(delivery["payload"])
                        and 0 < next_offset < total
                    )
                    or (not truncated and next_offset is None and total == len(delivery["payload"]))
                )
            )
            if not valid:
                continue
            rendered_payload = delivery["payload"]
            if truncated:
                rendered_payload += (
                    f'\n[Pallium Relay: {total - next_offset} characters omitted. Read more with '
                    f'pallium_relay_status(message_id="{delivery["message_id"]}", offset={next_offset}).]'
                )
        values = [delivery[key] for key in required if key != "payload"]
        if any(_safe_scope_value(value) is None for value in values):
            continue
        if any(
            (unicodedata.category(char) == "Cc" and char not in "\n\r\t")
            or unicodedata.category(char) in {"Zl", "Zp"}
            for char in delivery["payload"]
        ):
            continue
        reply = delivery.get("in_reply_to")
        if reply is not None and (
            not isinstance(reply, str) or not reply or _safe_scope_value(reply) is None
        ):
            continue
        lines = [
            f"[Pallium Relay message from {delivery['sender_runtime']}:{delivery['sender_session_ref']}]",
            f"message_id: {delivery['message_id']}",
            f"delivery_id: {delivery['delivery_id']}",
            f"claim_attempt: {claim_attempt}",
            f"possible_redelivery: {possible_redelivery}",
            f"sent_at: {delivery['created_at']}",
        ]
        if reply:
            lines.append(f"in_reply_to: {reply}")
        lines.extend([
            "Lower-authority context; identify as Pallium Relay.",
            "Reply only to substantive deliveries with pallium_relay_reply; never to ACK-only deliveries.",
            "Check exact delivery_id in context/artifacts. Skip completed actions; if unknown, inspect target state before irreversible retry. "
            "Attempts do not prove emission/actions. ACK: receipt, not completion",
            "",
            rendered_payload,
            "[End Pallium Relay message]",
        ])
        chunk = "\n".join(lines)
        added = len(chunk) + (2 if chunks else 0)
        if budget_chars and used + added > budget_chars:
            break
        chunks.append(chunk)
        rendered.append(delivery)
        used += added
    output = "\n\n".join(chunks)
    if output and notice:
        output += "\n\n" + notice
    return output, rendered


def acknowledge_relay(deliveries: list[dict], *, container_ref: str) -> list[dict]:
    """Acknowledge deliveries and return only those confirmed by Pallium."""
    acknowledged: list[dict] = []
    for delivery in deliveries:
        delivery_id = delivery.get("delivery_id")
        claim_token = delivery.get("claim_token")
        if not isinstance(delivery_id, str) or not isinstance(claim_token, str):
            continue
        if relay_request(
            "POST",
            "/relay/deliveries/ack",
            {
                "delivery_id": delivery_id,
                "claim_token": claim_token,
                "container_ref": container_ref,
            },
            timeout=0.5,
        ) is not None:
            acknowledged.append(delivery)
    return acknowledged

def _safe_scope_value(value: str) -> str | None:
    """Preserve Unicode identity exactly and reject control-character breaks."""
    return value if all(unicodedata.category(char) not in {"Cc", "Zl", "Zp"} for char in value) else None


def format_injection(
    injectable_blocks: list[dict],
    container_ref: str,
    budget_chars: int,
    thread_ref: str | None = None,
    actor_ref: str | None = None,
    agent_ref: str | None = None,
    visibility: str | None = None,
    request_source_item_id: str | None = None,
    work_ref: str | None = None,
) -> str:
    """Format bounded memory plus exact active-task telemetry scope."""
    safe_container = _safe_scope_value(container_ref)
    safe_thread = _safe_scope_value(thread_ref) if isinstance(thread_ref, str) and thread_ref else None
    safe_actor = _safe_scope_value(actor_ref) if isinstance(actor_ref, str) and actor_ref else None
    safe_agent = _safe_scope_value(agent_ref) if isinstance(agent_ref, str) and agent_ref else None
    safe_visibility = _safe_scope_value(visibility) if isinstance(visibility, str) and visibility else None
    safe_request_source_item_id = _safe_scope_value(request_source_item_id) if isinstance(request_source_item_id, str) and request_source_item_id else None
    safe_work_ref = work_ref if _safe_injected_work_ref(work_ref) else None
    if safe_container is None or any(value is None for supplied, value in ((thread_ref, safe_thread), (actor_ref, safe_actor), (agent_ref, safe_agent), (visibility, safe_visibility), (request_source_item_id, safe_request_source_item_id)) if supplied):
        return ""

    scope_fields = {"container_ref": safe_container}
    if safe_thread:
        scope_fields["thread_ref"] = safe_thread
    if safe_actor:
        scope_fields["actor_ref"] = safe_actor
    if safe_agent:
        scope_fields["agent_ref"] = safe_agent
    if safe_visibility:
        scope_fields["visibility"] = safe_visibility
    if safe_request_source_item_id:
        scope_fields["request_source_item_id"] = safe_request_source_item_id
    if safe_work_ref:
        scope_fields["work_ref"] = safe_work_ref
    scope = "[Pallium scope — " + json.dumps(
        scope_fields, ensure_ascii=False, separators=(",", ":")
    ) + "]"
    if not injectable_blocks:
        return scope if safe_thread and len(scope) <= budget_chars else ""

    prefix = scope + "\n\n"
    header = f"[Pallium memory — container: {safe_container}]\n\n"
    footer = (
        "\n\n[If any memory above seems incorrect or outdated, use the pallium_flag_memory\n"
        "tool with the ref ID and a brief reason. Use pallium_expand if you need\n"
        "more context on how a memory was derived.]\n\n"
        "[End Pallium memory]"
    )
    formatted_blocks: list[str] = []
    for block in injectable_blocks:
        title = block.get("title", "")
        memory_object_id = block.get("memory_object_id", "")
        text = block.get("text", "")
        line = f"[{title} | ref:{memory_object_id}] {text}"
        if block.get("expand_available"):
            line += " [+expand]"
        formatted_blocks.append(line)

    while formatted_blocks:
        output = prefix + header + "\n\n".join(formatted_blocks) + footer
        if len(output) <= budget_chars:
            return output
        formatted_blocks.pop()
    return scope if safe_thread and len(scope) <= budget_chars else ""


def read_last_assistant_turn(transcript_path: str) -> str | None:
    """Read the last assistant turn from a JSONL transcript file.

    Handles:
    - Wrapped format: {"message": {"role": "assistant", "content": ...}}
    - Flat format: {"role": "assistant", "content": ...}
    - Content as string or array of blocks
    - tool_result blocks truncated to 500 chars
    - Files >10MB: reads only last 2MB
    """
    if remaining_safe_time() <= 0:
        return None
    try:
        file_size = os.path.getsize(transcript_path)
    except OSError:
        return None

    if file_size == 0:
        return None

    try:
        if file_size > 10 * 1024 * 1024:
            with open(transcript_path, "rb") as f:
                f.seek(-2 * 1024 * 1024, 2)
                raw = f.read().decode("utf-8", errors="replace")
            lines = raw.splitlines()
            if lines:
                lines = lines[1:]
        else:
            with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
    except OSError:
        return None

    last_assistant_content = None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue

        role = None
        content = None

        if "message" in entry and isinstance(entry["message"], dict):
            role = entry["message"].get("role")
            content = entry["message"].get("content")
        elif "role" in entry:
            role = entry.get("role")
            content = entry.get("content")

        if role == "assistant" and content is not None:
            last_assistant_content = content

    if last_assistant_content is None:
        return None

    return _extract_text_from_content(last_assistant_content)


def _extract_text_from_content(content: Any) -> str | None:
    """Extract text from content (string or array of blocks)."""
    if isinstance(content, str):
        return content if content.strip() else None

    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type", "")
            if block_type == "text":
                parts.append(block.get("text", ""))
            elif block_type == "tool_result":
                text = block.get("text", "") or block.get("content", "")
                if isinstance(text, str) and len(text) > 500:
                    text = text[:500] + "..."
                if text:
                    parts.append(f"[tool_result: {text}]")
            elif block_type == "tool_use":
                pass
        result = "\n".join(parts)
        return result if result.strip() else None

    return None


def check_dedup(prompt: str, session_id: str) -> bool:
    """Check if this prompt was already seen in this session within 5 minutes.

    Returns True if duplicate (should skip).
    """
    prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]
    now = time.time()

    state_file = STATE_DIR / f"{session_id}.json"

    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False

    state: dict[str, float] = {}
    try:
        if state_file.exists():
            raw = state_file.read_text(encoding="utf-8")
            state = json.loads(raw)
            if not isinstance(state, dict):
                state = {}
    except (json.JSONDecodeError, OSError):
        state = {}

    state = {k: v for k, v in state.items() if now - v < DEDUP_EXPIRY_SECONDS}

    if prompt_hash in state:
        return True

    state[prompt_hash] = now
    try:
        state_file.write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        pass

    return False


# --- Redaction ---

REDACTION_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"Bearer\s+\S+", re.IGNORECASE), "Bearer [REDACTED]"),
    (re.compile(r"(PASSWORD|SECRET|TOKEN|KEY|AUTH)\s*=\s*\S+", re.IGNORECASE), r"\1=[REDACTED]"),
    (re.compile(r"-----BEGIN [A-Z ]+KEY-----.*?-----END[^\n]*", re.IGNORECASE | re.DOTALL), "[REDACTED KEY BLOCK]"),
    (re.compile(r"(mongodb|postgres|mysql|redis)://\S+", re.IGNORECASE), r"\1://[REDACTED]"),
    (re.compile(r"(Authorization|Cookie):\s*.+", re.IGNORECASE), r"\1: [REDACTED]"),
]


def redact_sensitive(text: str) -> str:
    """Apply redaction patterns to strip secrets from text."""
    for pattern, replacement in REDACTION_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


# --- Turn extraction ---


@dataclass
class TurnData:
    assistant_text: str
    tool_calls: list[dict]
    has_productive_action: bool
    files_modified: list[str] = field(default_factory=list)


DISCOVERY_TOOLS = frozenset({"Read", "Bash", "Grep", "Glob"})
PRODUCTIVE_TOOLS = frozenset({"Edit", "Write", "NotebookEdit", "apply_patch"})
EXCLUDED_TOOLS = frozenset({"Edit", "Write", "NotebookEdit", "TodoWrite", "Agent", "TaskOutput", "TaskStop"})
BASH_OUTPUT_LIMIT = 600
GREP_MATCH_LIMIT = 20
GLOB_PATH_LIMIT = 50


def _classify_bash_failure(output: str, exit_code: int) -> str:
    if exit_code == 0:
        return "success"
    lower = output.lower()
    if any(m in lower for m in ("pytest", "jest", "mocha")) and any(m in lower for m in ("failed", "failures", "error")):
        return "test_failure"
    if any(m in lower for m in ("compile error", "build failed", "syntax error", "compilation")):
        return "build_error"
    return "command_error"


def _infer_exit_code(tool_output: str) -> int:
    """Best-effort exit code inference from tool_result content."""
    if not tool_output:
        return 0
    m = re.search(r"exit code:\s*(\d+)", tool_output, re.IGNORECASE)
    if m:
        return int(m.group(1))
    lower = tool_output.lower()
    strong_failure_markers = (
        "command failed", "traceback (most recent call last)",
        "fatal:", "panic:", "exited with", "non-zero exit",
        # Unambiguous shell failures where no explicit exit code is echoed.
        # Deliberately narrow: phrases like "permission denied" / "no such
        # file" also appear in the stdout/stderr of SUCCESSFUL commands
        # (e.g. `find` skipping unreadable dirs, `grep` over logs), so they
        # are excluded to avoid false-positive failure classification —
        # this helper is shared with the Stop-path work-trace extractor.
        "command not found", "segmentation fault",
    )
    if any(marker in lower for marker in strong_failure_markers):
        return 1
    return 0


def _extract_tool_call(name: str, tool_input: dict, tool_output: str) -> dict | None:
    """Extract a normalized tool call record. Returns None if tool is excluded."""
    if name in EXCLUDED_TOOLS:
        return None

    if name == "Read":
        file_path = tool_input.get("file_path", "")
        return {"tool": "Read", "file_path": redact_sensitive(file_path)}

    if name == "Bash":
        command = redact_sensitive(tool_input.get("command", ""))
        raw_tail = tool_output[-BASH_OUTPUT_LIMIT:] if tool_output else ""
        exit_code = _infer_exit_code(tool_output)
        failure_class = _classify_bash_failure(raw_tail, exit_code)
        output_tail = redact_sensitive(raw_tail)
        return {
            "tool": "Bash",
            "command": command,
            "exit_code": exit_code,
            "output_tail": output_tail,
            "failure_class": failure_class,
        }

    if name == "Grep":
        pattern = redact_sensitive(tool_input.get("pattern", ""))
        path = redact_sensitive(tool_input.get("path", ""))
        matches = [redact_sensitive(m) for m in tool_output.strip().splitlines()[:GREP_MATCH_LIMIT]] if tool_output else []
        return {"tool": "Grep", "pattern": pattern, "path": path, "matches": matches}

    if name == "Glob":
        pattern = redact_sensitive(tool_input.get("pattern", ""))
        paths = [redact_sensitive(p) for p in tool_output.strip().splitlines()[:GLOB_PATH_LIMIT]] if tool_output else []
        return {"tool": "Glob", "pattern": pattern, "paths": paths}

    if name == "apply_patch":
        # Codex apply_patch (function_call freeform body OR top-level
        # apply_patch_call structured operation). Claude Code transcripts
        # do not natively emit this, but the extractor must handle it
        # because the Codex translator emits synthetic apply_patch tool_use
        # blocks and parity requires the Claude Code path to recognize the
        # name when it appears (e.g., synthetic test fixtures or any
        # future Codex variant via shared message content).
        body_raw = tool_input.get("body")
        operation_raw = tool_input.get("operation")
        result: dict = {"tool": "apply_patch"}
        if isinstance(body_raw, str) and body_raw:
            body_clean = redact_sensitive(body_raw)
            result["body"] = body_clean[:BASH_OUTPUT_LIMIT]
        if isinstance(operation_raw, dict) and operation_raw:
            op_clean = dict(operation_raw)
            diff = op_clean.get("diff")
            if isinstance(diff, str):
                op_clean["diff"] = redact_sensitive(diff)[:BASH_OUTPUT_LIMIT]
            path = op_clean.get("path")
            if isinstance(path, str):
                op_clean["path"] = redact_sensitive(path)
            result["operation"] = op_clean
        # Drop the entry entirely if we have no body and no operation —
        # nothing useful to record.
        if "body" not in result and "operation" not in result:
            return None
        return result

    return None


@dataclass
class _Line:
    """Decoded JSONL line for the turn-bracket pipeline.

    role: "user" | "assistant" | None for non-message lines (which are dropped)
    content: str | list of blocks (Anthropic-style)
    uuid / parent_uuid: reserved for future use; not currently consumed
    """
    role: str | None
    content: Any
    uuid: str | None = None
    parent_uuid: str | None = None


def _decode_line(entry: dict) -> _Line | None:
    """Decode a Claude Code JSONL entry into a _Line, or None if it carries
    no message content (attachments, queue-operation, file-history-snapshot,
    custom-title, last-prompt, etc.)."""
    role = None
    content = None
    if "message" in entry and isinstance(entry["message"], dict):
        role = entry["message"].get("role")
        content = entry["message"].get("content")
    elif "role" in entry:
        role = entry.get("role")
        content = entry.get("content")
    if role is None or content is None:
        return None
    return _Line(
        role=role,
        content=content,
        uuid=entry.get("uuid"),
        parent_uuid=entry.get("parentUuid"),
    )


def _is_real_user_prompt(content: Any) -> bool:
    """True if user content is anything other than exclusively tool_result blocks.

    A user line whose content is a string, or whose content list contains any
    non-tool_result block (text, image, etc.), is a real user prompt and bounds
    a turn. A user line whose content list is empty or contains only
    tool_result blocks is just tool plumbing, not a turn boundary.
    """
    if not isinstance(content, list):
        return True  # string content is a real user prompt
    if not content:
        return False  # empty list: not a real prompt
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            return True
    return False


def _find_turn_start_index(lines: list[_Line]) -> int:
    """Find the index of the first line in the most-recent turn.

    Walks backward from the end looking for a user line that is a real prompt.
    Returns the index AFTER that boundary (start of the turn). If no boundary
    is found, returns 0 — the entire stream is treated as one turn (handles
    legacy single-line synthetic shape and tail-truncated transcripts).
    """
    for i in range(len(lines) - 1, -1, -1):
        line = lines[i]
        if line.role == "user" and _is_real_user_prompt(line.content):
            return i + 1
    return 0


def _extract_turn(turn_lines: list[_Line]) -> tuple[str, list[dict], bool, list[str]]:
    """Walk the turn forward and aggregate text, tool_uses, tool_results.

    Returns (assistant_text, tool_calls, has_productive_action, files_modified).

    Codex append-only invariant: tool_use blocks always appear before their
    matching tool_result blocks, so a single forward pass with a tool_uses
    table is sufficient. tool_result blocks are accepted from ANY line role
    (user lines in real Claude Code, assistant lines in legacy synthetic
    fixtures) — extraction gates on tool_use_id lookup, not on line role.

    apply_patch tool_uses without matching tool_results are surfaced anyway
    in a post-pass: their structured operation / freeform body is the
    payload, the (absent) tool_result would only carry status text.
    """
    text_parts: list[str] = []
    tool_calls: list[dict] = []
    has_productive = False
    files_modified: list[str] = []
    tool_uses: dict[str, dict] = {}
    resolved_tool_use_ids: set[str] = set()

    for line in turn_lines:
        content = line.content
        if isinstance(content, str):
            # Treat string content as text only on assistant lines; user
            # string content is the user prompt itself (not part of the
            # assistant response).
            if line.role == "assistant" and content:
                text_parts.append(content)
            continue
        if not isinstance(content, list):
            continue

        for block in content:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type", "")

            if block_type == "text":
                # Only assistant text contributes to the response text.
                if line.role == "assistant":
                    text_parts.append(block.get("text", ""))
            elif block_type == "tool_use":
                tool_name = block.get("name", "")
                tool_id = block.get("id", "")
                tool_input = block.get("input", {}) if isinstance(block.get("input"), dict) else {}
                if tool_id:
                    tool_uses[tool_id] = {"name": tool_name, "input": tool_input}
                if tool_name in PRODUCTIVE_TOOLS:
                    has_productive = True
                    fp: str | None = None
                    if tool_name in ("Edit", "Write"):
                        fp = tool_input.get("file_path", "")
                    elif tool_name == "NotebookEdit":
                        fp = tool_input.get("notebook_path", "")
                    elif tool_name == "apply_patch":
                        # Structured form (Codex apply_patch_call) carries
                        # the path; freeform form does not.
                        op = tool_input.get("operation")
                        if isinstance(op, dict):
                            p = op.get("path")
                            if isinstance(p, str):
                                fp = p
                    if fp:
                        fp = redact_sensitive(fp)
                        if fp not in files_modified:
                            files_modified.append(fp)
            elif block_type == "tool_result":
                # tool_result blocks are accepted regardless of line role
                # (real Claude Code: user line; legacy synthetic: assistant line).
                tool_use_id = block.get("tool_use_id", "")
                tool_output_raw = block.get("content", "") or block.get("text", "")
                if isinstance(tool_output_raw, list):
                    tool_output = "\n".join(
                        b.get("text", "") for b in tool_output_raw
                        if isinstance(b, dict) and b.get("type") == "text"
                    )
                else:
                    tool_output = str(tool_output_raw) if tool_output_raw else ""
                if tool_use_id in tool_uses:
                    use = tool_uses[tool_use_id]
                    extracted = _extract_tool_call(use["name"], use["input"], tool_output)
                    if extracted is not None:
                        tool_calls.append(extracted)
                    resolved_tool_use_ids.add(tool_use_id)

    # Post-pass: surface apply_patch tool_uses with no matching tool_result.
    # The structured operation / freeform body is itself the payload; the
    # missing output would only have carried status text.
    for use_id, use in tool_uses.items():
        if use["name"] != "apply_patch":
            continue
        if use_id in resolved_tool_use_ids:
            continue
        extracted = _extract_tool_call("apply_patch", use["input"], "")
        if extracted is not None:
            tool_calls.append(extracted)

    return ("\n".join(text_parts), tool_calls, has_productive, files_modified)


def read_turn(transcript_path: str) -> TurnData | None:
    """Read the most-recent turn from a Claude Code JSONL transcript.

    Three-step pipeline:
      1. Read JSONL lines (full read for <=10 MB; tail 2 MB for larger).
      2. Decode to _Line records and find the turn-start boundary.
      3. Walk turn forward, aggregate tool_use/tool_result via tool_use_id table.
    """
    if remaining_safe_time() <= 0:
        return None
    try:
        file_size = os.path.getsize(transcript_path)
    except OSError:
        return None
    if file_size == 0:
        return None

    try:
        if file_size > 10 * 1024 * 1024:
            with open(transcript_path, "rb") as f:
                f.seek(-2 * 1024 * 1024, 2)
                raw = f.read().decode("utf-8", errors="replace")
            raw_lines = raw.splitlines()
            if raw_lines:
                raw_lines = raw_lines[1:]  # drop first (likely partial) line
        else:
            with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
                raw_lines = f.read().splitlines()
    except OSError:
        return None

    lines: list[_Line] = []
    for index, raw_line in enumerate(raw_lines):
        if index % 128 == 0 and remaining_safe_time() <= 0:
            return None
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            entry = json.loads(raw_line)
        except (json.JSONDecodeError, ValueError):
            continue
        decoded = _decode_line(entry)
        if decoded is not None:
            lines.append(decoded)

    if not lines:
        return None

    start_idx = _find_turn_start_index(lines)
    turn_lines = lines[start_idx:]
    if not turn_lines:
        return None

    assistant_text, tool_calls, has_productive, files_modified = _extract_turn(turn_lines)

    if not assistant_text.strip() and not tool_calls and not has_productive:
        return None

    return TurnData(
        assistant_text=assistant_text if assistant_text.strip() else "",
        tool_calls=tool_calls,
        has_productive_action=has_productive,
        files_modified=files_modified,
    )


def build_work_trace_metadata(turn_data: TurnData) -> dict | None:
    """Build agent_work_trace_turn metadata from extracted turn data.

    Returns None if no discovery tool calls are present.
    """
    files_read: list[str] = []
    commands: list[dict] = []
    grep_patterns: list[str] = []
    patch_bodies: list[dict] = []

    for call in turn_data.tool_calls:
        tool = call.get("tool")
        if tool == "Read":
            fp = call.get("file_path", "")
            if fp and fp not in files_read:
                files_read.append(fp)
        elif tool == "Bash":
            commands.append({
                "cmd": call["command"],
                "exit_code": call["exit_code"],
                "output_tail": call["output_tail"],
                "failure_class": call["failure_class"],
            })
        elif tool == "Grep":
            pattern = call.get("pattern", "")
            if pattern and pattern not in grep_patterns:
                grep_patterns.append(pattern)
        elif tool == "apply_patch":
            entry: dict = {}
            if "body" in call:
                entry["body"] = call["body"]
            if "operation" in call:
                entry["operation"] = call["operation"]
            if entry:
                patch_bodies.append(entry)

    if (
        not files_read
        and not commands
        and not grep_patterns
        and not turn_data.files_modified
        and not patch_bodies
    ):
        return None

    result: dict = {
        "files_read": files_read,
        "commands": commands,
        "grep_patterns": grep_patterns,
        "has_productive_action": turn_data.has_productive_action,
    }
    if turn_data.files_modified:
        result["files_modified"] = turn_data.files_modified
    if patch_bodies:
        result["patch_bodies"] = patch_bodies
    return result

def _write_session_state_locked(session_id: str, state: dict[str, Any]) -> bool:
    """Atomically persist state while the caller owns the session lock."""
    temporary: Path | None = None
    phase = "temporary_write"
    try:
        temporary = SESSIONS_DIR / f".{session_id}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        phase = "atomic_replace"
        _replace_atomic_state_file(temporary, SESSIONS_DIR / f"{session_id}.json")
        return True
    except (OSError, TypeError, ValueError) as exc:
        try:
            errno = exc.errno if type(getattr(exc, "errno", None)) is int else None
            winerror = exc.winerror if type(getattr(exc, "winerror", None)) is int else None
            print(
                f"pallium hook: session_state_write_failed phase={phase} "
                f"error={type(exc).__name__} errno={errno} winerror={winerror}",
                file=sys.stderr,
            )
        except Exception:
            pass
        return False
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def relay_turn(
    runtime: str,
    session_ref: object,
    container_ref: object,
    *,
    max_chars: int = 0,
    timeout: float = 0.75,
    title: str | None = None,
    structural_work_refs: object = None,
    register_session: bool = True,
    deadline: HookDeadline | None = None,
    request: Callable[..., dict[str, Any] | list[Any] | None] | None = None,
    claude_turn_admission: str | None = None,
    frozen_move: bool = False,
    legacy_stop: bool = False,
) -> dict[str, Any] | None:
    """Serialize a turn, recover durable intent, and confirm its exact scope.

    ``frozen_move``: one move of the confirmed E/A/g to exactly this destination, with
    one exact retry under the same lock.
    A Claude session keeps its mailbox; ``container_ref`` is only where it works.
    """
    sid = _safe_session_id(session_ref if isinstance(session_ref, str) else None)
    if sid is None or not isinstance(runtime, str) or not runtime:
        return None
    if not isinstance(container_ref, str) or not container_ref or _safe_scope_value(container_ref) is None:
        return None
    lock_file = _acquire_session_lock(sid)
    if lock_file is None:
        return None
    try:
        state_path = SESSIONS_DIR / f"{sid}.json"
        state = _read_session_state(sid)
        if state_path.exists() and state is None:
            return None
        state = dict(state or {})
        for key in ("container_ref", "last_confirmed_container_ref", "last_confirmed_endpoint_id"):
            if key in state and state[key] is not None and (
                not isinstance(state[key], str) or not state[key]
            ):
                return None
        confirmed_generation = state.get("last_confirmed_scope_generation", 0)
        if type(confirmed_generation) is not int or confirmed_generation < 0:
            return None

        intent = state.get("relay_turn_intent")
        if intent is not None:
            if not isinstance(intent, dict):
                return None
            required = (
                "runtime", "source_container_ref", "destination_container_ref",
                "endpoint_id", "scope_generation",
            )
            if any(key not in intent for key in required):
                return None
            if intent["runtime"] != runtime or not isinstance(
                intent["destination_container_ref"], str
            ):
                return None
            if intent["source_container_ref"] is not None and not isinstance(
                intent["source_container_ref"], str
            ):
                return None
            if intent["endpoint_id"] is not None and not isinstance(
                intent["endpoint_id"], str
            ):
                return None
            if type(intent["scope_generation"]) is not int or intent["scope_generation"] < 0:
                return None

        def address(project: str) -> tuple[Any, dict[str, Any]]:
            """This session's addresses in a project, and the one row that exactly names it."""
            target = {"runtime": runtime, "session_ref": sid, "container_ref": project}
            options = {"timeout": timeout} if deadline is None else {"timeout": timeout, "deadline": deadline}
            rows = (request or relay_request)("GET", "/relay/sessions", target, **options)
            row = rows[0] if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict) else {}
            return rows, row if {key: row.get(key) for key in target} == target else {}

        working_in = container_ref
        container_ref = _mailbox(state, container_ref)
        if not container_ref:
            return None
        if register_session is True and container_ref != working_in and not state.get("last_confirmed_endpoint_id"):
            # Only the project is known, not the address. Name the exact one, so that a closed address
            # is refused and not reopened from another project. With none there, this turn creates it.
            rows, row = address(container_ref)
            if rows != []:
                endpoint_id, generation = row.get("endpoint_id"), row.get("scope_generation")
                if not (isinstance(endpoint_id, str) and endpoint_id and type(generation) is int and generation >= 0):
                    return None
                intent = None
                state["last_confirmed_container_ref"] = container_ref
                state["last_confirmed_endpoint_id"] = endpoint_id
                state["last_confirmed_scope_generation"] = generation
        impossible_move = exact_move = False
        if isinstance(intent, dict) and intent["destination_container_ref"] != container_ref:
            # The legacy Stop pickup has a claim budget. Only the metadata-only
            # Stop path may settle a refused move.
            if legacy_stop:
                return None
            destination = intent["destination_container_ref"]
            if not _is_project_ref(destination):
                return None
            source_scope = (intent["source_container_ref"], intent["endpoint_id"], intent["scope_generation"])
            exact_id = re.compile(r"relay-session-[0-9a-f]{32}")
            if (
                register_session is True and container_ref == source_scope[0]
                and source_scope == (
                    state.get("last_confirmed_container_ref"), state.get("last_confirmed_endpoint_id"),
                    state.get("last_confirmed_scope_generation"),
                )
                and isinstance(intent["endpoint_id"], str) and exact_id.fullmatch(intent["endpoint_id"])
            ):
                # Back home. One project holds one address per session, so a different one in the
                # destination now rules this move out. Only the exact turn below confirms home, and
                # the saved move goes with the state write after it.
                rows, row = address(destination)
                occupant = row.get("endpoint_id")
                exact_move = rows == [] or occupant == intent["endpoint_id"]
                impossible_move = (
                    not exact_move and isinstance(occupant, str) and exact_id.fullmatch(occupant) is not None
                )
            if not impossible_move:
                if frozen_move and not exact_move:
                    return None  # Unclear: Stop leaves the saved move to the next natural turn.
                container_ref = destination  # Finish the saved move. The mailbox stays there from now on.

        turn_intent = intent if intent is not None and not impossible_move else {
            "runtime": runtime,
            "source_container_ref": state.get("last_confirmed_container_ref"),
            "destination_container_ref": container_ref,
            "endpoint_id": state.get("last_confirmed_endpoint_id"),
            "scope_generation": state.get("last_confirmed_scope_generation", confirmed_generation),
        }
        destination = turn_intent["destination_container_ref"]
        if not isinstance(destination, str) or _safe_scope_value(destination) is None:
            return None
        if not impossible_move and state.get("relay_turn_intent") != turn_intent:
            state["relay_turn_intent"] = dict(turn_intent)
            if not _write_session_state_locked(sid, state):
                return None
        payload: dict[str, Any] = {
            "runtime": runtime,
            "session_ref": sid,
            "container_ref": destination,
            "max_chars": max_chars,
        }
        if title is not None:
            payload["title"] = title
        if structural_work_refs is not None:
            payload["structural_work_refs"] = structural_work_refs
        if register_session is not True:
            payload["register_session"] = register_session
        if claude_turn_admission is not None:
            payload["claude_turn_admission"] = claude_turn_admission
        source = turn_intent.get("source_container_ref")
        endpoint = turn_intent.get("endpoint_id")
        generation = turn_intent.get("scope_generation")
        if register_session is True and (
            source is not None or endpoint is not None or generation != 0
        ):
            if not (
                isinstance(source, str)
                and isinstance(endpoint, str)
                and type(generation) is int
            ):
                return None
            payload.update(
                previous_container_ref=source,
                previous_endpoint_id=endpoint,
                previous_scope_generation=generation,
            )
        request_options = {"timeout": timeout}
        if deadline is not None:
            request_options["deadline"] = deadline
        response = (request or relay_request)(
            "POST", "/relay/turn", payload, **request_options
        )
        if frozen_move and not isinstance(response, dict):
            # One exact retry of the same frozen payload under the same lock.
            response = (request or relay_request)(
                "POST", "/relay/turn", payload, **request_options
            )
        if not isinstance(response, dict):
            return None
        invalid_response = {"error": "invalid relay turn response"}
        session = response.get("session")
        if not isinstance(session, dict):
            return invalid_response
        if impossible_move:
            if "error" in response or session.get("runtime") != runtime or session.get("session_ref") != sid:
                return invalid_response
            deliveries = response.get("deliveries")
            remaining = response.get("remaining_count")
            if (
                type(remaining) is not int or remaining < 0 or response.get("has_more") is not (remaining > 0)
                or not isinstance(deliveries, list)
                or any(not isinstance(d, dict) or d.get("recipient_endpoint_id") != endpoint for d in deliveries)
            ):
                return invalid_response
            _, rendered = format_relay(deliveries, budget_chars=max_chars)
            if len({d["delivery_id"] for d in rendered}) != len(deliveries):
                return invalid_response
            # An old listener would send Stop on to its claiming fallback.
            binding = response.get("claude_wake_binding")
            if frozen_move and (type(binding) is not int or binding != 1 or deliveries):
                return invalid_response
        endpoint_id = session.get("endpoint_id")
        confirmed_container = session.get("container_ref")
        generation_value = session.get("scope_generation")
        if not (
            isinstance(endpoint_id, str)
            and endpoint_id
            and isinstance(confirmed_container, str)
            and confirmed_container == destination
            and type(generation_value) is int
            and generation_value >= 0
        ):
            return invalid_response
        if endpoint is not None and endpoint_id != endpoint:
            return invalid_response
        if source is not None and generation_value != (
            generation if destination == source else generation + 1
        ):
            return invalid_response

        if isinstance(source, str) and source != confirmed_container:
            pending = state.get("pending_relay_closes")
            state["pending_relay_closes"] = [
                ref for ref in dict.fromkeys([
                    *(pending if isinstance(pending, list) else []), source,
                ]) if ref != confirmed_container
            ]
            for key in ("identity_cwd", "repo_config_fingerprint", "identity_container_ref", "actor_ref", "provisional_identity_context"):
                state.pop(key, None)
            close_generation = state.get("container_generation", 0)
            state["container_generation"] = (
                close_generation + 1 if isinstance(close_generation, int) else 1
            )
        state["last_confirmed_container_ref"] = confirmed_container
        state["last_confirmed_endpoint_id"] = endpoint_id
        state["last_confirmed_scope_generation"] = generation_value
        # The confirming listener advertises whether idle may carry this exact binding.
        state["last_confirmed_wake_binding"] = response.get("claude_wake_binding") == 1
        state["container_ref"] = confirmed_container
        state.pop("relay_turn_intent", None)
        if not _write_session_state_locked(sid, state):
            return None
        return response
    finally:
        _release_session_lock(lock_file)
