"""Runtime fault injection for the platform backends.

Simulating an outage from outside (firewall rules, a stopped proxy) is
all-or-nothing and easy to get wrong. The registry here injects it at
the platform's RPC entry points instead: every store call of a platform
with an active outage passes through :func:`gate` first, which

* ``down``   refuses the call with :class:`SimulatedOutageError`,
* ``silent`` holds the call until the outage is lifted, so the caller's
  own bounds fire exactly as they would for a service that accepts the
  connection and never answers,
* ``slow``   delays the call by ``delay_s`` seconds.

The manager API exposes the registry to admins (``/api/outage``) and the
``/outage`` page drives it; an active outage is always logged.
"""

import asyncio
import functools
import logging
import time
from dataclasses import dataclass, field
from typing import (
    Any,
    Awaitable,
    Callable,
    Coroutine,
    Dict,
    Optional,
    ParamSpec,
    TypeVar,
)

logger = logging.getLogger(__name__)

PLATFORMS = ("telegram", "discord", "github", "gitlab")
MODES = ("down", "silent", "slow")
DEFAULT_MODE = "silent"

T = TypeVar("T")
P = ParamSpec("P")


class SimulatedOutageError(ConnectionError):
    """A simulated ``down`` outage refused the call.

    Derives from ``ConnectionError`` so the store layers treat it like
    any other transport failure.
    """


@dataclass
class ActiveOutage:
    """One platform's simulated outage, until it is lifted."""

    platform: str
    mode: str
    delay_s: float
    since: float
    release: asyncio.Event = field(default_factory=asyncio.Event)
    waiting: int = 0

    async def hold(self, what: str) -> None:
        """Block the call until the outage is lifted.

        Bounds wrapping the call keep running, so the caller fails over
        through its own timeouts, like with a truly silent service.
        """
        self.waiting += 1
        logger.info(
            "Simulated %s outage is holding %s (mode=%s)",
            self.platform,
            what,
            self.mode,
        )
        try:
            await self.release.wait()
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
    """The active outage per platform."""

    def __init__(self) -> None:
        self._active: Dict[str, ActiveOutage] = {}

    def start(self, platform: str, mode: str, delay_s: float = 0.0) -> ActiveOutage:
        if platform not in PLATFORMS:
            raise ValueError(f"Unknown platform '{platform}'")
        if mode not in MODES:
            raise ValueError(
                f"Unknown outage mode '{mode}'; available options: "
                f"{', '.join(MODES)}"
            )
        if delay_s < 0 or delay_s != delay_s:  # negative or NaN
            raise ValueError("delay_s must be zero or positive")
        self.stop(platform)
        outage = ActiveOutage(
            platform=platform, mode=mode, delay_s=delay_s, since=time.time()
        )
        self._active[platform] = outage
        logger.info(
            "Simulated %s outage started (mode=%s, delay_s=%s)",
            platform,
            mode,
            delay_s,
        )
        return outage

    def stop(self, platform: str) -> bool:
        outage = self._active.pop(platform, None)
        if outage is None:
            return False
        outage.release.set()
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
                outage.describe() if (outage := self._active.get(platform)) else None
            )
            for platform in PLATFORMS
        }


registry = OutageRegistry()


async def gate(platform: str, what: str) -> None:
    """Run one platform RPC through the active outage, if any.

    A no-op while the platform is healthy: one dict lookup.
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
    await outage.hold(what)


def gated(
    platform: str,
) -> Callable[[Callable[P, Awaitable[T]]], Callable[P, Coroutine[Any, Any, T]]]:
    """Mark an async RPC entry point as subject to simulated outages.

    The gate fires before the call does any work, so the bounds that
    wrap it measure the outage exactly as they would a real one.
    """

    def decorator(
        fn: Callable[P, Awaitable[T]],
    ) -> Callable[P, Coroutine[Any, Any, T]]:
        @functools.wraps(fn)
        async def run(*args: P.args, **kwargs: P.kwargs) -> T:
            await gate(platform, fn.__qualname__)
            return await fn(*args, **kwargs)

        return run

    return decorator
