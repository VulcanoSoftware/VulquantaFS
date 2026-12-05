"""Bounds that only count the time the loop was actually running."""

import asyncio
import time

import pytest

from vulquantafs.utils.stall import stall_tolerant_wait


@pytest.fixture(autouse=True)
def short_slices(mocker):
    mocker.patch("vulquantafs.utils.stall.STALL_SLICE_SECONDS", 0.05)


async def test_returns_the_result_and_passes_errors_on():
    async def ok():
        return 7

    async def boom():
        raise KeyError("x")

    assert await stall_tolerant_wait(ok(), 1) == 7
    with pytest.raises(KeyError):
        await stall_tolerant_wait(boom(), 1)


async def test_real_silence_times_out_and_cancels_the_work():
    work = asyncio.ensure_future(asyncio.sleep(10))
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await stall_tolerant_wait(work, 0.2)
    assert work.cancelled()
    assert time.monotonic() - started < 2


async def test_a_frozen_loop_does_not_consume_the_budget():
    async def several_steps():
        for _ in range(4):
            await asyncio.sleep(0.05)
        return "done"

    asyncio.get_running_loop().call_later(0.07, time.sleep, 1.0)

    assert await stall_tolerant_wait(several_steps(), 0.6) == "done"


async def test_cancelling_the_caller_cancels_the_work():
    work = asyncio.ensure_future(asyncio.sleep(10))
    waiter = asyncio.create_task(stall_tolerant_wait(work, 5))
    await asyncio.sleep(0.1)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert work.cancelled()
