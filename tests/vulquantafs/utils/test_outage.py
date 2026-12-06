"""Simulated platform outages, injected at the RPC entry points."""

import asyncio
import pytest

from vulquantafs.utils import outage as outage_module
from vulquantafs.utils.outage import (
    MODES,
    PLATFORMS,
    OutageRegistry,
    SimulatedOutageError,
    gate,
    gated,
)


@pytest.fixture
def clean_registry():
    """A registry of its own, installed as the process's one."""
    registry = OutageRegistry()
    original = outage_module.registry
    outage_module.registry = registry
    yield registry
    outage_module.registry = original


def test_the_platforms_are_the_proxied_ones() -> None:
    assert PLATFORMS == ("telegram", "discord", "github", "gitlab")
    assert MODES == ("down", "silent", "slow")


def test_start_refuses_an_unknown_platform(clean_registry: OutageRegistry) -> None:
    with pytest.raises(ValueError, match="Unknown platform 'slack'"):
        clean_registry.start("slack", "down")


def test_start_refuses_an_unknown_mode(clean_registry: OutageRegistry) -> None:
    with pytest.raises(ValueError, match="Unknown outage mode 'explode'"):
        clean_registry.start("telegram", "explode")


@pytest.mark.parametrize("delay", [-1.0, float("nan")])
def test_start_refuses_a_negative_or_nan_delay(
    clean_registry: OutageRegistry, delay: float
) -> None:
    with pytest.raises(ValueError, match="delay_s must be zero or positive"):
        clean_registry.start("telegram", "slow", delay_s=delay)


def test_status_lists_every_platform_healthy_by_default(
    clean_registry: OutageRegistry,
) -> None:
    assert clean_registry.status() == {platform: None for platform in PLATFORMS}


def test_status_describes_an_active_outage(clean_registry: OutageRegistry) -> None:
    clean_registry.start("github", "slow", delay_s=1.5)

    status = clean_registry.status()

    assert status["github"] is not None
    assert status["github"]["mode"] == "slow"
    assert status["github"]["delay_s"] == 1.5
    assert status["github"]["waiting"] == 0
    assert isinstance(status["github"]["since"], float)
    assert status["telegram"] is None


def test_start_replaces_an_outage_and_releases_its_waiters(
    clean_registry: OutageRegistry,
) -> None:
    first = clean_registry.start("telegram", "silent")
    second = clean_registry.start("telegram", "down")

    assert first.release.is_set()
    assert clean_registry.get("telegram") is second


def test_stop_lifts_one_outage(clean_registry: OutageRegistry) -> None:
    outage = clean_registry.start("discord", "silent")

    assert clean_registry.stop("discord") is True
    assert outage.release.is_set()
    assert clean_registry.get("discord") is None
    assert clean_registry.stop("discord") is False


def test_stop_all_lifts_everything(clean_registry: OutageRegistry) -> None:
    clean_registry.start("telegram", "down")
    clean_registry.start("gitlab", "silent")

    clean_registry.stop_all()

    assert all(value is None for value in clean_registry.status().values())


async def test_gate_is_a_no_op_while_the_platform_is_healthy(
    clean_registry: OutageRegistry,
) -> None:
    await gate("telegram", "send")


async def test_a_down_outage_refuses_the_call(clean_registry: OutageRegistry) -> None:
    clean_registry.start("telegram", "down")

    with pytest.raises(SimulatedOutageError, match="Simulated telegram outage"):
        await gate("telegram", "send")


def test_a_down_outage_looks_like_a_connection_error() -> None:
    assert issubclass(SimulatedOutageError, ConnectionError)


async def test_a_slow_outage_delays_the_call(clean_registry: OutageRegistry) -> None:
    clean_registry.start("discord", "slow", delay_s=0.05)

    loop = asyncio.get_running_loop()
    started = loop.time()
    await gate("discord", "upload")
    assert loop.time() - started >= 0.05


async def test_a_slow_outage_without_delay_does_not_sleep(
    clean_registry: OutageRegistry,
) -> None:
    clean_registry.start("discord", "slow", delay_s=0.0)

    await asyncio.wait_for(gate("discord", "upload"), timeout=0.05)


async def test_a_silent_outage_holds_until_it_is_lifted(
    clean_registry: OutageRegistry,
) -> None:
    outage = clean_registry.start("telegram", "silent")

    task = asyncio.ensure_future(gate("telegram", "send"))
    await asyncio.sleep(0.01)
    assert not task.done()
    assert outage.waiting == 1
    status = clean_registry.status()["telegram"]
    assert status is not None and status["waiting"] == 1

    clean_registry.stop("telegram")

    await asyncio.wait_for(task, timeout=0.5)
    assert outage.waiting == 0


async def test_a_cancelled_waiter_stops_counting(
    clean_registry: OutageRegistry,
) -> None:
    outage = clean_registry.start("telegram", "silent")

    task = asyncio.ensure_future(gate("telegram", "send"))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert outage.waiting == 0


async def test_the_gated_decorator_refuses_before_the_call_runs(
    clean_registry: OutageRegistry,
) -> None:
    calls = []

    @gated("telegram")
    async def rpc(value: int, *, twice: bool = False) -> int:
        calls.append(value)
        return value * 2 if twice else value

    clean_registry.start("telegram", "down")
    with pytest.raises(SimulatedOutageError):
        await rpc(1)
    assert calls == []


async def test_the_gated_decorator_passes_arguments_through(
    clean_registry: OutageRegistry,
) -> None:
    @gated("telegram")
    async def rpc(value: int, *, twice: bool = False) -> int:
        return value * 2 if twice else value

    assert await rpc(3) == 3
    assert await rpc(3, twice=True) == 6


async def test_the_gated_decorator_keeps_the_function_identity(
    clean_registry: OutageRegistry,
) -> None:
    @gated("discord")
    async def upload_part(data: bytes) -> str:
        """Upload one part."""

        return "ok"

    assert upload_part.__name__ == "upload_part"
    assert upload_part.__doc__ == "Upload one part."

    clean_registry.start("discord", "silent")
    task = asyncio.ensure_future(upload_part(b""))
    await asyncio.sleep(0.01)
    # The hold names the wrapped function, so the log says what stalled.
    assert not task.done()
    clean_registry.stop("discord")
    assert await task == "ok"
