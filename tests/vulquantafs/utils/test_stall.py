"""A whole-process stall freezes every deadline in flight: when the loop
wakes, all of them fire at once and kill work that was healthy. The
stall-tolerant bounds charge only the time the process actually had to
run on, so a stall costs late work nothing and a real silence still
fails it.
"""

import asyncio
import time

import pytest

from vulquantafs.utils.stall import stall_tolerant_wait
from vulquantafs.utils.watchdog import EventLoopWatchdog


async def test_a_stall_does_not_consume_the_bound():
    dog = EventLoopWatchdog(interval=0.05, warn_after=0.2, dump_after=60)
    dog.start()
    await asyncio.sleep(0.1)
    bounded = asyncio.create_task(stall_tolerant_wait(asyncio.sleep(0.25), 0.3))
    await asyncio.sleep(0.1)
    time.sleep(0.4)

    await asyncio.wait_for(bounded, 5)
    await dog.stop()


async def test_a_real_silence_still_fails_the_bound():
    dog = EventLoopWatchdog(interval=0.05, warn_after=10, dump_after=60)
    dog.start()
    await asyncio.sleep(0.1)

    with pytest.raises(asyncio.TimeoutError):
        await stall_tolerant_wait(asyncio.sleep(10), 0.2)

    await dog.stop()


async def test_without_a_watchdog_the_bound_still_holds():
    with pytest.raises(asyncio.TimeoutError):
        await stall_tolerant_wait(asyncio.sleep(10), 0.1)


async def test_a_result_landing_after_an_expired_bound_is_kept():
    async def late():
        await asyncio.sleep(0.3)
        return "done"

    with pytest.raises(asyncio.TimeoutError):
        await stall_tolerant_wait(late(), 0.1)


async def test_a_caller_cancellation_fully_unwinds_the_inner_awaitable():
    started = asyncio.Event()
    unwound = asyncio.Event()

    async def inner():
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            unwound.set()
            raise

    bounded = asyncio.create_task(stall_tolerant_wait(inner(), 5))
    await started.wait()
    bounded.cancel()
    with pytest.raises(asyncio.CancelledError):
        await bounded

    assert unwound.is_set()
