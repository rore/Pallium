from __future__ import annotations

import argparse
import hmac
import http.client
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO

from app._startup_proof import CHALLENGE_HEADER, PROOF_HEADER, startup_proof
from app.config import AppConfig
from app.runtime_logging import emit_runtime_log
from app.signal_context import graceful_stop
from app.snapshot import resolve_live_db_paths, restore_snapshot, create_snapshot, prune_old_snapshots

# On Windows + Python 3.13, onnxruntime has a non-deterministic heap corruption
# bug during model initialization.  CREATE_NEW_PROCESS_GROUP isolates children.
# On POSIX, start_new_session puts each child in its own process group so we
# can kill the whole tree via killpg without taking the supervisor down.
_POPEN_KWARGS: dict[str, object] = {}
if sys.platform == "win32":
    _POPEN_KWARGS = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | 0x08000000}
else:
    _POPEN_KWARGS = {"start_new_session": True}

# When the supervisor runs under pythonw.exe (no parent console — e.g. the
# Windows Scheduled Task launcher), every child console process spawns its own
# visible window. CREATE_NO_WINDOW (0x08000000) suppresses that. The long-lived
# children already inherit it via _POPEN_KWARGS; the transient `taskkill` reaper
# calls did not, so each reap flashed a taskkill.exe console. Apply it there too.
_NO_WINDOW_KWARGS: dict[str, object] = (
    {"creationflags": 0x08000000} if sys.platform == "win32" else {}
)


def _default_popen(cmd: list[str], **kwargs) -> subprocess.Popen:
    return subprocess.Popen(cmd, **{**kwargs, **_POPEN_KWARGS})


# taskkill exit codes considered "successful kill or already gone":
# 0   = killed
# 128 = process not found (already exited — Windows error 128 surfaces here for /PID targets)
# Code 1 is NOT included: it means "could not be terminated" (permission denied or
# generic failure for /PID targets) and treating it as success would silently mask
# a real failure on low-privilege Scheduled Task accounts.
_TASKKILL_SUCCESS_CODES = frozenset({0, 128})


def _kill_tree(
    process: subprocess.Popen,
    *,
    force: bool = False,
    wait_timeout: float = 5.0,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    killpg: Callable[[int, int], None] | None = None,
    log: Callable[[str, str], None] | None = None,
) -> None:
    """Kill ``process`` and all of its descendants, then reap.

    Cross-platform process-tree kill that closes the gap left by
    ``Popen.terminate()``/``.kill()`` on Windows: those use
    ``TerminateProcess`` which is non-recursive, so when the spawned binary is
    a launcher trampoline (e.g. uv's venv ``python.exe`` redirector) the real
    interpreter survives and keeps holding sockets/files.

    - Windows: ``taskkill /T [/F] /PID``. ``/T`` walks the parent-child tree
      recorded by Windows.
    - POSIX:   ``killpg`` on the child's process group. Requires that the
      child was spawned with ``start_new_session=True`` (handled by
      ``_default_popen``).

    Pass ``wait_timeout=0`` to skip the post-kill ``process.wait`` (used by the
    finally block to fan out signals before waiting in parallel). Tolerates
    "already dead" states without raising.
    """
    if process is None:
        return
    pid = process.pid

    if sys.platform == "win32":
        cmd = ["taskkill", "/T", "/PID", str(pid)]
        if force:
            cmd.insert(1, "/F")
        try:
            run_timeout = wait_timeout if wait_timeout > 0 else 5.0
            result = runner(
                cmd,
                capture_output=True,
                timeout=run_timeout,
                check=False,
                **_NO_WINDOW_KWARGS,
            )
            if result.returncode not in _TASKKILL_SUCCESS_CODES:
                if log is not None:
                    log(
                        "supervisor",
                        f"taskkill returned unexpected code {result.returncode} "
                        f"for pid={pid}: {result.stderr.decode(errors='replace').strip()}",
                    )
        except subprocess.TimeoutExpired:
            if log is not None:
                log("supervisor", f"taskkill timed out for pid={pid}")
        except (OSError, FileNotFoundError) as exc:
            # taskkill missing or unspawnable — fall back to direct kill
            if log is not None:
                log("supervisor", f"taskkill unavailable ({exc}); falling back to process.kill")
            try:
                process.kill()
            except OSError:
                pass
    else:
        sig = signal.SIGKILL if force else signal.SIGTERM
        _killpg = killpg if killpg is not None else os.killpg
        try:
            pgid = os.getpgid(pid)
            _killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            # Process already gone or different session — fall back to direct kill
            try:
                if force:
                    process.kill()
                else:
                    process.terminate()
            except OSError:
                pass
        except OSError as exc:
            if log is not None:
                log("supervisor", f"killpg failed for pid={pid}: {exc}")
            try:
                if force:
                    process.kill()
                else:
                    process.terminate()
            except OSError:
                pass

    if wait_timeout > 0:
        try:
            process.wait(timeout=wait_timeout)
        except subprocess.TimeoutExpired:
            if log is not None:
                log("supervisor", f"process pid={pid} did not exit within {wait_timeout}s after kill")
        except OSError:
            pass

# Supervisor restart policy: if a child crashes more than this many times
# within the window, the supervisor gives up and shuts everything down.
_MAX_RAPID_RESTARTS = 3
_RAPID_RESTART_WINDOW_SECONDS = 60.0

# Health probe: periodically TCP-connect to the API to detect the WinError 64
# stuck-socket case (process alive but accept loop dead). The asyncio accept
# patch in app/asyncio_windows_accept.py is the primary defense; the probe is
# a backstop. 10s x 2 = 20s detection window keeps recovery latency bounded
# without flooding the API with probe traffic.
_API_HEALTH_PROBE_INTERVAL = 10.0   # seconds between probes
_API_HEALTH_PROBE_FAIL_THRESHOLD = 2  # consecutive failures before kill
# Windows accepts connections for a frozen process, so an open port proves nothing about it.
# A restart itself takes 30-150 s, so an API that is only slow must never be killed: after a minute
# without an answer the requests get more time, and only the full silence restarts it.
# While such a request waits, other children are not restarted and a stop is handled after it.
_API_ANSWER_TIMEOUT = 5.0
_API_SUSPECT_AFTER = 60.0
_API_CONFIRM_TIMEOUT = 30.0
_API_SILENCE_LIMIT = 90.0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run Pallium API with supervised background processors")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--processors", "--workers", dest="processors", type=int, default=1)
    parser.add_argument("--cleaners", type=int, default=1)
    parser.add_argument("--relay-expiry-cleaner", action="store_true")
    parser.add_argument("--reload", action="store_true")
    return parser


def build_server_command(host: str, port: int) -> list[str]:
    return [sys.executable, "-m", "app.run", "serve", "--host", host, "--port", str(port)]


def build_processor_command(index: int) -> list[str]:
    return [sys.executable, "-m", "app.processor", "--processor-id", f"supervisor-processor-{index}"]


def build_cleaner_command(index: int) -> list[str]:
    return [sys.executable, "-m", "app.cleaner", "--cleaner-id", f"supervisor-cleaner-{index}"]


def build_snapshot_command(interval_seconds: int) -> list[str]:
    return [sys.executable, "-m", "app.snapshot", "--interval-seconds", str(interval_seconds)]


_API_START_TIMEOUT_SECONDS = 240.0  # cold Windows boots measured 115-200 s; each kill restarts all startup work
_API_HEALTH_BODY_MAX_BYTES = 64 * 1024


def _probe_initialized_health(
    host: str, port: int, timeout: float, *, expected_nonce: str | None = None, fail_fast: bool = False,
    any_answer: bool = False,
) -> bool | None:
    """Check the responding launch before interpreting its managed health.

    ``any_answer`` only asks whether the process answers in time, whatever it says about itself.
    """
    if timeout <= 0:
        return False
    deadline = time.monotonic() + timeout
    connection = http.client.HTTPConnection(host, port, timeout=timeout)
    watchdog: threading.Timer | None = None
    try:
        expected_proof = None
        if expected_nonce is None:
            connection.request("GET", "/health")
        else:
            challenge = secrets.token_hex(16)
            expected_proof = startup_proof(expected_nonce, challenge)
            connection.request("GET", "/health", headers={CHALLENGE_HEADER: challenge})
        remaining = deadline - time.monotonic()
        probe_socket = connection.sock
        if remaining <= 0 or probe_socket is None:
            return False
        probe_socket.settimeout(remaining)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False

        def abort_at_deadline() -> None:
            # Per-read socket timeouts reset; close trickled responses at the absolute deadline.
            try:
                probe_socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            probe_socket.close()

        timer = threading.Timer(remaining, abort_at_deadline)
        timer.daemon = True
        timer.start()
        watchdog = timer
        response = connection.getresponse()
        if any_answer:
            return time.monotonic() < deadline
        if expected_nonce is not None:
            proofs = response.headers.get_all(PROOF_HEADER, [])
            if (expected_proof is None or len(proofs) != 1 or not proofs[0].isascii()
                    or not hmac.compare_digest(proofs[0], expected_proof)):
                return False
        body = response.read(_API_HEALTH_BODY_MAX_BYTES + 1)
        if len(body) > _API_HEALTH_BODY_MAX_BYTES:
            return False
        health = json.loads(body.decode("utf-8"))
        if not isinstance(health, dict):
            return False
        status = health.get("status")
        initialized = health.get("initialized")
        if not isinstance(status, str):
            return False
        if (
            fail_fast and response.status == 503 and status == "failed"
            and initialized is False and health.get("ready") is False
            and health.get("initialization_error") == "service_initialization_failed"
            and time.monotonic() < deadline
        ):
            return None
        if initialized is True:
            valid = (response.status == 503 and status == "initializing") or (
                response.status == 200 and status in {"ok", "degraded"}
            )
        else:
            # Older servers have no initialized field; accept only explicit healthy HTTP 200.
            valid = (
                "initialized" not in health
                and response.status == 200
                and status in {"ok", "degraded"}
            )
        return valid and time.monotonic() < deadline
    except (http.client.HTTPException, OSError, RuntimeError, UnicodeDecodeError, ValueError):
        return False
    finally:
        if watchdog is not None:
            watchdog.cancel()
            watchdog.join()
        connection.close()


def _wait_for_api(
    host: str,
    port: int,
    *,
    timeout: float = _API_START_TIMEOUT_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
    process: subprocess.Popen | None = None,
    expected_nonce: str | None = None,
    stop: object | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Wait for initialized health, requiring same-response proof for managed launches."""
    import socket as _socket

    deadline = clock() + timeout
    while clock() < deadline:
        if stop is not None and getattr(stop, "requested", False):
            return False
        if process is not None and process.poll() is not None:
            return False
        try:
            with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as s:
                s.settimeout(1)
                s.connect((host, port))
        except (OSError, ConnectionRefusedError):
            sleep_fn(0.5)
            continue

        fail_fast = expected_nonce is not None and process is not None and process.poll() is None
        remaining = deadline - clock()
        health = (
            _probe_initialized_health(host, port, min(1.0, remaining),
                                      expected_nonce=expected_nonce, fail_fast=fail_fast)
            if remaining > 0 else False
        )
        if health or (health is None and fail_fast):
            # HTTP can block; recheck every fence before accepting success or terminal failure.
            if clock() < deadline and not (stop is not None and getattr(stop, "requested", False)):
                if process is None or process.poll() is None:
                    return health is True
        remaining = deadline - clock()
        if remaining <= 0:
            return False
        sleep_fn(min(0.5, remaining))
    return False


_API_START_MAX_ATTEMPTS = 5
_API_START_BACKOFF_SECONDS = 2.0


def _generate_launch_token() -> str:
    return secrets.token_urlsafe(16)


def _tcp_probe(host: str, port: int) -> bool:
    """Return True if a TCP connection to host:port succeeds, False otherwise."""
    import socket as _socket
    try:
        with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as s:
            s.settimeout(2)
            s.connect((host, port))
            return True
    except OSError:
        return False


def _api_answers(host: str, port: int, timeout: float) -> bool:
    return _probe_initialized_health(host, port, timeout, any_answer=True) is True


def _start_api_with_retry(
    cmd: list[str],
    host: str,
    port: int,
    *,
    popen_factory: Callable[..., subprocess.Popen] = _default_popen,
    sleep_fn: Callable[[float], None] = time.sleep,
    wait_for_api_fn: Callable[..., bool] = _wait_for_api,  # pass lambda *_, **__: True in tests
    stop: object | None = None,
    token_fn: Callable[[], str] = _generate_launch_token,
    relay_expiry_database_url: str | None = None,
) -> subprocess.Popen | None:
    """Start the API server, retrying on startup crashes.

    Each spawn mints a fresh launch token via ``token_fn`` and exports it as
    ``PALLIUM_API_LAUNCH_TOKEN`` to the child environment. ``wait_for_api_fn``
    receives ``expected_nonce`` so it can verify the responding launch.
    """
    proc = None
    retry_killed = False
    for attempt in range(1, _API_START_MAX_ATTEMPTS + 1):
        if stop is not None and getattr(stop, "requested", False):
            return None
        started = time.monotonic()
        if proc is None or proc.poll() is not None:
            nonce = token_fn()
            env = {**os.environ, "PALLIUM_API_LAUNCH_TOKEN": nonce}
            env.pop("PALLIUM_API_RELAY_EXPIRY_DATABASE_URL", None)
            if relay_expiry_database_url is not None:
                env["PALLIUM_API_RELAY_EXPIRY_DATABASE_URL"] = relay_expiry_database_url
            proc = popen_factory(cmd, cwd=os.getcwd(), env=env)
            retry_killed = False
            emit_runtime_log("supervisor", f"started api pid={proc.pid} host={host} port={port} attempt={attempt} budget_seconds={_API_START_TIMEOUT_SECONDS:.0f}")
        if wait_for_api_fn(
            host, port, timeout=_API_START_TIMEOUT_SECONDS, process=proc,
            expected_nonce=nonce, stop=stop,
        ):
            emit_runtime_log("supervisor", f"api startup outcome=ready pid={proc.pid} attempt={attempt} elapsed_seconds={time.monotonic() - started:.3f}")
            return proc
        emit_runtime_log("supervisor", f"api startup outcome=unverified pid={proc.pid} attempt={attempt} elapsed_seconds={time.monotonic() - started:.3f}", stderr=True)
        # An unverified child gets one retry kill. If it survives, keep
        # checking its original launch in the remaining readiness windows.
        if proc.poll() is not None:
            emit_runtime_log(
                "supervisor",
                f"api startup failed attempt={attempt}/{_API_START_MAX_ATTEMPTS} code={proc.returncode}",
                stderr=True,
            )
        elif not retry_killed:
            retry_killed = True
            emit_runtime_log(
                "supervisor",
                f"api probe failed (process alive but unverified), killing pid={proc.pid} for retry attempt={attempt}/{_API_START_MAX_ATTEMPTS}",
                stderr=True,
            )
            try:
                _kill_tree(proc, force=True, log=emit_runtime_log)
            except Exception:
                pass
        if stop is not None and getattr(stop, "requested", False):
            return None
        if attempt < _API_START_MAX_ATTEMPTS:
            sleep_fn(_API_START_BACKOFF_SECONDS * attempt)
    return None


def run_supervisor(
    args: list[str] | None = None,
    *,
    popen_factory: Callable[..., subprocess.Popen] = _default_popen,
    sleep_fn: Callable[[float], None] = time.sleep,
    wait_for_api_fn: Callable[..., bool] = _wait_for_api,
    should_stop: Callable[[], bool] | None = None,
    clock: Callable[[], float] = time.monotonic,
    log_file: Path | None = None,
    log_stream: IO[str] | None = None,
    kill_fn: Callable[..., None] = _kill_tree,
) -> int:
    parsed = build_parser().parse_args(args)
    if parsed.reload:
        emit_runtime_log("supervisor", "supervisor mode does not support --reload in v1", stderr=True)
        return 2
    if parsed.processors < 0:
        raise ValueError("--processors must be >= 0")
    if parsed.cleaners < 0:
        raise ValueError("--cleaners must be >= 0")

    # Load config for snapshot features (non-fatal — snapshot is optional)
    try:
        config = AppConfig.from_env()
        snapshot_config = config.snapshot
    except Exception as exc:
        if parsed.relay_expiry_cleaner:
            emit_runtime_log("supervisor", "managed Relay expiry configuration failed", stderr=True)
            return 1
        emit_runtime_log("supervisor", f"config load failed, snapshots disabled: {exc}", stderr=True)
        from app.config import SnapshotConfig
        config = None
        snapshot_config = SnapshotConfig()

    relay_expiry_database_url = None
    if parsed.relay_expiry_cleaner:
        try:
            from storage.sqlite import SQLiteStorageProvider
            if config.storage_backend != "sqlite":
                raise ValueError("Managed Relay expiry requires SQLite")
            relay_url = config.resolved_relay_sqlite_url
            if relay_url != "sqlite:///:memory:":
                relay_path = SQLiteStorageProvider._sqlite_path(relay_url)
                if relay_path is None:
                    raise ValueError("Managed Relay expiry requires a file-backed database")
                relay_expiry_database_url = f"sqlite:///{relay_path.resolve().as_posix()}"
        except Exception as exc:
            emit_runtime_log("supervisor", f"managed Relay expiry validation failed error_type={type(exc).__name__}", stderr=True)
            return 1

    # Restore snapshot before spawning any children.
    if snapshot_config.enabled and snapshot_config.snapshot_path:
        snapshot_dir = Path(snapshot_config.snapshot_path)
        if snapshot_dir.is_dir():
            try:
                live_db_path = resolve_live_db_paths(config)
                restored = restore_snapshot(snapshot_dir, live_db_path)
                if restored:
                    emit_runtime_log("supervisor", f"restored snapshot to {live_db_path}")
                else:
                    emit_runtime_log("supervisor", "snapshot restore skipped (live DB exists or no snapshots)")
            except Exception as exc:
                emit_runtime_log("supervisor", f"snapshot restore failed: {exc}", stderr=True)
                return 1

    # Validate the restored Relay file before spawning any children.
    if relay_expiry_database_url is not None:
        try:
            validation = SQLiteStorageProvider.open_relay_maintenance(relay_expiry_database_url)
            validation.close()
        except Exception as exc:
            emit_runtime_log("supervisor", f"managed Relay expiry validation failed error_type={type(exc).__name__}", stderr=True)
            return 1

    # Each managed slot: (command, label, process, restart_times)
    slots: list[_ManagedSlot] = []
    pending_api: subprocess.Popen | None = None
    exit_code = 0
    _log_fh: IO[str] | None = None
    _owns_log_fh = False

    if log_stream is not None:
        # Shared stream from configure_file_logging — children inherit the
        # SAME kernel File Object as the root logger's handler. This keeps
        # the file position coherent across writers (supervisor logs +
        # child stdout/stderr). Do not close it; the caller owns the
        # lifecycle (process exit will release it).
        _log_fh = log_stream
    elif log_file is not None:
        try:
            _log_fh = open(log_file, "a", encoding="utf-8")  # noqa: SIM115
            _owns_log_fh = True
        except OSError:
            pass

    def _popen_with_log(cmd: list[str], **kwargs) -> subprocess.Popen:
        if _log_fh is not None:
            kwargs.setdefault("stdout", _log_fh)
            kwargs.setdefault("stderr", _log_fh)
        return popen_factory(cmd, **kwargs)

    def _spawn_api(cmd: list[str], **kwargs) -> subprocess.Popen:
        nonlocal pending_api
        pending_api = _popen_with_log(cmd, **kwargs)
        return pending_api

    with graceful_stop(install=True) as stop:
        def run() -> int:
            nonlocal pending_api
            exit_code = 0
            if relay_expiry_database_url is not None:
                if stop.requested:
                    return 0
                expiry_command = [sys.executable, "-m", "app.relay_expiry_cleaner",
                                  "--database-url", relay_expiry_database_url]
                try:
                    expiry_process = _popen_with_log(expiry_command, cwd=os.getcwd())
                except OSError as exc:
                    emit_runtime_log("supervisor", f"Relay expiry launch failed error_type={type(exc).__name__}", stderr=True)
                    return 1
                slots.append(_ManagedSlot(command=expiry_command, label="relay-expiry-cleaner",
                                          process=expiry_process, restartable=True, restart_times=[]))
                if expiry_process.poll() is not None:
                    emit_runtime_log("supervisor", "Relay expiry cleaner exited before API launch", stderr=True)
                    return 1
                emit_runtime_log("supervisor", f"started Relay expiry cleaner pid={expiry_process.pid}")
            # Start API with retry — onnxruntime on Windows/Python 3.13 has a
            # non-deterministic heap corruption bug during model initialization.
            # Once past startup the process is stable, so we retry until healthy.
            server_cmd = build_server_command(parsed.host, parsed.port)
            server = _start_api_with_retry(
                server_cmd, parsed.host, parsed.port,
                popen_factory=_spawn_api,
                sleep_fn=sleep_fn,
                wait_for_api_fn=wait_for_api_fn,
                stop=stop,
                **({"relay_expiry_database_url": relay_expiry_database_url} if relay_expiry_database_url is not None else {}),
            )
            if server is None:
                if stop.requested:
                    return 0
                emit_runtime_log("supervisor", "api failed to start after retries, giving up", stderr=True)
                return 1
            slots.append(_ManagedSlot(
                command=server_cmd,
                label="api",
                process=server,
                restartable=True,
                use_retry_start=True,
                restart_times=[],
            ))
            pending_api = None

            for index in range(1, parsed.processors + 1):
                if stop.requested:
                    break
                cmd = build_processor_command(index)
                proc = _popen_with_log(cmd, cwd=os.getcwd())
                slots.append(_ManagedSlot(
                    command=cmd,
                    label=f"processor supervisor-processor-{index}",
                    process=proc,
                    restartable=True,
                    restart_times=[],
                ))
                emit_runtime_log("supervisor", f"started processor pid={proc.pid} processor_id=supervisor-processor-{index}")
            for index in range(1, parsed.cleaners + 1):
                if stop.requested:
                    break
                cmd = build_cleaner_command(index)
                proc = _popen_with_log(cmd, cwd=os.getcwd())
                slots.append(_ManagedSlot(
                    command=cmd,
                    label=f"cleaner supervisor-cleaner-{index}",
                    process=proc,
                    restartable=True,
                    restart_times=[],
                ))
                emit_runtime_log("supervisor", f"started cleaner pid={proc.pid} cleaner_id=supervisor-cleaner-{index}")

            if not stop.requested and snapshot_config.enabled and snapshot_config.snapshot_path:
                cmd = build_snapshot_command(snapshot_config.interval_seconds)
                proc = _popen_with_log(cmd, cwd=os.getcwd())
                slots.append(_ManagedSlot(
                    command=cmd,
                    label="snapshot",
                    process=proc,
                    restartable=True,
                    restart_times=[],
                ))
                emit_runtime_log("supervisor", f"started snapshot pid={proc.pid}")

            _last_probe = clock()
            _probe_failures = 0
            _last_answer = _last_probe

            while True:
                if should_stop is not None and should_stop():
                    stop.requested = True
                if stop.requested:
                    break
                for slot in slots:
                    return_code = slot.process.poll()
                    if stop.requested:
                        break
                    if return_code is None:
                        continue
                    emit_runtime_log(
                        "supervisor",
                        f"process exited pid={slot.process.pid} label={slot.label} code={return_code}",
                        stderr=return_code != 0,
                    )
                    if not slot.restartable:
                        # non-restartable slot exit is always fatal
                        exit_code = return_code or 1
                        stop.requested = True
                        break
                    # Check restart budget
                    now = clock()
                    slot.restart_times = [
                        t for t in slot.restart_times
                        if now - t < _RAPID_RESTART_WINDOW_SECONDS
                    ]
                    if len(slot.restart_times) >= _MAX_RAPID_RESTARTS:
                        emit_runtime_log(
                            "supervisor",
                            f"child {slot.label} crashed {_MAX_RAPID_RESTARTS} times "
                            f"within {_RAPID_RESTART_WINDOW_SECONDS}s, shutting down",
                            stderr=True,
                        )
                        exit_code = return_code or 1
                        stop.requested = True
                        break
                    # Restart the child
                    slot.restart_times.append(now)
                    if slot.use_retry_start:
                        new_proc = _start_api_with_retry(
                            slot.command, parsed.host, parsed.port,
                            popen_factory=_spawn_api,
                            sleep_fn=sleep_fn,
                            wait_for_api_fn=wait_for_api_fn,
                            stop=stop,
                            **({"relay_expiry_database_url": relay_expiry_database_url} if relay_expiry_database_url is not None else {}),
                        )
                        if new_proc is None:
                            if not stop.requested:
                                exit_code = 1
                                stop.requested = True
                            break
                    else:
                        new_proc = _popen_with_log(slot.command, cwd=os.getcwd())
                    emit_runtime_log(
                        "supervisor",
                        f"restarted {slot.label} old_pid={slot.process.pid} new_pid={new_proc.pid}",
                    )
                    slot.process = new_proc
                    if slot.use_retry_start:
                        pending_api = None
                        _probe_failures = 0
                        _last_probe = clock()  # give new API a full probe interval before first check
                        _last_answer = _last_probe
                    if stop.requested:
                        break
                if stop.requested:
                    break
                # Periodic health probe. No connection: the WinError 64 stuck-socket case, where the
                # API process is alive but the accept loop is dead (Python 3.13 asyncio IOCP does not
                # exit the process on this error). A connection but no answer: the process is frozen.
                api_slot = next((s for s in slots if s.label == "api"), None)
                if api_slot is not None and api_slot.process.poll() is None:
                    now_probe = clock()
                    if now_probe - _last_probe >= _API_HEALTH_PROBE_INTERVAL:
                        _last_probe = now_probe
                        frozen = False
                        if _tcp_probe(parsed.host, parsed.port):
                            _probe_failures = 0
                            suspect = now_probe - _last_answer >= _API_SUSPECT_AFTER
                            if _api_answers(parsed.host, parsed.port, _API_CONFIRM_TIMEOUT if suspect else _API_ANSWER_TIMEOUT):
                                _last_answer = clock()
                            else:
                                silent = clock() - _last_answer
                                frozen = silent >= _API_SILENCE_LIMIT  # A request can also fail at once.
                                emit_runtime_log(
                                    "supervisor",
                                    f"api accepts connections but has not answered for {silent:.0f}s",
                                    stderr=frozen,
                                )
                        else:
                            _probe_failures += 1
                            emit_runtime_log(
                                "supervisor",
                                f"api health probe failed ({_probe_failures}/{_API_HEALTH_PROBE_FAIL_THRESHOLD})",
                                stderr=_probe_failures >= _API_HEALTH_PROBE_FAIL_THRESHOLD,
                            )
                        if stop.requested or api_slot.process.poll() is not None:
                            continue  # Changed while the probe waited: a normal stop or exit, not a kill.
                        if frozen or _probe_failures >= _API_HEALTH_PROBE_FAIL_THRESHOLD:
                            emit_runtime_log("supervisor", "killing api for restart (unresponsive)", stderr=True)
                            kill_fn(api_slot.process, force=True, log=emit_runtime_log)
                            _probe_failures = 0
                            _last_probe = clock()  # replacement gets full probe interval before first check
                            _last_answer = _last_probe
                sleep_fn(0.1)
            return exit_code

        try:
            exit_code = run()
        finally:
            all_processes = [slot.process for slot in slots]
            api_process = pending_api
            if api_process is None:
                api_process = next((slot.process for slot in slots if slot.use_retry_start), None)
            elif not any(process is api_process for process in all_processes):
                all_processes.append(api_process)
            other_cleanup_error = None

            def cleanup_log(component, message, **kwargs):
                try:
                    emit_runtime_log(component, message, **kwargs)
                except Exception:
                    pass

            def running(process) -> bool | None:
                nonlocal other_cleanup_error
                try:
                    return process.poll() is None
                except Exception as exc:
                    if process is not api_process:
                        other_cleanup_error = other_cleanup_error or exc
                    cleanup_log("supervisor", f"shutdown poll failed pid={process.pid} error_type={type(exc).__name__}", stderr=True)
                    return None

            def cleanup_kill(process, **kwargs):
                nonlocal other_cleanup_error
                try:
                    kill_fn(process, log=cleanup_log, **kwargs)
                except Exception as exc:
                    if process is not api_process:
                        other_cleanup_error = other_cleanup_error or exc
                    cleanup_log("supervisor", f"shutdown kill failed pid={process.pid} error_type={type(exc).__name__}", stderr=True)

            # Three-pass shutdown to bound total wall time:
            #   1. Fan out SIGTERM/taskkill /T to every live child without waiting.
            #   2. Wait up to 5s per child for graceful exit (sequential, but
            #      most exit immediately so this is dominated by the slowest).
            #   3. Escalate to SIGKILL/taskkill /F /T on survivors and reap.
            # Without pass 1's wait_timeout=0, _kill_tree would block its own
            # internal wait *and* the outer process.wait, doubling the budget.
            for process in reversed(all_processes):
                if running(process) is True:
                    cleanup_kill(process, force=False, wait_timeout=0)
            for process in reversed(all_processes):
                if running(process) is not False:
                    try:
                        process.wait(timeout=5)
                    except Exception as exc:
                        if process is not api_process and not isinstance(exc, subprocess.TimeoutExpired):
                            other_cleanup_error = other_cleanup_error or exc
                            continue
                        live_state = running(process) if process is api_process else True
                        if live_state is False:
                            continue
                        cleanup_log(
                            "supervisor",
                            f"forcing process shutdown pid={process.pid} after wait failure error_type={type(exc).__name__}",
                            stderr=True,
                        )
                        if live_state is True:
                            cleanup_kill(process, force=True)
                        else:
                            # Without a confirmed live PID, use the exact handle
                            # rather than a PID-based tree operation.
                            try:
                                process.kill()
                                process.wait(timeout=5)
                            except Exception as kill_error:
                                cleanup_log("supervisor", f"api handle shutdown failed pid={process.pid} error_type={type(kill_error).__name__}", stderr=True)

            if api_process is not None and running(api_process) is not False:
                cleanup_log("supervisor", f"api cleanup failed pid={api_process.pid}: exit unconfirmed; skipping shutdown snapshot", stderr=True)
                exit_code = exit_code or 1
            elif other_cleanup_error is None and snapshot_config.enabled and snapshot_config.snapshot_path:
                try:
                    snapshot_dir = Path(snapshot_config.snapshot_path)
                    live_db_path = resolve_live_db_paths(config)
                    path = create_snapshot(
                        live_db_path, snapshot_dir,
                        pages_per_step=-1, sleep_between=0,
                    )
                    if path is not None:
                        cleanup_log("supervisor", f"shutdown snapshot: {path.name}")
                        prune_old_snapshots(snapshot_dir, keep=snapshot_config.max_snapshots)
                except Exception as exc:
                    cleanup_log(
                        "supervisor",
                        f"shutdown snapshot failed (data loss window ~{snapshot_config.interval_seconds}s): {exc}",
                        stderr=True,
                    )
            if other_cleanup_error is not None and sys.exc_info()[1] is None:
                raise other_cleanup_error
    if _log_fh is not None and _owns_log_fh:
        _log_fh.close()
    return exit_code


class _ManagedSlot:
    """Tracks a supervised child process and its restart history."""

    __slots__ = ("command", "label", "process", "restartable", "use_retry_start", "restart_times")

    def __init__(
        self,
        *,
        command: list[str],
        label: str,
        process: subprocess.Popen,
        restartable: bool,
        use_retry_start: bool = False,
        restart_times: list[float],
    ) -> None:
        self.command = command
        self.label = label
        self.process = process
        self.restartable = restartable
        self.use_retry_start = use_retry_start
        self.restart_times = restart_times


if __name__ == "__main__":
    raise SystemExit(run_supervisor())
