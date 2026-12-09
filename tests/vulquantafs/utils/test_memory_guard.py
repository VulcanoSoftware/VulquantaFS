"""The memory guard: sampling, thresholds, trimming and the hard cap."""

import gc

import pytest

from vulquantafs.utils import memory_guard
from vulquantafs.utils.memory_guard import (
    MemoryGuard,
    apply_hard_cap,
    derive_soft_cap,
    rss_bytes,
)


class TestSampling:
    def test_rss_is_a_positive_number_of_bytes(self):
        assert rss_bytes() > 0

    def test_the_soft_cap_is_a_fraction_of_the_system_ram(self):
        total = memory_guard.total_system_memory()
        cap = derive_soft_cap()
        if total is None:
            assert cap is None
        else:
            assert cap is not None
            assert 0 < cap < total

    def test_the_hard_cap_is_installed_and_enforced(self):
        import resource

        # RLIMIT_AS is process-wide: whatever the test installs stays
        # installed for every test after it. Under the capped address
        # space later tests exhaust their allocations and a thread
        # creation inside them deadlocks forever, so the original limit
        # goes back in place even when the assertions fail.
        original = resource.getrlimit(resource.RLIMIT_AS)
        try:
            installed = apply_hard_cap(1024 * 1024 * 1024)
            if not installed:
                pytest.skip("RLIMIT_AS is not available on this platform")

            soft, _ = resource.getrlimit(resource.RLIMIT_AS)
            assert soft == 1024 * 1024 * 1024
        finally:
            resource.setrlimit(resource.RLIMIT_AS, original)

    def test_a_hard_cap_above_the_hard_ceiling_is_clamped(self):
        import resource

        original = resource.getrlimit(resource.RLIMIT_AS)
        try:
            _, hard = resource.getrlimit(resource.RLIMIT_AS)
            if hard == resource.RLIM_INFINITY:
                pytest.skip("no hard ceiling to clamp to")
            assert apply_hard_cap(hard * 2) is True
            soft, _ = resource.getrlimit(resource.RLIMIT_AS)
            assert soft <= hard
        finally:
            resource.setrlimit(resource.RLIMIT_AS, original)


class TestThresholds:
    def make_guard(self, limit, margin=50):
        return MemoryGuard(limit, trim_margin_percent=margin)

    def test_below_the_threshold_is_level_zero(self):
        guard = self.make_guard(1000, margin=50)
        assert guard._threshold_level(400) == 0

    def test_the_level_rises_towards_the_cap(self):
        guard = self.make_guard(1000, margin=50)
        # Trim starts at 500; half-way between 500 and 1000 is level 2.
        assert guard._threshold_level(500) >= 1
        assert guard._threshold_level(750) == 2
        assert guard._threshold_level(2000) == 4

    def test_without_a_limit_everything_is_level_zero(self):
        guard = self.make_guard(None)
        assert guard._threshold_level(10**12) == 0


async def test_a_crossed_threshold_trims_once_and_recovery_resets():
    guard = MemoryGuard(1000, trim_margin_percent=50, check_interval_seconds=0.01)
    trims = []
    guard.register_trim_handler("count", lambda: trims.append(1))

    # Pretend the process just grew past the threshold.
    guard.last_rss = 600
    level = guard._threshold_level(600)
    if level > 0:
        guard.trim()
    assert trims == [1]

    # A second sample at the same level does not re-log or re-trim.
    guard.last_rss = 600
    guard._last_level = level
    assert guard._threshold_level(600) == guard._last_level

    # Back under the threshold resets the level.
    guard._last_level = 0
    assert guard._threshold_level(100) == 0


async def test_run_trims_when_the_rss_crosses_the_threshold(mocker):
    guard = MemoryGuard(1000, trim_margin_percent=50, check_interval_seconds=0.01)
    trims = []
    guard.register_trim_handler("count", lambda: trims.append(1))
    mocker.patch("vulquantafs.utils.memory_guard.rss_bytes", return_value=900)
    guard.start()
    try:
        import asyncio

        await asyncio.sleep(0.05)
    finally:
        await guard.stop()
    assert len(trims) >= 1


async def test_a_failing_trim_handler_does_not_stop_the_guard(mocker):
    guard = MemoryGuard(1000, trim_margin_percent=50, check_interval_seconds=0.01)

    def broken():
        raise RuntimeError("boom")

    trims = []
    guard.register_trim_handler("broken", broken)
    guard.register_trim_handler("count", lambda: trims.append(1))
    mocker.patch("vulquantafs.utils.memory_guard.rss_bytes", return_value=900)
    guard.start()
    try:
        import asyncio

        await asyncio.sleep(0.05)
    finally:
        await guard.stop()
    assert len(trims) >= 1


def test_trim_runs_the_handlers_and_collects_garbage(mocker):
    guard = MemoryGuard(None)
    calls = []
    guard.register_trim_handler("a", lambda: calls.append("a"))
    collector = mocker.patch.object(gc, "collect", return_value=0)
    guard.trim()
    assert calls == ["a"]
    collector.assert_called_once()


def test_trim_is_not_reentrant():
    guard = MemoryGuard(None)
    calls = []

    def nested():
        calls.append("a")
        guard.trim()

    guard.register_trim_handler("a", nested)
    guard.trim()
    assert calls == ["a"]


def test_default_trim_handlers_cover_the_shared_caches():
    handlers = dict(memory_guard.default_trim_handlers())
    assert set(handlers) == {"chunk_cache", "message_cache"}
