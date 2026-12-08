"""In-memory wake hints for OpenCode plugin instances: no database work while chats are idle.

Each plugin instance (owner) holds at most one wait. A send to one of its enrolled endpoints
wakes that wait with the endpoint ID. A hint is only a cue to run the existing wake flow; it
grants no native authority and settles nothing. State is lost on service restart, so the
plugin re-enrolls (one bounded pass) and a periodic sweep re-hints due mail.
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import threading
import time

MAX_WAITS = 256
MAX_HINTS = 32
LIVE_GRACE_SECONDS = 30.0  # between waits a running owner is still live


class OpenCodeWakeHub:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._token_hash: dict[str, str] = {}   # owner_id -> sha256(wait token)
        self._owner_of: dict[str, str] = {}     # endpoint_id -> enrolled owner_id
        self._pending: dict[str, set[str]] = {}  # owner_id -> hinted endpoint IDs not yet taken
        self._waiting: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Event]] = {}
        self._tokens: dict[str, str] = {}       # owner_id -> wait token, for re-issue on re-enroll
        self._seen: dict[str, float] = {}       # owner_id -> monotonic time its last wait ended

    def enrolled(self, owner_id: str, endpoint_id: str) -> str:
        """Record a writer-verified enrollment and return the owner's wait token.

        The owner ID is a per-instance random value that Relay never returns, and it already
        authorizes every wake operation; the token adds no weaker path than enroll itself.
        """
        with self._lock:
            previous = self._owner_of.get(endpoint_id)
            if previous and previous != owner_id:
                self._pending.get(previous, set()).discard(endpoint_id)
            self._owner_of[endpoint_id] = owner_id
            token = self._tokens.get(owner_id)
            if token is None:
                token = self._tokens[owner_id] = secrets.token_urlsafe(32)
                self._token_hash[owner_id] = hashlib.sha256(token.encode()).hexdigest()
            return token

    def released(self, owner_id: str, endpoint_id: str) -> None:
        with self._lock:
            if self._owner_of.get(endpoint_id) == owner_id:
                del self._owner_of[endpoint_id]
            self._pending.get(owner_id, set()).discard(endpoint_id)

    def live(self, owner_id: str | None) -> bool:
        """A connected (or just finished) wait shows the owner instance is still running."""
        with self._lock:
            return owner_id in self._waiting or time.monotonic() - self._seen.get(owner_id, float("-inf")) < LIVE_GRACE_SECONDS

    def notify(self, endpoint_ids) -> None:
        """Thread-safe, no I/O. Hints go only to each endpoint's enrolled owner."""
        wake = []
        with self._lock:
            for endpoint_id in endpoint_ids:
                owner = self._owner_of.get(endpoint_id)
                if owner is None:
                    continue
                self._pending.setdefault(owner, set()).add(endpoint_id)
                if owner in self._waiting:
                    wake.append(self._waiting[owner])
        for loop, event in wake:
            loop.call_soon_threadsafe(event.set)

    def authorized(self, owner_id: str, token: str) -> bool:
        expected = self._token_hash.get(owner_id)
        return expected is not None and secrets.compare_digest(expected, hashlib.sha256(token.encode()).hexdigest())

    async def wait(self, owner_id: str, token: str, timeout: float) -> list[str] | None:
        """Return hinted endpoint IDs (possibly empty on timeout). None: unknown owner or token.

        Raises OverflowError when MAX_WAITS waits are already held (no queuing).
        """
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        with self._lock:
            if not self.authorized(owner_id, token):
                return None
            if owner_id not in self._waiting and len(self._waiting) >= MAX_WAITS:
                raise OverflowError("too many OpenCode wake waits")
            previous = self._waiting.get(owner_id)
            self._waiting[owner_id] = (loop, event)
            ready = bool(self._pending.get(owner_id))
        if previous is not None:
            previous[0].call_soon_threadsafe(previous[1].set)  # one wait per owner: release the old one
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
                return taken
        finally:
            with self._lock:
                if self._waiting.get(owner_id) == (loop, event):
                    del self._waiting[owner_id]
                self._seen[owner_id] = time.monotonic()
