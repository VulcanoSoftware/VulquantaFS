"""One owner for the process signals, and a shutdown that always ends.

The first Ctrl+C (or SIGTERM, what ``docker stop`` sends) starts a clean
shutdown at whatever point the process is: it cancels a start-up that is
still running, or asks the web server to stop. A second Ctrl+C drops the
open web connections, a third one exits on the spot.
"""

import asyncio
import contextlib
import logging
import os
import signal
import threading
import time
from types import FrameType
from typing import Any, Awaitable, Callable, Dict, Iterator, List, Optional

from vulquantafs.utils.logger import stop_logging

logger = logging.getLogger(__name__)

# One cleanup step may take this long before it is abandoned.
STEP_TIMEOUT_SECONDS = 15.0
# Metadata may still have to be written to a remote store: more patience.
METADATA_STEP_TIMEOUT_SECONDS = 60.0
HEARTBEAT_SECONDS = 2.0
# After the cleanup, the longest the interpreter may take to exit before a
# stuck library thread or task is cut off.
EXIT_DEADLINE_SECONDS = 15.0


def force_exit(code: int) -> None:
    stop_logging()
    os._exit(code)


class Shutdown:
    """The state of the process shutdown."""

    def __init__(self) -> None:
        self.requested = False
        self.interrupted_startup = False
        self.requested_at = 0.0
        self.installed = False
        self.failed_steps: List[str] = []
        self._presses = 0
        self._previous: Dict[int, Any] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._startup: Optional["asyncio.Task[Any]"] = None
        self._server: Any = None
        self._heartbeat: Optional[threading.Thread] = None
        self._heartbeat_stop = threading.Event()

    # -- signals -----------------------------------------------------------

    def install(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        names = ("SIGINT", "SIGTERM", "SIGBREAK")
        for name in names:
            if (number := getattr(signal, name, None)) is not None:
                self._previous[number] = signal.signal(number, self.handle_signal)
        self.installed = True

    def restore(self) -> None:
        for number, handler in self._previous.items():
            signal.signal(number, handler)
        self._previous = {}

    def handle_signal(self, number: int, frame: Optional[FrameType] = None) -> None:
        interrupt = number == signal.SIGINT
        if interrupt:
            self._presses += 1
        if self._presses >= 3:
            logger.warning("Forced exit; the cleanup was not finished")
            force_exit(130)
            return
        if not self.requested:
            logger.info("Shutdown signal received; shutting down cleanly")
            self.begin()
            if self._server is not None:
                self._server.should_exit = True
            elif self._startup is not None and self._loop is not None:
                self._loop.call_soon_threadsafe(self._cancel_startup)
        elif interrupt:
            if self._server is not None:
                self._server.force_exit = True
            logger.info(
                "Already shutting down; open connections are dropped. Press "
                "Ctrl+C %s to exit immediately",
                "twice more" if self._presses < 2 else "once more",
            )

    def begin(self) -> None:
        """Mark the shutdown as started and show that it is making progress."""
        if not self.requested:
            self.requested = True
            self.requested_at = time.monotonic()
        if self._heartbeat is None:
            self._heartbeat_stop.clear()
            self._heartbeat = threading.Thread(
                target=self._beat, name="shutdown-heartbeat", daemon=True
            )
            self._heartbeat.start()

    def _beat(self) -> None:
        # A thread, so it keeps reporting while the event loop is stuck.
        while not self._heartbeat_stop.wait(HEARTBEAT_SECONDS):
            logger.info("Still shutting down...")

    def stop_heartbeat(self) -> None:
        self._heartbeat_stop.set()
        thread, self._heartbeat = self._heartbeat, None
        if thread is not None:
            thread.join(timeout=HEARTBEAT_SECONDS)

    # -- what the signals act on -------------------------------------------

    def startup_began(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._startup = asyncio.current_task()
        if self.requested:
            self._loop.call_soon(self._cancel_startup)

    def startup_finished(self) -> None:
        self._startup = None

    def _cancel_startup(self) -> None:
        # Runs on the loop: the start-up may have finished in the meantime.
        if self._startup is not None:
            self.interrupted_startup = True
            self._startup.cancel()
            self._startup = None

    def serving(self, server: Any) -> None:
        self._server = server
        if self.requested:
            server.should_exit = True

    # -- cleanup -----------------------------------------------------------

    async def step(
        self,
        description: str,
        action: Callable[[], Awaitable[Any]],
        timeout: Optional[float] = None,
    ) -> None:
        """Run one cleanup step; neither a failure nor a hang stops the rest."""
        timeout = STEP_TIMEOUT_SECONDS if timeout is None else timeout
        logger.info("%s...", description)
        started = time.monotonic()

        async def run() -> None:
            await action()

        task = asyncio.create_task(run())
        # Not wait_for: it would wait for a step that ignores cancellation.
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            task.cancel()
            await asyncio.wait({task}, timeout=1)
            self.failed_steps.append(description)
            logger.warning("%s: abandoned after %.0fs", description, timeout)
            return
        if task.cancelled():
            self.failed_steps.append(description)
            logger.warning("%s: was cancelled", description)
        elif (error := task.exception()) is not None:
            self.failed_steps.append(description)
            logger.warning("%s: failed: %s", description, error)
        else:
            logger.info("%s: done in %.1fs", description, time.monotonic() - started)

    def arm_exit_deadline(self, code: int) -> None:
        """Make sure the process ends even if something refuses to."""

        def expire() -> None:
            logger.warning("Something is still running; exiting now")
            force_exit(code)

        timer = threading.Timer(EXIT_DEADLINE_SECONDS, expire)
        timer.daemon = True
        timer.start()

    def goodbye(self) -> None:
        elapsed = time.monotonic() - self.requested_at if self.requested else 0.0
        if self.failed_steps:
            message = (
                f"VulquantaFS stopped after {elapsed:.1f}s, but "
                f"{len(self.failed_steps)} shutdown step(s) did not complete"
            )
        elif self.interrupted_startup:
            message = "VulquantaFS stopped before it finished starting. Goodbye!"
        else:
            message = f"VulquantaFS shut down successfully in {elapsed:.1f}s. Goodbye!"
        bar = "─" * (len(message) + 2)
        for line in (f"┌{bar}┐", f"│ {message} │", f"└{bar}┘"):
            logger.info(line)


@contextlib.contextmanager
def interruptible_prompt() -> Iterator[None]:
    """Let Ctrl+C abort a blocking ``input()``.

    While such a prompt blocks the event loop, the shutdown cannot cancel
    anything, so Ctrl+C has to raise ``KeyboardInterrupt`` there.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
