"""The allocator knobs and the memory keeper.

Nothing here needs a real ceiling: the readers are patched, the syscalls
are a fake libc, and the keeper is driven a tick at a time with a clock
the test moves.
"""

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from vulquantafs.utils import memory


class FakeLibc:
    """Stands in for glibc: records mallopt/malloc_trim, answers ``1``."""

    def __init__(self, mallopt_result: int = 1, trim_result: int = 1):
        self.calls: list[tuple[str, tuple]] = []
        self.mallopt = MagicMock(return_value=mallopt_result)
        self.malloc_trim = MagicMock(return_value=trim_result)

    def record(self):
        return self.calls


class TestAllocator:
    def test_arenas_are_bounded_through_mallopt(self):
        libc = FakeLibc()

        with patch.object(memory, "_libc", return_value=libc):
            assert memory.tune_allocator() is True

        # Large buffers first: a transfer allocates hundreds of KiB at a
        # time, and only the mmap path gives them back to the kernel when
        # they are freed.
        assert libc.mallopt.call_args_list[0].args == (
            memory.M_MMAP_THRESHOLD,
            256 * 1024,
        )
        assert libc.mallopt.call_args_list[1].args == (memory.M_ARENA_MAX, 2)
        # The trim threshold rides along: the default 128 KiB leaves every
        # smaller hole in the heap for good.
        assert libc.mallopt.call_args_list[2].args == (
            memory.M_TRIM_THRESHOLD,
            64 * 1024,
        )

    def test_an_allocator_that_refuses_is_reported(self):
        libc = FakeLibc(mallopt_result=0)

        with patch.object(memory, "_libc", return_value=libc):
            assert memory.tune_allocator() is False

    def test_a_libc_without_mallopt_is_not_an_error(self):
        libc = MagicMock(spec=[])  # no mallopt attribute at all

        with patch.object(memory, "_libc", return_value=libc):
            assert memory.tune_allocator() is False

    def test_a_platform_without_libc_is_not_an_error(self):
        with patch.object(memory, "_libc", return_value=None):
            assert memory.tune_allocator() is False
            assert memory.trim() is False

    def test_trim_hands_the_free_lists_back(self):
        libc = FakeLibc()

        with patch.object(memory, "_libc", return_value=libc):
            assert memory.trim() is True

        libc.malloc_trim.assert_called_once_with(0)


class TestUsageReaders:
    def test_the_cgroup_wins_when_it_has_a_limit(self):
        with (
            patch.object(memory, "cgroup_limit_bytes", return_value=1 << 30),
            patch.object(memory, "cgroup_usage_bytes", return_value=700),
            patch.object(memory, "rss_bytes", return_value=100),
        ):
            assert memory.usage_bytes() == 700

    def test_rss_is_used_without_a_container_limit(self):
        with (
            patch.object(memory, "cgroup_limit_bytes", return_value=None),
            patch.object(memory, "cgroup_usage_bytes", return_value=700),
            patch.object(memory, "rss_bytes", return_value=100),
        ):
            assert memory.usage_bytes() == 100

    def test_a_cgroup_reporting_unlimited_is_not_a_ceiling(self, tmp_path):
        path = tmp_path / "memory.max"
        path.write_text("max\n")

        with patch.object(memory, "_read_text", side_effect=[path.read_text(), None]):
            assert memory.cgroup_limit_bytes() is None


class TestGuard:
    def test_the_configured_ceiling_is_used(self):
        guard = memory.MemoryGuard(max_mb=100)

        with (
            patch.object(memory, "cgroup_limit_bytes", return_value=None),
            patch.object(memory, "usage_bytes", return_value=95 * memory.MIB),
        ):
            assert guard.limit_bytes == 100 * memory.MIB
            assert guard.pressure == pytest.approx(0.95)
            assert guard.refuses() is True

    def test_a_lower_cgroup_limit_wins_over_the_setting(self):
        """Docker's limit is not fought: the guard trips before it."""
        guard = memory.MemoryGuard(max_mb=1000)

        with patch.object(memory, "cgroup_limit_bytes", return_value=512 * memory.MIB):
            assert guard.limit_bytes == 512 * memory.MIB

    def test_a_higher_cgroup_limit_does_not_raise_the_setting(self):
        guard = memory.MemoryGuard(max_mb=256)

        with patch.object(memory, "cgroup_limit_bytes", return_value=1024 * memory.MIB):
            assert guard.limit_bytes == 256 * memory.MIB

    def test_without_a_ceiling_nothing_is_refused(self):
        guard = memory.MemoryGuard()

        with (
            patch.object(memory, "cgroup_limit_bytes", return_value=None),
            patch.object(memory, "usage_bytes", return_value=99 << 30),
        ):
            assert guard.pressure is None
            assert guard.refuses() is False
            assert "no ceiling" in guard.describe()

    def test_the_threshold_is_ninety_percent(self):
        guard = memory.MemoryGuard(max_mb=100)

        with (
            patch.object(memory, "cgroup_limit_bytes", return_value=None),
            patch.object(memory, "usage_bytes", return_value=89 * memory.MIB),
        ):
            assert guard.refuses() is False

        with (
            patch.object(memory, "cgroup_limit_bytes", return_value=None),
            patch.object(memory, "usage_bytes", return_value=90 * memory.MIB),
        ):
            assert guard.refuses() is True

    def test_a_configured_guard_is_installed_process_wide(self):
        configured = memory.MemoryGuard(max_mb=64)
        try:
            memory.set_guard(configured)
            assert memory.guard() is configured
        finally:
            memory.set_guard(memory.MemoryGuard())


class TestKeeper:
    @pytest.mark.asyncio
    async def test_a_quiet_process_does_not_call_the_trimmer(self):
        guard = memory.MemoryGuard(max_mb=200)
        keeper = memory.MemoryKeeper(guard)

        with (
            patch.object(memory.MemoryGuard, "pressure", new=property(lambda _: 0.2)),
            patch.object(memory, "trim") as trim,
        ):
            await keeper.tick(now=100.0)

        trim.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_busy_process_trims_no_more_than_once_per_interval(self):
        guard = memory.MemoryGuard(max_mb=200)
        keeper = memory.MemoryKeeper(guard, trim_interval=30.0)

        with (
            patch.object(memory.MemoryGuard, "pressure", new=property(lambda _: 0.6)),
            patch.object(memory, "trim", return_value=False) as trim,
        ):
            await keeper.tick(now=100.0)
            await keeper.tick(now=110.0)
            await keeper.tick(now=131.0)

        assert trim.call_count == 2

    @pytest.mark.asyncio
    async def test_the_cost_of_the_process_is_logged_every_interval(self, caplog):
        caplog.set_level("INFO")
        guard = memory.MemoryGuard(max_mb=200)
        keeper = memory.MemoryKeeper(guard, memory_log_interval=300.0)

        with (
            patch.object(memory.MemoryGuard, "pressure", new=property(lambda _: 0.4)),
            patch.object(
                memory.MemoryGuard,
                "usage_bytes",
                new=property(lambda _: 80 * memory.MIB),
            ),
            patch.object(memory, "trim", return_value=False),
            patch.object(memory.sys, "getallocatedblocks", return_value=1234),
        ):
            # The clock starts at zero, so the first line comes one
            # interval in; the next one a full interval after that.
            await keeper.tick(now=100.0)
            await keeper.tick(now=401.0)
            await keeper.tick(now=701.0)

        lines = [line for line in caplog.text.splitlines() if "Memory:" in line]
        assert len(lines) == 2
        assert "80 MiB of 200 MiB (40%)" in lines[0]
        assert "1234 Python heap blocks" in lines[0]

    @pytest.mark.asyncio
    async def test_tracemalloc_switches_on_near_the_ceiling_and_reports(self, caplog):
        guard = memory.MemoryGuard(max_mb=200)
        keeper = memory.MemoryKeeper(guard)

        with (
            patch.object(memory.MemoryGuard, "pressure", new=property(lambda _: 0.85)),
            patch.object(memory, "trim", return_value=False),
            patch("tracemalloc.start") as start,
            patch("tracemalloc.is_tracing", return_value=True),
            patch("tracemalloc.take_snapshot") as snapshot,
        ):
            stats = [MagicMock(__str__=MagicMock(return_value="site.py:12: 40 MiB"))]
            snapshot.return_value.statistics.return_value = stats
            await keeper.tick(now=100.0)

        start.assert_called_once_with(memory.TRACEMALLOC_FRAMES)
        snapshot.return_value.statistics.assert_called_once_with("lineno")
        assert "switching tracemalloc on" in caplog.text

    @pytest.mark.asyncio
    async def test_tracemalloc_is_switched_off_after_its_window(self):
        guard = memory.MemoryGuard(max_mb=200)
        keeper = memory.MemoryKeeper(guard)

        with (
            patch.object(memory.MemoryGuard, "pressure", new=property(lambda _: 0.85)),
            patch.object(memory, "trim", return_value=False),
            patch("tracemalloc.start"),
            patch("tracemalloc.stop") as stop,
            patch("tracemalloc.is_tracing", return_value=True),
            patch("tracemalloc.take_snapshot"),
        ):
            await keeper.tick(now=100.0)
            # Still inside the window: nothing to do.
            await keeper.tick(now=200.0)
            stop.assert_not_called()
            # Past it, the overhead goes away again.
            with patch.object(
                memory.MemoryGuard, "pressure", new=property(lambda _: 0.3)
            ):
                await keeper.tick(now=100.0 + memory.TRACEMALLOC_WINDOW_SECONDS + 1)

        stop.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_failing_tick_does_not_escape_the_loop(self, caplog):
        guard = memory.MemoryGuard(max_mb=200)
        keeper = memory.MemoryKeeper(guard, poll_seconds=0.01)

        calls = []

        async def boom(now=None):
            calls.append(now)
            raise RuntimeError("malloc_trim went away")

        keeper.tick = boom  # type: ignore[method-assign]
        keeper.start()

        await asyncio.sleep(0.05)
        await keeper.stop()

        assert calls
        assert "Memory maintenance failed" in caplog.text
