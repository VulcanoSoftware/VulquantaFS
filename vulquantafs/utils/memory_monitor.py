"""Log the process's memory, and say what holds it once it grows large.

A bulk upload of ~20,000 files was killed by the kernel (``OOMKilled``)
after the resident size had climbed to about 3.6 GB, with nothing in the
log to say which structure grew. The monitor logs the resident size every
minute and, each time it passes another ``DUMP_STEP_MB`` above
``DUMP_THRESHOLD_MB``, lists the object types that hold the most memory and
the sizes of the message caches. It runs in its own thread, so it keeps
reporting while the event loop is stalled.

The type listing only sees objects the garbage collector tracks, so a
large retained ``bytes`` or ``bytearray`` (an upload buffer, say) shows up
only through ``VULQUANTAFS_TRACEMALLOC=1``, which also records where objects
were allocated (a multiple of the CPU cost) and adds the top allocation sites
to a dump.
Tracing starts only once startup is over (:meth:`MemoryMonitor.start_tracing`):
Telethon factorizes in pure Python on the event loop during a fresh bot
sign-in, and traced it took so long that every bot missed its login budget
and the process exited.
"""

import collections
import gc
import logging
import os
import sys
import threading
import tracemalloc
from typing import Optional

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 60.0
DUMP_THRESHOLD_MB = 1024
DUMP_STEP_MB = 512
TOP_TYPES = 15
TOP_SITES = 15
_PAGE_SIZE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096


def resident_mb() -> Optional[float]:
    """Resident set size in MiB, or ``None`` where /proc is unavailable."""
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * _PAGE_SIZE / (1024 * 1024)
    except (OSError, ValueError, IndexError):
        return None


def top_types(limit: int = TOP_TYPES) -> list[tuple[str, int, int]]:
    """``(type name, count, shallow bytes)`` of the biggest object types."""
    count: collections.Counter[str] = collections.Counter()
    size: collections.Counter[str] = collections.Counter()
    for obj in gc.get_objects():
        name = type(obj).__qualname__
        count[name] += 1
        try:
            size[name] += sys.getsizeof(obj)
        except TypeError:
            pass
    return [(name, count[name], total) for name, total in size.most_common(limit)]


def cache_sizes() -> str:
    """Entries held by the per-channel message caches."""
    from vulquantafs.utils.message_cache import global_message_cache

    ids = sum(len(c.id._lru) for c in global_message_cache.values())
    searches = sum(len(c.search._lru) for c in global_message_cache.values())
    return (
        f"{len(global_message_cache)} channel(s), {ids} cached message(s), "
        f"{searches} cached search(es)"
    )


def describe(rss: float) -> str:
    lines = [f"Memory dump at rss={rss:.0f} MiB", f"message caches: {cache_sizes()}"]
    lines.append("object types by shallow size:")
    for name, n, total in top_types():
        lines.append(f"  {total / 1048576:9.1f} MiB  {n:>9} x {name}")
    if tracemalloc.is_tracing():
        lines.append("allocation sites:")
        for stat in tracemalloc.take_snapshot().statistics("lineno")[:TOP_SITES]:
            lines.append(f"  {stat.size / 1048576:9.1f} MiB  {stat.count:>9} x {stat}")
    return "\n".join(lines)


class MemoryMonitor:
    def __init__(
        self,
        interval: float = INTERVAL_SECONDS,
        dump_threshold_mb: float = DUMP_THRESHOLD_MB,
        dump_step_mb: float = DUMP_STEP_MB,
    ) -> None:
        self._interval = interval
        self._next_dump_mb = dump_threshold_mb
        self._step_mb = dump_step_mb
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last: Optional[float] = None

    @staticmethod
    def enabled() -> bool:
        """Whether the environment asks for the monitor (``VULQUANTAFS_MEMORY_MONITOR=1``).

        Off by default: it costs a thread and a log line per minute, which
        only helps while chasing a memory problem. Tracing implies it.
        """
        env = os.environ
        return (
            env.get("VULQUANTAFS_MEMORY_MONITOR") == "1"
            or env.get("VULQUANTAFS_TRACEMALLOC") == "1"
        )

    def start(self) -> None:
        if not self.enabled() or resident_mb() is None:
            return
        self._thread = threading.Thread(
            target=self._run, name="memory-monitor", daemon=True
        )
        self._thread.start()

    def start_tracing(self) -> None:
        """Record allocation sites from here on, when the environment asks."""
        if not self.enabled():
            return
        if os.environ.get("VULQUANTAFS_TRACEMALLOC") == "1":
            if not tracemalloc.is_tracing():
                tracemalloc.start(10)
                logger.info("Memory: tracing allocation sites from now on")

    def stop(self) -> None:
        self._stop.set()

    def check(self) -> None:
        """One sample: log the size, and dump when it passed the next mark."""
        rss = resident_mb()
        if rss is None:
            return
        change = "" if self._last is None else f" ({rss - self._last:+.0f} MiB)"
        self._last = rss
        logger.info("Memory: rss=%.0f MiB%s", rss, change)
        if rss >= self._next_dump_mb:
            self._next_dump_mb = rss + self._step_mb
            try:
                logger.warning(describe(rss))
            except Exception:
                logger.exception("Could not describe the memory use")

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            self.check()
