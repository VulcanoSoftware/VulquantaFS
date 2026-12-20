"""Make simulated outages real for VulquantaFS itself.

The /outage page sets a status per service. With ``vulquantafs.outage_impact``
on (the default), every call this process makes to that service then behaves
as if the service really had that status, so an administrator can watch how
transfers, retries, mirrors and failover react without waiting for a real
outage:

- ``degraded``: every call is delayed by ``DEGRADED_DELAY_S``.
- ``partial_outage``: about ``PARTIAL_FAILURE_RATIO`` of the calls fail, the
  others are delayed.
- ``major_outage`` and ``maintenance``: every call fails.

A failing call raises the error the real client raises when the service
cannot be reached, so the code above it takes its normal outage path. Only
this process is affected: the services themselves, other programs and the
network are untouched. Setting the service back to operational ends it.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any, Awaitable, Callable, Dict, Optional, Type

logger = logging.getLogger(__name__)

DEGRADED_DELAY_S = 1.5
PARTIAL_FAILURE_RATIO = 0.5

FAILING = {"major_outage", "maintenance"}

_status_of: Optional[Callable[[str], str]] = None
_last_logged: Dict[str, tuple[str, float]] = {}


def install(status_of: Optional[Callable[[str], str]]) -> None:
    """Use ``status_of(service)`` for the simulated status; ``None`` turns
    the impact off (announcements only)."""
    global _status_of
    _status_of = status_of
    _last_logged.clear()


def status(service: str) -> str:
    if _status_of is None:
        return "operational"
    try:
        return _status_of(service)
    except Exception:  # noqa: BLE001 - a broken store never breaks I/O
        return "operational"


def _note(service: str, state: str, what: str) -> None:
    # One line per service and status per 30 s: visible, not a flood.
    now = time.monotonic()
    last = _last_logged.get(service)
    if last is None or last[0] != state or now - last[1] >= 30:
        _last_logged[service] = (state, now)
        logger.warning(
            "Simulated %s for %s is in effect (%s); set it back to operational "
            "on the /outage page to end it",
            state.replace("_", " "),
            service,
            what,
        )


def _decide(service: str, what: str) -> tuple[float, bool]:
    """(delay in seconds, fail?) for one call."""
    state = status(service)
    if state == "operational":
        return 0.0, False
    _note(service, state, what)
    if state in FAILING:
        return 0.0, True
    roll = random.random()  # noqa: S311 - a test fault, not cryptography
    if state == "partial_outage" and roll < PARTIAL_FAILURE_RATIO:
        return 0.0, True
    return DEGRADED_DELAY_S, False


def _error(service: str, what: str, error: Type[BaseException]) -> BaseException:
    # Exactly the error type the real client raises, so the code above takes
    # the same path as in a real outage; the text says it is simulated.
    return error(f"{service} is unavailable (simulated outage, {what})")


async def gate(
    service: str, what: str, error: Type[BaseException] = ConnectionError
) -> None:
    """Apply the simulated status of ``service`` to one call (async code)."""
    delay, fail = _decide(service, what)
    if fail:
        raise _error(service, what, error)
    if delay:
        await asyncio.sleep(delay)


def gate_sync(
    service: str, what: str, error: Type[BaseException] = ConnectionError
) -> None:
    """The same for blocking client code (it runs in a worker thread)."""
    delay, fail = _decide(service, what)
    if fail:
        raise _error(service, what, error)
    if delay:
        time.sleep(delay)


async def gated(
    service: str,
    what: str,
    action: Awaitable[Any],
    error: Type[BaseException] = ConnectionError,
) -> Any:
    """Await ``action`` behind :func:`gate`; a refused call never starts it."""
    try:
        await gate(service, what, error)
    except BaseException:
        close = getattr(action, "close", None)
        if close is not None:
            close()  # an un-awaited coroutine would warn
        raise
    return await action
