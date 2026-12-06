"""Tests for bounds that ignore the time the process spent frozen."""

import asyncio
import time
from typing import Iterator, List

import pytest

from vulquantafs.utils import stall as stall_utils
from vulquantafs.utils import watchdog as watchdog_module
from vulquantafs.utils.watchdog import EventLoopWatchdog


@pytest.fixture
def watchdog() -> Iterator[EventLoopWatchdog]:
    """A watchdog registered as the process's own, without its tick task."""
    dog = EventLoopWatchdog(interval=100.0, warn_after=100.0, dump_after=100.0)
    watchdog_module._active = dog
    yield dog
    watchdog_module._active = None


def record_freeze(dog: EventLoopWatchdog, start: float, end: float) -> None:
    """Put one freeze window into the watchdog, as its tick would."""
    dog._freezes.append((start, end))


def test_runnable_seconds_is_the_elapsed_time_without_a_watchdog() -> None:
    started = time.monotonic()

    assert stall_utils.runnable_seconds(started, started + 5.0) == 5.0


def test_runnable_seconds_subtracts_the_frozen_part(
    watchdog: EventLoopWatchdog,
) -> None:
    started = time.monotonic()
    end = started + 10.0
    record_freeze(watchdog, started + 2.0, started + 7.0)

    assert stall_utils.runnable_seconds(started, end) == pytest.approx(5.0)


def test_frozen_within_clips_a_freeze_to_the_window(
    watchdog: EventLoopWatchdog,
) -> None:
    started = time.monotonic()
    record_freeze(watchdog, started - 10.0, started + 1.0)
    record_freeze(watchdog, started + 3.0, started + 30.0)

    # 1 s from the first window, 2 s from the second (clipped at the end).
    assert watchdog.frozen_within(started, started + 5.0) == pytest.approx(3.0)


@pytest.mark.asyncio
async def test_stall_tolerant_wait_returns_the_value() -> None:
    async def work() -> str:
        return "done"

    assert await stall_utils.stall_tolerant_wait(work(), 5.0) == "done"


@pytest.mark.asyncio
async def test_a_non_positive_timeout_means_no_bound() -> None:
    async def work() -> str:
        await asyncio.sleep(0)
        return "unbounded"

    assert await stall_utils.stall_tolerant_wait(work(), 0) == "unbounded"
    assert await stall_utils.stall_tolerant_wait(work(), -1) == "unbounded"


@pytest.mark.asyncio
async def test_a_real_silence_still_times_out(watchdog: EventLoopWatchdog) -> None:
    async def silent() -> None:
        await asyncio.sleep(10.0)

    started = time.monotonic()
    with pytest.raises(asyncio.TimeoutError):
        await stall_utils.stall_tolerant_wait(silent(), 0.05)
    # A bound that fires while the loop runs is not re-armed.
    assert time.monotonic() - started < 5.0


@pytest.mark.asyncio
async def test_a_bound_describes_what_it_gave_up_on(
    watchdog: EventLoopWatchdog,
) -> None:
    async def silent() -> None:
        await asyncio.sleep(10.0)

    with pytest.raises(asyncio.TimeoutError, match="mirror confirm did not finish"):
        await stall_utils.stall_tolerant_wait(
            silent(), 0.05, description="mirror confirm"
        )


@pytest.mark.asyncio
async def test_a_freeze_does_not_spend_the_budget(watchdog: EventLoopWatchdog) -> None:
    """A freeze that outlasts the timeout must not fail the awaitable.

    The freeze window is put into the watchdog before the bound starts, so
    the first expiry lands inside it; the bound has to re-arm and let the
    work finish afterwards.
    """

    async def slow_but_alive() -> str:
        await asyncio.sleep(0.15)
        return "kept"

    started = time.monotonic()
    # The whole first 0.2 s counts as frozen: wall clock runs past the
    # 0.1 s budget without the work having had any time at all.
    record_freeze(watchdog, started, started + 0.2)
    assert await stall_utils.stall_tolerant_wait(slow_but_alive(), 0.1) == "kept"


@pytest.mark.asyncio
async def test_the_rearm_count_is_bounded(watchdog: EventLoopWatchdog) -> None:
    """A bound cannot be renewed forever, however the watchdog reports."""
    release = asyncio.Event()

    async def never() -> None:
        await release.wait()

    # A freeze window covering all of time: every expiry looks free.
    started = time.monotonic()
    record_freeze(watchdog, started - 1000.0, started + 1000.0)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(stall_utils, "MAX_REARMS", 2)
        with pytest.raises(asyncio.TimeoutError):
            await stall_utils.stall_tolerant_wait(never(), 0.01)
    release.set()


@pytest.mark.asyncio
async def test_a_failing_awaitable_raises_its_own_error() -> None:
    async def broken() -> None:
        raise ValueError("backend said no")

    with pytest.raises(ValueError, match="backend said no"):
        await stall_utils.stall_tolerant_wait(broken(), 5.0)


@pytest.mark.asyncio
async def test_a_cancelled_caller_cancels_the_work() -> None:
    cancelled: List[bool] = []

    async def work() -> None:
        try:
            await asyncio.sleep(10.0)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    task = asyncio.ensure_future(stall_utils.stall_tolerant_wait(work(), 5.0))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert cancelled == [True]


@pytest.mark.asyncio
async def test_a_timed_out_awaitable_is_cancelled_and_unwound() -> None:
    cancelled: List[bool] = []

    async def work() -> None:
        try:
            await asyncio.sleep(10.0)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    with pytest.raises(asyncio.TimeoutError):
        await stall_utils.stall_tolerant_wait(work(), 0.05)

    assert cancelled == [True]


@pytest.mark.asyncio
async def test_a_cancelled_awaitable_reports_cancellation() -> None:
    async def work() -> None:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await stall_utils.stall_tolerant_wait(work(), 5.0)
