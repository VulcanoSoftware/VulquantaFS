"""Bounds that do not charge a frozen process against their budget.

Every asyncio deadline is wall-clock. When the whole process is starved (the
stall the watchdog reports) no callback runs, every deadline in flight ages
past its expiry, and on recovery they all fire at once -- killing work that
was healthy and merely never got scheduled.

:func:`stall_tolerant_wait` therefore treats its timeout as a budget of time
the loop was actually running: it waits in short slices and charges each wake
up at most one slice, however late it came. A freeze costs at most
``STALL_SLICE_SECONDS`` of the budget. This needs no other component, so there
is no race between whoever notices a stall and whoever's deadline expired.
"""

import asyncio
import time
from typing import Awaitable, TypeVar

T = TypeVar("T")

STALL_SLICE_SECONDS = 0.5


async def stall_tolerant_wait(awaitable: Awaitable[T], timeout: float) -> T:
    """``asyncio.wait_for`` with ``timeout`` as a budget of runnable time.

    Raises :class:`TimeoutError` after cancelling the work once the budget is
    spent; like ``wait_for``, a result that arrives anyway is returned.
    """
    work = asyncio.ensure_future(awaitable)
    remaining = float(timeout)
    try:
        while remaining > 1e-6:
            step = min(remaining, STALL_SLICE_SECONDS)
            before = time.monotonic()
            done, _ = await asyncio.wait({work}, timeout=step)
            if done:
                return work.result()
            remaining -= min(time.monotonic() - before, step)
        work.cancel()
        await asyncio.wait({work})
    except asyncio.CancelledError:
        work.cancel()
        await asyncio.wait({work})
        raise
    if work.cancelled():
        raise TimeoutError
    return work.result()
