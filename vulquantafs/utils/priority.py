"""Who goes first: a client that waits, or background work.

Background replication shares its stores, upload slots and the network
with the transfers of clients. A client gives up after some 20 seconds of
silence; a background copy has all day. Work started inside
``background()`` is marked through a context variable, which tasks it
creates inherit, so a store can tell the two apart without every call
carrying a flag.
"""

import asyncio
import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Deque, Iterator

_BACKGROUND: ContextVar[bool] = ContextVar("vulquantafs_background", default=False)

# How long after its last transfer a client still counts as busy: a queue of
# small files has short gaps between one file and the next.
FOREGROUND_LINGER_S = 5.0

# Upload slots of one store background work may hold while clients transfer.
BUSY_BACKGROUND_SLOTS = 2

_active = 0
_last_foreground = float("-inf")


@contextmanager
def background() -> Iterator[None]:
    """Mark everything done inside the block (and its tasks) as background."""
    token = _BACKGROUND.set(True)
    try:
        yield
    finally:
        _BACKGROUND.reset(token)


def in_background() -> bool:
    return _BACKGROUND.get()


@contextmanager
def transfer() -> Iterator[None]:
    """Count a content transfer; one of background work does not count."""
    global _active, _last_foreground
    if in_background():
        yield
        return
    _active += 1
    try:
        yield
    finally:
        _active -= 1
        _last_foreground = time.monotonic()


def foreground_busy() -> bool:
    """Whether a client is transferring content, or was a moment ago."""
    return _active > 0 or time.monotonic() - _last_foreground < FOREGROUND_LINGER_S


class PrioritySlots:
    """A semaphore that serves waiting clients first.

    Background work holds at most half of the slots, and at most
    ``BUSY_BACKGROUND_SLOTS`` while clients are transferring: the uplink is
    shared, so a slot more for a background copy is speed taken from them.
    """

    def __init__(self, slots: int) -> None:
        self._free = max(1, slots)
        self._background_limit = max(1, slots // 2)
        self._background_held = 0
        self._foreground: Deque[asyncio.Future[None]] = deque()
        self._background: Deque[asyncio.Future[None]] = deque()

    def _take(self, background: bool) -> bool:
        if self._free <= 0:
            return False
        if background:
            limit = self._background_limit
            if foreground_busy():
                limit = min(limit, BUSY_BACKGROUND_SLOTS)
            # A refused waiter is woken by the release of a held slot; the
            # limit is one at least, so there always is one to wait for.
            if self._background_held >= limit:
                return False
            self._background_held += 1
        self._free -= 1
        return True

    async def acquire(self, background: bool = False) -> None:
        queue = self._background if background else self._foreground
        # Nobody overtakes a client that is already waiting.
        if not self._foreground and not queue and self._take(background):
            return
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        queue.append(waiter)
        try:
            await waiter
        except asyncio.CancelledError:
            if waiter.done() and not waiter.cancelled():
                # The slot was handed over in the same turn: pass it on.
                self.release(background)
            else:
                if waiter in queue:
                    queue.remove(waiter)
                self._wake()
            raise

    def release(self, background: bool = False) -> None:
        self._free += 1
        if background:
            self._background_held -= 1
        self._wake()

    def _wake(self) -> None:
        for queue, background in ((self._foreground, False), (self._background, True)):
            while queue:
                if queue[0].done():
                    # Cancelled, but its task has not run yet to say so.
                    queue.popleft()
                elif self._take(background):
                    queue.popleft().set_result(None)
                else:
                    break
            if queue and not background:
                return
