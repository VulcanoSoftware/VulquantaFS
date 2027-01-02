"""Measures the internet connection, and sets the limits that depend on it.

The test loads and sends data over a few connections at once for some seconds,
against the public measuring server of Cloudflare (``speed.cloudflare.com``,
the one behind their speed test website). It takes no extra program and no
account.

It goes through the same proxy as the storage traffic, when there is one: that
is the connection the limits are about, and nothing leaves past a proxy.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import suppress
from dataclasses import asdict, dataclass
from typing import Any, List, Optional, Sequence, Tuple, Type

import aiohttp

from vulquantafs import bandwidth, netproxy
from vulquantafs.bandwidth import BYTES_PER_MBIT, BandwidthConfig, Limit, Limiter
from vulquantafs.utils import activity

logger = logging.getLogger(__name__)

SERVER = "https://speed.cloudflare.com"
CONNECTIONS = 4
PINGS = 5
# How long each direction is measured, and how much of its start is left out:
# a connection needs a moment to get up to speed.
PHASE_S = 4.0
WARMUP_S = 1.0
# The most one test uses, so a very fast line does not burn gigabytes.
DOWNLOAD_CAP = 250_000_000
UPLOAD_CAP = 125_000_000
DOWNLOAD_REQUEST = 25_000_000
UPLOAD_FIRST = 32 * 1024
UPLOAD_LARGEST = 4 * 1024 * 1024
# An upload counts once the server confirmed it; the last ones get this long.
UPLOAD_TAIL_S = 5.0
# A start never waits longer than this for the whole test.
TEST_TIMEOUT_S = 20.0

# A server that restarts in a loop must not test every time.
FRESH_S = 15 * 60.0
# After a failed test the next one does not wait for the whole interval.
RETRY_S = 15 * 60.0
# A test during a transfer measures what is left over, and slows it down: it
# waits for a quiet moment, but not forever.
BUSY_CHECK_S = 30.0
BUSY_PATIENCE_S = 3600.0


class SpeedtestError(Exception):
    """The connection could not be measured."""


@dataclass(frozen=True)
class Result:
    download_mbps: float
    upload_mbps: float
    ping_ms: float
    measured_at: float

    @classmethod
    def from_dict(cls, data: Any) -> "Result":
        values = {key: float(data[key]) for key in cls.__dataclass_fields__}
        if not all(0 <= value < float("inf") for value in values.values()):
            raise ValueError("not a measurement")
        return cls(**values)

    @property
    def age_s(self) -> float:
        # A clock that was set back must not keep an old result fresh.
        age = time.time() - self.measured_at
        return age if age >= 0 else float("inf")


# --- measuring --------------------------------------------------------------


def _session() -> aiohttp.ClientSession:
    proxied = (s for s in ("telegram", "discord") if netproxy.proxy_for(s))
    service = next(proxied, None)
    kwargs = netproxy.aiohttp_session_kwargs(service) if service else {}
    return aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=None, sock_connect=5.0, sock_read=5.0),
        **kwargs,
    )


def _check(response: aiohttp.ClientResponse) -> None:
    if response.status != 200:
        raise SpeedtestError(f"the test server answered {response.status}")


async def _ping(session: aiohttp.ClientSession) -> float:
    times: List[float] = []
    # The first one also opens the connection, and does not count.
    for _ in range(PINGS + 1):
        started = time.monotonic()
        async with session.get(f"{SERVER}/__down", params={"bytes": "0"}) as response:
            _check(response)
            await response.read()
        times.append(time.monotonic() - started)
    return sorted(times[1:])[PINGS // 2] * 1000


async def _run_all(workers: Sequence[Any], seconds: float) -> List[BaseException]:
    """Run the connections of one phase; what broke one is returned."""
    tasks = [asyncio.ensure_future(worker) for worker in workers]
    try:
        await asyncio.wait(tasks, timeout=seconds)
    finally:
        for task in tasks:
            task.cancel()
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
    return [
        o
        for o in outcomes
        if isinstance(o, BaseException) and not isinstance(o, asyncio.CancelledError)
    ]


def _mbps(size: float, seconds: float, errors: List[BaseException]) -> float:
    if size <= 0 or seconds <= 0:
        raise errors[0] if errors else SpeedtestError("no data came through")
    return size / seconds / BYTES_PER_MBIT


async def _download(session: aiohttp.ClientSession) -> float:
    started = time.monotonic()
    received = 0
    # When the warm-up was over, and what had been received by then.
    warm: Optional[Tuple[float, int]] = None
    last = started

    async def load() -> None:
        nonlocal received, warm, last
        while True:
            async with session.get(
                f"{SERVER}/__down", params={"bytes": str(DOWNLOAD_REQUEST)}
            ) as response:
                _check(response)
                async for chunk in response.content.iter_any():
                    received += len(chunk)
                    last = time.monotonic()
                    if warm is None and last - started >= WARMUP_S:
                        warm = (last, received)
                    if received >= DOWNLOAD_CAP:
                        return

    errors = await _run_all([load() for _ in range(CONNECTIONS)], PHASE_S)
    if warm is not None and last - warm[0] >= PHASE_S / 8:
        return _mbps(received - warm[1], last - warm[0], errors)
    return _mbps(received, last - started, errors)


async def _upload(session: aiohttp.ClientSession) -> float:
    started = time.monotonic()
    block = memoryview(os.urandom(UPLOAD_LARGEST))
    sent = 0
    closed: Optional[float] = None  # when the first connection stopped sending
    # Counted by what the server confirmed: what was handed to the operating
    # system can still be waiting on this side of a slow line.
    confirmed: List[Tuple[float, float, int]] = []

    async def send() -> None:
        nonlocal sent, closed
        size = UPLOAD_FIRST
        while (begin := time.monotonic()) - started < PHASE_S and sent < UPLOAD_CAP:
            sent += size
            async with session.post(f"{SERVER}/__up", data=block[:size]) as response:
                _check(response)
                await response.read()
            end = time.monotonic()
            confirmed.append((begin, end, size))
            if end - begin < PHASE_S / 5:
                size = min(size * 2, UPLOAD_LARGEST)
        closed = closed or begin

    errors = await _run_all(
        [send() for _ in range(CONNECTIONS)], PHASE_S + UPLOAD_TAIL_S
    )
    if not confirmed:
        return _mbps(0, 0, errors)
    until = closed or max(end for _, end, _ in confirmed)
    since = started + WARMUP_S
    if until - since < PHASE_S / 8:
        since = started
    # A request that was only partly inside the window counts for that part.
    size = sum(
        size * max(0.0, min(end, until) - max(begin, since)) / max(end - begin, 1e-6)
        for begin, end, size in confirmed
    )
    return _mbps(size, until - since, errors)


async def _with_own_traffic(phase: Any, limiter: Limiter) -> float:
    """What our own transfers used meanwhile is part of the connection too."""
    before, started = limiter.total, time.monotonic()
    measured = await phase
    own = (limiter.total - before) / max(time.monotonic() - started, 1e-6)
    return measured + own / BYTES_PER_MBIT


async def measure() -> Result:
    """One complete test. Raises :class:`SpeedtestError` when it fails."""
    broken: Tuple[Type[BaseException], ...] = (
        aiohttp.ClientError,
        OSError,
        *netproxy.client_errors(),
    )
    try:
        async with asyncio.timeout(TEST_TIMEOUT_S), _session() as session:
            ping = await _ping(session)
            down = await _with_own_traffic(_download(session), bandwidth.DOWNLOAD)
            up = await _with_own_traffic(_upload(session), bandwidth.UPLOAD)
    except TimeoutError as ex:
        raise SpeedtestError("the test server did not answer in time") from ex
    except broken as ex:
        raise SpeedtestError(
            f"the test server cannot be reached ({type(ex).__name__})"
        ) from ex
    return Result(round(down, 2), round(up, 2), round(ping, 1), time.time())


# --- keeping the limits up to date ------------------------------------------


class SpeedtestWorker:
    """Sets the limits at the start, and again after every test."""

    def __init__(self, config: BandwidthConfig, path: str) -> None:
        self._config = config
        self._path = path
        self._task: Optional[asyncio.Task[None]] = None
        self.result: Optional[Result] = None
        self.error: Optional[str] = None

    async def first_look(self) -> None:
        """Measure before the server starts, unless that was done just now."""
        if self._config.speedtest.enabled:
            self.result = self._load()
            if self.result is None or self.result.age_s > FRESH_S:
                logger.info("Measuring the speed of the internet connection...")
                await self._test()
        self._apply()

    def start(self) -> None:
        if self._config.speedtest.enabled and self._delay() is not None:
            self._task = asyncio.create_task(self._run(), name="speedtest")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    def _delay(self) -> Optional[float]:
        """Seconds until the next test; ``None`` when there is none to come."""
        interval = self._config.speedtest.interval_hours * 3600
        if self.error is not None and (interval or self._config.uses_percent):
            return min(interval, RETRY_S) if interval else RETRY_S
        return interval or None

    async def _run(self) -> None:
        while (delay := self._delay()) is not None:
            await asyncio.sleep(delay)
            waited = 0.0
            while activity.running() and waited < BUSY_PATIENCE_S:
                await asyncio.sleep(BUSY_CHECK_S)
                waited += BUSY_CHECK_S
            await self._test()
            self._apply()
            if self.error is None and self.result is not None:
                logger.info(
                    "Speed test: %s down, %s up; limits: %s down, %s up",
                    speed(self.result.download_mbps),
                    speed(self.result.upload_mbps),
                    speed(bandwidth.DOWNLOAD.mbps),
                    speed(bandwidth.UPLOAD.mbps),
                )

    async def _test(self) -> None:
        try:
            self.result = await measure()
            self.error = None
        except SpeedtestError as ex:
            self.error = str(ex)
        except Exception as ex:
            # Whatever a test runs into, the server goes on without it.
            logger.debug("The speed test broke", exc_info=True)
            self.error = f"unexpected error ({type(ex).__name__})"
        if self.error is not None:
            logger.warning(
                "The speed test failed: %s. %s",
                self.error,
                (
                    "The previous result stays in use."
                    if self.result is not None
                    else (
                        "Limits in percent do not work until a test succeeds."
                        if self._config.uses_percent
                        else "The limits do not depend on it."
                    )
                ),
            )
            return
        self._save()

    def _apply(self) -> None:
        up, down = self._config.upload_limit, self._config.download_limit
        result = self.result
        bandwidth.UPLOAD.set_mbps(
            up.resolve(result.upload_mbps if result else None) if up else None
        )
        bandwidth.DOWNLOAD.set_mbps(
            down.resolve(result.download_mbps if result else None) if down else None
        )

    def _load(self) -> Optional[Result]:
        try:
            with open(self._path, encoding="utf-8") as f:
                return Result.from_dict(json.load(f))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as ex:
            logger.warning("The saved speed test is unreadable: %s", ex)
            return None

    def _save(self) -> None:
        if self.result is None:
            return
        temporary = f"{self._path}.tmp"
        try:
            with open(temporary, "w", encoding="utf-8") as f:
                json.dump(asdict(self.result), f)
            os.replace(temporary, self._path)
        except OSError as ex:
            logger.warning("The speed test result could not be saved: %s", ex)

    # -- the startup screen --------------------------------------------------

    def rows(self) -> List[Tuple[str, str]]:
        test = self._config.speedtest
        rows: List[Tuple[str, str]] = []
        if not test.enabled:
            rows.append(("Speed test", "off"))
        elif self.result is None:
            rows.append(
                ("Speed test", f"failed: {self.error}" if self.error else "not done")
            )
        else:
            rows += [
                ("Download", speed(self.result.download_mbps)),
                ("Upload", speed(self.result.upload_mbps)),
                ("Ping", f"{self.result.ping_ms:.0f} ms"),
                ("Measured", self._when(self.result)),
            ]
        result = self.result
        down = result.download_mbps if result else None
        up = result.upload_mbps if result else None
        rows += [
            (
                "Download limit",
                _limit(self._config.download_limit, down),
            ),
            (
                "Upload limit",
                _limit(self._config.upload_limit, up),
            ),
        ]
        if test.enabled:
            hours = test.interval_hours
            rows.append(
                (
                    "Next tests",
                    (
                        "every hour"
                        if hours == 1
                        else f"every {hours:g} hours" if hours else "only at the start"
                    ),
                )
            )
        return rows

    def _when(self, result: Result) -> str:
        minutes = result.age_s / 60
        if minutes < 1:
            text = "just now"
        elif minutes < 120:
            text = f"{minutes:.0f} min ago"
        elif minutes < 48 * 60:
            text = f"{minutes / 60:.0f} hours ago"
        else:
            text = time.strftime("%Y-%m-%d", time.localtime(result.measured_at))
        return f"{text} (the new test failed: {self.error})" if self.error else text


def speed(mbps: Optional[float]) -> str:
    if mbps is None:
        return "none"
    return f"{mbps:.0f} Mbps" if mbps >= 100 else f"{mbps:.1f} Mbps"


def _limit(limit: Optional[Limit], measured: Optional[float]) -> str:
    if limit is None:
        return "none"
    if limit.percent is None:
        return speed(limit.mbps)
    resolved = limit.resolve(measured)
    if resolved is None:
        return f"{limit.percent:g}%, not in effect until a speed test succeeds"
    return f"{speed(resolved)} ({limit.percent:g}% of {speed(measured)})"
