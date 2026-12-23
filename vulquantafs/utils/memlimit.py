"""A soft memory budget that throttles new work instead of killing the process.

``vulquantafs.memory.max_mb`` is an *application-level* budget: it is compared
with the process's resident size, and when it is exceeded, new memory-hungry
operations (an upload starting) are **deferred** until the resident size drops
below the budget again.  Nothing is ever terminated, running transfers finish
on their bounded buffers, and a deferral that outlasts ``defer_timeout_s`` is
logged and then lets the operation proceed -- a budget that blocked forever
would turn a memory spike into an outage.

This is deliberately not an operating-system limit.  A hard cap that the
kernel enforces (``docker run --memory``, systemd ``MemoryMax=``) kills the
process when exceeded; use it as the backstop and set ``max_mb`` below it, so
the soft budget acts first (see the deployment guide).  Without ``max_mb``
nothing is deferred, and the bounded buffers elsewhere (upload buffers that
spill to disk, the chunk cache) keep memory flat as before.
"""

from __future__ import annotations

import asyncio
import ctypes
import gc
import logging
import math
import time
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any, Callable, Dict, Mapping, Optional

from vulquantafs.errors.base import TechnicalError
from vulquantafs.utils.memory_monitor import resident_mb

logger = logging.getLogger(__name__)

POLL_INTERVAL_S = 0.25
# Work resumes once usage is back under this fraction of the budget, so a
# process hovering at the limit does not flap between deferring and admitting.
RESUME_FRACTION = 0.9
RELEASE_MIN_INTERVAL_S = 5.0
WARN_MIN_INTERVAL_S = 30.0
# The watcher: how often it looks, and when it reclaims on its own -- over the
# budget, or this much above the size after its last reclaim (also without a
# budget). Garbage cycles that hold large byte buffers never trigger Python's
# collector by themselves, so background work alone could otherwise grow the
# process until the operating system kills it.
WATCH_INTERVAL_S = 5.0
RECLAIM_GROWTH_MB = 256
RECLAIM_MIN_INTERVAL_S = 30.0


class ShuttingDown(TechnicalError):
    """A new upload arrived (or was waiting) after the shutdown began."""

    def __init__(self, message: str) -> None:
        super().__init__(message, http_error=HTTPStatus.SERVICE_UNAVAILABLE)


@dataclass(frozen=True)
class MemoryConfig:
    max_mb: Optional[int] = None
    defer_timeout_s: float = 30.0

    @classmethod
    def from_dict(cls, data: Optional[Mapping[str, Any]]) -> "MemoryConfig":
        if not data:
            return cls()
        if not isinstance(data, Mapping):
            raise ValueError("vulquantafs.memory must be a mapping")
        unknown = set(data) - {"max_mb", "defer_timeout_s"}
        if unknown:
            raise ValueError(
                f"vulquantafs.memory: unknown key(s): {', '.join(sorted(map(str, unknown)))}"
            )
        max_mb = data.get("max_mb")
        if max_mb is not None and (
            isinstance(max_mb, bool) or not isinstance(max_mb, int) or max_mb < 64
        ):
            raise ValueError(
                "vulquantafs.memory.max_mb must be an integer of at least 64"
            )
        timeout = data.get("defer_timeout_s", 30.0)
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError(
                "vulquantafs.memory.defer_timeout_s must be a finite positive number"
            )
        return cls(max_mb=max_mb, defer_timeout_s=float(timeout))


def _release_memory() -> None:
    """Hand freed memory back: a collection and, on glibc, ``malloc_trim``."""
    gc.collect()
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass


class MemoryBudget:
    def __init__(
        self,
        config: MemoryConfig,
        reader: Callable[[], Optional[float]] = resident_mb,
        release: Callable[[], None] = _release_memory,
    ) -> None:
        self.config = config
        self._reader = reader
        self._release = release
        self._last_release = 0.0
        self._last_warning = 0.0
        self.deferred = 0
        self.timeouts = 0
        self.waiting = 0
        self.closing = False
        self._timeout_warned = False
        self._reclaim_base: Optional[float] = None
        self._last_reclaim = -math.inf
        self.reclaims = 0

    @property
    def enabled(self) -> bool:
        return self.config.max_mb is not None

    def usage_mb(self) -> Optional[float]:
        return self._reader()

    def over_budget(self) -> bool:
        limit, used = self.config.max_mb, self.usage_mb()
        return limit is not None and used is not None and used >= limit

    def _has_headroom(self) -> bool:
        limit, used = self.config.max_mb, self.usage_mb()
        return limit is None or used is None or used < limit * RESUME_FRACTION

    async def admit(self, what: str = "operation") -> bool:
        """Wait until a new memory-hungry ``what`` may start.

        Returns ``True`` when admitted at once or after a deferral, ``False``
        when the deferral timed out and the operation proceeds regardless.
        """
        if self.closing:
            raise ShuttingDown("the server is shutting down")
        if not self.over_budget():
            return True
        self.deferred += 1
        self.waiting += 1
        started = time.monotonic()
        try:
            self._maybe_release()
            while not self._has_headroom():
                if time.monotonic() - started >= self.config.defer_timeout_s:
                    self.timeouts += 1
                    self._warn(
                        "Memory budget of %d MiB still exceeded after %.0f s (%.0f MiB used); "
                        "starting %s anyway",
                        self.config.max_mb,
                        self.config.defer_timeout_s,
                        self.usage_mb() or 0,
                        what,
                    )
                    return False
                await asyncio.sleep(POLL_INTERVAL_S)
                if self.closing:
                    raise ShuttingDown("the server is shutting down")
                self._maybe_release()
            return True
        finally:
            self.waiting -= 1

    def _maybe_release(self) -> None:
        now = time.monotonic()
        if now - self._last_release >= RELEASE_MIN_INTERVAL_S:
            self._last_release = now
            self._warn(
                "Memory budget of %d MiB reached (%.0f MiB used); deferring new "
                "memory-intensive work",
                self.config.max_mb,
                self.usage_mb() or 0,
            )
            self._release()

    def reclaim_if_needed(self) -> bool:
        """Collect garbage and hand memory back when the process is over the
        budget or has grown by ``RECLAIM_GROWTH_MB`` since the last reclaim.

        Independent of new uploads: a budget that only acted when one
        arrived let downloads and background replication run far past it.
        Returns whether it reclaimed."""
        used = self.usage_mb()
        if used is None:
            return False
        if self._reclaim_base is None:
            self._reclaim_base = used
            return False
        now = time.monotonic()
        if now - self._last_reclaim < RECLAIM_MIN_INTERVAL_S:
            return False
        limit = self.config.max_mb
        over = limit is not None and used >= limit
        if not over and used - self._reclaim_base < RECLAIM_GROWTH_MB:
            return False
        self._last_reclaim = now
        self._last_release = now
        self._release()
        after = self.usage_mb()
        self._reclaim_base = after if after is not None else used
        self.reclaims += 1
        if after is not None and (over or used - after >= 64):
            logger.info(
                "Memory: reclaimed %.0f MiB (%.0f -> %.0f MiB)",
                max(used - after, 0.0),
                used,
                after,
            )
        return True

    async def watch(self) -> None:
        """Run ``reclaim_if_needed`` every ``WATCH_INTERVAL_S`` until
        cancelled."""
        while True:
            await asyncio.sleep(WATCH_INTERVAL_S)
            try:
                self.reclaim_if_needed()
            except Exception:  # noqa: BLE001 - the watcher must keep running
                logger.exception("Reclaiming memory failed")

    def _warn(self, msg: str, *args: Any) -> None:
        now = time.monotonic()
        # The first timeout is always reported; after that the rate limit
        # applies to everything.
        first_timeout = self.timeouts > 0 and not self._timeout_warned
        if first_timeout:
            self._timeout_warned = True
        if now - self._last_warning >= WARN_MIN_INTERVAL_S or first_timeout:
            self._last_warning = now
            logger.warning(msg, *args)

    def stats(self) -> Dict[str, Any]:
        used = self.usage_mb()
        return {
            "enabled": self.enabled,
            "max_mb": self.config.max_mb,
            "resident_mb": None if used is None else round(used, 1),
            "over_budget": self.over_budget(),
            "deferred_operations": self.deferred,
            "defer_timeouts": self.timeouts,
            "waiting_now": self.waiting,
            "reclaims": self.reclaims,
        }


_current = MemoryBudget(MemoryConfig())


def install(budget: MemoryBudget) -> None:
    global _current
    _current = budget


def current() -> MemoryBudget:
    return _current


def close() -> None:
    """Refuse new admissions: the server is shutting down."""
    _current.closing = True


async def admit(what: str = "operation") -> bool:
    return await _current.admit(what)
