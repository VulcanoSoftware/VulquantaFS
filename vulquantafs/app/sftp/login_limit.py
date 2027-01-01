"""Slows down and stops password guessing on the SFTP server.

Failed passwords are counted per client address and per username, in memory
only. Every failure makes the next attempt wait longer, and after a number of
failures the address or the username is refused for a while.
"""

import asyncio
import contextlib
import ipaddress
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import AsyncIterator, Callable, Dict, List, Optional

from vulquantafs.config import SFTPRateLimitConfig

logger = logging.getLogger(__name__)

# How often a waiting attempt looks again while another one is being checked.
POLL_S = 0.05
# A client may send a name of many kilobytes; that must not fill the memory.
MAX_NAME_LENGTH = 128


def address_key(address: str) -> str:
    """The address, or the /64 network of an IPv6 address: that is what one
    customer gets, with more addresses than anybody can count."""
    try:
        ip = ipaddress.ip_address(address.partition("%")[0])
    except ValueError:
        return address
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network((ip, 64), strict=False))
    return str(ip)


@dataclass
class _Record:
    # Failures by who the other side was: the username in the record of an
    # address, the address in that of a username. A successful login takes
    # back only its own, so it cannot wipe out somebody else's guesses.
    failures: Dict[str, int] = field(default_factory=dict)
    checking: int = 0
    wait_until: float = 0.0
    forget_at: float = 0.0
    locked: bool = False

    @property
    def total(self) -> int:
        return sum(self.failures.values())


class _Counter:
    """The records of all addresses, or those of all usernames."""

    def __init__(
        self,
        label: str,
        max_attempts: int,
        config: SFTPRateLimitConfig,
        clock: Callable[[], float],
    ):
        self._label = label
        self._max_attempts = max_attempts
        self._config = config
        self._clock = clock
        self._records: "OrderedDict[str, _Record]" = OrderedDict()

    def __len__(self) -> int:
        return len(self._records)

    def _find(self, key: str) -> Optional[_Record]:
        record = self._records.get(key)
        if record and record.failures and self._clock() >= record.forget_at:
            record.failures.clear()
            record.locked = False
            record.wait_until = 0.0
        return record

    def is_locked(self, key: str) -> bool:
        record = self._find(key)
        return record is not None and record.locked

    def wait_s(self, key: str) -> float:
        """How long an attempt has to wait before it may be checked."""
        record = self._find(key)
        if record is None:
            return 0.0
        # Without failures a client may log in over several connections at
        # once, but never with more attempts than it has left.
        room = 1 if record.failures else self._max_attempts
        if record.checking >= room:
            return max(POLL_S, record.wait_until - self._clock())
        return max(0.0, record.wait_until - self._clock())

    def begin(self, key: str) -> None:
        if key not in self._records:
            self._make_room(1)
            self._records[key] = _Record()
        self._records[key].checking += 1

    def end(self, key: str) -> None:
        record = self._records[key]
        record.checking -= 1
        if not record.checking and not record.failures:
            del self._records[key]
        else:
            self._make_room(0)

    def failed(self, key: str, other: str) -> None:
        # Older failures can have expired while this password was checked.
        record = self._find(key)
        assert record is not None  # begin() made it, and it is being checked
        self._records.move_to_end(key)
        record.failures[other] = record.failures.get(other, 0) + 1
        now = self._clock()
        if record.total >= self._max_attempts:
            if not record.locked:
                logger.warning(
                    "SFTP: %d wrong passwords for %s %r; its password logins are "
                    "refused for %g seconds",
                    record.total,
                    self._label,
                    key,
                    self._config.lockout_s,
                )
            record.locked = True
            record.wait_until = record.forget_at = now + self._config.lockout_s
            return
        # The exponent is bounded: a float overflows at 2 ** 1024.
        backoff = self._config.initial_backoff_s * 2 ** min(record.total - 1, 60)
        record.wait_until = now + min(backoff, self._config.max_backoff_s)
        record.forget_at = max(
            record.wait_until, now + self._config.forget_failures_after_s
        )

    def succeeded(self, key: str, other: str) -> None:
        record = self._find(key)
        if record is None or record.failures.pop(other, None) is None:
            return
        if not record.failures:
            record.wait_until = 0.0
            record.locked = False
            if not record.checking:
                del self._records[key]

    def _make_room(self, new: int) -> None:
        most = self._config.max_tracked - new
        # Records of passwords being checked now are never dropped, so for a
        # moment there can be more than the maximum: one for each connection
        # that is open anyway. Refusing those would let an attacker with many
        # connections shut everybody out.
        if len(self._records) <= most:
            return
        now = self._clock()
        for key, record in list(self._records.items()):
            if not record.checking and now >= record.forget_at:
                del self._records[key]
        if len(self._records) <= most:
            return
        # Full of recent failures: the oldest go, those that are locked last.
        idle = [key for key, record in self._records.items() if not record.checking]
        idle.sort(key=lambda key: self._records[key].locked)
        for key in idle[: len(self._records) - most]:
            del self._records[key]


class Attempt:
    """One password that is being checked. Counts as wrong unless told."""

    def __init__(self) -> None:
        self.succeeded = False


class LoginLimiter:
    """Shared by all connections; used from the event loop only."""

    def __init__(
        self,
        config: SFTPRateLimitConfig,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], "asyncio.Future[None]"] = asyncio.sleep,  # type: ignore[assignment]
    ):
        self._config = config
        self._clock = clock
        self._sleep = sleep
        self._addresses = _Counter(
            "the address", config.max_attempts_per_ip, config, clock
        )
        self._users = _Counter(
            "the username", config.max_attempts_per_user, config, clock
        )
        # Who logged in from where. A stranger who guesses at a username must
        # not be able to lock its owner out.
        self._known: "OrderedDict[tuple[str, str], None]" = OrderedDict()

    def _counters(self, address: str, username: str) -> List[tuple[_Counter, str, str]]:
        counters = []
        if self._config.max_attempts_per_ip:
            counters.append((self._addresses, address, username))
        if self._config.max_attempts_per_user and (address, username) not in (
            self._known
        ):
            counters.append((self._users, username, address))
        return counters

    @contextlib.asynccontextmanager
    async def attempt(
        self, address: str, username: str
    ) -> AsyncIterator[Optional[Attempt]]:
        """Wait for its turn and give an :class:`Attempt` to fill in, or
        ``None`` when this attempt is refused without looking at it."""
        if not self._config.enabled:
            yield Attempt()
            return
        address, username = address_key(address), username[:MAX_NAME_LENGTH]
        give_up_at = self._clock() + 2 * self._config.max_backoff_s + 10
        while True:
            counters = self._counters(address, username)
            if any(counter.is_locked(key) for counter, key, _ in counters):
                yield None
                return
            wait = max((c.wait_s(key) for c, key, _ in counters), default=0.0)
            if not wait:
                break
            if self._clock() + wait > give_up_at:
                yield None
                return
            await self._sleep(wait)

        # No await between the check above and this: nobody can slip in.
        for counter, key, _ in counters:
            counter.begin(key)
        attempt = Attempt()
        try:
            yield attempt
        finally:
            for counter, key, other in counters:
                if not attempt.succeeded:
                    counter.failed(key, other)
                counter.end(key)

    def logged_in(self, address: str, username: str) -> None:
        """A login that went through, with a password or with a key."""
        if not self._config.enabled:
            return
        address, username = address_key(address), username[:MAX_NAME_LENGTH]
        self._addresses.succeeded(address, username)
        self._users.succeeded(username, address)
        self._known[(address, username)] = None
        self._known.move_to_end((address, username))
        while len(self._known) > self._config.max_tracked:
            self._known.popitem(last=False)
