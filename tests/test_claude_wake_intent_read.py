"""One read decides whether a registration is waiting. Only a missing file is absent."""
from __future__ import annotations

import errno
import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from app.claude_wake import recover_claude_registration_intents
from tests.test_claude_wake_saved_move import (  # noqa: F401 - pytest fixtures
    A, SID, _lose_the_confirmation, _newer, _post, _slot, _state, _woken, fail, harness, live,
)


def _file_check_fails(patch, path):
    """Windows can refuse a file's metadata for a moment, and Path.exists() then says that there is none."""
    stat = Path.stat

    def refuse(self, **options):
        if self == path:
            raise OSError(errno.EBADF, "not ready")
        return stat(self, **options)

    patch.setattr(Path, "stat", refuse)


ABSENT, REFUSED = object(), object()


@pytest.mark.parametrize("content", [ABSENT, "{}", "{broken", "[]", REFUSED],
                         ids=["absent", "empty object", "malformed", "not an object", "unreadable"])
@pytest.mark.parametrize("kind", ["register", "close of an admission", "guarded close of an admission", "plain close"])
def test_one_read_decides_what_is_waiting(live, monkeypatch, kind, content) -> None:  # noqa: F811
    common, path = live.common, _slot(live)
    payload = {"runtime": "claude-code", "session_ref": SID, "container_ref": A, "intent_id": "new"}
    payload |= {"idle": True} if kind == "register" else {"closed": True}
    if "admission" in kind:
        payload["expected_admission_id"] = "an-admission"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    before = None if content is ABSENT else "{}" if content is REFUSED else content
    if before is not None:
        path.write_text(before, encoding="utf-8")
    looks, stat, real_open = [], Path.stat, common["_open_atomic_state_file"]

    @contextmanager
    def opened(target):
        if target == path:
            looks.append("read")
            if content is REFUSED:
                raise PermissionError(errno.EACCES, "in use")
        with real_open(target) as stream:
            yield stream

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", lambda self, **k: (looks.append("check") if self == path else None, stat(self, **k))[1])
        patch.setitem(common, "_open_atomic_state_file", opened)
        options = {"guard": lambda _target: True} if kind.startswith("guarded") else {}
        wrote = common["_write_wake_intent"](payload, **options)

    assert looks == ([] if kind == "plain close" else ["read"])
    assert wrote is (kind == "plain close" or content is ABSENT or (kind == "register" and content == "{}"))
    assert path.read_text(encoding="utf-8") == (json.dumps(payload, separators=(",", ":")) if wrote else before)


def test_a_window_without_credentials_keeps_the_newer_windows_registration(live, fail, monkeypatch) -> None:  # noqa: F811
    h = live
    h.turn()
    h.end()
    _newer(h, monkeypatch, "idle", consumed=False)
    waiting = _slot(h).read_bytes()
    with monkeypatch.context() as patch:
        patch.delenv("CLAUDE_CODE_MESSAGING_TOKEN")
        _file_check_fails(patch, _slot(h))
        h.end()
    assert _slot(h).read_bytes() == waiting
    recover_claude_registration_intents(h.registry, h.relay)
    row, = h.registry._registrations.values()
    assert (row.socket_path, row.state) == ("newer-socket", "busy"), "a replayed idle waits for the window's own turn"
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "newer-socket")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "newer-token")
    h.end()
    _post(h, h.home, A, "mail-1")
    h.sweep()
    h.sweep()
    assert len(h.frames) == 1 and h.turn(h.frames[-1]).count("mail-1") == 1 and h.turn().count("mail-1") == 0
    assert h.deliveries() == [("delivered", 1, A)]


def test_the_next_prompt_keeps_a_waiting_wake_confirmation(live, fail, monkeypatch) -> None:  # noqa: F811
    h = live
    _woken(h, fail)
    _lose_the_confirmation(h, monkeypatch)
    waiting = _slot(h).read_bytes()
    with monkeypatch.context() as patch:
        _file_check_fails(patch, _slot(h))
        h.turn()
    assert _slot(h).read_bytes() == waiting
    recover_claude_registration_intents(h.registry, h.relay)
    assert _state(h.registry, A) == "busy" and not _slot(h).exists()
    h.end()
    _post(h, h.home, A, "mail-2")
    h.sweep()
    h.sweep()
    assert len(h.frames) == 2 and h.turn(h.frames[-1]).count("mail-2") == 1 and h.turn().count("mail-2") == 0
    assert h.deliveries() == [("delivered", 1, A)] * 2
