"""Simulated outages for the backing services.

The manager's ``/outage`` endpoints flip the switches kept here; the
backends consult them at the one boundary every network call of that
service passes through. A switched-off service refuses its calls with
the same error a real outage produces, so the existing failover,
replication and heal logic reacts exactly as it would to the real
thing -- transfers fail over to the mirrors, metadata stores are marked
stale and catch up once the outage is lifted.

The switches live outside any single client because one process serves
every store and the manager: a flip here is visible to all of them at
once.
"""

import threading
from typing import Optional

from vulquantafs.errors import RpcTimeoutError

# The services an outage can be simulated for. The manager's endpoints
# and the page are generated from this tuple.
SERVICES = ("telegram", "discord", "github", "gitlab")


class OutageSwitch:
    """Which services are currently simulated as unreachable."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._down: set = set()

    def set_down(self, service: str, down: bool) -> bool:
        """Flip ``service``; returns whether the state changed."""
        with self._lock:
            changed = (service in self._down) != down
            if down:
                self._down.add(service)
            else:
                self._down.discard(service)
        return changed

    def is_down(self, service: str) -> bool:
        with self._lock:
            return service in self._down

    def down_services(self) -> list:
        with self._lock:
            return [s for s in SERVICES if s in self._down]


_switch: Optional[OutageSwitch] = None
_switch_lock = threading.Lock()


def outage_switch() -> OutageSwitch:
    """The process-wide switch board, shared by stores and manager."""
    global _switch
    if _switch is None:
        with _switch_lock:
            if _switch is None:
                _switch = OutageSwitch()
    return _switch


def check_outage(service: str) -> None:
    """Raise the store-dead error while ``service`` is switched off.

    An :class:`RpcTimeoutError` is what a silent service eventually
    produces, so every retry loop and failover path already knows how to
    treat it: stop negotiating and let the failure travel to the
    failover logic.
    """
    if outage_switch().is_down(service):
        raise RpcTimeoutError(f"{service} is unreachable (simulated outage)")
