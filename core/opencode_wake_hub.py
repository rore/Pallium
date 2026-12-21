"""In-memory wake hints for OpenCode plugin instances: no database work while chats are idle.

Each plugin instance (owner) holds at most one wait. A send to one of its enrolled endpoints
wakes that wait with the endpoint ID. A hint is only a cue to run the existing wake flow; it
grants no native authority and settles nothing. Everything here is bounded and disposable:
state is lost on service restart or purge, the plugin re-enrolls on 401, and the due-mail
sweep re-hints whatever a dropped hint missed.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import threading
import time

MAX_WAITS = 256           # concurrent held waits (one per plugin instance)
MAX_HINTS = 32            # endpoint IDs returned per wait answer
MAX_PENDING = 4096        # resident hints across all owners; beyond this the sweep resyncs
LIVE_GRACE_SECONDS = 30.0  # between waits a running owner is still live
PURGE_AFTER_SECONDS = 120.0  # an owner with no wait for this long is forgotten (re-enrolls on 401)


class WaitConflict(Exception):
    """The owner already holds a wait."""


class OpenCodeWakeHub:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._secret = secrets.token_bytes(32)  # wait tokens are derived, never stored
        self._owner_of: dict[str, str] = {}      # endpoint_id -> enrolled owner_id
        self._route_binding: dict[str, tuple[int, str]] = {}  # endpoint_id -> scope generation and location
        self._endpoints: dict[str, set[str]] = {}  # owner_id -> its enrolled endpoint IDs
        self._pending: dict[str, set[str]] = {}  # owner_id -> hinted endpoint IDs not yet taken
        self._hints = 0
        self._waiting: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Event]] = {}
        self._seen: dict[str, float] = {}        # owner_id -> last enroll or wait end (for purge)
        self._wait_ended: dict[str, float] = {}  # owner_id -> last wait end (for liveness)
        self._next_purge = 0.0

    def _token(self, owner_id: str) -> str:
        return hmac.new(self._secret, owner_id.encode(), hashlib.sha256).hexdigest()

    def _drop_binding(self, endpoint_id: str) -> None:
        owner = self._owner_of.pop(endpoint_id, None)
        self._route_binding.pop(endpoint_id, None)
        if owner is None:
            return
        self._endpoints.get(owner, set()).discard(endpoint_id)
        pending = self._pending.get(owner)
        if pending is not None and endpoint_id in pending:
            pending.discard(endpoint_id)
            self._hints -= 1

    def _purge(self, now: float) -> None:
        if now < self._next_purge:
            return
        self._next_purge = now + LIVE_GRACE_SECONDS
        for owner in [o for o, seen in self._seen.items()
                      if o not in self._waiting and now - seen > PURGE_AFTER_SECONDS]:
            for endpoint_id in list(self._endpoints.pop(owner, ())):
                self._drop_binding(endpoint_id)
            self._hints -= len(self._pending.pop(owner, ()))
            del self._seen[owner]
            self._wait_ended.pop(owner, None)

    def enrolled(self, owner_id: str, endpoint_id: str, *, binding: tuple[int, str] | None = None) -> str:
        """Record a writer-verified enrollment and return the owner's wait token.

        The owner ID is a per-instance random value that Relay never returns, and it already
        authorizes every wake operation; the token adds no weaker path than enroll itself.
        """
        with self._lock:
            now = time.monotonic()
            self._purge(now)
            if self._owner_of.get(endpoint_id) != owner_id:
                self._drop_binding(endpoint_id)
                self._owner_of[endpoint_id] = owner_id
                self._endpoints.setdefault(owner_id, set()).add(endpoint_id)
            if binding is not None:
                self._route_binding[endpoint_id] = binding
            self._seen[owner_id] = now
        return self._token(owner_id)

    def released(self, owner_id: str, endpoint_id: str) -> None:
        with self._lock:
            if self._owner_of.get(endpoint_id) == owner_id:
                self._drop_binding(endpoint_id)

    def live(self, owner_id: str | None) -> bool:
        """A connected (or just finished) wait shows the owner instance is still running."""
        with self._lock:
            return self._owner_live(owner_id)

    def _owner_live(self, owner_id: str | None) -> bool:
        ended = self._wait_ended.get(owner_id, float("-inf"))
        return owner_id in self._waiting or time.monotonic() - ended < LIVE_GRACE_SECONDS

    def route_live(self, endpoint_id: str, owner_id: str, binding: tuple[int, str], lease_current: bool) -> bool:
        """Check exact in-memory route and liveness without changing the hub."""
        with self._lock:
            return (self._owner_of.get(endpoint_id) == owner_id
                    and self._route_binding.get(endpoint_id) == binding
                    and (lease_current or self._owner_live(owner_id)))

    def notify(self, endpoint_ids) -> None:
        """Thread-safe, no I/O. Hints go only to each endpoint's enrolled owner."""
        wake = []
        with self._lock:
            self._purge(time.monotonic())  # throttled: frees slots of owners that went away
            for endpoint_id in endpoint_ids:
                owner = self._owner_of.get(endpoint_id)
                if owner is None:
                    continue
                pending = self._pending.setdefault(owner, set())
                if endpoint_id not in pending:
                    if self._hints >= MAX_PENDING:
                        continue  # dropped: the due-mail sweep re-hints it
                    pending.add(endpoint_id)
                    self._hints += 1
                if owner in self._waiting:
                    wake.append(self._waiting[owner])
        for loop, event in wake:
            loop.call_soon_threadsafe(event.set)

    def _token_matches(self, owner_id: str, token: str) -> bool:
        if len(token) != 64 or token.strip("0123456789abcdef"):
            return False  # only the issued lowercase-hex form (compare_digest rejects non-ASCII str)
        return hmac.compare_digest(self._token(owner_id), token)

    def authorized(self, owner_id: str, token: str) -> bool:
        if not self._token_matches(owner_id, token):
            return False
        with self._lock:
            self._purge(time.monotonic())
            return bool(self._endpoints.get(owner_id))

    async def wait(self, owner_id: str, token: str, timeout: float) -> list[str] | None:
        """Return hinted endpoint IDs (possibly empty on timeout). None: unknown owner or token.

        Raises OverflowError when MAX_WAITS waits are held, WaitConflict when this owner already waits.
        """
        if not self._token_matches(owner_id, token):
            return None
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        with self._lock:
            # Purge, then check, then register under one lock: a purged owner cannot park a wait.
            self._purge(time.monotonic())
            if not self._endpoints.get(owner_id):
                return None
            if owner_id in self._waiting:
                raise WaitConflict(owner_id)
            if len(self._waiting) >= MAX_WAITS:
                raise OverflowError("too many OpenCode wake waits")
            self._waiting[owner_id] = (loop, event)
            ready = bool(self._pending.get(owner_id))
        try:
            if not ready:
                try:
                    await asyncio.wait_for(event.wait(), timeout)
                except asyncio.TimeoutError:
                    pass
            with self._lock:
                pending = self._pending.get(owner_id, set())
                taken = sorted(pending)[:MAX_HINTS]
                pending.difference_update(taken)
                self._hints -= len(taken)
                return taken
        finally:
            with self._lock:
                if self._waiting.get(owner_id) == (loop, event):
                    del self._waiting[owner_id]
                if owner_id in self._endpoints:
                    self._seen[owner_id] = self._wait_ended[owner_id] = time.monotonic()
