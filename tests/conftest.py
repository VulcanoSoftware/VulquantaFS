import pytest

from vulquantafs import faults
from vulquantafs.utils import priority


@pytest.fixture(autouse=True)
def _no_simulated_outage_leaks():
    """A simulated outage installed by one test (create_app installs the
    outage store) must not reach the backends of the next one."""
    yield
    faults.reset()


@pytest.fixture(autouse=True)
def _no_busy_client_leaks():
    """An upload of one test keeps the clients "busy" for a few seconds,
    which would slow the background work of the next one down."""
    yield
    priority._active = 0
    priority._last_foreground = float("-inf")
