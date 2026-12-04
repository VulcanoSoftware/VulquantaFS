"""Warn about (and dump evidence of) event-loop stalls.

A stall freezes everything at once -- every SFTP session, the HTTP API
and the bot gateways go silent, and the log records nothing over the
whole stall. The watchdog measures how long the loop did not run, and a
sampler thread prints the event-loop thread's Python stack. If the sampler
also missed its deadline, the stack may show where the loop resumed rather
than what stalled it.

The measured stalls are also handed to :func:`stall_tolerant_timeout`, so
a store bound that is supposed to measure the store's silence does not
spend its budget on a frozen loop: during the 15 second stall of an
outage test every live deadline (Discord's 12 s part confirm, the 8 s
descriptor window, Telegram's RPC bound) would otherwise expire at once
on recovery, mark perfectly healthy stores as dead and leave a write
without any store to fail over to.
"""

import asyncio
import logging
import os
import sys
import threading
import time
import traceback
from collections import deque
from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 1.0
WARN_LAG_SECONDS = 5.0
DUMP_LAG_SECONDS = 10.0
STACK_FRAME_LIMIT = 15

# How often the sampler reports the process's resident memory. The sampler
# thread keeps running while the event loop is frozen, so the memory curve
# of a stall -- the hours of growth that end in swap-thrash -- lands in the
# log even then, one line a minute.
RSS_LOG_INTERVAL_SECONDS = 60.0
MIB = 1024 * 1024

# A heartbeat gap counts as a stall worth compensating for once it is
# this wide; smaller gaps are ordinary scheduler jitter that no store
# bound would notice.
RECORD_STALL_SECONDS = 1.0

# How far back stall intervals are kept. A registered timeout only ever
# asks about the window since it was entered, so a few minutes cover
# every live bound; the cap keeps a pathological stall diary bounded.
STALL_HISTORY_SECONDS = 600.0

# The watchdog only sees the loop again once the stall is over, so the
# extension of a registered deadline happens on recovery. This is safe
# against the expired asyncio timer: the heartbeat's own timer expires
# at most CHECK_INTERVAL_SECONDS into a stall, always before the store
# bounds it protects (they are configured in seconds, not fractions),
# and the loop runs expired timers in deadline order -- the heartbeat
# therefore reschedules (and thereby cancels) an already expired bound
# before the loop delivers its cancel to the protected task.


def _resident_mib() -> Optional[float]:
    """The process's resident memory in MiB, or ``None`` where unavailable."""
    try:
        with open("/proc/self/statm", "rb") as statm:
            fields = statm.read().split()
        return int(fields[1]) * os.sysconf("SC_PAGE_SIZE") / MIB
    except (OSError, IndexError, ValueError):
        return None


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
        record_after: float = RECORD_STALL_SECONDS,
    ):
        self._interval = interval
        self._warn_after = warn_after
        self._dump_after = dump_after
        self._record_after = record_after
        self._last_tick = time.monotonic()
        self._next_rss_log = 0.0
        self._closing = asyncio.Event()
        self._sampler_stop = threading.Event()
        self._task: Optional[asyncio.Task[None]] = None
        self._handle: Optional[asyncio.TimerHandle] = None
        self._loop_thread: Optional[int] = None
        # Stall windows (start, end) on ``time.monotonic()``, which is the
        # clock the default event loop runs on; bounds registered through
        # :func:`stall_tolerant_timeout` live on the same clock.
        self._stalls: deque = deque()
        # The live store bounds this watchdog keeps stall-free, oldest
        # first so an exit pops its entry cheaply.
        self._bounded: deque = deque()

    def start(self) -> None:
        global _active
        self._task = asyncio.get_running_loop().create_task(self.run())
        _active = self

    async def stop(self) -> None:
        global _active
        self._closing.set()
        self._sampler_stop.set()
        if self._task is not None and not self._task.done():
            await self._task
        self._bounded.clear()
        if _active is self:
            _active = None

    async def run(self) -> None:
        self._loop_thread = threading.get_ident()
        self._last_tick = time.monotonic()
        sampler = threading.Thread(
            target=self._sample, name="loop-stall-sampler", daemon=True
        )
        sampler.start()
        loop = asyncio.get_running_loop()
        # The heartbeat is a raw timer callback, not a waiting task: a
        # task that wakes from a frozen sleep needs extra loop turns
        # before its body runs, and an expired asyncio.Timeout would
        # cancel its target first. A callback runs in the same ready
        # batch, ahead of every expired store bound (deadline order), so
        # the extension below always wins the race.
        self._beat(loop)
        await self._closing.wait()
        if self._handle is not None:
            self._handle.cancel()

    def _beat(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._closing.is_set():
            return
        now = time.monotonic()
        frozen = now - self._last_tick
        self._last_tick = now
        if frozen >= self._record_after:
            self._record_stall(now - frozen, now)
        if frozen >= self._warn_after:
            logger.warning("The event loop did not run for %.1f seconds", frozen)
        self._handle = loop.call_at(now + self._interval, self._beat, loop)

    # -- stall accounting --------------------------------------------------

    def _record_stall(self, start: float, end: float) -> None:
        """Remember one frozen window and push the stall into every bound
        that was live while the loop was gone."""
        self._stalls.append((start, end))
        cutoff = end - STALL_HISTORY_SECONDS
        while self._stalls and self._stalls[0][1] < cutoff:
            self._stalls.popleft()
        for entry in list(self._bounded):
            entry.extend(end)

    def stalled_between(self, start: float, end: float) -> float:
        """How much of ``[start, end]`` (monotonic) the loop spent frozen.

        Both ends and every recorded stall share the monotonic clock; the
        watchdog itself only runs on the event loop, so no locking is
        needed for callers that live on the loop too.
        """
        total = 0.0
        for stall_start, stall_end in self._stalls:
            overlap = min(stall_end, end) - max(stall_start, start)
            if overlap > 0:
                total += overlap
        return total

    def register_bound(self, timeout: "asyncio.Timeout", budget: float) -> "Bound":
        """Keep ``timeout`` stall-free for ``budget`` seconds of healthy
        loop time. The returned handle must be given back through
        :meth:`Bound.release` when the ``async with`` leaves."""
        bound = Bound(self, timeout, time.monotonic(), budget)
        self._bounded.append(bound)
        return bound

    def _drop_bound(self, bound: "Bound") -> None:
        try:
            self._bounded.remove(bound)
        except ValueError:
            pass

    def _sample(self) -> None:
        while True:
            deadline = time.monotonic() + self._interval
            if self._sampler_stop.wait(self._interval):
                return
            now = time.monotonic()
            late_by = now - deadline
            stalled_for = now - self._last_tick
            if now >= self._next_rss_log:
                self._next_rss_log = now + RSS_LOG_INTERVAL_SECONDS
                resident = _resident_mib()
                if resident is not None:
                    logger.info("Process memory usage: %.1f MiB resident", resident)
            if late_by >= self._dump_after:
                logger.warning(
                    "The watchdog sampler itself ran %.1f seconds late; "
                    "a stack sampled at recovery may not identify the blocker",
                    late_by,
                )
            if stalled_for < self._dump_after:
                continue
            stack = _thread_stack(self._loop_thread)
            if stack is not None:
                logger.warning(
                    "The event-loop thread has not run for %.1f seconds; "
                    "sampled stack:\n%s",
                    stalled_for,
                    stack,
                )
            # One dump per stall: wait for the loop to tick again (or
            # the shutdown) before the sampler may look at it next.
            while time.monotonic() - self._last_tick >= self._interval:
                if self._sampler_stop.wait(self._interval):
                    return


class Bound:
    """One live :class:`asyncio.Timeout` the watchdog compensates.

    :meth:`extend` recomputes the deadline after a stall: the budget may
    only be spent while the loop actually ran, so every frozen second is
    added back onto the deadline. A timeout that already fired or whose
    ``async with`` has left (each makes ``reschedule`` raise) is dropped
    from the registry instead.
    """

    def __init__(
        self,
        watchdog: EventLoopWatchdog,
        timeout: "asyncio.Timeout",
        entered: float,
        budget: float,
    ):
        self._watchdog = watchdog
        self._timeout = timeout
        self._entered = entered
        self._budget = budget

    def extend(self, now: float) -> None:
        healthy_spent = (now - self._entered) - self._watchdog.stalled_between(
            self._entered, now
        )
        remaining = self._budget - healthy_spent
        if remaining < 0.0:
            remaining = 0.0
        try:
            self._timeout.reschedule(now + remaining)
        except RuntimeError:
            self._watchdog._drop_bound(self)

    def release(self) -> None:
        self._watchdog._drop_bound(self)


# The watchdog of the running process; ``None`` outside ``main()`` (in
# tests, or in embedded uses) makes the tolerant bounds plain
# ``asyncio.timeout`` ones.
_active: Optional[EventLoopWatchdog] = None


@asynccontextmanager
async def stall_tolerant_timeout(seconds: Optional[float]) -> AsyncIterator[None]:
    """:func:`asyncio.timeout` that does not count loop stalls as store
    silence.

    The bounds around store calls exist to turn a silent backend into an
    error the failover can act on. A frozen loop silences every backend
    at once without any of them being at fault, and every plain deadline
    would expire the moment the loop resumed -- turning one slow store
    plus a hiccup into a failed write with no healthy store left. This
    context manager registers its deadline with the running watchdog,
    which pushes the deadline out again by the seconds the loop was
    frozen while the bound was live; the store's own silence still
    consumes the budget at the normal rate.

    Without a running watchdog (tests, embedding) this is exactly
    ``asyncio.timeout(seconds)``.
    """
    watchdog = _active
    if watchdog is None or seconds is None:
        async with asyncio.timeout(seconds):
            yield
        return
    async with asyncio.timeout(seconds) as timeout:
        bound = watchdog.register_bound(timeout, seconds)
        try:
            yield
        finally:
            bound.release()
