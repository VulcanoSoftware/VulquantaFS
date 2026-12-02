"""Periodic catch-up of the redundant metadata stores.

Healthy GitLab mirrors batch normal pushes here; failed stores are marked
stale and retried on the same interval. Bulk uploads need not wait for a
mirror's rate-limit cooldown or full-tree sync as long as another store
took the write. A lagging store is brought in line without waiting for
user activity, and a restart can fail over to whichever store still answers.

File stores have their own healing (the replication queue and the
backfill); this is exclusively about the metadata stores.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Dict, List, Optional

if TYPE_CHECKING:
    from vulquantafs.core.client import Clients

logger = logging.getLogger(__name__)

# How often the stores that missed a write are retried.
HEAL_INTERVAL_SECONDS = 30.0

# A store that is still stale after this many consecutive cycles is not
# coming back on its own -- a rate-limit cooldown that never lifts, an
# unreachable repository, a full sync that keeps dying mid-flight. The
# individual skips are routine; the stall is not, so it gets one warning
# (measured: a GitLab mirror stayed twelve hours without a commit while
# the log kept quiet), then repeats at a slower cadence until it heals.
STALE_WARN_AFTER_CYCLES = 10
STALE_WARN_EVERY_CYCLES = 40


class MetadataHealWorker:
    """Runs :meth:`MetaDataApi.heal` for every file system, every interval
    and once right after start. Runs on the event loop; a heal is a
    handful of writes at most and every store that is up to date costs
    nothing."""

    def __init__(self, clients: "Clients", interval: float = HEAL_INTERVAL_SECONDS):
        self._clients = clients
        self._interval = interval
        self._task: Optional[asyncio.Task] = None
        # Consecutive heal cycles a file system's stores have been stale,
        # per file system; cleared when the stores are back in sync.
        self._stale_cycles: Dict[str, int] = {}

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self.run(), name="metadata-heal")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def run_once(self) -> Dict[str, int]:
        """Heal every file system; returns how many stores per file system
        still await healing afterwards."""
        report: Dict[str, int] = {}
        for name, client in self._clients.items():
            if client.metadata_api is None:
                continue
            try:
                await client.metadata_api.heal()
            except Exception:
                logger.exception(f"Metadata heal for file system {name} failed")
            stale = client.metadata_api.stale_stores()
            report[name] = len(stale)
            self._note_persistent_stale(name, stale)
        return report

    def _note_persistent_stale(self, name: str, stale: List[str]) -> None:
        if not stale:
            self._stale_cycles.pop(name, None)
            return
        cycles = self._stale_cycles.get(name, 0) + 1
        self._stale_cycles[name] = cycles
        recurring = (cycles - STALE_WARN_AFTER_CYCLES) % STALE_WARN_EVERY_CYCLES == 0
        if cycles == STALE_WARN_AFTER_CYCLES or recurring:
            logger.warning(
                f"Metadata store(s) {', '.join(stale)} of file system {name} "
                f"still await a re-sync after {int(cycles * self._interval)} s "
                f"of heal cycles; check the store's availability and "
                f"rate limits"
            )

    async def run(self) -> None:
        while True:
            await self.run_once()
            await asyncio.sleep(self._interval)
