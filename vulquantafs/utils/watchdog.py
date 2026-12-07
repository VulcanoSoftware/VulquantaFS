"""Warn about (and dump evidence of) event-loop stalls.

A stall freezes everything at once -- every SFTP session, the HTTP API
and the bot gateways go silent, and the log records nothing over the
whole stall. The watchdog measures how long the loop did not run, and a
sampler thread prints the event-loop thread's Python stack. If the sampler
also missed its deadline, the stack may show where the loop resumed rather
than what stalled it.
"""

import asyncio
import logging
import sys
import threading
import time
import traceback
from collections import deque
from typing import Deque, Optional, Tuple

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 1.0
WARN_LAG_SECONDS = 5.0
DUMP_LAG_SECONDS = 10.0
STACK_FRAME_LIMIT = 15

# A stall can last hours: the process may be suspended with the container, or
# swapping so hard that a tick takes minutes. One stack per stall threw away
# every chance to see what the loop was doing during it, so the sampler keeps
# sampling at a slow, bounded rate.
RESAMPLE_SECONDS = 30.0
MAX_DUMPS_PER_STALL = 20

# How many completed freezes are kept for the stall-tolerant bounds. A
# bound only ever asks about the last few seconds, so a short history
# is plenty and it cannot grow without end on a long-running process.
FREEZE_HISTORY = 64

_active: Optional["EventLoopWatchdog"] = None


def active_watchdog() -> Optional["EventLoopWatchdog"]:
    """The watchdog of this process, once one has been started."""
    return _active


def _thread_stack(ident: Optional[int]) -> Optional[str]:
    """The Python frames of the thread ``ident`` at call time, or ``None``
    when the thread is gone or sits inside a call without a Python frame."""
    if ident is None:
        return None
    frame = sys._current_frames().get(ident)
    if frame is None:
        return None
    return "".join(traceback.format_stack(frame, limit=STACK_FRAME_LIMIT)).strip()


class EventLoopWatchdog:
    """One task measures loop responsiveness; one daemon thread samples it.

    The sampler can be late too, for example when the process is suspended
    or a native call holds the GIL. Report its own delay separately rather
    than attributing the stall to whichever frame is observed on recovery.
    """

    def __init__(
        self,
        interval: float = CHECK_INTERVAL_SECONDS,
        warn_after: float = WARN_LAG_SECONDS,
        dump_after: float = DUMP_LAG_SECONDS,
    ):
        self._interval = interval
        self._warn_after = warn_after
        self._dump_after = dump_after
        self._last_tick = time.monotonic()
        self._closing = asyncio.Event()
        self._sampler_stop = threading.Event()
        self._task: Optional[asyncio.Task[None]] = None
        self._loop_thread: Optional[int] = None
        # Completed freezes as (start, end) on the monotonic clock, oldest
        # first. Read by the stall-tolerant bounds through frozen_within().
        self._freezes: Deque[Tuple[float, float]] = deque(maxlen=FREEZE_HISTORY)

    def start(self) -> None:
        global _active
        _active = self
        self._task = asyncio.get_running_loop().create_task(self.run())

    async def stop(self) -> None:
        global _active
        self._closing.set()
        self._sampler_stop.set()
        if self._task is not None and not self._task.done():
            await self._task
        if _active is self:
            _active = None

    def frozen_within(self, start: float, end: float) -> float:
        """How long the loop was frozen inside ``[start, end]``.

        Work that merely was not scheduled during a whole-process stall is
        not slow work, so a stall-tolerant bound subtracts this from its
        elapsed time instead of failing a healthy operation on recovery.
        """
        if end <= start:
            return 0.0
        frozen = sum(
            max(0.0, min(end, freeze_end) - max(start, freeze_start))
            for freeze_start, freeze_end in self._freezes
        )
        # A freeze the task has not recorded yet counts too. It appends
        # the window only on its first tick back, and the resumed loop may
        # run an expiring bound before that tick: without the in-progress
        # window the bound would see zero frozen time and fail at exactly
        # the recovery it exists to survive.
        unfinished = end - max(start, self._last_tick)
        if unfinished > 0 and end - self._last_tick >= self._interval:
            frozen += unfinished
        return min(frozen, end - start)

    async def run(self) -> None:
        self._loop_thread = threading.get_ident()
        self._last_tick = time.monotonic()
        sampler = threading.Thread(
            target=self._sample, name="loop-stall-sampler", daemon=True
        )
        sampler.start()
        while True:
            self._last_tick = time.monotonic()
            try:
                await asyncio.wait_for(self._closing.wait(), timeout=self._interval)
                return
            except asyncio.TimeoutError:
                pass
            frozen = time.monotonic() - self._last_tick
            # A tick missed by more than one interval is a real stall, not
            # timer jitter: remember it for the stall-tolerant bounds.
            if frozen >= self._interval:
                self._freezes.append((self._last_tick, time.monotonic()))
            if frozen >= self._warn_after:
                logger.warning("The event loop did not run for %.1f seconds", frozen)

    def _sample(self) -> None:
        dumps = 0
        since_dump = 0.0
        gave_up = False
        previous = time.monotonic()
        while not self._sampler_stop.wait(self._interval):
            now = time.monotonic()
            late_by = now - previous - self._interval
            previous = now
            if late_by >= self._dump_after:
                logger.warning(
                    "The watchdog sampler itself ran %.1f seconds late; "
                    "a stack sampled at recovery may not identify the blocker",
                    late_by,
                )
            stalled_for = now - self._last_tick
            if stalled_for < self._interval:
                # The loop is back. The next stall gets its own budget, so a
                # server that freezes repeatedly is not silenced by the first.
                dumps = 0
                since_dump = 0.0
                gave_up = False
                continue
            if stalled_for < self._dump_after:
                continue
            since_dump += self._interval
            if dumps and since_dump < RESAMPLE_SECONDS:
                continue
            since_dump = 0.0
            if dumps >= MAX_DUMPS_PER_STALL:
                if not gave_up:
                    gave_up = True
                    logger.warning(
                        "The event loop has not run for %.1f seconds; stopped "
                        "sampling this stall after %d stacks",
                        stalled_for,
                        dumps,
                    )
                continue
            dumps += 1
            stack = _thread_stack(self._loop_thread)
            if stack is None:
                # No Python frame means the loop sits in a call the
                # interpreter cannot interrupt, which is exactly the case a
                # stack dump would otherwise misreport as "no evidence".
                logger.warning(
                    "The event-loop thread has not run for %.1f seconds and "
                    "holds no Python frame; it is inside a call that cannot "
                    "be interrupted",
                    stalled_for,
                )
            else:
                logger.warning(
                    "The event-loop thread has not run for %.1f seconds; "
                    "sampled stack (#%d):\n%s",
                    stalled_for,
                    dumps,
                    stack,
                )
