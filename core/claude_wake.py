"""Trusted-local Claude Code wake capability registry."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
import json
import hashlib
import hmac
import uuid
import logging
import math
import os
import re
from pathlib import Path
import secrets
import sys
import threading
import time
from typing import Callable
import unicodedata

from core.relay_activation import ActivationAttemptResult

RUNTIME = "claude-code"
TTL_SECONDS = 900  # Compatibility only for memory-only test registries.
MAX_REGISTRATIONS = 256
MAX_RUNTIME_CHARS = 32
MAX_SESSION_CHARS = 512
MAX_CONTAINER_CHARS = 512
MAX_SOCKET_CHARS = 4096
MAX_TOKEN_CHARS = 8192
_ENDPOINT_RE = re.compile(r"^relay-session-[0-9a-f]{32}$")
_FRAME_ID_RE = re.compile(r"[0-9a-f]{32}")
# The mod's ordered frames: 4 hex digits of generation, 8 of wake, neither zero, then an "8".
# Earlier mods sent a random UUID, which always has a "4" there.
_ORDERED_FRAME_RE = re.compile(r"(?!0{4})[0-9a-f]{4}(?!0{8})[0-9a-f]{8}8[0-9a-f]{19}")


def _spent(frame_id: str, last: str | None) -> bool:
    """Whether this enrollment's last granted frame rules this one out for a new grant."""
    if last is None or not _ORDERED_FRAME_RE.fullmatch(last):
        return frame_id == last
    return not _ORDERED_FRAME_RE.fullmatch(frame_id) or frame_id[:12] <= last[:12]
# Reader-first rollout: this stage reads and enforces tagged frames but never creates them,
# so a later tag-writing stage can always roll back to a reader that keeps their fences.
_WRITE_FRAME_TAGS = True
logger = logging.getLogger(__name__)


@contextmanager
def _open_atomic_state_file(path: Path):
    """Let atomic replacement proceed while an existing read snapshot is open."""
    name = os.fspath(path)
    if "\x00" in name:
        raise ValueError("embedded null character")
    if os.name != "nt":
        with path.open("r", encoding="utf-8") as source:
            yield source
        return
    import ctypes
    from ctypes import wintypes
    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                           wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    # GENERIC_READ, FILE_SHARE_READ|WRITE|DELETE, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL.
    handle = create_file(name, 0x80000000, 7, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        close_handle(handle)
        raise
    try:
        with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as source:
            yield source
    finally:
        os.close(fd)


def _replace_atomic_state_file(source: Path, destination: Path) -> None:
    source_name, destination_name = os.fspath(source), os.fspath(destination)
    if "\x00" in source_name or "\x00" in destination_name:
        raise ValueError("embedded null character")
    if os.name != "nt":
        os.replace(source_name, destination_name)
        return
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                           wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    rename = kernel32.SetFileInformationByHandle
    rename.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    rename.restype = wintypes.BOOL

    class RenameInfo(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("RootDirectory", wintypes.HANDLE),
                    ("FileNameLength", wintypes.DWORD), ("FileName", wintypes.WCHAR * 1)]

    filename = os.path.abspath(destination_name).encode("utf-16-le", "surrogatepass")
    buffer = ctypes.create_string_buffer(ctypes.sizeof(RenameInfo) + len(filename) + 2)
    info = ctypes.cast(buffer, ctypes.POINTER(RenameInfo)).contents
    info.Flags = 3  # REPLACE_IF_EXISTS | POSIX_SEMANTICS.
    info.RootDirectory = None
    info.FileNameLength = len(filename)
    ctypes.memmove(ctypes.addressof(buffer) + RenameInfo.FileName.offset, filename, len(filename))
    # DELETE, shared read/write/delete, OPEN_EXISTING, OPEN_REPARSE_POINT.
    handle = create_file(source_name, 0x10000, 7, None, 3, 0x200080, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    fallback = False
    try:
        if not rename(handle, 22, buffer, len(buffer)):
            error = ctypes.get_last_error()
            if error in {1, 50, 87}:
                fallback = True
            else:
                raise ctypes.WinError(error)
    finally:
        if not close_handle(handle):
            raise ctypes.WinError(ctypes.get_last_error())
    if fallback:
        os.replace(source_name, destination_name)


@dataclass(frozen=True)
class _Registration:
    runtime: str
    session_ref: str
    container_ref: str
    socket_path: str = field(repr=False)
    token: str = field(repr=False)
    generation: int = 0
    expires_at: float = float("inf")
    idle: bool = False
    state: str = "busy"
    delivery_id: str | None = None
    attempted_at: float | None = None
    recipient_endpoint_id: str | None = None
    admission_id: str | None = None
    # Idle authority: the exact Relay endpoint and scope generation this row may wake.
    bound_endpoint_id: str | None = None
    bound_scope_generation: int | None = None
    # Exact native frame identity and the host endpoint it was written to,
    # persisted before the write; None = untagged legacy.
    frame_id: str | None = None
    frame_socket: str | None = field(default=None, repr=False)
    # Reservation authority the frame was written under: exact endpoint and scope generation.
    frame_endpoint: str | None = None
    frame_generation: int | None = None
    # The enrollment that was granted this frame. Only it may ask for the frame again.
    frame_consumer: str | None = None
    # The host profile. Rows written before profiles were recorded have none.
    session_namespace: str | None = None


Transport = Callable[[str, str], object]


_SCOPE = ("runtime", "session_ref", "container_ref", "session_namespace")


def _key(
    runtime: str, session_ref: str, container_ref: str, session_namespace: str | None = None,
) -> tuple[str, ...]:
    return (runtime, session_ref, container_ref) + (() if session_namespace is None else (session_namespace,))


def _key_of(row: _Registration) -> tuple[str, ...]:
    return _key(row.runtime, row.session_ref, row.container_ref, row.session_namespace)


def _process(registration: _Registration) -> tuple[str, str, str]:
    return registration.session_ref, registration.socket_path, _token_sha256(registration.token)


def _revocation_file(runtime: str, session_ref: str, container_ref: str, admission_id: str) -> str:
    identity = json.dumps([runtime, session_ref, container_ref, admission_id], ensure_ascii=False, separators=(",", ":"))
    return "revoke-" + hashlib.sha256(identity.encode("utf-8")).hexdigest() + ".json"


_CONSUMER_ID_RE = re.compile(r"[0-9a-f]{64}")
_NAMESPACE_RE = re.compile(r"[0-9a-f]{64}")
_SIGNAL_CONTENT = b"pallium wake signal\n"


def consumer_id(key: str) -> str:
    """Public name of one enrollment. It reveals nothing about the key."""
    return hashlib.sha256(key.encode("ascii")).hexdigest()


def consumer_mac(key: str, *parts: str) -> str:
    """Proof, in either direction, by someone holding this enrollment's key."""
    return hmac.new(key.encode("ascii"), ":".join(parts).encode("utf-8"), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class _Consumer:
    """One mod instance, bound to the credentials its process had when it enrolled."""
    session_ref: str
    socket_path: str = field(repr=False)
    token_sha256: str = field(repr=False)
    key: str = field(repr=False)
    frame_id: str | None = None  # The last frame granted to this enrollment, and to no other.


def _token_sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _valid(value: object, maximum: int) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and len(value) <= maximum
        and not any(unicodedata.category(char) == "Cc" for char in value)
    )



def _safe_session_file(*scope: str) -> str:
    import hashlib
    identity = json.dumps(
        list(scope),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(identity.encode("utf-8")).hexdigest() + ".json"


def _acquire_intent_lock(path: Path):
    """Acquire the exact intent's persistent cross-process lock briefly.

    The 100 ms budget bounds waiting on a held lock only: a slow file open (cold
    disk, scanner) must never refuse a registration that was never contended.
    """
    lock_file = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = open(path.with_suffix(".lock"), "a+b")
        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write(b"0")
            lock_file.flush()
        deadline = time.monotonic() + 0.1
        while True:
            try:
                lock_file.seek(0)
                if sys.platform == "win32":
                    import msvcrt
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return lock_file
            except OSError:
                time.sleep(min(0.01, max(0.0, deadline - time.monotonic())))
                if time.monotonic() >= deadline:  # never retry past the bound, even after an oversleep
                    lock_file.close()
                    return None
    except OSError:
        if lock_file is not None:
            try:
                lock_file.close()
            except OSError:
                pass
        return None


def _release_intent_lock(lock_file) -> None:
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


def _valid_namespace(value: object) -> bool:
    return isinstance(value, str) and _NAMESPACE_RE.fullmatch(value) is not None


class ClaudeWakeRegistry:
    """Exact-scope capability state; persistence is trusted-local and fail closed."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic, wall_clock: Callable[[], float] = time.time, state_dir: Path | None = None) -> None:
        self._clock = clock
        self._wall_clock = wall_clock
        self._lock = threading.RLock()
        self._generation = 0
        self._registrations: dict[tuple[str, ...], _Registration] = {}
        self._state_dir = state_dir
        self._canonical = state_dir / "capabilities.json" if state_dir else None
        self._intents = state_dir / "intents" if state_dir else None
        self._unusable = state_dir / "store-unusable" if state_dir else None
        self._rehydration_refused = False
        self._durability_degraded = False
        self._reconcile_signal: Callable[[], None] | None = None
        # Exact idle intent progress, in memory only (never idle proof): scope key ->
        # (intent_id, stage). Stages: replay-persisted/replay-completed for a replayed
        # (unconfirmed) idle, live-applied/live-completed for a live idle registration.
        self._handled: dict[tuple[str, ...], tuple[str, str]] = {}
        # Processes whose own mod takes wakes: they get a file signal, never a peer frame.
        self._set_consumers({})
        if state_dir is not None:
            self._load()
            if not self._rehydration_refused:
                self._prune_signals_locked()

    def register(
        self,
        *,
        runtime: str,
        session_ref: str,
        container_ref: str,
        socket_path: str,
        token: str,
        idle: bool = False,
        intent_id: str | None = None,
        complete_registration: Callable[..., bool | None] | None = None,
        replayed: bool = False,
        bound_endpoint_id: str | None = None,
        bound_scope_generation: int | None = None,
        verify_binding: Callable[..., bool | None] | None = None,
        frame_id: str | None = None,
        consumer_key: str | None = None,
        session_namespace: str | None = None,
        after_generation: int | None = None,
        on_applied: Callable[[int], object] | None = None,
    ) -> bool | None:
        """Admit safety state, then consume intent only after completion (False defers).

        ``replayed`` marks an intent recovered from disk. A replayed idle is not live
        evidence: it is applied busy and kept, so only its own live request can confirm idle.
        A None result means the binding lookup failed before any registration mutation.
        ``consumer_key`` enrolls the process's own mod with this exact registration, so an
        older or delayed request can never enroll over a newer one.
        ``on_applied`` gets a busy row's new generation. An idle that names it as ``after_generation``
        applies only while the window is still busy with exactly that registration.
        """
        if not isinstance(idle, bool) or not self._valid_registration(
            runtime, session_ref, container_ref, socket_path, token
        ):
            raise ValueError("invalid registration")
        # A frame on idle is the woken prompt's own Stop: admission and idle in one transition.
        if frame_id is not None and (not isinstance(frame_id, str) or not _FRAME_ID_RE.fullmatch(frame_id)):
            raise ValueError("invalid registration")
        if self._state_dir is not None and not _valid(intent_id, 128):
            raise ValueError("invalid registration")
        bound = bound_endpoint_id is not None or bound_scope_generation is not None
        # Admission proves only the binding the request itself carries, never an inherited one.
        admission_binding = (bound_endpoint_id, bound_scope_generation) if bound else None
        if bound and not (
            isinstance(bound_endpoint_id, str) and _ENDPOINT_RE.fullmatch(bound_endpoint_id)
            and type(bound_scope_generation) is int and bound_scope_generation >= 0
        ):
            raise ValueError("invalid registration")
        if consumer_key is not None and (
            not isinstance(consumer_key, str) or not _CONSUMER_ID_RE.fullmatch(consumer_key)
            or self._state_dir is None or not bound or idle or frame_id is not None
        ):
            raise ValueError("invalid registration")
        if session_namespace is not None and not (bound and _valid_namespace(session_namespace)):
            raise ValueError("invalid registration")
        if after_generation is not None and not (idle and type(after_generation) is int and after_generation > 0):
            raise ValueError("invalid registration")
        key = _key(runtime, session_ref, container_ref, session_namespace)
        scope = dict(zip(_SCOPE, key))
        with self._lock, self._scoped_intent_lock(*key) as acquired:
            if not acquired:
                return False
            if self._rehydration_refused:
                return False
            if self._state_dir is None:
                now = self._clock()
                self._registrations = {
                    current_key: current for current_key, current in self._registrations.items()
                    if current.expires_at > now
                }
            if self._state_dir is not None:
                intent = self._read_intent_locked(*key)
                # Compare-before-apply: a delayed request can never replace newer state.
                if intent is None or intent.get("intent_id") != intent_id or not self._intent_matches(intent, runtime, session_ref, container_ref, socket_path, token, idle, frame_id) or (
                    intent.get("bound_endpoint_id") != bound_endpoint_id
                    or intent.get("bound_scope_generation") != bound_scope_generation
                    or intent.get("consumer_key") != consumer_key
                    or intent.get("session_namespace") != session_namespace
                    or intent.get("after_generation") != after_generation
                ):
                    return False
            if bound:
                verified = verify_binding(
                    **scope, endpoint_id=bound_endpoint_id, scope_generation=bound_scope_generation,
                ) if verify_binding is not None else False
                if verified is None:
                    return None
                if verified is not True:
                    # A stale binding can never become valid: retire it, arm nothing.
                    self._delete_intent_locked(*key, expected_intent_id=intent_id)
                    return False
            old = [
                (other, row) for other, row in self._registrations.items() if session_namespace is not None
                # Moved away and back, the row keeps its key, but its wake is of an earlier generation.
                and (other != key or row.frame_generation not in (None, bound_scope_generation))
                and (row.runtime, row.session_ref) == key[:2]
                and bound_endpoint_id in (row.bound_endpoint_id, row.recipient_endpoint_id)
            ]
            if old:
                # One mailbox has one row. It takes the binding just verified, and keeps its enrollment and a
                # wake still on its way: dropped, a second wake would go out beside that one.
                moved = {other: row for other, row in self._registrations.items() if other not in dict(old)}
                row = next((row for _, row in old if row.state == "wake_inflight"), old[0][1])
                moved.setdefault(key, replace(
                    row, container_ref=container_ref, session_namespace=session_namespace,
                    bound_endpoint_id=bound_endpoint_id, bound_scope_generation=bound_scope_generation,
                    frame_generation=None if row.frame_generation is None else bound_scope_generation,
                ))
                if not self._write_canonical_locked(moved):
                    return False
                self._registrations = moved
            if self._state_dir is not None:
                if key not in self._registrations:
                    # A replayed idle never evicts: retained intents would evict each other forever.
                    if replayed and idle and len(self._registrations) >= MAX_REGISTRATIONS:
                        return False
                    if not self._ensure_capacity_locked():
                        return False
            elif key not in self._registrations and len(self._registrations) >= MAX_REGISTRATIONS:
                raise ValueError("registration capacity reached")
            tracked = self._state_dir is not None and idle
            entry = self._handled.get(key) if tracked else None
            stage = entry[1] if entry is not None and entry[0] == intent_id else None
            if stage == "live-completed" or (replayed and stage == "replay-completed"):
                return True  # Exact duplicate: no write, activation or unlink.
            if stage == "live-applied" or (replayed and stage == "replay-persisted"):
                # Idle (or busy) is already persisted; finish only the activation.
                if complete_registration is not None and complete_registration(**scope) is False:
                    return False
                if stage == "live-applied":
                    self._delete_intent_locked(*key, expected_intent_id=intent_id)
                    self._handled[key] = (intent_id, "live-completed")
                    self.signal_reconcile()
                else:
                    self._handled[key] = (intent_id, "replay-completed")
                return True
            unconfirmed = tracked and replayed
            existing = self._registrations.get(key)
            if after_generation is not None:
                # Decided under the lock every busy takes, also the one that a Relay turn sets by itself.
                if existing is None or (
                    existing.state, existing.generation, existing.socket_path, existing.token,
                    existing.bound_endpoint_id, existing.bound_scope_generation,
                ) != ("busy", after_generation, socket_path, token, bound_endpoint_id, bound_scope_generation):
                    self._delete_intent_locked(*key, expected_intent_id=intent_id)
                    return False
                if replayed:
                    return True  # Still busy and still its own: only the live request makes it idle.
            if not bound and existing is not None and existing.bound_endpoint_id is not None:
                # An unbound writer never strips a binding; dispatch still enforces it.
                bound_endpoint_id = existing.bound_endpoint_id
                bound_scope_generation = existing.bound_scope_generation
            # A random step: an old turn may still name a registration that no saved row shows. Counting on
            # from the saved rows after a restart then practically never gives its number again.
            self._generation += 1 + secrets.randbits(64)
            # Native admission of this reservation's exact frame settles it to busy:
            # only a later Stop can make it idle again. Untagged/legacy frames stay fenced.
            admitted = (
                frame_id is not None and existing is not None and existing.state == "wake_inflight"
                and existing.frame_id == frame_id and existing.frame_socket == socket_path
                and admission_binding == (existing.frame_endpoint, existing.frame_generation)
            )
            # Reader-first stage: new admissions remain legacy; native transitions
            # preserve any modern ID already loaded from current durable state.
            registration = (
                replace(
                    existing, socket_path=socket_path, token=token,
                    generation=self._generation, admission_id=None,
                    expires_at=(float("inf") if self._state_dir else self._clock() + TTL_SECONDS),
                    bound_endpoint_id=bound_endpoint_id, bound_scope_generation=bound_scope_generation,
                )
                if existing is not None and existing.state == "wake_inflight" and not admitted
                else _Registration(
                    runtime=runtime, session_ref=session_ref, container_ref=container_ref,
                    socket_path=socket_path, token=token, generation=self._generation,
                    admission_id=None,
                    expires_at=(float("inf") if self._state_dir else self._clock() + TTL_SECONDS),
                    idle=idle and not unconfirmed,
                    state="idle" if idle and not unconfirmed else "busy",
                    bound_endpoint_id=bound_endpoint_id, bound_scope_generation=bound_scope_generation,
                    session_namespace=session_namespace,
                )
            )
            consumers = None
            if consumer_key is not None:
                name = consumer_id(consumer_key)
                consumers = {
                    other: item for other, item in self._consumers.items()
                    if other == name or (item.session_ref, item.socket_path) != (session_ref, socket_path)
                }
                if not self._create_signal(name):
                    # Busy and unenrolled is safe. The kept intent enrolls once a watch can exist.
                    consumers.pop(name, None)
                    settled = existing is not None and replace(registration, generation=existing.generation) == existing
                    if not (settled and consumers == self._consumers) and self._write_canonical_locked(
                        {**self._registrations, key: registration}, consumers,
                    ):
                        self._registrations[key] = registration
                        self._handled.pop(key, None)
                    return False
                consumers.setdefault(name, _Consumer(session_ref, socket_path, _token_sha256(token), consumer_key))
            if self._state_dir is not None and not self._write_canonical_locked(
                {**self._registrations, key: registration}, consumers,
            ):
                if consumer_key is not None and consumer_id(consumer_key) not in self._consumers:
                    self._remove_signal(consumer_id(consumer_key))
                if unconfirmed:
                    self._registrations[key] = registration  # Never wake on it; retry next pass.
                return False
            if self._state_dir is not None and not self._clear_unusable_locked():
                return False
            self._registrations[key] = registration
            if on_applied is not None and registration.state == "busy":
                on_applied(registration.generation)
            if tracked:
                self._handled[key] = (intent_id, "replay-persisted" if unconfirmed else "live-applied")
            else:
                self._handled.pop(key, None)
            if complete_registration is not None and complete_registration(**scope) is False:
                return False
            if unconfirmed:
                self._handled[key] = (intent_id, "replay-completed")
                return True  # Keep the intent for its own live request.
            if self._state_dir is not None:
                self._delete_intent_locked(*key, expected_intent_id=intent_id)
                if tracked:
                    self._handled[key] = (intent_id, "live-completed")
                self.signal_reconcile()
            return True

    def mark_busy(
        self, *, runtime: str, session_ref: str, container_ref: str, endpoint_id: str | None = None,
        generation: int | None = None,
    ) -> bool:
        """Fail closed immediately when a coordinator observes active Claude work.

        ``generation``: the caller's own busy registration. While that still holds, nothing changes.
        """
        with self._lock:
            registration = self._row_locked(runtime, session_ref, container_ref, endpoint_id)
            if registration is None:
                return False
            if registration.state == "wake_inflight" or (registration.state, registration.generation) == ("busy", generation):
                return True
            self._generation += 1
            busy = replace(registration, generation=self._generation, idle=False, state="busy", delivery_id=None, attempted_at=None, recipient_endpoint_id=None)
            key = _key_of(registration)
            if self._state_dir is None or self._write_canonical_locked({**self._registrations, key: busy}):
                self._registrations[key] = busy
                return True
            # A stale durable idle is unsafe after restart. Keep this process busy and fence rehydration.
            self._registrations[key] = busy
            self._rehydration_refused = True
            self._durability_degraded = not self._quarantine_or_mark_unusable_locked()
            return True

    def probe(
        self,
        *,
        runtime: str,
        session_ref: str,
        container_ref: str,
        transport: Transport | None,
        delivery_id: str | None = None,
        recipient_endpoint_id: str | None = None,
        still_pending: Callable[[], bool] | None = None,
        on_unreachable: Callable[[], None] | None = None,
    ) -> bool:
        return self.attempt(
            runtime=runtime, session_ref=session_ref, container_ref=container_ref,
            transport=transport, delivery_id=delivery_id,
            recipient_endpoint_id=recipient_endpoint_id,
            still_pending=still_pending, on_unreachable=on_unreachable,
        ).outcome == "accepted"

    def attempt(
        self,
        *,
        runtime: str,
        session_ref: str,
        container_ref: str,
        transport: Transport | None,
        delivery_id: str | None = None,
        recipient_endpoint_id: str | None = None,
        still_pending: Callable[[], bool] | None = None,
        on_unreachable: Callable[[], None] | None = None,
        recipient_scope_generation: int | None = None,
        consumer: tuple[str, str] | None = None,
        mail_settled: Callable[[str, str], bool] | None = None,
    ) -> ActivationAttemptResult:
        """Reserve and submit one wake.

        ``consumer`` is (consumer_id, frame_id) from the enrolled mod itself. It reserves
        that frame for the caller to submit, and replaces only the idle test: the host
        holds the prompt until its own turn ends. ``mail_settled`` (container, delivery) says
        whether an earlier wake has nothing left to announce, so it stops blocking this one.
        """
        if delivery_id is not None and (
            not _valid(delivery_id, 128)
            or not isinstance(recipient_endpoint_id, str)
            or not _ENDPOINT_RE.fullmatch(recipient_endpoint_id)
        ):
            return ActivationAttemptResult("deferred", "invalid_reservation")
        notify = False
        with self._lock:
            registration = self._row_locked(runtime, session_ref, container_ref, recipient_endpoint_id)
            enrolled = self._consumer_of(registration) if registration is not None else None
            if transport is None and consumer is None and not enrolled:
                return ActivationAttemptResult("deferred", "transport_unavailable", native_retry_safe=True)
            if registration is None:
                return ActivationAttemptResult("deferred", "not_eligible")
            if consumer is not None:
                if (
                    enrolled is None or enrolled != consumer[0]
                    or not _FRAME_ID_RE.fullmatch(consumer[1]) or type(recipient_scope_generation) is not int
                    or registration.bound_endpoint_id is None or registration.state == "unreachable"
                ):
                    return ActivationAttemptResult("deferred", "not_eligible")
            elif enrolled is not None:
                return ActivationAttemptResult(
                    "deferred", "consumer_signaled" if self._touch_signal(registration) else "consumer_signal_failed",
                    native_retry_safe=True,
                )
            elif not registration.idle:
                return ActivationAttemptResult("deferred", "not_eligible")
            if registration.bound_endpoint_id is not None and (
                registration.bound_endpoint_id != recipient_endpoint_id
                or registration.bound_scope_generation != recipient_scope_generation
            ):
                return ActivationAttemptResult("deferred", "not_eligible")
            # Only the take response was lost: the enrollment that got this frame asks again.
            repeated = consumer is not None and registration.frame_consumer == consumer[0] and registration.state == "wake_inflight" and (
                registration.delivery_id, registration.frame_id, registration.frame_socket,
                registration.frame_endpoint, registration.frame_generation,
            ) == (delivery_id, consumer[1], registration.socket_path, recipient_endpoint_id, recipient_scope_generation)
            if consumer is not None and not repeated and _spent(consumer[1], self._consumers[consumer[0]].frame_id):
                # A frame is granted once. A late duplicate must not reserve anything new.
                return ActivationAttemptResult("deferred", "reservation_exists")
            for current in self._registrations.values():
                if current.state != "wake_inflight" or repeated:
                    continue
                if consumer is not None and current.frame_id == consumer[1]:
                    return ActivationAttemptResult("deferred", "reservation_exists")
                same_endpoint = recipient_endpoint_id is not None and current.recipient_endpoint_id == recipient_endpoint_id
                legacy_same_session = current.recipient_endpoint_id is None and current.runtime == runtime and current.session_ref == session_ref
                if same_endpoint or legacy_same_session:
                    # No hook confirmed that wake. If its prompt is still queued, it reads the newer mail
                    # and the newer notice is the empty one, or the other way round.
                    try:
                        if (
                            consumer is not None and mail_settled is not None and current is registration
                            and current.delivery_id and current.frame_socket == registration.socket_path
                            and mail_settled(current.container_ref, current.delivery_id) is True
                        ):
                            continue
                    except Exception:
                        return ActivationAttemptResult("deferred", "pending_check_failed")
                    return ActivationAttemptResult("deferred", "reservation_exists")
            try:
                if still_pending is not None and still_pending() is not True:
                    return ActivationAttemptResult("deferred", "delivery_not_pending")
            except Exception:
                return ActivationAttemptResult("deferred", "pending_check_failed")
            if repeated:
                return ActivationAttemptResult("accepted", "consumer_taken")

            self._generation += 1
            # Only bound attempts carry an authority the admitting hook can prove.
            tagged = consumer is not None or (
                _WRITE_FRAME_TAGS and getattr(transport, "accepts_frame_id", False) is True
                and type(recipient_scope_generation) is int)
            consumed = replace(
                registration, generation=self._generation, idle=False,
                state="wake_inflight", delivery_id=delivery_id,
                attempted_at=self._wall_clock(),
                recipient_endpoint_id=recipient_endpoint_id,
                frame_id=(consumer[1] if consumer is not None else uuid.uuid4().hex) if tagged else None,
                frame_socket=registration.socket_path if tagged else None,
                frame_endpoint=recipient_endpoint_id if tagged else None,
                frame_generation=recipient_scope_generation if tagged else None,
                frame_consumer=consumer[0] if consumer is not None else None,
            )
            key = _key_of(registration)
            granted = None if consumer is None else {
                **self._consumers, consumer[0]: replace(self._consumers[consumer[0]], frame_id=consumer[1])}
            if self._state_dir is not None and not self._write_canonical_locked({**self._registrations, key: consumed}, granted):
                return ActivationAttemptResult("deferred", "reservation_write_failed")
            self._registrations[key] = consumed
            if consumer is not None:
                return ActivationAttemptResult("accepted", "consumer_taken")

            try:
                if tagged:
                    raw = transport(consumed.socket_path, consumed.token, frame_id=consumed.frame_id)
                else:
                    raw = transport(consumed.socket_path, consumed.token)
            except Exception:
                raw = ActivationAttemptResult("uncertain", "transport_exception", ("submission_attempted",))
            if isinstance(raw, ActivationAttemptResult):
                result = raw
            elif raw is True or raw == "accepted":
                result = ActivationAttemptResult("accepted", "transport_accepted", ("submission_attempted", "transport_accepted"))
            elif raw == "unreachable":
                result = ActivationAttemptResult("failed", "endpoint_missing", native_retry_safe=True, destination_health_update="unreachable")
            else:
                result = ActivationAttemptResult("uncertain", "transport_uncertain", ("submission_attempted",))

            if result.outcome in {"accepted", "uncertain"} or not result.native_retry_safe:
                return result
            updated = replace(
                consumed,
                idle=result.destination_health_update is None,
                state="unreachable" if result.destination_health_update == "unreachable" else "idle",
                delivery_id=None, attempted_at=None, recipient_endpoint_id=None,
                frame_id=None, frame_socket=None, frame_endpoint=None, frame_generation=None,
                frame_consumer=None,
            )
            if self._state_dir is not None and not self._write_canonical_locked({**self._registrations, key: updated}):
                self._rehydration_refused = True
                self._durability_degraded = not self._quarantine_or_mark_unusable_locked()
                return ActivationAttemptResult("uncertain", "safe_reset_write_failed", ("submission_attempted",))
            self._registrations[key] = updated
            notify = result.destination_health_update == "unreachable"

        if notify and on_unreachable is not None:
            try:
                on_unreachable()
            except Exception:
                pass
        return result

    def _set_consumers(self, consumers: dict[str, _Consumer]) -> None:
        self._consumers = consumers
        self._consumer_names = {(item.session_ref, item.socket_path): name for name, item in consumers.items()}

    def _consumer_of(self, registration: _Registration) -> str | None:
        # A new process, or a new token on the same inbox, is no longer this enrollment.
        name = self._consumer_names.get((registration.session_ref, registration.socket_path))
        if name is None or self._consumers[name].token_sha256 != _token_sha256(registration.token):
            return None
        return name

    @staticmethod
    def _valid_consumers(raw: object, rows: dict[tuple[str, ...], _Registration]) -> dict[str, _Consumer] | None:
        """Persisted enrollments, or None when any of them cannot be trusted."""
        if not isinstance(raw, dict):
            return None
        processes = {_process(row) for row in rows.values()} if raw else set()
        found: dict[str, _Consumer] = {}
        for name, item in raw.items():
            if not isinstance(item, dict) or set(item) != {"session_ref", "socket_path", "token_sha256", "key", "frame_id"}:
                return None
            if not all(isinstance(value, str) or (field_name == "frame_id" and value is None)
                       for field_name, value in item.items()):
                return None
            consumer = _Consumer(**item)
            if (
                not _CONSUMER_ID_RE.fullmatch(consumer.key) or consumer_id(consumer.key) != name
                or (consumer.frame_id is not None and not _FRAME_ID_RE.fullmatch(consumer.frame_id))
                or (consumer.session_ref, consumer.socket_path, consumer.token_sha256) not in processes
                or any((other.session_ref, other.socket_path) == (consumer.session_ref, consumer.socket_path)
                       for other in found.values())
            ):
                return None
            found[name] = consumer
        return found

    def _signal_path(self, name: str) -> Path:
        assert self._state_dir is not None
        # One directory per enrollment: a watch on one never sees a write meant for another.
        return self._state_dir / "signals" / name / "wake"

    @staticmethod
    def _is_link(path: Path) -> bool:
        return path.is_symlink() or path.is_junction()

    def _owns_signal(self, path: Path) -> bool:
        """Exactly the file this service writes, reached through no link."""
        try:
            return (
                bool(_CONSUMER_ID_RE.fullmatch(path.parent.name))
                and not any(self._is_link(item) for item in (path.parent.parent, path.parent, path))
                and path.is_file() and path.stat().st_size == len(_SIGNAL_CONTENT)
                and path.read_bytes() == _SIGNAL_CONTENT
            )
        except OSError:
            return False

    def _create_signal(self, name: str) -> bool:
        """An inert hint: nothing in it chooses an address, a credential or a prompt."""
        path = self._signal_path(name)
        if self._owns_signal(path):
            return True
        try:
            if self._is_link(path.parent.parent):
                return False
            path.parent.parent.mkdir(parents=True, exist_ok=True)
            try:
                path.parent.mkdir()
            except FileExistsError:  # Only an empty leftover is reused, never a link or another's files.
                if self._is_link(path.parent) or any(path.parent.iterdir()):
                    return False
            try:
                path.write_bytes(_SIGNAL_CONTENT)
                return True
            except OSError:
                path.unlink(missing_ok=True)
                path.parent.rmdir()
                return False
        except OSError:
            return False

    def _remove_signal(self, name: str) -> None:
        path = self._signal_path(name)
        try:
            if self._owns_signal(path) and [item.name for item in path.parent.iterdir()] == [path.name]:
                path.unlink()
                path.parent.rmdir()
        except OSError:
            pass  # Harmless leftover; the next service start retries.

    def _prune_signals_locked(self) -> None:
        assert self._state_dir is not None
        try:
            names = [item.name for item in (self._state_dir / "signals").iterdir()]
        except OSError:
            return
        for name in names:
            if name not in self._consumers:
                self._remove_signal(name)

    def _touch_signal(self, registration: _Registration) -> bool:
        name = self._consumer_of(registration)
        path = self._signal_path(name) if name is not None else None
        try:
            if path is None or not self._owns_signal(path):
                return False
            os.utime(path)
            return True
        except OSError:
            return False

    def consumer_enrolled(self, session_ref: str, container_ref: str, endpoint_id: str | None = None) -> bool:
        with self._lock:
            item = self._row_locked(RUNTIME, session_ref, container_ref, endpoint_id)
            return item is not None and self._consumer_of(item) is not None

    def authenticate_consumer(self, op: str, name: str, frame_id: str, mac: str) -> tuple[str, str, dict[tuple[str, ...], str | None]] | None:
        """(session, key, scopes) for a request signed by this live enrollment.

        Each scope comes with the delivery it already holds under this frame, if any.
        The first take from a reloaded copy also rules out every frame of the copies before
        it, even when there is no mail yet. A live reservation keeps its frame, which only repeats.
        """
        with self._lock:
            consumer = self._consumers.get(name)
            if consumer is None or not hmac.compare_digest(
                consumer_mac(consumer.key, op, frame_id).encode(), mac.encode("utf-8")
            ):
                return None
            scopes: dict[tuple[str, ...], str | None] = {}
            for row in self._registrations.values():
                if row.session_ref == consumer.session_ref and self._consumer_of(row) == name:
                    held = row.state == "wake_inflight" and frame_id and row.frame_id == frame_id
                    scopes[_key_of(row)] = row.delivery_id if held else None
            if op == "take" and _ORDERED_FRAME_RE.fullmatch(frame_id) and int(frame_id[:4], 16) > 1:
                before = f"{int(frame_id[:4], 16) - 1:04x}ffffffff8{'0' * 19}"  # The highest order of the copy before.
                if not _spent(before, consumer.frame_id) and not self._write_canonical_locked(
                    self._registrations, {**self._consumers, name: replace(consumer, frame_id=before)},
                ):
                    return None  # The hint repeats while mail is due.
            return consumer.session_ref, consumer.key, scopes

    def leave_consumer(self, name: str, mac: str) -> bool:
        """Return exactly this enrollment to the peer path; an outstanding frame keeps its fence.

        Its registration can still wait on disk, before the service saw it or after it was applied.
        That copy loses its key first, so recovery or a late request enrolls nothing. If it is the only
        proof, the wake loses its owner before that. A step that fails lets the same leave finish.
        """
        def signed(intent: object) -> bool:
            key = intent.get("consumer_key") if isinstance(intent, dict) else None
            return isinstance(key, str) and _CONSUMER_ID_RE.fullmatch(key) is not None and consumer_id(key) == name \
                and hmac.compare_digest(consumer_mac(key, "leave", "").encode(), mac.encode("utf-8"))

        with self._lock:
            owner = self.authenticate_consumer("leave", name, "", mac)
            scopes = set() if owner is None else set(owner[2])
            # The same key can still wait in a project the session moved to. Locks none but its own.
            # A folder or file that cannot be read may hold it, so that ends nothing. glob() hides this.
            try:
                for saved in os.listdir(self._intents) if self._intents else ():
                    path = self._intents / saved
                    if path.suffix == ".json" and signed(intent := self._read_present_json(path)):
                        scope = self._intent_scope(intent)
                        if scope is not None and path == self._intent_path(*scope):
                            scopes.add(scope)
            except FileNotFoundError:
                pass  # No folder, so nothing is saved.
            except OSError:
                return False
            left = owner is not None
            kept = {key: replace(row, frame_consumer=None) if row.frame_consumer == name else row
                    for key, row in self._registrations.items()}  # The fence stays, but nobody can repeat it.
            if owner is None and scopes and kept != self._registrations:
                # Only the saved copy proves this leave, so its key goes last.
                if not self._write_canonical_locked(kept):
                    return False
                self._registrations = kept
            for scope in sorted(scopes):
                with self._scoped_intent_lock(*scope) as acquired:
                    if not acquired:
                        return False
                    path = self._intent_path(*scope)
                    intent = self._read_intent_locked(*scope)
                    if intent is None and path is not None and path.exists():
                        return False  # Unreadable is not absent.
                    if signed(intent):
                        if not self._atomic_write(path, {**intent, "consumer_key": None}):
                            return False
                        left = True
            if owner is None:
                return left
            if not self._write_canonical_locked(
                kept, {other: item for other, item in self._consumers.items() if other != name},
            ):
                return False
            self._registrations = kept
            return True

    def release_delivery(self, delivery_id: str) -> bool:
        """Release only the exact ACK-authoritative activation reservation."""
        if not _valid(delivery_id, 128):
            return False
        with self._lock:
            matches = [
                (key, item)
                for key, item in self._registrations.items()
                if item.state == "wake_inflight" and item.delivery_id == delivery_id
            ]
            if len(matches) != 1:
                return False
            key, current = matches[0]
            if current.frame_id is not None:
                # ACK settles Relay custody only: the tagged frame may still be queued natively.
                return False
            self._generation += 1
            released = replace(
                current, generation=self._generation, idle=False, state="busy",
                delivery_id=None, attempted_at=None, recipient_endpoint_id=None,
            )
            if self._state_dir is not None and not self._write_canonical_locked({**self._registrations, key: released}):
                self._rehydration_refused = True
                self._durability_degraded = not self._quarantine_or_mark_unusable_locked()
                return False
            self._registrations[key] = released
            return True

    def state_for(
        self,
        *,
        recipient_endpoint_id: str,
        session_ref: str,
        container_ref: str,
        scope_generation: int | None = None,
    ) -> str | None:
        # Read paths must not wait behind a native write; unknown is truthful here.
        if not self._lock.acquire(blocking=False):
            return None
        try:
            if self._rehydration_refused:
                return None
            for item in self._registrations.values():
                if (
                    item.state == "wake_inflight"
                    and item.recipient_endpoint_id == recipient_endpoint_id
                ):
                    return item.state
            item = self._row_locked(RUNTIME, session_ref, container_ref, recipient_endpoint_id)
            if item is not None and item.bound_endpoint_id is not None and (
                item.bound_endpoint_id != recipient_endpoint_id
                or type(scope_generation) is not int
                or item.bound_scope_generation != scope_generation
            ):
                return None
            return item.state if item is not None else None
        finally:
            self._lock.release()

    @property
    def persistent(self) -> bool:
        return self._state_dir is not None

    @property
    def durability_degraded(self) -> bool:
        return self._durability_degraded

    def set_reconcile_signal(self, signal: Callable[[], None] | None) -> None:
        self._reconcile_signal = signal

    def signal_reconcile(self) -> None:
        if self._reconcile_signal is not None:
            self._reconcile_signal()
    def recovery_candidates(self) -> list[dict[str, str | None]]:
        """Return scope-only eligible records; credentials never leave the registry."""
        with self._lock:
            if self._rehydration_refused:
                return []
            return [
                {
                    **dict(zip(_SCOPE, _key_of(registration))),
                    "state": registration.state,
                    "delivery_id": registration.delivery_id,
                    "attempted_at": registration.attempted_at,
                }
                for registration in self._registrations.values()
                if registration.state in {"idle", "wake_inflight"} and self._consumer_of(registration) is None
            ]
    def recover_intents(
        self, *, complete_registration: Callable[..., bool | None] | None = None,
        verify_binding: Callable[..., bool | None] | None = None,
    ) -> None:
        """Apply write-ahead intents after startup without claiming Relay work."""
        if self._intents is None:
            return
        with self._lock:
            try:
                intent_paths = list(self._intents.glob("*.json"))
            except OSError:
                return
            intents = []
            for path in intent_paths:
                intent = self._read_json(path)
                if not isinstance(intent, dict) or "actor_ref" in intent:
                    continue
                if path.name.startswith("revoke-"):
                    self._recover_revocation_locked(path, intent)
                    continue
                scope = self._intent_scope(intent)
                if scope is None:
                    continue
                intents.append((path, intent, scope, path == self._intent_path(*scope)))
            intents.sort(key=lambda item: not item[3])
            applied_scopes = set()
            for path, intent, scope, is_scoped in intents:
                if is_scoped:
                    try:
                        if intent.get("closed") is True:
                            applied = self.close(**dict(zip(_SCOPE, scope)), intent_id=intent["intent_id"])
                        else:
                            applied = self.register(
                                **dict(zip(_SCOPE, scope)),
                                **{key: intent[key] for key in ("socket_path", "token", "idle", "intent_id")},
                                complete_registration=complete_registration,
                                replayed=True,
                                bound_endpoint_id=intent.get("bound_endpoint_id"),
                                bound_scope_generation=intent.get("bound_scope_generation"),
                                verify_binding=verify_binding,
                                frame_id=intent.get("frame_id"),
                                consumer_key=intent.get("consumer_key"),
                                after_generation=intent.get("after_generation"),
                            )
                    except (KeyError, ValueError):
                        applied = False
                    if applied:
                        applied_scopes.add(scope)
                    continue

                # Pre-scoped intents cannot safely compete with exact-scope state.
                # Fence unless a newer scoped intent was successfully applied.
                current = self._registrations.get(scope)
                if (
                    scope not in applied_scopes
                    and (current is None or current.state != "wake_inflight")
                ):
                    updated = dict(self._registrations)
                    updated.pop(scope, None)
                    self._handled.pop(scope, None)
                    if not self._write_canonical_locked(updated):
                        self._registrations = updated
                        self._rehydration_refused = True
                        self._durability_degraded = (
                            not self._quarantine_or_mark_unusable_locked()
                        )
                        continue
                    self._registrations = updated
                current = self._read_json(path)
                if isinstance(current, dict) and current.get("intent_id") == intent.get("intent_id"):
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass

    def _recover_revocation_locked(self, path: Path, notice: dict) -> None:
        keys = {"runtime", "session_ref", "container_ref", "admission_id", "closed"}
        if (
            set(notice) != keys or notice.get("closed") is not True
            or notice.get("runtime") != RUNTIME
            or not _valid(notice.get("session_ref"), MAX_SESSION_CHARS)
            or not _valid(notice.get("container_ref"), MAX_CONTAINER_CHARS)
            or not _valid(notice.get("admission_id"), 128)
            or path.name != _revocation_file(*(notice[key] for key in ("runtime", "session_ref", "container_ref", "admission_id")))
        ):
            return
        runtime, session_ref, container_ref = (notice[key] for key in ("runtime", "session_ref", "container_ref"))
        with self._scoped_intent_lock(runtime, session_ref, container_ref) as acquired:
            if not acquired:
                return
            current = self._registrations.get((runtime, session_ref, container_ref))
            if current is not None and current.admission_id == notice["admission_id"]:
                pending = self._read_intent_locked(runtime, session_ref, container_ref)
                if (
                    isinstance(pending, dict) and pending.get("closed") is not True
                    and type(pending.get("idle")) is bool and _valid(pending.get("intent_id"), 128)
                    and self._valid_registration(*(pending.get(key) for key in ("runtime", "session_ref", "container_ref", "socket_path", "token")))
                    and all(pending.get(key) == notice[key] for key in ("runtime", "session_ref", "container_ref"))
                ):
                    return
                if current.state != "wake_inflight":
                    updated = dict(self._registrations)
                    updated.pop((runtime, session_ref, container_ref))
                    if not self._write_canonical_locked(updated):
                        return
                    self._registrations = updated
                    self._handled.pop((runtime, session_ref, container_ref), None)
            # Never remove the scoped intent: it may represent a competing admission.
            if self._read_json(path) == notice:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

    def rearm_inflight(self, **_kwargs: object) -> bool:
        """Compatibility no-op: elapsed time never releases a reservation."""
        return False

    def clear_inflight(self, **_kwargs: object) -> bool:
        """Compatibility no-op: pending/absence reads never release a reservation."""
        return False
    def close(
        self, *, runtime: str, session_ref: str, container_ref: str, intent_id: str | None = None,
        session_namespace: str | None = None,
    ) -> bool:
        """Consume an exact closed intent without opening or admitting its endpoint."""
        if session_namespace is not None and not _valid_namespace(session_namespace):
            raise ValueError("invalid registration")
        scope = _key(runtime, session_ref, container_ref, session_namespace)
        with self._lock, self._scoped_intent_lock(*scope) as acquired:
            if not acquired:
                return False
            if self._state_dir is not None:
                intent = self._read_intent_locked(*scope)
                if not isinstance(intent, dict) or intent.get("intent_id") != intent_id or intent.get("closed") is not True:
                    return False
                if self._intent_scope(intent) != scope:
                    return False
            registration = self._registrations.get(scope)
            if self._state_dir is not None and "expected_admission_id" in intent:
                if registration is None or registration.admission_id != intent["expected_admission_id"]:
                    self._delete_intent_locked(*scope, expected_intent_id=intent_id)
                    return False
            if registration is not None and registration.state == "wake_inflight":
                self._delete_intent_locked(*scope, expected_intent_id=intent_id)
                return True
            return self._remove_locked(*scope, expected_intent_id=intent_id)
    def remove(self, *, runtime: str, session_ref: str, container_ref: str) -> bool:
        with self._lock, self._scoped_intent_lock(runtime, session_ref, container_ref) as acquired:
            if not acquired:
                return False
            registration = self._registrations.get((runtime, session_ref, container_ref))
            if registration is None or registration.container_ref != container_ref:
                return False
            if registration.state == "wake_inflight":
                return True
            return self._remove_locked(runtime, session_ref, container_ref)
    def _remove_locked(self, *key: str, expected_intent_id: str | None = None) -> bool:
        updated = dict(self._registrations)
        updated.pop(key, None)
        if self._state_dir is not None and not self._write_canonical_locked(updated):
            return False
        self._registrations = updated
        self._handled.pop(key, None)
        self._delete_intent_locked(*key, expected_intent_id=expected_intent_id)
        self.signal_reconcile()
        return True

    def _row_locked(
        self, runtime: str, session_ref: str, container_ref: str, endpoint_id: str | None,
    ) -> _Registration | None:
        """This mailbox's row. A row that records its profile always names its mailbox."""
        if endpoint_id is not None:
            for row in self._registrations.values():
                if row.session_namespace is not None and row.bound_endpoint_id == endpoint_id and (
                    row.runtime, row.session_ref, row.container_ref,
                ) == (runtime, session_ref, container_ref):
                    return row
        return self._active_locked(runtime, session_ref, container_ref)

    def _active_locked(
        self, runtime: str, session_ref: str, container_ref: str
    ) -> _Registration | None:
        registration = self._registrations.get((runtime, session_ref, container_ref))
        if registration is None:
            return None
        if (
            registration.state == "wake_inflight"
            or self._state_dir is not None
            or registration.expires_at > self._clock()
        ):
            return registration
        if self._registrations.get((runtime, session_ref, container_ref)) is registration:
            del self._registrations[(runtime, session_ref, container_ref)]
        return None

    @staticmethod
    def _valid_registration(runtime: object, session_ref: object, container_ref: object, socket_path: object, token: object) -> bool:
        return (
            runtime == RUNTIME
            and _valid(runtime, MAX_RUNTIME_CHARS)
            and _valid(session_ref, MAX_SESSION_CHARS)
            and _valid(container_ref, MAX_CONTAINER_CHARS)
            and _valid(socket_path, MAX_SOCKET_CHARS)
            and _valid(token, MAX_TOKEN_CHARS)
        )

    def _load(self) -> None:
        assert self._state_dir is not None and self._canonical is not None and self._unusable is not None
        if self._unusable.exists():
            self._rehydration_refused = True
            return
        if not self._canonical.exists():
            return
        raw = self._read_json(self._canonical)
        if (
            not isinstance(raw, dict)
            or raw.get("version") != 1
            or not isinstance(raw.get("registrations"), list)
            or len(raw["registrations"]) > MAX_REGISTRATIONS
        ):
            self._rehydration_refused = True
            return
        loaded: dict[tuple[str, ...], _Registration] = {}
        inflight_deliveries: set[str] = set()
        inflight_endpoints: set[str] = set()
        for item in raw["registrations"]:
            if not isinstance(item, dict) or not self._valid_loaded_item(item):
                self._rehydration_refused = True
                self._registrations = {}
                return
            registration = _Registration(**item)
            key = _key_of(registration)
            if (
                not self._valid_registration(
                    registration.runtime, registration.session_ref,
                    registration.container_ref, registration.socket_path,
                    registration.token,
                )
                or key in loaded
                or (
                    registration.state == "wake_inflight"
                    and (
                        registration.delivery_id in inflight_deliveries
                        or (
                            registration.recipient_endpoint_id is not None
                            and registration.recipient_endpoint_id in inflight_endpoints
                        )
                    )
                )
            ):
                self._rehydration_refused = True
                self._registrations = {}
                return
            loaded[key] = registration
            if registration.state == "wake_inflight":
                assert registration.delivery_id is not None
                inflight_deliveries.add(registration.delivery_id)
                if registration.recipient_endpoint_id is not None:
                    inflight_endpoints.add(registration.recipient_endpoint_id)
            self._generation = max(self._generation, registration.generation)
        frames, takers = raw.get("frame_ids", {}), raw.get("frame_consumers")
        if not isinstance(frames, dict) or any(
            not isinstance(delivery_id, str) or delivery_id not in inflight_deliveries
            or not isinstance(frame, dict) or set(frame) != {"frame_id", "socket_path", "endpoint_id", "scope_generation"}
            or not isinstance(frame["frame_id"], str) or not _FRAME_ID_RE.fullmatch(frame["frame_id"])
            or not _valid(frame["socket_path"], MAX_SOCKET_CHARS)
            or not isinstance(frame["endpoint_id"], str) or not _ENDPOINT_RE.fullmatch(frame["endpoint_id"])
            or type(frame["scope_generation"]) is not int or frame["scope_generation"] < 0
            for delivery_id, frame in frames.items()
        ):
            self._rehydration_refused = True
            self._registrations = {}
            return
        consumers = self._valid_consumers(raw.get("consumers", {}), loaded)
        if consumers is None:
            self._rehydration_refused = True
            self._registrations = {}
            return
        for key, registration in loaded.items():
            if registration.state == "wake_inflight" and registration.delivery_id in frames:
                frame = frames[registration.delivery_id]
                loaded[key] = replace(
                    registration, frame_id=frame["frame_id"], frame_socket=frame["socket_path"],
                    frame_endpoint=frame["endpoint_id"], frame_generation=frame["scope_generation"],
                    frame_consumer=takers.get(registration.delivery_id) if isinstance(takers, dict) else None,
                )
        self._registrations = loaded
        self._set_consumers(consumers)

    @staticmethod
    def _valid_loaded_item(item: dict) -> bool:
        required = {
            "runtime", "session_ref", "container_ref", "socket_path", "token",
            "generation", "expires_at", "idle", "state", "delivery_id",
            "attempted_at",
        }
        if (not required <= set(item)
            or set(item) - required - {"recipient_endpoint_id", "admission_id", "bound_endpoint_id", "bound_scope_generation", "session_namespace"}
            or ("session_namespace" in item and not ("bound_endpoint_id" in item and _valid_namespace(item["session_namespace"])))
            or ("admission_id" in item and not _valid(item["admission_id"], 128))
            or ("bound_endpoint_id" in item) != ("bound_scope_generation" in item)
            or ("bound_endpoint_id" in item and not (
                isinstance(item["bound_endpoint_id"], str) and _ENDPOINT_RE.fullmatch(item["bound_endpoint_id"])
                and type(item["bound_scope_generation"]) is int and item["bound_scope_generation"] >= 0
            ))):
            return False
        if (
            type(item["generation"]) is not int
            or item["generation"] < 0
            or type(item["idle"]) is not bool
            or type(item["state"]) is not str
            or type(item["expires_at"]) not in (int, float)
        ):
            return False
        state = item["state"]
        delivery_id = item["delivery_id"]
        attempted_at = item["attempted_at"]
        endpoint_id = item.get("recipient_endpoint_id")
        if state not in {"idle", "busy", "wake_inflight", "unreachable"} or item["idle"] != (state == "idle"):
            return False
        if state != "wake_inflight":
            return delivery_id is None and attempted_at is None and endpoint_id is None
        return (
            _valid(delivery_id, 128)
            and type(attempted_at) in (int, float)
            and math.isfinite(attempted_at)
            and (endpoint_id is None or (
                isinstance(endpoint_id, str)
                and bool(_ENDPOINT_RE.fullmatch(endpoint_id))
            ))
        )
    def _ensure_capacity_locked(self) -> bool:
        if len(self._registrations) < MAX_REGISTRATIONS:
            return True
        # Capacity cleanup is deliberately non-admitting: only an absent endpoint is proof.
        for key, registration in list(self._registrations.items()):
            if registration.state == "wake_inflight" or not self._endpoint_is_provably_absent(registration.socket_path):
                continue
            updated = dict(self._registrations)
            del updated[key]
            if self._write_canonical_locked(updated):
                self._registrations = updated
                self._handled.pop(key, None)
                return True
        return False

    @staticmethod
    def _endpoint_is_provably_absent(socket_path: str) -> bool:
        if os.name != "nt":
            return not Path(socket_path).exists()
        try:
            import pywintypes
            import win32pipe
            import winerror
            try:
                win32pipe.WaitNamedPipe(socket_path, 0)
                return False
            except pywintypes.error as exc:
                return exc.winerror == winerror.ERROR_FILE_NOT_FOUND
        except Exception:
            return False
    @staticmethod
    def _intent_scope(intent: dict) -> tuple[str, ...] | None:
        scope = tuple(intent.get(part) for part in _SCOPE[:3])
        namespace = intent.get("session_namespace")
        if not all(isinstance(part, str) for part in scope) or namespace is not None and not _valid_namespace(namespace):
            return None
        return _key(*scope, namespace)

    def _intent_path(self, *scope: str) -> Path | None:
        return self._intents / _safe_session_file(*scope) if self._intents else None

    @contextmanager
    def _scoped_intent_lock(self, *scope: str):
        path = self._intent_path(*scope)
        lock_file = _acquire_intent_lock(path) if path is not None else None
        try:
            yield path is None or lock_file is not None
        finally:
            if lock_file is not None:
                _release_intent_lock(lock_file)

    def _read_intent_locked(self, *scope: str) -> dict | None:
        path = self._intent_path(*scope)
        raw = self._read_json(path) if path else None
        return raw if isinstance(raw, dict) else None

    @staticmethod
    def _intent_matches(intent: dict, runtime: str, session_ref: str, container_ref: str, socket_path: str, token: str, idle: bool, frame_id: str | None = None) -> bool:
        return all(intent.get(key) == value for key, value in {
            "runtime": runtime, "session_ref": session_ref, "container_ref": container_ref,
            "socket_path": socket_path, "token": token, "idle": idle, "frame_id": frame_id,
        }.items())

    def _delete_intent_locked(self, *scope: str, expected_intent_id: str | None) -> bool:
        path = self._intent_path(*scope)
        if path is None:
            return True
        raw = self._read_json(path)
        if expected_intent_id is not None and (not isinstance(raw, dict) or raw.get("intent_id") != expected_intent_id):
            return False
        try:
            path.unlink(missing_ok=True)
            return True
        except OSError:
            return False

    def _write_canonical_locked(
        self, registrations: dict[tuple[str, ...], _Registration],
        consumers: dict[str, _Consumer] | None = None,
    ) -> bool:
        if self._canonical is None:
            return True
        rows = [asdict(item) for item in registrations.values()]
        for row in rows:
            for frame_key in ("frame_id", "frame_socket", "frame_endpoint", "frame_generation", "frame_consumer"):
                row.pop(frame_key)  # rows keep the strict legacy shape
            for optional in ("admission_id", "bound_endpoint_id", "bound_scope_generation", "session_namespace"):
                if row[optional] is None:
                    row.pop(optional)
        payload = {"version": 1, "registrations": rows}
        frames = {item.delivery_id: {"frame_id": item.frame_id, "socket_path": item.frame_socket,
                                     "endpoint_id": item.frame_endpoint, "scope_generation": item.frame_generation}
                  for item in registrations.values()
                  if item.frame_id is not None and item.state == "wake_inflight"}
        if frames:
            # Older strict readers ignore unknown top-level keys, so rollback still loads.
            payload["frame_ids"] = frames
            # Kept while an enrollment is only interrupted, so it can ask again once it is back.
            takers = {item.delivery_id: item.frame_consumer for item in registrations.values()
                      if item.delivery_id in frames and item.frame_consumer is not None}
            if takers:
                payload["frame_consumers"] = takers
        live = self._consumers if consumers is None else consumers
        if live:
            names = {(item.session_ref, item.socket_path): name for name, item in live.items()}
            matched = {
                names[process] for row in registrations.values()
                if (process := (row.session_ref, row.socket_path)) in names
                and live[names[process]].token_sha256 == _token_sha256(row.token)
            }
            live = {name: item for name, item in live.items() if name in matched}
        if live:
            payload["consumers"] = {name: asdict(item) for name, item in live.items()}
        if not self._atomic_write(self._canonical, payload):
            return False
        gone = self._consumers.keys() - live.keys()
        self._set_consumers(live)
        for name in gone:
            self._remove_signal(name)
        return True

    def _quarantine_or_mark_unusable_locked(self) -> bool:
        assert self._canonical is not None and self._unusable is not None
        try:
            if self._canonical.exists():
                self._canonical.replace(self._canonical.with_suffix(".unusable"))
                return self._atomic_write(self._unusable, {"unusable": True})
                return
        except OSError:
            pass
        return self._atomic_write(self._unusable, {"unusable": True})

    def _clear_unusable_locked(self) -> bool:
        if self._unusable is None:
            return True
        try:
            self._unusable.unlink(missing_ok=True)
        except OSError:
            self._rehydration_refused = True
            return False
        self._rehydration_refused = False
        return True

    def _atomic_write(self, path: Path, payload: dict) -> bool:
        phase = "mkdir"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                try:
                    os.chmod(path.parent, 0o700)
                except OSError:
                    pass
            phase = "temporary_write"
            temp = path.with_name(path.name + ".tmp")
            temp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            if os.name != "nt":
                try:
                    os.chmod(temp, 0o600)
                except OSError:
                    pass
            phase = "atomic_replace"
            _replace_atomic_state_file(temp, path)
            return True
        except (OSError, TypeError, ValueError) as error:
            try:
                errno = getattr(error, "errno", None)
                winerror = getattr(error, "winerror", None)
                logger.warning(
                    "claude_wake_atomic_write_failed phase=%s error_type=%s errno=%s winerror=%s",
                    phase, type(error).__name__,
                    errno if type(errno) is int else None,
                    winerror if type(winerror) is int else None,
                )
            except Exception:
                pass
            return False

    @staticmethod
    def _read_present_json(path: Path) -> object:
        """None for a missing or damaged file. One that is there but cannot be read raises OSError."""
        try:
            with _open_atomic_state_file(path) as source:
                return json.loads(source.read())
        except (FileNotFoundError, ValueError):
            return None

    @classmethod
    def _read_json(cls, path: Path | None) -> object:
        try:
            return None if path is None else cls._read_present_json(path)
        except OSError:
            return None
