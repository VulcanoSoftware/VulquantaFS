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

Deletions are simulated like every other call, with one addition: a deletion
the simulation refuses is kept and carried out once the service is
operational again (or at the latest at a graceful shutdown). VulquantaFS does
not retry a failed delete itself, so without this a test would leave data in
the backend for good.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from contextvars import ContextVar
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, Type

logger = logging.getLogger(__name__)

DEGRADED_DELAY_S = 1.5
PARTIAL_FAILURE_RATIO = 0.5

FAILING = {"major_outage", "maintenance"}

_status_of: Optional[Callable[[str], str]] = None
_last_logged: Dict[str, tuple[str, float]] = {}

# Deletions refused by a simulated outage, per service, in order. An entry
# leaves its queue only once it has been carried out (or really failed), so
# nothing is lost when a replay is interrupted.
_deferred: Dict[str, List[Tuple[str, Callable[[], Awaitable[Any]]]]] = {}
_replayers: Dict[str, "asyncio.Task[None]"] = {}
REPLAY_INTERVAL_S = 2.0
# Set while kept deletions are carried out regardless of the status (at
# shutdown): follow-up requests of such a deletion are not refused again.
_UNCONDITIONAL: ContextVar[bool] = ContextVar("faults_unconditional", default=False)
# One replayed deletion that takes longer is abandoned for now and retried.
REPLAY_ATTEMPT_TIMEOUT_S = 60.0
# A replayed deletion that fails (the backend itself, e.g. a rate limit) is
# tried this often in all before it is given up like a real failed delete.
REPLAY_MAX_ATTEMPTS = 3
_failures: Dict[int, int] = {}
# Part of a shutdown drain's budget kept to cancel and join unfinished work.
CLEANUP_MARGIN_S = 0.5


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


async def gate_deletion(
    service: str,
    what: str,
    delete: Callable[[], Awaitable[Any]],
    error: Type[BaseException] = ConnectionError,
) -> None:
    """Apply the simulated status to a deletion, like :func:`gate`.

    A refused deletion fails like any other call, and is also kept:
    ``delete()`` runs once ``service`` is operational again, or at the latest
    in :func:`run_deferred` at shutdown, so the data does not stay behind.
    ``delete()`` may return a list of ``(what, delete)`` follow-up requests;
    they are kept as entries of their own, next in line.
    """
    if _UNCONDITIONAL.get():
        return
    delay, fail = _decide(service, what)
    if fail:
        keep(service, what, delete)
        refused = _error(service, what, error)
        # Kept already: a caller's own retry would only keep it again.
        setattr(refused, "deletion_kept", True)
        raise refused
    if delay:
        await asyncio.sleep(delay)


def recheck_deletion(
    service: str,
    what: str,
    delete: Callable[[], Awaitable[Any]],
    error: Type[BaseException] = ConnectionError,
) -> None:
    """Right before an admitted deletion's request is sent (after e.g. a
    lookup it awaited): an outage declared meanwhile refuses and keeps it."""
    if _UNCONDITIONAL.get() or status(service) not in FAILING:
        return
    _note(service, status(service), what)
    keep(service, what, delete)
    refused = _error(service, what, error)
    setattr(refused, "deletion_kept", True)
    raise refused


def keep(service: str, what: str, delete: Callable[[], Awaitable[Any]]) -> None:
    """Keep a deletion that a simulated outage stopped, to carry it out once
    ``service`` is operational again."""
    _deferred.setdefault(service, []).append((what, delete))
    logger.warning(
        "Simulated outage of %s refused %s; it is kept and carried out "
        "once %s is operational again",
        service,
        what,
        service,
    )
    _ensure_replayer(service)


def deferred_count() -> int:
    return sum(len(v) for v in _deferred.values())


def _ensure_replayer(service: str) -> None:
    task = _replayers.get(service)
    if task is None or task.done():
        _replayers[service] = asyncio.get_running_loop().create_task(
            _replay_loop(service)
        )


async def _replay_loop(service: str) -> None:
    # One loop per service: a stalled deletion never holds up another one.
    while _deferred.get(service):
        await asyncio.sleep(REPLAY_INTERVAL_S)
        await _drain(service, check_status=True, attempt_timeout=None)


async def _drain(
    service: str, check_status: bool, attempt_timeout: Optional[float]
) -> None:
    """Carry out the kept deletions of ``service`` in order, one at a time.

    With ``check_status`` it stops as soon as the service is no longer
    operational (an outage declared meanwhile applies to the rest too).
    """
    queue = _deferred.get(service, [])
    token = _UNCONDITIONAL.set(not check_status)
    try:
        await _drain_queue(service, queue, check_status, attempt_timeout)
    finally:
        _UNCONDITIONAL.reset(token)


async def _drain_queue(
    service: str,
    queue: List[Tuple[str, Callable[[], Awaitable[Any]]]],
    check_status: bool,
    attempt_timeout: Optional[float],
) -> None:
    announced = False
    while queue:
        if check_status and status(service) != "operational":
            return
        entry = queue[0]
        what, delete = entry
        if not announced:
            announced = True
            logger.info(
                "Carrying out %d deletion(s) on %s that a simulated outage refused",
                len(queue),
                service,
            )
        limit = REPLAY_ATTEMPT_TIMEOUT_S if attempt_timeout is None else attempt_timeout
        follow_ups: Any = None
        try:
            follow_ups = await _within(delete, max(limit, 0.1))
        except _ReplayDeadline:
            # Slow is not failed (a real delete has no deadline): kept and
            # tried again, but behind the others, so one slow deletion never
            # holds up the rest of the queue.
            if queue and queue[0] is entry:
                queue.pop(0)
            queue.append(entry)
            logger.warning(
                "Deferred %s on %s did not finish in time; it is kept and tried "
                "again after the others",
                what,
                service,
            )
            return
        except Exception as ex:  # noqa: BLE001 - as a real failed delete
            if getattr(ex, "deletion_kept", False):
                # Refused again by an outage declared meanwhile and kept anew
                # (at the tail): put it back in its place, first in line.
                _failures.pop(id(delete), None)
                if queue and queue[0] is entry:
                    queue.pop(0)
                    if queue:
                        queue.insert(0, queue.pop())
                continue
            attempts = _failures.get(id(delete), 0) + 1
            if attempts < REPLAY_MAX_ATTEMPTS:
                _failures[id(delete)] = attempts
                logger.warning(
                    "Deferred %s on %s failed (%s: %s); it is kept and tried "
                    "again (attempt %d of %d)",
                    what,
                    service,
                    type(ex).__name__,
                    ex,
                    attempts,
                    REPLAY_MAX_ATTEMPTS,
                )
                if not check_status:
                    await asyncio.sleep(0.2)  # shutdown: right away, briefly
                    continue
                return
            _failures.pop(id(delete), None)
            logger.warning(
                "Deferred %s on %s failed: %s: %s", what, service, type(ex).__name__, ex
            )
        _failures.pop(id(delete), None)
        if queue and queue[0] is entry:
            queue.pop(0)
        if isinstance(follow_ups, list):
            # A kept deletion that turned into several requests: each becomes
            # its own entry, next in line, so progress survives a timeout or
            # an interruption and one failure does not drop the others.
            queue[0:0] = follow_ups
    _deferred.pop(service, None)


class _ReplayDeadline(Exception):
    """The replay's own time limit ran out (not a timeout the provider
    raised, which counts as an ordinary failure)."""


async def _within(delete: Callable[[], Awaitable[Any]], limit: float) -> Any:
    """Run ``delete`` within ``limit`` seconds; only the expiry of that
    limit becomes ``_ReplayDeadline``."""
    try:
        async with asyncio.timeout(limit) as window:
            return await delete()
    except TimeoutError:
        if window.expired():
            raise _ReplayDeadline from None
        raise


async def run_deferred(timeout_s: float) -> None:
    """Carry out every kept deletion now, whatever the simulated status
    (graceful shutdown: kept deletions would otherwise be lost)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(timeout_s, 0.1)
    replayers = [t for t in _replayers.values() if not t.done()]
    _replayers.clear()
    for task in replayers:
        task.cancel()
    if replayers:
        # A cancelled replay leaves its current entry in the queue; wait for
        # it to let go so no deletion runs twice at the same time.
        await asyncio.wait(replayers, timeout=max(deadline - loop.time(), 0.01))
    if not _deferred:
        return
    # The drains get the budget minus a short margin in which unfinished ones
    # are cancelled and joined, so none still runs when the backends close.
    margin = min(CLEANUP_MARGIN_S, max(timeout_s, 0.1) / 4)
    drains = [
        asyncio.ensure_future(
            _drain(
                service,
                check_status=False,
                attempt_timeout=max(deadline - margin - loop.time(), 0.1),
            )
        )
        for service in list(_deferred)
    ]
    try:
        await asyncio.wait(drains, timeout=max(deadline - margin - loop.time(), 0.01))
    finally:
        late = [t for t in drains if not t.done()]
        for task in late:
            task.cancel()
        if late:
            await asyncio.wait(late, timeout=max(deadline - loop.time(), 0.01))
    left = deferred_count()
    if left:
        logger.warning(
            "%d deletion(s) a simulated outage refused were not carried out "
            "before shutdown; that data stays in the backend",
            left,
        )


def reset() -> None:
    """Forget everything (tests)."""
    install(None)
    for task in _replayers.values():
        if not task.get_loop().is_closed():
            task.cancel()
    _replayers.clear()
    _deferred.clear()
    _failures.clear()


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
