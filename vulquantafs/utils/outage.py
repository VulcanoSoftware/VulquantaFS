"""Runtime fault injection for the platform backends.

Simulating an outage from the outside (a firewall rule, a stopped
proxy) is either all platforms at once or needs per-platform plumbing
in front of the proxy. The registry here injects the outage inside the
process, at each platform's RPC entries: every store call for a platform
with an active outage first passes through :func:`gate`, which refuses
it (``down``), holds it until the outage is lifted (``silent`` -- the
bounds then fire exactly as they would for a really silent service) or
delays it (``slow``).

The manager API exposes the registry to authenticated admins
(``/api/outage``); a plain user-facing toggle page lives at ``/outage``.
An active outage is always logged, so the evidence trail of a test run
shows the injections as clearly as the failures they cause.
"""

import asyncio
import functools
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Coroutine, Dict, Optional, TypeVar

logger = logging.getLogger(__name__)

PLATFORMS = ("telegram", "discord", "github", "gitlab")
MODES = ("down", "silent", "slow")
DEFAULT_MODE = "silent"

T = TypeVar("T")


class SimulatedOutageError(ConnectionError):
    """A simulated outage refused the call (mode ``down``).

    Derives from ``ConnectionError`` so the outage handling treats it
    like any other transport failure of the store.
    """


@dataclass
class ActiveOutage:
    """One platform's simulated outage, until it is lifted."""

    platform: str
    mode: str
    delay_s: float
    since: float
    _release: asyncio.Event = field(default_factory=asyncio.Event)
    waiting: int = 0

    async def _hold(self, what: str) -> None:
        """Block the call until the outage is lifted.

        The bounds that wrap the call keep running on top of the hold,
        so a silent store fails over through its own timeouts, exactly
        like a service that accepts nothing and answers nothing.
        """
        self.waiting += 1
        try:
            logger.info(
                "Simulated %s outage is holding %s (mode=%s)",
                self.platform,
                what,
                self.mode,
            )
            await self._release.wait()
        finally:
            self.waiting -= 1

    def describe(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "delay_s": self.delay_s,
            "since": self.since,
            "waiting": self.waiting,
        }


class OutageRegistry:
    """The active outage per platform; safe to consult from anywhere."""

    def __init__(self) -> None:
        self._active: Dict[str, ActiveOutage] = {}

    def start(self, platform: str, mode: str, delay_s: float = 0.0) -> ActiveOutage:
        if platform not in PLATFORMS:
            raise ValueError(f"Unknown platform '{platform}'")
        if mode not in MODES:
            raise ValueError(f"Unknown outage mode '{mode}'")
        self.stop(platform)
        outage = ActiveOutage(
            platform=platform,
            mode=mode,
            delay_s=max(0.0, delay_s),
            since=time.time(),
        )
        self._active[platform] = outage
        logger.info(
            "Simulated %s outage started (mode=%s, delay_s=%s)",
            platform,
            mode,
            outage.delay_s,
        )
        return outage

    def stop(self, platform: str) -> bool:
        outage = self._active.pop(platform, None)
        if outage is None:
            return False
        outage._release.set()
        logger.info("Simulated %s outage lifted", platform)
        return True

    def stop_all(self) -> None:
        for platform in list(self._active):
            self.stop(platform)

    def get(self, platform: str) -> Optional[ActiveOutage]:
        return self._active.get(platform)

    def status(self) -> Dict[str, Optional[Dict[str, Any]]]:
        return {
            platform: (
                self._active[platform].describe() if platform in self._active else None
            )
            for platform in PLATFORMS
        }


registry = OutageRegistry()


async def gate(platform: str, what: str) -> None:
    """Run one platform RPC through the active outage, if any.

    Cheap no-op while the platform is healthy: one dict lookup.
    """
    outage = registry.get(platform)
    if outage is None:
        return
    if outage.mode == "down":
        raise SimulatedOutageError(f"Simulated {platform} outage: {what} refused")
    if outage.mode == "slow":
        if outage.delay_s > 0:
            await asyncio.sleep(outage.delay_s)
        return
    await outage._hold(what)


def gated(
    platform: str,
) -> Callable[
    [Callable[..., Coroutine[Any, Any, T]]],
    Callable[..., Coroutine[Any, Any, T]],
]:
    """Mark an async RPC entry point as subject to simulated outages.

    The outage fires before the call does any work, so the bounds that
    wrap it keep measuring -- and failing -- exactly as they would for
    a platform that went down for real.
    """

    def decorator(
        fn: Callable[..., Coroutine[Any, Any, T]],
    ) -> Callable[..., Coroutine[Any, Any, T]]:
        @functools.wraps(fn)
        async def run(*args: Any, **kwargs: Any) -> T:
            await gate(platform, fn.__qualname__)
            return await fn(*args, **kwargs)

        return run

    return decorator
