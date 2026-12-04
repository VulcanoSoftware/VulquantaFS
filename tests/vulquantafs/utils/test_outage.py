"""The shared outage switches the /outage endpoints and backends use."""

import pytest

from vulquantafs.errors import RpcTimeoutError
from vulquantafs.utils.outage import SERVICES, outage_switch


@pytest.fixture(autouse=True)
def clean_switch():
    switch = outage_switch()
    for service in SERVICES:
        switch.set_down(service, False)
    yield switch
    for service in SERVICES:
        switch.set_down(service, False)


class TestOutageSwitch:
    def test_services_start_up(self):
        assert outage_switch().down_services() == []

    def test_a_flipped_service_is_down_until_lifted(self):
        switch = outage_switch()

        assert switch.set_down("telegram", True) is True
        assert switch.is_down("telegram")
        assert switch.down_services() == ["telegram"]

        assert switch.set_down("telegram", False) is True
        assert not switch.is_down("telegram")
        assert switch.down_services() == []

    def test_flipping_twice_reports_no_change(self):
        switch = outage_switch()

        assert switch.set_down("discord", True) is True
        assert switch.set_down("discord", True) is False

        assert switch.set_down("discord", False) is True
        assert switch.set_down("discord", False) is False

    def test_services_are_independent(self):
        switch = outage_switch()
        switch.set_down("github", True)
        switch.set_down("gitlab", True)

        assert switch.down_services() == ["github", "gitlab"]
        assert not switch.is_down("telegram")

        switch.set_down("github", False)
        assert switch.down_services() == ["gitlab"]


class TestCheckOutage:
    async def test_an_up_service_lets_the_call_through(self):
        from vulquantafs.utils.outage import check_outage

        check_outage("telegram")

    async def test_a_down_service_refuses_with_a_store_dead_error(self):
        from vulquantafs.utils.outage import check_outage

        outage_switch().set_down("telegram", True)

        with pytest.raises(RpcTimeoutError, match="simulated outage"):
            check_outage("telegram")
