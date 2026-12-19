"""One orderly shutdown: narrated, time-bounded and single-signal.

The first ``SIGINT`` (Ctrl+C) or ``SIGTERM`` (``docker stop``, systemd)
starts the shutdown; nothing else has to be pressed.  The steps run in the
order they were added, each bounded by what is left of an overall budget
(``vulquantafs.shutdown_timeout_s``, keep it below the container's stop
grace period) so one stuck step cannot keep the others from running, and a
failing step is reported and skipped over.  A *second* signal means the
operator gave up waiting: it ends the process at once.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import time
from typing import Awaitable, Callable, List, Optional, Tuple

logger = logging.getLogger(__name__)

Step = Tuple[str, Callable[[], Awaitable[None]]]


# Time each step after the current one keeps for itself (see Shutdown.run).
STEP_RESERVE_S = 2.0


class Shutdown:
    def __init__(
        self,
        timeout_s: float = 20.0,
        force_exit: Callable[[int], None] = os._exit,
    ) -> None:
        self.timeout_s = timeout_s
        self._force_exit = force_exit
        self._steps: List[Step] = []
        self._on_request: List[Callable[[], None]] = []
        self.requested = asyncio.Event()
        self.signals = 0
        self.requested_at: Optional[float] = None
        self._step_deadline: Optional[float] = None
        self.problems: List[str] = []

    def add_step(self, label: str, step: Callable[[], Awaitable[None]]) -> None:
        self._steps.append((label, step))

    def on_request(self, callback: Callable[[], None]) -> None:
        """Run ``callback`` synchronously at the first signal (e.g. stop accepting)."""
        self._on_request.append(callback)

    def handle_signal(self, name: str = "SIGINT") -> None:
        self.signals += 1
        if self.signals == 1:
            logger.info("Shutdown signal received (%s).", name)
            logger.info("Stopping incoming connections...")
            for callback in self._on_request:
                try:
                    callback()
                except Exception as ex:  # noqa: BLE001 - never block the shutdown
                    logger.warning("Stopping a listener failed: %s", type(ex).__name__)
            self.requested_at = time.monotonic()
            self.requested.set()
        else:
            logger.warning(
                "Second signal received; exiting immediately without cleanup."
            )
            self._force_exit(130)

    def install(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        loop = loop or asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.handle_signal, sig.name)
            except NotImplementedError:  # Windows event loops
                signal.signal(
                    sig,
                    lambda _n, _f, name=sig.name: loop.call_soon_threadsafe(  # type: ignore[misc]
                        self.handle_signal, name
                    ),
                )

    def remaining(self) -> float:
        """Seconds left of the one budget that starts at the first signal."""
        start = self.requested_at if self.requested_at is not None else time.monotonic()
        return max(0.0, start + self.timeout_s - time.monotonic())

    def step_remaining(self) -> float:
        """Seconds left for the step that is running now (its own share)."""
        if self._step_deadline is None:
            return self.remaining()
        return max(0.0, self._step_deadline - time.monotonic())

    async def run(self) -> bool:
        """Run every step; ``True`` when all of them finished cleanly in time.

        The budget started at the first signal, so time already spent
        draining HTTP connections counts against it.
        """
        deadline = time.monotonic() + self.remaining()
        for index, (label, step) in enumerate(self._steps):
            remaining = deadline - time.monotonic()
            # Every later step keeps a share of the budget: one slow upload
            # must not leave no time to flush and close.
            later = len(self._steps) - index - 1
            allowance = max(remaining - STEP_RESERVE_S * later, remaining / (later + 1))
            logger.info("%s...", label)
            if remaining <= 0:
                self._problem(
                    f"{label}: skipped, the {self.timeout_s:g} s budget is used up"
                )
                continue
            try:
                self._step_deadline = time.monotonic() + allowance
                async with asyncio.timeout(allowance):
                    await step()
            except TimeoutError:
                self._problem(f"{label}: did not finish in time")
            except asyncio.CancelledError:
                raise
            except Exception as ex:  # noqa: BLE001 - report, carry on
                logger.debug("%s failed", label, exc_info=True)
                self._problem(f"{label}: failed ({type(ex).__name__}: {ex})")
        if self.problems:
            logger.warning("Shutdown completed with %d problem(s).", len(self.problems))
        else:
            logger.info("Shutdown completed successfully.")
        return not self.problems

    def _problem(self, text: str) -> None:
        self.problems.append(text)
        logger.warning("%s", text)


async def wait_for_transfers(poll_s: float = 0.2) -> None:
    """Return once no upload, download or cache distribution is running.

    The caller bounds this with the shutdown budget; a transfer that is
    still running then is interrupted by the steps that follow.
    """
    from vulquantafs.tasks import task_store
    from vulquantafs.tasks.models import TaskStatus, TaskType

    kinds = {TaskType.UPLOAD, TaskType.DOWNLOAD, TaskType.DISTRIBUTION}
    active = {TaskStatus.PENDING, TaskStatus.IN_PROGRESS}
    announced = -1
    while True:
        running = [
            t
            for t in await task_store.get_all_tasks()
            if t.type in kinds and t.status in active
        ]
        if not running:
            return
        if len(running) != announced:
            announced = len(running)
            logger.info("Waiting for %d active transfer(s) to finish", announced)
        await asyncio.sleep(poll_s)
