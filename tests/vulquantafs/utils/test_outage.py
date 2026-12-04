import asyncio

import pytest

from vulquantafs.utils.outage import (
    PLATFORMS,
    SimulatedOutageError,
    gate,
    gated,
    registry,
)


@pytest.fixture(autouse=True)
def clean_registry():
    registry.stop_all()
    yield
    registry.stop_all()


class TestOutageRegistry:
    def test_start_and_status(self):
        registry.start("telegram", "down")
        status = registry.status()
        assert set(status) == set(PLATFORMS)
        telegram = status["telegram"]
        assert telegram is not None
        assert telegram == {
            "mode": "down",
            "delay_s": 0.0,
            "since": telegram["since"],
            "waiting": 0,
        }
        assert status["discord"] is None

    def test_start_replaces_previous_outage(self):
        registry.start("telegram", "down")
        registry.start("telegram", "slow", delay_s=2.0)
        outage = registry.get("telegram")
        assert outage is not None
        assert outage.mode == "slow"
        assert outage.delay_s == 2.0

    def test_start_rejects_unknown_platform_and_mode(self):
        with pytest.raises(ValueError, match="Unknown platform"):
            registry.start("irc", "down")
        with pytest.raises(ValueError, match="Unknown outage mode"):
            registry.start("telegram", "offline")

    def test_stop_returns_whether_one_was_active(self):
        assert registry.stop("telegram") is False
        registry.start("telegram", "down")
        assert registry.stop("telegram") is True
        assert registry.get("telegram") is None

    def test_stop_all_clears_every_platform(self):
        registry.start("telegram", "down")
        registry.start("gitlab", "slow", delay_s=1.0)
        registry.stop_all()
        assert registry.status() == {platform: None for platform in PLATFORMS}


class TestGate:
    async def test_no_outage_is_a_noop(self):
        await gate("telegram", "test.call")

    async def test_down_mode_raises_connection_error(self):
        registry.start("github", "down")
        with pytest.raises(SimulatedOutageError, match="Simulated github outage"):
            await gate("github", "test.push")

    async def test_silent_mode_holds_until_lifted(self):
        registry.start("discord", "silent")

        async def caller() -> None:
            await gate("discord", "test.channel")

        task = asyncio.create_task(caller())
        await asyncio.sleep(0.05)
        assert not task.done()
        registry.stop("discord")
        await asyncio.wait_for(task, 1.0)

    async def test_slow_mode_sleeps_the_delay(self):
        registry.start("gitlab", "slow", delay_s=0.1)
        await asyncio.wait_for(gate("gitlab", "test.request"), 1.0)

    async def test_gated_decorator_passes_through_arguments(self):
        registry.start("telegram", "down")

        @gated("telegram")
        async def rpc(value: int, *, scale: int = 1) -> int:
            return value * scale

        with pytest.raises(SimulatedOutageError):
            await rpc(3, scale=2)

    async def test_gated_decorator_returns_result_when_healthy(self):
        @gated("github")
        async def rpc(value: int) -> int:
            return value + 1

        assert await rpc(1) == 2
