"""What the process costs, and the three cheap knobs that keep it in bounds.

The field tests kept showing the server holding memory the kernel could
not take back: RSS climbed while the caches were steady, and a small host
ended up swapping instead of serving. Nothing leaked in the sense of
Python objects -- the allocator was holding it. glibc grows a heap arena
per thread that allocates, each with its own free lists, and freed memory
stays in those lists rather than going back to the kernel; a process with
dozens of threads therefore keeps a little slack per thread forever, and
the trimming the allocator does on its own is rare and conservative.

Four things, all cheap enough to run for the life of the process:

* keep every buffer a transfer moves (512 KiB upload chunks, 1 MiB staged
  pieces) on the mmap path (``mallopt(M_MMAP_THRESHOLD, 256 KiB)``), so it
  leaves the process when it is freed instead of staying in a free list
  for the next upload. glibc raises that threshold on its own after the
  first large block is freed, and from then on the buffers come out of the
  arenas -- which is why a ten-thousand-file test run grew by about a
  third of a megabyte per file and was killed at the 2 GiB ceiling;
* bound the arenas (``mallopt(M_ARENA_MAX, 2)``), so dozens of threads do
  not mean dozens of heaps each holding their own slack;
* hand the free lists back to the kernel now and then (``malloc_trim``),
  instead of waiting for the allocator to feel like it;
* switch tracemalloc on when the process nears its ceiling, so the one
  snapshot that matters exists when it matters -- it costs a header per
  allocation and a lot of memory itself, so it is not on before that, and
  it goes off again after its window.

The ceiling is the ``memory.max_mb`` setting or, when the container has
one, the cgroup limit -- whichever is lower when both exist: a guard that
waits for more than the cgroup allows would be fighting the limit docker
already enforces, and the kernel wins that fight by killing the process.
"""

import asyncio
import ctypes
import logging
import os
import sys
import time
import tracemalloc
from typing import List, Optional

from vulquantafs.errors import LowMemory

logger = logging.getLogger(__name__)

MIB = 1024 * 1024

# glibc's malloc.h: negative option codes for mallopt, in hex.
M_ARENA_MAX = -8
M_TRIM_THRESHOLD = -1
M_MMAP_THRESHOLD = -3

# Two arenas is enough for the request/response shape of this server: the
# sender, the reader and the metadata writer all allocate, but they do not
# allocate hard at the same time often enough to contend for two locks.
ARENA_MAX = 2

# Every block at least this large is mmapped and unmapped again, whatever
# the allocator would have decided on its own. It has to sit below the
# smallest buffer a transfer allocates (``sftp.upload_buffer_size_mb`` is
# read in 512 KiB pieces, staged data moves in 1 MiB pieces), so a freed
# piece costs the process nothing until the next one. Setting the option
# also turns glibc's dynamic adjustment off: from then on the threshold
# stays where this puts it instead of climbing after the first free.
MMAP_THRESHOLD_BYTES = 256 * 1024

# The free-lists hand-back: run it every so often, and only once the
# process is using more than a quarter of its ceiling -- below that the
# kernel is not under pressure and the syscall would be noise. A quarter
# rather than a half, because a run that grows does so long before the
# ceiling: the FileZilla test was at 44% when it started climbing.
MEMORY_POLL_SECONDS = 5.0
TRIM_INTERVAL_SECONDS = 30.0
TRIM_ABOVE = 0.25

# One line about what the process costs, every few minutes and at INFO:
# the trend over thousands of transfers is what tells a leak (the Python
# heap grows) from retained allocator memory (only the resident size
# does), and a test run that ends in a kill leaves that trend in its log.
MEMORY_LOG_SECONDS = 300.0

# tracemalloc at four fifths of the ceiling. Below that the ceiling is far
# away; above it, the next allocation is the interesting one.
TRACEMALLOC_AT = 0.8
TRACEMALLOC_WINDOW_SECONDS = 600.0
TRACEMALLOC_FRAMES = 15
TRACEMALLOC_TOP = 10

# Admission: new work is refused once the process is this close to the
# ceiling. Uploads and sessions already running are never cut.
REFUSE_AT = 0.9


def _read_text(path: str) -> Optional[str]:
    try:
        with open(path, "r") as file:
            return file.read()
    except OSError:
        return None


def _read_int(path: str) -> Optional[int]:
    contents = _read_text(path)
    if contents is None:
        return None
    try:
        return int(contents.strip())
    except ValueError:
        return None


def cgroup_limit_bytes() -> Optional[int]:
    """The container's memory cap in bytes, when one is set."""
    for path, unlimited in (
        ("/sys/fs/cgroup/memory.max", "max"),
        ("/sys/fs/cgroup/memory/memory.limit_in_bytes", str(1 << 60)),
    ):
        contents = _read_text(path)
        if contents is None:
            continue
        value = contents.strip()
        if value == unlimited:
            return None
        try:
            limit = int(value)
        except ValueError:
            continue
        # cgroup v1 reports "unlimited" as a number near 2**63.
        return limit if limit < (1 << 60) else None
    return None


def cgroup_usage_bytes() -> Optional[int]:
    """What the cgroup currently charges the process, page cache included."""
    return _read_int("/sys/fs/cgroup/memory.current")


def rss_bytes() -> Optional[int]:
    """The resident set of this process, in bytes."""
    contents = _read_text("/proc/self/statm")
    if contents is None:
        return None
    parts = contents.split()
    if len(parts) < 2:
        return None
    try:
        pages = int(parts[1])
    except ValueError:
        return None
    return pages * os.sysconf("SC_PAGE_SIZE")


def usage_bytes() -> Optional[int]:
    """How much memory this process costs, as its ceiling counts it.

    Inside a container with a cap, that is what the cgroup charges --
    ``RSS`` misses the page cache the same cap counts, so a server can be
    killed at 100 % while its own RSS reads comfortably low. Outside one,
    ``RSS`` is the answer.
    """
    if cgroup_limit_bytes() is not None:
        usage = cgroup_usage_bytes()
        if usage is not None:
            return usage
    return rss_bytes()


def _libc() -> Optional[ctypes.CDLL]:
    for name in ("libc.so.6", "libc.so", "libc.dylib"):
        try:
            return ctypes.CDLL(name)
        except OSError:
            continue
    return None


def tune_allocator(arena_max: int = ARENA_MAX) -> bool:
    """Keep large buffers out of the arenas; ``False`` when it cannot be told.

    ``M_ARENA_MAX`` only limits arenas created from now on, so this runs at
    startup, before the backend sessions and the store writers exist.
    ``M_MMAP_THRESHOLD`` is the knob that matters for a transfer-heavy
    process: without it glibc raises the threshold after the first large
    free and serves every following buffer from an arena, where a freed
    block waits for reuse instead of going back to the kernel -- a test run
    of 7 000 files grew to the 2 GiB ceiling that way and was killed.
    ``M_TRIM_THRESHOLD`` is lowered as well: it is the size at which the
    allocator itself decides to hand a freed block back, and the default
    (128 KiB) leaves every smaller hole in the heap for good.
    """
    libc = _libc()
    if libc is None:
        return False
    try:
        mallopt = libc.mallopt
    except AttributeError:
        return False
    mallopt.argtypes = [ctypes.c_int, ctypes.c_int]
    mallopt.restype = ctypes.c_int
    options = (
        (M_MMAP_THRESHOLD, MMAP_THRESHOLD_BYTES),
        (M_ARENA_MAX, arena_max),
        (M_TRIM_THRESHOLD, 64 * 1024),
    )
    return all(mallopt(option, value) == 1 for option, value in options)


def trim() -> bool:
    """Hand the free lists back to the kernel; ``False`` where that is a no-op.

    ``malloc_trim`` releases the pages at the top of each arena that nothing
    is using. The allocator does this on its own only when a free becomes
    large enough to matter, which for this workload -- many small, untidy
    allocations -- can be never.
    """
    libc = _libc()
    if libc is None:
        return False
    try:
        malloc_trim = libc.malloc_trim
    except AttributeError:
        return False
    malloc_trim.argtypes = [ctypes.c_size_t]
    malloc_trim.restype = ctypes.c_int
    return malloc_trim(0) == 1


class MemoryGuard:
    """How close the process is to its ceiling, and whether to take more work.

    ``max_mb`` is the operator's setting; the cgroup limit, when there is
    one, wins when it is lower. ``0`` and no cgroup means no ceiling, and
    then nothing is ever refused.
    """

    def __init__(self, max_mb: int = 0, refuse_at: float = REFUSE_AT):
        self._max_mb = max(0, int(max_mb))
        self._refuse_at = refuse_at

    @property
    def max_mb(self) -> int:
        return self._max_mb

    @property
    def limit_bytes(self) -> Optional[int]:
        limits: List[int] = []
        if self._max_mb > 0:
            limits.append(self._max_mb * MIB)
        cgroup = cgroup_limit_bytes()
        if cgroup is not None:
            limits.append(cgroup)
        return min(limits) if limits else None

    @property
    def usage_bytes(self) -> Optional[int]:
        return usage_bytes()

    @property
    def pressure(self) -> Optional[float]:
        """Usage as a fraction of the ceiling, or ``None`` without one."""
        limit = self.limit_bytes
        usage = self.usage_bytes
        if limit is None or usage is None or limit <= 0:
            return None
        return usage / limit

    def refuses(self) -> bool:
        """Whether new uploads and sessions should be turned away now."""
        pressure = self.pressure
        return pressure is not None and pressure >= self._refuse_at

    def describe(self) -> str:
        pressure = self.pressure
        limit = self.limit_bytes
        usage = self.usage_bytes
        if pressure is None or limit is None or usage is None:
            return f"memory {self._mib(usage)} of no ceiling"
        return (
            f"memory {self._mib(usage)} of {self._mib(limit)} "
            f"({pressure * 100:.0f}%)"
        )

    @staticmethod
    def _mib(value: Optional[int]) -> str:
        return "unknown" if value is None else f"{value / MIB:.0f} MiB"


_guard = MemoryGuard()


def set_guard(guard: MemoryGuard) -> None:
    """Install the process-wide guard ``main`` builds from the config."""
    global _guard
    _guard = guard


def guard() -> MemoryGuard:
    """The guard in effect; unlimited until ``main`` installs one."""
    return _guard


def refuse_new_work(what: str) -> None:
    """Raise ``LowMemory`` when the process cannot take on more work.

    Called where new work starts -- an upload, an SFTP session -- and not
    on anything already running: the point is to let those finish.
    """
    current = guard()
    if not current.refuses():
        return
    pressure = current.pressure or 0.0
    raise LowMemory(
        f"The server is at {pressure * 100:.0f}% of its memory ceiling "
        f"({current.describe()}); it will not start another {what} until the "
        f"transfers that are running have finished",
        cause="memory pressure",
    )


class MemoryKeeper:
    """Runs the trim and the tracemalloc window in the background.

    One task on the event loop: a read of ``/proc`` and a syscall every
    few seconds, and the expensive part -- the tracemalloc snapshot --
    on a worker thread, so it never holds the loop.
    """

    def __init__(
        self,
        guard_: Optional[MemoryGuard] = None,
        poll_seconds: float = MEMORY_POLL_SECONDS,
        trim_interval: float = TRIM_INTERVAL_SECONDS,
        memory_log_interval: float = MEMORY_LOG_SECONDS,
    ):
        self._guard = guard_ or guard()
        self._poll = poll_seconds
        self._trim_interval = trim_interval
        self._memory_log_interval = memory_log_interval
        self._task: Optional[asyncio.Task] = None
        self._last_trim = 0.0
        self._last_memory_log = 0.0
        self._tracemalloc_since: Optional[float] = None
        self._last_tracemalloc: Optional[float] = None
        self._last_pressure: Optional[float] = None
        self._last_trimmed: Optional[int] = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self.run(), name="memory-keeper")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._tracemalloc_since is not None:
            tracemalloc.stop()
            self._tracemalloc_since = None

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:  # a maintenance task never takes the server down
                logger.exception("Memory maintenance failed")
            await asyncio.sleep(self._poll)

    async def tick(self, now: Optional[float] = None) -> None:
        """One round: measure, trim when due, watch the tracemalloc window."""
        now = time.monotonic() if now is None else now
        pressure = self._guard.pressure
        self._last_pressure = pressure

        if pressure is not None and pressure >= TRIM_ABOVE:
            if self._last_trim == 0.0 or now - self._last_trim >= self._trim_interval:
                self._last_trim = now
                before = self._guard.usage_bytes
                released = await asyncio.to_thread(trim)
                after = self._guard.usage_bytes
                if released and before is not None and after is not None:
                    gained = before - after
                    if gained > MIB:
                        logger.info(
                            "Returned %.0f MiB of freed heap to the kernel",
                            gained / MIB,
                        )

        if now - self._last_memory_log >= self._memory_log_interval:
            self._last_memory_log = now
            self._log_usage()

        if pressure is not None and pressure >= TRACEMALLOC_AT:
            await self._watch_tracemalloc(now, pressure)
        elif self._tracemalloc_since is not None and (
            now - self._tracemalloc_since >= TRACEMALLOC_WINDOW_SECONDS
        ):
            self._stop_tracemalloc(now)

    def _log_usage(self) -> None:
        """One line with what the process costs right now.

        The Python heap block count next to the resident size is what
        separates the two ways this process can grow: a block count that
        climbs with the RSS is a leak in the code, a flat count under a
        climbing RSS is the allocator keeping memory it could hand back.
        """
        usage = self._guard.usage_bytes
        limit = self._guard.limit_bytes
        pressure = self._guard.pressure
        if usage is None:
            return
        if limit is None or pressure is None:
            where = f"{MemoryGuard._mib(usage)} used, no ceiling"
        else:
            where = (
                f"{MemoryGuard._mib(usage)} of {MemoryGuard._mib(limit)} "
                f"({pressure * 100:.0f}%)"
            )
        logger.info(
            "Memory: %s, %d Python heap blocks", where, sys.getallocatedblocks()
        )

    async def _watch_tracemalloc(self, now: float, pressure: float) -> None:
        if self._tracemalloc_since is None:
            # A new window may only open after the previous one closed.
            if self._last_tracemalloc is not None and (
                now - self._last_tracemalloc < TRACEMALLOC_WINDOW_SECONDS
            ):
                return
            tracemalloc.start(TRACEMALLOC_FRAMES)
            self._tracemalloc_since = now
            self._last_tracemalloc = now
            logger.warning(
                "Memory is at %s of %s (%.0f%%); switching tracemalloc on to "
                "show where it goes",
                MemoryGuard._mib(self._guard.usage_bytes),
                MemoryGuard._mib(self._guard.limit_bytes),
                pressure * 100,
            )
            await asyncio.to_thread(self._log_top_allocations)
            return
        if now - self._tracemalloc_since >= TRACEMALLOC_WINDOW_SECONDS:
            self._stop_tracemalloc(now)

    def _stop_tracemalloc(self, now: float) -> None:
        tracemalloc.stop()
        logger.info(
            "Switched tracemalloc off after %.0f minutes",
            (now - (self._tracemalloc_since or now)) / 60,
        )
        self._tracemalloc_since = None

    def _log_top_allocations(self) -> None:
        """Log the ten largest allocation sites; runs off the event loop."""
        if not tracemalloc.is_tracing():
            return
        snapshot = tracemalloc.take_snapshot()
        stats = snapshot.statistics("lineno")[:TRACEMALLOC_TOP]
        if not stats:
            return
        logger.warning("The largest live allocations right now:")
        for stat in stats:
            logger.warning("  %s", stat)
