import asyncio

import pytest

from vulquantafs.utils import memory
from vulquantafs.utils.memory import MemoryGovernor

MIB = 2**20


@pytest.fixture
def usage(monkeypatch):
    """The resident size the governor sees, settable by the test."""
    state = {"mib": 100}
    monkeypatch.setattr(memory, "resident_bytes", lambda: state["mib"] * MIB)
    monkeypatch.setattr(memory, "_give_back_to_the_system", lambda: None)
    return state


def test_a_governor_without_a_limit_never_holds_work_back(usage):
    governor = MemoryGovernor()
    usage["mib"] = 10_000
    governor.check()
    assert not governor.pressure and not governor.over


def test_pressure_starts_at_85_percent_and_ends_below_75(usage, caplog):
    governor = MemoryGovernor()
    governor.configure(1000)
    usage["mib"] = 800
    governor.check()
    assert not governor.pressure

    usage["mib"] = 860
    governor.check()
    assert governor.pressure and not governor.over
    assert "holding back new uploads" in caplog.text

    usage["mib"] = 800  # between the two thresholds: still held back
    governor.check()
    assert governor.pressure

    usage["mib"] = 700
    governor.check()
    assert not governor.pressure
    assert "accepting new work again" in caplog.text


def test_over_the_limit_is_flagged(usage):
    governor = MemoryGovernor()
    governor.configure(1000)
    usage["mib"] = 1100
    governor.check()
    assert governor.pressure and governor.over


async def test_waiting_for_room_returns_when_the_pressure_ends(usage):
    governor = MemoryGovernor()
    governor.configure(1000)
    usage["mib"] = 900
    governor.check()
    waiting = asyncio.create_task(governor.wait_for_room(5))
    await asyncio.sleep(0.1)
    assert not waiting.done()
    usage["mib"] = 100
    governor.check()
    assert await asyncio.wait_for(waiting, 2) is True


async def test_waiting_for_room_gives_up_after_the_timeout(usage):
    governor = MemoryGovernor()
    governor.configure(1000)
    usage["mib"] = 900
    governor.check()
    assert await governor.wait_for_room(0.3) is False


def test_without_proc_the_limit_is_not_enforced(monkeypatch, caplog):
    monkeypatch.setattr(memory, "resident_bytes", lambda: None)
    governor = MemoryGovernor()
    governor.configure(1000)
    governor.start()
    assert governor._thread is None
    assert "not enforced" in caplog.text


def test_resident_bytes_reads_this_process():
    assert (memory.resident_bytes() or 0) > MIB


def test_sessions_are_refused_while_over_the_memory_limit(usage):
    from unittest.mock import Mock

    from vulquantafs.app.sftp import SessionRegistry
    from vulquantafs.utils.memory import governor

    governor.configure(1000)
    try:
        usage["mib"] = 1100
        governor.check()
        sessions = SessionRegistry(limit=5)
        assert not sessions.admit(Mock())
        usage["mib"] = 100
        governor.check()
        assert sessions.admit(Mock())
    finally:
        governor.configure(0)


def test_the_allocator_is_tuned_with_mallopt(mocker, monkeypatch):
    monkeypatch.delenv("MALLOC_ARENA_MAX", raising=False)
    mallopt = mocker.Mock(return_value=1)
    mocker.patch.object(
        memory.ctypes, "CDLL", return_value=mocker.Mock(mallopt=mallopt)
    )
    mocker.patch.object(memory.sys, "platform", "linux")

    assert memory.tune_allocator() is True

    options = {call.args[0]: call.args[1] for call in mallopt.call_args_list}
    assert options == {-3: 256 * 1024, -1: 1024 * 1024, -8: 2}


def test_the_allocator_is_left_alone_when_the_user_configured_it(mocker, monkeypatch):
    monkeypatch.setenv("MALLOC_ARENA_MAX", "8")
    cdll = mocker.patch.object(memory.ctypes, "CDLL")
    assert memory.tune_allocator() is False
    cdll.assert_not_called()


def test_the_allocator_tuning_is_skipped_without_glibc(mocker, monkeypatch):
    monkeypatch.delenv("MALLOC_ARENA_MAX", raising=False)
    mocker.patch.object(memory.sys, "platform", "linux")
    mocker.patch.object(memory.ctypes, "CDLL", side_effect=OSError)
    assert memory.tune_allocator() is False


def test_the_memory_tick_of_the_watchdog_trims_the_allocator(mocker):
    from vulquantafs.utils import watchdog

    trim = mocker.patch.object(watchdog.memory, "trim")
    mocker.patch.object(watchdog, "memory_summary", return_value="x")
    dog = watchdog.EventLoopWatchdog()
    mocker.patch.object(watchdog, "MEMORY_LOG_SECONDS", 0.0)
    mocker.patch.object(dog._sampler_stop, "wait", side_effect=[False, True])
    dog._sample()
    trim.assert_called()
