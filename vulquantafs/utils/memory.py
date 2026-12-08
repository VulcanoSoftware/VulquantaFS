"""A soft ceiling on the memory the server uses (``memory.max_mb``).

Python cannot be capped from the inside without crashing it at an arbitrary
allocation, so this is a governor and not a wall. A thread reads the
resident size of the process every second. Close to the limit it frees what
can be freed (garbage collection, and the allocator's unused pages going back
to the system) and holds back new work: SFTP uploads wait for room before
their next chunk, and new SFTP sessions are refused until the process is below
the limit again. Work already running is never interrupted, so a process
whose steady state needs more than the limit stays above it; the log then
says so, and the limit has to be raised (or the number of bots lowered).
"""

import asyncio
import ctypes
import gc
import logging
import os
import sys
import threading
import time
from typing import Optional

logger = logging.getLogger(__name__)

# Uploads and sessions are held back from this share of the limit...
PRESSURE_SHARE = 0.85
# ...until the process is back below this one, so the state does not flap.
RELIEF_SHARE = 0.75
CHECK_SECONDS = 1.0
MINIMUM_LIMIT_MB = 256


def resident_bytes() -> Optional[int]:
    """The memory the process holds right now; ``None`` without ``/proc``."""
    try:
        with open("/proc/self/statm") as fp:
            return int(fp.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        return None


def _give_back_to_the_system() -> None:
    gc.collect()
    if sys.platform.startswith("linux"):
        try:
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except (OSError, AttributeError):
            pass


class MemoryGovernor:
    def __init__(self) -> None:
        self.limit_bytes = 0
        self.pressure = False
        self.over = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def enabled(self) -> bool:
        return self.limit_bytes > 0

    def configure(self, max_mb: int) -> None:
        self.limit_bytes = max(0, max_mb) * 1024 * 1024
        self.pressure = self.over = False

    def start(self) -> None:
        if not self.enabled or self._thread is not None:
            return
        if resident_bytes() is None:
            logger.warning(
                "memory.max_mb is set but this platform does not report the "
                "memory of the process; the limit is not enforced"
            )
            return
        logger.info(
            "Memory limit: %d MiB (new work is held back from %d MiB)",
            self.limit_bytes // 2**20,
            int(self.limit_bytes * PRESSURE_SHARE) // 2**20,
        )
        self._thread = threading.Thread(
            target=self._watch, name="memory-governor", daemon=True
        )
        self._thread.start()

    async def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            await asyncio.to_thread(thread.join, 2)
        self.pressure = self.over = False

    def check(self) -> None:
        """One look at the process; the thread calls it every second."""
        rss = resident_bytes()
        if rss is None or not self.enabled:
            return
        was_pressed = self.pressure
        self.over = rss >= self.limit_bytes
        if rss >= self.limit_bytes * PRESSURE_SHARE:
            self.pressure = True
        elif rss < self.limit_bytes * RELIEF_SHARE:
            self.pressure = False
        if self.pressure and not was_pressed:
            _give_back_to_the_system()
            after = resident_bytes() or rss
            logger.warning(
                "Memory use is %d MiB of the %d MiB limit (%d MiB after "
                "cleaning up); holding back new uploads and SFTP sessions",
                rss // 2**20,
                self.limit_bytes // 2**20,
                after // 2**20,
            )
            self.over = after >= self.limit_bytes
        elif was_pressed and not self.pressure:
            logger.info(
                "Memory use is back to %d MiB; accepting new work again",
                rss // 2**20,
            )

    def _watch(self) -> None:
        while not self._stop.wait(CHECK_SECONDS):
            try:
                self.check()
            except Exception:
                logger.exception("The memory governor failed to check")

    async def wait_for_room(self, timeout: float) -> bool:
        """Wait until the process is out of memory pressure; ``False`` when
        it still is after ``timeout`` seconds (the caller then carries on:
        waiting for ever could stall the very work that frees memory)."""
        deadline = time.monotonic() + timeout
        while self.pressure:
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.25)
        return True


governor = MemoryGovernor()
