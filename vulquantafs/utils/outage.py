"""Simulated platform outages, for testing the redundancy behaviour.

Taking a platform down from the outside (a firewall rule, a stopped proxy) is
hard to do for one platform at a time. The registry here injects the failure
inside the process, where each platform's requests leave it:

* Telegram: inside ``ITDLibClient._bounded``, so the RPC bound keeps running;
* Discord: when a channel is resolved, which every bot operation does first;
* GitHub: in PyGithub's connection (:func:`gate_github`);
* GitLab: in both metadata stores' request functions.

Modes: ``down`` refuses a call, ``silent`` holds it until the outage is lifted
(so the callers' own bounds fire, as for a service that answers nothing) and
``slow`` delays it. Admins control the registry through ``/api/outage``; it is
empty after every start and costs one dictionary lookup per call while empty.

The injected errors derive from the exception types the real transports raise,
so failover and circuit breakers treat them like real ones. The outage does
not reproduce network-level effects such as a broken proxy tunnel.
"""

import asyncio
import logging
import math
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Type

import aiohttp
import requests

logger = logging.getLogger(__name__)

PLATFORMS = ("telegram", "discord", "github", "gitlab")
MODES = ("down", "silent", "slow")
DEFAULT_MODE = "silent"
MAX_DELAY_SECONDS = 600.0
# How often a held asynchronous call looks whether it was released.
HOLD_POLL_SECONDS = 0.2
# A held call in a worker thread gives up after this long, like the HTTP
# client's own timeout would; it must not occupy the thread forever.
SYNC_HOLD_SECONDS = 15.0


class SimulatedOutageError(ConnectionError):
    """A call failed because of a simulated outage."""


class SimulatedAiohttpError(SimulatedOutageError, aiohttp.ClientOSError):
    pass


class SimulatedRequestsError(SimulatedOutageError, requests.exceptions.ConnectionError):
    pass


@dataclass
class ActiveOutage:
    platform: str
    mode: str
    delay_s: float
    since: float = field(default_factory=time.time)
    released: threading.Event = field(default_factory=threading.Event)
    waiting: int = 0

    def describe(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "delay_s": self.delay_s,
            "since": self.since,
            "waiting": self.waiting,
        }


class OutageRegistry:
    """The active outage per platform. Safe to consult from any thread."""

    def __init__(self) -> None:
        self._active: Dict[str, ActiveOutage] = {}
        self._lock = threading.Lock()

    def start(self, platform: str, mode: str, delay_s: float = 0.0) -> ActiveOutage:
        if platform not in PLATFORMS:
            raise ValueError(f"Unknown platform '{platform}'")
        if mode not in MODES:
            raise ValueError(f"Unknown outage mode '{mode}'")
        if not math.isfinite(delay_s) or not 0 <= delay_s <= MAX_DELAY_SECONDS:
            raise ValueError(f"delay_s must be between 0 and {MAX_DELAY_SECONDS:g}")
        outage = ActiveOutage(platform, mode, delay_s)
        with self._lock:
            previous = self._active.get(platform)
            self._active[platform] = outage
        # Released calls look again and meet the new outage.
        if previous is not None:
            previous.released.set()
        logger.warning(
            "Simulated %s outage started (mode=%s, delay_s=%g)",
            platform,
            mode,
            delay_s,
        )
        return outage

    def stop(self, platform: str) -> bool:
        with self._lock:
            outage = self._active.pop(platform, None)
        if outage is None:
            return False
        outage.released.set()
        logger.warning("Simulated %s outage lifted", platform)
        return True

    def stop_all(self) -> None:
        for platform in PLATFORMS:
            self.stop(platform)

    def get(self, platform: str) -> Optional[ActiveOutage]:
        return self._active.get(platform)

    def status(self) -> Dict[str, Optional[Dict[str, Any]]]:
        return {
            platform: outage.describe() if (outage := self.get(platform)) else None
            for platform in PLATFORMS
        }


registry = OutageRegistry()


async def gate(
    platform: str,
    what: str,
    error: Type[SimulatedOutageError] = SimulatedOutageError,
) -> None:
    """Run one asynchronous platform call through the active outage."""
    while (outage := registry.get(platform)) is not None:
        if outage.mode == "down":
            raise error(f"Simulated {platform} outage: {what} refused")
        deadline = (
            time.monotonic() + outage.delay_s if outage.mode == "slow" else math.inf
        )
        outage.waiting += 1
        try:
            while not outage.released.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(
                    min(HOLD_POLL_SECONDS, max(0.0, deadline - time.monotonic()))
                )
        finally:
            outage.waiting -= 1
        if outage.mode == "slow" and not outage.released.is_set():
            return


def gate_sync(
    platform: str,
    what: str,
    error: Type[SimulatedOutageError] = SimulatedRequestsError,
) -> None:
    """The :func:`gate` of a blocking client running in a worker thread."""
    while (outage := registry.get(platform)) is not None:
        # Never block the event loop itself: that would freeze every
        # session, including the request that lifts the outage.
        on_loop = asyncio._get_running_loop() is not None
        if outage.mode == "down" or (on_loop and outage.mode == "silent"):
            raise error(f"Simulated {platform} outage: {what} refused")
        if on_loop:
            return
        timeout = outage.delay_s if outage.mode == "slow" else SYNC_HOLD_SECONDS
        outage.waiting += 1
        try:
            released = outage.released.wait(timeout)
        finally:
            outage.waiting -= 1
        if not released:
            if outage.mode == "slow":
                return
            raise error(f"Simulated {platform} outage: {what} was not answered")


def gate_github(client: Any) -> Any:
    """Make every request of a PyGithub client subject to a github outage.

    PyGithub has no request hook, so the connection classes of this client are
    wrapped. Without those internals only the simulation is unavailable.
    """
    requester = client.requester
    names = (
        "_Requester__httpConnectionClass",
        "_Requester__httpsConnectionClass",
        "_Requester__connectionClass",
        "_Requester__scheme",
    )
    if not all(hasattr(requester, name) for name in names):
        logger.warning("This PyGithub version cannot simulate a github outage")
        return client

    def gated(base: Any) -> Any:
        class GatedConnection(base):
            def getresponse(self) -> Any:
                gate_sync("github", "a GitHub request")
                return super().getresponse()

        return GatedConnection

    http = gated(requester._Requester__httpConnectionClass)
    https = gated(requester._Requester__httpsConnectionClass)
    requester._Requester__httpConnectionClass = http
    requester._Requester__httpsConnectionClass = https
    requester._Requester__connectionClass = (
        https if requester._Requester__scheme == "https" else http
    )
    return client
