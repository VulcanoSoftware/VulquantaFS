"""The event loop is the one thing every server shares: when a call
holds it, every session goes silent at once. The watchdog measures how
long that lasts and, while it lasts, has a sampler thread print the main
thread's stack -- the evidence the log itself cannot record.
"""

import asyncio
import gc
import time

import pytest

from vulquantafs.utils import watchdog
from vulquantafs.utils.watchdog import EventLoopWatchdog


async def test_a_stalled_loop_is_reported_once_the_loop_runs_again(caplog):
    dog = EventLoopWatchdog(interval=0.05, warn_after=0.2, dump_after=60)
    dog.start()
    await asyncio.sleep(0.1)
    time.sleep(0.3)
    await asyncio.sleep(0.2)
    await dog.stop()

    warnings = [
        record for record in caplog.records if "did not run for" in record.getMessage()
    ]
    assert warnings


async def test_a_needed_look_reports_the_stalled_thread(caplog):
    dog = EventLoopWatchdog(interval=0.05, warn_after=0.2, dump_after=0.2)
    dog.start()
    await asyncio.sleep(0.1)
    time.sleep(0.4)
    await asyncio.sleep(0.3)
    await dog.stop()

    dumps = [
        record for record in caplog.records if "has not run for" in record.getMessage()
    ]
    assert dumps
    assert "test_watchdog.py" in dumps[0].getMessage()


async def test_a_stall_below_the_dump_threshold_still_dumps_its_stack(caplog):
    dog = EventLoopWatchdog(interval=0.05, warn_after=0.2, dump_after=60)
    dog.start()
    await asyncio.sleep(0.1)
    time.sleep(0.4)
    await asyncio.sleep(0.3)
    await dog.stop()

    dumps = [
        record for record in caplog.records if "has not run for" in record.getMessage()
    ]
    assert dumps
    assert "test_watchdog.py" in dumps[0].getMessage()


async def test_repeated_stalls_in_the_same_place_dump_once(caplog):
    dog = EventLoopWatchdog(interval=0.05, warn_after=0.2, dump_after=60)
    dog.start()
    await asyncio.sleep(0.1)
    # Both stalls block on the same line, so the sampler sees the same
    # stack twice and only the first one earns the full dump.
    for _ in range(2):
        time.sleep(0.4)
        await asyncio.sleep(0.2)
    await asyncio.sleep(0.1)
    await dog.stop()

    dumps = [
        record for record in caplog.records if "sampled stack" in record.getMessage()
    ]
    repeats = [
        record
        for record in caplog.records
        if "matches the previous dump" in record.getMessage()
    ]
    assert len(dumps) == 1
    assert repeats


def test_a_changed_stack_dumps_again_immediately():
    dog = EventLoopWatchdog()
    assert dog._dump_due("socket.send", 100.0)
    assert not dog._dump_due("socket.send", 150.0)
    assert dog._suppressed_dumps == 1
    assert not dog._dump_due("socket.send", 699.0)
    assert dog._suppressed_dumps == 2
    # A different blocker is new evidence and is dumped at once, and the
    # redump clock restarts with it.
    assert dog._dump_due("socket.recv", 700.0)
    assert dog._suppressed_dumps == 0
    assert not dog._dump_due("socket.recv", 800.0)


def test_the_gc_pause_logger_is_installed_once():
    watchdog._gc_pause_logger_installed = False
    if (
        watchdog._gc_pause_callback is not None
        and watchdog._gc_pause_callback in gc.callbacks
    ):
        gc.callbacks.remove(watchdog._gc_pause_callback)
    before = len(gc.callbacks)
    watchdog.install_gc_pause_logger()
    watchdog.install_gc_pause_logger()
    assert len(gc.callbacks) == before + 1


def test_a_slow_gc_pause_is_logged(caplog, mocker):
    watchdog.install_gc_pause_logger()
    mocker.patch.object(watchdog, "GC_PAUSE_LOG_SECONDS", 0.0)
    caplog.clear()
    gc.collect()

    pauses = [
        record
        for record in caplog.records
        if "garbage collection" in record.getMessage()
    ]
    assert pauses


def test_a_quick_gc_pause_stays_silent(caplog):
    watchdog.install_gc_pause_logger()
    caplog.clear()
    gc.collect()

    assert not [
        record
        for record in caplog.records
        if "garbage collection" in record.getMessage()
    ]


async def test_a_quiet_loop_stays_silent(caplog):
    dog = EventLoopWatchdog(interval=0.05, warn_after=10, dump_after=60)
    dog.start()
    await asyncio.sleep(0.2)
    await dog.stop()

    assert not [
        record
        for record in caplog.records
        if "did not run for" in record.getMessage()
        or "has not run for" in record.getMessage()
    ]


def test_a_delayed_sampler_does_not_blame_the_recovery_stack(caplog, mocker):
    dog = EventLoopWatchdog(interval=1, dump_after=10)
    dog._last_tick = 0
    clock = mocker.Mock()
    clock.monotonic.side_effect = [0, 62, 62]
    mocker.patch.object(watchdog, "time", clock)
    mocker.patch.object(dog._sampler_stop, "wait", side_effect=[False, True])
    mocker.patch.object(watchdog, "_thread_stack", return_value="socket.recv_into")

    dog._sample()

    assert "sampler itself ran 61.0 seconds late" in caplog.text
    assert "may not identify the blocker" in caplog.text
    assert "socket.recv_into" in caplog.text


# -- stall accounting and stall-tolerant bounds ----------------------------
#
# A store bound is meant to measure the store's silence. A frozen loop
# silences every store at once, and plain deadlines would all expire the
# moment the loop resumed -- the outage scenario in which a healthy
# mirror was marked dead and a write was left without any store to
# fail over to. The watchdog records the frozen windows so
# stall_tolerant_timeout can hand them back to the live bounds.


async def test_a_stall_is_reported_as_stalled_time():
    dog = EventLoopWatchdog(
        interval=0.05, warn_after=60, dump_after=60, record_after=0.2
    )
    dog.start()
    await asyncio.sleep(0.1)
    start = time.monotonic()
    time.sleep(0.35)
    await asyncio.sleep(0.2)
    end = time.monotonic()

    stalled = dog.stalled_between(start - 1, end + 1)
    assert 0.2 <= stalled <= 0.6
    # A window that opens after the stall holds no frozen time.
    assert dog.stalled_between(end, end + 60) == 0
    await dog.stop()
    # The bound registry is emptied with the watchdog.
    assert not dog._bounded


async def test_a_stall_does_not_burn_a_tolerant_bound():
    dog = EventLoopWatchdog(
        interval=0.05, warn_after=60, dump_after=60, record_after=0.2
    )
    dog.start()
    try:
        # 0.2 s of the 0.3 s budget is spent running; the 0.4 s freeze is
        # handed back, so the remaining 0.15 s sleep fits.
        async with watchdog.stall_tolerant_timeout(0.3):
            await asyncio.sleep(0.1)
            time.sleep(0.4)
            await asyncio.sleep(0.15)
    except TimeoutError:
        raise AssertionError("the frozen seconds were counted against the bound")
    finally:
        await dog.stop()


async def test_a_tolerant_bound_still_fires_on_real_silence():
    dog = EventLoopWatchdog(
        interval=0.05, warn_after=60, dump_after=60, record_after=0.2
    )
    dog.start()
    try:
        with pytest.raises(TimeoutError):
            async with watchdog.stall_tolerant_timeout(0.2):
                await asyncio.sleep(0.5)
    finally:
        await dog.stop()


async def test_a_bound_kept_past_its_budget_is_dropped_from_the_registry():
    dog = EventLoopWatchdog(
        interval=0.05, warn_after=60, dump_after=60, record_after=0.2
    )
    dog.start()
    try:
        with pytest.raises(TimeoutError):
            async with watchdog.stall_tolerant_timeout(0.15):
                await asyncio.sleep(0.4)
        await asyncio.sleep(0.1)
        assert not dog._bounded
    finally:
        await dog.stop()


async def test_without_a_watchdog_the_bound_is_a_plain_deadline():
    assert watchdog._active is None
    with pytest.raises(TimeoutError):
        async with watchdog.stall_tolerant_timeout(0.1):
            await asyncio.sleep(0.3)


def test_the_sampler_reads_resident_memory_on_linux():
    resident = watchdog._resident_mib()

    if resident is None:
        pytest.skip("no /proc/self/statm on this platform")
    assert resident > 0
