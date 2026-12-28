from __future__ import annotations

"""Supervisor health probe and restart resilience tests."""

from contextlib import contextmanager
import itertools
import os
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.supervisor import (
    _api_answers,
    _tcp_probe,
    _API_HEALTH_PROBE_FAIL_THRESHOLD,
    _API_HEALTH_PROBE_INTERVAL,
    _MAX_RAPID_RESTARTS,
    run_supervisor,
)


@pytest.fixture(autouse=True)
def _isolate_supervisor_runtime(monkeypatch: pytest.MonkeyPatch, tmp_path):
    home = tmp_path / "pallium"
    private_env = {
        "HOME": str(tmp_path / "profile"),
        "USERPROFILE": str(tmp_path / "profile"),
        "APPDATA": str(tmp_path / "profile" / "AppData" / "Roaming"),
        "PALLIUM_HOME": str(home),
        "PALLIUM_CONFIG_FILE": str(tmp_path / "config.toml"),
        "PALLIUM_ENV_FILE": str(tmp_path / ".env"),
        "PALLIUM_STORAGE_BACKEND": "memory",
        "PALLIUM_SQLITE_URL": f"sqlite:///{tmp_path / 'pallium.db'}",
        "PALLIUM_SNAPSHOT_ENABLED": "false",
        "PALLIUM_SNAPSHOT_PATH": str(tmp_path / "snapshots"),
        "PALLIUM_CODEX_WAKE_DIR": str(tmp_path / "codex-wake"),
        "PALLIUM_CLAUDE_WAKE_DIR": str(tmp_path / "claude-wake"),
    }
    for key, value in private_env.items():
        monkeypatch.setenv(key, value)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class FakePopen:
    """Minimal fake subprocess.Popen for supervisor tests."""

    _pid_counter = itertools.count(1000)

    def __init__(self, poll_returns=None):
        self.pid = next(self._pid_counter)
        self.returncode = None
        self._poll_iter = iter(poll_returns if poll_returns is not None else [])
        self._poll_exhausted = False
        self._killed = False
        self._terminated = False

    def poll(self):
        if self.returncode is not None or self._poll_exhausted:
            return self.returncode
        try:
            self.returncode = next(self._poll_iter)
            return self.returncode
        except StopIteration:
            self._poll_exhausted = True
            return None

    def kill(self):
        self._killed = True
        self.returncode = -9

    def terminate(self):
        self._terminated = True

    def wait(self, timeout=None):
        if self.returncode is None and self._terminated:
            self.returncode = 0
        return self.returncode


def _fake_kill_fn(process, *, force=False, **kwargs):
    """Test stand-in for _kill_tree that sets the same flags real terminate()/kill() set.

    Mirrors the production helper's escalation contract: force=False ≈ terminate,
    force=True ≈ kill. The supervisor's finally block calls force=False then
    later force=True — both must mark the FakePopen so existing assertions
    (._killed, ._terminated) keep their meaning.
    """
    if force:
        process.kill()
    else:
        process.terminate()


def _make_clock(times):
    """Return a clock() callable that yields values from *times* in sequence,
    then repeats the last value forever."""
    it = iter(times)
    last = [0.0]

    def clock():
        try:
            last[0] = next(it)
        except StopIteration:
            pass
        return last[0]

    return clock


def _counter_stop(n):
    """Return a should_stop callable that returns True after n calls."""
    calls = [0]

    def should_stop():
        calls[0] += 1
        return calls[0] > n

    return should_stop


# Common args for run_supervisor — no real snapshot, no reload
_BASE_ARGS = ["--host", "127.0.0.1", "--port", "19999", "--processors", "1", "--cleaners", "0"]


def _use_stop(monkeypatch, stop):
    @contextmanager
    def fake_graceful_stop(*, install=True):
        yield stop

    monkeypatch.setattr("app.supervisor.graceful_stop", fake_graceful_stop)


def test_zero_processors_keeps_api_available_without_worker():
    api_proc = FakePopen(poll_returns=[])
    commands = []

    def popen_factory(cmd, **kwargs):
        commands.append(cmd)
        return api_proc

    result = run_supervisor(
        ["--host", "127.0.0.1", "--port", "19999", "--processors", "0", "--cleaners", "0"],
        popen_factory=popen_factory,
        sleep_fn=lambda _: None,
        wait_for_api_fn=lambda *_, **__: True,
        should_stop=_counter_stop(0),
        kill_fn=_fake_kill_fn,
    )

    assert result == 0
    assert len(commands) == 1
    assert "serve" in commands[0]


def test_initial_api_retry_exhaustion_is_failure(monkeypatch):
    killed = []
    monkeypatch.setattr("app.supervisor._kill_tree", lambda proc, **_kw: killed.append(proc.pid))
    result = run_supervisor(
        ["--processors", "0", "--cleaners", "0"],
        popen_factory=lambda *_args, **_kwargs: FakePopen(),
        sleep_fn=lambda _: None,
        wait_for_api_fn=lambda *_args, **_kwargs: False,
        kill_fn=_fake_kill_fn,
    )

    assert result == 1
    assert len(killed) == 1


def test_stop_during_initial_readiness_keeps_child_owned_and_skips_helpers(monkeypatch):
    from types import SimpleNamespace

    stop = SimpleNamespace(requested=False)
    _use_stop(monkeypatch, stop)
    processes = []
    commands = []

    def popen_factory(command, **_kwargs):
        commands.append(command)
        proc = FakePopen()
        processes.append(proc)
        return proc

    def ready_then_stop(*_args, **_kwargs):
        stop.requested = True
        return True

    result = run_supervisor(
        ["--processors", "1", "--cleaners", "1"],
        popen_factory=popen_factory,
        wait_for_api_fn=ready_then_stop,
        sleep_fn=lambda _: None,
        kill_fn=_fake_kill_fn,
    )

    assert result == 0
    assert len(commands) == 1
    assert processes[0]._terminated


def test_stop_before_initial_retry_starts_no_child(monkeypatch):
    from types import SimpleNamespace

    stop = SimpleNamespace(requested=True)
    _use_stop(monkeypatch, stop)
    calls = []

    result = run_supervisor(
        ["--processors", "0", "--cleaners", "0"],
        popen_factory=lambda *_args, **_kwargs: calls.append(True),
        wait_for_api_fn=lambda *_args, **_kwargs: False,
        kill_fn=_fake_kill_fn,
    )

    assert result == 0
    assert calls == []


def test_runtime_api_retry_exhaustion_is_failure(monkeypatch):
    popen_calls = []

    def popen_factory(*_args, **_kwargs):
        proc = FakePopen(poll_returns=[1]) if not popen_calls else FakePopen()
        popen_calls.append(proc)
        return proc

    monkeypatch.setattr("app.supervisor._kill_tree", lambda *_args, **_kwargs: None)
    wait_calls = [0]

    def wait_for_api(*_args, **_kwargs):
        wait_calls[0] += 1
        return wait_calls[0] == 1

    result = run_supervisor(
        ["--processors", "0", "--cleaners", "0"],
        popen_factory=popen_factory,
        wait_for_api_fn=wait_for_api,
        sleep_fn=lambda _: None,
        should_stop=lambda: False,
        clock=lambda: 0.0,
        kill_fn=_fake_kill_fn,
    )

    assert result == 1
    assert len(popen_calls) == 2


def test_stop_during_runtime_retry_is_success(monkeypatch):
    from types import SimpleNamespace

    stop = SimpleNamespace(requested=False)
    _use_stop(monkeypatch, stop)
    popen_calls = []
    retry_kills = []

    def popen_factory(*_args, **_kwargs):
        proc = FakePopen(poll_returns=[1]) if not popen_calls else FakePopen()
        popen_calls.append(proc)
        return proc

    monkeypatch.setattr("app.supervisor._kill_tree", lambda proc, **_kw: retry_kills.append(proc.pid))
    wait_calls = [0]

    def wait_for_api(*_args, **_kwargs):
        wait_calls[0] += 1
        if wait_calls[0] == 1:
            return True
        stop.requested = True
        return False

    result = run_supervisor(
        ["--processors", "0", "--cleaners", "0"],
        popen_factory=popen_factory,
        wait_for_api_fn=wait_for_api,
        sleep_fn=lambda _: None,
        should_stop=lambda: False,
        clock=lambda: 0.0,
        kill_fn=_fake_kill_fn,
    )

    assert result == 0
    assert retry_kills == [popen_calls[1].pid]


@pytest.mark.parametrize("replacement", [False, True], ids=["initial", "replacement"])
@pytest.mark.parametrize(
    "outcome",
    ["adopted", "cancelled", "exhausted", "late-log", "cleanup-errors", "unknown-exit",
     "ready-survives", "worker-survives", "worker-wait-error", "api-escalation-poll-error"],
)
def test_supervisor_owns_exact_api_child_through_startup_and_shutdown(
    monkeypatch, replacement, outcome,
):
    from types import SimpleNamespace

    stop = SimpleNamespace(requested=False)
    _use_stop(monkeypatch, stop)
    monkeypatch.setenv("PALLIUM_SNAPSHOT_ENABLED", "true")
    monkeypatch.setattr("app.supervisor.resolve_live_db_paths", lambda _config: None)
    snapshots = []
    monkeypatch.setattr("app.supervisor.create_snapshot", lambda *_a, **_kw: snapshots.append(True))
    monkeypatch.setattr("app.supervisor._tcp_probe", lambda *_a: pytest.fail("unexpected TCP probe"))
    original = FakePopen([1])
    child = FakePopen()
    worker = FakePopen()
    spawned, readiness_nonces, retry_kills, shutdown_kills, messages = [], [], [], [], []
    startup_error = RuntimeError("startup diagnostic failed")
    worker_error = OSError("worker wait failed")

    def spawn(command, **kwargs):
        if "serve" not in command:
            if outcome in {"worker-survives", "worker-wait-error"} and "app.processor" in command:
                return worker
            assert (replacement and len(spawned) == 1) or outcome in {"worker-survives", "worker-wait-error"}
            return FakePopen()
        process = original if replacement and not spawned else child
        spawned.append((process, kwargs["env"]["PALLIUM_API_LAUNCH_TOKEN"]))
        return process

    def readiness(_host, _port, *, process, expected_nonce, **_kwargs):
        if process is original:
            return True
        assert process is child
        readiness_nonces.append(expected_nonce)
        if outcome in {"ready-survives", "late-log", "cleanup-errors"}:
            stop.requested = True
            return True
        if outcome in {"worker-survives", "worker-wait-error"}:
            return True
        if outcome in {"cancelled", "api-escalation-poll-error"}:
            stop.requested = True
        if outcome == "adopted" and len(readiness_nonces) == 2:
            stop.requested = True
            return True
        return False

    def log(_component, message, **_kwargs):
        messages.append(message)
        if outcome in {"late-log", "cleanup-errors"}:
            late_message = "restarted api" if replacement else "api startup outcome=ready"
            if late_message in message and str(child.pid) in message:
                raise startup_error
        if outcome == "cleanup-errors" and "shutdown" in message:
            raise OSError("secondary log error")

    def wait(timeout):
        if outcome in {"adopted", "late-log", "worker-survives", "worker-wait-error"} or child._killed:
            child.returncode = 0
            return 0
        if outcome == "api-escalation-poll-error":
            def poll():
                if not child._killed:
                    raise OSError("API status temporarily unavailable")
                return child.returncode

            child.poll = poll
        if outcome in {"cleanup-errors", "unknown-exit"}:
            raise OSError("secondary wait error")
        raise subprocess.TimeoutExpired("test-api", timeout)

    def kill(process, *, force, log, **_kwargs):
        shutdown_kills.append((process, force))
        if process is worker:
            return
        if process is not child:
            _fake_kill_fn(process, force=force)
        elif outcome in {"cleanup-errors", "unknown-exit"}:
            if force:
                def poll():
                    raise OSError("secondary poll error")

                child.poll = poll
            raise OSError("secondary kill error")

    child.wait = wait
    if outcome in {"worker-survives", "worker-wait-error"}:
        def worker_wait(timeout):
            if outcome == "worker-wait-error":
                raise worker_error
            raise subprocess.TimeoutExpired("test-worker", timeout)

        worker.wait = worker_wait
    monkeypatch.setattr("app.supervisor.emit_runtime_log", log)
    monkeypatch.setattr("app.supervisor._kill_tree", lambda proc, **_kw: retry_kills.append(proc))
    arguments = ["--processors", "1", "--cleaners", "0"]
    kwargs = dict(popen_factory=spawn, wait_for_api_fn=readiness, kill_fn=kill,
                  sleep_fn=lambda _: None, clock=lambda: 0.0, should_stop=_counter_stop(2))
    if outcome in {"late-log", "cleanup-errors"}:
        with pytest.raises(RuntimeError) as raised:
            run_supervisor(arguments, **kwargs)
        assert raised.value is startup_error
    elif outcome == "worker-wait-error":
        with pytest.raises(OSError) as raised:
            run_supervisor(arguments, **kwargs)
        assert raised.value is worker_error
    else:
        clean = outcome in {"adopted", "worker-survives", "api-escalation-poll-error"}
        assert run_supervisor(arguments, **kwargs) == (0 if clean else 1)

    assert [process for process, _ in spawned] == ([original] if replacement else []) + [child]
    expected_windows = 5 if outcome in {"exhausted", "unknown-exit"} else 2 if outcome == "adopted" else 1
    assert readiness_nonces == [spawned[-1][1]] * expected_windows
    assert retry_kills == ([child] if outcome in {
        "adopted", "cancelled", "exhausted", "unknown-exit", "api-escalation-poll-error",
    } else [])
    child_exited = outcome in {
        "adopted", "late-log", "worker-survives", "worker-wait-error", "api-escalation-poll-error",
    }
    expected_kills = [(child, False)] if child_exited else [(child, False), (child, True)]
    assert [(process, force) for process, force in shutdown_kills if process is child] == expected_kills
    assert all(process is not original for process, _ in shutdown_kills)
    assert snapshots == ([True] if child_exited and outcome != "worker-wait-error" else [])
    assert any("api cleanup failed" in message for message in messages) is not child_exited
    if outcome == "worker-survives":
        assert worker.poll() is None and (worker, True) in shutdown_kills
    if outcome == "worker-wait-error":
        assert (worker, False) in shutdown_kills and (worker, True) not in shutdown_kills
    if outcome == "api-escalation-poll-error":
        assert child._killed and child.poll() == 0


def test_supervisor_adopts_real_child_with_original_health_proof(monkeypatch, tmp_path):
    """A live, slow child serves signed health and is reaped by the supervisor."""
    child_script = """
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from app._startup_proof import CHALLENGE_HEADER, PROOF_HEADER, startup_proof

port_file, release = map(Path, sys.argv[1:])

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        ready = release.exists()
        self.send_response(200 if ready else 503)
        self.send_header(PROOF_HEADER, startup_proof(
            os.environ["PALLIUM_API_LAUNCH_TOKEN"], self.headers[CHALLENGE_HEADER],
        ))
        self.end_headers()
        self.wfile.write(b'{"status":"ok","initialized":true}' if ready
                         else b'{"status":"initializing","initialized":false}')

with HTTPServer(("127.0.0.1", 0), Handler) as server:
    pending_port = port_file.with_suffix(".tmp")
    pending_port.write_text(str(server.server_port))
    pending_port.replace(port_file)
    server.serve_forever()
"""
    children = []
    windows = []
    release = tmp_path / "accept-health"

    def spawn(_command, *, env, **_kwargs):
        port_file = tmp_path / "port"
        assert not children
        process = subprocess.Popen(
            [sys.executable, "-c", child_script, str(port_file), str(release)],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        children.append(process)
        deadline = time.monotonic() + 10
        while not port_file.exists():
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.01)
        return process

    def readiness(host, _port, *, timeout, **kwargs):
        port = int((tmp_path / "port").read_text())
        ready = _wait_for_api(host, port, timeout=min(timeout, 4 if windows else 0.3), **kwargs)
        windows.append(ready)
        return ready

    def retry_kill(process, *, force, **_kwargs):
        assert process is children[0] and process.poll() is None and force
        release.touch()

    def shutdown(process, *, force, **_kwargs):
        assert process is children[0]
        if force:
            process.kill()
        else:
            process.terminate()

    monkeypatch.setattr("app.supervisor._kill_tree", retry_kill)
    try:
        assert run_supervisor(
            ["--processors", "0", "--cleaners", "0"], popen_factory=spawn,
            wait_for_api_fn=readiness, sleep_fn=lambda _: None,
            should_stop=lambda: True, kill_fn=shutdown,
        ) == 0
        assert windows == [False, True]
        assert len(children) == 1 and children[0].poll() is not None
    finally:
        for process in children:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


def test_stop_during_successful_runtime_replacement_cleans_owned_child(monkeypatch):
    from types import SimpleNamespace

    stop = SimpleNamespace(requested=False)
    _use_stop(monkeypatch, stop)
    processes = []
    commands = []

    def popen_factory(command, **_kwargs):
        commands.append(command)
        proc = FakePopen(poll_returns=[1]) if not processes else FakePopen()
        processes.append(proc)
        return proc

    readiness_calls = 0

    def ready_then_stop(*_args, **_kwargs):
        nonlocal readiness_calls
        readiness_calls += 1
        if readiness_calls == 2:
            stop.requested = True
        return True

    result = run_supervisor(
        ["--processors", "1", "--cleaners", "0"],
        popen_factory=popen_factory,
        wait_for_api_fn=ready_then_stop,
        sleep_fn=lambda _: None,
        should_stop=lambda: False,
        clock=lambda: 0.0,
        kill_fn=_fake_kill_fn,
    )

    assert result == 0
    assert readiness_calls == 2
    assert len(commands) == 3  # initial API, one processor, replacement API
    assert processes[1]._terminated
    assert processes[2]._terminated


def test_stop_during_slot_poll_skips_exit_restart(monkeypatch):
    from types import SimpleNamespace

    stop = SimpleNamespace(requested=False)
    _use_stop(monkeypatch, stop)

    class StopOnPoll(FakePopen):
        def poll(self):
            stop.requested = True
            return 1

    calls = []
    result = run_supervisor(
        ["--processors", "0", "--cleaners", "0"],
        popen_factory=lambda *_args, **_kwargs: calls.append(True) or StopOnPoll(),
        wait_for_api_fn=lambda *_args, **_kwargs: True,
        should_stop=lambda: False,
        kill_fn=_fake_kill_fn,
    )

    assert result == 0
    assert calls == [True]


def test_repeated_zero_code_api_exits_are_failure():
    class RepeatedZeroExit(FakePopen):
        def poll(self):
            return 0

    result = run_supervisor(
        ["--processors", "0", "--cleaners", "0"],
        popen_factory=lambda *_args, **_kwargs: RepeatedZeroExit(),
        wait_for_api_fn=lambda *_args, **_kwargs: True,
        should_stop=lambda: False,
        clock=lambda: 0.0,
        kill_fn=_fake_kill_fn,
    )

    assert result == 1


def test_readiness_wait_observes_requested_stop(monkeypatch):
    from types import SimpleNamespace
    from app.supervisor import _wait_for_api

    stop = SimpleNamespace(requested=False)

    class RefusedSocket:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def settimeout(self, _timeout):
            pass

        def connect(self, _address):
            raise ConnectionRefusedError

    import socket
    monkeypatch.setattr(socket, "socket", lambda *_args, **_kwargs: RefusedSocket())

    def request_stop(_delay):
        stop.requested = True

    assert not _wait_for_api(
        "127.0.0.1", 19999, timeout=5,
        sleep_fn=request_stop,
        stop=stop,
        clock=lambda: 0,
    )


# ---------------------------------------------------------------------------
# Test 1: health probe kills API after consecutive failures
# ---------------------------------------------------------------------------

def test_health_probe_kills_api_after_consecutive_failures():
    """API alive, probe fails twice → kill() called, counter resets."""

    api_proc = FakePopen(poll_returns=[])  # poll() always None (alive)
    worker_proc = FakePopen(poll_returns=[])

    procs = iter([api_proc, worker_proc])

    def popen_factory(cmd, **kwargs):
        return next(procs)

    # Clock: initial value, then advance past probe interval twice.
    # clock() is called once per iteration (probe check only — no call during slot poll
    # when all processes are alive and poll() returns None).
    # _last_probe init: 0.0
    # Iter 1 probe: 0.0 - 0.0 = 0 < 30 → no probe
    # Iter 2 probe: 0.0 - 0.0 = 0 < 30 → no probe
    # Iter 3 probe: 31.0 - 0.0 = 31 ≥ 30 → probe 1 fires (fail, _last_probe=31.0)
    # Iter 4 probe: 62.0 - 31.0 = 31 ≥ 30 → probe 2 fires (fail) → kill
    # Iter 5: should_stop fires → break before probe
    clock_values = [
        0.0,   # _last_probe init (before loop)
        0.0,   # iter 1 — probe check: 0.0 - 0.0 = 0 < 30 → no probe
        0.0,   # iter 2 — probe check: 0.0 - 0.0 = 0 < 30 → no probe
        31.0,  # iter 3 — probe check: 31.0 - 0.0 = 31 ≥ 30 → probe 1 fires (fail, _last_probe=31.0)
        62.0,  # iter 4 — probe check: 62.0 - 31.0 = 31 ≥ 30 → probe 2 fires (fail) → kill
        62.0,  # kill reset: _last_probe = clock() after kill (iter 5 breaks via should_stop before probe)
    ]
    clock = _make_clock(clock_values)

    # Probe always fails
    with patch("app.supervisor._tcp_probe", return_value=False):
        result = run_supervisor(
            _BASE_ARGS,
            popen_factory=popen_factory,
            sleep_fn=lambda _: None,
            wait_for_api_fn=lambda *_, **__: True,
            clock=clock,
            should_stop=_counter_stop(4),
            kill_fn=_fake_kill_fn,
        )

    assert api_proc._killed, "API process should have been killed after 2 consecutive probe failures"
    # probe_failures reset to 0 after kill — no further side effects in this test


# ---------------------------------------------------------------------------
# Test 2: no kill on single failure followed by success
# ---------------------------------------------------------------------------

def test_health_probe_no_kill_on_single_failure():
    """Probe fails once then succeeds — kill() must NOT be called."""

    api_proc = FakePopen(poll_returns=[])
    worker_proc = FakePopen(poll_returns=[])
    procs = iter([api_proc, worker_proc])

    def popen_factory(cmd, **kwargs):
        return next(procs)

    clock_values = [
        0.0,   # _last_probe init
        0.0,   # iter 1 probe check: 0 < 30 → no probe
        31.0,  # iter 2 probe check: 31 >= 30 → probe 1 fires, fails (_last_probe=31)
        62.0,  # iter 3 probe check: 62-31 >= 30 → probe 2 fires, succeeds → reset
        62.0,
    ]
    clock = _make_clock(clock_values)

    # Fail on first probe call, succeed on second
    probe_results = iter([False, True])

    def tcp_probe(host, port):
        return next(probe_results, True)

    with patch("app.supervisor._tcp_probe", side_effect=tcp_probe), patch("app.supervisor._api_answers", return_value=True):
        run_supervisor(
            _BASE_ARGS,
            popen_factory=popen_factory,
            sleep_fn=lambda _: None,
            wait_for_api_fn=lambda *_, **__: True,
            clock=clock,
            should_stop=_counter_stop(4),
            kill_fn=_fake_kill_fn,
        )

    assert not api_proc._killed, "API must not be killed after only one failure followed by success"


# ---------------------------------------------------------------------------
# Test 3: no kill when probe always succeeds
# ---------------------------------------------------------------------------

def test_health_probe_no_kill_when_process_alive_and_healthy():
    """Probe always succeeds — kill() is never called."""

    api_proc = FakePopen(poll_returns=[])
    worker_proc = FakePopen(poll_returns=[])
    procs = iter([api_proc, worker_proc])

    def popen_factory(cmd, **kwargs):
        return next(procs)

    clock_values = [
        0.0,
        31.0,
        62.0,
        93.0,
        93.0,
    ]
    clock = _make_clock(clock_values)

    with patch("app.supervisor._tcp_probe", return_value=True), patch("app.supervisor._api_answers", return_value=True):
        run_supervisor(
            _BASE_ARGS,
            popen_factory=popen_factory,
            sleep_fn=lambda _: None,
            wait_for_api_fn=lambda *_, **__: True,
            clock=clock,
            should_stop=_counter_stop(4),
            kill_fn=_fake_kill_fn,
        )

    assert not api_proc._killed, "API must not be killed when health probes always succeed"


def _watch(respond, connects=lambda now: True, seconds=400.0, during_probe=lambda now, process: None, fails_after=None):
    """Run the supervisor over virtual time. ``respond(now)`` is how long the API takes to answer, or None.

    A request that gets no answer takes its whole timeout, or fails after ``fails_after`` seconds.
    """
    now, kills, starts, asked, processes = [0.0], [], [], [], []

    def popen_factory(cmd, **kwargs):
        starts.append(now[0])
        processes.append(FakePopen(poll_returns=[]))
        return processes[-1]

    def answers(host, port, timeout):
        asked.append((now[0], timeout))
        took = respond(now[0])
        if took is None and fails_after is not None:
            now[0] += fails_after
        else:
            now[0] += timeout if took is None or took > timeout else took
        during_probe(now[0], processes[-1])
        return took is not None and took <= timeout

    def tick(seconds):
        now[0] += max(seconds, 1.0)

    def kill(process, **kwargs):
        if process.returncode is None and kwargs.get("force"):
            kills.append(now[0])
        _fake_kill_fn(process, **kwargs)

    with patch("app.supervisor._tcp_probe", side_effect=lambda *_: connects(now[0])), \
            patch("app.supervisor._api_answers", side_effect=answers):
        run_supervisor(
            ["--host", "127.0.0.1", "--port", "19999", "--processors", "0", "--cleaners", "0"],
            popen_factory=popen_factory, sleep_fn=tick, wait_for_api_fn=lambda *_, **__: True,
            clock=lambda: now[0], should_stop=lambda: now[0] >= seconds, kill_fn=kill,
        )
    kills = [at for at in kills if at < seconds]  # The supervisor also stops its children at the end.
    return SimpleNamespace(kills=kills, starts=starts, asked=asked)


def test_an_api_that_never_answers_is_replaced_once_after_ninety_seconds():
    seen = _watch(lambda now: None if now < 100 else 0.0)
    [killed] = seen.kills
    assert 90 <= killed <= 110
    assert len(seen.starts) == 2, "exactly one replacement, which then stays"


def test_requests_that_fail_at_once_do_not_shorten_the_ninety_seconds():
    seen = _watch(lambda now: None, fails_after=0.0, seconds=120)
    [killed] = seen.kills
    assert 90 <= killed <= 101 and len(seen.starts) == 2


def test_a_stop_during_the_final_request_shuts_down_normally(monkeypatch):
    stop = SimpleNamespace(requested=False)
    _use_stop(monkeypatch, stop)

    def request_stop(now, process):
        stop.requested = now >= 90

    seen = _watch(lambda now: None, during_probe=request_stop)
    assert seen.kills == [] and len(seen.starts) == 1


def test_an_api_that_exits_during_the_final_request_is_restarted_without_a_kill():
    def exits(now, process):
        if 90 <= now < 100:
            process._poll_returns, process.returncode = iter(()), 1

    seen = _watch(lambda now: None if now < 95 else 0.0, during_probe=exits, seconds=130)
    assert seen.kills == [] and len(seen.starts) == 2


def test_a_replacement_gets_the_full_time_again():
    first, second = _watch(lambda now: None, seconds=230).kills
    assert second - first >= 90


@pytest.mark.parametrize("took", [6.0, 11.3, 29.0])
def test_an_api_that_answers_slowly_is_never_killed(took):
    seen = _watch(lambda now: took)
    assert seen.kills == [] and len(seen.starts) == 1
    assert {timeout for _, timeout in seen.asked} == {5.0, 30.0}


def test_one_answer_starts_the_count_again():
    seen = _watch(lambda now: 0.0 if 50 <= now < 62 else None, seconds=145)
    assert seen.kills == []


def test_a_refused_connection_between_unanswered_probes_does_not_hide_the_silence():
    seen = _watch(lambda now: None, connects=lambda now: not 28 <= now < 40, seconds=120)
    assert len(seen.kills) == 1 and seen.kills[0] >= 90


def test_two_refused_connections_still_restart_it_within_the_old_time():
    seen = _watch(lambda now: 0.0, connects=lambda now: not 40 <= now < 70, seconds=100)
    assert len(seen.kills) == 1 and seen.kills[0] <= 65 and len(seen.starts) == 2


def test_a_frozen_listener_looks_open_but_does_not_answer():
    """The system completes the connection from the backlog, without the process."""
    with socket.create_server(("127.0.0.1", 0)) as frozen:
        port = frozen.getsockname()[1]
        assert _tcp_probe("127.0.0.1", port) is True
        assert _api_answers("127.0.0.1", port, 0.3) is False


@pytest.mark.parametrize("reply,wait,expected", [
    (b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n", 0.0, True),
    (b"HTTP/1.1 503 Unavailable\r\nContent-Length: 0\r\n\r\n", 0.0, True),
    (b"HTTP/1.1 500 Error\r\n\r\n", 0.3, True),
    (b"not http\r\n\r\n", 0.0, False),
])
def test_any_http_answer_in_time_means_the_api_is_alive(reply, wait, expected):
    with _one_reply(lambda peer: (time.sleep(wait), peer.sendall(reply))) as port:
        assert _api_answers("127.0.0.1", port, 5.0) is expected


def test_trickled_headers_cannot_hold_the_supervisor_past_the_deadline():
    def trickle(peer):
        peer.sendall(b"HTTP/1.1 200 OK\r\n")
        for _ in range(100):
            peer.sendall(b"X-A: b\r\n")
            time.sleep(.05)

    with _one_reply(trickle) as port:
        began = time.monotonic()
        assert _api_answers("127.0.0.1", port, 0.4) is False
        assert time.monotonic() - began < 3


@contextmanager
def _one_reply(reply):
    with socket.create_server(("127.0.0.1", 0)) as server:
        def serve():
            peer, _ = server.accept()
            with peer:
                peer.recv(4096)
                try:
                    reply(peer)
                except OSError:
                    pass  # The probe gave up.

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        yield server.getsockname()[1]
        thread.join(timeout=10)


# ---------------------------------------------------------------------------
# Test 4: API restart uses _start_api_with_retry
# ---------------------------------------------------------------------------

def test_api_restart_uses_retry_start():
    """When API exits, restart path calls _start_api_with_retry, not plain popen_factory."""

    # We patch _start_api_with_retry at the module level so both the initial
    # startup and any restart go through our controlled stub.
    #
    # Call 1: initial startup → return api_proc (which will later report exit)
    # Call 2: restart after exit → return restart_proc (stays alive)

    api_proc = FakePopen(poll_returns=[1])    # exits immediately on first poll
    restart_proc = FakePopen(poll_returns=[]) # replacement stays alive
    worker_proc = FakePopen(poll_returns=[])  # processor stays alive

    retry_calls = []

    def controlled_retry(cmd, host, port, **kwargs):
        retry_calls.append("call")
        if len(retry_calls) == 1:
            return api_proc
        return restart_proc

    # popen_factory is only called for worker slots (not the API, which goes via retry)
    def popen_factory(cmd, **kwargs):
        return worker_proc

    with patch("app.supervisor._start_api_with_retry", side_effect=controlled_retry):
        run_supervisor(
            _BASE_ARGS,
            popen_factory=popen_factory,
            sleep_fn=lambda _: None,
            wait_for_api_fn=lambda *_, **__: True,
            clock=_make_clock([0.0] * 20),
            should_stop=_counter_stop(10),
            kill_fn=_fake_kill_fn,
        )

    assert len(retry_calls) >= 2, (
        f"_start_api_with_retry called {len(retry_calls)} times; "
        "expected at least 2 (startup + restart)"
    )


# ---------------------------------------------------------------------------
# Test 5: worker restart uses plain popen (not _start_api_with_retry)
# ---------------------------------------------------------------------------

def test_worker_restart_uses_plain_popen():
    """When a worker (processor) exits, the restart path uses popen_factory directly."""

    api_proc = FakePopen(poll_returns=[])           # API stays alive
    worker_proc = FakePopen(poll_returns=[None, 1]) # worker alive then exits
    restart_worker = FakePopen(poll_returns=[])      # replacement stays alive

    worker_popen_calls = [0]

    def popen_factory(cmd, **kwargs):
        worker_popen_calls[0] += 1
        if worker_popen_calls[0] == 1:
            return worker_proc
        return restart_worker

    retry_call_count = [0]

    def controlled_retry(cmd, host, port, **kwargs):
        retry_call_count[0] += 1
        return api_proc  # initial startup always returns api_proc

    with patch("app.supervisor._start_api_with_retry", side_effect=controlled_retry):
        run_supervisor(
            _BASE_ARGS,
            popen_factory=popen_factory,
            sleep_fn=lambda _: None,
            wait_for_api_fn=lambda *_, **__: True,
            clock=_make_clock([0.0] * 20),
            should_stop=_counter_stop(10),
            kill_fn=_fake_kill_fn,
        )

    # _start_api_with_retry should only have been called once (initial startup)
    assert retry_call_count[0] == 1, (
        f"_start_api_with_retry called {retry_call_count[0]} times; "
        "should only be called once (initial startup), not for worker restarts"
    )
    # popen_factory should have been called twice: initial worker + restart worker
    assert worker_popen_calls[0] >= 2, (
        f"popen_factory called {worker_popen_calls[0]} times; "
        "expected at least 2 (initial worker + restart)"
    )


# ---------------------------------------------------------------------------
# Test 6: API rapid-restart budget → supervisor shuts down
# ---------------------------------------------------------------------------

def test_api_rapid_restart_budget_triggers_shutdown():
    """API exits 3 times within 60s → supervisor shuts down (rapid-restart budget)."""

    # api_proc: poll() returns None (alive), then exits (non-zero) on each check
    # We need the API to be seen as exited on consecutive loop iterations.
    # Each "exit" triggers a restart attempt.  After _MAX_RAPID_RESTARTS=3, supervisor stops.

    # Track how many restart procs we've handed out.
    # Each proc must report exit (1) on every poll() call, not just the first.
    # The supervisor calls poll() twice per loop iteration on the active API slot:
    # once in the main exit-detection loop and once in the health-probe guard
    # (api_slot.process.poll() is None).  Using [1] * 20 ensures the exit is
    # visible on all calls so each crash is reliably detected.
    restart_procs = [FakePopen(poll_returns=[1] * 20) for _ in range(_MAX_RAPID_RESTARTS + 2)]
    restart_procs_iter = iter(restart_procs)

    restart_call_count = [0]

    def controlled_retry(cmd, host, port, **kwargs):
        restart_call_count[0] += 1
        return next(restart_procs_iter, FakePopen(poll_returns=[]))

    # All times within the rapid-restart window (< 60s)
    clock_times = [t * 1.0 for t in range(20)]
    clock = _make_clock(clock_times)

    result = None
    with patch("app.supervisor._start_api_with_retry", side_effect=controlled_retry):
        result = run_supervisor(
            _BASE_ARGS,
            popen_factory=lambda cmd, **kw: FakePopen(poll_returns=[]),  # worker stays alive
            sleep_fn=lambda _: None,
            wait_for_api_fn=lambda *_, **__: True,
            clock=clock,
            should_stop=_counter_stop(50),  # generous stop, rely on budget
            kill_fn=_fake_kill_fn,
        )

    # The supervisor should have stopped due to rapid-restart budget
    # After _MAX_RAPID_RESTARTS=3, it sets exit_code and breaks
    # restart_call_count[0] includes the initial startup (call 1) + restarts
    # Total _start_api_with_retry calls = 1 (startup) + _MAX_RAPID_RESTARTS (restarts) = 4
    # But the budget check fires BEFORE the 4th restart, so supervisor stops at restart 3
    # i.e. _start_api_with_retry called: 1 initial + up to _MAX_RAPID_RESTARTS = up to 4 times
    # The budget triggers on the 3rd crash AFTER recording that 3 restarts happened already
    assert _MAX_RAPID_RESTARTS <= restart_call_count[0] <= 1 + _MAX_RAPID_RESTARTS, (
        f"Expected {_MAX_RAPID_RESTARTS}–{1 + _MAX_RAPID_RESTARTS} total API starts, "
        f"got {restart_call_count[0]}"
    )
    assert result != 0, "Supervisor should exit with non-zero code when rapid-restart budget fires"


# ---------------------------------------------------------------------------
# Self-identifying readiness probe (_wait_for_api with launch token)
# ---------------------------------------------------------------------------

import json as _json
import hmac as _hmac
import http.client as _http_client
import socket as _socket
import threading as _threading
import time as _time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from app._startup_proof import CHALLENGE_HEADER, PROOF_HEADER
from app.supervisor import (
    _probe_initialized_health,
    _wait_for_api,
    _generate_launch_token,
    _start_api_with_retry,
)


def _stub_socket_factory(connect_results: list[bool]):
    """Return a contextlib-managed fake socket that connects per the iterator.

    Each entry maps to one socket() call. True → connect succeeds (TCP probe
    passes), False → connect raises ConnectionRefusedError.
    """
    results = iter(connect_results)

    class _FakeSocket:
        def __init__(self, *_a, **_kw): pass
        def __enter__(self): return self
        def __exit__(self, *_a): return False
        def settimeout(self, *_): pass
        def connect(self, *_):
            try:
                ok = next(results)
            except StopIteration:
                ok = True
            if not ok:
                raise ConnectionRefusedError()
        def close(self): pass

    return _FakeSocket


def test_wait_for_api_no_self_id_legacy_path(monkeypatch):
    """Without a token identity, the legacy path still requires initialized HTTP."""
    monkeypatch.setattr("socket.socket", _stub_socket_factory([True]))
    monkeypatch.setattr("app.supervisor._probe_initialized_health", lambda *_args, **_kwargs: True, raising=False)
    result = _wait_for_api(
        "127.0.0.1", 19999, timeout=5.0, sleep_fn=lambda _: None,
    )
    assert result is True


def test_wait_for_api_returns_false_when_process_dies(monkeypatch):
    """If the spawned process exits, _wait_for_api must return False
    immediately rather than continuing to TCP-probe."""
    monkeypatch.setattr("socket.socket", _stub_socket_factory([False] * 100))

    class _DeadProc:
        pid = 1234
        def poll(self): return 1  # already exited

    result = _wait_for_api(
        "127.0.0.1", 19999, timeout=10.0, sleep_fn=lambda _: None,
        process=_DeadProc(),
    )
    assert result is False


@pytest.mark.parametrize("nonce", [None, "managed-launch"])
def test_wait_for_api_requires_initialized_http_after_tcp(nonce, monkeypatch):
    monkeypatch.setattr("socket.socket", _stub_socket_factory([True] * 10))
    probes = []
    monkeypatch.setattr(
        "app.supervisor._probe_initialized_health",
        lambda *_args, **kwargs: probes.append(kwargs["expected_nonce"]) or False,
        raising=False,
    )
    ticks = iter(range(100))
    result = _wait_for_api(
        "127.0.0.1", 19999, timeout=10.0, sleep_fn=lambda _: None,
        clock=lambda: next(ticks) * 0.6, expected_nonce=nonce,
    )

    assert result is False
    assert probes and all(probe == nonce for probe in probes)


@pytest.mark.parametrize(
    ("status_code", "health", "expected"),
    [
        (503, {"status": "initializing", "initialized": True}, True),
        (200, {"status": "degraded", "initialized": True}, True),
        (200, {"status": "ok"}, True),
        (503, {"status": "initializing", "initialized": False}, False),
        (200, {"status": "unknown"}, False),
        (200, {"status": []}, False),
        (200, {"status": "ok", "initialized": None}, False),
        (200, {"status": "ok", "padding": "x" * (65 * 1024)}, False),
    ],
)
def test_health_probe_accepts_only_initialized_or_legacy_healthy_http(
    status_code, health, expected, monkeypatch,
):
    body = _json.dumps(health).encode("utf-8")
    real_connection = _http_client.HTTPConnection
    real_timer = _threading.Timer
    timeouts = []
    timers = []
    timer_delays = []

    def make_connection(host, port, *, timeout):
        timeouts.append(timeout)
        return real_connection(host, port, timeout=timeout)

    def make_timer(*args, **kwargs):
        timer_delays.append(args[0])
        timer = real_timer(*args, **kwargs)
        timers.append(timer)
        return timer

    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/health"
            self.send_response(status_code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr("app.supervisor.http.client.HTTPConnection", make_connection)
    monkeypatch.setattr("app.supervisor.threading.Timer", make_timer)
    try:
        assert _probe_initialized_health("127.0.0.1", server.server_port, 1.0) is expected
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=1.0)
    assert timeouts == [1.0]
    assert len(timer_delays) == 1 and 0 < timer_delays[0] <= timeouts[0]
    assert len(timers) == 1 and not timers[0].is_alive()


@pytest.mark.parametrize("phase", ["headers", "body"])
def test_health_probe_enforces_total_deadline_on_trickled_http(phase):
    response_body = _json.dumps({"status": "ok", "padding": "x" * 100}).encode()
    headers = (
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
        + str(len(response_body)).encode()
        + b"\r\nConnection: close\r\n\r\n"
    )
    listener = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def serve_slowly():
        try:
            client, _ = listener.accept()
            with client:
                client.recv(4096)
                if phase == "headers":
                    for byte in headers:
                        client.sendall(bytes([byte]))
                        _time.sleep(0.01)
                    client.sendall(response_body)
                else:
                    client.sendall(headers)
                    for byte in response_body:
                        client.sendall(bytes([byte]))
                        _time.sleep(0.01)
        except OSError:
            pass

    thread = Thread(target=serve_slowly, daemon=True)
    thread.start()
    started = _time.monotonic()
    try:
        assert _probe_initialized_health("127.0.0.1", port, 0.12) is False
        assert _time.monotonic() - started < 0.9
    finally:
        listener.close()
        thread.join(timeout=1.0)
    assert not thread.is_alive()


@pytest.mark.parametrize("fence", ["deadline", "stop", "process"])
def test_wait_for_api_rechecks_fences_after_health_probe(fence, monkeypatch):
    from types import SimpleNamespace

    elapsed = [0.0]
    stop = SimpleNamespace(requested=False)
    process = SimpleNamespace(returncode=None)
    process.poll = lambda: process.returncode

    def accept_then_trip_fence(*_args, **_kwargs):
        if fence == "deadline":
            elapsed[0] = 3.0
        elif fence == "stop":
            stop.requested = True
        else:
            process.returncode = 1
        return True

    monkeypatch.setattr("socket.socket", _stub_socket_factory([True]))
    monkeypatch.setattr("app.supervisor._probe_initialized_health", accept_then_trip_fence)
    nonce = "owned-token"
    result = _wait_for_api(
        "127.0.0.1", 19999, timeout=2.0, sleep_fn=lambda _: None,
        process=process, stop=stop, expected_nonce=nonce,
        clock=lambda: elapsed[0],
    )

    assert result is False


@pytest.mark.parametrize("scenario", [
    "owned", "foreign", "missing", "legacy", "duplicate", "joined", "malformed_proof",
    "replayed", "stopped", "exited", "deadline", "initializing", "degraded",
    "ready", "initialized_not_ready", "malformed_health", "invalid_json",
])
def test_wait_for_api_interprets_health_only_after_same_response_proof(scenario):
    from types import SimpleNamespace

    nonce = "terminal-failure-owner"
    health = {"status": "failed", "initialized": False, "ready": False,
              "initialization_error": "service_initialization_failed"}
    status_code = 503
    if scenario == "initializing":
        health = {"status": "initializing", "initialized": False, "ready": False}
    elif scenario == "degraded":
        health = {"status": "degraded", "initialized": True, "ready": False}
        status_code = 200
    elif scenario in {"ready", "replayed"}:
        health = {"status": "ok", "initialized": True, "ready": True}
        status_code = 200
    elif scenario == "initialized_not_ready":
        health = {"status": "initializing", "initialized": True, "ready": False}
    elif scenario == "malformed_health":
        health["ready"] = True
    process = SimpleNamespace(returncode=None)
    process.poll = lambda: process.returncode
    stop = SimpleNamespace(requested=False)
    elapsed, sleeps, requests, challenges = [0.0], [], [], []

    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            challenge = self.headers.get(CHALLENGE_HEADER)
            challenges.append(challenge)
            if scenario == "stopped":
                stop.requested = True
            elif scenario == "exited":
                process.returncode = 1
            elif scenario == "deadline":
                elapsed[0] = 2.0
            body = b"not JSON" if scenario == "invalid_json" else _json.dumps(health).encode()
            if scenario == "replayed" and len(challenges) == 1:
                # First obtain a valid proof for an actual prior request, but
                # don't let its health body satisfy readiness.
                body = b'{"status":"initializing","initialized":false}'
            self.send_response(status_code)
            if challenge is not None and scenario != "missing":
                signed = challenges[0] if scenario == "replayed" else challenge
                key = "other-launch" if scenario == "foreign" else nonce
                proof = _hmac.new(key.encode(), b"pallium:api-startup:v1\0" + bytes.fromhex(signed), "sha256").hexdigest()
                self.send_header(PROOF_HEADER, {
                    "malformed_proof": "é" * 64, "joined": f"{proof}, {proof}",
                }.get(scenario, proof))
                if scenario == "duplicate":
                    self.send_header(PROOF_HEADER, proof)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    def advance(seconds):
        sleeps.append(seconds)
        elapsed[0] += seconds

    server = ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        success = scenario in {"ready", "degraded", "initialized_not_ready"}
        result = _wait_for_api(
            "127.0.0.1", server.server_port, timeout=2, sleep_fn=advance,
            process=process, stop=stop, expected_nonce=None if scenario == "legacy" else nonce,
            clock=lambda: elapsed[0],
        )
        assert result is success
        assert requests and set(requests) == {"/health"}
        if scenario == "legacy":
            assert all(challenge is None for challenge in challenges)
        else:
            assert all(len(value) == 32 and bytes.fromhex(value).hex() == value for value in challenges)
            assert len(set(challenges)) == len(challenges)
        if scenario == "owned" or success:
            assert requests == ["/health"]
            assert sleeps == [], "accepted health must not consume the startup budget"
        elif scenario not in {"stopped", "exited", "deadline"}:
            assert sleeps and elapsed[0] == 2, "unverified or nonterminal response must retain the wait policy"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=1)
    assert not thread.is_alive()


def test_generate_launch_token_is_unique():
    """Each call must produce a different token — otherwise a stale token from
    a crashed previous attempt could be confused for the next attempt."""
    tokens = {_generate_launch_token() for _ in range(50)}
    assert len(tokens) == 50, "launch tokens must be unique"
    # And reasonably long — guards against accidental short-token regression
    for t in tokens:
        assert len(t) >= 16


def test_start_api_with_retry_passes_unique_nonce_per_attempt():
    """Each retry attempt must mint a fresh nonce, and inject it as
    PALLIUM_API_LAUNCH_TOKEN into the child env."""

    captured_envs = []

    class _DyingPopen:
        def __init__(self, env):
            self.pid = 1
            self.returncode = 1
            self._env = env
        def poll(self): return 1  # immediately "dead" → triggers retry

    def popen_factory(cmd, **kwargs):
        captured_envs.append(kwargs.get("env", {}))
        return _DyingPopen(kwargs.get("env", {}))

    # wait_for_api always reports failure → exhaust retries
    def wait_fn(host, port, **kw):
        return False

    nonce_counter = [0]
    def gen_token():
        nonce_counter[0] += 1
        return f"token-{nonce_counter[0]}"

    _start_api_with_retry(
        ["dummy"], "127.0.0.1", 19999,
        popen_factory=popen_factory,
        sleep_fn=lambda _: None,
        wait_for_api_fn=wait_fn,
        token_fn=gen_token,
    )

    assert len(captured_envs) >= 2, "expected multiple attempts"
    nonces = [e.get("PALLIUM_API_LAUNCH_TOKEN") for e in captured_envs]
    assert all(n is not None for n in nonces), "every attempt must inject the token env var"
    assert len(set(nonces)) == len(nonces), f"nonces must differ across attempts, got {nonces}"


def test_start_api_with_retry_threads_nonce_to_wait_fn():
    """The nonce supplied to popen env must be the same one passed to wait_for_api_fn."""
    seen = {}

    class _AlivePopen:
        pid = 42
        returncode = None
        def poll(self): return None  # alive

    def popen_factory(cmd, **kwargs):
        seen["env_nonce"] = kwargs.get("env", {}).get("PALLIUM_API_LAUNCH_TOKEN")
        return _AlivePopen()

    def wait_fn(host, port, *, expected_nonce=None, **kw):
        seen["wait_nonce"] = expected_nonce
        return True

    _start_api_with_retry(
        ["dummy"], "127.0.0.1", 19999,
        popen_factory=popen_factory,
        sleep_fn=lambda _: None,
        wait_for_api_fn=wait_fn,
        token_fn=lambda: "fixed-nonce-abc",
    )

    assert seen["env_nonce"] == "fixed-nonce-abc"
    assert seen["wait_nonce"] == "fixed-nonce-abc", (
        "wait_for_api must receive the same nonce that was injected into child env"
    )


def test_start_api_with_retry_kills_alive_unverified_proc(monkeypatch):
    """REGRESSION — when wait_for_api returns False but the process is still
    alive (e.g. foreign bind held the port for the whole probe window), the
    retry path must kill the proc rather than hand the supervisor an
    'alive but unverified' child that will never serve traffic."""

    killed = []

    class _AliveProc:
        def __init__(self): self.pid = 7
        def poll(self): return None  # never exits on its own

    procs = []
    def popen_factory(cmd, **kwargs):
        p = _AliveProc()
        procs.append(p)
        return p

    # wait_for_api always returns False (probe never verifies)
    def wait_fn(host, port, **kw): return False

    # Patch _kill_tree at module level so we can observe kill calls
    def fake_kill(process, *, force=False, **kwargs):
        killed.append((process.pid, force))

    monkeypatch.setattr("app.supervisor._kill_tree", fake_kill)

    _start_api_with_retry(
        ["dummy"], "127.0.0.1", 19999,
        popen_factory=popen_factory,
        sleep_fn=lambda _: None,
        wait_for_api_fn=wait_fn,
        token_fn=lambda: "tk",
    )

    assert killed == [(procs[0].pid, True)]
    assert len(procs) == 1


@pytest.mark.parametrize("scenario", ["slow_ready", "timeout", "foreign", "stopped", "dead"])
def test_startup_budget_preserves_real_probe_fencing(monkeypatch, caplog, scenario):
    from types import SimpleNamespace

    elapsed = [0.0]
    stop = SimpleNamespace(requested=False)
    nonce = "private-test-nonce"
    process = SimpleNamespace(pid=123, returncode=1 if scenario == "dead" else None)
    process.poll = lambda: process.returncode
    spawned, killed, budgets, durations = [], [], [], []

    class ProbeSocket:
        def __init__(self, *_args): pass
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def settimeout(self, _timeout): pass
        def connect(self, _address):
            if scenario == "timeout" or elapsed[0] < 45:
                raise ConnectionRefusedError

    def advance(delay):
        elapsed[0] += delay
        if scenario == "stopped":
            stop.requested = True

    def spawn(*_args, **_kwargs):
        elapsed[0] = 0
        spawned.append(process)
        return process

    def wait(host, port, **kwargs):
        budgets.append(kwargs["timeout"])
        started = elapsed[0]
        result = _wait_for_api(host, port, **kwargs, clock=lambda: elapsed[0], sleep_fn=advance)
        durations.append(elapsed[0] - started)
        return result

    monkeypatch.setattr("socket.socket", ProbeSocket)
    monkeypatch.setattr("app.supervisor._probe_initialized_health", lambda *_args, **_kwargs: scenario != "foreign")
    monkeypatch.setattr("app.supervisor._kill_tree", lambda proc, **_kw: killed.append(proc))
    caplog.set_level("INFO")
    result = _start_api_with_retry(
        ["unused"], "127.0.0.1", 19999, popen_factory=spawn,
        sleep_fn=lambda _delay: None, wait_for_api_fn=wait, stop=stop,
        token_fn=lambda: nonce,
    )
    assert budgets == [240.0] * (1 if scenario in {"slow_ready", "stopped"} else 5)
    assert nonce not in caplog.text
    if scenario == "slow_ready":
        assert result is process
        assert durations == [45.0]
        assert len(spawned) == 1 and killed == []
        assert "outcome=ready" in caplog.text
    else:
        assert result is None
        assert "outcome=unverified" in caplog.text
        assert len(spawned) == (5 if scenario == "dead" else 1)
        assert len(killed) == (0 if scenario == "dead" else len(spawned))
        if scenario in {"timeout", "foreign"}:
            assert durations == [240.0] * 5


@pytest.fixture
def managed_supervisor(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from app.config import AppConfig, SnapshotConfig
    from storage.sqlite import SQLiteStorageProvider

    main_database = f"sqlite:///{(tmp_path / 'main.db').resolve().as_posix()}"
    database = f"sqlite:///{(tmp_path / 'relay.db').resolve().as_posix()}"
    config = AppConfig(storage_backend="sqlite", sqlite_url=main_database, relay_sqlite_url=database,
                       snapshot=SnapshotConfig(enabled=False))
    assert config.resolved_relay_sqlite_url == database
    validated, closed = [], []
    validation = SimpleNamespace(close=lambda: closed.append(True))

    def open_existing(url):
        validated.append(url)
        assert url == database
        return validation

    monkeypatch.setattr(AppConfig, "from_env", staticmethod(lambda: config))
    monkeypatch.setattr(SQLiteStorageProvider, "open_relay_maintenance", staticmethod(open_existing))
    monkeypatch.setattr("app.supervisor._kill_tree", _fake_kill_fn)
    monkeypatch.setattr("app.supervisor._tcp_probe", lambda *_a: pytest.fail("unit test reached a native probe"))
    stop = SimpleNamespace(requested=False)
    _use_stop(monkeypatch, stop)
    return SimpleNamespace(database=database, config=config, validated=validated,
                           closed=closed, validation=validation, stop=stop)


@pytest.mark.parametrize("failure", ("configuration", "backend", "open", "close"))
def test_managed_supervisor_validation_failure_spawns_nothing(managed_supervisor, monkeypatch, capsys, failure):
    from dataclasses import replace
    from app.config import AppConfig
    from storage.sqlite import SQLiteStorageProvider

    context = managed_supervisor

    def fail(*_args, **_kwargs):
        raise ValueError("controlled-sensitive-validation-text")

    if failure == "configuration":
        monkeypatch.setattr(AppConfig, "from_env", staticmethod(fail))
    elif failure == "backend":
        monkeypatch.setattr(AppConfig, "from_env", staticmethod(lambda: replace(context.config, storage_backend="memory")))
    elif failure == "open":
        monkeypatch.setattr(SQLiteStorageProvider, "open_relay_maintenance", staticmethod(fail))
    else:
        monkeypatch.setattr(context.validation, "close", fail)
    spawned = []
    result = run_supervisor(
        ["--processors", "0", "--cleaners", "0", "--relay-expiry-cleaner"],
        popen_factory=lambda *_a, **_kw: spawned.append(True),
        sleep_fn=lambda _: None, clock=lambda: 0.0, kill_fn=_fake_kill_fn,
    )
    assert result == 1 and spawned == []
    output = capsys.readouterr()
    assert "controlled-sensitive-validation-text" not in output.out + output.err


@pytest.mark.parametrize("failure", ("launch", "immediate-exit"))
def test_managed_supervisor_cleaner_start_failure_prevents_api(managed_supervisor, failure, capsys):
    commands = []
    cleaner = FakePopen(poll_returns=[7])

    def spawn(command, **_kwargs):
        commands.append(command)
        assert "app.relay_expiry_cleaner" in command
        if failure == "launch":
            raise OSError("controlled-sensitive-launch-text")
        return cleaner

    result = run_supervisor(
        ["--processors", "0", "--cleaners", "0", "--relay-expiry-cleaner"],
        popen_factory=spawn, sleep_fn=lambda _: None, clock=lambda: 0.0,
        wait_for_api_fn=lambda *_a, **_kw: pytest.fail("API readiness reached after cleaner failure"),
        kill_fn=_fake_kill_fn,
    )
    assert result == 1 and len(commands) == 1
    assert commands[0][-2:] == ["--database-url", managed_supervisor.database]
    assert managed_supervisor.validated == [managed_supervisor.database]
    assert managed_supervisor.closed == [True]
    output = capsys.readouterr()
    assert "controlled-sensitive-launch-text" not in output.out + output.err


@pytest.mark.parametrize("outcome", ("failed-api", "cancel-before-api", "cancel-readiness"))
def test_managed_supervisor_failed_or_cancelled_api_closes_owned_cleaner(managed_supervisor, outcome):
    context = managed_supervisor
    cleaner, api = FakePopen(), []
    commands = []

    def spawn(command, **_kwargs):
        commands.append(command)
        if "app.relay_expiry_cleaner" in command:
            if outcome == "cancel-before-api":
                context.stop.requested = True
            return cleaner
        assert "serve" in command
        instance = FakePopen()
        api.append(instance)
        return instance

    def readiness(*_args, **_kwargs):
        if outcome == "cancel-readiness":
            context.stop.requested = True
        return False

    result = run_supervisor(
        ["--processors", "0", "--cleaners", "0", "--relay-expiry-cleaner"],
        popen_factory=spawn, sleep_fn=lambda _: None, clock=lambda: 0.0,
        wait_for_api_fn=readiness, kill_fn=_fake_kill_fn,
    )
    assert result == (1 if outcome == "failed-api" else 0)
    assert cleaner._terminated
    assert len(api) == (5 if outcome == "failed-api" else 0 if outcome == "cancel-before-api" else 1)
    assert all(process._killed for process in api)
    assert managed_supervisor.closed == [True]


@pytest.mark.parametrize("managed", (False, True))
def test_supervisor_api_restart_preserves_managed_setting_or_clears_inherited_setting(
    managed_supervisor, monkeypatch, managed,
):
    monkeypatch.setenv("PALLIUM_API_RELAY_EXPIRY_DATABASE_URL", "unrelated-inherited-setting")
    cleaner, api, settings = FakePopen(), [], []

    def spawn(command, **kwargs):
        if "app.relay_expiry_cleaner" in command:
            assert managed
            return cleaner
        assert "serve" in command
        settings.append(kwargs["env"].get("PALLIUM_API_RELAY_EXPIRY_DATABASE_URL"))
        process = FakePopen(poll_returns=[1] if not api else [])
        api.append(process)
        return process

    bounded_stop = _counter_stop(4)
    arguments = ["--processors", "0", "--cleaners", "0"]
    if managed:
        arguments.append("--relay-expiry-cleaner")
    result = run_supervisor(
        arguments, popen_factory=spawn, sleep_fn=lambda _: None,
        wait_for_api_fn=lambda *_a, **_kw: True, clock=lambda: 0.0,
        should_stop=lambda: len(api) >= 2 or bounded_stop(), kill_fn=_fake_kill_fn,
    )
    assert result == 0 and len(api) == 2
    assert settings == [managed_supervisor.database if managed else None] * 2
    assert managed_supervisor.validated == ([managed_supervisor.database] if managed else [])
    assert managed_supervisor.closed == ([True] if managed else [])
    assert api[-1]._terminated
    if managed:
        assert cleaner._terminated


def test_managed_supervisor_cleaner_restart_budget_shuts_down_owned_group(managed_supervisor):
    cleaner, api = [], []

    def spawn(command, **_kwargs):
        if "app.relay_expiry_cleaner" in command:
            process = FakePopen(poll_returns=[None, 7] if not cleaner else [7])
            cleaner.append(process)
            return process
        assert "serve" in command
        process = FakePopen()
        api.append(process)
        return process

    result = run_supervisor(
        ["--processors", "0", "--cleaners", "0", "--relay-expiry-cleaner"],
        popen_factory=spawn, sleep_fn=lambda _: None, clock=lambda: 0.0,
        wait_for_api_fn=lambda *_a, **_kw: True,
        should_stop=_counter_stop(_MAX_RAPID_RESTARTS + 2), kill_fn=_fake_kill_fn,
    )
    assert result == 7
    assert len(cleaner) == _MAX_RAPID_RESTARTS + 1
    assert len(api) == 1 and api[0]._terminated
    assert managed_supervisor.closed == [True]


def test_managed_supervisor_restores_missing_database_pair_before_children(tmp_path, monkeypatch):
    """Entrypoint/storage integration; only child and readiness/stop seams are fake."""
    from pathlib import Path
    from types import SimpleNamespace

    from app.config import AppConfig
    from app.snapshot import create_snapshot, resolve_live_db_paths
    from core.models import SourceItem
    from storage.sqlite import SQLiteStorageProvider

    main = tmp_path / "main-東京.db"
    relay = tmp_path / "relay-東京.db"
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()
    main_url = f"sqlite:///{main.resolve().as_posix()}"
    relay_url = f"sqlite:///{relay.resolve().as_posix()}"
    for key, value in {
        "PALLIUM_STORAGE_BACKEND": "sqlite",
        "PALLIUM_SQLITE_URL": main_url,
        "PALLIUM_RELAY_SQLITE_URL": relay_url,
        "PALLIUM_SNAPSHOT_ENABLED": "true",
        "PALLIUM_SNAPSHOT_PATH": str(snapshots),
    }.items():
        monkeypatch.setenv(key, value)
    config = AppConfig.from_env()
    assert config.resolved_relay_sqlite_url == relay_url
    assert config.snapshot.enabled and config.snapshot.snapshot_path == str(snapshots)
    live_paths = resolve_live_db_paths(config)
    source = SourceItem(source_type="test", source_id="snapshot-source", content_type="text",
                        content="paired recovery 東京", container_ref="snapshot-container")
    storage = SQLiteStorageProvider(main_url, relay_database_url=relay_url)
    try:
        storage.create_source_item(source)
        session = storage.relay_turn(
            runtime="codex", session_ref="snapshot-session", container_ref="snapshot-container",
            title="paired recovery 東京", max_chars=1000, max_messages=1, lease_seconds=60,
        )["session"]
        manifest = create_snapshot(live_paths, snapshots, pages_per_step=-1, sleep_between=0)
        assert manifest is not None and manifest.is_file()
    finally:
        storage.close()
    generation = _json.loads(manifest.read_text(encoding="utf-8"))["generation"]
    snapshot_bytes = {
        role: (snapshots / f"pallium-{generation}-{role}.db").read_bytes()
        for role in live_paths
    }
    for path in (main, relay):
        path.unlink()
        Path(f"{path}-wal").unlink(missing_ok=True)
        Path(f"{path}-shm").unlink(missing_ok=True)
    assert not main.exists() and not relay.exists()

    stop = SimpleNamespace(requested=False)
    _use_stop(monkeypatch, stop)
    commands, processes, settings = [], [], []

    def spawn(command, **kwargs):
        if not commands:
            # Both files must already be the real restored pair before ANY child.
            for role, path in live_paths.items():
                assert Path(path).is_file()
                assert Path(path).read_bytes() == snapshot_bytes[role]
        commands.append(command)
        if "serve" in command:
            settings.append(kwargs["env"].get("PALLIUM_API_RELAY_EXPIRY_DATABASE_URL"))
        process = FakePopen()
        processes.append(process)
        return process

    def ready_then_stop(*_args, **_kwargs):
        stop.requested = True
        return True

    # Do not substitute restore_snapshot, maintenance open/close, or schema validation.
    result = run_supervisor(
        ["--processors", "0", "--cleaners", "0", "--relay-expiry-cleaner"],
        popen_factory=spawn, wait_for_api_fn=ready_then_stop,
        should_stop=lambda: True, kill_fn=_fake_kill_fn,
        sleep_fn=lambda _: pytest.fail("successful startup must not retry or poll"),
    )
    assert result == 0
    assert len(commands) == 2
    assert commands[0][1:] == ["-m", "app.relay_expiry_cleaner", "--database-url", relay_url]
    assert commands[1][1:4] == ["-m", "app.run", "serve"]
    assert settings == [relay_url]
    assert stop.requested and all(process._terminated for process in processes)

    # Read Relay before the regular provider can initialize either restored schema.
    maintenance = SQLiteStorageProvider.open_relay_maintenance(relay_url)
    try:
        assert maintenance.relay_session_scope_by_endpoint(session["endpoint_id"]) == {
            "runtime": "codex", "session_ref": "snapshot-session",
            "container_ref": "snapshot-container",
        }
    finally:
        maintenance.close()
    restored = SQLiteStorageProvider(main_url, relay_database_url=relay_url)
    try:
        item = restored.get_source_item(source.id)
        assert (item.id, item.source_id, item.content, item.container_ref) == (
            source.id, source.source_id, source.content, source.container_ref,
        )
    finally:
        restored.close()


@pytest.mark.parametrize("failure", (
    "empty-snapshot-directory",
    "partial-live-pair",
    "corrupt-committed-snapshot",
    "incomplete-committed-pair",
    "pair-without-manifest",
    "relay-schema-invalid-snapshot",
))
def test_managed_supervisor_recovery_refuses_invalid_pairs_before_children(
    tmp_path, monkeypatch, capsys, failure,
):
    """Caller-entrypoint/storage negatives, not subprocess or native-host E2E."""
    import sqlite3
    from pathlib import Path

    from app.config import AppConfig
    from app.snapshot import create_snapshot, resolve_live_db_paths
    from core.models import SourceItem
    from storage.sqlite import SQLiteStorageProvider

    main, relay = tmp_path / "main-東京.db", tmp_path / "relay-東京.db"
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()
    main_url = f"sqlite:///{main.resolve().as_posix()}"
    relay_url = f"sqlite:///{relay.resolve().as_posix()}"
    for key, value in {
        "PALLIUM_STORAGE_BACKEND": "sqlite",
        "PALLIUM_SQLITE_URL": main_url,
        "PALLIUM_RELAY_SQLITE_URL": relay_url,
        "PALLIUM_SNAPSHOT_ENABLED": "true",
        "PALLIUM_SNAPSHOT_PATH": str(snapshots),
    }.items():
        monkeypatch.setenv(key, value)
    config = AppConfig.from_env()
    assert config.resolved_relay_sqlite_url == relay_url
    assert config.snapshot.enabled and config.snapshot.snapshot_path == str(snapshots)
    live_paths = resolve_live_db_paths(config)
    storage = SQLiteStorageProvider(main_url, relay_database_url=relay_url)
    try:
        storage.create_source_item(SourceItem(
            source_type="test", source_id="recovery-source", content_type="text",
            content="paired refusal 東京", container_ref="recovery-container",
        ))
        storage.relay_turn(
            runtime="codex", session_ref="recovery-session", container_ref="recovery-container",
            title="paired refusal 東京", max_chars=1000, max_messages=1, lease_seconds=60,
        )
    finally:
        storage.close()

    if failure == "relay-schema-invalid-snapshot":
        # Replace only our closed Relay file, before the native snapshot backup.
        for suffix in ("", "-wal", "-shm"):
            Path(f"{relay}{suffix}").unlink(missing_ok=True)
        connection = sqlite3.connect(str(relay))
        try:
            connection.execute("CREATE TABLE unrelated (value TEXT)")
            connection.commit()
            assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)
            assert connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [
                ("unrelated",),
            ]
        finally:
            connection.close()

    if failure != "empty-snapshot-directory":
        manifest = create_snapshot(live_paths, snapshots, pages_per_step=-1, sleep_between=0)
        assert manifest is not None and manifest.is_file()
        generation = _json.loads(manifest.read_text(encoding="utf-8"))["generation"]
        pair = {role: snapshots / f"pallium-{generation}-{role}.db" for role in live_paths}
        assert all(path.is_file() for path in pair.values())
        if failure == "corrupt-committed-snapshot":
            pair["relay"].write_bytes(b"not a SQLite database")
        elif failure == "incomplete-committed-pair":
            pair["relay"].unlink()
        elif failure == "pair-without-manifest":
            manifest.unlink()
    snapshot_bytes = {path.name: path.read_bytes() for path in snapshots.iterdir()}
    main_before = main.read_bytes()
    for path in (main, relay):
        if failure == "partial-live-pair" and path == main:
            continue
        for suffix in ("", "-wal", "-shm"):
            Path(f"{path}{suffix}").unlink(missing_ok=True)
    assert main.exists() == (failure == "partial-live-pair")
    assert not relay.exists()

    result = run_supervisor(
        ["--processors", "0", "--cleaners", "0", "--relay-expiry-cleaner"],
        popen_factory=lambda *_a, **_kw: pytest.fail("child launch reached after invalid recovery"),
        wait_for_api_fn=lambda *_a, **_kw: pytest.fail("readiness reached after invalid recovery"),
        sleep_fn=lambda _: pytest.fail("invalid recovery must not retry or poll"),
        kill_fn=lambda *_a, **_kw: pytest.fail("invalid recovery must own no child"),
    )
    assert result == 1
    output = capsys.readouterr()
    if failure == "partial-live-pair":
        assert "snapshot restore failed: partial live database pair; refusing snapshot restore" in output.err
        assert main.read_bytes() == main_before
        assert not relay.exists()
    elif failure == "relay-schema-invalid-snapshot":
        assert "managed Relay expiry validation failed error_type=RuntimeError" in output.err
        for role, path in live_paths.items():
            assert Path(path).read_bytes() == snapshot_bytes[pair[role].name]
    else:
        assert "managed Relay expiry validation failed error_type=ValueError" in output.err
        assert not main.exists() and not relay.exists()
    # No initialization, migration, partial publication or leftover restore staging.
    for path in (main, relay):
        for suffix in ("-wal", "-shm", ".restore.tmp"):
            assert not Path(f"{path}{suffix}").exists()
    assert {path.name: path.read_bytes() for path in snapshots.iterdir()} == snapshot_bytes


def test_api_start_budget_covers_a_cold_host_startup():
    """2026-12-08 incident: cold-boot launches needed ~115-200 s, so a 120 s budget killed
    three live, progressing launches in a row and nearly exhausted every attempt."""
    from app.supervisor import _API_START_TIMEOUT_SECONDS
    assert _API_START_TIMEOUT_SECONDS >= 240
