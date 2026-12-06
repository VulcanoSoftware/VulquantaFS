"""Timeouts that do not charge a frozen process against their budget.

Every ``asyncio`` timeout is wall-clock. When the whole process is starved
-- the kind of stall the watchdog reports -- no callback runs, and every
deadline in flight ages past its expiry: when the loop wakes, they all
fire at once and kill work that was perfectly healthy. A mirror confirm
that merely was not scheduled for a while then fails with its own
timeout, and a save raises to the client although the copy would have
completed a second later.

The bounds here measure the time the process actually had to run on, so a
freeze costs an operation no budget at all.
"""

import asyncio
import time
from contextlib import suppress
from typing import Awaitable, Optional, TypeVar

from vulquantafs.utils.watchdog import active_watchdog

T = TypeVar("T")

# A freeze is re-armed at most this many times: a bound that keeps
# expiring must still fail eventually, whatever the watchdog reports.
MAX_REARMS = 32


def runnable_seconds(start: float, end: float) -> float:
    """The seconds between ``start`` and ``end`` the loop could run in."""
    watchdog = active_watchdog()
    frozen = watchdog.frozen_within(start, end) if watchdog is not None else 0.0
    return (end - start) - frozen


def _result(future: "asyncio.Future[T]") -> T:
    """The outcome of a finished future, re-raising what it raised."""
    if future.cancelled():
        raise asyncio.CancelledError
    exception = future.exception()
    if exception is not None:
        raise exception
    return future.result()


async def _abandon(future: "asyncio.Future[T]") -> None:
    """Cancel a future and wait until it has unwound.

    Cancelling without waiting leaves an async generator mid-frame, and a
    cleanup that closes it later sees "already running".
    """
    if future.done():
        return
    future.cancel()
    with suppress(asyncio.CancelledError, Exception):
        await future


async def stall_tolerant_wait(
    awaitable: Awaitable[T],
    timeout: float,
    description: Optional[str] = None,
) -> T:
    """Await ``awaitable`` with ``timeout`` seconds of runnable time.

    The wall-clock bound arms first, so a deadline that expires while the
    loop runs is a real silence and fails the awaitable as before. One
    that expires during a whole-process freeze re-arms for the budget the
    freeze left, and only time the process could spend on the work counts
    against ``timeout``.
    """
    if timeout <= 0:
        return await awaitable
    future: "asyncio.Future[T]" = asyncio.ensure_future(awaitable)
    try:
        started = time.monotonic()
        rearms = 0
        while True:
            remaining = timeout - runnable_seconds(started, time.monotonic())
            try:
                # Shielded: the outer expiry says nothing about the
                # awaitable until the budget is genuinely spent.
                return await asyncio.wait_for(
                    asyncio.shield(future), max(remaining, 0.0)
                )
            except asyncio.TimeoutError:
                if future.done():
                    return _result(future)
                spent = runnable_seconds(started, time.monotonic())
                if spent < timeout and rearms < MAX_REARMS:
                    rearms += 1
                    continue
                await _abandon(future)
                if description:
                    raise asyncio.TimeoutError(
                        f"{description} did not finish within {timeout:g}s"
                    ) from None
                raise
    except BaseException:
        # A caller's cancellation leaves the state a plain ``wait_for``
        # leaves behind: the inner awaitable cancelled and unwound.
        await _abandon(future)
        raise
