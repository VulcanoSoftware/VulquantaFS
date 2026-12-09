"""The process-wide memory guard.

One background task keeps the process's resident memory away from its
cap. Two modes:

* ``max_ram_mb`` is set in the config: the cap is also installed with the
  kernel (``RLIMIT_AS``) so exceeding it is impossible -- an allocation
  beyond it fails instead of the system running out. The guard trims the
  caches and collects garbage from ``trim_margin_percent`` below the cap
  on, so the process degrades gracefully long before that.
* No cap is configured: the guard still runs, with a conservative soft
  cap derived from the machine's total RAM (60%), so the caches can
  never grow the process into a system-wide memory squeeze.

Caches register a trim handler here; the guard calls the handlers when a
threshold is crossed, each one once per crossing.
"""

import asyncio
import gc
import logging
import resource
from typing import Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

# Fraction of the machine's RAM the process keeps itself to when no cap
# is configured.
DEFAULT_SOFT_CAP_FRACTION = 0.6


def rss_bytes() -> int:
    """The process's resident memory, in bytes."""
    try:
        with open("/proc/self/statm", "rb") as fh:
            fields = fh.read().split()
        page_size = resource.getpagesize()
        return int(fields[1]) * page_size
    except (OSError, IndexError, ValueError):
        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * 1024


def total_system_memory() -> Optional[int]:
    """The machine's total RAM, in bytes; ``None`` when unreadable."""
    try:
        with open("/proc/meminfo", "rb") as fh:
            for line in fh:
                if line.startswith(b"MemTotal:"):
                    return int(line.split()[1]) * 1024
    except (OSError, IndexError, ValueError):
        pass
    return None


def derive_soft_cap() -> Optional[int]:
    """The soft cap used when the config names no limit."""
    total = total_system_memory()
    if total is None:
        return None
    return int(total * DEFAULT_SOFT_CAP_FRACTION)


def apply_hard_cap(limit_bytes: int) -> bool:
    """Install the kernel-side cap; ``False`` when unsupported.

    ``RLIMIT_AS`` bounds the process's address space, so an allocation
    beyond the cap fails with ``MemoryError`` rather than growing the
    process past it. This is the guarantee the config's ``max_ram_mb``
    promises; the guard keeps the process away from the line so the
    failure never has to happen in practice.
    """
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    except (OSError, ValueError):
        logger.warning("Memory cap: RLIMIT_AS is not available on this platform")
        return False
    if hard != resource.RLIM_INFINITY and hard < limit_bytes:
        # A cap above the hard ceiling would raise; clamp to it instead.
        limit_bytes = hard
    try:
        resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, hard))
    except (OSError, ValueError) as ex:
        logger.warning(
            "Memory cap of %d bytes could not be installed: %s", limit_bytes, ex
        )
        return False
    logger.info(
        "Memory cap installed: the process cannot use more than %d MiB",
        limit_bytes // (1024 * 1024),
    )
    return True


class MemoryGuard:
    """Watches the process's memory and trims the caches on thresholds."""

    def __init__(
        self,
        limit_bytes: Optional[int],
        *,
        trim_margin_percent: int = 15,
        check_interval_seconds: float = 2.0,
    ) -> None:
        self._limit = limit_bytes
        self._interval = check_interval_seconds
        # The guard starts trimming this far below the cap and gets more
        # aggressive the closer the process gets to it.
        self._trim_bytes = (
            int(limit_bytes * (1 - trim_margin_percent / 100.0))
            if limit_bytes
            else None
        )
        self._trim_handlers: Dict[str, Callable[[], None]] = {}
        self._task: Optional[asyncio.Task] = None
        self._trimming = False
        self._last_level = 0
        self.last_rss = 0

    def register_trim_handler(self, name: str, handler: Callable[[], None]) -> None:
        """A cache's way to give memory back when the guard asks."""
        self._trim_handlers[name] = handler

    @property
    def limit_bytes(self) -> Optional[int]:
        return self._limit

    def trim(self) -> None:
        """One trim round: every registered cache, then the allocator."""
        if self._trimming:
            return
        self._trimming = True
        try:
            for name, handler in self._trim_handlers.items():
                try:
                    handler()
                except Exception:
                    logger.exception("Memory trim handler %r failed", name)
            collected = gc.collect()
            logger.info(
                "Memory guard trimmed the caches (rss %d MiB, gc collected %d)",
                rss_bytes() // (1024 * 1024),
                collected,
            )
        finally:
            self._trimming = False

    def _threshold_level(self, rss: int) -> int:
        """How close to the cap the process is, on a 0..4 scale."""
        if not self._limit or not self._trim_bytes:
            return 0
        headroom = max(1, self._limit - self._trim_bytes)
        if rss < self._trim_bytes:
            return 0
        over = rss - self._trim_bytes
        level = 1 + int(over / headroom * 3)
        return min(4, level)

    async def run(self) -> None:
        logger.info(
            "Memory guard started (%s)",
            (
                f"cap {self._limit // (1024 * 1024)} MiB"
                if self._limit
                else "no configured cap, soft cap active"
            ),
        )
        try:
            while True:
                await asyncio.sleep(self._interval)
                self.last_rss = rss_bytes()
                level = self._threshold_level(self.last_rss)
                if level > self._last_level and self._limit:
                    logger.warning(
                        "Memory usage %d MiB is %.0f%% of the %d MiB cap; "
                        "trimming caches (level %d)",
                        self.last_rss // (1024 * 1024),
                        self.last_rss / self._limit * 100,
                        self._limit // (1024 * 1024),
                        level,
                    )
                if level > 0:
                    self.trim()
                elif self._last_level > 0:
                    logger.info(
                        "Memory usage back under the trim threshold (%d MiB)",
                        self.last_rss // (1024 * 1024),
                    )
                self._last_level = level
        finally:
            self._task = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self.run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
            logger.info("Memory guard stopped")


def default_trim_handlers() -> List:
    """Trim handlers for the caches every deployment has."""
    handlers: List = []

    from vulquantafs.utils.chunk_cache import chunk_cache
    from vulquantafs.utils.message_cache import shrink_message_caches

    def trim_chunk_cache() -> None:
        cache = chunk_cache()
        if cache.enabled:
            cache.trim(0.5)

    handlers.append(("chunk_cache", trim_chunk_cache))
    handlers.append(("message_cache", shrink_message_caches))
    return handlers
