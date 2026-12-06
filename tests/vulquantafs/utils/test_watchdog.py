"""The event loop is the one thing every server shares: when a call
holds it, every session goes silent at once. The watchdog measures how
long that lasts and, while it lasts, has a sampler thread print the main
thread's stack -- the evidence the log itself cannot record.
"""

import asyncio
import time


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


# ---- The freeze history -------------------------------------------------
#
# The stall-tolerant bounds ask the watchdog how much of a window the loop
# could not run in; the answers have to be right even for a freeze that is
# still in progress, because a bound may expire at the exact moment the
# loop resumes.


def test_a_short_lag_is_not_a_freeze() -> None:
    dog = EventLoopWatchdog(interval=1.0)

    assert dog.frozen_within(0.0, 1.0) == 0.0


def test_a_freeze_the_tick_recorded_counts() -> None:
    dog = EventLoopWatchdog(interval=1.0)
    dog._freezes.append((10.0, 20.0))

    assert dog.frozen_within(12.0, 15.0) == 3.0
    assert dog.frozen_within(0.0, 30.0) == 10.0


def test_freezes_are_clipped_to_the_asked_window() -> None:
    dog = EventLoopWatchdog(interval=1.0)
    dog._freezes.append((10.0, 20.0))

    assert dog.frozen_within(5.0, 12.0) == 2.0
    assert dog.frozen_within(18.0, 25.0) == 2.0
    assert dog.frozen_within(20.0, 30.0) == 0.0


def test_the_frozen_time_never_exceeds_the_window() -> None:
    dog = EventLoopWatchdog(interval=1.0)
    dog._freezes.append((0.0, 100.0))

    assert dog.frozen_within(10.0, 11.0) == 1.0


def test_an_empty_window_is_never_frozen() -> None:
    dog = EventLoopWatchdog(interval=1.0)
    dog._freezes.append((0.0, 100.0))

    assert dog.frozen_within(5.0, 5.0) == 0.0
    assert dog.frozen_within(6.0, 5.0) == 0.0


def test_a_freeze_still_in_progress_counts() -> None:
    """The tick records a freeze only on its first run back.

    A bound that expires just then saw the freeze too, so the window that
    started before the last tick has to be reported before the tick has
    appended it.
    """
    dog = EventLoopWatchdog(interval=1.0)
    dog._last_tick = 10.0

    # 10.0 -> 14.0 has not been recorded yet; the loop was gone for it.
    assert dog.frozen_within(10.0, 14.0) == 4.0


def test_the_history_is_bounded() -> None:
    dog = EventLoopWatchdog(interval=1.0)

    for start in range(watchdog.FREEZE_HISTORY + 10):
        dog._freezes.append((float(start), float(start) + 0.5))

    assert len(dog._freezes) == watchdog.FREEZE_HISTORY
    # The oldest entries were dropped, the newest kept.
    assert dog._freezes[-1] == (
        float(watchdog.FREEZE_HISTORY + 9),
        float(watchdog.FREEZE_HISTORY + 9) + 0.5,
    )


def test_active_watchdog_follows_start_and_stop() -> None:
    async def scenario() -> None:
        dog = EventLoopWatchdog(interval=1.0)
        dog.start()
        assert watchdog.active_watchdog() is dog
        await dog.stop()
        assert watchdog.active_watchdog() is None

    asyncio.run(scenario())
