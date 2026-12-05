"""Bounds that do not charge a frozen loop against their budget.

Every asyncio bound is wall-clock. When the whole process is starved --
the kind of stall the watchdog reports -- no callback runs and every
deadline in flight ages past its expiry: when the loop wakes, all of
them fire at once and kill work that was healthy. A mirror confirm that
merely was not scheduled for a while then fails with its own timeout,
and a save that would have completed on that mirror copy a second later
raises to the client instead. The bounds here subtract the frozen time:
their budget measures the time the process actually had to run on.
"""

import asyncio
import time
from contextlib import suppress
from typing import Awaitable, TypeVar

from vulquantafs.utils.watchdog import active_watchdog

T = TypeVar("T")


async def stall_tolerant_wait(awaitable: Awaitable[T], timeout: float) -> T:
    """Await ``awaitable`` with ``timeout`` as a budget of runnable time.

    The plain wall-clock bound still arms first: a deadline that expires
    while the loop is running is a real silence and fails the awaitable
    as before. One that expires during a whole-process stall re-arms for
    the budget the stall left, so only time the process could actually
    spend on the work counts against ``timeout``.
    """
    budget = float(timeout)
    if budget <= 0:
        return await awaitable
    fut = asyncio.ensure_future(awaitable)
    try:
        started = time.monotonic()
        remaining = budget
        while True:
            try:
                return await asyncio.wait_for(asyncio.shield(fut), remaining)
            except asyncio.TimeoutError:
                now = time.monotonic()
                dog = active_watchdog()
                frozen = dog.frozen_within(started, now) if dog else 0.0
                progress = (now - started) - frozen
                if progress < budget:
                    remaining = budget - progress
                    continue
                if fut.done():
                    if not fut.cancelled():
                        exc = fut.exception()
                        if exc is not None:
                            raise exc
                        return fut.result()
                else:
                    fut.cancel()
                    with suppress(asyncio.CancelledError):
                        await fut
                raise
    except BaseException:
        # A caller's cancellation must leave the same state a plain
        # ``wait_for`` leaves: the inner awaitable cancelled and fully
        # unwound before the error propagates. Cancelling without
        # waiting leaves an async generator mid-frame, and a cleanup
        # that then closes it sees "already running".
        if not fut.done():
            fut.cancel()
            with suppress(asyncio.CancelledError):
                await fut
        raise
