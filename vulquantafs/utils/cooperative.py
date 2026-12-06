"""Keep long in-loop work from starving the event loop.

The last test run proved where the remaining FileZilla failures come
from: every one of the 228 sampled stalls sat inside a whole-tree walk
on the event loop (``push_full -> _desired_blobs``), the stalls grew
with the tree, and overnight the loop stopped ticking for four hours
while the heal worker re-synced every forty seconds -- FileZilla's
twenty-second idle timeout killed every transfer in that window.

The walks cannot simply move to a worker thread: the tree is mutated
on the event loop, and iterating its live lists from another thread
races those mutations (``dict changed size during iteration`` was
observed for exactly that pattern). The walks must stay on the loop --
but they do not have to hog it. A :class:`LoopBreather` inserted into
such a walk yields control back to the scheduler every few entries, so
the heartbeat, the SFTP sessions and the store round trips keep
running between two entries. The walk stays single-threaded and
mutation-safe; it only stops being one long uninterrupted CPU burst.
"""

import asyncio
from typing import Optional

# How many entries a walk processes before it hands the loop one turn.
# One turn costs microseconds; even a tree of a hundred thousand entries
# pays less than a millisecond for its cooperation, while the longest
# uninterrupted CPU burst shrinks from seconds to the time those entries
# take to process -- small enough that no client times out on it.
COOPERATIVE_YIELD_EVERY = 256


class LoopBreather:
    """Yield to the event loop once per ``every`` entries of a walk.

    The walk calls :meth:`breathe` once per entry; every
    :data:`COOPERATIVE_YIELD_EVERY`-th call awaits ``asyncio.sleep(0)``,
    which hands the scheduler one ready batch. Everything the walk must
    not starve -- the watchdog heartbeat, session keepalives, store
    writers -- runs in that batch, and the walk resumes right after.

    ``every`` is read from the module constant when not given, so tests
    can shrink it by patching :data:`COOPERATIVE_YIELD_EVERY`.
    """

    def __init__(self, every: Optional[int] = None):
        self._every = COOPERATIVE_YIELD_EVERY if every is None else max(1, every)
        self._spent = 0

    async def breathe(self) -> None:
        """Count one processed entry; yield when the slice is full."""
        self._spent += 1
        if self._spent < self._every:
            return
        self._spent = 0
        await asyncio.sleep(0)
