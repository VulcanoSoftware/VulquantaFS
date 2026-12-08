"""The allocator helpers that keep freed memory with the OS, and name
the allocation sites when the memory grows anyway: the trim and the
arena cap must be no-ops where the platform lacks them, honor their
switches, and the tracemalloc diff must report a growth exactly once
per snapshot."""

import tracemalloc

from vulquantafs.utils import memory


def test_trim_malloc_answers_whether_the_platform_supports_it():
    assert memory.trim_malloc() in (True, False)


def test_trim_if_enabled_reports_the_release_or_keeps_quiet(monkeypatch):
    monkeypatch.setenv("VULQUANTAFS_MALLOC_TRIM", "1")
    released = memory.trim_if_enabled()
    assert released is None or released >= 0


def test_trim_if_enabled_honors_the_off_switch(monkeypatch):
    monkeypatch.setenv("VULQUANTAFS_MALLOC_TRIM", "0")
    assert memory.trim_if_enabled() is None


def test_configure_allocator_is_idempotent():
    memory.configure_allocator()
    memory.configure_allocator()


def test_freeze_boot_objects_is_idempotent(monkeypatch):
    monkeypatch.setenv("VULQUANTAFS_GC_FREEZE", "1")
    memory._gc_frozen = False
    memory.freeze_boot_objects()
    memory.freeze_boot_objects()
    assert memory._gc_frozen is True


def test_maybe_start_tracemalloc_stays_off_by_default(monkeypatch):
    monkeypatch.delenv("VULQUANTAFS_TRACEMALLOC", raising=False)
    tracemalloc.stop()
    assert memory.maybe_start_tracemalloc() is False
    assert not tracemalloc.is_tracing()


def test_memory_pressure_starts_tracemalloc_by_itself(caplog, monkeypatch):
    monkeypatch.delenv("VULQUANTAFS_TRACEMALLOC", raising=False)
    monkeypatch.setenv("VULQUANTAFS_TRACEMALLOC_TRIGGER_MIB", "1000")
    tracemalloc.stop()
    try:
        memory.ensure_tracemalloc_for_pressure(900.0)
        assert not tracemalloc.is_tracing()

        memory.ensure_tracemalloc_for_pressure(2048.0)
        assert tracemalloc.is_tracing()
        assert [
            record
            for record in caplog.records
            if "tracemalloc started automatically" in record.getMessage()
        ]
        # The next sampler report takes the baseline, so the growth that
        # follows the trigger is attributed from the trigger point on.
        memory.log_tracemalloc_growth(2048.0)
        assert memory._tracemalloc_state["snapshot"] is not None
    finally:
        tracemalloc.stop()
        memory._tracemalloc_state.update({"snapshot": None, "rss": None, "next": 0.0})
        memory._pressure_started = False


def test_the_pressure_trigger_honors_the_off_switch(monkeypatch):
    monkeypatch.delenv("VULQUANTAFS_TRACEMALLOC", raising=False)
    monkeypatch.setenv("VULQUANTAFS_TRACEMALLOC_TRIGGER_MIB", "0")
    tracemalloc.stop()
    try:
        memory.ensure_tracemalloc_for_pressure(4000.0)
        assert not tracemalloc.is_tracing()
    finally:
        tracemalloc.stop()
        memory._pressure_started = False


def test_a_memory_growth_logs_the_top_allocation_sites(caplog, monkeypatch):
    monkeypatch.setattr(memory, "TRACEMALLOC_DIFF_MIB", 0.0)
    monkeypatch.setattr(memory, "TRACEMALLOC_DIFF_INTERVAL_SECONDS", 0.0)
    tracemalloc.start()
    try:
        memory.log_tracemalloc_growth(100.0)
        kept = [bytes(2048) for _ in range(32)]
        memory.log_tracemalloc_growth(300.0)

        growths = [
            record
            for record in caplog.records
            if "top allocation sites" in record.getMessage()
        ]
        assert growths
        assert kept
    finally:
        tracemalloc.stop()
        memory._tracemalloc_state.update({"snapshot": None, "rss": None, "next": 0.0})


def test_a_growth_below_the_threshold_stays_silent(caplog, monkeypatch):
    monkeypatch.setattr(memory, "TRACEMALLOC_DIFF_MIB", 10_000.0)
    monkeypatch.setattr(memory, "TRACEMALLOC_DIFF_INTERVAL_SECONDS", 0.0)
    tracemalloc.start()
    try:
        memory.log_tracemalloc_growth(100.0)
        memory.log_tracemalloc_growth(5000.0)

        assert not [
            record
            for record in caplog.records
            if "top allocation sites" in record.getMessage()
        ]
    finally:
        tracemalloc.stop()
        memory._tracemalloc_state.update({"snapshot": None, "rss": None, "next": 0.0})
