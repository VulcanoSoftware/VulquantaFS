# mypy: ignore-errors
# ruff: noqa
"""Soft, application-level memory budget (issue #30, section 3).

``vulquantafs.memory.max_mb`` is a *budget*, not an OS-enforced hard
limit: when the process RSS passes it, the server

- frees what it can (existing bounded caches/sweeps keep working),
- defers/throttles *new* heavyweight work (callers check
  :meth:`MemoryBudget.allow_new_heavy_operation`),
- logs the situation,

and never aborts running operations or kills the process. A workload
that genuinely needs more than the budget simply stays above it, with a
log line saying so. This stays true for the strict OS limit too:
allocation failures elsewhere surface as ordinary per-operation errors,
not as a dying process -- nothing here calls ``os._exit`` or raises
``MemoryError`` into unrelated code paths.

Without a configured budget the same helpers report "no limit" and
everything proceeds as before; transfers were already bounded-buffer
streaming, which this module does not change.
"""

from __future__ import annotations

import logging
import platform
from dataclasses import dataclass, field
from typing import Callable, Optional

logger = logging.getLogger(__name__)


def current_rss_bytes() -> int:
    """Current resident set size in bytes, or 0 when it cannot be read.

    Linux reads ``VmRSS`` from ``/proc/self/status``. The fallback
    (``ru_maxrss``, a peak rather than current value) is only used where
    ``/proc`` is unavailable; callers treat 0 as "unknown, assume fine".
    """
    try:
        with open("/proc/self/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024
    except (OSError, ValueError) as ex:
        logger.debug("VmRSS unreadable (%s); trying ru_maxrss fallback", ex)
    try:
        import resource

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # macOS reports bytes, Linux KiB.
        return int(peak) if platform.system() == "Darwin" else int(peak) * 1024
    except (ImportError, OSError, ValueError) as ex:
        logger.debug("ru_maxrss unavailable (%s); reporting unknown RSS", ex)
        return 0


def _fmt_mb(value_mb: float) -> str:
    return f"{value_mb:,.0f} MiB"


@dataclass
class MemoryBudget:
    """The configured soft budget plus live RSS readings."""

    max_mb: Optional[int] = None
    _rss_bytes_fn: Callable[[], int] = field(
        default=current_rss_bytes, repr=False, compare=False
    )

    @property
    def max_bytes(self) -> Optional[int]:
        return None if self.max_mb is None else self.max_mb * 1024 * 1024

    def used_bytes(self) -> int:
        try:
            return int(self._rss_bytes_fn())
        except Exception:
            logger.debug("RSS reading failed; treating usage as unknown (0)")
            return 0

    def used_mb(self) -> float:
        return self.used_bytes() / (1024 * 1024)

    def over_limit(self) -> bool:
        limit = self.max_bytes
        return limit is not None and self.used_bytes() > limit

    def allow_new_heavy_operation(self) -> bool:
        """Whether new heavyweight work may start right now.

        ``False`` only when a budget is configured and already exceeded:
        callers should defer (retry/queue/503) rather than start more
        buffering work. Running operations are never checked against
        this -- they finish on their own bounded buffers.
        """
        return not self.over_limit()

    def describe(self) -> str:
        used = _fmt_mb(self.used_mb())
        if self.max_mb is None:
            return f"{used} RSS (no explicit budget; bounded buffers still apply)"
        return f"{used} RSS of {_fmt_mb(float(self.max_mb))} soft budget"

    def status_dict(self) -> dict:
        return {
            "current_mb": round(self.used_mb(), 1),
            "max_mb": self.max_mb,
            "over_limit": self.over_limit(),
            "allow_new_heavy_operation": self.allow_new_heavy_operation(),
        }
