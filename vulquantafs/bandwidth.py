"""How much of the internet connection the storage traffic may use.

Two limits, one per direction, count the file contents that go to and come
from Telegram and Discord::

    bandwidth:
      upload_limit: 20 Mbps     # a fixed speed ...
      download_limit: 80%       # ... or a share of what the speed test measured
      speedtest:
        enabled: true
        interval_hours: 12      # 0: only when the server starts

Everything else is too small to matter (descriptors, GitHub, GitLab) or does
not have to cross the internet (WebDAV and SFTP clients at home).

A transfer that has to wait for its turn is not a store that does not answer.
Deadlines around a transfer are therefore set with :func:`timeout`, whose clock
stands still while a limit holds the transfer back.
"""

from __future__ import annotations

import asyncio
import io
import math
import re
import time
from collections import deque
from contextlib import asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from typing import (
    Any,
    AsyncIterator,
    Callable,
    ContextManager,
    Coroutine,
    Deque,
    Iterator,
    Mapping,
    Optional,
    ParamSpec,
    Protocol,
    Tuple,
    TypeVar,
)

from aiohttp import payload
from aiohttp.abc import AbstractStreamWriter

from vulquantafs.utils import priority

BYTES_PER_MBIT = 1_000_000 / 8
# Below this a single Discord attachment takes longer than Discord waits.
MIN_MBPS = 1.0
MAX_MBPS = 1_000_000.0
# The shortest time between two tests: each one uses the whole connection.
MIN_INTERVAL_HOURS = 0.25
MAX_INTERVAL_HOURS = 24 * 365

# What may go out at once after a quiet moment, in seconds of the limit.
BURST_S = 0.1
# While clients wait, one in this many turns still goes to background copies.
BACKGROUND_TURN = 5
# For how long after the last wait a limit still counts as the bottleneck.
SATURATED_LINGER_S = 2.0
# Small enough to spread an attachment evenly over the seconds it takes.
BODY_CHUNK = 32 * 1024

_LIMIT = re.compile(r"(\d+(?:\.\d+)?)\s*(%|mbps|mbit/s)?", re.IGNORECASE)


# --- configuration ----------------------------------------------------------


@dataclass(frozen=True)
class Limit:
    """A fixed speed, or a share of the measured one. Exactly one is set."""

    mbps: Optional[float] = None
    percent: Optional[float] = None

    @classmethod
    def parse(cls, value: Any, what: str) -> Optional["Limit"]:
        """``20``, ``"20 Mbps"`` or ``"80%"``; nothing or 0 is no limit."""
        if value is None:
            return None
        text = str(value).strip()
        match = None if isinstance(value, bool) else _LIMIT.fullmatch(text)
        if match is None:
            raise ValueError(
                f"{what} must be a speed like '20 Mbps' or a percentage like "
                f"'80%', not {text!r}"
            )
        number = float(match[1])
        if match[2] == "%":
            if not 1 <= number <= 100:
                raise ValueError(f"{what}: a percentage must be from 1 to 100")
            return cls(percent=number)
        if number == 0:
            return None
        if not MIN_MBPS <= number <= MAX_MBPS:
            raise ValueError(
                f"{what}: a speed must be at least {MIN_MBPS:g} Mbps "
                f"(0 is no limit)"
            )
        return cls(mbps=number)

    def resolve(self, measured_mbps: Optional[float]) -> Optional[float]:
        """The limit in Mbps; ``None`` while it cannot be known yet."""
        if self.percent is None:
            return self.mbps
        if measured_mbps is None:
            return None
        return max(MIN_MBPS, measured_mbps * self.percent / 100)


@dataclass(frozen=True)
class SpeedtestConfig:
    enabled: bool = True
    interval_hours: float = 12.0

    @classmethod
    def from_dict(cls, data: Optional[Mapping[str, Any]]) -> "SpeedtestConfig":
        where = "vulquantafs.bandwidth.speedtest"
        _check_mapping(data, where, {"enabled", "interval_hours"})
        if not data:
            return cls()
        enabled = data.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"{where}.enabled must be true or false")
        hours = data.get("interval_hours", cls.interval_hours)
        if (
            isinstance(hours, bool)
            or not isinstance(hours, (int, float))
            or not math.isfinite(hours)
            or (hours != 0 and not MIN_INTERVAL_HOURS <= hours <= MAX_INTERVAL_HOURS)
        ):
            raise ValueError(
                f"{where}.interval_hours must be 0 (only at the start) or a "
                f"number from {MIN_INTERVAL_HOURS:g} to {MAX_INTERVAL_HOURS}"
            )
        return cls(enabled, float(hours))


@dataclass(frozen=True)
class BandwidthConfig:
    upload_limit: Optional[Limit] = None
    download_limit: Optional[Limit] = None
    speedtest: SpeedtestConfig = field(default_factory=SpeedtestConfig)

    @classmethod
    def from_dict(cls, data: Optional[Mapping[str, Any]]) -> "BandwidthConfig":
        where = "vulquantafs.bandwidth"
        _check_mapping(data, where, {"upload_limit", "download_limit", "speedtest"})
        if not data:
            return cls()
        config = cls(
            Limit.parse(data.get("upload_limit"), f"{where}.upload_limit"),
            Limit.parse(data.get("download_limit"), f"{where}.download_limit"),
            SpeedtestConfig.from_dict(data.get("speedtest")),
        )
        if config.uses_percent and not config.speedtest.enabled:
            raise ValueError(
                f"{where}: a limit in percent needs the speed test; switch "
                f"speedtest on or give the limit in Mbps"
            )
        return config

    @property
    def uses_percent(self) -> bool:
        return any(
            limit is not None and limit.percent is not None
            for limit in (self.upload_limit, self.download_limit)
        )


def _check_mapping(data: Any, where: str, known: set[str]) -> None:
    if data is None:
        return
    if not isinstance(data, Mapping):
        raise ValueError(f"{where} must be a mapping")
    if unknown := set(data) - known:
        raise ValueError(
            f"{where}: unknown key(s): {', '.join(sorted(map(str, unknown)))}"
        )


# --- deadlines that do not count the waiting --------------------------------


class _Pausable(Protocol):
    def pause(self) -> None: ...

    def resume(self) -> None: ...


class _Deadline:
    def __init__(self, window: asyncio.Timeout) -> None:
        self._window = window
        self._paused = 0
        self._left = 0.0
        self.over = False

    def pause(self) -> None:
        self._paused += 1
        when = self._window.when()
        if self._paused > 1 or self.over or when is None:
            return
        self._left = when - asyncio.get_running_loop().time()
        self._reschedule(None)

    def resume(self) -> None:
        self._paused -= 1
        if self._paused or self.over:
            return
        self._reschedule(asyncio.get_running_loop().time() + self._left)

    def _reschedule(self, when: Optional[float]) -> None:
        try:
            self._window.reschedule(when)
        except RuntimeError:
            self.over = True  # it expired in this very turn


_DEADLINES: ContextVar[Tuple[_Pausable, ...]] = ContextVar(
    "vulquantafs_deadlines", default=()
)


@asynccontextmanager
async def timeout(seconds: Optional[float]) -> AsyncIterator[None]:
    """``asyncio.timeout`` that leaves out the time a limit takes."""
    if seconds is None:
        yield
        return
    async with asyncio.timeout(seconds) as window:
        deadline = _Deadline(window)
        token = _DEADLINES.set((*_DEADLINES.get(), deadline))
        try:
            yield
        finally:
            deadline.over = True
            _DEADLINES.reset(token)


@contextmanager
def _deadlines_paused() -> Iterator[None]:
    deadlines = _DEADLINES.get()
    for deadline in deadlines:
        deadline.pause()
    try:
        yield
    finally:
        for deadline in deadlines:
            deadline.resume()


def awaiting_download_slot() -> ContextManager[None]:
    """For the wait for one of a store's download slots. With a limit, slots
    stay taken because of the limit, which says nothing about the store."""
    return nullcontext() if DOWNLOAD.mbps is None else _deadlines_paused()


class Producer:
    """Ties a task that reads ahead to whoever waits for its bytes.

    Such a task outlives the deadline it was started under, and the later
    ones are set in the task that consumes. So the waits inside
    :meth:`producing` stop the clock of whoever is :meth:`awaited` right now.
    """

    def __init__(self) -> None:
        self._waits = 0
        self._deadlines: Tuple[_Pausable, ...] = ()

    def pause(self) -> None:
        self._waits += 1
        if self._waits == 1:
            for deadline in self._deadlines:
                deadline.pause()

    def resume(self) -> None:
        self._waits -= 1
        if not self._waits:
            for deadline in self._deadlines:
                deadline.resume()

    @contextmanager
    def producing(self) -> Iterator[None]:
        token = _DEADLINES.set((self,))
        try:
            yield
        finally:
            _DEADLINES.reset(token)

    @contextmanager
    def awaited(self) -> Iterator[None]:
        self._deadlines = deadlines = _DEADLINES.get()
        if self._waits:
            for deadline in deadlines:
                deadline.pause()
        try:
            yield
        finally:
            self._deadlines = ()
            if self._waits:
                for deadline in deadlines:
                    deadline.resume()


# --- what is not limited ----------------------------------------------------

_UNMETERED: ContextVar[bool] = ContextVar("vulquantafs_unmetered", default=False)

P = ParamSpec("P")
T = TypeVar("T")


def unmetered(
    function: Callable[P, Coroutine[Any, Any, T]],
) -> Callable[P, Coroutine[Any, Any, T]]:
    """For what carries metadata: it is small, others wait for it, and it must
    not queue behind the contents of files."""

    @wraps(function)
    async def run(*args: P.args, **kwargs: P.kwargs) -> T:
        token = _UNMETERED.set(True)
        try:
            return await function(*args, **kwargs)
        finally:
            _UNMETERED.reset(token)

    return run


def metered() -> bool:
    """Whether an upload limit applies to what is being sent here."""
    return UPLOAD.mbps is not None and not _UNMETERED.get()


# --- the limiter ------------------------------------------------------------


class Limiter:
    """One direction: hands out turns so that the sum stays under the limit.

    A turn is given as soon as the previous ones are paid off, whatever its
    size, so a part larger than the burst never waits forever. Clients go
    before background copies.
    """

    def __init__(self, received: bool = False) -> None:
        # Whether the bytes are here already when they ask for their turn
        # (a download), or only leave once they get it.
        self._received = received
        self._rate: Optional[float] = None  # bytes per second
        self._credit = 0.0
        self._counted_at = 0.0
        self._clients: Deque[Tuple[asyncio.Future[None], int]] = deque()
        self._background: Deque[Tuple[asyncio.Future[None], int]] = deque()
        self._turns = 0
        self._timer: Optional[asyncio.TimerHandle] = None
        self._last_wait = float("-inf")
        # Every byte that crossed the line, limited or not.
        self.total = 0

    @property
    def mbps(self) -> Optional[float]:
        return None if self._rate is None else self._rate / BYTES_PER_MBIT

    def set_mbps(self, mbps: Optional[float]) -> None:
        self._refill()
        self._rate = None if mbps is None else mbps * BYTES_PER_MBIT
        if self._rate is None:
            self._credit = 0.0
        self._stop_timer()
        self._hand_out()

    def saturated(self) -> bool:
        """Whether the limit is what holds the transfers back right now."""
        return self._rate is not None and (
            bool(self._clients or self._background)
            or time.monotonic() - self._last_wait < SATURATED_LINGER_S
        )

    async def take(self, size: int) -> None:
        """Wait until ``size`` more bytes fit under the limit."""
        if self._received or self._rate is None or _UNMETERED.get():
            self.total += size
        if self._rate is None or size <= 0 or _UNMETERED.get():
            return
        self._refill()
        if not self._clients and not self._background and self._credit > 0:
            self._granted(size)
            return
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        queue = self._background if priority.in_background() else self._clients
        queue.append((waiter, size))
        self._hand_out()
        with _deadlines_paused():
            try:
                await waiter
            finally:
                self._last_wait = time.monotonic()

    def _granted(self, size: int) -> None:
        if self._rate is not None:
            self._credit -= size
        if not self._received:
            self.total += size

    def _refill(self) -> None:
        now = time.monotonic()
        if self._rate is not None:
            earned = (now - self._counted_at) * self._rate
            self._credit = min(self._credit + earned, self._rate * BURST_S)
        self._counted_at = now

    def _next(self) -> Optional[Tuple[asyncio.Future[None], int]]:
        while self._clients or self._background:
            self._turns += 1
            turn_for_background = self._turns % BACKGROUND_TURN == 0
            first, second = self._clients, self._background
            if turn_for_background:
                first, second = second, first
            waiter, size = (first or second).popleft()
            if not waiter.done():
                return waiter, size
        return None

    def _hand_out(self) -> None:
        self._refill()
        while self._rate is None or self._credit > 0:
            if (turn := self._next()) is None:
                return
            waiter, size = turn
            self._granted(size)
            waiter.set_result(None)
        if self._timer is None and (self._clients or self._background):
            # A little past the moment it is paid off, never a busy loop.
            delay = -self._credit / self._rate + 0.001
            self._timer = asyncio.get_running_loop().call_later(delay, self._on_timer)

    def _on_timer(self) -> None:
        self._timer = None
        self._hand_out()

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None


# Process-wide: every store shares the one connection.
UPLOAD = Limiter()
DOWNLOAD = Limiter(received=True)


# --- request bodies ---------------------------------------------------------


class MeteredBytes(io.BytesIO):
    """A buffer that aiohttp sends at the pace of the upload limit."""


class _MeteredPayload(payload.BytesIOPayload):
    def __init__(self, value: io.BytesIO, *args: Any, **kwargs: Any) -> None:
        super().__init__(value, *args, **kwargs)
        self._begin = value.tell()

    async def write_with_length(
        self, writer: AbstractStreamWriter, content_length: Optional[int]
    ) -> None:
        self._value.seek(self._begin)  # a request can be sent again
        left = self.size if content_length is None else content_length
        while left > 0 and (chunk := self._value.read(min(BODY_CHUNK, left))):
            left -= len(chunk)
            await UPLOAD.take(len(chunk))
            await writer.write(chunk)


payload.PAYLOAD_REGISTRY.register(
    _MeteredPayload, MeteredBytes, order=payload.Order.try_first
)
