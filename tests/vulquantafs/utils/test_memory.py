"""The allocator keeps a transfer-heavy process flat: the buffers a
transfer moves are mmapped, so a freed one leaves the process instead
of waiting in an arena for the next upload. Without the pinning, glibc
raises its mmap threshold after the first large free and the process
grows by about a third of a megabyte per uploaded file until the
container's ceiling kills it."""

from unittest.mock import MagicMock, patch

from vulquantafs.utils import memory


class TestTuneAllocator:
    def test_the_options_reach_mallopt_in_order(self):
        libc = MagicMock()
        libc.mallopt.return_value = 1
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

    def test_a_platform_without_mallopt_is_left_alone(self):
        with patch.object(memory, "_libc", return_value=None):
            assert memory.tune_allocator() is False

    def test_a_refused_option_is_reported(self):
        libc = MagicMock()
        libc.mallopt.return_value = 0
        with patch.object(memory, "_libc", return_value=libc):
            assert memory.tune_allocator() is False
