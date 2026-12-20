import pytest

from vulquantafs import faults


@pytest.fixture(autouse=True)
def _no_simulated_outage_leaks():
    """A simulated outage installed by one test (create_app installs the
    outage store) must not reach the backends of the next one."""
    yield
    faults.install(None)
