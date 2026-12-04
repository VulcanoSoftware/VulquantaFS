"""The clean shutdown: signals, bounded cleanup steps and the goodbye."""

import asyncio
import signal
import time
from unittest.mock import Mock

import pytest

from vulquantafs.utils import lifecycle
from vulquantafs.utils.lifecycle import Shutdown, interruptible_prompt


@pytest.fixture
def shutdown():
    instance = Shutdown()
    yield instance
    instance.stop_heartbeat()


async def test_the_first_signal_asks_the_server_to_stop(shutdown):
    server = Mock(should_exit=False, force_exit=False)
    shutdown.serving(server)

    shutdown.handle_signal(signal.SIGTERM)

    assert shutdown.requested and server.should_exit
    assert not server.force_exit


async def test_the_second_ctrl_c_drops_connections_and_the_third_exits(
    shutdown, mocker
):
    force_exit = mocker.patch.object(lifecycle, "force_exit")
    server = Mock(should_exit=False, force_exit=False)
    shutdown.serving(server)

    shutdown.handle_signal(signal.SIGINT)
    assert not server.force_exit
    shutdown.handle_signal(signal.SIGINT)
    assert server.force_exit
    force_exit.assert_not_called()
    shutdown.handle_signal(signal.SIGINT)
    force_exit.assert_called_once_with(130)


async def test_a_repeated_sigterm_never_forces_the_exit(shutdown, mocker):
    force_exit = mocker.patch.object(lifecycle, "force_exit")
    server = Mock(should_exit=False, force_exit=False)
    shutdown.serving(server)

    for _ in range(5):
        shutdown.handle_signal(signal.SIGTERM)

    assert not server.force_exit
    force_exit.assert_not_called()


async def test_a_signal_during_the_start_up_cancels_it(shutdown):
    async def start_up():
        shutdown.startup_began()
        await asyncio.sleep(60)

    task = asyncio.create_task(start_up())
    await asyncio.sleep(0)
    shutdown.handle_signal(signal.SIGINT)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    assert shutdown.interrupted_startup


async def test_a_signal_before_the_start_up_still_counts(shutdown):
    shutdown.handle_signal(signal.SIGINT)

    async def start_up():
        shutdown.startup_began()
        await asyncio.sleep(60)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(asyncio.create_task(start_up()), 2)


async def test_a_server_created_after_the_signal_stops_at_once(shutdown):
    shutdown.handle_signal(signal.SIGINT)
    server = Mock(should_exit=False)

    shutdown.serving(server)

    assert server.should_exit


async def test_a_failing_step_is_reported_and_does_not_raise(shutdown, caplog):
    async def boom():
        raise OSError("no route")

    await shutdown.step("Closing the thing", boom)

    assert shutdown.failed_steps == ["Closing the thing"]
    assert "no route" in caplog.text


async def test_a_step_that_ignores_cancellation_is_abandoned(shutdown):
    release = asyncio.Event()

    async def stubborn():
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass

    started = time.monotonic()
    await shutdown.step("Stubborn", stubborn, timeout=0.05)

    assert time.monotonic() - started < 3
    assert shutdown.failed_steps == ["Stubborn"]
    release.set()
    await asyncio.sleep(0)


def goodbye_text(shutdown, caplog):
    caplog.clear()
    with caplog.at_level("INFO"):
        shutdown.goodbye()
    return caplog.text


def test_the_goodbye_is_boxed_and_honest(shutdown, caplog):
    assert "shut down successfully" in goodbye_text(shutdown, caplog)
    assert "┌" in caplog.text and "┘" in caplog.text

    shutdown.interrupted_startup = True
    assert "before it finished starting" in goodbye_text(shutdown, caplog)

    shutdown.failed_steps.append("x")
    text = goodbye_text(shutdown, caplog)
    assert "did not complete" in text and "successfully" not in text


def test_the_heartbeat_reports_progress_and_stops(shutdown, caplog, monkeypatch):
    monkeypatch.setattr(lifecycle, "HEARTBEAT_SECONDS", 0.01)
    with caplog.at_level("INFO"):
        shutdown.begin()
        time.sleep(0.1)
        shutdown.stop_heartbeat()
    assert "Still shutting down" in caplog.text
    caplog.clear()
    time.sleep(0.05)
    assert "Still shutting down" not in caplog.text


def test_install_and_restore_leave_the_handlers_as_they_were(shutdown):
    before = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)

    shutdown.install()
    assert signal.getsignal(signal.SIGINT) == shutdown.handle_signal
    assert signal.getsignal(signal.SIGTERM) == shutdown.handle_signal
    shutdown.restore()

    assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == before


def test_ctrl_c_interrupts_a_blocking_prompt(shutdown):
    shutdown.install()
    try:
        with pytest.raises(KeyboardInterrupt):
            with interruptible_prompt():
                signal.raise_signal(signal.SIGINT)
        assert signal.getsignal(signal.SIGINT) == shutdown.handle_signal
    finally:
        shutdown.restore()
