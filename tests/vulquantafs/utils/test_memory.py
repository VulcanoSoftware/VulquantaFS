"""The allocator helpers that keep freed memory with the OS, and name
the allocation sites when the memory grows anyway: the trim and the
arena cap must be no-ops where the platform lacks them, honor their
switches, and the tracemalloc diff must report a growth exactly once
per snapshot."""

import logging
import tracemalloc

import pytest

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


def test_the_pressure_trigger_rides_below_the_memory_gate(monkeypatch):
    monkeypatch.delenv("VULQUANTAFS_TRACEMALLOC_TRIGGER_MIB", raising=False)

    assert memory._tracemalloc_trigger_mib() == memory.TRACEMALLOC_TRIGGER_MIB

    memory.configure_memory_gate(2048)
    try:
        # The gate refuses past 90% of the cap, so the static trigger
        # above that line could never fire on a gated deployment; the
        # effective trigger moves down to the pressure line.
        assert memory._tracemalloc_trigger_mib() == pytest.approx(1843.2)

        monkeypatch.setenv("VULQUANTAFS_TRACEMALLOC_TRIGGER_MIB", "100")
        assert memory._tracemalloc_trigger_mib() == 100.0
    finally:
        memory._memory_gate = None


def test_a_working_gate_still_gets_its_growth_attributed(caplog, monkeypatch):
    monkeypatch.delenv("VULQUANTAFS_TRACEMALLOC", raising=False)
    monkeypatch.delenv("VULQUANTAFS_TRACEMALLOC_TRIGGER_MIB", raising=False)
    tracemalloc.stop()
    memory.configure_memory_gate(2048)
    try:
        # Past the gate's pressure line the sampler must be tracing:
        # this is the reading the December run flattened out at, four
        # MiB under a static trigger that never fired.
        memory.ensure_tracemalloc_for_pressure(1844.0)
        assert tracemalloc.is_tracing()
        assert [
            record
            for record in caplog.records
            if "tracemalloc started automatically" in record.getMessage()
        ]
    finally:
        tracemalloc.stop()
        memory._pressure_started = False
        memory._memory_gate = None


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


class TestMemoryGateRelief:
    def test_the_first_closure_runs_a_relief_pass_and_reopens_on_relief(
        self, caplog, monkeypatch
    ):
        clock = _Clock()
        monkeypatch.setattr(memory, "time", clock)
        monkeypatch.setattr(memory.gc, "collect", lambda: 7)
        monkeypatch.setattr(memory, "trim_if_enabled", lambda: 12.5)
        monkeypatch.setattr(memory, "_cgroup_memory_limit_mib", lambda: 1000.0)
        resident = {"mib": 950.0}
        monkeypatch.setattr(memory, "_resident_mib", lambda: resident["mib"])

        gate = memory.MemoryGate()

        assert gate.admit() is False
        assert [record for record in caplog.records if "relief pass" in record.msg]
        assert any(
            "collected 7 object(s)" in record.getMessage() for record in caplog.records
        )

        # The relief freed nothing measurable, so the next refusal inside
        # the relief interval runs no second pass.
        caplog.clear()
        clock.now += 60.0
        assert gate.admit() is False
        assert not [record for record in caplog.records if "relief pass" in record.msg]

        clock.now += memory.GATE_RELIEF_INTERVAL_SECONDS
        assert gate.admit() is False
        assert [record for record in caplog.records if "relief pass" in record.msg]

        # The relief eventually drops the reading below the pressure
        # line; the gate reopens and says so once.
        caplog.clear()
        caplog.set_level(logging.INFO)
        resident["mib"] = 500.0
        assert gate.admit() is True
        assert gate.admit() is True
        reopens = [
            record for record in caplog.records if "Memory gate reopened" in record.msg
        ]
        assert len(reopens) == 1

    def test_the_closed_warning_repeats_once_per_interval(self, caplog, monkeypatch):
        clock = _Clock()
        monkeypatch.setattr(memory, "time", clock)
        monkeypatch.setattr(memory, "trim_if_enabled", lambda: 0.0)
        monkeypatch.setattr(memory, "_cgroup_memory_limit_mib", lambda: 1000.0)
        monkeypatch.setattr(memory, "_resident_mib", lambda: 950.0)

        gate = memory.MemoryGate()

        for _ in range(5):
            assert gate.admit() is False
        closed = [
            record for record in caplog.records if "Memory gate closed" in record.msg
        ]
        assert len(closed) == 1

        clock.now += memory.GATE_WARNING_INTERVAL_SECONDS + 1.0
        assert gate.admit() is False
        closed = [
            record for record in caplog.records if "Memory gate closed" in record.msg
        ]
        assert len(closed) == 2
        assert "4 refusals since the previous warning" in closed[1].getMessage()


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


class TestMemoryGate:
    def test_an_unconfigured_gate_admits_everything(self, monkeypatch):
        monkeypatch.setattr(memory, "_cgroup_memory_limit_mib", lambda: None)

        gate = memory.MemoryGate()

        assert gate.cap_mib is None
        assert gate.pressure_mib is None
        assert gate.admit() is True

    def test_the_cap_falls_back_on_the_cgroup_limit(self, monkeypatch):
        monkeypatch.setattr(memory, "_cgroup_memory_limit_mib", lambda: 1024.0)

        gate = memory.MemoryGate()

        assert gate.cap_mib == 1024.0
        assert gate.pressure_mib == pytest.approx(921.6)

    def test_an_explicit_cap_is_never_fought(self, monkeypatch):
        monkeypatch.setattr(memory, "_cgroup_memory_limit_mib", lambda: 1024.0)

        assert memory.MemoryGate(512).cap_mib == 512.0

    def test_the_gate_refuses_when_resident_reaches_the_pressure_line(
        self, caplog, monkeypatch
    ):
        monkeypatch.setattr(memory, "_cgroup_memory_limit_mib", lambda: 1000.0)
        monkeypatch.setattr(memory, "_resident_mib", lambda: 950.0)

        gate = memory.MemoryGate()

        assert gate.admit() is False
        assert [
            record for record in caplog.records if "Memory gate closed" in record.msg
        ]

    def test_the_first_refusal_of_a_fresh_gate_warns_on_a_young_process(
        self, caplog, monkeypatch
    ):
        monkeypatch.setattr(memory.time, "monotonic", lambda: 10.0)
        monkeypatch.setattr(memory, "_cgroup_memory_limit_mib", lambda: 1000.0)
        monkeypatch.setattr(memory, "_resident_mib", lambda: 950.0)

        gate = memory.MemoryGate()

        assert gate.admit() is False
        assert [
            record for record in caplog.records if "Memory gate closed" in record.msg
        ]

    def test_a_resident_reading_below_the_pressure_line_is_admitted(self, monkeypatch):
        monkeypatch.setattr(memory, "_cgroup_memory_limit_mib", lambda: 1000.0)
        monkeypatch.setattr(memory, "_resident_mib", lambda: 500.0)

        assert memory.MemoryGate().admit() is True

    def test_a_missing_resident_reading_never_refuses(self, monkeypatch):
        monkeypatch.setattr(memory, "_cgroup_memory_limit_mib", lambda: 1000.0)
        monkeypatch.setattr(memory, "_resident_mib", lambda: None)

        assert memory.MemoryGate().admit() is True

    def test_memory_admits_uses_the_configured_gate(self, monkeypatch):
        monkeypatch.setattr(memory, "_resident_mib", lambda: 950.0)
        memory.configure_memory_gate(1000)
        try:
            assert memory.memory_admits() is False

            memory.configure_memory_gate(None)

            assert memory.memory_admits() is True
        finally:
            memory._memory_gate = None
